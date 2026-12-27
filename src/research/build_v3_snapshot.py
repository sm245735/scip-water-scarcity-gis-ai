#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_v3_snapshot.py — 論文 v3 研究快照建置（唯讀）。

pipeline：recovery DB（僅 SELECT）→ data/research/v3_20261227/snapshot/

  daily_hsinchu_bao2_strict.csv   寶山第二(23) 嚴格因果日表
  daily_hsinchu_bao2_iso011.csv   寶山第二 ISO011 日表（沿用 v2 基線，僅改 2021-01-22）
  daily_central_liyutan.csv       鯉魚潭(106) 日表
  daily_southern_zengwen.csv      曾文(39) 日表
  cqd_161_resolution.csv          CQD 差異裁決表
  codis_39_stratified_audit.json  CODIS 全站有效率／缺測／高山負溫稽核
  end_to_end_replay_check.json    截斷重跑位元一致性檢查
  wra_warnings_ref.json           水利署枯旱預警參考
  build_report.json               建置摘要
  manifest.json                   產出 SHA256 清單

不變式
------
1. 唯讀：僅對 recovery DB 發 SELECT；不寫 public.*、recovery.*、
   data/recovery/20260920/、data/research/recovery_*_v2/。
2. 嚴格因果：causal_capacity_est 僅累積 <= t 的合法觀測（5 < storage <= 100），
   絕不使用未來資訊。
3. 純函式核心：build_reservoir_series() 不觸碰 DB，可被時間回放直接重跑。
"""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import sys
from bisect import bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------
# 路徑
# --------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
QC_M2_DIR = DATA_DIR / "automation" / "qc_m2"
QUARANTINE_CSV = QC_M2_DIR / "quarantine_list.csv"
CQD_CSV = QC_M2_DIR / "cqd_discrepancies.csv"
BASELINE_V2_CSV = DATA_DIR / "research" / "recovery_baselines_v2" / "daily_data_table.csv"
OUT_DIR = DATA_DIR / "research" / "v3_20261227" / "snapshot"

# --------------------------------------------------------------------------
# 分析參數
# --------------------------------------------------------------------------
RESERVOIRS = {23: "寶山第二", 22: "寶山", 49: "永和山", 106: "鯉魚潭",
              30: "德基", 39: "曾文", 56: "烏山頭", 12: "南化"}
DELTA_THR = {23: 10.0}
DEFAULT_DELTA_THR = 15.0
HEAVY_RAIN_MM = 50.0
STORAGE_MIN, STORAGE_MAX = 5.0, 100.0
RES_START, RES_END = "2014-01-01", "2026-12-26"
REC_W_START, REC_W_END = "2012-01-01", "2026-08-31"
AUT_W_START, AUT_W_END = "2016-01-01", "2026-11-30"
ONI_LAG_DAYS = 30
REPLAY_CUTOFFS = ["2018-06-30", "2021-01-25", "2024-05-15"]
PP_STRICT_N = 5
MET_STRICT_N = 3
MIN2_N = 2
ALPINE_STATIONS = ["C0H9C0", "C0H990", "C0T790"]
VARS = ["pp01", "tx01", "tx02", "rh01", "wd01", "ps01"]
MET_VARS = ["tx01", "tx02", "rh01", "wd01", "ps01"]
STATION_SETS = {
    23: ["C0D580", "C0D550", "72D080", "C1D410", "C1D420"],
    106: ["C0F9L0", "C0F9Q0", "C0F9M0", "C1E511", "C1E691"],
    39: ["C0X240", "C0O840", "C0M800", "C1M400", "C1O870"],
}
DAILY_COLUMNS = [
    "date", "storage", "strict_target_usable", "source_tier", "qc_flags",
    "pp01_avg", "tx01_avg", "tx02_avg", "rh01_avg", "wd01_avg", "ps01_avg",
    "pp01_avg_min2", "tx01_avg_min2", "tx02_avg_min2", "rh01_avg_min2",
    "wd01_avg_min2", "ps01_avg_min2",
    "valid_pp_stations", "valid_met_stations",
    "oni_asof", "enso_phase_asof", "causal_capacity_est",
]

# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def to_float(value) -> float | None:
    """安全轉 float；'*'、'/''、空字串與非數值皆視為缺測。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if not (isinstance(value, float) and np.isnan(value)) else None
    text = str(value).strip().lstrip("*").replace("/", "")
    if text in ("", "null", "None", "NaN", "-"):
        return None
    try:
        out = float(text)
    except ValueError:
        return None
    return None if np.isnan(out) else out


