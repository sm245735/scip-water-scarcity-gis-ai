#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetch_codis_all_parks.py
========================

批次抓取 CWA CODiS（https://codis.cwa.gov.tw/StationData）的 `report_month` 月報表，
轉換成逐日 6 變數（pp01 / tx01 / tx02 / rh01 / wd01 / ps01），並冪等 upsert 進
PostgreSQL 的 `automation.weather_daily`（source='codis_api_report_month_20261227'）。

設計重點
--------
1. 原始 JSON 落地到 data/automation/codis_all39_<RUN_ID>/raw/<stno>/<YYYYMM>.json，
   當月與 --recent-months 指定月份強制更新，其他月份可讀檔續傳。
2. 開跑前先查 DB：`recovery.weather` 與 `automation.weather_daily` 兩個來源若某站某月
   已有「>= 該月天數」的列數 → 預設跳過不重抓。
3. 旗標轉換嚴守 DATA_CONTRACT.md 的缺測碼規則（-99.7/-99.5/-999.7/-999.5 → `/`；
   -99.8/-999.8 → `T`；-99.9/-999.9 或 <= -999 → sentinel；正整數 flag → `*數值`；
   含 `&` → 累積標記）。
4. `--verify-parity`：與本機 data/automation/20261224/cwa_monthly/寶山_C0D580_202611.csv
   逐日比對 6 變數的「解析後數值（含 None）」與「大類（ok / starred / missing）」。

唯讀保護：本腳本只寫入 data/automation/codis_all39_<RUN_ID>/ 目錄，
绝不修改 recovery.weather、data/recovery/cwa_downloads/、data/recovery/20260920/、
data/automation/20261224/。

Usage
-----
    python -m src.automation.fetch_codis_all_parks --start-month 2016-01 --end-month 2026-11
    python -m src.automation.fetch_codis_all_parks --verify-parity
    python -m src.automation.fetch_codis_all_parks --parks central southern hsinchu --dry-run
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "parks_config.json"

RUN_ID = "codis_all39_20261227"
RUN_DIR = ROOT / "data" / "automation" / RUN_ID
RAW_DIR = RUN_DIR / "raw"
PROGRESS_PATH = RUN_DIR / "progress.json"
PARITY_PATH = RUN_DIR / "parity_check.json"

# 只讀參考資料（僅讀取，永不寫入）
PARITY_CSV = ROOT / "data" / "automation" / "20261224" / "cwa_monthly" / "寶山_C0D580_202611.csv"
PARITY_STNO = "C0D580"
PARITY_MONTH = "202611"

CODIS_URL = "https://codis.cwa.gov.tw/StationData"
CODIS_API_PATH = "/api/station?"
DB_CONTAINER = "thesis-recovery-db-1"
SOURCE_TAG = "codis_api_report_month_20261227"

VARS: Tuple[str, ...] = ("pp01", "tx01", "tx02", "rh01", "wd01", "ps01")

# CODiS item 名稱 → (統計量名稱候選) 對照
VAR_SPEC: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "pp01": ("Precipitation", ("Accumulation", "Total", "Sum", "Accumulationf")),
    "tx01": ("AirTemperature", ("Mean", "Meanf")),
    "tx02": ("AirTemperature", ("Maximum", "Maximumf", "Max")),
    "rh01": ("RelativeHumidity", ("Mean", "Meanf")),
    "wd01": ("WindSpeed", ("Mean", "Meanf")),
    "ps01": ("StationPressure", ("Mean", "Meanf")),
}
ITEM_NAMES = {"Precipitation", "AirTemperature", "RelativeHumidity", "WindSpeed", "StationPressure"}

# CODiS 缺測碼
MISSING_CODES = {-99.7, -99.5, -999.7, -999.5}
TRACE_CODES = {-99.8, -999.8}
AMP_CODES = {-99.6, -9.6, -999.6}


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def current_taipei_date() -> date:
    try:
        tz = ZoneInfo("Asia/Taipei")
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=8))
    return datetime.now(tz).date()


def recent_months(count: int, today: Optional[date] = None) -> List[str]:
    if count <= 0:
        raise ValueError("--recent-months 必須大於 0")
    today = today or current_taipei_date()
    end = today.year * 12 + today.month
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(end - count, end)]


def days_in_month(ym: str) -> int:
    y, m = int(ym[:4]), int(ym[5:7])
    return monthrange(y, m)[1]


