# -*- coding: utf-8 -*-
"""
回補 8 座科學園區關鍵水庫之「水利署官方歷史日報」，冪等寫入新表
automation.wra_reservoir_official_backfill。

【官方來源】
    POST https://fhy.wra.gov.tw/Disaster/api/ReservoirHistoryApi/GetComparision
    Header: User-Agent: Mozilla/5.0 / Content-Type: application/x-www-form-urlencoded
    Form  : ST_NO=10405,10401,10501,20101,20201,30502,30501,30503
            &StartDate=YYYY/MM/DD&EndDate=YYYY/MM/DD
    重要：此 API 為「兩日比對」——一次 POST 會同時回傳 StartDate 與 EndDate
          這 2 天的 8 座水庫資料（最多 16 列），並非回傳日期區間。

【8 座水庫對照】
    10405→23 寶山第二水庫 / 10401→22 寶山水庫 / 10501→49 永和山水庫 /
    20101→106 鯉魚潭水庫 / 20201→30 德基水庫 / 30502→39 曾文水庫 /
    30501→56 烏山頭水庫 / 30503→12 南化水庫

【欄位映射（精準）】
    obs_date          <- DATE[:10]
    raw_obs_time      <- DATE
    water_level_m     <- WaterLine
    effective_storage <- Capacity      （此 API 的 Capacity 為「有效蓄水量」萬 m³）
    storage_rate_pct  <- CapacityRate * 100.0（不截斷，另以 qc_flag 標註異常）
    basin_rainfall_mm <- Basin_Rain
    inflow_total      <- Inflow_Total
    outflow_total     <- Outflow_Total
    qc_flag：None→missing、<0→negative、>100→over_100、==0→zero_check、其餘→ok

【硬性限制】
    * 絕不修改 public.reservoir_daily 或任何既有表／既有檔案；只寫入本程式自建的新表。
    * 絕不存取 opendata.wra.gov.tw（/TSPD/）。
    * 原始回應逐批存檔於 data/automation/wra_backfill_20261227/raw/d1_d2.json，
      檔名存在即跳過（可斷點續傳）。
    * 禮貌延遲 0.35s；失敗最多重試 3 次（含指數退避）；HTTP 403/429 額外退避；
      連續 5 次失敗安全中止。
    * 本機 Python 3.14 無 psycopg2 → 一律以 subprocess 呼叫容器內 psql。

【CLI】
    python src/automation/fetch_wra_official_backfill.py --quarantine-dates
    python src/automation/fetch_wra_official_backfill.py --gap-2026
    python src/automation/fetch_wra_official_backfill.py --range 2014-01-01 2015-12-31
    python src/automation/fetch_wra_official_backfill.py --quarantine-dates --gap-2026
    python src/automation/fetch_wra_official_backfill.py --audit-only
    python src/automation/fetch_wra_official_backfill.py --recent-days 7 --skip-audit
    python src/automation/fetch_wra_official_backfill.py --recent-days 7 --dry-run
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[2]

API_URL = "https://fhy.wra.gov.tw/Disaster/api/ReservoirHistoryApi/GetComparision"
USER_AGENT = "Mozilla/5.0"
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"

STATIONS: dict[str, tuple[int, str]] = {
    "10405": (23, "寶山第二水庫"),
    "10401": (22, "寶山水庫"),
    "10501": (49, "永和山水庫"),
    "20101": (106, "鯉魚潭水庫"),
    "20201": (30, "德基水庫"),
    "30502": (39, "曾文水庫"),
    "30501": (56, "烏山頭水庫"),
    "30503": (12, "南化水庫"),
}
STATION_NO_LIST = ",".join(STATIONS.keys())
RESERVOIR_IDS = sorted({rid for rid, _ in STATIONS.values()})

OUT_DIR = REPO_ROOT / "data" / "automation" / "wra_backfill_20261227"
RAW_DIR = OUT_DIR / "raw"
AUDIT_PATH = OUT_DIR / "repair_audit_report.json"

QC_M2_DIR = REPO_ROOT / "data" / "automation" / "qc_m2"
QUARANTINE_CSV = QC_M2_DIR / "quarantine_list.csv"
CQD_DISCREPANCY_CSV = QC_M2_DIR / "cqd_discrepancies.csv"
CQD_TSV_DIR = REPO_ROOT / "data" / "automation" / "20261224" / "cqd_reservoir_history"

TABLE_NAME = "automation.wra_reservoir_official_backfill"
CONTAINER = "thesis-recovery-db-1"
DB_NAME = "thesis_recovery"
DB_USER = "thesis"
JOB_NAME = "fetch_wra_official_backfill"
SOURCE_LABEL = "fhy_wra_GetComparision"

POLITE_DELAY = 0.35
MAX_ATTEMPTS = 3
MAX_CONSECUTIVE_FAILURES = 5
DB_BATCH_SIZE = 100
HTTP_TIMEOUT = 60

REASON_QUARANTINE = "quarantine_repair"
REASON_GAP_2026 = "gap_2026"
REASON_RANGE = "range_backfill"
REASON_RECENT_DAILY = "recent_daily"
REASON_PRIORITY = {
    REASON_QUARANTINE: 0,
    REASON_GAP_2026: 1,
    REASON_RANGE: 2,
    REASON_RECENT_DAILY: 3,
}

TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8))
_SECRET_RE = re.compile(r"(password\s*[=:]\s*)(\S+)", re.IGNORECASE)

GAP_2026_START = dt.date(2026, 4, 15)
GAP_2026_END = dt.date(2026, 12, 26)

CREATE_TABLE_SQL = f"""
CREATE SCHEMA IF NOT EXISTS automation;
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    obs_date           DATE NOT NULL,
    station_no         TEXT NOT NULL,
    reservoir_id       INTEGER NOT NULL,
    reservoir_name     TEXT NOT NULL,
    raw_obs_time       TEXT,
    water_level_m      DOUBLE PRECISION,
    effective_storage  DOUBLE PRECISION,
    storage_rate_pct   DOUBLE PRECISION,
    basin_rainfall_mm  DOUBLE PRECISION,
    inflow_total       DOUBLE PRECISION,
    outflow_total      DOUBLE PRECISION,
    qc_flag            TEXT,
    backfill_reason    TEXT NOT NULL DEFAULT '',
    source             TEXT NOT NULL DEFAULT '{SOURCE_LABEL}',
    fetched_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (obs_date, station_no)
);
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS obs_date           DATE;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS station_no         TEXT;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS reservoir_id       INTEGER;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS reservoir_name     TEXT;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS raw_obs_time       TEXT;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS water_level_m      DOUBLE PRECISION;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS effective_storage  DOUBLE PRECISION;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS storage_rate_pct   DOUBLE PRECISION;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS basin_rainfall_mm  DOUBLE PRECISION;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS inflow_total       DOUBLE PRECISION;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS outflow_total      DOUBLE PRECISION;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS qc_flag            TEXT;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS backfill_reason    TEXT;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS source             TEXT;
ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS fetched_at         TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_wra_backfill_reason ON {TABLE_NAME} (backfill_reason);
CREATE INDEX IF NOT EXISTS idx_wra_backfill_res_date ON {TABLE_NAME} (reservoir_id, obs_date);
"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def sql_lit(val) -> str:
    if val is None:
        return "NULL"
    return "'" + str(val).replace("'", "''") + "'"


