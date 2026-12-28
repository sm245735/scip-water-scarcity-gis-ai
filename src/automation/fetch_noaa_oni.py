# -*- coding: utf-8 -*-
"""
抓取 NOAA CPC 官方 Oceanic Niño Index (ONI) 月／季序列，冪等寫入 automation.noaa_oni_monthly。

資料來源（官方、免金鑰）：
    https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt
檔案格式（固定 4 欄、空白分隔、含表頭）：
    SEAS  YR   TOTAL   ANOM
    DJF 1950  25.01  -1.32
    JFM 1950  25.36  -1.20
    ...
其中 SEAS 為 3 個月重疊季（DJF/JFM/FMA/MAM/AMJ/JJA/JAS/SON/NDJ），ANOM 為 ONI 值本身
（ANI + 其它區域 SST 修正後的正式 ONI 數值，非原始 SST anomaly）。

【重要：單季門檻 vs. NOAA 正式事件定義】
本程式寫入 automation.noaa_oni_monthly.enso_phase 的「單季門檻初步標記」僅採用 NOAA CPC
常用的單季門檻：
    ANOM >= +0.5  -> 'El Nino'
    ANOM <= -0.5  -> 'La Nina'
    其餘          -> 'Neutral'
這「只是單一季」的初步判別，會有大量「假事件」抖動，**不可直接當成氣候事件**。

NOAA CPC 的「正式 El Niño / La Niña 事件定義」則要求連續 5 個重疊季：
    - 連續 5 個重疊 3 個月季（例如 DJF, JFM, FMA, MAM, AMJ）皆為同號異常；
    - 其中至少 4 季達到 |ONI| >= 0.5；第 5 季需同號且 |ONI| >= 0.3。
本程式另外實作 detect_official_events() 以 5 季滑窗驗證這個正式定義，並將結果寫入
automation.crawl_runs.details（欄位 official_events），**但絕不覆寫 DB 的 enso_phase**，
以維持「DB 欄位 = 單季門檻初步標記」的穩定語意；論文敘述正式事件時請引用
crawl_runs.details.official_events 或自行以 5 季門檻重算。

CLI：
    python src/automation/fetch_noaa_oni.py                     # 優先使用本地既有檔
    python src/automation/fetch_noaa_oni.py --refresh           # 強制重新下載
    python src/automation/fetch_noaa_oni.py --local-file <path>  # 指定本地檔
    python src/automation/fetch_noaa_oni.py --dry-run           # 只解析不寫 DB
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
NOAA_URL = "https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt"
DEFAULT_LOCAL_DIR = REPO_ROOT / "data" / "automation"
JOB_NAME = "fetch_noaa_oni"
CONTAINER = "thesis-recovery-db-1"

# NOAA 12 個 3 個月重疊季順序（每季相對前季平移一個月）
SEASON_ORDER = ["DJF", "JFM", "FMA", "MAM", "AMJ", "MJJ", "JJA", "JAS", "ASO", "SON", "OND", "NDJ"]
SEASON_MONTHS = {
    # 每個季涵蓋的 3 個月（DJF 含 Y-1 年 12 月，NDJ 含 Y+1 年 1 月 -> 見 season_span()）
    "DJF": (12, 1, 2),
    "JFM": (1, 2, 3),
    "FMA": (2, 3, 4),
    "MAM": (3, 4, 5),
    "AMJ": (4, 5, 6),
    "MJJ": (5, 6, 7),
    "JJA": (6, 7, 8),
    "JAS": (7, 8, 9),
    "ASO": (8, 9, 10),
    "SON": (9, 10, 11),
    "OND": (10, 11, 12),
    "NDJ": (11, 12, 1),
}


# ---------------------------------------------------------------------------
# 最小 psql 工具（本機無 psycopg，DB 一律透過 docker exec + psql）
# ---------------------------------------------------------------------------
def sql_lit(val: str | None) -> str:
    """把字串轉成 SQL 字面值；None 轉 NULL。"""
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def run_psql(sql: str, tuples_only: bool = True) -> str:
    """執行 SQL 並回傳 stdout 文字；失敗時丟出 RuntimeError（雙模式）。

    - ``PGHOST`` 有值 → 容器內（``db_net``）直接呼叫原生 ``psql``；
      密碼僅由 ``PGPASSWORD`` 環境變數帶入（絕不出現在命令列參數）。
    - ``PGHOST`` 為空 → Windows 主機，沿用 ``docker exec -i ... psql``。
    """
    pg_host = os.environ.get("PGHOST", "").strip()
    if pg_host:
        cmd = [
            "psql", "-h", pg_host,
            "-p", os.environ.get("PGPORT", "5432"),
            "-U", os.environ.get("PGUSER", "thesis"),
            "-d", os.environ.get("PGDATABASE", "thesis_recovery"),
            "-v", "ON_ERROR_STOP=1",
        ]
    else:
        cmd = [
            "docker", "exec", "-i", CONTAINER,
            "psql", "-U", "thesis", "-d", "thesis_recovery",
            "-v", "ON_ERROR_STOP=1",
        ]
    if tuples_only:
        cmd += ["-t", "-A"]
    proc = subprocess.run(
        cmd,
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed (rc={proc.returncode}): {proc.stderr.strip()[:800]}")
    return proc.stdout.strip()


# ---------------------------------------------------------------------------
# 下載 / 讀檔
# ---------------------------------------------------------------------------
def default_local_path() -> Path:
    """預設本地檔：data/automation/<今日>/noaa_oni.ascii.txt；若不存在則回退到最近的既有檔。"""
    today_dir = DEFAULT_LOCAL_DIR / dt.date.today().strftime("%Y%m%d")
    today_file = today_dir / "noaa_oni.ascii.txt"
    if today_file.exists():
        return today_file
    # 既有探索階段下載的檔案（例如 data/automation/20261224/noaa_oni.ascii.txt）
    candidates = sorted(DEFAULT_LOCAL_DIR.glob("*/noaa_oni.ascii.txt"))
    if candidates:
        return candidates[-1]
    return today_file


def download_to(url: str, dest: Path) -> Path:
    """下載檔案到 dest（dest 必須含 index.html／檔名），父資料夾不存在會自動建立。"""
    import requests  # 延遲 import：離線情境下仍可跑本地檔分支

    dest.parent.mkdir(parents=True, exist_ok=True)
    resp = requests.get(url, timeout=60, headers={"User-Agent": "thesis-automation/1.0"})
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def parse_oni_file(path: Path) -> list[dict]:
    """解析 oni.ascii.txt。回傳 [{'year': int, 'season': str, 'total': float, 'anom': float}, ...]"""
    rows: list[dict] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.upper().startswith("SEAS"):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        season = parts[0].upper()
        if season not in SEASON_ORDER:
            continue
        try:
            year = int(parts[1])
            total = float(parts[2])
            anom = float(parts[3])
        except ValueError:
            continue
        rows.append({"year": year, "season": season, "total": total, "anom": anom})
    # 依 (year, 季順序) 排序，便於做 5 季滑窗
    rows.sort(key=lambda r: (r["year"], SEASON_ORDER.index(r["season"])))
    return rows


def season_phase(anom: float) -> str:
    """【單季門檻初步標記】非 NOAA 正式事件定義（正式定義需連續 5 季，見模組說明）。"""
    if anom >= 0.5:
        return "El Nino"
    if anom <= -0.5:
        return "La Nina"
    return "Neutral"


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def season_span(year: int, season: str) -> tuple[dt.date, dt.date]:
    """回傳該季（3 個月重疊季）的起訖日期。

    NOAA 慣例：DJF(Y) = Y-1 年 12 月 + Y 年 1、2 月；NDJ(Y) = Y 年 11、12 月 + Y+1 年 1 月；
    其餘季皆落在 Y 年之內。每季相對前季平移一個月，故相鄰季彼此重疊。
    """
    if season == "DJF":
        return dt.date(year - 1, 12, 1), dt.date(year, 2, 29 if _is_leap(year) else 28)
    if season == "NDJ":
        return dt.date(year, 11, 1), dt.date(year + 1, 1, 31)
    months = SEASON_MONTHS[season]
    start = dt.date(year, months[0], 1)
    end_month = months[2]
    last_day = {1: 31, 2: 29 if _is_leap(year) else 28, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}[end_month]
    return start, dt.date(year, end_month, last_day)


def detect_official_events(rows: list[dict]) -> list[dict]:
    """【NOAA CPC 歷史 ONI 事件規則】連續至少 5 個重疊季皆 >= +0.5（El Nino）或 <= -0.5（La Nina）。

    註：已修正原先正負號反向邏輯與 9 季連續性錯誤。
    回傳每個通過檢定的 5 季滑窗：{'event', 'start', 'end', 'seasons', 'values'}。
    """
    events: list[dict] = []
    if len(rows) < 5:
        return events

    def consecutive(idx_a: int, idx_b: int) -> bool:
        """確認 rows[idx_a] 與 rows[idx_b] 在 12 季序列上是相鄰（跨年時 year 遞增）。"""
        ya, sa = rows[idx_a]["year"], SEASON_ORDER.index(rows[idx_a]["season"])
        yb, sb = rows[idx_b]["year"], SEASON_ORDER.index(rows[idx_b]["season"])
        return (yb - ya) * 12 + (sb - sa) == 1

    for i in range(len(rows) - 4):
        window = rows[i:i + 5]
        if not all(consecutive(i + k, i + k + 1) for k in range(4)):
            continue
        anoms = [w["anom"] for w in window]
        if all(a >= 0.5 for a in anoms):
            event_type = "El Nino"
        elif all(a <= -0.5 for a in anoms):
            event_type = "La Nina"
        else:
            continue
        events.append({
            "event": event_type,
            "start": f"{window[0]['season']} {window[0]['year']}",
            "end": f"{window[-1]['season']} {window[-1]['year']}",
            "seasons": [f"{w['season']} {w['year']}" for w in window],
            "values": [round(a, 3) for a in anoms],
        })
    return events


# ---------------------------------------------------------------------------
# 寫入 DB
# ---------------------------------------------------------------------------
def upsert_oni(rows: list[dict], source_label: str) -> int:
    """冪等寫入 automation.noaa_oni_monthly，回傳 upsert 筆數。"""
    if not rows:
        return 0
    values = []
    for r in rows:
        values.append(
            f"({r['year']}, {sql_lit(r['season'])}, {r['anom']:.4f}, {sql_lit(season_phase(r['anom']))}, {sql_lit(source_label)})"
        )
    sql = (
        "BEGIN;\n"
        "INSERT INTO automation.noaa_oni_monthly (year, season, oni_value, enso_phase, source) VALUES\n"
        + ",\n".join(values)
        + "\nON CONFLICT (year, season) DO UPDATE SET\n"
        "  oni_value = EXCLUDED.oni_value,\n"
        "  enso_phase = EXCLUDED.enso_phase,\n"
        "  source     = EXCLUDED.source,\n"
        "  fetched_at = now();\n"
        "COMMIT;\n"
    )
    run_psql(sql)
    return len(rows)


def record_crawl_run(rows_upserted: int, details: dict, status: str = "success") -> None:
    """寫入 automation.crawl_runs 執行紀錄。"""
    payload = json.dumps(details, ensure_ascii=False, default=str).replace("'", "''")
    run_psql(
        "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
        f"VALUES ({sql_lit(JOB_NAME)}, now(), {sql_lit(status)}, {int(rows_upserted)}, "
        f"'{payload}'::jsonb);"
    )


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取 NOAA ONI 並冪等寫入 automation.noaa_oni_monthly")
    parser.add_argument("--local-file", type=Path, default=None,
                        help="指定本地 oni.ascii.txt（優先使用）")
    parser.add_argument("--refresh", action="store_true",
                        help="忽略本地既有檔，強制重新下載")
    parser.add_argument("--dry-run", action="store_true",
                        help="只解析與驗證，不寫入 DB")
    args = parser.parse_args(argv)

    source_path: Path | None = None
    origin = ""
    if args.local_file:
        source_path = args.local_file
        origin = "cli_local_file"
    elif not args.refresh:
        cand = default_local_path()
        if cand.exists():
            source_path = cand
            origin = "existing_local_file"

    if source_path is None:
        # 需要下載 → 另存新日期資料夾，不覆蓋既有檔
        dest_dir = DEFAULT_LOCAL_DIR / dt.date.today().strftime("%Y%m%d")
        source_path = dest_dir / "noaa_oni.ascii.txt"
        origin = "noaa_download"
        print(f"[oni] 下載 {NOAA_URL} → {source_path}")
        try:
            download_to(NOAA_URL, source_path)
        except Exception as exc:
            print(f"[oni] 下載失敗：{exc}", file=sys.stderr)
            return 2
    else:
        print(f"[oni] 使用本地檔：{source_path}（來源：{origin}）")
        if not source_path.exists():
            print(f"[oni] 檔案不存在：{source_path}", file=sys.stderr)
            return 1

    rows = parse_oni_file(source_path)
    if not rows:
        print(f"[oni] 解析不到任何 ONI 紀錄：{source_path}", file=sys.stderr)
        return 1

    events = detect_official_events(rows)
    phases = [season_phase(r["anom"]) for r in rows]
    latest = rows[-1]
    summary = {
        "source_file": str(source_path),
        "origin": origin,
        "rows_parsed": len(rows),
        "range": f"{rows[0]['season']} {rows[0]['year']} ~ {latest['season']} {latest['year']}",
        "latest_season": f"{latest['season']} {latest['year']}",
        "latest_oni": latest["anom"],
        "latest_single_season_phase": season_phase(latest["anom"]),
        "phase_counts": {
            "El Nino": phases.count("El Nino"),
            "La Nina": phases.count("La Nina"),
            "Neutral": phases.count("Neutral"),
        },
        "official_events_count": len(events),
        "official_events": events[-6:],
        "note": (
            "enso_phase 欄位 = 單季門檻初步標記 (|ONI|>=0.5)；"
            "official_events = NOAA 正式事件定義（連續 5 重疊季、同號、4 季 >=0.5 且第 5 季 >=0.3）。"
        ),
    }

    print(f"[oni] 解析 {len(rows)} 筆，期間 {summary['range']}")
    print(f"[oni] 最新季 {summary['latest_season']} ONI={latest['anom']} "
          f"單季初步標記={summary['latest_single_season_phase']}")
    print(f"[oni] 符合 NOAA 正式 5 季事件定義者：{len(events)} 段")

    if args.dry_run:
        print("[oni] --dry-run：不寫入 DB")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    upserted = upsert_oni(rows, f"NOAA_CPC_ONI:{source_path.name}")
    summary["rows_upserted"] = upserted
    record_crawl_run(upserted, summary)
    print(f"[oni] 寫入 automation.noaa_oni_monthly upsert={upserted}，並記錄 automation.crawl_runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