def month_range(start: str, end: str) -> List[str]:
    sy, sm = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    out: List[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def norm_park(value: Any) -> str:
    if isinstance(value, dict):
        for k in ("name", "id", "park", "code", "title"):
            if k in value and isinstance(value[k], str):
                return value[k].strip().lower()
        return ""
    if isinstance(value, str):
        return value.strip().lower()
    return ""


# --------------------------------------------------------------------------
# 1. 讀取 parks_config.json
# --------------------------------------------------------------------------
def load_stations(config_path: Path) -> List[Dict[str, Any]]:
    """從 config/parks_config.json 取出所有站點，回傳 [{stno, stname, opened_year, parks}]。"""
    if not config_path.exists():
        raise SystemExit(f"[FATAL] 找不到設定檔: {config_path}")

    with config_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    raw_items: List[Any] = []

    def harvest(node: Any, park_ctx: str = "") -> None:
        if isinstance(node, list):
            for x in node:
                harvest(x, park_ctx)
            return
        if not isinstance(node, dict):
            return
        # 這層 dict 的 key 若是 park 名稱 → 遞迴時帶著 park context
        child_is_park = all(
            (not isinstance(v, (dict, list))) or ("stno" in v if isinstance(v, dict) else True)
            for v in node.values()
        )
        for key, val in node.items():
            if isinstance(val, dict) and ("stno" in val or "stn_ID" in val or "station" in val):
                rec = dict(val)
                rec.setdefault("parks", [])
                if isinstance(rec.get("parks"), str):
                    rec["parks"] = [rec["parks"]]
                if park_ctx and park_ctx not in rec["parks"]:
                    rec["parks"] = list(rec["parks"]) + [park_ctx]
                raw_items.append(rec)
            elif isinstance(val, list) and val and isinstance(val[0], str):
                for stno in val:
                    raw_items.append({"stno": stno, "parks": [key]})
            elif isinstance(val, (dict, list)):
                harvest(val, key)
            elif key.lower() in ("stations", "sites", "station_list"):
                continue
        _ = child_is_park

    stations_map: Dict[str, Dict[str, Any]] = {}
    parks_list = data.get("parks") if isinstance(data, dict) else None
    if isinstance(parks_list, list):
        for p in parks_list:
            pk = norm_park(p.get("park_id") or p.get("park_name"))
            for res in (p.get("reservoirs") or []):
                for st in (res.get("paired_cwa_stations") or []):
                    stno = str(st.get("stno") or "").strip()
                    if not stno:
                        continue
                    ent = stations_map.get(stno)
                    if ent is None:
                        oy = st.get("opened_year")
                        try:
                            opened_year = int(oy) if oy not in (None, "") else None
                        except (TypeError, ValueError):
                            opened_year = None
                        ent = {
                            "stno": stno,
                            "stname": str(st.get("stname") or stno),
                            "opened_year": opened_year,
                            "attribute": st.get("stationAttribute") or st.get("attribute"),
                            "parks": [],
                        }
                        stations_map[stno] = ent
                    if pk and pk not in ent["parks"]:
                        ent["parks"].append(pk)
    stations: List[Dict[str, Any]] = sorted(stations_map.values(), key=lambda s: s["stno"])
    return stations


def station_type(stno: str, attribute: Optional[str]) -> str:
    """stn_type 對映規則（由 stationAttribute 與測站編號前綴決定）。"""
    attr = (attribute or "").strip().lower()
    if attr not in ("auto", "agr", "cwb"):
        attr = station_attribute(stno, "")
    if attr == "cwb":
        return "cwb"
    if attr == "agr":
        return "agr"
    return "auto_C1" if stno.upper().startswith("C1") else "auto_C0"


def candidate_station_types(stno: str, attribute: Optional[str]) -> List[str]:
    primary = station_type(stno, attribute)
    return list(dict.fromkeys([primary, "auto_C0", "auto_C1", "agr", "cwb"]))


def station_attribute(stno: str, stname: str) -> str:
    if stno.upper().startswith(("72", "C2")):
        return "agr"
    if stno.startswith("46"):
        return "cwb"
    n = f"{stno} {stname}".upper()
    if "CWB" in n or "中央氣象" in n:
        return "cwb"
    if "AGR" in n:
        return "agr"
    return "auto"


# --------------------------------------------------------------------------
# 2. CODiS 瀏覽器抓取（Playwright + 頁面內 fetch）
# --------------------------------------------------------------------------
def payload_has_records(payload_or_text: Any) -> bool:
    payload = payload_or_text
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return False
    if not isinstance(payload, dict) or payload.get("code", 200) not in (200, "200"):
        return False
    meta = payload.get("metadata")
    if isinstance(meta, dict) and meta.get("count") in (0, "0"):
        return False
    data = payload.get("data")
    return isinstance(data, list) and any(
        isinstance(block, dict) and isinstance(block.get("dts"), list) and bool(block["dts"])
        for block in data
    )


class _StationClient:
    def __init__(self, delay: float = 0.35) -> None:
        self.delay = delay
        self.last_type_used: Dict[str, str] = {}

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def fetch_raw(self, stno: str, ym: str, stn_types: Sequence[str]) -> Tuple[int, str, str]:
        if not stn_types:
            return 400, "No station types", ""
        for stn_type in stn_types:
            status, text = self._post(self.build_body(stno, stn_type, ym))
            if status == 200 and payload_has_records(text):
                self.last_type_used[stno] = stn_type
                return status, text, stn_type
            if status not in (200, 400):
                return status, text, stn_type
        return status, text, stn_type

    @staticmethod
    def build_body(stno: str, stn_type: str, ym: str) -> str:
        from urllib.parse import quote
        year, month = ym[:4], ym[5:7]
        last = days_in_month(ym)
        date_s = quote(f"{year}-{month}-01T00:00:00+08:00", safe="")
        start_s = quote(f"{year}-{month}-01T00:00:00", safe="")
        end_s = quote(f"{year}-{month}-{last:02d}T00:00:00", safe="")
        return (
            f"date={date_s}&type=report_month&stn_ID={quote(stno, safe='')}"
            f"&stn_type={quote(stn_type, safe='')}&more=&start={start_s}&end={end_s}&item="
        )


class CodisHttpClient(_StationClient):
    def start(self) -> None:
        import requests

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; CODiS weather sync)",
            "Referer": CODIS_URL,
            "Content-Type": "application/x-www-form-urlencoded",
        })

    def close(self) -> None:
        if getattr(self, "session", None) is not None:
            self.session.close()

    def _post(self, body: str) -> Tuple[int, str]:
        import requests

        try:
            response = self.session.post("https://codis.cwa.gov.tw" + CODIS_API_PATH,
                                         data=body, timeout=25)
            return response.status_code, response.text
        except requests.RequestException as exc:
            return 0, str(exc)