def num_lit(val) -> str:
    """數值轉 SQL 字面值；NaN / inf / 無法解析一律 NULL（避免污染 DB）。"""
    f = to_float(val)
    if f is None:
        return "NULL"
    return repr(round(f, 6))


def to_float(val) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    else:
        s = str(val).strip().replace(",", "")
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def normalize_date(raw) -> str | None:
    """把多種日期寫法正規化為 YYYY-MM-DD。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace(".", "-")
    s = s.split(" ")[0].split("T")[0]
    try:
        return dt.date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def normalize_name(raw) -> str:
    """水庫名稱正規化：去空白、統一全形、對應到 8 座官方名稱。"""
    s = str(raw or "").strip()
    s = s.replace("\u3000", "").replace(" ", "").replace("\t", "")
    s = "".join(ch for ch in s if not ch.isspace())
    alias = {
        "寶二水庫": "寶山第二水庫",
        "寶山第二": "寶山第二水庫",
        "寶山": "寶山水庫",
        "永和山": "永和山水庫",
        "鯉魚潭": "鯉魚潭水庫",
        "德基": "德基水庫",
        "曾文": "曾文水庫",
        "烏山頭": "烏山頭水庫",
        "南化": "南化水庫",
    }
    return alias.get(s, s)


NAME_TO_ID = {normalize_name(name): rid for rid, name in STATIONS.values()}
NAME_TO_STATION = {normalize_name(name): st for st, (_, name) in STATIONS.items()}


def read_csv_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def decode_text(path: Path) -> str:
    """TSV 編碼容錯：utf-8-sig → big5 → utf-8(replace)。"""
    data = path.read_bytes()
    for enc in ("utf-8-sig", "big5", "utf-8"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# DB 存取（純標準函式庫 + psql 雙軌）
# ---------------------------------------------------------------------------
def _redact(text: str | None) -> str:
    """遮蔽輸出中可能出現的密碼字樣，避免寫入 log / stdout。"""
    if not text:
        return ""
    return _SECRET_RE.sub(r"\1***", str(text))


def pg_config(env: dict | None = None) -> dict:
    """讀取 psql 連線設定；未設定時退回本專案預設值。"""
    env = os.environ if env is None else env
    return {
        "host": (env.get("PGHOST") or "").strip(),
        "port": (env.get("PGPORT") or "").strip() or "5432",
        "user": (env.get("PGUSER") or "").strip() or DB_USER,
        "db": (env.get("PGDATABASE") or "").strip() or DB_NAME,
    }


def build_psql_command(env: dict | None = None) -> list[str]:
    """依環境變數組出 psql 指令。

    * PGHOST 非空（容器內）→ 本機 psql，沿用 PGPASSWORD 環境變數（絕不落到指令列、不印出）
    * PGHOST 為空（宿主機）→ docker exec -i thesis-recovery-db-1 psql
    """
    cfg = pg_config(env)
    if cfg["host"]:
        return [
            "psql",
            "-h", cfg["host"],
            "-p", cfg["port"],
            "-U", cfg["user"],
            "-d", cfg["db"],
            "-v", "ON_ERROR_STOP=1",
            "-t", "-A",
        ]
    return [
        "docker", "exec", "-i", CONTAINER,
        "psql", "-U", DB_USER, "-d", DB_NAME,
        "-v", "ON_ERROR_STOP=1", "-t", "-A",
    ]


def run_psql(sql: str, timeout: int = 300) -> str:
    cmd = build_psql_command()
    proc = subprocess.run(
        cmd, input=sql, text=True, encoding="utf-8",
        capture_output=True, timeout=timeout, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"psql failed (rc={proc.returncode}): {_redact(proc.stderr.strip())[:900]}"
        )
    return proc.stdout.strip()


def psql_rows(sql: str) -> list[list[str]]:
    out = run_psql(sql)
    rows = []
    for line in out.splitlines():
        if line == "":
            continue
        rows.append(line.split("|"))
    return rows


# ---------------------------------------------------------------------------
# HTTP：抓取官方比對資料（可續傳）
# ---------------------------------------------------------------------------
def _post_comparison(start_date: dt.date, end_date: dt.date) -> tuple[int, str]:
    body = urllib.parse.urlencode({
        "ST_NO": STATION_NO_LIST,
        "StartDate": start_date.strftime("%Y/%m/%d"),
        "EndDate": end_date.strftime("%Y/%m/%d"),
    }).encode("utf-8")
    req = urllib.request.Request(
        API_URL,
        data=body,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": FORM_CONTENT_TYPE,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return int(getattr(resp, "status", 200) or 200), raw


def extract_rows(payload) -> list[dict]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("Data", "data", "DataList", "Records", "result"):
            if isinstance(payload.get(key), list):
                return [r for r in payload[key] if isinstance(r, dict)]
    return []


class CrawlState:
    def __init__(self) -> None:
        self.consecutive_failures = 0
        self.http_ok = 0
        self.http_retry = 0
        self.http_failed = 0
        self.cached_batches = 0
        self.rows_from_cache = 0
        self.rows_from_network = 0
        self.raw_files: list[str] = []

    def as_dict(self) -> dict:
        return {
            "http_ok": self.http_ok,
            "http_retried": self.http_retry,
            "http_failed": self.http_failed,
            "cached_batches": self.cached_batches,
            "rows_from_cache": self.rows_from_cache,
            "rows_from_network": self.rows_from_network,
            "raw_files_written": len(self.raw_files),
        }


def fetch_pair(d1: dt.date, d2: dt.date, state: CrawlState, force_refresh: bool = False) -> list[dict]:
    """取回 (d1, d2) 兩日的 8 庫官方資料；raw 檔存在則直接續傳重用。

    force_refresh=True 時忽略既有 raw 快取，強制重新 POST API（取得最新發布資料）。
    """
    raw_path = RAW_DIR / f"{d1.isoformat()}_{d2.isoformat()}.json"
    if raw_path.exists() and not force_refresh:
        try:
            cached = json.loads(raw_path.read_text(encoding="utf-8"))
            payload = cached.get("payload", cached) if isinstance(cached, dict) else cached
            rows = extract_rows(payload)
            state.cached_batches += 1
            state.rows_from_cache += len(rows)
            return rows
        except (OSError, ValueError) as exc:
            print(f"[wra] raw 檔毀損，將重新抓取：{raw_path.name} ({exc})", file=sys.stderr)
    elif force_refresh:
        print(f"[wra] 強制重抓 {d1} / {d2}（忽略既有 raw 快取，取最新發布資料）", file=sys.stderr)

    last_error = "unknown"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            time.sleep(POLITE_DELAY)
            status, raw = _post_comparison(d1, d2)
            payload = json.loads(raw)
            rows = extract_rows(payload)
            RAW_DIR.mkdir(parents=True, exist_ok=True)
            raw_path.write_text(
                json.dumps({
                    "fetched_at": now_iso(),
                    "url": API_URL,
                    "start_date": d1.isoformat(),
                    "end_date": d2.isoformat(),
                    "http_status": status,
                    "payload": payload,
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            state.raw_files.append(str(raw_path))
            state.http_ok += 1
            state.rows_from_network += len(rows)
            state.consecutive_failures = 0
            return rows
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            if exc.code in (403, 429):
                print(f"[wra] 收到 HTTP {exc.code}（{d1} / {d2}），額外退避後重試", file=sys.stderr)
                time.sleep(min(30.0, 3.0 * (2 ** attempt)) + random.uniform(0, 1.5))
            else:
                time.sleep(min(20.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.0))
        except urllib.error.URLError as exc:
            last_error = f"URLError: {exc.reason}"
            time.sleep(min(20.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.0))
        except (ValueError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(min(20.0, 2.0 * (2 ** (attempt - 1))) + random.uniform(0, 1.0))

        state.http_retry += 1
        state.consecutive_failures += 1
        if attempt < MAX_ATTEMPTS:
            print(f"[wra] {d1} / {d2} 第 {attempt} 次失敗（{last_error}），退避後重試", file=sys.stderr)

    state.http_failed += 1
    if state.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
        raise SystemExit(
            f"[wra] 連續 {state.consecutive_failures} 次抓取失敗（最後錯誤：{last_error}），"
            "為避免對官方站台造成壓力，安全中止。"
        )
    print(f"[wra] {d1} / {d2} 取用失敗（{last_error}），略過此批。", file=sys.stderr)
    return []


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def qc_flag_of(rate: float | None) -> str:
    if rate is None:
        return "missing"
    if rate < 0:
        return "negative"
    if rate > 100:
        return "over_100"
    if rate == 0:
        return "zero_check"
    return "ok"


def parse_rows(rows: list[dict], date_reason: dict[str, str]) -> list[dict]:
    """把 API 紀錄轉成可寫入的欄位；只保留被要求的日期（reason 命中）。"""
    out: list[dict] = []
    for r in rows:
        station_no = str(r.get("ST_NO") or "").strip()
        if station_no not in STATIONS:
            continue
        raw_obs_time = str(r.get("DATE") or "").strip()
        if len(raw_obs_time) < 10:
            continue
        obs_date = normalize_date(raw_obs_time)
        if obs_date is None:
            continue
        reason = date_reason.get(obs_date)
        if reason is None:
            continue
        reservoir_id, reservoir_name = STATIONS[station_no]
        capacity_rate = to_float(r.get("CapacityRate"))
        storage_rate = None if capacity_rate is None else capacity_rate * 100.0
        out.append({
            "obs_date": obs_date,
            "station_no": station_no,
            "reservoir_id": reservoir_id,
            "reservoir_name": reservoir_name,
            "raw_obs_time": raw_obs_time,
            "water_level_m": to_float(r.get("WaterLine")),
            "effective_storage": to_float(r.get("Capacity")),
            "storage_rate_pct": storage_rate,
            "basin_rainfall_mm": to_float(r.get("Basin_Rain")),
            "inflow_total": to_float(r.get("Inflow_Total")),
            "outflow_total": to_float(r.get("Outflow_Total")),
            "qc_flag": qc_flag_of(storage_rate),
            "reason": reason,
        })
    return out


# ---------------------------------------------------------------------------
# 寫入 DB（每 100 列一批；只寫新表）
# ---------------------------------------------------------------------------
def build_reason_case_sql() -> str:
    """依 REASON_PRIORITY 產生 backfill_reason 的 CASE 運算式。

    數字越小優先權越高；高優先權的既有 reason 不被較低優先權的來源覆蓋
    （quarantine > gap_2026 > range_backfill > recent_daily）。
    """
    ordered = sorted(REASON_PRIORITY.items(), key=lambda kv: (kv[1], kv[0]))
    clauses: list[str] = []
    higher: list[str] = []
    for reason, _prio in ordered:
        cond = f"EXCLUDED.backfill_reason = {sql_lit(reason)}"
        if higher:
            not_in = ", ".join(sql_lit(h) for h in higher)
            cond += (
                f" AND ({TABLE_NAME}.backfill_reason IS NULL"
                f" OR {TABLE_NAME}.backfill_reason NOT IN ({not_in}))"
            )
        clauses.append(f" WHEN {cond} THEN {sql_lit(reason)}")
        higher.append(reason)
    return "backfill_reason = CASE" + "".join(clauses) + f" ELSE {TABLE_NAME}.backfill_reason END"


class DbWriter:
    def __init__(self) -> None:
        self.buffer: list[dict] = []
        self.rows_written = 0
        self.batches = 0

    def add(self, row: dict) -> None:
        self.buffer.append(row)
        if len(self.buffer) >= DB_BATCH_SIZE:
            self.flush()

    def flush(self) -> None:
        if not self.buffer:
            return
        chunk = self.buffer
        self.buffer = []
        values = []
        for r in chunk:
            values.append(
                f"({sql_lit(r['obs_date'])}::date, {sql_lit(r['station_no'])}, {int(r['reservoir_id'])}, "
                f"{sql_lit(r['reservoir_name'])}, {sql_lit(r['raw_obs_time'])}, {num_lit(r['water_level_m'])}, "
                f"{num_lit(r['effective_storage'])}, {num_lit(r['storage_rate_pct'])}, "
                f"{num_lit(r['basin_rainfall_mm'])}, {num_lit(r['inflow_total'])}, "
                f"{num_lit(r['outflow_total'])}, {sql_lit(r['qc_flag'])}, {sql_lit(r['reason'])}, "
                f"{sql_lit(SOURCE_LABEL)})"
            )
        reason_case = build_reason_case_sql()
        sql = (
            "BEGIN;\n"
            f"INSERT INTO {TABLE_NAME} (obs_date, station_no, reservoir_id, reservoir_name, raw_obs_time, "
            "water_level_m, effective_storage, storage_rate_pct, basin_rainfall_mm, inflow_total, "
            "outflow_total, qc_flag, backfill_reason, source) VALUES\n"
            + ",\n".join(values)
            + "\nON CONFLICT (obs_date, station_no) DO UPDATE SET\n"
            "  reservoir_id = EXCLUDED.reservoir_id,\n"
            "  reservoir_name = EXCLUDED.reservoir_name,\n"
            "  raw_obs_time = EXCLUDED.raw_obs_time,\n"
            "  water_level_m = EXCLUDED.water_level_m,\n"
            "  effective_storage = EXCLUDED.effective_storage,\n"
            "  storage_rate_pct = EXCLUDED.storage_rate_pct,\n"
            "  basin_rainfall_mm = EXCLUDED.basin_rainfall_mm,\n"
            "  inflow_total = EXCLUDED.inflow_total,\n"
            "  outflow_total = EXCLUDED.outflow_total,\n"
            "  qc_flag = EXCLUDED.qc_flag,\n"
            + "  " + reason_case + ",\n"
            "  source = EXCLUDED.source,\n"
            "  fetched_at = now();\n"
            "COMMIT;\n"
        )
        run_psql(sql)
        self.rows_written += len(chunk)
        self.batches += 1


def record_crawl_run(rows_upserted: int, details: dict, status: str = "success") -> None:
    payload = json.dumps(details, ensure_ascii=False, default=str).replace("'", "''")
    try:
        run_psql(
            "INSERT INTO automation.crawl_runs (job_name, finished_at, status, rows_upserted, details) "
            f"VALUES ({sql_lit(JOB_NAME)}, now(), {sql_lit(status)}, {int(rows_upserted)}, '{payload}'::jsonb);"
        )
    except Exception as exc:  # crawl_runs 非必要記錄，失敗不影響主流程
        print(f"[wra] automation.crawl_runs 記錄失敗（不影響主流程）：{_redact(str(exc))}", file=sys.stderr)


# ---------------------------------------------------------------------------
# 日期選取
# ---------------------------------------------------------------------------
def select_quarantine_dates() -> tuple[dict[str, str], dict]:
    """從 quarantine_list.csv 與 cqd_discrepancies.csv 讀取所有不重複 data_date。"""
    date_reason: dict[str, str] = {}
    info: dict = {}
    for path, key in ((QUARANTINE_CSV, "quarantine_list"), (CQD_DISCREPANCY_CSV, "cqd_discrepancies")):
        rows = read_csv_rows(path)
        dates = set()
        for r in rows:
            d = normalize_date(r.get("data_date")) or normalize_date(r.get("obs_date"))
            if d:
                dates.add(d)
        for d in dates:
            date_reason[d] = REASON_QUARANTINE
        info[key] = {
            "file": str(path),
            "exists": path.exists(),
            "rows": len(rows),
            "unique_dates": len(dates),
        }
    return date_reason, info


def select_gap_2026() -> dict[str, str]:
    out: dict[str, str] = {}
    cur = GAP_2026_START
    while cur <= GAP_2026_END:
        out[cur.isoformat()] = REASON_GAP_2026
        cur += dt.timedelta(days=1)
    return out


def select_range(start: str, end: str) -> dict[str, str]:
    d1 = dt.date.fromisoformat(normalize_date(start))
    d2 = dt.date.fromisoformat(normalize_date(end))
    if d1 > d2:
        d1, d2 = d2, d1
    out: dict[str, str] = {}
    cur = d1
    while cur <= d2:
        out[cur.isoformat()] = REASON_RANGE
        cur += dt.timedelta(days=1)
    return out


def taipei_today() -> dt.date:
    """回傳台北當下的日期；優先使用 zoneinfo（tzdata），無 tzdata 時退回固定 +08:00。"""
    try:
        from zoneinfo import ZoneInfo

        return dt.datetime.now(ZoneInfo("Asia/Taipei")).date()
    except Exception:  # noqa: BLE001 - 無 tzdata / 不支援 zoneinfo 時退回固定時區
        return dt.datetime.now(TAIPEI_TZ).date()


def select_recent_days(days: int, today: dt.date | None = None) -> dict[str, str]:
    """選取台北當下最近 days 天（含今天）；reason 固定為 recent_daily。"""
    n = int(days)
    if n <= 0:
        raise ValueError(f"recent_days 必須為正整數（收到 {days}）")
    end = today or taipei_today()
    out: dict[str, str] = {}
    for i in range(n - 1, -1, -1):
        out[(end - dt.timedelta(days=i)).isoformat()] = REASON_RECENT_DAILY
    return out


def merge_reasons(selections: list[dict[str, str]]) -> dict[str, str]:
    """合併多來源；reason 依 quarantine > gap > range 優先（保留最具體者）。"""
    merged: dict[str, str] = {}
    for sel in selections:
        for d, reason in sel.items():
            cur = merged.get(d)
            if cur is None or REASON_PRIORITY.get(reason, 99) < REASON_PRIORITY.get(cur, 99):
                merged[d] = reason
    return merged


def pair_dates(dates: list[dt.date]) -> list[tuple[dt.date, dt.date]]:
    """兩兩成對送 API（一次 POST 回兩天）；奇數時最後一天與隔日配對（多出的日不會被寫入）。"""
    pairs: list[tuple[dt.date, dt.date]] = []
    i = 0
    n = len(dates)
    while i + 1 < n:
        pairs.append((dates[i], dates[i + 1]))
        i += 2
    if i < n:
        pairs.append((dates[i], dates[i] + dt.timedelta(days=1)))
    return pairs


# ---------------------------------------------------------------------------
# 稽核報告（唯讀比對）
# ---------------------------------------------------------------------------
def load_cqd_tsv() -> tuple[dict[tuple[str, str], float], dict]:
    """回傳 {(date, norm_name): cqd_rate_pct} 與統計資訊。

    欄位（無表頭、Tab 分隔）：水庫名稱 / 有效容量 / 有效蓄水量 / 日期
    蓄水率 = 有效蓄水量 / 有效容量 * 100（與既有 import_cqd_weekly_ref.py 同規則），
    另保留未截斷值於 raw_ratio。
    """
    rates: dict[tuple[str, str], float] = {}
    info: dict = {"files": [], "rows_total": 0, "rows_matched_8reservoirs": 0}
    if not CQD_TSV_DIR.exists():
        return rates, info
    for path in sorted(CQD_TSV_DIR.glob("*.tsv")):
        matched = 0
        for line in decode_text(path).splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 4:
                continue
            name = normalize_name(parts[0])
            if name not in NAME_TO_ID:
                continue
            capacity = to_float(parts[1])
            storage = to_float(parts[2])
            obs_date = normalize_date(parts[3])
            if obs_date is None or not capacity or capacity <= 0 or storage is None:
                continue
            raw_ratio = storage / capacity * 100.0
            matched += 1
            info["rows_total"] += 1
            rates[(obs_date, name)] = raw_ratio
        info["rows_matched_8reservoirs"] += matched
        info["files"].append(path.name)
    return rates, info


def fetch_backfill_rows() -> list[dict]:
    sql = (
        f"SELECT obs_date::text, station_no, reservoir_id, reservoir_name, storage_rate_pct, qc_flag, backfill_reason "
        f"FROM {TABLE_NAME} ORDER BY obs_date, station_no;"
    )
    rows = []
    for parts in psql_rows(sql):
        if len(parts) < 7:
            continue
        rows.append({
            "obs_date": parts[0],
            "station_no": parts[1],
            "reservoir_id": int(parts[2]) if parts[2] else None,
            "reservoir_name": normalize_name(parts[3]),
            "storage_rate_pct": to_float(parts[4]),
            "qc_flag": parts[5] or None,
            "reason": parts[6] or None,
        })
    return rows


def fetch_old_db_rows(dates: list[str]) -> dict[tuple[str, int], float]:
    """唯讀 public.reservoir_daily（+ public.reservoirs 名稱正規化）指定日期區段。"""
    if not dates:
        return {}
    in_list = ",".join(sql_lit(d) for d in sorted(set(dates)))
    sql = (
        "SELECT rd.data_date::text, rd.reservoir_id, rd.storage_rate::float8 "
        "FROM public.reservoir_daily rd "
        f"WHERE rd.reservoir_id IN ({','.join(str(i) for i in RESERVOIR_IDS)}) "
        f"AND rd.data_date::text IN ({in_list});"
    )
    out: dict[tuple[str, int], float] = {}
    for parts in psql_rows(sql):
        if len(parts) < 3:
            continue
        d = normalize_date(parts[0])
        try:
            rid = int(parts[1])
        except ValueError:
            continue
        v = to_float(parts[2])
        if d and v is not None:
            out[(d, rid)] = v
    return out


def fetch_old_db_negative_cases(reservoir_id: int, threshold: float = -100.0, limit: int = 5) -> list[str]:
    """找出舊表中蓄水率為極端負值的日期（例：永和山水庫 -3559.22%）。"""
    sql = (
        "SELECT data_date::text, storage_rate::float8 FROM public.reservoir_daily "
        f"WHERE reservoir_id = {int(reservoir_id)} AND storage_rate < {threshold} "
        "ORDER BY data_date LIMIT 200;"
    )
    out: list[str] = []
    for parts in psql_rows(sql):
        if len(parts) < 2:
            continue
        d = normalize_date(parts[0])
        v = to_float(parts[1])
        if d and v is not None:
            out.append(d)
            if len(out) >= limit:
                break
    return out


def coverage_block(backfill: list[dict], start: str, end: str) -> dict:
    """各水庫在區間內的覆蓋率統計。"""
    s = dt.date.fromisoformat(start)
    e = dt.date.fromisoformat(end)
    expected = (e - s).days + 1
    per: dict[str, dict] = {}
    for st, (rid, name) in STATIONS.items():
        norm = normalize_name(name)
        per[norm] = {
            "reservoir_id": rid,
            "station_no": st,
            "rows_in_table": 0,
            "days_with_valid_storage_rate": 0,
            "missing_storage_rate": 0,
            "qc_flag_distribution": {},
            "expected_calendar_days": expected,
        }
    for r in backfill:
        d = r["obs_date"]
        if not (start <= d <= end):
            continue
        norm = r["reservoir_name"] or normalize_name(STATIONS.get(r["station_no"], (None, ""))[1])
        if norm not in per:
            continue
        blk = per[norm]
        blk["rows_in_table"] += 1
        flag = r["qc_flag"] or "unknown"
        blk["qc_flag_distribution"][flag] = blk["qc_flag_distribution"].get(flag, 0) + 1
        if r["storage_rate_pct"] is not None:
            blk["days_with_valid_storage_rate"] += 1
        else:
            blk["missing_storage_rate"] += 1
    for blk in per.values():
        rows = blk["rows_in_table"]
        valid = blk["days_with_valid_storage_rate"]
        blk["valid_rate_coverage_pct"] = round(valid / rows * 100.0, 2) if rows else None
        blk["calendar_coverage_pct"] = round(rows / expected * 100.0, 2) if expected else None
    return {
        "period": [start, end],
        "expected_calendar_days": expected,
        "per_reservoir": per,
        "total_rows": sum(b["rows_in_table"] for b in per.values()),
        "total_valid_rows": sum(b["days_with_valid_storage_rate"] for b in per.values()),
    }


def build_audit_report(crawl_info: dict | None = None) -> dict:
    """唯讀比對：新表 vs public.reservoir_daily vs CQD TSV。"""
    report: dict = {
        "generated_at": now_iso(),
        "target_table": TABLE_NAME,
        "source_api": API_URL,
        "unit": "percentage point (pp)",
        "notes": [
            "唯讀比對：public.reservoir_daily 與 CQD TSV 均未被修改。",
            "effective_storage 為官方 API 的 Capacity（有效蓄水量，萬 m³）。",
            "storage_rate_pct = CapacityRate * 100，未做 100% 截斷，異常另以 qc_flag 標註。",
        ],
    }
    if crawl_info:
        report["crawl"] = crawl_info

    try:
        backfill = fetch_backfill_rows()
    except Exception as exc:
        report["error"] = f"backfill_table_unavailable: {exc}"
        report["totals_by_reason"] = {}
        report["quarantine_repair_stats"] = {}
        report["key_evidence_cases"] = []
        report["coverage_2014_2015"] = {}
        report["coverage_gap_2026"] = {}
        return report

    # --- totals_by_reason ---
    totals: dict[str, dict] = {}
    for r in backfill:
        reason = r["reason"] or "unknown"
        blk = totals.setdefault(reason, {
            "rows": 0,
            "rows_with_valid_storage_rate": 0,
            "missing_storage_rate": 0,
            "qc_flag_distribution": {},
            "distinct_dates": set(),
        })
        blk["rows"] += 1
        blk["distinct_dates"].add(r["obs_date"])
        flag = r["qc_flag"] or "unknown"
        blk["qc_flag_distribution"][flag] = blk["qc_flag_distribution"].get(flag, 0) + 1
        if r["storage_rate_pct"] is not None:
            blk["rows_with_valid_storage_rate"] += 1
        else:
            blk["missing_storage_rate"] += 1
    for blk in totals.values():
        blk["distinct_dates"] = len(blk["distinct_dates"])
    report["totals_by_reason"] = totals

    # --- 官方 vs 舊 DB 索引 ---
    backfill_idx: dict[tuple[str, int], dict] = {}
    for r in backfill:
        if r["reservoir_id"] is None:
            continue
        backfill_idx[(r["obs_date"], r["reservoir_id"])] = r

    # --- 異常列（quarantine_list.csv + cqd_discrepancies.csv）---
    quarantine_rows = read_csv_rows(QUARANTINE_CSV)
    cqd_rows = read_csv_rows(CQD_DISCREPANCY_CSV)
    cqd_tsv_rates, cqd_info = load_cqd_tsv()
    report["cqd_tsv_reference"] = cqd_info

    anomaly_keys: dict[tuple[str, int], dict] = {}
    for r in quarantine_rows:
        d = normalize_date(r.get("data_date")) or normalize_date(r.get("obs_date"))
        rid = to_float(r.get("reservoir_id"))
        if not d or rid is None:
            continue
        anomaly_keys.setdefault((d, int(rid)), {"sources": []})["sources"].append("quarantine_list.csv")
    cqd_csv_rate: dict[tuple[str, int], float] = {}
    for r in cqd_rows:
        d = normalize_date(r.get("data_date"))
        rid = to_float(r.get("reservoir_id"))
        if not d or rid is None:
            continue
        key = (d, int(rid))
        anomaly_keys.setdefault(key, {"sources": []})["sources"].append("cqd_discrepancies.csv")
        rate = to_float(r.get("cqd_storage_rate_pct"))
        if rate is not None:
            cqd_csv_rate[key] = rate

    # 需要查舊 DB 的日期
    need_dates = {d for (d, _rid) in anomaly_keys}
    need_dates.update(r["obs_date"] for r in backfill)

    # 關鍵案例日期
    evidence_specs: list[tuple[str, str]] = []
    for st, (rid, name) in STATIONS.items():
        evidence_specs.append(("2016-01-03", normalize_name(name)))
    for d in ("2017-04-01", "2017-04-02", "2017-04-03", "2017-04-04", "2017-04-05", "2017-04-06"):
        evidence_specs.append((d, normalize_name("寶山第二水庫")))
        evidence_specs.append((d, normalize_name("曾文水庫")))
    evidence_specs.append(("2021-01-22", normalize_name("寶山第二水庫")))
    evidence_specs.append(("2025-06-30", normalize_name("寶山水庫")))
    negative_dates = fetch_old_db_negative_cases(49, -100.0, 3)
    for d in negative_dates:
        evidence_specs.append((d, normalize_name("永和山水庫")))
    need_dates.update(d for d, _ in evidence_specs)

    old_db = fetch_old_db_rows(sorted(need_dates))

    def cqd_rate_for(d: str, norm_name: str) -> tuple[float | None, str | None]:
        v = cqd_tsv_rates.get((d, norm_name))
        if v is not None:
            return v, "cqd_tsv"
        for (dd, nm), rate in cqd_tsv_rates.items():
            if dd == d and nm == norm_name:
                return rate, "cqd_tsv"
        return None, None

    # --- quarantine_repair_stats ---
    stats = {
        "quarantine_list_rows": len(quarantine_rows),
        "quarantine_list_unique_dates": len({normalize_date(r.get("data_date")) for r in quarantine_rows
                                             if normalize_date(r.get("data_date"))}),
        "cqd_discrepancy_rows": len(cqd_rows),
        "cqd_discrepancy_unique_dates": len({normalize_date(r.get("data_date")) for r in cqd_rows
                                              if normalize_date(r.get("data_date"))}),
        "anomaly_keys_total": len(anomaly_keys),
        "official_returned_qc_ok": 0,
        "official_missing_or_zero": 0,
        "official_anomalous_negative_or_over100": 0,
        "official_not_returned": 0,
        "compared_with_old_db": 0,
        "diff_vs_old_db_gt_2pp": 0,
        "diff_vs_old_db_le_2pp": 0,
        "cqd_pairs_compared": 0,
        "cqd_within_2pp_before_repair": 0,
        "cqd_within_2pp_after_repair": 0,
        "mean_abs_diff_cqd_vs_old_db_pp": None,
        "mean_abs_diff_cqd_vs_official_pp": None,
        "source_of_cqd_rate": "cqd_tsv",
    }
    before_diffs: list[float] = []
    after_diffs: list[float] = []
    for (d, rid), meta in anomaly_keys.items():
        norm = None
        for st, (s_rid, name) in STATIONS.items():
            if s_rid == rid:
                norm = normalize_name(name)
                break
        if norm is None:
            continue
        bf = backfill_idx.get((d, rid))
        official = bf["storage_rate_pct"] if bf else None
        flag = bf["qc_flag"] if bf else None
        if official is None:
            stats["official_not_returned"] += 1
        elif flag == "ok":
            stats["official_returned_qc_ok"] += 1
        elif flag in ("missing", "zero_check"):
            stats["official_missing_or_zero"] += 1
        else:
            stats["official_anomalous_negative_or_over100"] += 1

        old = old_db.get((d, rid))
        if official is not None and old is not None:
            stats["compared_with_old_db"] += 1
            diff = abs(official - old)
            if diff > 2.0:
                stats["diff_vs_old_db_gt_2pp"] += 1
            else:
                stats["diff_vs_old_db_le_2pp"] += 1

        cqd_rate = cqd_tsv_rates.get((d, norm))
        if cqd_rate is None:
            cqd_rate = cqd_csv_rate.get((d, rid))
            if cqd_rate is not None:
                stats["source_of_cqd_rate"] = "cqd_tsv + cqd_discrepancies.csv"
        if cqd_rate is not None and old is not None:
            stats["cqd_pairs_compared"] += 1
            before_diffs.append(abs(cqd_rate - old))
            if abs(cqd_rate - old) <= 2.0:
                stats["cqd_within_2pp_before_repair"] += 1
        if cqd_rate is not None and official is not None:
            after_diffs.append(abs(cqd_rate - official))
            if abs(cqd_rate - official) <= 2.0:
                stats["cqd_within_2pp_after_repair"] += 1

    stats["mean_abs_diff_cqd_vs_old_db_pp"] = round(sum(before_diffs) / len(before_diffs), 4) if before_diffs else None
    stats["mean_abs_diff_cqd_vs_official_pp"] = round(sum(after_diffs) / len(after_diffs), 4) if after_diffs else None
    stats["cqd_within_2pp_rate_before_repair_pct"] = (
        round(stats["cqd_within_2pp_before_repair"] / stats["cqd_pairs_compared"] * 100.0, 2)
        if stats["cqd_pairs_compared"] else None
    )
    stats["cqd_within_2pp_rate_after_repair_pct"] = (
        round(stats["cqd_within_2pp_after_repair"] / stats["cqd_pairs_compared"] * 100.0, 2)
        if stats["cqd_pairs_compared"] else None
    )
    report["quarantine_repair_stats"] = stats

    # --- key_evidence_cases ---
    cases: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for d, norm in evidence_specs:
        if (d, norm) in seen:
            continue
        seen.add((d, norm))
        rid = NAME_TO_ID.get(norm)
        if rid is None:
            continue
        bf = backfill_idx.get((d, rid))
        official = bf["storage_rate_pct"] if bf else None
        old = old_db.get((d, rid))
        cqd = cqd_tsv_rates.get((d, norm))
        if cqd is None:
            cqd = cqd_csv_rate.get((d, rid))
        cases.append({
            "obs_date": d,
            "reservoir_id": rid,
            "reservoir_name": norm,
            "station_no": bf["station_no"] if bf else NAME_TO_STATION.get(norm),
            "old_db_rate": round(old, 4) if old is not None else None,
            "official_backfill_rate": round(official, 4) if official is not None else None,
            "qc_flag": bf["qc_flag"] if bf else "not_returned",
            "cqd_rate": round(cqd, 4) if cqd is not None else None,
            "diff_official_minus_old_pp": (
                round(official - old, 4) if (official is not None and old is not None) else None),
            "diff_cqd_minus_old_pp": (
                round(cqd - old, 4) if (cqd is not None and old is not None) else None),
            "diff_cqd_minus_official_pp": (
                round(cqd - official, 4) if (cqd is not None and official is not None) else None),
        })
    report["key_evidence_cases"] = cases
    report["key_evidence_meta"] = {
        "yongheshan_negative_case_dates": negative_dates,
        "note": "永和山水庫舊表負值案例（-3559.22%）由舊表動態搜尋而得。",
    }

    # --- coverage ---
    report["coverage_2014_2015"] = coverage_block(backfill, "2014-01-01", "2015-12-31")
    report["coverage_gap_2026"] = coverage_block(backfill, GAP_2026_START.isoformat(), GAP_2026_END.isoformat())
    return report


def write_audit_report(report: dict) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return AUDIT_PATH


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="以水利署官方公開 API 回補 8 座科學園區關鍵水庫之官方歷史日報"
                    "（冪等寫入 automation.wra_reservoir_official_backfill）")
    parser.add_argument("--quarantine-dates", action="store_true",
                        help="回補 quarantine_list.csv + cqd_discrepancies.csv 之全部不重複 data_date")
    parser.add_argument("--gap-2026", action="store_true",
                        help="回補 2026-04-15 ~ 2026-12-26 逐日缺口")
    parser.add_argument("--range", nargs=2, metavar=("START", "END"), default=None,
                        help="回補指定區間（YYYY-MM-DD ~ YYYY-MM-DD）逐日資料")
    parser.add_argument("--audit-only", action="store_true",
                        help="只重產 repair_audit_report.json，不抓網路")
    parser.add_argument("--recent-days", type=int, default=None, metavar="N",
                        help="選取台北當下最近 N 天（8 座水庫）自動更新並冪等 upsert")
    parser.add_argument("--refresh-raw", action="store_true",
                        help="忽略既有 raw 快取，強制重新 POST API（近期資料需取最新發布）")
    parser.add_argument("--skip-audit", action="store_true",
                        help="跳過重產整份 repair_audit_report.json（供每日排程快速執行）")
    parser.add_argument("--dry-run", action="store_true",
                        help="僅印出目標日期與 API 配對數，不連網、不寫 DB")
    args = parser.parse_args(argv)

    if args.audit_only:
        report = build_audit_report()
        path = write_audit_report(report)
        print(f"[wra] --audit-only：稽核報告已重產 → {path}")
        return 0

    selections: list[dict[str, str]] = []
    sel_info: dict = {}
    recent_dates: set[str] = set()
    if args.quarantine_dates or (not args.gap_2026 and not args.range and not args.recent_days):
        q_dates, q_info = select_quarantine_dates()
        selections.append(q_dates)
        sel_info["quarantine_dates"] = q_info
    if args.gap_2026:
        g = select_gap_2026()
        selections.append(g)
        sel_info["gap_2026"] = {"start": GAP_2026_START.isoformat(), "end": GAP_2026_END.isoformat(),
                                "days": len(g)}
    if args.range:
        try:
            r = select_range(args.range[0], args.range[1])
        except (ValueError, TypeError) as exc:
            print(f"[wra] --range 日期格式錯誤：{exc}", file=sys.stderr)
            return 2
        selections.append(r)
        sel_info["range_backfill"] = {"start": min(r), "end": max(r), "days": len(r)}
    if args.recent_days is not None:
        try:
            rc = select_recent_days(args.recent_days)
        except ValueError as exc:
            print(f"[wra] --recent-days 錯誤：{exc}", file=sys.stderr)
            return 2
        selections.append(rc)
        recent_dates = set(rc.keys())
        sel_info["recent_daily"] = {"days": len(rc), "start": min(rc), "end": max(rc),
                                    "today": taipei_today().isoformat()}

    date_reason = merge_reasons(selections)
    if not date_reason:
        print("[wra] 沒有任何日期被選取；請指定 --quarantine-dates / --gap-2026 / --range / --recent-days。",
              file=sys.stderr)
        return 2

    dates = sorted(dt.date.fromisoformat(d) for d in date_reason)
    pairs = pair_dates(dates)
    print(f"[wra] 目標日期 {len(dates)} 天 → {len(pairs)} 次 API 呼叫（每次回兩天 × 8 庫）")
    print(f"[wra] raw 存檔目錄：{RAW_DIR}")

    if args.dry_run:
        print("[wra] --dry-run：不連網、不寫 DB。以下為預計執行內容：")
        for i, (d1, d2) in enumerate(pairs, start=1):
            print(f"  [{i}/{len(pairs)}] POST {d1} ~ {d2}（8 庫）→ {TABLE_NAME}")
        print(f"[wra] 目標日期（{len(dates)} 天）：{', '.join(d.isoformat() for d in dates)}")
        return 0

    state = CrawlState()
    writer = DbWriter()
    run_psql(CREATE_TABLE_SQL)

    for idx, (d1, d2) in enumerate(pairs, start=1):
        force = bool(args.refresh_raw) or (d1.isoformat() in recent_dates) or (d2.isoformat() in recent_dates)
        rows = fetch_pair(d1, d2, state, force_refresh=force)
        parsed = parse_rows(rows, date_reason)
        for r in parsed:
            writer.add(r)
        if idx % 20 == 0 or idx == len(pairs):
            print(f"[wra] 進度 {idx}/{len(pairs)}，已寫入 {writer.rows_written} 列")

    writer.flush()
    print(f"[wra] 寫入 {TABLE_NAME}：{writer.rows_written} 列（{writer.batches} 批）")

    crawl_info = {
        "selection": sel_info,
        "target_dates": len(dates),
        "api_calls": len(pairs),
        "rows_upserted": writer.rows_written,
        "db_batches": writer.batches,
        **state.as_dict(),
    }
    record_crawl_run(writer.rows_written, crawl_info)

    if args.skip_audit:
        print("[wra] --skip-audit：略過 repair_audit_report.json 重產。")
    else:
        report = build_audit_report(crawl_info)
        path = write_audit_report(report)
        print(f"[wra] 稽核報告 → {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