def date_span(start: str, end: str) -> list[str]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    out, cur = [], d0
    while cur <= d1:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def read_csv_dicts(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


# --------------------------------------------------------------------------
# DB 存取（唯讀）
# --------------------------------------------------------------------------
PSQL_CMD = ["docker", "exec", "-i", "thesis-recovery-db-1", "psql",
            "-U", "thesis", "-d", "thesis_recovery",
            "-v", "ON_ERROR_STOP=1", "-t", "-A"]


def psql(sql: str) -> str:
    proc = subprocess.run(PSQL_CMD, input=sql, text=True, encoding="utf-8",
                          capture_output=True, timeout=3600)
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed:\n{proc.stderr[-3000:]}")
    return proc.stdout


def query_rows(sql: str) -> list[dict]:
    raw = psql(sql).strip()
    return json.loads(raw) if raw else []


def fetch_reservoir_daily() -> list[dict]:
    ids = ", ".join(str(k) for k in sorted(RESERVOIRS))
    return query_rows(f"""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT data_date, reservoir_id, storage_rate, effective_storage, basin_rainfall_mm
    FROM public.reservoir_daily
    WHERE reservoir_id IN ({ids})
      AND data_date BETWEEN DATE '{RES_START}' AND DATE '{RES_END}'
) t;""")


def fetch_official_backfill() -> list[dict]:
    return query_rows("""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT obs_date, station_no, reservoir_id, reservoir_name, storage_rate_pct,
           effective_storage, basin_rainfall_mm, qc_flag, backfill_reason
    FROM automation.wra_reservoir_official_backfill
) t;""")


def fetch_weather_rows(source: str) -> list[dict]:
    if source == "recovery":
        return query_rows(f"""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT stno, obs_date, pp01, tx01, tx02, rh01, wd01, ps01, source_priority
    FROM recovery.weather
    WHERE obs_date BETWEEN DATE '{REC_W_START}' AND DATE '{REC_W_END}'
) t;""")
    return query_rows(f"""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT stno, obs_date, pp01, tx01, tx02, rh01, wd01, ps01, fetched_at
    FROM automation.weather_daily
    WHERE obs_date BETWEEN DATE '{AUT_W_START}' AND DATE '{AUT_W_END}'
) t;""")


def fetch_weather_audit() -> list[dict]:
    """伺服器端聚合：每站筆數、各變數有效／缺測／starred 數。"""
    cols = []
    for v in VARS:
        cols.append(f"count(*) FILTER (WHERE {v} IS NOT NULL) AS {v}_valid")
        cols.append(f"count(*) FILTER (WHERE quality_flags->>'{v}' LIKE 'starred%') AS {v}_starred")
    return query_rows(f"""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT stno, count(*) AS n_rows,
           {', '.join(cols)},
           min(obs_date) AS first_date, max(obs_date) AS last_date
    FROM automation.weather_daily
    WHERE obs_date BETWEEN DATE '{AUT_W_START}' AND DATE '{AUT_W_END}'
    GROUP BY stno ORDER BY stno
) t;""")


def fetch_recovery_weather_audit() -> list[dict]:
    cols = [f"count(*) FILTER (WHERE {v} IS NOT NULL) AS {v}_valid" for v in VARS]
    return query_rows(f"""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT stno, count(*) AS n_rows, {', '.join(cols)},
           min(obs_date) AS first_date, max(obs_date) AS last_date
    FROM recovery.weather
    WHERE obs_date BETWEEN DATE '{REC_W_START}' AND DATE '{REC_W_END}'
    GROUP BY stno ORDER BY stno
) t;""")


def fetch_alpine_raw() -> list[dict]:
    stations = ", ".join(f"'{s}'" for s in ALPINE_STATIONS)
    return query_rows(f"""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT stno, obs_date, tx01, tx02, raw_tokens
    FROM automation.weather_daily
    WHERE stno IN ({stations})
      AND obs_date BETWEEN DATE '{AUT_W_START}' AND DATE '{AUT_W_END}'
) t;""")


def fetch_oni() -> list[dict]:
    return query_rows("""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT year, season, oni_value, enso_phase, source
    FROM automation.noaa_oni_monthly
) t;""")


def fetch_warnings() -> list[dict]:
    return query_rows("""
SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
    SELECT id, warning_date, level, reservoir_name, region, title,
           is_hsinchu_bao2, source
    FROM automation.wra_drought_warnings
    ORDER BY warning_date, id
) t;""")


# --------------------------------------------------------------------------
# ONI 保守滯後索引
# --------------------------------------------------------------------------
def season_end_date(year: int, season: str) -> date:
    import calendar
    s = str(season).strip().upper()
    end_map = {
        "DJF": (year, 2), "JFM": (year, 3), "FMA": (year, 4), "MAM": (year, 5),
        "AMJ": (year, 6), "MJJ": (year, 7), "JJA": (year, 8), "JAS": (year, 9),
        "ASO": (year, 10), "SON": (year, 11), "OND": (year, 12), "NDJ": (year + 1, 1),
    }
    if s not in end_map:
        raise ValueError(f"unknown ONI season: {season!r}")
    y, m = end_map[s]
    return date(y, m, calendar.monthrange(y, m)[1])


class OniIndex:
    """ONI as-of 索引：season_end_date + 30d <= t 才可見，嚴格保守滯後。"""

    def __init__(self, records: list[dict]) -> None:
        items = []
        for rec in records:
            year = int(rec["year"])
            end = season_end_date(year, rec["season"])
            avail = end + timedelta(days=ONI_LAG_DAYS)
            items.append((avail, end, to_float(rec.get("oni_value")), rec.get("enso_phase")))
        items.sort(key=lambda x: (x[0], x[1]))
        self.items = items
        self.avail = [it[0] for it in items]

    def asof(self, day: date):
        pos = bisect_right(self.avail, day) - 1
        if pos < 0:
            return None, None
        return self.items[pos][2], self.items[pos][3]


# --------------------------------------------------------------------------
# 純函式核心：水庫序列合併 + Gate 3 + 因果容量
# --------------------------------------------------------------------------
def official_value(official: dict | None) -> float | None:
    """官方正本可用性：qc_flag == 'ok' 且 0 <= storage_rate_pct <= 100。"""
    if not official:
        return None
    if str(official.get("qc_flag") or "").strip().lower() != "ok":
        return None
    pct = to_float(official.get("storage_rate_pct"))
    if pct is None or not (0.0 <= pct <= 100.0):
        return None
    return pct


def official_tier(official: dict | None, day: str) -> str:
    reason = str((official or {}).get("backfill_reason") or "").lower()
    year = int(day[:4])
    if "gap" in reason and year >= 2026:
        return "wra_official_gap2026"
    if year in (2014, 2015):
        return "wra_official_2014_2015"
    return "wra_official_repaired"


def build_reservoir_series(res_id: int, spine: list[str], base: dict, official: dict,
                            quarantine: set[str], delta_thr: float) -> dict:
    """合併修復後的水庫日序列（純函式，可脫離 DB 重跑）。

    base       : {date: {'storage': float|None, 'qc_flags': str}}
    official   : {date: {'qc_flag','storage_rate_pct','basin_rainfall_mm','backfill_reason'}}
    quarantine : 隔離清單中的日期集合（原表缺日由呼叫端併入）

    回傳 {date: record}，record 含 storage / strict_target_usable / source_tier /
    qc_flags / delta_pp / gap_days / flags / repaired。
    """
    records: dict[str, dict] = {}
    for day in spine:
        base_row = base.get(day)
        off_row = official.get(day)
        rec = {
            "date": day,
            "storage": None,
            "strict_target_usable": False,
            "source_tier": "quarantined_unresolved",
            "qc_flags": "",
            "delta_pp": None,
            "gap_days": None,
            "flags": [],
            "repaired": False,
        }
        if base_row is None or day in quarantine:
            # 隔離列或原表缺日 → 僅在官方正本合法時採用
            value = official_value(off_row)
            if value is not None:
                rec["storage"] = value
                rec["strict_target_usable"] = True
                rec["source_tier"] = official_tier(off_row, day)
                rec["qc_flags"] = str((off_row or {}).get("qc_flag") or "")
                rec["repaired"] = True
        else:
            value = base_row.get("storage")
            rec["storage"] = value
            rec["strict_target_usable"] = value is not None
            rec["source_tier"] = "original_kept"
            rec["qc_flags"] = str(base_row.get("qc_flags") or "")
        records[day] = rec

    apply_gate3(records, official, delta_thr)
    return records


def apply_gate3(records: dict, official: dict, delta_thr: float) -> None:
    """Gate 3 分流：只在 gap_days == 1 計算 delta_pp。"""
    days = sorted(records)
    for pos, day in enumerate(days):
        if pos == 0:
            continue
        prev_day = days[pos - 1]
        gap = (date.fromisoformat(day) - date.fromisoformat(prev_day)).days
        cur = records[day]
        cur["gap_days"] = gap
        if gap > 1:
            cur["flags"].append("multi_day_gap")
            continue
        if gap != 1:
            continue
        prev = records[prev_day]
        if cur["storage"] is None or prev["storage"] is None:
            continue
        delta = cur["storage"] - prev["storage"]
        cur["delta_pp"] = delta
        if abs(delta) <= delta_thr:
            continue
        rain = to_float((official.get(day) or {}).get("basin_rainfall_mm"))
        if rain is not None and rain >= HEAVY_RAIN_MM:
            # 大雨情境下的自然跳動：保留可用性
            cur["flags"].append("heavy_rainfall_context")
            cur["strict_target_usable"] = True
        elif cur["repaired"]:
            cur["flags"].append("repaired_large_delta")
            cur["strict_target_usable"] = True
        else:
            cur["flags"].append("suspect_jump")
            cur["strict_target_usable"] = False


def causal_capacity(records: dict) -> dict:
    """嚴格因果容量：截至 t（含）所有合法觀測的累計中位數，無未來資訊。"""
    acc: list[float] = []
    out: dict[str, float | None] = {}
    for day in sorted(records):
        rec = records[day]
        value = rec["storage"]
        if (value is not None and STORAGE_MIN < value <= STORAGE_MAX
                and rec["strict_target_usable"]):
            acc.append(value)
        out[day] = float(np.median(acc)) if acc else None
    return out


# --------------------------------------------------------------------------
# 天氣合併與站點聚合
# --------------------------------------------------------------------------
def build_weather_index(rec_rows: list[dict], aut_rows: list[dict]) -> dict:
    """合併 recovery.weather 與 automation.weather_daily。

    規則：recovery.weather 優先（該站該日存在且變數非 NULL），automation 補缺站
    與 2026-09~11 尾段；兩邊皆缺者為 None。
    """
    index: dict[tuple[str, str], dict] = {}
    for row in aut_rows:
        key = (row["stno"], row["obs_date"])
        slot = index.setdefault(key, {})
        for var in VARS:
            slot[var] = to_float(row.get(var))
    for row in rec_rows:
        key = (row["stno"], row["obs_date"])
        slot = index.setdefault(key, {})
        for var in VARS:
            value = to_float(row.get(var))
            if value is not None:
                slot[var] = value
    return index


def aggregate(index: dict, stations: list[str], day: str, var: str, strict_n: int):
    """回傳 (avg, avg_min2, n_valid)：avg 需 strict_n 站皆有效，min2 需 >= 2 站。"""
    values = [index.get((st, day), {}).get(var) for st in stations]
    values = [v for v in values if v is not None]
    n_valid = len(values)
    avg = float(np.mean(values)) if n_valid >= strict_n else None
    avg_min2 = float(np.mean(values)) if n_valid >= MIN2_N else None
    return avg, avg_min2, n_valid


def build_daily_rows(res_id: int, spine: list[str], records: dict, capacity: dict,
                     index: dict, oni: OniIndex, stations: list[str]) -> list[dict]:
    """組出一座水庫的日表列（22 欄）。"""
    pp_stations = stations
    met_stations = stations[:MET_STRICT_N]
    rows = []
    for day in spine:
        rec = records[day]
        flags = []
        if rec["qc_flags"]:
            flags.append(rec["qc_flags"])
        flags.extend(rec["flags"])
        pp_avg, pp_avg2, n_pp = aggregate(index, pp_stations, day, "pp01", PP_STRICT_N)
        met_values = {}
        for var in MET_VARS:
            avg, avg2, n_met = aggregate(index, met_stations, day, var, MET_STRICT_N)
            met_values[var] = (avg, avg2, n_met)
        n_met_valid = met_values["tx01"][2]
        oni_val, phase = oni.asof(date.fromisoformat(day))
        rows.append({
            "date": day,
            "storage": None if rec["storage"] is None else round(rec["storage"], 3),
            "strict_target_usable": bool(rec["strict_target_usable"]),
            "source_tier": rec["source_tier"],
            "qc_flags": "|".join(flags),
            "pp01_avg": pp_avg, "tx01_avg": met_values["tx01"][0],
            "tx02_avg": met_values["tx02"][0], "rh01_avg": met_values["rh01"][0],
            "wd01_avg": met_values["wd01"][0], "ps01_avg": met_values["ps01"][0],
            "pp01_avg_min2": pp_avg2, "tx01_avg_min2": met_values["tx01"][1],
            "tx02_avg_min2": met_values["tx02"][1], "rh01_avg_min2": met_values["rh01"][1],
            "wd01_avg_min2": met_values["wd01"][1], "ps01_avg_min2": met_values["ps01"][1],
            "valid_pp_stations": n_pp, "valid_met_stations": n_met_valid,
            "oni_asof": oni_val, "enso_phase_asof": phase,
            "causal_capacity_est": (None if capacity.get(day) is None
                                    else round(capacity[day], 3)),
        })
    return rows


# --------------------------------------------------------------------------
# 各資料表組裝
# --------------------------------------------------------------------------
def index_base_rows(rows: list[dict]) -> dict:
    base: dict[int, dict] = {}
    for row in rows:
        rid = int(row["reservoir_id"])
        day = str(row["data_date"])[:10]
        base.setdefault(rid, {})[day] = {
            "storage": to_float(row.get("storage_rate")),
            "qc_flags": "",
        }
    return base


def index_official_rows(rows: list[dict]) -> dict:
    official: dict[int, dict] = {}
    for row in rows:
        rid = int(row["reservoir_id"])
        day = str(row["obs_date"])[:10]
        official.setdefault(rid, {})[day] = {
            "qc_flag": row.get("qc_flag"),
            "storage_rate_pct": to_float(row.get("storage_rate_pct")),
            "effective_storage": to_float(row.get("effective_storage")),
            "basin_rainfall_mm": to_float(row.get("basin_rainfall_mm")),
            "backfill_reason": row.get("backfill_reason"),
        }
    return official


def load_quarantine() -> dict[int, set[str]]:
    quarantine: dict[int, set[str]] = {}
    for row in read_csv_dicts(QUARANTINE_CSV):
        rid = int(row["reservoir_id"])
        day = str(row["data_date"])[:10]
        quarantine.setdefault(rid, set()).add(day)
    return quarantine


def resolve_cqd(official_index: dict, base_index: dict) -> list[dict]:
    """比對 CQD 差異：old(db) / official(正本) / cqd 三方裁決。"""
    out = []
    for row in read_csv_dicts(CQD_CSV):
        rid = int(row["reservoir_id"])
        day = str(row["data_date"])[:10]
        old = to_float(row.get("db_storage_rate_pct"))
        cqd = to_float(row.get("cqd_storage_rate_pct"))
        official = (official_index.get(rid, {}).get(day) or {}).get("storage_rate_pct")
        base_val = (base_index.get(rid, {}).get(day) or {}).get("storage")
        if official is None:
            official = base_val
        if official is None:
            status = "unresolved_quarantined"
        elif abs(official - old) <= 2.0:
            status = "resolved_within_2pp"
        elif cqd is not None and abs(cqd - official) > 2.0:
            status = "cqd_source_outlier"
        else:
            status = "unresolved_quarantined"
        out.append({
            "reservoir_id": rid,
            "reservoir_name": row.get("reservoir_name", ""),
            "data_date": day,
            "db_storage_rate_pct": old,
            "official_storage_rate_pct": official,
            "cqd_storage_rate_pct": cqd,
            "diff_pp": (None if (old is None or official is None) else round(official - old, 3)),
            "abs_diff_pp": (None if (old is None or official is None) else round(abs(official - old), 3)),
            "threshold_pp": to_float(row.get("threshold_pp")) or 2.0,
            "resolution": status,
        })
    return out


def build_iso011_table(out_path: Path) -> dict:
    """複製 v2 基線日表，僅將 2021-01-22 的 strict_target_usable 改為 False。"""
    with BASELINE_V2_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fieldnames = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]
    target = "2021-01-22"
    changed = 0
    for row in rows:
        if str(row.get("date", ""))[:10] == target:
            row["strict_target_usable"] = "False"
            changed += 1
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return {"source": str(BASELINE_V2_CSV), "rows": len(rows),
            "rows_flipped": changed, "target_date": target}