class CodisClient(_StationClient):
    """以 Playwright 開啟 CODiS StationData，於頁面內 fetch('/api/station?') 查詢月報表。"""

    FETCH_JS = """
    async (body) => {
        try {
            const resp = await fetch('/api/station?', {
                method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: body
            });
            const text = await resp.text();
            return {status: resp.status, text: text, ok: true};
        } catch (e) {
            return {status: 0, text: String(e), ok: false};
        }
    }
    """

    def __init__(self, delay: float = 0.35) -> None:
        super().__init__(delay)
        self._pw = None
        self._browser = None
        self._page = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._page = self._browser.new_page()
        self._page.goto(CODIS_URL, wait_until="domcontentloaded", timeout=60000)
        self._page.wait_for_timeout(6000)
        log("CODiS 頁面已開啟（StationData, domcontentloaded + 6s）")

    def close(self) -> None:
        for obj, meth in ((self._browser, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        self._browser = None
        self._pw = None
        self._page = None

    def _post(self, body: str) -> Tuple[int, str]:
        assert self._page is not None, "browser 未啟動"
        res = self._page.evaluate(self.FETCH_JS, body)
        return int(res.get("status") or 0), res.get("text") or ""


def is_retryable(status: int) -> bool:
    return status in (0, 429) or 500 <= status < 600


def fetch_with_retry(
    client: _StationClient, stno: str, ym: str, stn_types: Sequence[str], max_retry: int = 3
) -> Tuple[Optional[str], str, str]:
    """回傳 (raw_text|None, note, used_type)。"""
    attempt = 0
    note = ""
    while attempt <= max_retry:
        status, text, used_type = client.fetch_raw(stno, ym, stn_types)
        if status == 200 and text.strip():
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                note = f"HTTP200 但非合法 JSON（前 200 字: {text[:200]!r}）"
            else:
                if not isinstance(payload, dict) or payload.get("code", 200) not in (200, "200"):
                    return None, f"CODiS {used_type} 錯誤: {text[:200]}", used_type
                return text, note, used_type
        else:
            note = f"HTTP {status}（前 200 字: {text[:200]!r}）"
        if not is_retryable(status) and status != 200:
            break
        attempt += 1
        if attempt > max_retry:
            break
        backoff = 2 ** (attempt - 1)
        log(f"  ! {stno} {ym} 第 {attempt}/{max_retry} 次重試（{note}），等待 {backoff}s")
        time.sleep(backoff)
    return None, note, ""


# --------------------------------------------------------------------------
# 3. CODiS JSON → 逐日 6 變數 + 旗標轉換
# --------------------------------------------------------------------------
DATE_KEYS = ("date", "day", "dt", "dateTime", "dates", "datestr", "DD", "日", "日期")
ITEM_KEYS = ("item", "itemName", "variable", "varName", "element", "varname", "name", "title")
VAL_KEYS = ("val", "value", "Val", "VALUE", "Value")
FLAG_KEYS = ("flag", "qualityFlag", "quality_flag", "f", "Flag", "flagName", "flagCode")
QUALIFIERS = (
    "Mean",
    "Maximum",
    "Minimum",
    "Accumulation",
    "Total",
    "Sum",
    "Peak",
    "Mode",
    "Instantaneous",
    "Count",
    "Meanf",
    "Maximumf",
    "Accumulationf",
)


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _is_date_like(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    return bool(
        re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", s)
        or re.match(r"^\d{8}$", s)
        or re.match(r"^\d{1,2}[-/]\d{1,2}$", s)
    )


def normalize_date(value: str) -> str:
    """把 CODiS / CSV 的日期字串正規成 YYYY-MM-DD。"""
    s = value.strip()
    if re.match(r"^\d{8}$", s):
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if re.match(r"^\d{1,2}[-/]\d{1,2}$", s):
        return f"__MD__{s.replace('/', '-')}"
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s


def extract_records(payload: Any) -> Dict[str, Dict[str, Tuple[float, Any, int]]]:
    """解析 CODiS report_month JSON：data[0].dts[].{DataDate, Precipitation, AirTemperature, RelativeHumidity, WindSpeed, StationPressure}。"""
    records: Dict[str, Dict[str, Tuple[float, Any, int]]] = {}
    spec = {
        "pp01": ("Precipitation", "Accumulation", "Accumulationf"),
        "tx01": ("AirTemperature", "Mean", "Meanf"),
        "tx02": ("AirTemperature", "Maximum", "Maximumf"),
        "rh01": ("RelativeHumidity", "Mean", "Meanf"),
        "wd01": ("WindSpeed", "Mean", "Meanf"),
        "ps01": ("StationPressure", "Mean", "Meanf"),
    }
    if not isinstance(payload, dict):
        return records
    for st_block in (payload.get("data") or []):
        if not isinstance(st_block, dict):
            continue
        for dt_row in (st_block.get("dts") or []):
            if not isinstance(dt_row, dict):
                continue
            raw_d = str(dt_row.get("DataDate") or "")[:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_d):
                continue
            bucket = records.setdefault(raw_d, {})
            for var, (group_k, val_k, flag_k) in spec.items():
                grp = dt_row.get(group_k)
                if not isinstance(grp, dict):
                    continue
                val = grp.get(val_k)
                flg = grp.get(flag_k)
                if val is None:
                    continue
                num = _as_number(val)
                if num is None:
                    continue
                bucket[var] = (num, flg, 2)
    return records


def item_to_var(item: str, qual: Optional[str]) -> Optional[str]:
    """(item 名稱, 統計量名稱) → 變數代碼。"""
    qual_norm = (qual or "").lower().replace("f", "") if qual else ""
    for var, (item_name, quals) in VAR_SPEC.items():
        if item_name.lower() != item.strip().lower():
            continue
        if qual is None:
            continue
        allowed = {q.lower() for q in quals} | {q.lower().replace("f", "") for q in quals}
        if qual_norm in allowed:
            return var
    return None


def build_daily_vars(records: Dict[str, Dict[str, Tuple[float, Any, int]]]) -> Dict[str, Dict[str, Any]]:
    """把抽出來的紀錄整理成 {日期: {var: (num, flag)}}。"""
    out: Dict[str, Dict[str, Any]] = {}
    for date, bucket in records.items():
        row: Dict[str, Any] = {}
        for var in VARS:
            if var in bucket:
                num, flag, _ = bucket[var]
                row[var] = (num, flag)
        if row:
            out[date] = row
    return out


def convert_flag(var: str, val: Optional[float], flag: Any) -> Tuple[Optional[float], str, str]:
    """
    旗標精準轉換（嚴守 DATA_CONTRACT.md）。
    回傳 (解析後數值, 旗標字串, 原始呈現字串)。
    """
    raw = "" if val is None else str(val)

    # 規則 1：val is None
    if val is None:
        return None, "missing", ""

    # 規則 2：CODiS 缺測碼 → CSV 的 `/`
    if val in MISSING_CODES:
        return None, "flag:/", "/"

    # 規則 3：微量雨跡 T
    if val in TRACE_CODES or (val == -9.8 and var == "pp01"):
        return None, "trace", "T"

    # 規則 4：儀器故障 / 極小值 → sentinel
    if val in {-99.9, -999.9} or val <= -999:
        return None, f"sentinel:{val}", str(val)

    # 規則 6：累積標記 &
    if val in AMP_CODES:
        return None, "flag:&", "&"
    if isinstance(flag, str) and "&" in flag:
        return None, "flag:&", "&"

    # 規則 5：正整數旗標 → starred（數值嚴格保持 None）
    if isinstance(flag, bool):
        flag = None
    if isinstance(flag, int) and flag > 0:
        return None, f"starred:*{val}", f"*{val}"
    if isinstance(flag, str) and flag.strip().isdigit() and int(flag.strip()) > 0:
        return None, f"starred:*{val}", f"*{val}"

    # 規則 7：其餘合法值（含合法負溫）
    if flag is None or flag == 0 or (isinstance(flag, str) and flag.strip() in ("", "0")):
        return float(val), "ok", str(val)

    # 其他無法判讀的旗標：保留數值但標記原始旗標
    return float(val), f"flag:{flag}", str(val)


# --------------------------------------------------------------------------
# 4. PostgreSQL 存取（本機或 docker exec psql）
# --------------------------------------------------------------------------
def build_psql_command(env=None, user=None, db=None, field_sep=None) -> List[str]:
    env = os.environ if env is None else env
    host = (env.get("PGHOST") or "").strip()
    if host:
        cmd = ["psql", "-h", host, "-p", env.get("PGPORT") or "5432"]
    else:
        cmd = ["docker", "exec", "-i", DB_CONTAINER, "psql"]
    cmd += ["-U", user or env.get("PGUSER") or "thesis",
            "-d", db or env.get("PGDATABASE") or "thesis_recovery",
            "-v", "ON_ERROR_STOP=1"]
    if field_sep is not None:
        cmd += ["-t", "-A", "-F", field_sep]
    return cmd


class WeatherDb:
    def __init__(self) -> None:
        self.user: Optional[str] = None
        self.db: Optional[str] = None
        self.available = False
        self.tables: Dict[str, Dict[str, Any]] = {}
        self.daily_cols: Dict[str, Any] = {}
        self.daily_unique: List[str] = []
        self._discover()

    # -- low level ---------------------------------------------------------
    def exec_sql(self, sql: str, field_sep=None) -> subprocess.CompletedProcess:
        cmd = build_psql_command(user=self.user, db=self.db, field_sep=field_sep)
        try:
            res = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            res = subprocess.CompletedProcess(cmd, 1, "", str(exc))
        error = (res.stderr or "").strip()
        password = os.getenv("PGPASSWORD")
        if password:
            error = error.replace(password, "***")
        self.last_error = (error or f"psql exit {res.returncode}")[:500] if res.returncode else ""
        return res

    def _discover(self) -> None:
        if os.getenv("PGHOST", "").strip():
            self.user = os.getenv("PGUSER") or "thesis"
            self.db = os.getenv("PGDATABASE") or "thesis_recovery"
        else:
            res = subprocess.run(
                ["docker", "exec", DB_CONTAINER, "printenv", "POSTGRES_USER", "POSTGRES_DB"],
                capture_output=True, text=True, timeout=300,
            )
            vals = res.stdout.split() if res.returncode == 0 else []
            self.user = vals[0] if vals else "postgres"
            self.db = vals[1] if len(vals) > 1 else "thesis_recovery"

        rows = self.query_named(
            "SELECT n.nspname AS nspname, c.relname AS relname, a.attname AS attname, "
            "format_type(a.atttypid, a.atttypmod) AS type "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.oid "
            "WHERE c.relname IN ('weather','weather_daily') AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY n.nspname, c.relname, a.attnum",
            ("nspname", "relname", "attname", "type"),
        )
        if rows is None:
            self.available = False
            return

        grouped: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        for r in rows:
            key = (r["nspname"], r["relname"])
            grouped.setdefault(key, []).append(
                {"name": r["attname"], "type": r["type"], "schema": r["nspname"], "table": r["relname"]}
            )

        # 嚴格鎖定實體表 recovery.weather 與 automation.weather_daily（絕不誤選同名 view）
        if ("recovery", "weather") in grouped:
            self.tables["recovery.weather"] = {"schema": "recovery", "table": "weather", "cols": grouped[("recovery", "weather")]}
        if ("automation", "weather_daily") in grouped:
            self.tables["automation.weather_daily"] = {"schema": "automation", "table": "weather_daily", "cols": grouped[("automation", "weather_daily")]}

        if "automation.weather_daily" in self.tables:
            self.daily_cols = self.resolve_daily_cols(self.tables["automation.weather_daily"])
            self.daily_unique = self.unique_key(
                self.tables["automation.weather_daily"]["schema"], "weather_daily"
            )
        self.available = "automation.weather_daily" in self.tables

    def query(self, sql: str) -> Optional[List[Dict[str, str]]]:
        res = self.exec_sql(sql, field_sep="\x1f")
        if res.returncode != 0:
            return None
        out: List[Dict[str, str]] = []
        for line in (res.stdout or "").splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            out.append({f"c{i}": p for i, p in enumerate(parts)})
        return out

    def query_named(self, sql: str, names: Sequence[str]) -> Optional[List[Dict[str, str]]]:
        raw = self.query(sql)
        if raw is None:
            return None
        rows = []
        for r in raw:
            rows.append({names[i]: r.get(f"c{i}", "") for i in range(min(len(names), len(r)))})
        return rows

    # -- schema resolution -------------------------------------------------
    @staticmethod
    def resolve_daily_cols(meta: Dict[str, Any]) -> Dict[str, Any]:
        cols = meta["cols"]
        names = [c["name"] for c in cols]
        types = {c["name"]: c["type"] for c in cols}

        def pick(cands: Sequence[str]) -> Optional[str]:
            for c in cands:
                if c in names:
                    return c
            return None

        res: Dict[str, Any] = {
            "station": pick(["stno", "stn_id", "stnId", "station_id", "station", "stn", "site_id"]),
            "date": pick(["date", "ym", "stat_date", "data_date", "day", "dt", "obs_date"]),
            "source": pick(["source", "source_name", "data_source", "src"]),
            "values": {},
            "flags": {},
            "json_col": pick(["vars", "variables", "payload", "extra", "values", "data"]),
            "var_col": pick(["var", "variable", "item", "element", "param", "code"]),
            "value_col": pick(["value", "val"]),
            "flag_col": pick(["flag", "quality_flag", "qflag", "flag_name"]),
        }
        for v in VARS:
            res["values"][v] = pick([v, f"{v}_value", f"value_{v}", f"d_{v}"])
            res["flags"][v] = pick([f"{v}_flag", f"flag_{v}", f"{v}_quality", f"quality_{v}"])
        res["types"] = types
        return res

    def unique_key(self, schema: str, table: str) -> List[str]:
        rows = self.query_named(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = "
            f"'{schema}' AND tablename = '{table}' AND indexdef LIKE '%UNIQUE%'",
            ["indexdef"],
        )
        cols: List[str] = []
        if rows:
            for r in rows:
                m = re.search(r"\((.*)\)", r.get("indexdef", ""))
                if m:
                    for part in m.group(1).split(","):
                        name = part.strip().strip('"')
                        if name and name not in cols:
                            cols.append(name)
        return cols

    # -- monthly completeness ---------------------------------------------
    def monthly_counts(self, table_key: str) -> Dict[str, Dict[str, int]]:
        """回傳 {stno: {"YYYY-MM": 列數}}。"""
        meta = self.tables.get(table_key)
        if not meta:
            return {}
        cols = meta["cols"]
        names = [c["name"] for c in cols]
        types = {c["name"]: c["type"] for c in cols}

        def pick(cands: Sequence[str]) -> Optional[str]:
            for c in cands:
                if c in names:
                    return c
            return None

        stn = pick(["stno", "stn_id", "stnId", "station_id", "station", "stn", "site_id"])
        date = pick(["date", "ym", "stat_date", "data_date", "day", "dt", "obs_date", "month"])
        if not stn or not date:
            log(f"  ! {table_key}: 無法定位站號/日期欄位（欄位: {names}）")
            return {}

        sample = self.query(f'SELECT "{date}" FROM "{meta["schema"]}"."{meta["table"]}" LIMIT 5')
        sample_val = ""
        if sample:
            sample_val = list(sample[0].values())[0] if sample[0] else ""
        dtype = types.get(date, "")
        if "date" in dtype or "time" in dtype:
            expr = f'to_char("{date}", \'YYYY-MM\')'
        elif re.match(r"^\d{6}$", sample_val or ""):
            expr = f"to_char(to_date(\"{date}\", 'YYYYMM'), 'YYYY-MM')"
        else:
            expr = f"\"{date}\""

        rows = self.query_named(
            f'SELECT "{stn}" AS stn, {expr} AS ym, COUNT(*) AS cnt '
            f'FROM "{meta["schema"]}"."{meta["table"]}" GROUP BY 1, 2',
            ["stn", "ym", "cnt"],
        )
        out: Dict[str, Dict[str, int]] = {}
        for r in rows or []:
            stn_v = (r.get("stn") or "").strip()
            ym_v = (r.get("ym") or "").strip()
            try:
                cnt = int(r.get("cnt") or 0)
            except ValueError:
                continue
            if not stn_v or not ym_v:
                continue
            if not re.match(r"^\d{4}-\d{2}$", ym_v):
                continue
            out.setdefault(stn_v, {})[ym_v] = cnt
        return out

    # -- upsert ------------------------------------------------------------
    def upsert_daily(self, rows: List[Dict[str, Any]]) -> Tuple[bool, str]:
        """批次冪等 upsert。rows: [{stno, date, vars:{var:(value,flag,raw)}}]"""
        if not rows:
            return True, "no rows"
        if not self.available:
            return False, "automation.weather_daily 不存在或無法連線"

        cols = self.daily_cols
        station_col = cols.get("station")
        date_col = cols.get("date")
        if not station_col or not date_col:
            return False, f"缺少 station/date 欄位（欄位: {list(cols['types'].keys())}）"

        value_cols = {v: cols["values"].get(v) for v in VARS if cols["values"].get(v)}
        flag_cols = {v: cols["flags"].get(v) for v in VARS if cols["flags"].get(v)}
        json_col = cols.get("json_col")
        var_col = cols.get("var_col")
        value_col = cols.get("value_col")
        flag_col = cols.get("flag_col")
        source_col = cols.get("source")

        conflict_cols = [c for c in self.daily_unique if c in cols["types"]]
        if not conflict_cols:
            conflict_cols = [c for c in (station_col, date_col) if c]

        def conflict_clause(fields: List[str]) -> str:
            keys = [c for c in conflict_cols if c in fields]
            if not keys:
                return " ON CONFLICT DO NOTHING;"
            target = ", ".join(f'"{c}"' for c in keys)
            updates = [f'"{c}" = EXCLUDED."{c}"' for c in fields if c not in keys]
            if "fetched_at" in cols["types"]:
                updates.append('"fetched_at" = now()')
            action = "UPDATE SET " + ", ".join(updates) if updates else "NOTHING"
            return f" ON CONFLICT ({target}) DO {action};"

        chunks: List[str] = []

        if value_cols:
            # 寬表：每列一站一天（明確寫入 automation.weather_daily 完整欄位：數值 + raw_tokens + quality_flags）
            fields = [station_col, date_col] + list(value_cols.values()) + ["raw_tokens", "quality_flags"]
            if source_col:
                fields += [source_col]

            def build(chunk: List[Dict[str, Any]]) -> str:
                vals: List[str] = []
                for r in chunk:
                    raw_toks = {v: (r["vars"][v][2] if v in r["vars"] else "") for v in VARS}
                    qflags = {v: (r["vars"][v][1] if v in r["vars"] else "not_provided") for v in VARS}
                    cells = [sql_literal(r["stno"]), sql_literal(r["date"])]
                    for v in value_cols.keys():
                        val_v = r["vars"][v][0] if v in r["vars"] else None
                        cells.append(sql_literal(val_v))
                    cells.append(sql_literal(json.dumps(raw_toks, ensure_ascii=False)) + "::jsonb")
                    cells.append(sql_literal(json.dumps(qflags, ensure_ascii=False)) + "::jsonb")
                    if source_col:
                        cells.append(sql_literal(SOURCE_TAG))
                    vals.append("(" + ", ".join(cells) + ")")
                collist = ", ".join(f'"{c}"' for c in fields)
                stmt = (
                    f'INSERT INTO "{self.tables["automation.weather_daily"]["schema"]}".'
                    f'"weather_daily" ({collist}) VALUES ' + ", ".join(vals)
                )
                return stmt + conflict_clause(fields)

            chunks = [build(rows[i:i + 300]) for i in range(0, len(rows), 300)]
        elif var_col and value_col:
            # 長表：一列一站一天一變數
            fields = [station_col, date_col, var_col, value_col]
            if flag_col:
                fields.append(flag_col)
            if source_col:
                fields.append(source_col)

            long_rows: List[Tuple[str, str, str, Optional[float], Optional[str]]] = []
            for r in rows:
                for v in VARS:
                    if v in r["vars"]:
                        num, flag = r["vars"][v][0], r["vars"][v][1]
                        long_rows.append((r["stno"], r["date"], v, num, flag))
            if not long_rows:
                return True, "no long rows"

            def build_long(chunk: List[Tuple[str, str, str, Optional[float], Optional[str]]]) -> str:
                vals = []
                for stno, d, v, num, flag in chunk:
                    cells = [sql_literal(stno), sql_literal(d), sql_literal(v), sql_literal(num)]
                    if flag_col:
                        cells.append(sql_literal(flag))
                    if source_col:
                        cells.append(sql_literal(SOURCE_TAG))
                    vals.append("(" + ", ".join(cells) + ")")
                collist = ", ".join(f'"{c}"' for c in fields)
                stmt = (
                    f'INSERT INTO "{self.tables["automation.weather_daily"]["schema"]}".'
                    f'"weather_daily" ({collist}) VALUES ' + ", ".join(vals)
                )
                return stmt + conflict_clause(fields)

            chunks = [build_long(long_rows[i:i + 300]) for i in range(0, len(long_rows), 300)]
        elif json_col:
            # JSONB 欄位
            fields = [station_col, date_col, json_col]
            if source_col:
                fields.append(source_col)

            def build_json(chunk: List[Dict[str, Any]]) -> str:
                vals = []
                for r in chunk:
                    payload = {
                        v: {"value": r["vars"][v][0], "flag": r["vars"][v][1]}
                        for v in VARS
                        if v in r["vars"]
                    }
                    cells = [sql_literal(r["stno"]), sql_literal(r["date"]), sql_literal(json.dumps(payload, ensure_ascii=False))]
                    if source_col:
                        cells.append(sql_literal(SOURCE_TAG))
                    vals.append("(" + ", ".join(cells) + ")")
                collist = ", ".join(f'"{c}"' for c in fields)
                stmt = (
                    f'INSERT INTO "{self.tables["automation.weather_daily"]["schema"]}".'
                    f'"weather_daily" ({collist}) VALUES ' + ", ".join(vals)
                )
                return stmt + conflict_clause(fields)

            chunks = [build_json(rows[i:i + 300]) for i in range(0, len(rows), 300)]
        else:
            return False, (
                "automation.weather_daily 欄位無法對應（既有欄位: "
                f"{list(cols['types'].keys())}）"
            )

        errors: List[str] = []
        for stmt in chunks:
            res = self.exec_sql(stmt)
            if res.returncode != 0:
                errors.append(self.last_error)
        if errors:
            return False, " | ".join(errors[:3])
        return True, f"upsert {len(rows)} 列（{len(chunks)} 批）"


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value) if not isinstance(value, float) else f"{value!r}"
    s = str(value).replace("'", "''")
    return f"'{s}'"


# --------------------------------------------------------------------------
# 5. Progress
# --------------------------------------------------------------------------
def load_progress() -> Dict[str, Any]:
    if PROGRESS_PATH.exists():
        try:
            with PROGRESS_PATH.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {
        "run_id": RUN_ID,
        "source": SOURCE_TAG,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "updated_at": None,
        "stations": {},
        "months": {},
        "summary": {"stations_total": 0, "stations_done": 0, "months_fetched": 0,
                    "months_skipped_db": 0, "months_from_cache": 0, "months_failed": 0},
    }


def save_progress(progress: Dict[str, Any]) -> None:
    progress["updated_at"] = datetime.now().isoformat(timespec="seconds")
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PROGRESS_PATH.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(progress, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, PARITY_PATH.parent / PROGRESS_PATH.name)


# --------------------------------------------------------------------------
# 6. CSV parity
# --------------------------------------------------------------------------
CSV_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("pp01", ("雨量", "降雨", "累積雨量", "precip", "rain")),
    ("tx01", ("平均氣溫", "氣溫", "avg temp", "mean temp")),
    ("tx02", ("最高", "max temp")),
    ("rh01", ("濕度", "humid")),
    ("wd01", ("風速", "wind")),
    ("ps01", ("氣壓", "pressure")),
]


def parse_csv_cell(cell: str) -> Tuple[Optional[float], str, str]:
    """回傳 (數值|None, 大類, 原始字串)。大類: ok / starred / missing"""
    s = (cell or "").strip()
    if s == "":
        return None, "missing", ""
    if s in ("/", "//"):
        return None, "missing", "/"
    if s in ("-", "--"):
        return None, "missing", "-"
    if s.upper() == "T":
        return None, "missing", "T"
    if "*" in s:
        num = _as_number(s.replace("*", "").strip())
        return (num, "starred", s)
    num = _as_number(s)
    if num is None:
        return None, "missing", s
    return num, "ok", s


def parse_cwa_monthly_csv(path: Path) -> Dict[str, Dict[str, Tuple[Optional[float], str, str]]]:
    """解析 CWA 月統計 CSV → {日期: {var: (值, 大類, 原始)}}"""
    if not path.exists():
        raise SystemExit(f"[FATAL] 找不到 parity 參考 CSV: {path}")

    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        rows = list(csv.reader(fh))

    header_idx = None
    for i, row in enumerate(rows):
        nonempty = [c.strip() for c in row if c.strip()]
        if len(nonempty) < 3:
            continue
        # 表頭：含非數字欄位，且下一列看起來像資料
        if i + 1 < len(rows) and rows[i + 1] and any(_as_number(c) is not None or c.strip() for c in rows[i + 1]):
            has_text = any(not _as_number(c) and c.strip() for c in row)
            if has_text:
                header_idx = i
                break
    if header_idx is None:
        raise SystemExit(f"[FATAL] 無法在 CSV 中定位表頭: {path}")

    # CWA CODiS 月報 CSV：第 1 列中文表頭、第 2 列英文表頭、第 3 列起 ObsTime 為日 (01..31)
    header = [c.strip() for c in rows[1]] if len(rows) > 1 and "ObsTime" in [x.strip() for x in rows[1]] else [c.strip() for c in rows[header_idx]]
    data_start = 2 if header is not None and "ObsTime" in header else header_idx + 1
    en_map = {"Precp": "pp01", "Temperature": "tx01", "T Max": "tx02", "RH": "rh01", "WS": "wd01", "StnPres": "ps01"}
    col_var: Dict[int, str] = {}
    for idx, col in enumerate(header):
        if col in en_map:
            col_var[idx] = en_map[col]
    date_col = header.index("ObsTime") if "ObsTime" in header else 0
    ym_match = re.search(r"(\d{4})(\d{2})", path.name)
    ym_prefix = f"{ym_match.group(1)}-{ym_match.group(2)}" if ym_match else ""

    out: Dict[str, Dict[str, Tuple[Optional[float], str, str]]] = {}
    for row in rows[data_start:]:
        if not row or date_col >= len(row):
            continue
        raw_date = (row[date_col] or "").strip()
        if not raw_date or not re.search(r"\d", raw_date):
            continue
        if re.fullmatch(r"\d{1,2}", raw_date) and ym_prefix:
            date = f"{ym_prefix}-{int(raw_date):02d}"
        else:
            date = normalize_date(raw_date)
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            continue
        bucket = out.setdefault(date, {})
        for idx, var in col_var.items():
            if idx >= len(row):
                continue
            bucket[var] = parse_csv_cell(row[idx])
    return out


def category_of(flag: str) -> str:
    if flag.startswith("starred"):
        return "starred"
    if flag in ("ok",) or flag == "":
        return "ok"
    return "missing"


def starred_number(flag: str) -> Optional[float]:
    m = re.search(r"\*(-?\d+(?:\.\d+)?)", flag)
    return float(m.group(1)) if m else None


def run_parity_check(db: Optional[WeatherDb] = None, client: Optional[_StationClient] = None,
                     force_refetch: bool = False) -> int:
    """比對 CODiS 月報表 vs 本機 CWA 月統計 CSV。回傳 exit code。"""
    log("=== Parity 檢查：寶山 C0D580 202611 ===")
    if not PARITY_CSV.exists():
        log(f"[FATAL] 找不到 {PARITY_CSV}")
        return 2

    csv_data = parse_cwa_monthly_csv(PARITY_CSV)
    log(f"  CSV 解析出 {len(csv_data)} 天，欄位: {sorted({v for d in csv_data.values() for v in d})}")

    raw_path = RAW_DIR / PARITY_STNO / f"{PARITY_MONTH}.json"
    payload = None
    if raw_path.exists() and raw_path.stat().st_size > 0 and not force_refetch:
        try:
            with raw_path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
            log(f"  沿用本地 raw: {raw_path}")
        except Exception as exc:
            log(f"  ! raw 讀檔失敗（{exc}），改為重新抓取")
            payload = None
    if payload is None:
        if client is None:
            log("[FATAL] 無 raw 檔且未提供 browser client")
            return 2
        stn_types = candidate_station_types(PARITY_STNO, None)
        text, note, used = fetch_with_retry(client, PARITY_STNO, "2026-11", stn_types)
        if text is None:
            log(f"[FATAL] CODiS 抓取失敗: {note}")
            return 2
        payload = json.loads(text)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        with raw_path.open("w", encoding="utf-8") as fh:
            fh.write(text)
        log(f"  已抓取並落地: {raw_path}（stn_type={used}）")

    records = extract_records(payload)
    api_vars = build_daily_vars(records)
    log(f"  CODiS 解析出 {len(api_vars)} 天")

    report: Dict[str, Any] = {
        "run_id": RUN_ID,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "station": PARITY_STNO,
        "month": "2026-11",
        "csv_file": str(PARITY_CSV),
        "csv_days": len(csv_data),
        "api_days": len(api_vars),
        "variables": list(VARS),
        "total_cells": 0,
        "matched_cells": 0,
        "mismatches": [],
        "missing_in_api": sorted(set(csv_data) - set(api_vars)),
        "extra_in_api": sorted(set(api_vars) - set(csv_data)),
        "status": "FAIL",
    }

    for date in sorted(set(csv_data) & set(api_vars)):
        for var in VARS:
            if var not in csv_data[date] and var not in api_vars[date]:
                continue
            report["total_cells"] += 1
            csv_val, csv_cat, csv_raw = csv_data[date].get(var, (None, "missing", ""))
            api_num, api_flag = api_vars[date].get(var, (None, "missing"))
            api_val, api_flag_norm, api_show = convert_flag(var, api_num, api_flag)
            api_cat = category_of(api_flag_norm)

            ok = True
            detail = ""
            if csv_cat != api_cat:
                ok = False
                detail = f"category mismatch (csv={csv_cat} api={api_cat})"
            elif api_cat == "ok":
                if csv_val is None or api_val is None or abs(csv_val - api_val) > 0.051:
                    ok = False
                    detail = f"value mismatch (csv={csv_val} api={api_val})"
            elif api_cat == "starred":
                sn = starred_number(api_flag_norm)
                if sn is not None and csv_val is not None and abs(sn - csv_val) > 0.051:
                    ok = False
                    detail = f"starred value mismatch (csv={csv_val} api=*{sn})"
            if ok:
                report["matched_cells"] += 1
            else:
                report["mismatches"].append(
                    {
                        "date": date,
                        "var": var,
                        "csv_value": csv_val,
                        "csv_raw": csv_raw,
                        "csv_category": csv_cat,
                        "api_value": api_val,
                        "api_flag": api_flag_norm,
                        "api_show": api_show,
                        "api_category": api_cat,
                        "detail": detail,
                    }
                )

    if report["total_cells"] == 0:
        report["status"] = "FAIL"
    elif report["matched_cells"] == report["total_cells"] and not report["missing_in_api"]:
        report["status"] = "PASS"
    else:
        report["status"] = "FAIL"

    report["match_rate"] = (
        round(report["matched_cells"] / report["total_cells"], 6) if report["total_cells"] else 0.0
    )

    RUN_DIR.mkdir(parents=True, exist_ok=True)
    with PARITY_PATH.open("w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    log(
        f"  結果: {report['matched_cells']}/{report['total_cells']} cells 吻合 "
        f"({report['match_rate'] * 100:.2f}%) → {report['status']}"
    )
    if report["missing_in_api"]:
        log(f"  ! CSV 有但 CODiS 缺的天數: {len(report['missing_in_api'])}")
    for mm in report["mismatches"][:10]:
        log(f"  ! {mm['date']} {mm['var']}: {mm['detail']}")

    log(f"  報告: {PARITY_PATH}")
    return 0 if report["status"] == "PASS" else 1


# --------------------------------------------------------------------------
# 7. 主流程
# --------------------------------------------------------------------------
def station_months(station: Dict[str, Any], months: List[str]) -> List[str]:
    opened = station.get("opened_year")
    if not opened:
        return months
    return [m for m in months if int(m[:4]) >= int(opened)]


def process_station(
    station: Dict[str, Any],
    months: List[str],
    client: _StationClient,
    db: Optional[WeatherDb],
    progress: Dict[str, Any],
    dry_run: bool,
    delay: float,
    skip_db: bool = True,
    refresh_empty_cache: bool = False,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    stno = station["stno"]
    log(f"--- {stno} {station['stname']}（parks={station['parks']}）---")

    rec = {
        "stno": stno,
        "stname": station["stname"],
        "parks": station["parks"],
        "opened_year": station.get("opened_year"),
        "months_total": 0,
        "months_fetched": 0,
        "months_from_cache": 0,
        "months_skipped_db": 0,
        "months_failed": 0,
        "rows_upserted": 0,
        "failed": [],
        "done": False,
    }

    current_ym = current_taipei_date().strftime("%Y-%m")
    check_db = skip_db and not force_refresh and any(ym != current_ym for ym in months)
    recovery_counts, daily_counts = {}, {}
    if check_db and db and db.available:
        recovery_counts = db.monthly_counts("recovery.weather")
        daily_counts = db.monthly_counts("automation.weather_daily")

    all_rows: List[Dict[str, Any]] = []
    attribute = station.get("attribute") or station_attribute(stno, station["stname"])
    stn_types = candidate_station_types(stno, attribute)

    for ym in months:
        rec["months_total"] += 1
        need = days_in_month(ym)

        refresh = force_refresh or ym == current_ym
        if skip_db and not refresh:
            rc = recovery_counts.get(stno, {}).get(ym, 0)
            dc = daily_counts.get(stno, {}).get(ym, 0)
            if rc >= need and dc >= need:
                rec["months_skipped_db"] += 1
                progress["months"].setdefault(stno, {})[ym] = "skipped_db"
                continue

        raw_path = RAW_DIR / stno / f"{ym.replace('-', '')}.json"
        payload = None
        from_cache = False
        if not refresh and raw_path.exists() and raw_path.stat().st_size > 0:
            try:
                with raw_path.open("r", encoding="utf-8") as fh:
                    payload = json.load(fh)
                if (refresh_empty_cache or not skip_db) and not payload_has_records(payload):
                    payload = None
                from_cache = payload is not None
            except Exception:
                payload = None

        if payload is None:
            if dry_run:
                progress["months"].setdefault(stno, {})[ym] = "dry_run"
                continue
            text, note, used = fetch_with_retry(client, stno, ym, stn_types)
            if text is None:
                rec["months_failed"] += 1
                rec["failed"].append({"ym": ym, "reason": note or "fetch failed"})
                progress["months"].setdefault(stno, {})[ym] = "failed"
                log(f"  ! {ym} 抓取失敗：{note}")
                continue
            payload = json.loads(text)
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            with raw_path.open("w", encoding="utf-8") as fh:
                fh.write(text)
            rec["months_fetched"] += 1
            progress["months"].setdefault(stno, {})[ym] = "fetched"
            time.sleep(delay)
        else:
            rec["months_from_cache"] += 1
            progress["months"].setdefault(stno, {})[ym] = "from_cache"

        api_vars = build_daily_vars(extract_records(payload))
        month_rows = 0
        for date, row in api_vars.items():
            if not date.startswith(ym.replace("-", "")) and not date.startswith(ym):
                continue
            variables: Dict[str, Tuple[Optional[float], str, str]] = {}
            for var in VARS:
                if var not in row:
                    continue
                num, raw_flag = row[var]
                value, flag_norm, show = convert_flag(var, num, raw_flag)
                variables[var] = (value, flag_norm, show)
            if variables:
                all_rows.append({"stno": stno, "date": date, "vars": variables})
                month_rows += 1

        log(f"  {ym}: {month_rows} 天（{'cache' if from_cache else 'fetch'}）")

    if all_rows and db and db.available and not dry_run:
        ok, msg = db.upsert_daily(all_rows)
        if ok:
            rec["rows_upserted"] = len(all_rows)
            log(f"  ✓ upsert {len(all_rows)} 列 → automation.weather_daily（{msg}）")
        else:
            rec["failed"].append({"ym": "*", "reason": f"upsert 失敗: {msg}"})
            log(f"  ! upsert 失敗: {msg}")
    elif all_rows and dry_run:
        rec["rows_upserted"] = len(all_rows)
        log(f"  (dry-run) 將 upsert {len(all_rows)} 列")

    rec["done"] = not rec["failed"]
    progress["stations"][stno] = rec
    s = progress["summary"]
    s["stations_done"] = s.get("stations_done", 0) + int(rec["done"])
    s["months_fetched"] += rec["months_fetched"]
    s["months_skipped_db"] += rec["months_skipped_db"]
    s["months_from_cache"] += rec["months_from_cache"]
    s["months_failed"] += rec["months_failed"]
    if not dry_run:
        save_progress(progress)
    return rec


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="抓取 CODiS report_month 全站資料 → automation.weather_daily",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--verify-parity", action="store_true",
                        help="與本機 CWA 月統計 CSV 做逐日數值/旗標大類比對")
    parser.add_argument("--parks", nargs="*", default=None,
                        help="只處理指定 park（例: central southern hsinchu）；未給＝全部")
    parser.add_argument("--transport", choices=("auto", "http", "playwright"), default="auto")
    parser.add_argument("--stations", nargs="+", metavar="STNO", help="只處理指定站號")
    parser.add_argument("--recent-months", type=int, metavar="N", help="強制更新至台北當月的最近 N 個月")
    parser.add_argument("--refresh-empty-cache", action="store_true", help="重新抓取空白或無效快取")
    parser.add_argument("--start-month", default="2016-01", help="起始月份 YYYY-MM")
    parser.add_argument("--end-month", default="2026-11", help="結束月份 YYYY-MM")
    parser.add_argument("--delay", type=float, default=0.35, help="每次請求後的禮貌延遲（秒）")
    parser.add_argument("--max-stations", type=int, default=0, help="最多處理幾站（0＝不限）")
    parser.add_argument("--dry-run", action="store_true", help="只規劃不抓取／不寫 DB")
    parser.add_argument("--no-db-skip", action="store_true", help="忽略 DB 已收錄月份並重抓空快取")
    parser.add_argument("--config", default=str(CONFIG_PATH), help="parks_config.json 路徑")
    parser.add_argument("--refetch-parity", action="store_true", help="parity 檢查時重新抓 raw")
    args = parser.parse_args(argv)

    client_class = CodisClient if args.transport == "playwright" else CodisHttpClient
    if args.recent_months is not None:
        try:
            months = recent_months(args.recent_months)
        except ValueError as exc:
            parser.error(str(exc))
        args.start_month, args.end_month = months[0], months[-1]
    else:
        months = month_range(args.start_month, args.end_month)
        if not months:
            parser.error("起始月份不能晚於結束月份")

    stations = load_stations(Path(args.config))
    log(f"設定檔載入完成：{len(stations)} 站（去重後）")

    if args.stations:
        requested = {x.strip().upper() for x in args.stations}
        for unknown in sorted(requested - {st["stno"].upper() for st in stations}):
            log(f"[WARN] 找不到測站 {unknown}")
        stations = [st for st in stations if st["stno"].upper() in requested]

    if args.parks:
        park_order = [p.strip().lower() for p in args.parks if p and p.strip().lower() not in ("all", "*")]
        if park_order:
            wanted = set(park_order)
            filtered = [s for s in stations if wanted & set(s["parks"])]
            rank = {pk: i for i, pk in enumerate(park_order)}
            filtered.sort(key=lambda s: (min(rank[pk] for pk in s["parks"] if pk in rank), s["stno"]))
            log(f"park 過濾與排序 {park_order} → {len(filtered)} 站")
            stations = filtered

    if args.max_stations and args.max_stations > 0:
        stations = stations[: args.max_stations]
        log(f"--max-stations → 取前 {len(stations)} 站")

    if args.verify_parity:
        db = WeatherDb()
        client: Optional[_StationClient] = None
        try:
            client = client_class(delay=args.delay)
            client.start()
        except Exception as exc:
            log(f"[WARN] 無法啟動 CODiS 客戶端（{exc}），僅能使用本地 raw")
        try:
            return run_parity_check(db=db, client=client, force_refetch=args.refetch_parity)
        finally:
            if client:
                client.close()

    log(f"月份範圍：{months[0]} → {months[-1]}（{len(months)} 個月）")

    db = WeatherDb()
    if db.available:
        log(f"DB 已連線：{db.user}@{db.db}；automation.weather_daily 欄位: "
            f"{list(db.daily_cols.get('types', {}).keys())}")
    else:
        log(f"[WARN] DB 不可用（{getattr(db, 'last_error', '')}），僅寫 raw 檔")

    progress = load_progress()
    progress["run_id"] = RUN_ID
    progress["source"] = SOURCE_TAG
    # 保留逐月進度，摘要僅統計本次選取的站點。
    progress["summary"] = {
        "stations_total": len(stations), "stations_done": 0, "months_fetched": 0,
        "months_skipped_db": 0, "months_from_cache": 0, "months_failed": 0,
    }
    progress["config"] = {
        "start_month": args.start_month,
        "end_month": args.end_month,
        "delay": args.delay,
        "dry_run": args.dry_run,
        "parks": args.parks,
    }
    failed = not db.available
    if not args.dry_run:
        save_progress(progress)

    client = None
    if not args.dry_run:
        client = client_class(delay=args.delay)
        client.start()
    try:
        for st in stations:
            months_for_st = station_months(st, months)
            if not months_for_st:
                log(f"--- {st['stno']} {st['stname']}：opened_year={st.get('opened_year')} 晚於範圍，跳過 ---")
                progress["stations"][st["stno"]] = {
                    "stno": st["stno"], "stname": st["stname"], "parks": st["parks"],
                    "opened_year": st.get("opened_year"), "months_total": 0,
                    "months_fetched": 0, "months_from_cache": 0, "months_skipped_db": 0,
                    "months_failed": 0, "rows_upserted": 0, "failed": [], "done": True,
                    "note": "opened_year 晚於查詢範圍",
                }
                progress["summary"]["stations_done"] += 1
                if not args.dry_run:
                    save_progress(progress)
                continue
            result = process_station(
                st, months_for_st, client, db, progress,
                dry_run=args.dry_run, delay=args.delay, skip_db=not args.no_db_skip,
                refresh_empty_cache=args.refresh_empty_cache,
                force_refresh=args.recent_months is not None,
            )
            failed |= not result["done"]
    finally:
        if client:
            client.close()

    s = progress["summary"]
    log(
        f"=== 結束：完成 {s['stations_done']}/{s['stations_total']} 站 | "
        f"fetched={s['months_fetched']} cache={s['months_from_cache']} "
        f"skipped_db={s['months_skipped_db']} failed={s['months_failed']} ==="
    )
    if not args.dry_run:
        log(f"progress: {PROGRESS_PATH}")
    return int(failed and not args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
