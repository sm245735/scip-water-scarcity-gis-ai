# -*- coding: utf-8 -*-
"""
抓取經濟部水利署「寶二水庫」最新水情日報，冪等寫入 automation.bao2_reservoir_daily。

官方來源（皆為公開 JSON API，無 anti-bot，已實測回傳 200 OK 乾淨 JSON）：
    主來源（昨日日報）：
        https://fhy.wra.gov.tw/OpenApiv3/v2/Reservoir/Daily
    備援（即時水情 RealTime）：
        https://fhy.wra.gov.tw/Api/v2/Reservoir/Info/RealTime
必要 Header：
    apikey : 公開 API 金鑰（水利署官方文件提供）
    Referer: https://fhy.wra.gov.tw/fhyv2/monitor/reservoir
寶二水庫 StationNo == "10405"。

【重要限制】2026 年中官方改版後，僅提供「即時」與「昨日日報」兩種查詢，
已無任意歷史日期查詢介面。因此本程式每次執行最多取得 1～2 個最新觀測點，
歷史序列須靠每日排程累積，或引用既有 recovery 資料。

解析對應：
    obs_date         <- Time[:10]
    water_level      <- WaterLevel / WaterLevelElevation（該 API 未提供時為 NULL）
    effective_storage<- EffectiveStorage
    effective_capacity<- EffectiveCapacity
    storage_rate     <- PercentageOfStorage
    inflow           <- InflowTotal
    outflow          <- OutflowTotal
    rainfall         <- AccumulatedRainfall
    raw_obs_time     <- Time

CLI：
    python src/automation/fetch_bao2_wra.py              # 抓取並寫 DB
    python src/automation/fetch_bao2_wra.py --dry-run    # 只驗證解析，不寫 DB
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
DAILY_URL = "https://fhy.wra.gov.tw/OpenApiv3/v2/Reservoir/Daily"
REALTIME_URL = "https://fhy.wra.gov.tw/Api/v2/Reservoir/Info/RealTime"
REFERER = "https://fhy.wra.gov.tw/fhyv2/monitor/reservoir"
API_KEY = "d6dd3cd4-493f-43a3-92b1-8b2db217da96"
BAO2_STATION = "10405"
BAO2_NAME = "寶山第二水庫"
JOB_NAME = "fetch_bao2_wra"
CONTAINER = "thesis-recovery-db-1"
RAW_DIR = REPO_ROOT / "data" / "automation"


def sql_lit(val: str | None) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def num_lit(val) -> str:
    """數值轉 SQL 字面值；無法解析或 None 一律給 NULL（避免 NaN 污染 DB）。"""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "NULL"
    if f != f or f in (float("inf"), float("-inf")):
        return "NULL"
    return repr(round(f, 6))


def run_psql(sql: str) -> str:
    """執行 SQL 並回傳 stdout（雙模式）。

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
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
    else:
        cmd = [
            "docker", "exec", "-i", CONTAINER,
            "psql", "-U", "thesis", "-d", "thesis_recovery",
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
    proc = subprocess.run(
        cmd, input=sql, text=True, encoding="utf-8",
        capture_output=True, timeout=120, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed (rc={proc.returncode}): {proc.stderr.strip()[:800]}")
    return proc.stdout.strip()


def http_get_json(url: str, timeout: int = 60):
    """GET JSON；回傳 (payload_dict, http_status)。"""
    import requests

    headers = {
        "apikey": API_KEY,
        "Referer": REFERER,
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 thesis-automation/1.0",
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json(), resp.status_code


def extract_rows(payload) -> list[dict]:
    """水利署回應格式為 {'UpdataTime': ..., 'Data': [ {...}, ... ]}，亦有直接回傳 list 的情況。"""
    if isinstance(payload, dict):
        for key in ("Data", "data", "DataList", "Records"):
            if isinstance(payload.get(key), list):
                return [r for r in payload[key] if isinstance(r, dict)]
        if any(k in payload for k in ("StationNo", "Time")):
            return [payload]
        return []
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    return []


def parse_bao2(row: dict) -> dict | None:
    """由單筆 API 紀錄解析成 DB 欄位；缺少 StationNo/Time 時回傳 None。"""
    if str(row.get("StationNo", "")).strip() != BAO2_STATION:
        return None
    raw_time = str(row.get("Time") or "").strip()
    if len(raw_time) < 10:
        return None
    obs_date = raw_time[:10]

    def pick(*keys):
        for k in keys:
            if k in row and row[k] is not None:
                return row[k]
        return None

    water_level = pick("WaterLevel", "WaterLevelElevation", "Elevation", "WaterLevelM")
    return {
        "obs_date": obs_date,
        "station_no": BAO2_STATION,
        "reservoir_name": BAO2_NAME,
        "water_level": water_level,
        "effective_storage": pick("EffectiveStorage"),
        "effective_capacity": pick("EffectiveCapacity"),
        "storage_rate": pick("PercentageOfStorage"),
        "inflow": pick("InflowTotal"),
        "outflow": pick("OutflowTotal"),
        "rainfall": pick("AccumulatedRainfall"),
        "raw_obs_time": raw_time,
        "source": "WRA_FHY_OpenApiv3_Reservoir_Daily",
    }


def save_raw_copy(payload, url: str, status: int) -> Path:
    """保存原始 JSON 副本（帶時間戳，不覆蓋既有檔）。"""
    ts = dt.datetime.now()
    day_dir = RAW_DIR / ts.strftime("%Y%m%d")
    raw_dir = day_dir / "wra_daily_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    stem = "wra_daily" if "OpenApiv3" in url else "wra_realtime"
    path = raw_dir / f"{stem}_{ts.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(
        json.dumps(
            {"fetched_at": ts.isoformat(), "url": url, "http_status": status, "payload": payload},
            ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def upsert_daily(rec: dict) -> None:
    """冪等寫入 automation.bao2_reservoir_daily（衝突時以新觀測值覆蓋）。"""
    sql = (
        "BEGIN;\n"
        "INSERT INTO automation.bao2_reservoir_daily (obs_date, station_no, reservoir_name, water_level, "
        "effective_storage, effective_capacity, storage_rate, inflow, outflow, rainfall, raw_obs_time, source, fetched_at) "
        f"VALUES ({sql_lit(rec['obs_date'])}::date, {sql_lit(rec['station_no'])}, {sql_lit(rec['reservoir_name'])}, "
        f"{num_lit(rec['water_level'])}, {num_lit(rec['effective_storage'])}, {num_lit(rec['effective_capacity'])}, "
        f"{num_lit(rec['storage_rate'])}, {num_lit(rec['inflow'])}, {num_lit(rec['outflow'])}, {num_lit(rec['rainfall'])}, "
        f"{sql_lit(rec['raw_obs_time'])}, {sql_lit(rec['source'])}, now())\n"
        "ON CONFLICT (obs_date) DO UPDATE SET\n"
        "  station_no = EXCLUDED.station_no,\n"
        "  reservoir_name = EXCLUDED.reservoir_name,\n"
        "  water_level = EXCLUDED.water_level,\n"
        "  effective_storage = EXCLUDED.effective_storage,\n"
        "  effective_capacity = EXCLUDED.effective_capacity,\n"
        "  storage_rate = EXCLUDED.storage_rate,\n"
        "  inflow = EXCLUDED.inflow,\n"
        "  outflow = EXCLUDED.outflow,\n"
        "  rainfall = EXCLUDED.rainfall,\n"
        "  raw_obs_time = EXCLUDED.raw_obs_time,\n"
        "  source = EXCLUDED.source,\n"
        "  fetched_at = now();\n"
        "COMMIT;\n"
    )
    run_psql(sql)


def record_crawl_run(rows_upserted: int, details: dict, status: str = "success") -> None:
    payload = json.dumps(details, ensure_ascii=False, default=str).replace("'", "''")
    run_psql(
        "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
        f"VALUES ({sql_lit(JOB_NAME)}, now(), {sql_lit(status)}, {int(rows_upserted)}, '{payload}'::jsonb);"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取寶二水庫最新水情日報並冪等寫入 automation.bao2_reservoir_daily")
    parser.add_argument("--dry-run", action="store_true", help="只抓取與驗證解析，不寫入 DB")
    parser.add_argument("--no-fallback", action="store_true", help="停用即時水情備援來源")
    args = parser.parse_args(argv)

    attempts: list[dict] = []
    rec: dict | None = None
    raw_path: Path | None = None

    sources = [("daily", DAILY_URL, "WRA_FHY_OpenApiv3_Reservoir_Daily")]
    if not args.no_fallback:
        sources.append(("realtime", REALTIME_URL, "WRA_FHY_Api_v2_Reservoir_Info_RealTime"))

    for kind, url, src_label in sources:
        try:
            payload, status = http_get_json(url)
        except Exception as exc:
            attempts.append({"source": kind, "url": url, "ok": False, "error": str(exc)[:300]})
            print(f"[bao2] {kind} 來源失敗：{exc}", file=sys.stderr)
            continue

        rows = extract_rows(payload)
        parsed = None
        for row in rows:
            parsed = parse_bao2(row)
            if parsed:
                break
        if parsed:
            parsed["source"] = src_label
            rec = parsed
            raw_path = save_raw_copy(payload, url, status)
            attempts.append({"source": kind, "url": url, "ok": True, "http_status": status,
                             "rows_in_payload": len(rows), "raw_copy": str(raw_path)})
            print(f"[bao2] 使用來源 {kind}（HTTP {status}），payload 共 {len(rows)} 筆")
            break
        attempts.append({"source": kind, "url": url, "ok": True, "http_status": status,
                         "rows_in_payload": len(rows), "error": "payload 中未找到 StationNo=10405"})
        print(f"[bao2] {kind} 來源無寶二資料，嘗試下一個來源")

    if rec is None:
        print("[bao2] 所有來源都無法取得寶二水庫紀錄", file=sys.stderr)
        if not args.dry_run:
            record_crawl_run(0, {"attempts": attempts, "error": "no_bao2_record"}, status="failed")
        return 1

    print(f"[bao2] obs_date={rec['obs_date']} 蓄水率={rec['storage_rate']} "
          f"有效蓄水量={rec['effective_storage']} 有效容量={rec['effective_capacity']} "
          f"原始時間={rec['raw_obs_time']}")
    if raw_path:
        print(f"[bao2] 原始 JSON 副本：{raw_path}")

    details = {
        "obs_date": rec["obs_date"],
        "storage_rate": rec["storage_rate"],
        "effective_storage": rec["effective_storage"],
        "effective_capacity": rec["effective_capacity"],
        "raw_obs_time": rec["raw_obs_time"],
        "attempts": attempts,
        "raw_copy": str(raw_path) if raw_path else None,
    }

    if args.dry_run:
        print("[bao2] --dry-run：不寫入 DB")
        print(json.dumps(details, ensure_ascii=False, indent=2))
        return 0

    upsert_daily(rec)
    record_crawl_run(1, details)
    print("[bao2] 寫入 automation.bao2_reservoir_daily upsert=1，並記錄 automation.crawl_runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