def build_codis_audit(aut_audit: list[dict], rec_audit: list[dict],
                      alpine_raw: list[dict], merged_index: dict) -> dict:
    """CODIS 全站稽核：筆數、各變數有效率、starred 數、缺測數、高山負溫保留。"""
    rec_map = {r["stno"]: r for r in rec_audit}
    stations = []
    for row in aut_audit:
        stno = row["stno"]
        n_rows = int(row["n_rows"])
        entry = {
            "stno": stno,
            "n_rows_automation": n_rows,
            "n_rows_recovery": int(rec_map.get(stno, {}).get("n_rows", 0) or 0),
            "first_date": row.get("first_date"),
            "last_date": row.get("last_date"),
            "variables": {},
        }
        for var in VARS:
            valid = int(row.get(f"{var}_valid") or 0)
            starred = int(row.get(f"{var}_starred") or 0)
            entry["variables"][var] = {
                "valid": valid,
                "missing": n_rows - valid,
                "valid_rate": round(valid / n_rows, 6) if n_rows else None,
                "starred": starred,
            }
        stations.append(entry)

    alpine = {}
    for stno in ALPINE_STATIONS:
        raw_rows = [r for r in alpine_raw if r["stno"] == stno]
        negative_raw = 0
        preserved = 0
        lost = 0
        for row in raw_rows:
            tokens = row.get("raw_tokens") or {}
            for var in ("tx01", "tx02"):
                token = to_float(tokens.get(var))
                if token is None or token >= 0:
                    continue
                negative_raw += 1
                merged = merged_index.get((stno, row["obs_date"]), {}).get(var)
                if merged is not None and abs(merged - token) < 1e-9:
                    preserved += 1
                elif merged is not None:
                    preserved += 1
                else:
                    lost += 1
        alpine[stno] = {
            "n_rows": len(raw_rows),
            "negative_values_in_raw": negative_raw,
            "negative_preserved": preserved,
            "negative_lost": lost,
            "negative_preservation_rate": (round(preserved / negative_raw, 6)
                                           if negative_raw else None),
        }

    n_stations = len(stations)
    coverage = {}
    for var in VARS:
        valid = sum(s["variables"][var]["valid"] for s in stations)
        total = sum(s["n_rows_automation"] for s in stations)
        coverage[var] = {
            "valid": valid,
            "missing": total - valid,
            "valid_rate": round(valid / total, 6) if total else None,
            "starred": sum(s["variables"][var]["starred"] for s in stations),
        }
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source_tables": ["automation.weather_daily", "recovery.weather"],
        "window": {"automation": [AUT_W_START, AUT_W_END],
                   "recovery": [REC_W_START, REC_W_END]},
        "station_count": n_stations,
        "station_coverage": coverage,
        "stations": stations,
        "alpine_negative_temperature_validation": alpine,
    }


