# -*- coding: utf-8 -*-
"""
匯入 CQD/reservoir 公開參考資料「週參考觀測點」，並與既有官方日資料交叉驗證。

資料來源：
    public/reservoir-history/{year}.tsv （已下載副本於 data/automation/<日期>/cqd_reservoir_history/）
    欄位無表頭，以 Tab 分隔：水庫名稱 / 有效容量 / 有效蓄水量 / 日期
    每年的 1、8、15、22 日各一筆，約每年 48 筆真實官方衍生參考點。

【設計原則 — 絕不內插】
這些是「週參考觀測點」，不是逐日資料。本程式：
  1. 只寫入獨立表 automation.bao2_reservoir_weekly_ref；
  2. 絕不寫入 public.reservoir_daily 或 automation.bao2_reservoir_daily（避免污染既有表）；
  3. 絕不內插成假逐日序列；
  4. 另以唯讀方式比對 public.reservoir_daily 中相同日期的寶二蓄水率，
     計算 MAE (pp) / Max Abs Diff (pp) / 筆數，輸出至
     data/automation/<日期>/cqd_cross_validation.json。

【數值單位與計算】
TSV 的「有效容量 / 有效蓄水量」單位為萬 m³，與水利署 API 的 EffectiveCapacity /
EffectiveStorage 同單位。蓄水率採：
    storage_rate_pct = min(100.0, effective_storage / effective_capacity * 100.0)
原始未截斷的計算值另外保留於 JSON 稽核報告（raw_ratio_pct）。

CLI：
    python src/automation/import_cqd_weekly_ref.py            # 匯入 + 交叉驗證
    python src/automation/import_cqd_weekly_ref.py --dry-run  # 只解析不寫 DB
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CQD_HISTORY_DIR = REPO_ROOT / "data" / "automation" / "20261224" / "cqd_reservoir_history"
OUTPUT_DIR = REPO_ROOT / "data" / "automation" / "20261224"
CROSS_VALIDATION_JSON = OUTPUT_DIR / "cqd_cross_validation.json"
BAO2_NAME = "寶山第二水庫"
JOB_NAME = "import_cqd_weekly_ref"
CONTAINER = "thesis-recovery-db-1"

CREATE_TABLE_SQL = """
CREATE SCHEMA IF NOT EXISTS automation;
CREATE TABLE IF NOT EXISTS automation.bao2_reservoir_weekly_ref (
    obs_date DATE PRIMARY KEY,
    reservoir_name TEXT,
    effective_capacity DOUBLE PRECISION,
    effective_storage DOUBLE PRECISION,
    storage_rate_pct DOUBLE PRECISION,
    source TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def sql_lit(val: str | None) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def num_lit(val) -> str:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "NULL"
    if f != f or f in (float("inf"), float("-inf")):
        return "NULL"
    return repr(round(f, 6))


def run_psql(sql: str) -> str:
    host = os.environ.get("PGHOST", "").strip()
    if host:
        cmd = [
            "psql", "-h", host, "-p", os.environ.get("PGPORT") or "5432",
            "-U", os.environ.get("PGUSER") or "thesis",
            "-d", os.environ.get("PGDATABASE") or "thesis_recovery",
        ]
    else:
        cmd = ["docker", "exec", "-i", CONTAINER, "psql", "-U", "thesis", "-d", "thesis_recovery"]
    cmd.extend(["-v", "ON_ERROR_STOP=1", "-t", "-A"])
    proc = subprocess.run(
        cmd, input=sql, text=True, encoding="utf-8",
        capture_output=True, timeout=120, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed (rc={proc.returncode}): {proc.stderr.strip()[:800]}")
    return proc.stdout.strip()


# ---------------------------------------------------------------------------
# 解析 TSV
# ---------------------------------------------------------------------------
def parse_tsv(path: Path) -> list[dict]:
    """解析單一年度 TSV，取出寶山第二水庫的週參考觀測點。"""
    out: list[dict] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for raw in text.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t")
        if len(parts) < 4:
            continue
        name = parts[0].strip()
        if name != BAO2_NAME:
            continue
        try:
            capacity = float(parts[1].strip())
            storage = float(parts[2].strip())
            obs_date = parts[3].strip()[:10]
            dt.date.fromisoformat(obs_date)
        except (ValueError, TypeError):
            continue
        raw_ratio = (storage / capacity * 100.0) if (capacity and capacity > 0) else None
        # 負值或明顯超界（如 2018-12-01 的 -239601%）隔離為 None，絕不靜默寫入正式欄位
        if raw_ratio is None or raw_ratio < 0 or raw_ratio > 120:
            rate = None
        else:
            rate = min(100.0, raw_ratio)
        out.append({
            "obs_date": obs_date,
            "reservoir_name": name,
            "effective_capacity": capacity,
            "effective_storage": storage,
            "storage_rate_pct": rate,
            "raw_ratio_pct": raw_ratio,
            "source": f"CQD_reservoir:{path.name}",
        })
    return out


def load_all(history_dir: Path) -> tuple[list[dict], list[str]]:
    """載入目錄下所有年度 TSV；回傳 (觀測點清單, 已處理檔名清單)。"""
    records: list[dict] = []
    used: list[str] = []
    if not history_dir.exists():
        return records, used
    for path in sorted(history_dir.glob("*.tsv")):
        rows = parse_tsv(path)
        if rows:
            records.extend(rows)
            used.append(path.name)
    # 依日期去重（同年可能有多個來源檔），保留最後讀到者
    dedup: dict[str, dict] = {}
    for r in records:
        dedup[r["obs_date"]] = r
    return sorted(dedup.values(), key=lambda r: r["obs_date"]), used


# ---------------------------------------------------------------------------
# 交叉驗證（唯讀 public.reservoir_daily）
# ---------------------------------------------------------------------------
def fetch_public_storage_rates(dates: list[str]) -> dict[str, float]:
    """唯讀取得 public.reservoir_daily 中寶二在各日期的 storage_rate。"""
    if not dates:
        return {}
    in_list = ",".join(sql_lit(d) for d in dates)
    sql = (
        "SELECT rd.data_date::text, rd.storage_rate::float8 "
        "FROM public.reservoir_daily rd "
        "JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id "
        f"WHERE r.reservoir_name LIKE '%寶山第二%' AND rd.data_date::text IN ({in_list});"
    )
    out = run_psql(sql)
    result: dict[str, float] = {}
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) == 2:
            try:
                result[parts[0]] = float(parts[1])
            except ValueError:
                continue
    return result


def cross_validate(records: list[dict]) -> dict:
    """比對 CQD 週參考點與 public.reservoir_daily 同日期蓄水率，計算誤差統計。"""
    dates = [r["obs_date"] for r in records]
    public_rates = fetch_public_storage_rates(dates)

    comparisons: list[dict] = []
    for r in records:
        pub = public_rates.get(r["obs_date"])
        if pub is None or r["storage_rate_pct"] is None:
            continue
        diff = r["storage_rate_pct"] - pub
        comparisons.append({
            "obs_date": r["obs_date"],
            "cqd_storage_rate_pct": round(r["storage_rate_pct"], 4),
            "db_storage_rate_pct": round(pub, 4),
            "diff_pp": round(diff, 4),
            "abs_diff_pp": round(abs(diff), 4),
            "raw_ratio_pct": round(r["raw_ratio_pct"], 4) if r["raw_ratio_pct"] is not None else None,
        })

    abs_diffs = [c["abs_diff_pp"] for c in comparisons]
    mae = round(sum(abs_diffs) / len(abs_diffs), 4) if abs_diffs else None
    max_abs = round(max(abs_diffs), 4) if abs_diffs else None
    signed = [c["diff_pp"] for c in comparisons]
    bias = round(sum(signed) / len(signed), 4) if signed else None

    years = sorted({c["obs_date"][:4] for c in comparisons})
    by_year: dict[str, dict] = {}
    for y in years:
        sub = [c for c in comparisons if c["obs_date"].startswith(y)]
        ad = [c["abs_diff_pp"] for c in sub]
        by_year[y] = {
            "n": len(sub),
            "mae_pp": round(sum(ad) / len(ad), 4) if ad else None,
            "max_abs_diff_pp": round(max(ad), 4) if ad else None,
        }

    return {
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(),
        "purpose": "CQD 週參考觀測點 vs public.reservoir_daily 同日期寶二蓄水率（唯讀比對，不寫入既有表）",
        "unit": "percentage point (pp)",
        "cqd_reference_points": len(records),
        "matched_pairs": len(comparisons),
        "unmatched_dates": sorted(set(dates) - set(public_rates.keys())),
        "mae_pp": mae,
        "max_abs_diff_pp": max_abs,
        "mean_signed_diff_pp": bias,
        "by_year": by_year,
        "comparisons": comparisons,
        "interpretation": (
            "CQD 為公開參考資料的週觀測點，與官方逐日資料之間的差異來自（a）官方修訂與版本差異、"
            "(b) 取樣時點差異。MAE 可作為『以週參考點近似官方日資料』的誤差上界，"
            "亦即不內插時可容忍的替代資料誤差量級。"
        ),
    }


# ---------------------------------------------------------------------------
# 寫入
# ---------------------------------------------------------------------------
def upsert_weekly_ref(records: list[dict]) -> int:
    if not records:
        return 0
    values = [
        f"({sql_lit(r['obs_date'])}::date, {sql_lit(r['reservoir_name'])}, {num_lit(r['effective_capacity'])}, "
        f"{num_lit(r['effective_storage'])}, {num_lit(r['storage_rate_pct'])}, {sql_lit(r['source'])})"
        for r in records
    ]
    sql = (
        "BEGIN;\n"
        "INSERT INTO automation.bao2_reservoir_weekly_ref "
        "(obs_date, reservoir_name, effective_capacity, effective_storage, storage_rate_pct, source) VALUES\n"
        + ",\n".join(values)
        + "\nON CONFLICT (obs_date) DO UPDATE SET\n"
        "  reservoir_name = EXCLUDED.reservoir_name,\n"
        "  effective_capacity = EXCLUDED.effective_capacity,\n"
        "  effective_storage = EXCLUDED.effective_storage,\n"
        "  storage_rate_pct = EXCLUDED.storage_rate_pct,\n"
        "  source = EXCLUDED.source,\n"
        "  fetched_at = now();\n"
        "COMMIT;\n"
    )
    run_psql(sql)
    return len(records)


def record_crawl_run(rows_upserted: int, details: dict, status: str = "success") -> None:
    payload = json.dumps(details, ensure_ascii=False, default=str).replace("'", "''")
    run_psql(
        "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
        f"VALUES ({sql_lit(JOB_NAME)}, now(), {sql_lit(status)}, {int(rows_upserted)}, '{payload}'::jsonb);"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="匯入 CQD 週參考觀測點並與官方日資料交叉驗證")
    parser.add_argument("--history-dir", type=Path, default=CQD_HISTORY_DIR, help="CQD TSV 來源目錄")
    parser.add_argument("--dry-run", action="store_true", help="只解析與驗證，不寫入 DB")
    args = parser.parse_args(argv)

    records, used_files = load_all(args.history_dir)
    if not records:
        print(f"[cqd] 找不到可用的寶二週參考點：{args.history_dir}", file=sys.stderr)
        return 1

    print(f"[cqd] 來源檔：{', '.join(used_files)}")
    print(f"[cqd] 週參考觀測點 {len(records)} 筆，期間 {records[0]['obs_date']} ~ {records[-1]['obs_date']}")

    cv: dict = {}
    try:
        cv = cross_validate(records)
    except Exception as exc:
        cv = {"error": f"cross_validation_failed: {exc}"}
        print(f"[cqd] 交叉驗證失敗：{exc}", file=sys.stderr)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    CROSS_VALIDATION_JSON.write_text(json.dumps(cv, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[cqd] 交叉驗證報告：{CROSS_VALIDATION_JSON}")
    if cv.get("matched_pairs") is not None:
        print(f"[cqd] 可比對 {cv['matched_pairs']} 組，MAE={cv['mae_pp']} pp，"
              f"MaxAbsDiff={cv['max_abs_diff_pp']} pp")

    audit = {
        "history_dir": str(args.history_dir),
        "files": used_files,
        "records": len(records),
        "date_range": [records[0]["obs_date"], records[-1]["obs_date"]],
        "cross_validation_summary": {
            "matched_pairs": cv.get("matched_pairs"),
            "mae_pp": cv.get("mae_pp"),
            "max_abs_diff_pp": cv.get("max_abs_diff_pp"),
        },
        "audit_report": str(CROSS_VALIDATION_JSON),
        "note": "僅寫入 automation.bao2_reservoir_weekly_ref，未觸碰 public.reservoir_daily 與 automation.bao2_reservoir_daily。",
    }

    if args.dry_run:
        print("[cqd] --dry-run：不寫入 DB")
        print(json.dumps(audit, ensure_ascii=False, indent=2))
        return 0

    run_psql(CREATE_TABLE_SQL)
    upserted = upsert_weekly_ref(records)
    audit["rows_upserted"] = upserted
    record_crawl_run(upserted, audit)
    print(f"[cqd] 寫入 automation.bao2_reservoir_weekly_ref upsert={upserted}，並記錄 automation.crawl_runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
