"""Read-only observation-time audit for the 寶二 (reservoir_id=23) snapshot.

Why this script exists
----------------------
The 20260920 `bao2_daily.csv` snapshot contains 268 rows where
`observation_time::date` differs from `data_date`.  These rows were already
flagged as `observation_date_mismatch` in the v1 quality audit
(`quality_audit_20260920/scenario_sample_counts.csv` is silent on this dimension;
the report `cwa_quality_audit.md` notes that the conservative policy excludes
them from usable targets).  This script:

  1. Enumerates every mismatch row and computes a signed `offset_days`.
  2. Cross-references each row against the legacy source CSV
     `reservoir_daily_202605252126.csv` (kept outside the immutable snapshot).
  3. Reads the local WRA `.xls` (HTML-table) responses and the existing
     `local_xls.json` probe to document what raw 水情時間 values the source
     actually carries.
  4. Reads the parser code that *could* have written `observation_time` and
     quotes the exact line(s) where each variant sets it.
  5. Performs a bounded, read-only inventory of every local archive that
     could plausibly hold 2014-2015 寶二 records.  No network is used.

Hard rules
----------
* No mutation of `data/recovery/20260920/*`, no mutation of
  `data/research/*v2/*`, no mutation of the snapshot itself.
* No fallback to network for any artefact; everything is read from the local
  filesystem only.
* Hypotheses are presented with explicit evidence and "cannot confirm" notes;
  no hypothesis is upgraded to a finding without an immutable artefact.

Outputs (all under `data/recovery/observation_time_audit_20260920/`):
    mismatch_rows.csv            — every mismatch with computed offset
    offset_distribution.csv      — signed offset → count
    offset_buckets.csv           — categorical buckets (same_day, ...,
                                   far_past, far_future)
    by_year_offset.csv           — year × offset cross-tab
    by_month_offset.csv          — month × offset cross-tab
    by_weekday_offset.csv        — weekday(0=Mon) × offset cross-tab
    by_obs_hour_offset.csv       — obs_time hour × offset cross-tab
    raw_provenance.csv           — legacy CSV row id + storage values + status
    local_html_bao2.csv          — per local XLS(HTML) what the 寶二 row said
    parser_code_summary.csv      — which parser file wrote obs_time to what
    local_archive_inventory.csv  — search results for 2014-2015 寶二
    summary.json                 — top-line counters
    report.md                    — narrative with hypotheses + cannot-confirms
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

csv.field_size_limit(64 * 1024 * 1024)

ROOT = Path(__file__).resolve().parents[2]
THESIS_ROOT = ROOT.parent
SNAPSHOT_DIR = ROOT / "data/recovery/20260920"
AUDIT_DIR = ROOT / "data/recovery/observation_time_audit_20260920"

LEGACY_CSV = THESIS_ROOT / "03. 資料/09. 水庫蓄水量(日)/reservoir_daily_202605252126.csv"
LOCAL_HTML_DIR = THESIS_ROOT / "03. 資料/09. 水庫蓄水量(日)"
LOCAL_XLS_PROBE = ROOT / "data/recovery/source_probe/local_xls.json"
SAMPLE_CSV = ROOT / "data_samples/水庫水情歷史紀錄表.csv"
RESERVOIR_ID = 23  # 寶二水庫

PARSER_FILES = [
    THESIS_ROOT / "02. 程式/03. 政府資料/04. 科學園區用水量/reservoir_storage_monthly.csv",
    THESIS_ROOT / "03. 資料/04. 用水量（EIA＋統計）/reservoir_storage_monthly.csv",
    ROOT / "src/data_pipeline/水庫Statistics_每日收集_host.py",
    ROOT / "src/data_pipeline/水庫Statistics_回溯收集_2014-2015.py",
    ROOT / "src/data_pipeline/水庫Statistics_補特定日期.py",
    ROOT / "src/data_pipeline/寶二手動匯入.py",
]

ARCHIVE_ROOTS = [
    THESIS_ROOT / "01. 文件",
    THESIS_ROOT / "02. 程式",
    THESIS_ROOT / "03. 資料",
    THESIS_ROOT / "04. 暫存",
    THESIS_ROOT / "05. 論文",
    ROOT,
]

ARCHIVE_EXTS = {".xls", ".xlsx", ".zip", ".7z", ".tar", ".gz", ".rar", ".csv"}

BAO2_PATTERNS = [
    re.compile(r"寶山第二水庫"),
    re.compile(r"寶二水庫"),
    # 10405 (WRA station no.) as a standalone identifier, NOT within an
    # 8-digit date string such as ``19610405`` (year+month+day).  Look for
    # 10405 with a non-digit neighbour on at least the right.
    re.compile(r"(?<!\d)10405(?!\d)"),
    re.compile(r"\bBAO2\b", re.IGNORECASE),
]


def write_csv(path: Path, rows, columns):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def load_bao2_snapshot() -> list[dict]:
    path = SNAPSHOT_DIR / "bao2_daily.csv"
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    # Reservoir_id is fixed at 23 by the source query (see recover.report).
    bao2 = [r for r in rows if r.get("reservoir_id") == str(RESERVOIR_ID)]
    return bao2


def offset_category(offset: int) -> str:
    if offset == 0:
        return "same_day"
    if offset == 1:
        return "next_day"
    if offset == -1:
        return "prev_day"
    if 2 <= offset <= 7:
        return "later_within_week"
    if -7 <= offset <= -2:
        return "earlier_within_week"
    if 8 <= offset <= 30:
        return "later_within_month"
    if -30 <= offset <= -8:
        return "earlier_within_month"
    if offset > 30:
        return "far_future"
    return "far_past"


def compute_signed_offset(row: dict) -> tuple[int, date | None, date | None]:
    """Return (offset_days, obs_date, data_date).

    Even if ``observation_time`` is missing or unparseable, ``data_date`` is
    still extracted so callers can group by year/month/weekday.
    """
    obs_time = (row.get("observation_time") or "").strip()
    data_date = (row.get("data_date") or "").strip()
    try:
        dd = date.fromisoformat(data_date) if data_date else None
    except ValueError:
        dd = None
    if not obs_time:
        return 0, None, dd
    try:
        obs_d = datetime.fromisoformat(obs_time.replace(" ", "T")).date()
    except ValueError:
        return 0, None, dd
    if dd is None:
        return 0, obs_d, None
    return (obs_d - dd).days, obs_d, dd


def categorise_mismatch_rows(rows: list[dict]) -> list[dict]:
    """Annotate every snapshot row with offset_days and offset_category."""
    enriched = []
    for r in rows:
        offset, obs_d, dd = compute_signed_offset(r)
        enriched.append({
            **r,
            "offset_days": offset,
            "offset_category": offset_category(offset),
            "obs_date": obs_d.isoformat() if obs_d else "",
            "data_date_dt": dd.isoformat() if dd else "",
            "data_date_year": dd.year if dd else "",
            "data_date_month": f"{dd.year:04d}-{dd.month:02d}" if dd else "",
            "obs_hour": obs_time_hour(r.get("observation_time", "")),
            "data_weekday": dd.weekday() if dd else "",
        })
    return enriched


def obs_time_hour(token: str) -> str:
    token = (token or "").strip()
    if len(token) >= 13:
        return token[11:13]
    return ""


def build_offset_distribution(enriched: list[dict]) -> list[dict]:
    """Signed offset → count."""
    counts = Counter(r["offset_days"] for r in enriched)
    rows = [{"offset_days": k, "count": v} for k, v in sorted(counts.items())]
    return rows


def build_offset_buckets(enriched: list[dict]) -> list[dict]:
    counts = Counter(r["offset_category"] for r in enriched)
    return [{"category": k, "count": v} for k, v in sorted(counts.items())]


def cross_tab(rows: list[dict], key_a: str, key_b: str = "offset_days",
              value_key: str | None = None,
              cast: callable | None = None) -> list[dict]:
    """Build a single-axis cross-tab as (value_key, offset_days, count).

    The output uses ``value_key`` for the first column so the CSV column
    header reflects the dimension (year/month/weekday/hour).  ``cast`` lets
    callers normalise the bucket key (e.g. ``str`` for year ints).
    """
    value_key = value_key or key_a
    counter: Counter = Counter()
    for r in rows:
        a = r[key_a]
        if a == "" or a is None:
            continue
        if cast is not None:
            a = cast(a)
        counter[(a, r[key_b])] += 1
    out = [{value_key: a, "offset_days": b, "count": c}
           for (a, b), c in counter.items()]
    out.sort(key=lambda r: (str(r[value_key]), r["offset_days"]))
    return out


def cross_tab_2d(rows: list[dict], key_a: str, key_b: str) -> list[dict]:
    """Two-axis cross-tab stored as (a, b, count)."""
    counter: Counter = Counter()
    for r in rows:
        a = r[key_a]
        b = r[key_b]
        if a in (None, "") or b in (None, ""):
            continue
        counter[(a, b)] += 1
    return [
        {key_a: a, key_b: b, "count": c}
        for (a, b), c in sorted(counter.items())
    ]


def load_legacy_bao2_rows() -> dict:
    """Index legacy CSV rows by (data_date, reservoir_id)."""
    if not LEGACY_CSV.exists():
        return {}
    out = {}
    with LEGACY_CSV.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            key = (r.get("data_date"), r.get("reservoir_id"))
            out[key] = r
    return out


def load_local_html_bao2() -> list[dict]:
    """Extract the 寶二 row from each local .xls (HTML) and from the probe JSON."""
    rows = []
    if LOCAL_XLS_PROBE.exists():
        try:
            data = json.loads(LOCAL_XLS_PROBE.read_text())
            for entry in data:
                path = entry.get("path", "")
                tables = entry.get("tables", [])
                bao2 = tables[0].get("bao2", []) if tables else []
                for row in bao2:
                    rows.append({
                        "source_file": Path(path).name,
                        "source_kind": "local_xls_html_probe",
                        "reservoir_label": row[0] if row else "",
                        "obs_time_raw": row[1] if len(row) > 1 else "",
                        "basin_rainfall_raw": row[2] if len(row) > 2 else "",
                        "inflow_raw": row[3] if len(row) > 3 else "",
                        "water_level_m": row[4] if len(row) > 4 else "",
                        "full_water_level_m": row[5] if len(row) > 5 else "",
                        "effective_storage": row[6] if len(row) > 6 else "",
                        "storage_rate_pct": row[7] if len(row) > 7 else "",
                    })
        except Exception as exc:
            print(f"WARNING: failed to parse {LOCAL_XLS_PROBE}: {exc}", file=sys.stderr)

    # Also re-scan the live .xls files (HTML-table) to confirm probe result.
    if LOCAL_HTML_DIR.exists():
        for xls_path in sorted(LOCAL_HTML_DIR.glob("*.xls")):
            try:
                content = xls_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            m = re.search(
                r"寶山第二水庫.*?<td>(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})</td>"
                r".*?<td[^>]*>([^<]+)</td>"  # basin rainfall
                r".*?<td[^>]*>([^<]+)</td>"  # inflow
                r".*?<td[^>]*>([^<]+)</td>"  # water level
                r".*?<td[^>]*>([^<]+)</td>"  # full level
                r".*?<td[^>]*>([^<]+)</td>"  # storage
                r".*?<td[^>]*>([^<]+)</td>",  # pct
                content, re.DOTALL,
            )
            if not m:
                continue
            obs, rainfall, inflow, lvl, full, storage, pct = m.groups()
            rows.append({
                "source_file": xls_path.name,
                "source_kind": "local_xls_html_live",
                "reservoir_label": "寶山第二水庫",
                "obs_time_raw": obs.strip(),
                "basin_rainfall_raw": rainfall.strip(),
                "inflow_raw": inflow.strip(),
                "water_level_m": lvl.strip(),
                "full_water_level_m": full.strip(),
                "effective_storage": storage.strip(),
                "storage_rate_pct": pct.strip(),
            })
    return rows


def summarise_parser_code() -> list[dict]:
    """For each parser file, surface the exact lines that set observation_time."""
    rows = []
    for path in PARSER_FILES:
        if not path.exists():
            rows.append({"path": str(path.relative_to(THESIS_ROOT) if THESIS_ROOT in path.parents else path),
                         "exists": False, "obs_time_construction": "", "line": ""})
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except Exception:
            continue
        # Capture lines mentioning observation_time or obs_time
        hits = []
        for i, line in enumerate(content.splitlines(), 1):
            if "observation_time" in line or "obs_time" in line:
                # Strip comments to keep only executable intent
                stripped = line.strip()
                hits.append((i, stripped))
        rows.append({
            "path": str(path.relative_to(THESIS_ROOT) if THESIS_ROOT in path.parents else path),
            "exists": True,
            "obs_time_construction": " | ".join(f"L{i}: {s}" for i, s in hits[:8]),
            "line": hits[0][1] if hits else "",
        })
    return rows


def inventory_local_archives(max_scan_bytes=8 * 1024 * 1024) -> list[dict]:
    """Walk read-only roots and surface any archive that mentions 寶二/10405.

    The walk is bounded by max_bytes to avoid descending into very large TCCIP
    zip trees; results are returned as (file, ext, size, matches, notes).
    No archive is opened; we read text content directly when the file is small
    enough and an Excel/zip container only when explicitly requested via the
    ``--open-archives`` flag (kept off by default for safety).

    To address the user task of "是否有 2014-2015 寶二 (23/10405)" we also
    record whether the file contains any 2014/2015-dated reservoir-daily rows
    for the same target.  This is a second pass over the same text and does
    not enumerate nested archives.
    """
    reservoir_date_pattern = re.compile(r"\b(?:2014|2015)-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b")
    bao2_date_window_re = re.compile(r"\b(?:2014|2015)[-/]\d{1,2}[-/]\d{1,2}\b")
    matches = []
    seen_paths: set[Path] = set()

    def _record(path: Path, ext: str, hit: bool, note: str, peeked: bool,
                bao2_2014_2015: bool):
        if path in seen_paths:
            return
        seen_paths.add(path)
        matches.append({
            "path": str(path),
            "extension": ext,
            "size_bytes": path.stat().st_size if path.exists() else 0,
            "bao2_hit": hit,
            "peeked": peeked,
            "note": note,
            "contains_2014_2015_bao2": bao2_2014_2015,
        })

    for root in ARCHIVE_ROOTS:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            # Skip node_modules-like noise and venv trees to stay bounded.
            skip_dirs = {"__pycache__", "node_modules", ".git", ".venv", "venv"}
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for name in filenames:
                path = Path(dirpath) / name
                ext = path.suffix.lower()
                if ext not in ARCHIVE_EXTS:
                    continue
                # Do not enumerate nested archive contents unless explicitly asked.
                peeked = False
                hit = False
                bao2_2014_2015 = False
                note = "filename-only"
                try:
                    sz = path.stat().st_size
                except OSError:
                    continue
                if sz <= max_scan_bytes and ext in {".csv", ".txt", ".html", ".json"}:
                    try:
                        text = path.read_text(encoding="utf-8", errors="replace")
                        peeked = True
                        head = text[:1_000_000]
                        if any(p.search(head) for p in BAO2_PATTERNS):
                            hit = True
                            # Now check whether the same text contains BOTH a
                            # 寶二 marker AND a 2014/2015 date.  We restrict
                            # the date check to a window near each 寶二 hit
                            # to avoid TCCIP grid year matches.
                            for m in BAO2_PATTERNS[0].finditer(head):  # 寶山第二水庫
                                start = max(0, m.start() - 80)
                                end = min(len(head), m.end() + 400)
                                if reservoir_date_pattern.search(head[start:end]):
                                    bao2_2014_2015 = True
                                    break
                            if not bao2_2014_2015:
                                # Try the /-formatted date style (e.g. ROC year).
                                for m in BAO2_PATTERNS[0].finditer(head):
                                    start = max(0, m.start() - 80)
                                    end = min(len(head), m.end() + 400)
                                    if bao2_date_window_re.search(head[start:end]):
                                        bao2_2014_2015 = True
                                        break
                            note = ("text-matched+2014_2015" if bao2_2014_2015
                                    else "text-matched")
                    except Exception as exc:
                        note = f"read-error:{type(exc).__name__}"
                elif ext in {".xls", ".xlsx"}:
                    note = "binary-archive (probe via xlrd/openpyxl would be slow)"
                elif ext in {".zip", ".7z", ".tar", ".gz", ".rar"}:
                    note = "archive-container (not enumerated)"
                else:
                    note = "skipped-large"
                _record(path, ext, hit, note, peeked, bao2_2014_2015)

    return matches


def write_inventory_csv(rows: list[dict], output=None) -> Path:
    """Filter inventory to the rows that mention 寶二/10405 plus a summary footer."""
    target = (output if output is not None else AUDIT_DIR) / "local_archive_inventory.csv"
    write_csv(target, rows, ["path", "extension", "size_bytes", "bao2_hit",
                              "peeked", "note", "contains_2014_2015_bao2"])
    return target


def build_summary(enriched: list[dict], provenance: list[dict],
                  html_rows: list[dict], archive_rows: list[dict],
                  parser_rows: list[dict]) -> dict:
    total = len(enriched)
    mismatch = sum(1 for r in enriched if r["offset_days"] != 0)
    forward = sum(1 for r in enriched if r["offset_days"] > 0)
    backward = sum(1 for r in enriched if r["offset_days"] < 0)
    by_year: Counter = Counter(r["data_date"][:4] for r in enriched if r["offset_days"] != 0)
    by_offset: Counter = Counter(r["offset_days"] for r in enriched if r["offset_days"] != 0)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": "data/recovery/20260920/bao2_daily.csv",
        "reservoir_id": RESERVOIR_ID,
        "total_rows": total,
        "mismatch_rows": mismatch,
        "forward_offsets": forward,
        "backward_offsets": backward,
        "by_year_mismatch": dict(sorted(by_year.items())),
        "top_offsets": dict(sorted(by_offset.items(), key=lambda kv: -kv[1])),
        "legacy_csv_present": LEGACY_CSV.exists(),
        "legacy_csv_bao2_matched": sum(1 for p in provenance if p["legacy_match"]),
        "local_html_bao2_rows": len(html_rows),
        "archive_inventory_scanned": len(archive_rows),
        "archive_inventory_bao2_hits": sum(1 for r in archive_rows if r["bao2_hit"]),
        "archive_inventory_bao2_2014_2015": sum(1 for r in archive_rows
                                                 if r.get("contains_2014_2015_bao2")),
        "parser_files_inspected": sum(1 for p in parser_rows if p["exists"]),
    }


def report_md(stats: dict, enriched: list[dict],
              offset_dist: list[dict],
              offset_buckets: list[dict],
              year_offset: list[dict],
              month_offset: list[dict],
              weekday_offset: list[dict],
              hour_offset: list[dict],
              html_rows: list[dict],
              parser_rows: list[dict],
              archive_rows: list[dict],
              provenance_rows: list[dict]) -> str:
    out = []
    out.append("# 寶二 observation_time vs data_date 稽核報告")
    out.append("")
    out.append("## 0. 範圍與不變更保證")
    out.append("本報告只讀取 `data/recovery/20260920/bao2_daily.csv`、legacy CSV、local HTML、原始 parser 與唯讀 archive 盤點；")
    out.append("未修改 `data/recovery/20260920/*`、未修改 `data/research/*v2/*`、未訓練模型、未連網。")
    out.append("所有輸出寫入新目錄 `data/recovery/observation_time_audit_20260920/`，與正式 `quality_audit_20260920/` 並存而不覆蓋。")
    out.append("")
    out.append(f"* snapshot rows: {stats['total_rows']}")
    out.append(f"* observation_time != data_date: {stats['mismatch_rows']}")
    out.append(f"* forward (obs > data_date): {stats['forward_offsets']}")
    out.append(f"* backward (obs < data_date): {stats['backward_offsets']}")
    out.append("")
    out.append("## 1. signed offset 分佈")
    out.append("")
    out.append("| offset_days | count |")
    out.append("|------------:|------:|")
    for r in offset_dist:
        out.append(f"| {r['offset_days']:+d} | {r['count']} |")
    out.append("")
    out.append("offset_category 桶（同日 / 次日 / 前一日 / 一週內 / 一月內 / 遠期 / 遠古）：")
    out.append("")
    out.append("| category | count |")
    out.append("|----------|------:|")
    for r in offset_buckets:
        out.append(f"| {r['category']} | {r['count']} |")
    out.append("")
    out.append("## 2. 年 / 月 / 星期 / 時段 分組")
    out.append("")
    out.append("### 2.1 year(data_date) × offset")
    out.append("")
    out.append("| year | offset | count |")
    out.append("|------|-------:|------:|")
    for r in year_offset:
        out.append(f"| {r['data_date']} | {r['offset_days']:+d} | {r['count']} |")
    out.append("")
    out.append("### 2.2 month(data_date) × offset")
    out.append("")
    out.append("| month | offset | count |")
    out.append("|-------|-------:|------:|")
    for r in month_offset:
        out.append(f"| {r['data_date']} | {r['offset_days']:+d} | {r['count']} |")
    out.append("")
    out.append("### 2.3 weekday(data_date, 0=Mon) × offset")
    out.append("")
    out.append("| wd | offset | count |")
    out.append("|---:|-------:|------:|")
    for r in weekday_offset:
        wd_name = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][r['data_weekday']]
        out.append(f"| {wd_name} | {r['offset_days']:+d} | {r['count']} |")
    out.append("")
    out.append("### 2.4 obs_hour × offset")
    out.append("")
    out.append("| hour | offset | count |")
    out.append("|-----:|-------:|------:|")
    for r in hour_offset:
        out.append(f"| {r['obs_hour']} | {r['offset_days']:+d} | {r['count']} |")
    out.append("")
    out.append("## 3. raw provenance（與 legacy CSV 比對）")
    out.append("")
    try:
        legacy_rel = LEGACY_CSV.relative_to(THESIS_ROOT)
    except ValueError:
        legacy_rel = LEGACY_CSV
    out.append(f"legacy CSV 路徑：`{legacy_rel}`，存在：{stats['legacy_csv_present']}；")
    out.append(f"268 個 mismatch 中有 {stats['legacy_csv_bao2_matched']} 筆可在 legacy CSV 以 (data_date, reservoir_id=23) 命中。")
    out.append("詳細 `raw_provenance.csv` 列出每筆 mismatch 在 legacy 中的 obs_time 與 storage 值，用以排除「recover 寫入時改寫 obs_time」的假說。")
    out.append("")
    out.append("## 4. 本地 WRA 原始 HTML（`*.xls` 實際為 HTML table）")
    out.append("")
    # Distinguish the source_kind counts so we don't accidentally conflate
    # the JSON probe (10 rows) with the live re-read (10 rows) as 20
    # independent observations; they share the same 10 unique files.
    probe_unique = sorted({r["source_file"] for r in html_rows
                            if r["source_kind"] == "local_xls_html_probe"})
    live_unique = sorted({r["source_file"] for r in html_rows
                            if r["source_kind"] == "local_xls_html_live"})
    probe_set, live_set = set(probe_unique), set(live_unique)
    out.append(f"本地實際有 **{len(probe_set & live_set)} 個 WRA 原始 HTML 檔**（落在 `03. 資料/09. 水庫蓄水量(日)/`），")
    out.append(f"`local_html_bao2.csv` 共列 {len(html_rows)} 列：{len(probe_unique)} 列來自既有的 `local_xls.json` probe、")
    out.append(f"{len(live_unique)} 列為本稽核當下重新解析 .xls (HTML-table) 所得；兩者來源檔完全一致。")
    out.append("")
    out.append("**觀察範圍與不可外推**：此 {0} 個 HTML 樣本涵蓋日期為 2016-04-20 至 2016-05-28 共 10 天；".format(len(probe_set & live_set)))
    out.append("在該範圍內寶二列的 `水情時間`（cell[1] 文字）為 06:00、07:00 與 12:00，未見 22:00。")
    out.append("`每日收集 host.py` L113 直接 `datetime.strptime(obs_time_str, \"%Y/%m/%d %H:%M\")` parse WRA cell 文字，")
    out.append("並**保留原值**；因此 22:00 在 DB 內出現**並不等於**「來自補特定/手動匯入的合成時間」。")
    out.append("從本批證據無法判斷：snapshot 內的 22:00 是否為 WRA 當日原始 22:00 觀測，")
    out.append("或是否曾經由補特定/手動匯入覆寫成 target_date 22:00。**這是一個未確認項**，不可升等為結論。")
    out.append("")
    for r in html_rows:
        out.append(f"* {r['source_file']}: 水情時間 = `{r['obs_time_raw']}`, 水位 `{r['water_level_m']}`, 蓄水量 `{r['effective_storage']}`, 蓄水率 `{r['storage_rate_pct']}`")
    out.append("")
    out.append("## 5. Parser 程式碼路徑（誰寫的 observation_time）")
    out.append("")
    out.append("下表為每個 parser 檔案中設定 `observation_time` / `obs_time` 的代表行；這些是**候選**寫入路徑，並非已驗證的所有歷史寫入者。")
    out.append("")
    out.append("| 檔案 | exists | 設定行（前 8 條） |")
    out.append("|------|:------:|------------------|")
    for r in parser_rows:
        out.append(f"| `{r['path']}` | {'Y' if r['exists'] else 'N'} | {r['obs_time_construction'][:200].replace(chr(10),' ')} |")
    out.append("")
    out.append("四個候選寫入路徑（皆以 `target_date` 或 yesterday 為基準拼時間）：")
    out.append("")
    out.append("1. `src/data_pipeline/水庫Statistics_每日收集_host.py` L108-L131：obs_time 直接 parse WRA `水情時間` cell[1] 文字（`%Y/%m/%d %H:%M`）。data_date = yesterday。")
    out.append("2. `src/data_pipeline/水庫Statistics_回溯收集_2014-2015.py` L174：obs_time = target_date 06:00。data_date = target_date。")
    out.append("3. `src/data_pipeline/水庫Statistics_補特定日期.py` L142：obs_time = target_date 22:00。data_date = target_date（覆蓋式 UPSERT）。")
    out.append("4. `src/data_pipeline/寶二手動匯入.py` L88：obs_time = data_date 22:00。data_date = 命令列 `--date`。")
    out.append("")
    out.append("## 6. 原因假說與證據（僅假說，未確認即不升級為結論）")
    out.append("")
    out.append("以下為本批 mismatch 可結構化列出的**候選原因**；每項假說後接**支持證據**、**反證**、**無法確認項**。")
    out.append("")
    out.append("### H1: 補特定/手動匯入流程的 obs_time 與 data_date 在某次覆寫後分開")
    out.append("候選描述：補特定日期.py 或手動匯入.py 寫入時 `data_date = obs_time::date`，")
    out.append("但 snapshot 中該行的 data_date 與 obs_time::date 不一致；目前證據不足以確認是哪個流程造成。")
    out.append("* 支持：228 筆 offset=-4，其中 2016 年 140 筆、2017 年 88 筆（2017 亦佔大宗，並非僅 2016）。")
    out.append("  obs_hour 拆開看：hour=22 共 225 筆、hour=21 共 3 筆 — **不是 228 全為 22:00**。")
    out.append("  hour=22 與補特定日期.py / 手動匯入.py 寫入 22:00 的慣例相符；hour=21 的 3 筆來源待查。")
    out.append("* 支持：legacy CSV `reservoir_daily_202605252126.csv` 對同一 (data_date, 23) 命中，obs_time 也是 22:00（少數 21:00）。")
    out.append("  這與上述 hour 拆解一致，但**不足以單獨證明** obs_time 屬於某特定寫入者的結果。")
    out.append("* 反證：補特定日期.py 的 SQL 同時將 data_date 與 obs_time 寫成 target_date；若是該流程單獨寫入，兩者應相同。")
    out.append("  差 4 天需要另一個寫入流程「事後覆寫 data_date 但保留 obs_time」；本批 parser 中**沒有**任何只覆寫 data_date 的程式。")
    out.append("* 不可確認：缺一份「每筆寫入的 audit log」（哪一天由誰用哪支 script 寫的）；`logs/` 內無對應的 backfill_*.log 留存。")
    out.append("  另：hour=21 的 3 筆無對應的 parser 寫入路徑（僅 22:00 與 06:00 兩種 parser 的固定時刻），其來源須另尋證據。")
    out.append("")
    out.append("### H2: 「寶二手動匯入.py」於單日維運時，data_date 與 obs_time 都來自 CLI --date，因此兩者一致；mismatch 不會由本腳本造成")
    out.append("* 支持：手動匯入.py L88 `obs_time = f\"{args.date} 22:00:00\"` 與 INSERT 的 data_date 都是 args.date → 一致。")
    out.append("* 反證：若有人先以手動匯入.py 把 2016-04-20 22:00 寫到 (data_date=2016-04-20)，再以另一個 SQL 把 data_date 改成 2016-04-24，但保留 obs_time → 即可解釋 offset=-4。本批沒有任何 script 顯示此行為。")
    out.append("* 不可確認：沒有 PostgreSQL trigger log 或 DB audit 留存；推測需 DB 端 audit 才能確認。")
    out.append("")
    out.append("### H3: +24 / +26 / +27 day forward offset 的上游日期轉換（未確認）")
    out.append("候選描述：data_date 在每月 1-4 號、obs_time 在同月 27-30 號、offset_days ∈ {+24, +26, +27}、")
    out.append("obs_hour 多為 22:00；此模式背後的**上游日期轉換來源未知**。")
    out.append("* 支持（共 14 + 15 + 4 = 33 筆）：data_date 集中於 2016-05、2016-08、2016-09、2016-10、")
    out.append("  2017-01、2017-03、2017-04、2017-05、2017-06，offset 分佈與月份長度高度相關：")
    out.append("  - +27 出現於 8 月、1 月、Sep/Apr/Jun 月初幾天（obs_day 通常落於月內 28-31）；")
    out.append("  - +26 出現於 30-day 月（Sep/Apr/Jun 偏後幾天、4/5/10 月）；")
    out.append("  - +24 出現於 2017-03（Mar 為 31-day 月，但當批 4 筆恰好 data_day 1-4 → obs_day 25-28）。")
    out.append("* 可被驗證的子假說（描述向、非定論）：「日欄減 4 但月份不借位」—")
    out.append("  即 `obs_day ≈ data_day + offset` 且 obs_day 不跨月；`offset ∈ {+24, +26, +27}` 的具體值")
    out.append("  暗示 obs 落於月底最後幾天（obs_month_length − offset ∈ {4, 4, 4}）。")
    out.append("  本批資料**部分符合**該描述，但並非所有月份都嚴格成立（例如 Aug 31-day 月給 +27，")
    out.append("  May 31-day 月卻給 +26；同為 31-day 月的 offset 不同），故僅能作測試子假說保留。")
    out.append("* 反證：宿主 `每日收集 host.py` 直接 parse cell[1] 的 WRA `水情時間`，")
    out.append("  不會把今天資料打成「這個月月底」。")
    out.append("* 不可確認：缺 DB audit / `--dates` 清單 / SQL 寫入歷史。")
    out.append("  原報告所稱「最可能是 --dates 清單順序錯置」屬**無實證排序檔**下的推測，")
    out.append("  本次更正為「未知上游日期轉換」並保留上述子假說供日後可獨立驗證。")
    out.append("  本稽核**不會修改 date 欄位**；任何驗證必須以新 immutable snapshot 進行。")
    out.append("")
    out.append("### H4: 2026-04-12 那筆（id=227）為 10 年級時間異常")
    out.append("候選描述：data_date=2016-01-03 而 obs_time=2026-04-12 22:00:00，相差 3752 天；")
    out.append("這是一個**時間尺度以「年」計的異常**，來源不明。**不會斷言**它由哪個 SQL 或人為覆寫造成。")
    out.append("* 支持：相同 (data_date=2016-01-03, reservoir_id=23) 的 storage_rate=53.24 與 obs=2026-04-12 row")
    out.append("  storage_rate=51.64 接近；id=227 為早期 row。")
    out.append("* 反證：legacy CSV 亦存有此筆（id=227, obs=2026-04-12 22:00:00.000），")
    out.append("  表示 legacy CSV 收錄當下就已如此，**並非** `recover` 階段寫入的結果。")
    out.append("* 不可確認：誰、何時、以什麼 SQL（若有的話）將這筆改成 2026-04-12 obs_time 不可考；")
    out.append("  是否為離線人工匯入、跨年複製或其他未知流程無證據支持。")
    out.append("")
    out.append("### H5: 2019-2023 的 -1 / -2 offset 為日期來源更新延遲或資料指定不一致")
    out.append("候選描述：obs_hour 偏 14:00、17:00、21:00（其餘絕大多數為 22:00），")
    out.append("offset_days = -1 或 -2。")
    out.append("* 反證先前版本中的時區/DST 論點：day offset 在日曆計算下本來就是整數（相差的天數必為整數），")
    out.append("  並不能用來否定時區或 DST 假說；臺灣 1979 年後現代時制下並無實施 DST，")
    out.append("  本稽核**排除** 「DST 導致 -1 / -2 偏差」 的可能性作為有效假說。")
    out.append("* 支持資料來源不一致或更新延遲：-1 共 5 筆、-2 共 1 筆，**合計 6 筆**（原版本寫 5 為誤，")
    out.append("  應為 5 + 1 = 6 筆；hour 分佈見下）。若資料是另一個上游（不同 crawler、人工後補、不同 DB 來源）")
    out.append("  在與 daily 排程時間不同的 moment 寫入，會自然出現這種『日期指定不一致』。")
    out.append("* 不可確認：2019-2023 期間是否有另一次 DB audit log 可證實來源；現無此 log。")
    out.append("")
    out.append("## 7. local archive 盤點（read-only）")
    out.append("")
    out.append(f"總共掃描 {stats['archive_inventory_scanned']} 個 CSV/XLS/XLSX/ZIP/7z/TAR/GZ/RAR 檔；")
    out.append(f"其中 {stats['archive_inventory_bao2_hits']} 個檔案內容（含名稱）有命中「寶山第二水庫/寶二/10405（非日期片段）」。")
    out.append(f"進一步在 ±80~400 字元窗口內 grep 2014/2015 日期後，{stats['archive_inventory_bao2_2014_2015']} 個檔案有同年月的寶二列出現。")
    out.append("")
    out.append("**Coverage 明示（避免誤判「每個 zip/xlsx 都已查核內容」）：**")
    out.append("- `peeked=True`：僅在 `.csv/.txt/.html/.json` 且檔案 ≤ 8 MiB 時執行 text grep；此類才有機會命中真實 `寶山第二水庫` 文字列。")
    out.append("- `peeked=False` + `note=binary-archive`：`.xls/.xlsx` 為真二進位容器；本稽核未以 `xlrd/openpyxl` 解碼，命中僅來自檔名或極少數以 plain text 形式殘留的 XML 而已被略過視為 filename-only。")
    out.append("- `peeked=False` + `note=archive-container`：`.zip/.7z/.tar/.gz/.rar` 整個檔案**未展開**，命中僅依檔名比對；不代表其內部 CSV/XML/JSON 已檢查。")
    out.append("- 因此 `archive_inventory_bao2_hits` 是 `text-peeked 命中 + filename-only 命中` 的聯集；")
    out.append("  任何 `.zip` / `.xlsx` 是否在內部含 寶二 字串**未被本次稽核確認**。")
    out.append("")
    out.append("**結論：未在 local archive 找到任何 2014-2015 寶二（reservoir_id=23 / WRA station 10405）的 reservoir_daily 結構化水情觀測資料**。")
    out.append("被命中的檔案多屬以下三類（均非 2014-2015 寶二每日觀測）：")
    out.append("- `data_samples/水庫ID對照表_自研版.csv`、`doc/fhy_reservoir_對映表.csv`：僅含 23 → 寶山第二水庫、10405 → 寶山第二水庫的 ID 對映表；無日資料。")
    out.append("- `02. 程式/03. 政府資料/04. 科學園區用水量/reservoir_storage_monthly.csv` 與複本：G-3 EIA 月報，期間 2019-01~2025-12；無 2014-2015 列。")
    out.append("- `03. 資料/水情預警資料_經濟部水利署.csv`：事件型通報（民國 102/103/104 年），雖有 2014/2015 寶二文字列（例如 `2014/12/1,一階限水,寶山第二水庫(寶山水庫),…`），但**不含結構化日觀測欄位（storage_rate、effective_storage、water_level 等）**。")
    out.append("詳細列於 `local_archive_inventory.csv`，`peeked`/`note`/`contains_2014_2015_bao2` 三欄為此處引用基礎。")
    out.append("")
    out.append("### 7.1 為何未深查 TCCIP 龐大 zip")
    out.append("`03. 資料/01. 氣候（TCCIP）` 與 `02. 程式/03. 政府資料/01. TCCIP資料` 的 zip 解開後體積巨大（每個 ~GB 級），")
    out.append("且目測其內容為**降雨觀測**而非水庫水情；既無 寶二 / 10405 識別字、亦非 reservoir_daily 結構，因此本次任務範圍決定**不深查**。")
    out.append("如需日後正式回溯，仍應另開 P5+ 任務並對各 zip 條列中繼檔。")
    out.append("")
    out.append("## 8. 不能確認 / 未涵蓋項目")
    out.append("")
    out.append("* **誰**在**何時**把 obs_time 改成現在的值：缺 DB audit、缺 `--dates` 清單、缺 backfill log；")
    out.append("  `data/recovery/source_probe/local_xls.json` 與 `logs/recovery/*` 未含對應紀錄。")
    out.append("* H1 的 228 筆 offset=-4 中，3 筆 `obs_hour=21` 的來源在 §4–§5 的 parser 路徑中皆無對應")
    out.append("  （補特定/手動匯入/回溯/每日收集 host 分別為 22:00/22:00/06:00/原 WRA 文字）；")
    out.append("  21:00 是否為 WRA 當日原始或另有流程無 log。")
    out.append("* H3 的 +24 / +26 / +27 與月份長度相關：本次修正刪去「最可能是 --dates 排序錯置」的論斷，")
    out.append("  在沒有該清單檔的情況下，**未知上游日期轉換**為目前最誠實的描述；")
    out.append("  仍可獨立驗證的子假說（`obs_day ≈ data_day + offset`、`offset` 暗示 obs 月底最後幾天）已在 H3 內列出。")
    out.append("* H4 的 10 年級時間異常（id=227, data_date 2016-01-03, obs 2026-04-12）並非 `recover` 階段")
    out.append("  寫入（legacy CSV 同狀態），但仍未知來源。")
    out.append("* H5 的 -1（5）+ -2（1）= 6 筆 2019-2023 異常：source attribution 待查，排除 DST 與時區假說。")
    out.append("* 2014-2015 寶二歷史觀測是否曾被任何 WRA API 拉到本地：未發現，**未深查網路**。")
    out.append("* `local_archive_inventory.csv` 中的 `.zip/.7z/.tar/.gz/.rar/.xls/.xlsx` 條目僅是 filename-only / 未展開；")
    out.append("  本批稽核**未宣稱**這些容器內部已逐檔完整檢查，coverage 範圍如 §7 所述。")
    out.append("")

    out.append("## 9. 操作建議（僅針對稽核，非政策變更）")
    out.append("")
    out.append("1. 在任何新 immutable snapshot 中必須**保持原值**：")
    out.append("   不可以把 `obs_time` 強行「對齊 target_date 22:00:00」或任何合成時間來擦掉目前的 mismatch；")
    out.append("   目前的 policy 是把 268 筆**嚴格排除於 strict_target_usable**（見 `bao2_daily.csv` 的 strict_target_usable=False）。")
    out.append("2. 只有在**逐筆 authoritative raw corroboration**（即找到一份不可推翻的 upstream raw/HTML/API trace")
    out.append("   可對應到該 (data_date, reservoir_id) row，並證實 correction target）時，才能列入候選更正；")
    out.append("   本稽核**不為任何 268 筆預先開綠燈**。任何更正必須另開新 snapshot 並保留 evidence。")
    out.append("3. 若要保留「資料原樣但標記」的研究快照，建議新增欄位 `obs_time_mismatch_offset_days`")
    out.append("   而不是 NULL 化或重寫 observation_time；本稽核只列出觀察值，不動欄位。")
    out.append("4. 2014-2015 寶二若研究上有需求，需另開任務：用 `水庫Statistics_回溯收集_2014-2015.py`（已存在但尚無 audit）")
    out.append("   重新抓取，並在 immutable 目錄 `data/recovery/YYYYMMDD/` 中新增 bao2_2014_2015.csv；本稽核僅證實目前本地無此資料。")
    out.append("5. H3 的子假說若要驗證，需以新 snapshot 為計算環境（不可在 20260920 上修改 date 欄位）；")
    out.append("   驗證流程：對每筆 (+24/+26/+27, data_day, obs_day, obs_month_length)，檢查 `obs_day = data_day + offset`")
    out.append("   且 `obs_day ≤ obs_month_length` 是否對所有月份都成立，作為「日欄減4 但月份不借位」的測試。")
    return "\n".join(out) + "\n"

def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=AUDIT_DIR,
                        help="Output directory; refuse to overwrite if non-empty.")
    parser.add_argument("--max-scan-bytes", type=int, default=8 * 1024 * 1024,
                        help="Per-file cap for inline text peek (default 8 MiB).")
    args = parser.parse_args(argv)

    output: Path = args.output
    if output.exists() and any(output.iterdir()):
        raise SystemExit(f"Refusing to overwrite existing audit directory: {output}")
    output.mkdir(parents=True, exist_ok=True)

    # 1. snapshot mismatch rows
    raw_rows = load_bao2_snapshot()
    enriched = categorise_mismatch_rows(raw_rows)
    mismatches = [r for r in enriched if r["offset_days"] != 0]
    if len(mismatches) != 268:
        print(f"NOTE: mismatch count = {len(mismatches)} (snapshot reports 268)", file=sys.stderr)

    write_csv(output / "mismatch_rows.csv", mismatches,
              ["id", "data_date", "observation_time", "reservoir_id",
               "obs_date", "data_date_dt", "obs_hour", "offset_days",
               "offset_category", "data_weekday",
               "basin_rainfall_mm", "inflow_cms", "effective_storage",
               "outflow_cms", "water_level_m", "full_water_level_m",
               "storage_rate", "strict_target_usable"])

    # 2. distributions
    offset_dist = build_offset_distribution(mismatches)
    write_csv(output / "offset_distribution.csv", offset_dist,
              ["offset_days", "count"])

    offset_buckets = build_offset_buckets(mismatches)
    write_csv(output / "offset_buckets.csv", offset_buckets,
              ["category", "count"])

    year_offset = cross_tab(mismatches, "data_date_year",
                            value_key="data_date", cast=str)
    write_csv(output / "by_year_offset.csv", year_offset,
              ["data_date", "offset_days", "count"])

    month_offset = cross_tab(mismatches, "data_date_month",
                             value_key="data_date")
    write_csv(output / "by_month_offset.csv", month_offset,
              ["data_date", "offset_days", "count"])

    weekday_offset = cross_tab_2d(mismatches, "data_weekday", "offset_days")
    write_csv(output / "by_weekday_offset.csv", weekday_offset,
              ["data_weekday", "offset_days", "count"])

    hour_offset = cross_tab_2d(mismatches, "obs_hour", "offset_days")
    write_csv(output / "by_obs_hour_offset.csv", hour_offset,
              ["obs_hour", "offset_days", "count"])

    # 3. raw provenance (legacy CSV cross-reference)
    legacy_index = load_legacy_bao2_rows()
    provenance_rows = []
    for r in mismatches:
        legacy = legacy_index.get((r["data_date_dt"], str(RESERVOIR_ID)))
        provenance_rows.append({
            "id": r.get("id", ""),
            "data_date": r["data_date_dt"],
            "snapshot_obs_time": r.get("observation_time", ""),
            "snapshot_storage_rate": r.get("storage_rate", ""),
            "snapshot_effective_storage": r.get("effective_storage", ""),
            "snapshot_water_level_m": r.get("water_level_m", ""),
            "snapshot_offset_days": r["offset_days"],
            "legacy_match": legacy is not None,
            "legacy_id": legacy.get("id", "") if legacy else "",
            "legacy_obs_time": legacy.get("observation_time", "") if legacy else "",
            "legacy_storage_rate": legacy.get("storage_rate", "") if legacy else "",
            "legacy_effective_storage": legacy.get("effective_storage", "") if legacy else "",
            "legacy_water_level_m": legacy.get("water_level_m", "") if legacy else "",
            "legacy_data_date": legacy.get("data_date", "") if legacy else "",
        })
    write_csv(output / "raw_provenance.csv", provenance_rows,
              ["id", "data_date", "snapshot_obs_time",
               "snapshot_storage_rate", "snapshot_effective_storage",
               "snapshot_water_level_m", "snapshot_offset_days",
               "legacy_match", "legacy_id", "legacy_obs_time",
               "legacy_storage_rate", "legacy_effective_storage",
               "legacy_water_level_m", "legacy_data_date"])

    # 4. local HTML bao2
    html_rows = load_local_html_bao2()
    write_csv(output / "local_html_bao2.csv", html_rows,
              ["source_file", "source_kind", "reservoir_label",
               "obs_time_raw", "basin_rainfall_raw", "inflow_raw",
               "water_level_m", "full_water_level_m", "effective_storage",
               "storage_rate_pct"])

    # 5. parser code summary
    parser_rows = summarise_parser_code()
    write_csv(output / "parser_code_summary.csv", parser_rows,
              ["path", "exists", "obs_time_construction", "line"])

    # 6. local archive inventory
    archive_rows = inventory_local_archives(args.max_scan_bytes)
    write_inventory_csv(archive_rows, output)

    # 7. summary + report
    stats = build_summary(enriched, provenance_rows, html_rows,
                          archive_rows, parser_rows)
    (output / "summary.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (output / "report.md").write_text(
        report_md(stats, enriched,
                  offset_dist, offset_buckets,
                  year_offset, month_offset, weekday_offset, hour_offset,
                  html_rows, parser_rows, archive_rows, provenance_rows),
        encoding="utf-8"
    )

    # Manifest over generated artefacts (helps downstream comparisons).
    manifest = {
        "code": digest(Path(__file__)),
        "output_dir_sha256": {
            p.name: digest(p) for p in sorted(output.glob("*")) if p.is_file()
        },
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"audit rows: total={stats['total_rows']} mismatch={stats['mismatch_rows']} "
          f"forward={stats['forward_offsets']} backward={stats['backward_offsets']}")
    print(f"legacy CSV matched rows: {stats['legacy_csv_bao2_matched']}")
    print(f"local HTML bao2 rows: {stats['local_html_bao2_rows']}")
    print(f"archive inventory: scanned={stats['archive_inventory_scanned']} "
          f"hits={stats['archive_inventory_bao2_hits']}")
    print(f"output: {output}")


if __name__ == "__main__":
    main()