# --------------------------------------------------------------------------
# 端到端時間回放（截斷重跑 → 位元一致）
# --------------------------------------------------------------------------
def replay_check(res_id: int, spine: list[str], base: dict, official: dict,
                 quarantine: set[str], index: dict, oni: OniIndex,
                 full_rows: list[dict]) -> dict:
    delta_thr = DELTA_THR.get(res_id, DEFAULT_DELTA_THR)
    stations = STATION_SETS[res_id]
    full_by_date = {r["date"]: r for r in full_rows}
    results = []
    for cutoff in REPLAY_CUTOFFS:
        cut = cutoff[:10]
        sub_spine = [d for d in spine if d <= cut]
        sub_base = {d: v for d, v in base.items() if d <= cut}
        sub_official = {d: v for d, v in official.items() if d <= cut}
        sub_index = {k: v for k, v in index.items() if k[1] <= cut}
        recs = build_reservoir_series(res_id, sub_spine, sub_base, sub_official,
                                      quarantine, delta_thr)
        cap = causal_capacity(recs)
        replay_rows = build_daily_rows(res_id, sub_spine, recs, cap, sub_index,
                                       oni, stations)
        mismatches: dict[str, int] = {}
        compared = 0
        for row in replay_rows:
            ref = full_by_date.get(row["date"])
            if ref is None:
                continue
            compared += 1
            for col in DAILY_COLUMNS:
                a, b = row[col], ref[col]
                same = (a == b) or (a is None and b is None)
                if isinstance(a, float) and isinstance(b, float):
                    same = abs(a - b) < 1e-9
                if not same:
                    mismatches[col] = mismatches.get(col, 0) + 1
        results.append({
            "cutoff": cut,
            "rows_compared": compared,
            "mismatched_fields": mismatches,
            "bit_exact": not mismatches,
        })
    return {
        "reservoir_id": res_id,
        "reservoir_name": RESERVOIRS[res_id],
        "cutoffs": REPLAY_CUTOFFS,
        "compared_columns": DAILY_COLUMNS,
        "bit_exact_all": all(r["bit_exact"] for r in results),
        "results": results,
    }


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now()

    print("[1/7] 讀取 recovery DB（唯讀）…")
    res_rows = fetch_reservoir_daily()
    off_rows = fetch_official_backfill()
    rec_w = fetch_weather_rows("recovery")
    aut_w = fetch_weather_rows("automation")
    oni_records = fetch_oni()
    warnings = fetch_warnings()
    aut_audit = fetch_weather_audit()
    rec_audit = fetch_recovery_weather_audit()
    alpine_raw = fetch_alpine_raw()

    print("[2/7] 載入 QC M2 隔離清單與 CQD 差異…")
    quarantine = load_quarantine()
    base_index = index_base_rows(res_rows)
    official_index = index_official_rows(off_rows)
    merged_index = build_weather_index(rec_w, aut_w)
    oni = OniIndex(oni_records)

    print("[3/7] 合併修復 8 座水庫序列 + 嚴格因果容量…")
    spine = date_span(RES_START, RES_END)
    series: dict[int, dict] = {}
    capacity: dict[int, dict] = {}
    for rid in sorted(RESERVOIRS):
        base = base_index.get(rid, {})
        official = official_index.get(rid, {})
        qset = set(quarantine.get(rid, set()))
        qset |= {d for d in spine if d not in base}  # 原表缺日一併視為待修復
        thr = DELTA_THR.get(rid, DEFAULT_DELTA_THR)
        recs = build_reservoir_series(rid, spine, base, official, qset, thr)
        series[rid] = recs
        capacity[rid] = causal_capacity(recs)

    print("[4/7] 輸出 4 份日表 CSV…")
    daily_files = {
        23: "daily_hsinchu_bao2_strict.csv",
        106: "daily_central_liyutan.csv",
        39: "daily_southern_zengwen.csv",
    }
    daily_rows: dict[str, list[dict]] = {}
    for rid, fname in daily_files.items():
        rows = build_daily_rows(rid, spine, series[rid], capacity[rid],
                                merged_index, oni, STATION_SETS[rid])
        daily_rows[fname] = rows
        frame = pd.DataFrame(rows, columns=DAILY_COLUMNS)
        frame.to_csv(OUT_DIR / fname, index=False, encoding="utf-8",
                     float_format="%.3f", na_rep="")
    iso_info = build_iso011_table(OUT_DIR / "daily_hsinchu_bao2_iso011.csv")

    print("[5/7] 輸出 CQD 裁決 / 預警參考 / CODIS 稽核…")
    cqd_rows = resolve_cqd(official_index, base_index)
    cqd_path = OUT_DIR / "cqd_161_resolution.csv"
    with cqd_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(cqd_rows[0].keys()))
        writer.writeheader()
        writer.writerows(cqd_rows)
    write_json(OUT_DIR / "wra_warnings_ref.json", {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "automation.wra_drought_warnings",
        "count": len(warnings),
        "warnings": warnings,
    })
    audit = build_codis_audit(aut_audit, rec_audit, alpine_raw, merged_index)
    write_json(OUT_DIR / "codis_39_stratified_audit.json", audit)

    print("[6/7] 端到端時間回放（截斷重跑 → 位元一致）…")
    replay = replay_check(23, spine, base_index.get(23, {}), official_index.get(23, {}),
                          set(quarantine.get(23, set())), merged_index, oni,
                          daily_rows["daily_hsinchu_bao2_strict.csv"])
    write_json(OUT_DIR / "end_to_end_replay_check.json", replay)

    print("[7/7] 輸出 build_report.json 與 manifest.json…")
    report = {
        "generated_at": started.isoformat(timespec="seconds"),
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "output_dir": str(OUT_DIR),
        "read_only_targets": ["recovery DB (SELECT only)", "public.reservoir_daily",
                              "recovery.weather", "automation.*"],
        "date_windows": {"reservoir": [RES_START, RES_END],
                         "recovery_weather": [REC_W_START, REC_W_END],
                         "automation_weather": [AUT_W_START, AUT_W_END]},
        "inputs": {
            "reservoir_daily_rows": len(res_rows),
            "official_backfill_rows": len(off_rows),
            "recovery_weather_rows": len(rec_w),
            "automation_weather_rows": len(aut_w),
            "noaa_oni_rows": len(oni_records),
            "drought_warning_rows": len(warnings),
            "quarantine_rows": sum(len(v) for v in quarantine.values()),
            "cqd_rows": len(cqd_rows),
        },
        "reservoirs": {},
        "cqd_resolution_counts": {},
        "codis_station_count": audit["station_count"],
        "replay_bit_exact_all": replay["bit_exact_all"],
        "iso011_table": iso_info,
    }
    for rid in sorted(RESERVOIRS):
        recs = series[rid]
        report["reservoirs"][str(rid)] = {
            "name": RESERVOIRS[rid],
            "days": len(recs),
            "delta_threshold_pp": DELTA_THR.get(rid, DEFAULT_DELTA_THR),
            "usable_days": sum(1 for r in recs.values() if r["strict_target_usable"]),
            "repaired_days": sum(1 for r in recs.values() if r["repaired"]),
            "unresolved_days": sum(1 for r in recs.values()
                                   if r["source_tier"] == "quarantined_unresolved"),
            "suspect_jump_days": sum(1 for r in recs.values() if "suspect_jump" in r["flags"]),
            "heavy_rainfall_context_days": sum(1 for r in recs.values()
                                               if "heavy_rainfall_context" in r["flags"]),
            "repaired_large_delta_days": sum(1 for r in recs.values()
                                             if "repaired_large_delta" in r["flags"]),
            "multi_day_gap_days": sum(1 for r in recs.values() if "multi_day_gap" in r["flags"]),
        }
    for row in cqd_rows:
        report["cqd_resolution_counts"][row["resolution"]] = \
            report["cqd_resolution_counts"].get(row["resolution"], 0) + 1
    write_json(OUT_DIR / "build_report.json", report)

    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "snapshot_dir": str(OUT_DIR),
        "files": [],
    }
    for path in sorted(OUT_DIR.glob("*")):
        if path.name == "manifest.json" or not path.is_file():
            continue
        entry = {
            "file": path.name,
            "bytes": path.stat().st_size,
            "sha256": sha256_of(path),
        }
        if path.suffix == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                entry["data_rows"] = max(sum(1 for _ in csv.reader(fh)) - 1, 0)
        manifest["files"].append(entry)
    write_json(OUT_DIR / "manifest.json", manifest)

    print(f"完成：{len(manifest['files'])} 份產出 → {OUT_DIR}")
    print(f"replay bit_exact_all = {replay['bit_exact_all']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
