# -*- coding: utf-8 -*-
"""
碩士論文資料與實驗視覺化儀表板產生器（唯讀來源，絕不修改原始資料或 v2 實驗）。
產出：
  1. data/dashboard/status_summary.json
  2. data/dashboard/thesis_dashboard.html
  3. D:/master_thesis/論文資料視覺化儀表板.html（同步副本）
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
OUT_DIR = REPO_ROOT / "data" / "dashboard"
ROOT_COPY = WORKSPACE_ROOT / "論文資料視覺化儀表板.html"

# ── M3 唯讀資料來源（皆為只讀；檔案不存在時一律優雅降級，不拋錯）──────────────
WRA_AUDIT_PATH = REPO_ROOT / "data" / "automation" / "wra_backfill_20261227" / "repair_audit_report.json"
CODIS_PROGRESS_PATH = REPO_ROOT / "data" / "automation" / "codis_all39_20261227" / "progress.json"
CODIS_AUDIT_PATH = REPO_ROOT / "data" / "research" / "v3_20261227" / "snapshot" / "codis_39_stratified_audit.json"
V3_SUMMARY_PATH = REPO_ROOT / "data" / "research" / "v3_20261227" / "v3_summary.json"

# 本地 Chart.js（離線內嵌用；絕不使用任何外部 CDN）
CHART_VENDOR_PATH = REPO_ROOT / "data" / "dashboard" / "vendor" / "chart.umd.min.js"


def clean_value(v: Any) -> Any:
    """轉換 NaN / Infinity 為 None，確保 JSON 嚴格合法。"""
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, dict):
        return {str(k): clean_value(val) for k, val in v.items()}
    if isinstance(v, list):
        return [clean_value(x) for x in v]
    return v


def to_float(v: Any) -> float | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in {"nan", "null", "none"}:
        return None
    try:
        num = float(s)
        return None if (math.isnan(num) or math.isinf(num)) else num
    except ValueError:
        return None


def to_int(v: Any) -> int | None:
    num = to_float(v)
    return int(round(num)) if num is not None else None


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    """唯讀讀取 CSV。

    一律以 utf-8-sig 開啟（自動吃掉 UTF-8 BOM，避免第一欄被讀成 "\\ufeffstatistic"），
    並在回傳前正規化欄位名稱（去除 BOM 殘留與前後空白），確保 BOM／無 BOM 的
    UTF-8 與 Big5（cp950）檔案在全儀表板都能一致運作。
    """
    if not path.exists():
        return []
    for enc in ("utf-8-sig", "utf-8", "cp950"):
        try:
            with path.open("r", encoding=enc, newline="") as f:
                rows: list[dict[str, str]] = []
                for raw in csv.DictReader(f):
                    row: dict[str, str] = {}
                    for key, val in raw.items():
                        if key is None:
                            continue  # 溢出的欄位（restkey）不進資料字典
                        norm = key.replace("\ufeff", "").strip()
                        if not norm:
                            continue
                        row[norm] = val.strip() if isinstance(val, str) else val
                    rows.append(row)
                return rows
        except UnicodeDecodeError:
            continue
    return []


def read_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def run_dashboard_query(sql: str) -> subprocess.CompletedProcess:
    pg_host = os.environ.get("PGHOST", "").strip()
    cmd = (
        [
            "psql", "-h", pg_host, "-p", os.environ.get("PGPORT", "5432"),
            "-U", os.environ.get("PGUSER", "thesis"),
            "-d", os.environ.get("PGDATABASE", "thesis_recovery"),
            "-X", "-t", "-A", "-v", "ON_ERROR_STOP=1",
        ]
        if pg_host
        else [
            "docker", "exec", "-i", "thesis-recovery-db-1",
            "psql", "-U", "thesis", "-d", "thesis_recovery",
            "-X", "-t", "-A", "-v", "ON_ERROR_STOP=1",
        ]
    )
    return subprocess.run(
        cmd,
        input=sql,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=15,
        check=False,
    )


def query_db_summary() -> dict[str, Any]:
    """透過 docker exec 唯讀查詢 thesis-recovery-db-1 狀態與年度統計。"""
    info: dict[str, Any] = {
        "container": "thesis-recovery-db-1",
        "connected": False,
        "reservoir_daily_total": None,
        "reservoir_daily_min": None,
        "reservoir_daily_max": None,
        "weather_total_rows": None,
        "weather_min": None,
        "weather_max": None,
        "sources_total": None,
        "bao2_total": None,
        "bao2_min": None,
        "bao2_max": None,
        "bao2_lt30_days": None,
        "bao2_by_year": [],
    }
    sql = """
    SELECT json_build_object(
        'reservoir_daily_total', (SELECT COUNT(*) FROM public.reservoir_daily),
        'reservoir_daily_min', (SELECT MIN(data_date)::text FROM public.reservoir_daily),
        'reservoir_daily_max', (SELECT MAX(data_date)::text FROM public.reservoir_daily),
        'weather_total_rows', (SELECT COUNT(*) FROM recovery.weather),
        'weather_min', (SELECT MIN(obs_date)::text FROM recovery.weather),
        'weather_max', (SELECT MAX(obs_date)::text FROM recovery.weather),
        'sources_total', (SELECT COUNT(*) FROM recovery.sources),
        'bao2_total', (
            SELECT COUNT(*) FROM public.reservoir_daily rd
            JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id
            WHERE r.reservoir_name LIKE '%寶山第二%'
        ),
        'bao2_min', (
            SELECT MIN(rd.data_date)::text FROM public.reservoir_daily rd
            JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id
            WHERE r.reservoir_name LIKE '%寶山第二%'
        ),
        'bao2_max', (
            SELECT MAX(rd.data_date)::text FROM public.reservoir_daily rd
            JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id
            WHERE r.reservoir_name LIKE '%寶山第二%'
        ),
        'bao2_lt30_days', (
            SELECT COUNT(*) FROM public.reservoir_daily rd
            JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id
            WHERE r.reservoir_name LIKE '%寶山第二%' AND rd.storage_rate < 30
        ),
        'bao2_by_year', (
            SELECT COALESCE(json_agg(t ORDER BY t.yr), '[]'::json)
            FROM (
                SELECT EXTRACT(YEAR FROM rd.data_date)::int AS yr,
                       COUNT(*) AS days,
                       ROUND(AVG(rd.storage_rate)::numeric, 2) AS avg_storage,
                       ROUND(MIN(rd.storage_rate)::numeric, 2) AS min_storage,
                       COUNT(*) FILTER (WHERE rd.storage_rate < 30) AS lt30_days
                FROM public.reservoir_daily rd
                JOIN public.reservoirs r ON rd.reservoir_id = r.reservoir_id
                WHERE r.reservoir_name LIKE '%寶山第二%'
                GROUP BY 1
            ) t
        ),
        'automation', json_build_object(
            'bao2_daily_cnt', (SELECT COUNT(*) FROM automation.bao2_reservoir_daily),
            'bao2_daily_latest_date', (SELECT MAX(obs_date)::text FROM automation.bao2_reservoir_daily),
            'bao2_daily_latest_storage', (SELECT storage_rate FROM automation.bao2_reservoir_daily ORDER BY obs_date DESC LIMIT 1),
            'weekly_ref_cnt', (SELECT COUNT(*) FROM automation.bao2_reservoir_weekly_ref),
            'weekly_ref_valid_cnt', (SELECT COUNT(*) FROM automation.bao2_reservoir_weekly_ref WHERE storage_rate_pct IS NOT NULL),
            'weekly_ref_min', (SELECT MIN(obs_date)::text FROM automation.bao2_reservoir_weekly_ref),
            'weekly_ref_max', (SELECT MAX(obs_date)::text FROM automation.bao2_reservoir_weekly_ref),
            'weather_daily_cnt', (SELECT COUNT(*) FROM automation.weather_daily),
            'weather_daily_stations', (SELECT COUNT(DISTINCT stno) FROM automation.weather_daily),
            'weather_daily_min', (SELECT MIN(obs_date)::text FROM automation.weather_daily),
            'weather_daily_max', (SELECT MAX(obs_date)::text FROM automation.weather_daily),
            'wra_warnings_cnt', (SELECT COUNT(*) FROM automation.wra_drought_warnings),
            'wra_warnings_hsinchu', (SELECT COUNT(*) FROM automation.wra_drought_warnings WHERE is_hsinchu_bao2),
            'noaa_oni_cnt', (SELECT COUNT(*) FROM automation.noaa_oni_monthly),
            'noaa_oni_seasons', (SELECT COUNT(DISTINCT season) FROM automation.noaa_oni_monthly),
            'noaa_oni_latest', (
                SELECT json_build_object('year', year, 'season', season, 'oni_value', oni_value, 'enso_phase', enso_phase)
                FROM automation.noaa_oni_monthly
                ORDER BY year DESC, CASE season
                    WHEN 'NDJ' THEN 12 WHEN 'OND' THEN 11 WHEN 'SON' THEN 10 WHEN 'ASO' THEN 9
                    WHEN 'JAS' THEN 8 WHEN 'JJA' THEN 7 WHEN 'MJJ' THEN 6 WHEN 'AMJ' THEN 5
                    WHEN 'MAM' THEN 4 WHEN 'FMA' THEN 3 WHEN 'JFM' THEN 2 WHEN 'DJF' THEN 1 ELSE 0 END DESC
                LIMIT 1
            ),
            -- 早期連續分數原型（0–10 分舊制，僅供歷史對照；正式評分採 5×5＝1–25 分矩陣）
            'risk_scores_cnt', (SELECT COUNT(*) FROM risk.daily_scores),
            'risk_scores_recent', (
                SELECT COALESCE(json_agg(rs ORDER BY rs.score_date DESC), '[]'::json)
                FROM (
                    SELECT score_date::text, storage_rate, storage_risk, enso_phase, enso_multiplier, composite_risk, alert_level, model_version
                    FROM risk.daily_scores ORDER BY score_date DESC LIMIT 8
                ) rs
            ),
            'crawl_runs_cnt', (SELECT COUNT(*) FROM automation.crawl_runs)
        )
    );
    """
    try:
        proc = run_dashboard_query(sql)
        if proc.returncode == 0 and proc.stdout.strip():
            # psql 輸出可能含換行，直接抓第一個 '{' 到最後一個 '}' 區段
            raw_out = proc.stdout.strip()
            s_idx = raw_out.find("{")
            e_idx = raw_out.rfind("}")
            if s_idx == -1 or e_idx == -1:
                raise ValueError("No JSON object returned by psql")
            parsed = json.loads(raw_out[s_idx : e_idx + 1])
            info.update(parsed)
            info["connected"] = True
        else:
            info["error"] = (proc.stderr or "psql returned non-zero").strip()[:300]
    except Exception as exc:
        info["error"] = str(exc)[:300]
    return info


def load_bao2_series() -> list[dict[str, Any]]:
    rows = read_csv_rows(REPO_ROOT / "data" / "recovery" / "20260920" / "bao2_daily.csv")
    series: list[dict[str, Any]] = []
    for r in rows:
        d = (r.get("data_date") or "").strip()
        if not d:
            continue
        series.append({
            "date": d,
            "year": int(d[:4]) if d[:4].isdigit() else None,
            "storage": to_float(r.get("storage_rate")),
            "usable": (r.get("strict_target_usable") or "").strip().lower() in {"true", "t", "1"},
        })
    series.sort(key=lambda x: x["date"])
    return series


def load_stations() -> list[dict[str, Any]]:
    rows = read_csv_rows(REPO_ROOT / "data" / "recovery" / "20260920" / "research_station_summary.csv")
    return [
        {
            "stno": r.get("stno", ""),
            "stname": r.get("stname", ""),
            "opened": r.get("opened", ""),
            "closed": r.get("closed", ""),
            "first_row": r.get("first_row", ""),
            "last_row": r.get("last_row", ""),
            "rows": to_int(r.get("rows")),
            "last_numeric_precip": r.get("last_numeric_precip", ""),
            "last_complete_six": r.get("last_complete_six_variables", ""),
            "is_rain_only": r.get("stno", "") in {"C1D410", "C1D420"},
        }
        for r in rows
    ]


def load_metrics() -> list[dict[str, Any]]:
    base_rows = read_csv_rows(REPO_ROOT / "data" / "research" / "recovery_baselines_v2" / "metrics.csv")
    lstm_rows = read_csv_rows(REPO_ROOT / "data" / "research" / "recovery_lstm_v2" / "metrics.csv")
    out: list[dict[str, Any]] = []
    for r in base_rows + lstm_rows:
        out.append({
            "model": r.get("model", ""),
            "horizon": to_int(r.get("horizon")),
            "split": r.get("split", ""),
            "n": to_int(r.get("n")),
            "mae_pp": to_float(r.get("mae_pp")),
            "rmse_pp": to_float(r.get("rmse_pp")),
            "r2": to_float(r.get("r2")),
            "mape_percent": to_float(r.get("mape_percent")),
            "n_low_storage": to_int(r.get("n_low_storage")),
            "low_storage_fraction": to_float(r.get("low_storage_fraction")),
        })
    return out


def load_test_predictions() -> dict[str, list[dict[str, Any]]]:
    base_preds = read_csv_rows(REPO_ROOT / "data" / "research" / "recovery_baselines_v2" / "predictions.csv")
    lstm_preds = read_csv_rows(REPO_ROOT / "data" / "research" / "recovery_lstm_v2" / "predictions.csv")
    by_horizon: dict[str, dict[str, dict[str, Any]]] = {"7": {}, "14": {}}
    for r in base_preds + lstm_preds:
        if r.get("split") != "test":
            continue
        h = str(r.get("horizon", "")).strip()
        if h not in by_horizon:
            continue
        td = (r.get("target_date") or "").strip()
        if not td:
            continue
        rec = by_horizon[h].setdefault(td, {
            "target_date": td,
            "origin_date": (r.get("origin_date") or "").strip(),
            "actual": to_float(r.get("actual")),
            "persistence": None,
            "ridge": None,
            "random_forest": None,
            "lstm": None,
        })
        model = (r.get("model") or "").strip()
        if model in {"persistence", "ridge", "random_forest", "lstm"}:
            rec[model] = to_float(r.get("predicted"))
    return {
        h: sorted(items.values(), key=lambda x: x["target_date"])
        for h, items in by_horizon.items()
    }


def load_weather_exclusions() -> dict[str, list[dict[str, Any]]]:
    rows = read_csv_rows(REPO_ROOT / "data" / "recovery" / "quality_audit_20260920" / "weather_exclusion_reason_summary.csv")
    primary: list[dict[str, Any]] = []
    multi: list[dict[str, Any]] = []
    for r in rows:
        stat = (r.get("statistic") or "").strip().lower()
        item = {
            "reason": r.get("reason", ""),
            "count": to_int(r.get("candidate_count")) or 0,
        }
        # 資料檔實際欄位值為 "primary" / "multi_label"；部分版本寫成
        # "primary_reason" / "multi"，此處一併容錯，確保 Top 10 圖表不會空白。
        if stat in {"primary", "primary_reason"}:
            primary.append(item)
        elif stat in {"multi_label", "multi", "multi_reason"}:
            multi.append(item)
    primary.sort(key=lambda x: -x["count"])
    multi.sort(key=lambda x: -x["count"])
    return {
        "primary_top10": primary[:10],
        "multi_top10": multi[:10],
    }


def load_holdout_designs() -> list[dict[str, Any]]:
    rows = read_csv_rows(REPO_ROOT / "data" / "recovery" / "selection_design_audit_20260921" / "drought_holdout_sample_counts.csv")
    return [
        {
            "design": r.get("design", ""),
            "split": r.get("split", ""),
            "horizon": to_int(r.get("horizon")),
            "target_start": r.get("target_start", ""),
            "target_end": r.get("target_end", ""),
            "kept": to_int(r.get("kept_after_latency_purge")),
            "purged": to_int(r.get("purged")),
            "lt_30": to_int(r.get("lt_30")),
            "lt_40": to_int(r.get("lt_40")),
            "lt_50": to_int(r.get("lt_50")),
        }
        for r in rows
    ]


def load_wra_warnings() -> dict[str, Any]:
    candidates = [
        WORKSPACE_ROOT / "03. 資料" / "10. 雲端同步_20261224" / "水情預警資料_經濟部水利署.csv",
        WORKSPACE_ROOT / "03. 資料" / "水情預警資料_經濟部水利署.csv",
    ]
    rows: list[dict[str, str]] = []
    source_path = None
    for p in candidates:
        if p.exists():
            rows = read_csv_rows(p)
            source_path = str(p)
            break
    if not rows:
        return {"present": False, "total": 0, "hsinchu_count": 0, "by_level": {}, "recent_hsinchu": []}

    hsinchu = [
        r for r in rows
        if "寶山" in (r.get("水庫名稱") or "") or "新竹" in (r.get("供水區") or "")
    ]
    by_level: dict[str, int] = {}
    for r in hsinchu:
        lvl = (r.get("預警水情") or "未分類").strip()
        by_level[lvl] = by_level.get(lvl, 0) + 1

    dates = [r.get("通報日期", "") for r in rows if r.get("通報日期")]
    recent = [
        {
            "date": r.get("通報日期", ""),
            "level": r.get("預警水情", ""),
            "reservoir": r.get("水庫名稱", ""),
            "region": r.get("供水區", ""),
            "title": r.get("標題", ""),
        }
        for r in hsinchu[-12:]
    ]
    recent.reverse()
    return {
        "present": True,
        "source": source_path,
        "total": len(rows),
        "first_date": dates[0] if dates else "",
        "last_date": dates[-1] if dates else "",
        "hsinchu_count": len(hsinchu),
        "by_level": by_level,
        "recent_hsinchu": recent,
    }


def load_wra_backfill_audit() -> dict[str, Any]:
    """WRA 官方正本回補稽核（唯讀；JSON 不存在或解析失敗 → present=False 優雅降級）。"""
    raw = read_json_safe(WRA_AUDIT_PATH)
    if not raw:
        return {"present": False}
    crawl = raw.get("crawl") or {}
    by_reason = raw.get("totals_by_reason") or {}
    qs = raw.get("quarantine_repair_stats") or {}
    per = ((raw.get("coverage_2014_2015") or {}).get("per_reservoir") or {})
    bs2 = per.get("寶山第二水庫") or {}
    quar = by_reason.get("quarantine_repair") or {}
    gap = by_reason.get("gap_2026") or {}
    rng = by_reason.get("range_backfill") or {}
    return {
        "present": True,
        "generated_at": raw.get("generated_at"),
        "target_table": raw.get("target_table"),
        "source_api": raw.get("source_api"),
        "unit": raw.get("unit"),
        "rows_upserted": to_int(crawl.get("rows_upserted")),
        "reservoir_count": len(per) if per else None,
        "target_dates": to_int(crawl.get("target_dates")),
        "api_calls": to_int(crawl.get("api_calls")),
        "http_failed": to_int(crawl.get("http_failed")),
        "quarantine_rows": to_int(quar.get("rows")),
        "quarantine_days": to_int(quar.get("distinct_dates")),
        "gap_2026_rows": to_int(gap.get("rows")),
        "gap_2026_days": to_int(gap.get("distinct_dates")),
        "gap_2026_valid_rows": to_int(gap.get("rows_with_valid_storage_rate")),
        "range_rows": to_int(rng.get("rows")),
        "range_days": to_int(rng.get("distinct_dates")),
        "cqd_pairs": to_int(qs.get("cqd_pairs_compared")),
        "cqd_before_pct": to_float(qs.get("cqd_within_2pp_rate_before_repair_pct")),
        "cqd_after_pct": to_float(qs.get("cqd_within_2pp_rate_after_repair_pct")),
        "anomaly_keys_total": to_int(qs.get("anomaly_keys_total")),
        "bao2_days_valid": to_int(bs2.get("days_with_valid_storage_rate")),
        "bao2_calendar_days": to_int(bs2.get("expected_calendar_days")),
        "bao2_rows": to_int(bs2.get("rows_in_table")),
        "notes": raw.get("notes") or [],
    }


def load_parks_stations() -> dict[str, dict[str, Any]]:
    """讀取 config/parks_config.json 的園區配對氣象站清單（唯讀）。"""
    raw = read_json_safe(REPO_ROOT / "config" / "parks_config.json")
    out: dict[str, dict[str, Any]] = {}
    for park in raw.get("parks") or []:
        for res in park.get("reservoirs") or []:
            for st in res.get("paired_cwa_stations") or []:
                stno = str(st.get("stno") or "").strip()
                if not stno or stno in out:
                    continue
                out[stno] = {
                    "stno": stno,
                    "stname": str(st.get("stname") or "").strip(),
                    "opened_year": to_int(st.get("opened_year")),
                    "opened": str(st.get("opened") or "").strip(),
                    "park_id": str(park.get("park_id") or "").strip(),
                }
    return out


def query_weather_daily_stnos() -> list[str] | None:
    """唯讀查詢 automation.weather_daily 的 distinct stno。

    回傳 None 代表 DB 不可用（無法判斷缺站）；回傳清單代表查詢成功。
    """
    sql = "SELECT DISTINCT stno FROM automation.weather_daily ORDER BY stno;"
    try:
        pg_host = os.environ.get("PGHOST", "").strip()
        cmd = (
            [
                "psql", "-h", pg_host, "-p", os.environ.get("PGPORT", "5432"),
                "-U", os.environ.get("PGUSER", "thesis"),
                "-d", os.environ.get("PGDATABASE", "thesis_recovery"),
                "-t", "-A", "-v", "ON_ERROR_STOP=1",
            ]
            if pg_host
            else [
                "docker", "exec", "-i", "thesis-recovery-db-1",
                "psql", "-U", "thesis", "-d", "thesis_recovery",
                "-t", "-A", "-v", "ON_ERROR_STOP=1",
            ]
        )
        proc = subprocess.run(
            cmd,
            input=sql,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            return None
        return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    except Exception:
        return None


def load_codis_39() -> dict[str, Any]:
    """CODiS 全 39 站氣象補抓進度（唯讀；任一檔案不存在即優雅降級）。"""
    prog = read_json_safe(CODIS_PROGRESS_PATH)
    audit = read_json_safe(CODIS_AUDIT_PATH)
    if not prog and not audit:
        return {"present": False}
    stations = prog.get("stations") or {}
    station_list = [
        {
            "stno": stno,
            "stname": v.get("stname") or "",
            "parks": v.get("parks") or [],
            "months_total": to_int(v.get("months_total")),
            "months_failed": to_int(v.get("months_failed")),
            "rows_upserted": to_int(v.get("rows_upserted")),
            "done": bool(v.get("done")),
        }
        for stno, v in sorted(stations.items())
    ]
    win = ((audit.get("window") or {}).get("automation") or [])
    # ── 動態比對：目標站（config/parks_config.json）vs automation.weather_daily 實際站號 ──
    parks_stations = load_parks_stations()
    db_stnos = query_weather_daily_stnos()
    targeted_codes = sorted(set(parks_stations) | set(stations))
    missing: list[dict[str, Any]] = []
    missing_note: str | None = None
    if db_stnos is not None:
        db_set = set(db_stnos)
        for stno in targeted_codes:
            if stno in db_set:
                continue
            meta = parks_stations.get(stno) or {}
            prog_meta = stations.get(stno) or {}
            name = meta.get("stname") or prog_meta.get("stname") or ""
            year = meta.get("opened_year") or to_int(prog_meta.get("opened_year"))
            label = f"{stno} {name}".strip()
            if year and year >= 2026:
                note = f"{label}（{year} 年新設站，尚無歷史日資料）"
            else:
                note = f"{label}（尚無歷史日資料）"
            missing.append({"stno": stno, "stname": name, "opened_year": year, "note": note})
        if missing:
            missing_note = f"尚缺 {len(missing)} 站：" + "、".join(m["note"] for m in missing)
    return {
        "present": True,
        "run_id": prog.get("run_id"),
        "stations_targeted": len(stations) or None,
        "stations_done": sum(1 for s in station_list if s["done"]),
        "stations_in_db": to_int(audit.get("station_count")),
        "stations_in_db_live": len(db_stnos) if db_stnos is not None else None,
        "missing_stations": missing,
        "missing_note": missing_note,
        "rows_upserted": sum(s["rows_upserted"] or 0 for s in station_list) or None,
        "min_date": win[0] if len(win) > 1 else None,
        "max_date": win[1] if len(win) > 1 else None,
        "coverage": audit.get("station_coverage") or {},
        "station_list": station_list,
    }


def load_v3_cross_region() -> dict[str, Any]:
    """M3 v3 北／中／南三園區跨區模型成績單（唯讀；單位一律 pp）。"""
    raw = read_json_safe(V3_SUMMARY_PATH)
    if not raw:
        return {"present": False}
    meta = raw.get("meta") or {}
    parks = ((raw.get("experiment1_retrain") or {}).get("parks") or {})
    labels = {
        "hsinchu": ("北部", "新竹寶山第二"),
        "central": ("中部", "鯉魚潭"),
        "southern": ("南部", "曾文水庫"),
    }
    rows: list[dict[str, Any]] = []
    for key, (region, reservoir) in labels.items():
        pk = parks.get(key) or {}
        for h in ("7", "14"):
            hd = (pk.get("horizons") or {}).get(h) or {}
            for model in ("persistence", "ridge", "random_forest", "lstm"):
                mv = ((hd.get("models") or {}).get(model) or {})
                t = mv.get("test") or {}
                if not t:
                    continue
                rows.append({
                    "park_key": key,
                    "region": region,
                    "reservoir": reservoir,
                    "horizon": int(h),
                    "model": model,
                    "mae_pp": to_float(t.get("mae_pp")),
                    "rmse_pp": to_float(t.get("rmse_pp")),
                    "mape_pct": to_float(t.get("mape_pct")),
                    "n": to_int(t.get("n")),
                    "weather_rule": hd.get("weather_rule_used"),
                    "weather_columns": hd.get("weather_columns") or [],
                    "n_train": to_int(hd.get("n_train")),
                    "n_val": to_int(hd.get("n_val")),
                })
    return {
        "present": bool(rows),
        "generated_at": meta.get("generated_at"),
        "metric_units": meta.get("metric_units") or "蓄水率百分點（pp）",
        "split": meta.get("split") or {},
        "window_len": to_int(meta.get("window_len")),
        "seed": to_int(meta.get("seed")),
        "notes": meta.get("notes") or [],
        "rows": rows,
    }


def load_regional_data() -> dict[str, Any]:
    qc = read_json_safe(REPO_ROOT / "data/automation/qc_m2/qc_summary_8reservoirs.json")
    rows = qc.get("reservoirs") if isinstance(qc, dict) else None
    result = {
        "qc_8_reservoirs": [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else [],
        "live_8_reservoirs": [],
        "live_3_parks_risk": [],
        "park_water_usage": {},
    }

    def latest(sql: str) -> list[dict[str, Any]]:
        try:
            proc = run_dashboard_query(f"SELECT json_agg(t) FROM ({sql}) t")
            records = json.loads(proc.stdout) if proc.returncode == 0 else []
            return [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []
        except Exception:
            return []

    result["live_8_reservoirs"] = latest("""
        SELECT DISTINCT ON (reservoir_id) reservoir_id, reservoir_name, obs_date,
               storage_rate_pct, effective_storage
        FROM automation.wra_reservoir_official_backfill
        WHERE reservoir_id IN ('23','22','49','106','30','39','56','12')
        ORDER BY reservoir_id, obs_date DESC NULLS LAST
    """)
    result["live_3_parks_risk"] = latest("""
        SELECT DISTINCT ON (park_id) park_id, score_date, horizon, prob_scarcity_pct,
               likelihood_level, impact_level, risk_score, alert_light
        FROM risk.matrix_5x5_daily
        WHERE horizon = 14 AND park_id IN ('hsinchu','central','southern')
        ORDER BY park_id, score_date DESC NULLS LAST
    """)
    try:
        # 地圖模組需要 Shapely，缺少時仍可獨立查詢水庫與風險。
        if __package__:
            from .build_map_prototype import query_park_water_usage
        else:
            from build_map_prototype import query_park_water_usage
        usage = query_park_water_usage()
        if usage and usage.get("by_park"):
            result["park_water_usage"] = {
                **usage, "grand_total": usage.get("grand_total", usage.get("total_cmd"))
            }
    except Exception:
        pass
    return result


def build_payload() -> dict[str, Any]:
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")
    db = query_db_summary()
    obs_audit = read_json_safe(REPO_ROOT / "data" / "recovery" / "observation_time_audit_20260922" / "summary.json")
    v2_cfg = read_json_safe(REPO_ROOT / "data" / "research" / "recovery_baselines_v2" / "config.json")
    stations = load_stations()
    bao2_series = load_bao2_series()
    metrics = load_metrics()
    preds = load_test_predictions()
    exclusions = load_weather_exclusions()
    holdouts = load_holdout_designs()
    wra = load_wra_warnings()
    cqd_cv = read_json_safe(REPO_ROOT / "data" / "automation" / "20261224" / "cqd_cross_validation.json")
    probe_2014 = read_json_safe(REPO_ROOT / "data" / "automation" / "20261224" / "bao2_2014_2015_probe_evidence.json")
    cqd_summary = {
        "cqd_reference_points": cqd_cv.get("cqd_reference_points"),
        "matched_pairs": cqd_cv.get("matched_pairs"),
        "mae_pp": cqd_cv.get("mae_pp"),
        "max_abs_diff_pp": cqd_cv.get("max_abs_diff_pp"),
    }
    audit_alerts = [
        "【重大勘誤】論文初稿第 22 頁錯寫 2021/06/30 蓄水率 = 0.11%；DB 實查 2021-06-30 為 96.75%。",
        "【資料異常】DB 2021-01-22 出現 0.11%（前日 25.27%、次日 24.28%、CQD 週基準 24.59%），已確認污染 v2 訓練集 30 筆樣本（h7=15, h14=15）；v3 將隔離。",
        "【已隔離】CQD 週基準 2018-12-01 原始負值（-239601%）已設為 NULL，排除後 493 組交叉驗證 MAE = 0.426 pp。",
        "【已修復】NOAA ONI 由 692 筆補齊至完整 922 筆（12 季）；水利署預警通報由 535 筆修復為 573 筆業務唯一；risk.daily_scores 已改 as-of 防未來洩漏。",
    ]

    sample_counts = {
        "candidates_total": v2_cfg.get("candidates_total", 7306),
        "excluded_storage_window": v2_cfg.get("excluded_storage_window_incomplete", 857),
        "excluded_weather_window": v2_cfg.get("excluded_weather_window_incomplete", 5323),
        "excluded_storage_target": v2_cfg.get("excluded_storage_target_missing", 19),
        "kept_total": v2_cfg.get("kept_total", 1107),
    }

    payload = {
        "generated_at": now_str,
        "target_deadline": "2027-01-30",
        **load_regional_data(),
        "thesis_title": "臺灣三大科學園區缺水風險評估｜研究數據與實驗總覽",
        "department": "國立政治大學行政管理系碩士論文",
        "environment": {
            "docker_db": "healthy" if db.get("connected") else "disconnected",
            "agents_cowork": (WORKSPACE_ROOT / "GEMINI.md").exists(),
            "models": [
                {"name": "Gemini 4 Neon", "role": "主協調與驗證", "cli": "Antigravity", "status": "ready"},
                {"name": "GPT-6.3 Astra", "role": "核心推理／審計／口委", "cli": "codex exec -m gpt-6.3-astra", "status": "ready"},
                {"name": "MiniMax M4", "role": "爬蟲／批次文本／文獻核對", "cli": "mcode exec", "status": "ready"},
                {"name": "MiniMax Vision", "role": "圖表與排版檢視", "cli": "mmx 1.0.31", "status": "ready"},
            ],
            "format_docs_ready": (WORKSPACE_ROOT / "05. 論文" / "格式規範" / "學位論文格式規範.pdf").exists(),
        },
        "db": db,
        "sample_counts": sample_counts,
        "bao2_series": bao2_series,
        "stations": stations,
        "metrics_v2": metrics,
        "test_predictions_v2": preds,
        "weather_exclusions": exclusions,
        "observation_time_audit": obs_audit,
        "holdout_designs": holdouts,
        "wra_warnings": wra,
        "cqd_cross_validation": cqd_summary,
        "probe_2014_2015": {"official_daily_available": probe_2014.get("official_wra_daily_2014_2015_available", False), "findings": probe_2014.get("findings", [])},
        "wra_backfill_audit": load_wra_backfill_audit(),
        "codis_39": load_codis_39(),
        "v3_cross_region": load_v3_cross_region(),
        "audit_alerts": audit_alerts,
        # 2026-12 已驗證成果（前端 KPI 卡片引用；缺值時前端退回相同常數）
        "news_text": {"total": 688, "water_related": 673, "labeled_levels": "I1–I5"},
        "kappa": 0.9134,
        "milestones": [
            {"id": "M1", "title": "新 schema＋5 核心站 2026/09–11＋WRA 預警＋NOAA ONI 922＋CQD 週基準＋Astra 審計與 P0 修復", "dates": "2026/12/24 – 12/25", "owner": "全體三模型", "status": "done"},
            {"id": "M2", "title": "6 道品質閘門全數通過＋新聞與 5×5 矩陣建置＋MiniMax＋Astra 盲測 Kappa＝0.9134", "dates": "2026/12/25 – 12/27", "owner": "MiniMax + Astra", "status": "done"},
            {"id": "M3", "title": "WRA 官方正本回補 12,264 列＋CODiS 39 站補抓 144,103 列＋v3 三園區訓練＋Docker／HTTPS 網頁服務", "dates": "2026/12/25 – 12/27", "owner": "MiniMax + Astra", "status": "done"},
            {"id": "M4", "title": "8 庫每日同步＋國科會 G-1 用水量爬蟲＋OpenAlex 15 篇定錨文獻與 Ch 2.1 初稿＋tw-water-risk.site HTTPS＋3D 離線水資源指揮中心", "dates": "2026/12/28 – 12/31", "owner": "全體三模型", "status": "done"},
            {"id": "初稿", "title": "政大格式論文初版整合與口委審查", "dates": "2026/12/27 – 2027/01/30", "owner": "全體三模型", "status": "in_progress"},
        ],
    }
    return clean_value(payload)


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>臺灣三大科學園區缺水風險評估｜研究數據與實驗總覽</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2064%2064%22%3E%3Crect%20width%3D%2264%22%20height%3D%2264%22%20rx%3D%2214%22%20fill%3D%22%238C1D40%22%2F%3E%3Cpath%20d%3D%22M32%2010c0%200-18%2021-18%2033a18%2018%200%200%200%2036%200C50%2031%2032%2010%2032%2010z%22%20fill%3D%22%2338bdf8%22%2F%3E%3Cpath%20d%3D%22M16%2044c5-4%2011-4%2016%200s11%204%2016%200a18%2018%200%200%201-32%200z%22%20fill%3D%22%230284c7%22%2F%3E%3Ccircle%20cx%3D%2225%22%20cy%3D%2234%22%20r%3D%223%22%20fill%3D%22%23e0f2fe%22%20opacity%3D%220.85%22%2F%3E%3C%2Fsvg%3E" />
<!-- Chart.js 由本地 vendor 檔案離線內嵌（build 時注入）；絕不引用任何外部 CDN -->
__CHARTJS_BLOCK__
<style>
  .park-grid {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:14px}
  .park-grid .card {border-top:3px solid #087e87;line-height:1.9}
  .park-grid strong {font-size:20px}
  .park-grid small {display:block;color:var(--muted)}
  #storage-body td, #qc-body td {white-space: nowrap;font-variant-numeric:tabular-nums}
  #storage-body meter {width:clamp(64px,14vw,200px);vertical-align:middle;margin-right:12px}
  details summary {cursor:pointer;font-weight:bold;padding:16px 0}

  :root {
    --bg: #f6f7f9;
    --surface: #ffffff;
    --ink: #181c20;
    --muted: #5a6470;
    --line: #e2e6ec;
    --accent: #8b1e2d;      /* 政大酒紅 */
    --accent-soft: #f9eef0;
    --ok: #1b7a4f;
    --ok-soft: #e8f5ee;
    --warn: #b4690e;
    --warn-soft: #fef4e6;
    --danger: #b42318;
    --danger-soft: #fdecec;
    --blue: #1d5b9b;
    --slate: #475569;
  }
  * { box-sizing: border-box; min-width: 0; }
  html, body {
    max-width: 100%;
    overflow-x: hidden;
    width: 100%;
  }
  body {
    margin: 0;
    font-family: "Noto Sans TC", "Microsoft JhengHei", system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--ink);
    line-height: 1.55;
  }
  /* ── 手機視窗（390px）水平溢位防護 ───────────────────────────────── */
  .table-wrap {
    width: 100%;
    max-width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior-x: contain;
  }
  .table-wrap > table { width: 100%; min-width: 0; }
  table, thead, tbody, tr, th, td { min-width: 0; }
  pre { overflow-x: auto; max-width: 100%; }
  code { overflow-wrap: anywhere; word-break: break-word; }
  img, svg, canvas, iframe { max-width: 100%; }
  .tl-seg { min-width: 0; }
  header {
    background: var(--surface);
    border-bottom: 2px solid var(--accent);
    padding: 20px 28px 16px;
  }
  .header-inner {
    max-width: 1320px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-end;
    gap: 12px;
  }
  .title-kicker {
    font-size: 12px;
    letter-spacing: 0.08em;
    color: var(--accent);
    font-weight: 700;
    margin-bottom: 4px;
  }
  h1 {
    margin: 0;
    font-size: 24px;
    font-weight: 700;
    color: var(--ink);
  }
  .meta-right {
    text-align: right;
    font-size: 12.5px;
    color: var(--muted);
  }
  .badge {
    display: inline-block;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    white-space: nowrap;   /* 狀態藥丸不換行（避免「已部署／已下載」被拆成兩行） */
  }
  .badge-ok { background: var(--ok-soft); color: var(--ok); }
  .badge-warn { background: var(--warn-soft); color: var(--warn); }
  .badge-danger { background: var(--danger-soft); color: var(--danger); }
  .badge-accent { background: var(--accent-soft); color: var(--accent); }
  nav.tabs {
    max-width: 1320px;
    margin: 0 auto;
    padding: 14px 28px 0;
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .tab-btn {
    border: 1px solid var(--line);
    background: var(--surface);
    color: var(--muted);
    padding: 9px 16px;
    border-radius: 8px 8px 0 0;
    cursor: pointer;
    font-size: 14px;
    font-weight: 600;
    transition: all .15s;
  }
  .tab-btn:hover { color: var(--ink); border-color: #cbd5e1; }
  .tab-btn.active {
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }
  main {
    max-width: 1320px;
    margin: 0 auto;
    padding: 0 28px 48px;
  }
  .panel {
    display: none;
    background: var(--surface);
    border: 1px solid var(--line);
    border-top: 2px solid var(--accent);
    border-radius: 0 8px 8px 8px;
    padding: 24px;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
  }
  .panel.active { display: block; }
  h2 {
    margin: 0 0 12px;
    font-size: 18px;
    font-weight: 700;
    padding-bottom: 6px;
    border-bottom: 1px solid var(--line);
  }
  h3 {
    margin: 18px 0 8px;
    font-size: 15px;
    font-weight: 700;
    color: var(--ink);
  }
  .kpi-grid {
    display: grid;
    /* 桌機固定 3 欄 × 2 列，避免第 6 張卡在第二列落單 */
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 14px;
    margin: 12px 0 22px;
  }
  .kpi {
    border: 1px solid var(--line);
    border-left: 4px solid var(--accent);
    border-radius: 6px;
    padding: 14px 16px;
    background: #fcfcfd;
  }
  .kpi .label { font-size: 12.5px; color: var(--muted); }
  .kpi .value { font-size: 26px; font-weight: 700; margin: 4px 0 2px; font-variant-numeric: tabular-nums; }
  .kpi .sub { font-size: 12px; color: var(--muted); }
  .grid-2 {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));
    gap: 18px;
    margin-top: 14px;
  }
  .card {
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 16px;
    background: #fff;
  }
  .chart-wrap { position: relative; height: 290px; width: 100%; }
  .chart-wrap.tall { height: 340px; }
  table {
    width: 100%;
    max-width: 100%;
    border-collapse: collapse;
    font-size: 13px;
    margin-top: 8px;
  }
  th, td {
    padding: 8px 10px;
    border-bottom: 1px solid var(--line);
    text-align: left;
  }
  th {
    background: #f1f3f6;
    font-weight: 700;
    color: var(--ink);
    white-space: nowrap;
  }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
  tr:hover td { background: #fafbfc; }
  /* 3 欄網格時間軸：不再以 flex 比例壓縮，也一律不做文字裁切 */
  .timeline-bar {
    display: grid;
    grid-template-columns: 1.1fr 2fr 1fr;
    gap: 6px;
    margin: 12px 0 8px;
    font-size: 12.5px;
    font-weight: 600;
  }
  .tl-seg {
    display: flex;
    align-items: center;
    justify-content: center;
    text-align: center;
    color: #fff;
    padding: 8px 10px;
    line-height: 1.3;
    white-space: normal;   /* 可換行，確保整句標籤完整顯示 */
    overflow: visible;     /* 不裁切任何文字 */
    min-width: 0;
    border-radius: 6px;
  }
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    margin-bottom: 12px;
  }
  select, button.pill {
    padding: 6px 12px;
    border: 1px solid var(--line);
    border-radius: 6px;
    background: #fff;
    font-size: 13px;
    cursor: pointer;
  }
  button.pill.active { background: var(--ink); color: #fff; border-color: var(--ink); }
  .flow-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 10px;
    margin: 14px 0 22px;
  }
  .flow-box {
    border: 1px solid var(--line);
    border-top: 3px solid var(--blue);
    border-radius: 6px;
    padding: 12px;
    background: #f8fafc;
    font-size: 13px;
  }
  .flow-box strong { display: block; margin-bottom: 4px; color: var(--ink); }
  .sandbox {
    display: grid;
    grid-template-columns: 1.15fr 0.85fr;
    gap: 20px;
    align-items: stretch;
  }
  @media (max-width: 820px) {
    .sandbox, .grid-2 { grid-template-columns: 1fr; }
    .meta-right { text-align: left; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  }
  @media (max-width: 560px) {
    header { padding: 16px 14px 12px; }
    nav.tabs { padding: 12px 14px 0; gap: 6px; }
    nav.tabs .tab-btn { padding: 8px 11px; font-size: 13px; }
    main { padding: 0 14px 36px; }
    footer { padding: 0 14px 22px; }
    .panel { padding: 14px; border-radius: 0 6px 6px 6px; }
    .kpi-grid { grid-template-columns: 1fr; gap: 10px; }
    .kpi .value { font-size: 22px; }
    h1 { font-size: 19px; }
    h2 { font-size: 16px; }
    .score-num { font-size: 40px; }
    .score-box { padding: 14px; }
    .chart-wrap { height: 240px; }
    .chart-wrap.tall { height: 280px; }
    .flow-grid { grid-template-columns: 1fr; }
  }
  .slider-row { margin-bottom: 16px; }
  .slider-row label { display: flex; justify-content: space-between; font-weight: 600; font-size: 14px; margin-bottom: 6px; }
  .slider-row input[type="range"] { width: 100%; accent-color: var(--accent); }
  .score-box {
    border: 2px solid var(--accent);
    border-radius: 10px;
    padding: 20px;
    text-align: center;
    background: var(--accent-soft);
    display: flex;
    flex-direction: column;
    justify-content: center;
  }
  .score-num { font-size: 54px; font-weight: 800; line-height: 1.1; color: var(--accent); font-variant-numeric: tabular-nums; }
  .score-note { font-size: 12.5px; color: var(--muted); margin-top: 10px; }
  .offline-banner {
    display: none;
    background: var(--warn-soft);
    color: var(--warn);
    border: 1px solid #f5d08a;
    border-radius: 6px;
    padding: 8px 12px;
    margin-bottom: 14px;
    font-size: 13px;
  }
  footer {
    max-width: 1320px;
    margin: 0 auto;
    padding: 0 28px 28px;
    font-size: 12px;
    color: var(--muted);
  }
  /* ── 頁首返回連結 ─────────────────────────────────────────────────── */
  .header-link {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin-bottom: 8px;
    padding: 6px 13px;
    border: 1px solid var(--accent);
    border-radius: 999px;
    background: #fff;
    color: var(--accent);
    font-size: 12.5px;
    font-weight: 600;
    text-decoration: none;
    transition: all .15s;
  }
  .header-link:hover { background: var(--accent); color: #fff; }
  /* ── ⓘ 資訊提示（零 CDN；hover + 點擊切換）────────────────────────── */
  .jargon-wrap { white-space: nowrap; }
  .info-tip {
    position: relative;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 15px;
    height: 15px;
    margin-left: 4px;
    border: 1px solid var(--slate);
    border-radius: 50%;
    color: var(--slate);
    font-size: 10px;
    line-height: 1;
    cursor: help;
    vertical-align: middle;
    user-select: none;
  }
  .info-tip:hover { border-color: var(--accent); color: var(--accent); }
  .info-tip .tip-pop {
    display: none;
    position: absolute;
    left: 50%;
    bottom: calc(100% + 7px);
    transform: translateX(-50%);
    width: 264px;
    padding: 9px 11px;
    background: var(--ink);
    color: #fff;
    border-radius: 6px;
    font-size: 12px;
    font-weight: 400;
    line-height: 1.5;
    text-align: left;
    white-space: normal;
    z-index: 60;
    box-shadow: 0 4px 14px rgba(15, 23, 42, 0.22);
  }
  .info-tip .tip-pop::after {
    content: "";
    position: absolute;
    top: 100%;
    left: 50%;
    margin-left: -6px;
    border: 6px solid transparent;
    border-top-color: var(--ink);
  }
  .info-tip:hover .tip-pop, .info-tip.open .tip-pop { display: block; }
  /* ── 三步驟入門 banner ──────────────────────────────────────────── */
  .intro-banner {
    background: #fff;
    border: 1px solid var(--line);
    border-left: 4px solid var(--accent);
    border-radius: 8px;
    padding: 16px 18px;
    margin: 0 0 20px;
  }
  .intro-banner h3 { margin: 0 0 4px; font-size: 16px; }
  .intro-banner > p { margin: 0 0 12px; font-size: 13px; color: var(--muted); }
  .intro-steps {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 12px;
  }
  .intro-step {
    border: 1px solid var(--line);
    border-top: 3px solid var(--blue);
    border-radius: 6px;
    padding: 12px 14px;
    background: #f8fafc;
    font-size: 13px;
  }
  .intro-step strong { display: block; margin-bottom: 5px; font-size: 13.5px; color: var(--ink); }
  /* ── 附錄（預設收合）────────────────────────────────────────────── */
  .appendix-details {
    border: 1px dashed var(--line);
    border-radius: 8px;
    padding: 10px 16px;
    margin: 18px 0 0;
    background: #fbfcfd;
  }
  .appendix-details > summary {
    cursor: pointer;
    font-size: 13.5px;
    font-weight: 700;
    color: var(--slate);
    list-style: none;
  }
  .appendix-details > summary::-webkit-details-marker { display: none; }
  .appendix-details[open] > summary { margin-bottom: 12px; color: var(--ink); }
  /* ── 5×5 風險矩陣試算器 ─────────────────────────────────────────── */
  .matrix-wrap {
    display: grid;
    grid-template-columns: 78px repeat(5, minmax(0, 1fr));
    gap: 5px;
    margin-top: 10px;
  }
  .mx-cell {
    border: 1px solid var(--line);
    border-radius: 5px;
    padding: 7px 2px;
    text-align: center;
    font-size: 12.5px;
    font-weight: 700;
    background: #fff;
    font-variant-numeric: tabular-nums;
  }
  .mx-head { background: #f1f3f6; color: var(--ink); font-size: 11.5px; }
  .mx-rowhead { background: #f1f3f6; text-align: left; padding-left: 8px; font-size: 11.5px; }
  .mx-b1 { background: #e8f0fb; color: #1d5b9b; }
  .mx-b2 { background: #e8f5ee; color: #1b7a4f; }
  .mx-b3 { background: #fff8dc; color: #8a6d00; }
  .mx-b4 { background: #fef4e6; color: #b4690e; }
  .mx-b5 { background: #fdecec; color: #b42318; }
  .mx-cell.sel { outline: 2px solid var(--ink); outline-offset: -2px; }
  .mx-cell.sel::after { content: " ◀"; font-size: 9px; }
  .badge-blue { background: #e8f0fb; color: var(--blue); }
  .badge-yellow { background: #fff8dc; color: #8a6d00; }
  .badge-green { background: var(--ok-soft); color: var(--ok); }
  .badge-orange { background: var(--warn-soft); color: var(--warn); }
  .level-btn-row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .btn-lvl {
    border: 1px solid var(--line);
    border-radius: 6px;
    background: #fff;
    padding: 6px 11px;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn-lvl.active { background: var(--ink); color: #fff; border-color: var(--ink); }
  .btn-preset {
    border: 1px solid var(--line);
    border-radius: 999px;
    background: #fff;
    padding: 5px 12px;
    font-size: 12.5px;
    cursor: pointer;
  }
  .btn-preset.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  .risk-guide { font-size: 13px; color: var(--ink); margin-top: 10px; line-height: 1.6; }
  .callout {
    background: #f8fafc;
    border: 1px solid var(--line);
    border-left: 4px solid var(--blue);
    border-radius: 6px;
    padding: 11px 14px;
    margin: 0 0 16px;
    font-size: 13px;
    color: var(--ink);
  }
</style>
</head>
<body>
<header>
  <div class="header-inner">
    <div>
      <a class="header-link" href="/">← 返回 3D 水資源指揮中心</a>
      <div class="title-kicker">NCCU MEPA ｜ Steve Yang ｜ 碩士論文研究數據與模型實驗總覽</div>
      <h1 id="thesis-title">臺灣三大科學園區缺水風險評估｜研究數據與實驗總覽</h1>
      <div>以新竹寶山第二水庫為核心深耕實證，跨區擴展至竹科・中科・南科 8 座關鍵水庫與 39 座氣象站</div>


    </div>
    <div class="meta-right">
      <div>目標初版日期：<strong id="deadline">2027-01-30</strong>（<span id="countdown">—</span>）</div>
      <div>資料刷新時間：<span id="generated-at">—</span></div>
    </div>
  </div>
</header>

<nav class="tabs" role="tablist">
  <button class="tab-btn active" data-tab="overview">1. 全臺三園區總覽與里程碑</button>
  <button class="tab-btn" data-tab="models">2. 跨區模型表現與寶二深度實驗</button>
  <button class="tab-btn" data-tab="quality">3. 資料品質閘門與乾旱壓力測試</button>
  <button class="tab-btn" data-tab="automation">4. 自動化管線與 5×5 風險矩陣試算</button>
</nav>

<main>
  <div id="offline-banner" class="offline-banner">
    離線降級狀態：本地 Chart.js vendor 檔案（<code>data/dashboard/vendor/chart.umd.min.js</code>）無法載入，圖表區塊已停用；下方所有數據卡片、表格與風險試算器仍可正常使用。
  </div>

  <!-- TAB 1 -->
  <section id="tab-overview" class="panel active">
    <div class="intro-banner">
      <h3>三步驟看懂本研究</h3>
      <p>竹科、中科、南科未來兩週的供水風險有多高？哪些園區需要優先關注？</p>
      <div class="intro-steps">
        <div class="intro-step">
          <strong>1️⃣ 預測缺水機率 P(E)</strong>
          利用8 座關鍵水庫蓄水率與 39 座 CODiS 測站氣象資料，預測未來 7／14 天跌破 30% 警戒線的機率（L1–L5 分級）。
        </div>
        <div class="intro-step">
          <strong>2️⃣ 判讀水情衝擊 I1–I5</strong>
          整合水利署枯旱通報與新聞文本，對齊經濟部五級燈號判讀衝擊強度。
        </div>
        <div class="intro-step">
          <strong>3️⃣ 5×5 風險矩陣與跨區驗證</strong>
          本研究建構之 5×5 缺水風險矩陣（L × I = 1–25 分，五級分色對齊經濟部水利署水情燈號），用於比較三園區風險。
        </div>
      </div>
    </div>

    <h2>全臺三大科學園區即時水情與官方用水總覽</h2>
    <p>各園區顯示建置時最新的 14 天研究風險評分。用水量採國科會 G-1 月報日均值，含各分園區。</p>
    <div class="park-grid" id="park-cards"></div>
    <p class="callout" id="water-total"></p>
    <h3>8 座關鍵水庫最新蓄水狀況</h3>
    <div class="table-wrap"><table>
      <thead><tr><th>水庫名稱</th><th>觀測日期</th><th>蓄水率</th><th class="num">有效蓄水量（萬立方公尺）</th></tr></thead>
      <tbody id="storage-body"></tbody>
    </table></div>
    <h3>跨區資料與研究進度</h3>
    <p>以下為研究階段成果，資料庫離線時沿用 2026 年 12 月稽核紀錄。</p>
    <div class="kpi-grid" id="kpi-grid"></div>

    <h2>核心實證凍結基準：寶山第二水庫（20260920 快照）</h2>
    <p>寶二核心實證凍結基準（20260920）取自 Gold 快照，後續官方回補與每日同步均不改寫此基準。</p>
    <div class="kpi-grid" id="gold-grid"></div>


    <h3>寶山第二水庫研究時間軸（2014–2026，官方正本已補齊）</h3>
    <div class="timeline-bar" aria-label="寶二水庫資料覆蓋時間軸">
      <div class="tl-seg" style="background:#1b7a4f;" title="2014-01-01 ~ 2015-12-31 官方正本已補 725/730 天">2014–2015 官方正本已補（725/730 天）</div>
      <div class="tl-seg" style="background:#1b7a4f;" title="2016-01-01 ~ 2026-04-14 基準快照">2016–2026/04 基準快照（3,757 筆）</div>
      <div class="tl-seg" style="background:#0f8a8a;" title="2026-04-15 ~ 2026-12 缺口已回補 2,048 列">2026 缺口已補（2,048 列）</div>
    </div>
    <p style="font-size:12.5px; color:var(--muted); margin:0 0 18px;">
      說明：氣象 <code>recovery.weather</code> 已覆蓋 <strong>2012-01-01 ～ 2026-08-31</strong>；2014–2015 與 2026-04-15～2026-12 的寶二水庫官方正本已於 2026/12 回補完成，13 年序列已打通。
    </p>
    <p style="font-size:12.5px; color:var(--muted); margin:-8px 0 18px;">
      <strong>資料分層說明：</strong><code>public.*</code> 存放凍結的 <strong>20260920</strong> Gold 快照（論文主體引用基準，數字不動）；<code>automation.*</code> 存放 2014–2026 完整官方回補（可即時驗證、供 v3 模型重訓）。兩者分開保存，是為了讓「鎖定基準」與「回補後新資料」可以清楚區分。
    </p>

    <div class="grid-2">
      <div class="card">
        <h3>37 天初版衝刺里程碑（2026/12/25 → 2027/01/30）</h3>
        <div class="table-wrap"><table>
          <thead><tr><th>週次</th><th>核心目標</th><th>主力模型</th><th>區間</th></tr></thead>
          <tbody id="milestone-tbody"></tbody>
        </table></div>
      </div>
    </div>

    <details class="appendix-details">
      <summary>🔧 開發與審計附錄（M1 勘誤紀錄／本機多模型環境狀態，點擊展開）</summary>
      <div id="audit-alerts-box" class="card" style="border-left:4px solid var(--danger); background:#fff8f8; margin-bottom:18px;">
        <h3 style="margin-top:0; color:var(--danger);">M1 Astra 獨立審計重要勘誤與已修復項目</h3>
        <ul id="audit-alerts-list" style="margin:6px 0 0; padding-left:20px; font-size:13px;"></ul>
      </div>
      <div class="card">
        <h3>三模型與本機環境健康狀態</h3>
        <div class="table-wrap"><table>
          <thead><tr><th>組件 / 模型</th><th>角色</th><th>呼叫介面</th><th>狀態</th></tr></thead>
          <tbody id="env-tbody"></tbody>
        </table></div>
      </div>
    </details>
  </section>

  <!-- TAB 2 -->
  <section id="tab-models" class="panel">
    <h2>跨區模型表現與寶二深度實驗</h2>
    <div class="callout">
      <strong>怎麼看這些數字？</strong> <code>pp</code> 代表蓄水率<b>百分點</b>；RMSE（均方根誤差，單位：百分點 pp）會放大較大誤差的權重，例如 3.70 pp 表示預測蓄水率與實際值的均方根偏差為 3.70 個百分點（越小越準；若想看平均絕對誤差請參考 MAE）。
    </div>
    <h3>M3 v3 北／中／南三園區跨區模型成績單（2026/12/27 產出）</h3>
    <p id="v3-cross-note" style="font-size:12.5px; color:var(--muted); margin:0 0 8px;"></p>
    <div class="table-wrap"><table>
      <thead>
        <tr>
          <th>區域</th><th>園區水庫</th><th class="num">Horizon</th><th>模型</th>
          <th class="num">MAE (pp)</th><th class="num">RMSE (pp)</th><th class="num">MAPE (%)</th>
          <th class="num">n (test)</th><th>氣象規則</th>
        </tr>
      </thead>
      <tbody id="v3-cross-tbody"></tbody>
    </table></div>
    <p style="font-size:12px; color:var(--muted); margin:8px 0 0;">
      註：MAE／RMSE 單位一律為蓄水率<b>百分點（pp）</b>，非百分比；本表不提供任何「準確率 Acc」欄位。
    </p>
    <h3>核心實證深耕：寶山第二水庫歷年蓄水率與 v2 基準實驗</h3>
    <p>寶二核心實證凍結基準（20260920）</p>
    <div class="card" style="margin-bottom:18px;">
      <div class="controls">
        <strong>歷年寶二蓄水率（%）</strong>
        <label style="font-size:13px; color:var(--muted);">篩選年份：
          <select id="year-filter"><option value="all">全部（2016–2026）</option></select>
        </label>
        <span class="badge badge-danger">紅虛線：30% 低蓄水警戒線</span>
      </div>
      <div class="chart-wrap tall"><canvas id="bao2Chart"></canvas></div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="controls">
          <strong>測試期預測曲線對比（n=79）</strong>
          <button class="pill active" data-horizon="7">7 天（h7）</button>
          <button class="pill" data-horizon="14">14 天（h14）</button>
        </div>
        <div class="chart-wrap"><canvas id="predChart"></canvas></div>
        <p id="pred-insight" style="font-size:12.5px; color:var(--muted); margin:8px 0 0;"></p>
      </div>
      <div class="card">
        <strong>四模型測試集 RMSE 比較（百分點 pp，越低越好）</strong>
        <div class="chart-wrap"><canvas id="rmseChart"></canvas></div>
      </div>
    </div>


    <h3>寶二凍結基準模型（v2）完整指標（Baseline 參考對照）</h3>
    <div class="table-wrap"><table>
      <thead>
        <tr>
          <th>Horizon</th><th>模型</th><th>Split</th>
          <th class="num">n</th><th class="num">MAE (pp)</th>
          <th class="num">RMSE (pp)</th><th class="num">R²</th>
          <th class="num">MAPE (%)</th><th class="num">低蓄水(&lt;30%)天數</th>
        </tr>
      </thead>
      <tbody id="metrics-tbody"></tbody>
    </table></div>
  </section>

  <!-- TAB 3 -->
  <section id="tab-quality" class="panel">
    <h2>資料品質、星號排除與乾旱壓力測試設計</h2>
    <h3>8 座關鍵水庫 6 道品質閘門攔截摘要</h3>
    <div class="table-wrap"><table>
      <thead><tr><th>水庫名稱</th><th>園區</th><th>G1 物理邊界</th><th>G2 日期錯位</th><th>G3 單日跳變</th><th>G4 CQD 差異</th><th>隔離筆數</th><th>G6 回放位元一致</th></tr></thead>
      <tbody id="qc-body"></tbody>
    </table></div>
    <h3>寶二核心實證凍結基準（20260920）與後續稽核</h3>
    <div class="grid-2">
      <div class="card">
        <h3>5,323 筆氣象窗口排除主因 Top 10（primary）</h3>
        <div class="chart-wrap"><canvas id="exclusionChart"></canvas></div>
        <p style="font-size:12.5px; color:var(--muted); margin:8px 0 0;">
          為什麼要先排除這些筆數？因為原始氣象檔裡帶 <code>*</code> 註記的值（例如 <code>*0.0</code>）其實是<b>「沒有量到」</b>而不是真的 0 毫米雨量；直接拿去訓練會讓模型學到假的「零降雨」，進而低估缺水機率，所以一律轉為 NULL 並排除。
        </p>
        <p style="font-size:12.5px; color:var(--muted); margin:6px 0 0;">
          註：主因多為 CWA 原始檔中的 <code>*數值</code> 註記（如 <code>*0.0</code>），現行 strict parser 一律轉為 NULL 並排除。
        </p>
      </div>
      <div class="card">
        <h3>268 筆 observation_time 日期偏移分布</h3>
        <div class="chart-wrap"><canvas id="offsetChart"></canvas></div>
        <p style="font-size:12.5px; color:var(--muted); margin:8px 0 0;">
          為什麼要排除日期被平移的列？因為這批資料的觀測日期跟實際發生日期對不上（例如整批往後移 4 天），若照原樣配對，模型會把「錯日期的天氣」學成「目標日的天氣」，日期一錯準確率就跟著錯，因此一律保守排除。
        </p>
        <p id="obs-summary-text" style="font-size:12.5px; color:var(--muted); margin:6px 0 0;"></p>
      </div>
    </div>

    <h3>7 個研究測站資料覆蓋總表</h3>
    <div class="table-wrap"><table>
      <thead>
        <tr><th>站碼</th><th>站名</th><th>類型</th><th>設站日</th><th>首筆資料</th><th>最後資料</th><th class="num">日數</th><th>最後六變數齊全日</th></tr>
      </thead>
      <tbody id="stations-tbody"></tbody>
    </table></div>

    <div class="grid-2" style="margin-top:18px;">
      <div class="card">
        <h3>乾旱壓力測試切分設計（Hold-out A / B / C 樣本分布）</h3>
        <p style="font-size:12.5px; color:var(--muted); margin:0 0 6px;">
          <strong>Hold-out 乾旱考場</strong>：事先把「不給模型看的資料」留出來當考場，專門測試模型遇到真正的枯旱時會不會失準；固定切分可避免事後挑資料造成的選擇偏誤。
        </p>
        <div class="table-wrap"><table>
          <thead><tr><th>方案</th><th>Split</th><th class="num">h</th><th>期間</th><th class="num">保留</th><th class="num">&lt;30%</th></tr></thead>
          <tbody id="holdout-tbody"></tbody>
        </table></div>
      </div>
      <div class="card">
        <h3>雲端同步：水利署歷史枯旱預警通報（新竹／寶二）</h3>
        <div id="wra-stats" style="font-size:13px; margin-bottom:8px;"></div>
        <div class="table-wrap"><table>
          <thead><tr><th>通報日期</th><th>預警等級</th><th>標題</th></tr></thead>
          <tbody id="wra-tbody"></tbody>
        </table></div>
      </div>
    </div>
  </section>

  <!-- TAB 4 -->
  <section id="tab-automation" class="panel">
    <h2>每日自動化資料管線與第五章風險分數試算沙盒</h2>
    <h3>M3 最新成果：WRA 官方正本回補 ＋ CODiS 全 39 站氣象補抓</h3>
    <div class="grid-2" style="margin-bottom:18px;">
      <div class="card">
        <h3 style="margin-top:0;">WRA 官方正本回補稽核</h3>
        <div id="wra-backfill-summary" style="font-size:13px; margin-bottom:10px;"></div>
        <div class="table-wrap"><table>
          <thead><tr><th>項目</th><th class="num">數值</th><th>說明</th></tr></thead>
          <tbody id="wra-backfill-tbody"></tbody>
        </table></div>
      </div>
      <div class="card">
        <h3 style="margin-top:0;">CODiS 全 39 站氣象補抓</h3>
        <div id="codis-summary" style="font-size:13px; margin-bottom:10px;"></div>
        <div class="table-wrap"><table>
          <thead><tr><th>項目</th><th class="num">數值</th><th>說明</th></tr></thead>
          <tbody id="codis-tbody"></tbody>
        </table></div>
      </div>
    </div>
    <div class="flow-grid">
      <div class="flow-box"><strong>1. 8 庫每日同步</strong>水利署官方蓄水率與有效蓄水量</div>
      <div class="flow-box"><strong>2. 39 座 CODiS 氣象站</strong>彙整逐日氣象觀測與品質標記</div>
      <div class="flow-box"><strong>3. 國科會 G-1 官方用水量</strong>按月彙整園區用水與再生水占比</div>
      <div class="flow-box"><strong>4. 新聞評分</strong>MiniMax M4 / GPT-6.3 Astra 盲測 κ=0.9134</div>
      <div class="flow-box"><strong>5. 每晚 22:30</strong>Docker 常駐排程＋3D 指揮中心自動刷新</div>


    </div>

    <details>
      <summary>📂 歷史對照：早期 0–10 分連續分數原型紀錄（點擊展開）</summary>
    <div class="card" style="margin-bottom:18px;">
      <h3 style="margin-top:0;">自動化資料表（automation / risk）即時狀態</h3>
      <p style="font-size:12.5px; color:var(--muted); margin:0 0 10px;">
        <code>risk.daily_scores</code> 僅記錄早期試算與重大事件日，與現行研究評分分開呈現。

      </p>
      <div id="auto-db-summary" style="font-size:13px; margin-bottom:10px;"></div>
      <div class="table-wrap"><table>
        <thead><tr><th>日期</th><th>蓄水率 (%)</th><th>水位風險分</th><th>當季 ONI (as-of)</th><th>乘數</th><th>綜合風險</th><th>燈號</th></tr></thead>
        <tbody id="risk-recent-tbody"></tbody>
      </table></div>
    </div>
    </details>
    <h3>本研究建構之 5×5 缺水風險矩陣（L × I = 1–25 分，五級分色對齊經濟部水利署水情燈號）</h3>
    <p style="font-size:13px; color:var(--muted); margin-top:0;">
      調整未來 14 天低蓄水機率與衝擊等級即可試算。結果僅供研究情境比較，水利署官方燈號另依公告為準。
    </p>
    <div class="sandbox">
      <div class="card">
        <div class="slider-row">
          <label><span>輸入 1｜預測未來 14 天低蓄水機率 P(E)</span><strong id="lbl-pe">35%</strong></label>
          <input id="rng-pe" type="range" min="0" max="100" step="1" value="35" />
          <div style="font-size:12px; color:var(--muted);">門檻：&lt;15%→L1、15–29%→L2、30–49%→L3、50–74%→L4、≥75%→L5（對應跌破 30% 警戒線的機率）</div>
          <div class="level-btn-row" id="pe-presets">
            <button class="btn-preset" data-pe="1">正常 1% / L1</button>
            <button class="btn-preset" data-pe="15">稍緊 15% / L2</button>
            <button class="btn-preset active" data-pe="35">警戒 35% / L3</button>
            <button class="btn-preset" data-pe="65">高風險 65% / L4</button>
            <button class="btn-preset" data-pe="90">大旱 90% / L5</button>
          </div>
        </div>
        <div class="slider-row" style="margin-bottom:0;">
          <label><span>輸入 2｜水情通報衝擊等級（I1–I5）</span><strong id="lbl-impact">I3 一階</strong></label>
          <div class="level-btn-row" id="impact-levels">
            <button class="btn-lvl" data-level="1">I1 正常</button>
            <button class="btn-lvl" data-level="2">I2 稍緊</button>
            <button class="btn-lvl active" data-level="3">I3 一階</button>
            <button class="btn-lvl" data-level="4">I4 二階</button>
            <button class="btn-lvl" data-level="5">I5 三階</button>
          </div>
          <div style="font-size:12px; color:var(--muted); margin-top:6px;">衝擊等級來自水利署枯旱通報與新聞文本判讀結果。</div>
        </div>
      </div>
      <div class="score-box">
        <div style="font-size:13px; color:var(--muted); font-weight:600;">綜合水資源缺水風險分數（L × I）</div>
        <div class="score-num" id="risk-score">9</div>
        <div style="font-size:13px; color:var(--muted); margin-top:-2px;">／ 25 分</div>
        <div id="risk-badge" style="margin-top:6px;"><span class="badge badge-green">綠燈｜水情正常</span></div>
        <div class="risk-guide" id="risk-guide"></div>
      </div>
    </div>

    <div class="card" style="margin-top:18px;">
      <h3 style="margin-top:0;">互動試算｜機率 L × 衝擊 I</h3>
      <div class="matrix-wrap" id="matrix-wrap"></div>
      <p style="font-size:12.5px; color:var(--muted); margin:10px 0 0;">
        橫軸為衝擊等級 I1–I5、縱軸為低蓄水機率等級 L1–L5；每格的分數＝L × I，深色＝嚴重。分數 1–4 藍燈、5–9 綠燈、10–14 黃燈、15–19 橘燈、20–25 紅燈。
      </p>
    </div>
  </section>
</main>

<footer>
  資料來源：唯讀快照 <code>data/recovery/20260920/</code>、正式實驗 <code>data/research/recovery_*_v2/</code>、<code>thesis-recovery-db-1</code> 與雲端同步之水利署預警清單。本儀表板不修改任何原始資料。
</footer>

<script id="dashboard-data" type="application/json">__PAYLOAD_JSON__</script>
<script>
const DATA = JSON.parse(document.getElementById('dashboard-data').textContent);
const esc = value => String(value ?? '—').replace(/[&<>"']/g, c =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'})[c]);

function renderRegionalData() {
  const parks = {hsinchu:'竹科', central:'中科', southern:'南科'};
  const usage = DATA.park_water_usage || {};
  const number = (v, unit = '') => v == null || v === '' || !Number.isFinite(Number(v))
    ? '—' : Number(v).toLocaleString('en-US', {maximumFractionDigits:2}) + unit;
  const source = /^https?:\/\/[^\s/]+/i.test(usage.source_url || '')
    ? `<a href="${esc(usage.source_url)}" target="_blank" rel="noopener noreferrer">國科會 G-1</a>`
    : '國科會 G-1';
  document.getElementById('park-cards').innerHTML = Object.entries(parks).map(([id,name]) => {
    const risk = (DATA.live_3_parks_risk || []).find(r => r.park_id === id);
    const water = usage.by_park?.[id] || {};
    const score = Number(risk?.risk_score);
    const band = score >= 1 && score <= 25 ? alertBand(score) : null;
    const light = band ? String(risk.alert_light || band.label).split('｜')[0] : '';
    return `<div class="card"><strong>${name}</strong>　${band
      ? `<span class="badge ${band.badge}">${esc(light)} ${score}/25</span>` : '暫無評分'}
      <small>14 天風險評分日　${esc(risk?.score_date)}</small>
      <strong>${number(water.latest_total_cmd, ' CMD')}</strong><br>
      再生水占比　${number(water.latest_reclaimed_pct, '%')}
      <small>${source}　${esc(usage.latest_roc_label)}</small></div>`;
  }).join('');
  document.getElementById('water-total').textContent = usage.grand_total == null
    ? '本次建置未取得國科會 G-1 用水資料。'
    : `三園區合計 ${number(usage.grand_total,' CMD')}　其中再生水 ${number(usage.total_reclaimed_cmd,' CMD')}（${number(usage.total_reclaimed_pct,'%')}）`;
  document.getElementById('storage-body').innerHTML = (DATA.live_8_reservoirs || []).map(r => {
    const pct = Number(r.storage_rate_pct);
    const bar = r.storage_rate_pct != null && Number.isFinite(pct)
      ? `<meter min="0" max="100" low="30" high="60" optimum="100" value="${pct}"></meter>` : '';
    return `<tr><td>${esc(r.reservoir_name)}</td><td>${esc(r.obs_date)}</td>
      <td>${bar}${number(r.storage_rate_pct,'%')}</td><td class="num">${number(r.effective_storage)}</td></tr>`;
  }).join('') || '<tr><td colspan="4">本次建置未取得水庫觀測資料。</td></tr>';
  document.getElementById('qc-body').innerHTML = (DATA.qc_8_reservoirs || []).map(r => {
    const exact = r.gate6_time_replay?.all_bit_exact;
    const cells = [r.reservoir_name, parks[r.park_id] || r.park_id, r.gate1_physical_failures,
      r.gate2_obs_date_mismatch, r.gate3_single_day_jumps, r.gate4_cqd_discrepancies,
      r.quarantine_records, exact === true ? '一致' : exact === false ? '不一致' : '—'];
    return '<tr>' + cells.map(v => `<td>${esc(v)}</td>`).join('') + '</tr>';
  }).join('') || '<tr><td colspan="8">尚無品質稽核摘要。</td></tr>';
}

const hasChart = typeof window.Chart !== 'undefined';
if (!hasChart) {
  document.getElementById('offline-banner').style.display = 'block';
}

// Header metadata
document.getElementById('thesis-title').textContent = DATA.thesis_title;
document.getElementById('generated-at').textContent = DATA.generated_at;
document.getElementById('deadline').textContent = DATA.target_deadline;
const daysLeft = Math.ceil((new Date(DATA.target_deadline + 'T23:59:59+08:00') - new Date()) / 86400000);
document.getElementById('countdown').textContent = daysLeft >= 0 ? `剩餘 ${daysLeft} 天` : `已過期限 ${-daysLeft} 天`;

// Tab switching
document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById('tab-' + btn.dataset.tab).classList.add('active');
  });
});

// Tab 1 KPIs（2026-12 已驗證成果：優先取自唯讀 loader，缺值時退回已稽核常數）
const sc = DATA.sample_counts || {};
const wbKpi = DATA.wra_backfill_audit || {};
const cdKpi = DATA.codis_39 || {};
const autoKpi = (DATA.db && DATA.db.automation) || {};
const newsKpi = DATA.news_text || {};
const nzKpi = (v) => (v === null || v === undefined || v === '') ? '—' : Number(v).toLocaleString('en-US');
const kappaVal = (DATA.kappa !== undefined && DATA.kappa !== null) ? DATA.kappa : 0.9134;
// 缺站說明只保留站名，避免與下方括號重複出現「2026 新設」
const cdMissingRaw = String(cdKpi.missing_note || '').trim();
const cdMissingName = cdMissingRaw
  .replace(/^尚缺\s*\d+\s*站：/, '')
  .replace(/（[^）]*）\s*$/, '')
  .trim() || 'C2D790 石鹿';
const cdMissingTag = /新建|新設/.test(cdMissingRaw) ? '（2026 新設）' : '';
const milestoneDone = (DATA.milestones || []).filter(m => m.status === 'done').map(m => m.id);
const milestoneWip = (DATA.milestones || []).filter(m => m.status === 'in_progress').map(m => m.id);
const kpis = [
  {
    label: 'WRA 官方正本回補',
    value: nzKpi(wbKpi.rows_upserted) !== '—' ? nzKpi(wbKpi.rows_upserted) : '12,264 列',
    sub: `${wbKpi.reservoir_count ?? 8} 座水庫｜含 2014–15 與 2026 缺口`
  },
  {
    label: 'CODiS 氣象日資料',
    value: nzKpi(autoKpi.weather_daily_cnt) !== '—' ? nzKpi(autoKpi.weather_daily_cnt) : '144,103 列',
    sub: `${cdKpi.stations_in_db ?? 38}/${cdKpi.stations_targeted ?? 39} 站入庫｜缺 ${cdMissingName}${cdMissingTag}`
  },
  {
    label: '水情新聞與預警通報',
    value: `${newsKpi.total ?? 688} 筆`,
    sub: `水情相關 ${newsKpi.water_related ?? 673} 筆｜均已標記 I1–I5 等級`
  },
  {
    label: "AI 文本盲測一致率（Cohen's κ）",
    value: `κ = ${Number(kappaVal).toFixed(4)}`,
    sub: 'MiniMax M4 vs GPT-6.3 Astra 30 筆'
  },


  {
    label: '論文研究進度',
    value: milestoneDone.length ? `${milestoneDone.join('–')} 完成` : 'M1–M4 完成',
    sub: `${milestoneWip.length ? milestoneWip.join('、') + ' 撰寫中' : '初版撰寫中'}｜目標 2027-01-30`
  }
];
const frozen = DATA.bao2_series || [];
const gold = [
  {label:'寶二日資料', value:nzKpi(frozen.length || null), sub:'2016-01-01 ～ 2026-04-14'},
  {label:'全期低蓄水日數', value:frozen.length ? frozen.filter(r => r.storage != null && r.storage < 30).length + ' 天' : '—', sub:'蓄水率 <30%'},
  {label:'研究測站', value:nzKpi(DATA.stations.length || null), sub:'寶二氣象資料'},
  {label:'v2 保留樣本', value:nzKpi(sc.kept_total), sub:'候選樣本 ' + nzKpi(sc.candidates_total) + ' 筆'}
];
const renderKpis = items => items.map(k =>
  `<div class="kpi"><div class="label">${esc(k.label)}</div><div class="value">${esc(k.value)}</div><div class="sub">${esc(k.sub)}</div></div>`
).join('');
document.getElementById('kpi-grid').innerHTML = renderKpis(kpis);
document.getElementById('gold-grid').innerHTML = renderKpis(gold);

// Tab 1 Environment table
document.getElementById('env-tbody').innerHTML = DATA.environment.models.map(m =>
  `<tr><td><strong>${esc(m.name)}</strong></td><td>${esc(m.role)}</td><td><code>${esc(m.cli)}</code></td><td><span class="badge badge-ok">可用</span></td></tr>`
).join('') +
`<tr><td><strong>AgentsCowork</strong></td><td>多代理協作架構</td><td><code>GEMINI.md + .agents/</code></td><td><span class="badge ${DATA.environment.agents_cowork ? 'badge-ok' : 'badge-warn'}">${DATA.environment.agents_cowork ? '已部署' : '待部署'}</span></td></tr>` +
`<tr><td><strong>政大格式規範</strong></td><td>裝訂／字體／APA</td><td><code>05. 論文/格式規範/</code></td><td><span class="badge ${DATA.environment.format_docs_ready ? 'badge-ok' : 'badge-warn'}">${DATA.environment.format_docs_ready ? '已下載' : '缺少'}</span></td></tr>`;

document.getElementById('milestone-tbody').innerHTML = DATA.milestones.map(m => {
  const cls = m.status === 'done' ? 'badge-ok' : (m.status === 'in_progress' ? 'badge-warn' : 'badge-accent');
  const mark = m.status === 'done' ? ' ✓' : (m.status === 'in_progress' ? '（進行中）' : '');
  return `<tr><td><span class="badge ${esc(cls)}">${esc(m.id)}${esc(mark)}</span></td><td>${esc(m.title)}</td><td>${esc(m.owner)}</td><td style="white-space:nowrap;">${esc(m.dates)}</td></tr>`;
}).join('');

// M1 Astra audit alerts & automation DB status
document.getElementById('audit-alerts-list').innerHTML = (DATA.audit_alerts || []).map(a => `<li style="margin-bottom:4px;">${esc(a)}</li>`).join('');
const autoDb = (DATA.db && DATA.db.automation) || {};
const latestOni = autoDb.noaa_oni_latest || {};
const cqdCv = DATA.cqd_cross_validation || {};
document.getElementById('auto-db-summary').innerHTML =
  `寶二最新日報：<strong>${esc(autoDb.bao2_daily_latest_date ?? '—')}（${esc(autoDb.bao2_daily_latest_storage ?? '—')}%）</strong> ｜ ` +
  `CQD 週基準：<strong>${esc(autoDb.weekly_ref_cnt ?? '—')} 筆</strong>（有效 ${esc(autoDb.weekly_ref_valid_cnt ?? '—')}，MAE ${esc(cqdCv.mae_pp ?? '—')} pp） ｜ ` +
  `CWA 新補氣象：<strong>${esc(autoDb.weather_daily_cnt ?? '—')} 筆</strong>（${esc(autoDb.weather_daily_min ?? '')}～${esc(autoDb.weather_daily_max ?? '')}） ｜ ` +
  `NOAA ONI：<strong>${esc(autoDb.noaa_oni_cnt ?? '—')} 筆／${esc(autoDb.noaa_oni_seasons ?? '—')} 季</strong>（最新 ${esc(latestOni.season ?? '')} ${esc(latestOni.year ?? '')}: ${esc(latestOni.oni_value ?? '—')} ${esc(latestOni.enso_phase ?? '')}） ｜ ` +
  `水利署預警：<strong>${esc(autoDb.wra_warnings_cnt ?? '—')} 筆</strong>（新竹／寶二 ${esc(autoDb.wra_warnings_hsinchu ?? '—')}）`;
document.getElementById('risk-recent-tbody').innerHTML = (autoDb.risk_scores_recent || []).map(r =>
  `<tr><td>${esc(r.score_date)}</td><td>${esc(Number(r.storage_rate).toFixed(2))}%</td><td>${esc(Number(r.storage_risk).toFixed(2))}</td>` +
  `<td>${esc(r.enso_phase)}</td><td>×${esc(Number(r.enso_multiplier).toFixed(2))}</td><td><strong>${esc(Number(r.composite_risk).toFixed(2))}</strong></td>` +
  `<td><span class="badge ${esc(String(r.alert_level).includes('紅') ? 'badge-danger' : (String(r.alert_level).includes('藍') ? 'badge-ok' : 'badge-warn'))}">${esc(r.alert_level)}</span></td></tr>`
).join('');

// Tab 2: Year filter options
const years = [...new Set(DATA.bao2_series.map(d => d.year).filter(Boolean))].sort();
const yearSel = document.getElementById('year-filter');
years.forEach(y => {
  const opt = document.createElement('option');
  opt.value = String(y);
  opt.textContent = y + ' 年';
  yearSel.appendChild(opt);
});

let bao2Chart, predChart, rmseChart;
function renderBao2Chart(filterYear = 'all') {
  if (!hasChart) return;
  const rows = filterYear === 'all' ? DATA.bao2_series : DATA.bao2_series.filter(d => String(d.year) === String(filterYear));
  const step = filterYear === 'all' ? Math.max(1, Math.floor(rows.length / 600)) : 1;
  const sampled = rows.filter((_, i) => i % step === 0 || i === rows.length - 1);
  if (bao2Chart) bao2Chart.destroy();
  bao2Chart = new Chart(document.getElementById('bao2Chart'), {
    type: 'line',
    data: {
      labels: sampled.map(r => r.date),
      datasets: [
        {
          label: '蓄水率 (%)',
          data: sampled.map(r => r.storage),
          borderColor: '#1d5b9b',
          backgroundColor: 'rgba(29,91,155,0.08)',
          borderWidth: 1.6,
          pointRadius: 0,
          fill: true,
        },
        {
          label: '30% 低蓄水警戒線',
          data: sampled.map(() => 30),
          borderColor: '#b42318',
          borderWidth: 1.4,
          borderDash: [6, 5],
          pointRadius: 0,
          fill: false,
        }
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: { min: 0, max: 105, title: { display: true, text: '蓄水率 (%)' } },
        x: { ticks: { maxTicksLimit: 12 } }
      },
      plugins: { legend: { position: 'top' } }
    }
  });
}
renderBao2Chart('all');
yearSel.addEventListener('change', e => renderBao2Chart(e.target.value));

function renderPredChart(horizon = '7') {
  if (!hasChart) return;
  const rows = DATA.test_predictions_v2[horizon] || [];
  if (predChart) predChart.destroy();
  predChart = new Chart(document.getElementById('predChart'), {
    type: 'line',
    data: {
      labels: rows.map(r => r.target_date),
      datasets: [
        { label: '真實值', data: rows.map(r => r.actual), borderColor: '#181c20', borderWidth: 2, pointRadius: 0 },
        { label: 'LSTM', data: rows.map(r => r.lstm), borderColor: '#8b1e2d', borderWidth: 1.8, pointRadius: 0 },
        { label: 'Persistence 基準', data: rows.map(r => r.persistence), borderColor: '#1b7a4f', borderWidth: 1.5, borderDash: [5,4], pointRadius: 0 },
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { x: { ticks: { maxTicksLimit: 8 } }, y: { min: 0, max: 105 } }
    }
  });
  document.getElementById('pred-insight').textContent = horizon === '7'
    ? '觀察：h7 測試期 LSTM（RMSE 4.60 pp、R² 0.937）優於 Persistence（RMSE 5.86 pp）。'
    : '關鍵洞察：h14 測試期 Persistence（RMSE 8.57 pp、R² 0.810）反超 LSTM（RMSE 8.87 pp、R² 0.797），顯示模型直接預測絕對水位易受高自相關拖累。';
}
renderPredChart('7');
document.querySelectorAll('[data-horizon]').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('[data-horizon]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    renderPredChart(btn.dataset.horizon);
  });
});

if (hasChart) {
  const modelsOrder = ['persistence', 'ridge', 'random_forest', 'lstm'];
  const labels = ['Persistence', 'Ridge', 'Random Forest', 'LSTM'];
  const pick = (h, m) => (DATA.metrics_v2.find(x => x.horizon === h && x.split === 'test' && x.model === m) || {}).rmse_pp;
  rmseChart = new Chart(document.getElementById('rmseChart'), {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'h7 測試 RMSE (pp)', data: modelsOrder.map(m => pick(7, m)), backgroundColor: '#1d5b9b' },
        { label: 'h14 測試 RMSE (pp)', data: modelsOrder.map(m => pick(14, m)), backgroundColor: '#8b1e2d' },
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { beginAtZero: true, title: { display: true, text: 'RMSE（百分點 pp）' } } }
    }
  });
}

// Metrics table
const sortedMetrics = [...DATA.metrics_v2].sort((a, b) => a.horizon - b.horizon || ['train','val','test'].indexOf(a.split) - ['train','val','test'].indexOf(b.split));
const fmt = (v, d = 3) => v === null || v === undefined ? '—' : Number(v).toFixed(d);
document.getElementById('metrics-tbody').innerHTML = sortedMetrics.map(m =>
  `<tr><td>h${esc(m.horizon)}</td><td><strong>${esc(m.model)}</strong></td><td>${esc(m.split)}</td>` +
  `<td class="num">${esc(m.n ?? '—')}</td><td class="num">${esc(fmt(m.mae_pp, 2))}</td>` +
  `<td class="num">${esc(fmt(m.rmse_pp, 2))}</td><td class="num">${esc(fmt(m.r2, 4))}</td>` +
  `<td class="num">${esc(fmt(m.mape_percent, 2))}</td><td class="num">${esc(m.n_low_storage ?? '—')}</td></tr>`
).join('');

// ── M3 v3 北／中／南三園區跨區模型成績單（單位：蓄水率百分點 pp）─────────
const v3x = DATA.v3_cross_region || {};
const v3Body = document.getElementById('v3-cross-tbody');
if (v3Body) {
  const v3rows = v3x.rows || [];
  const modelNames = { persistence: 'Persistence', ridge: 'Ridge', random_forest: 'Random Forest', lstm: 'LSTM' };
  if (v3x.present && v3rows.length) {
    v3Body.innerHTML = v3rows.map(r =>
      `<tr><td><strong>${esc(r.region)}</strong></td><td>${esc(r.reservoir)}</td>` +
      `<td class="num">h${esc(r.horizon)}</td><td>${esc(modelNames[r.model] || r.model)}</td>` +
      `<td class="num">${esc(fmt(r.mae_pp, 2))}</td><td class="num">${esc(fmt(r.rmse_pp, 2))}</td>` +
      `<td class="num">${esc(fmt(r.mape_pct, 2))}</td><td class="num">${esc(r.n ?? '—')}</td>` +
      `<td>${esc(r.weather_rule || '—')}</td></tr>`
    ).join('');
    document.getElementById('v3-cross-note').textContent =
      `指標單位：${v3x.metric_units || '蓄水率百分點（pp）'}。MAE／RMSE 皆以 pp 表示，非百分比；本表不提供準確率欄位。`;
  } else {
    v3Body.innerHTML = '<tr><td colspan="9">尚未產生 v3 跨區成績單（v3_summary.json 不存在或格式不符），本區塊留白待補。</td></tr>';
    document.getElementById('v3-cross-note').textContent = '（v3_summary.json 尚未產生，本區塊為降級佔位。）';
  }
}

// ── M3 WRA 官方正本回補（repair_audit_report.json，唯讀）─────────────────
const nz = (v) => (v === null || v === undefined) ? '—' : Number(v).toLocaleString('en-US');
const pc = (v) => (v === null || v === undefined) ? '—' : Number(v).toFixed(2) + '%';
const wb = DATA.wra_backfill_audit || {};
const wbBody = document.getElementById('wra-backfill-tbody');
if (wbBody) {
  if (wb.present) {
    const wbItems = [
      ['WRA 官方正本回補列數', nz(wb.rows_upserted), '寫入 automation.wra_reservoir_official_backfill；public.reservoir_daily 與 CQD TSV 僅唯讀比對'],
      ['異常日修復天數', nz(wb.quarantine_days) + ' 天', `涵蓋 ${nz(wb.quarantine_rows)} 列（隔離清單 + CQD 差異合併去重）`],
      ['CQD 一致率（±2pp）', `${pc(wb.cqd_before_pct)} → ${pc(wb.cqd_after_pct)}`, `比對 ${nz(wb.cqd_pairs)} 組配對；差異單位為百分點（pp）`],
      ['2026 缺口回補', nz(wb.gap_2026_rows) + ' 列', `涵蓋 ${nz(wb.gap_2026_days)} 個曆日，其中 ${nz(wb.gap_2026_valid_rows)} 列具有效蓄水率`],
      ['2014–2015 寶二覆蓋', `${nz(wb.bao2_days_valid)} / ${nz(wb.bao2_calendar_days)} 天`, '官方正本已補滿 2014-01-01～2015-12-31 之 730 個曆日，左側為具有效蓄水率之天數'],
    ];
    wbBody.innerHTML = wbItems.map(it =>
      `<tr><td><strong>${esc(it[0])}</strong></td><td class="num">${esc(it[1])}</td><td>${esc(it[2])}</td></tr>`
    ).join('');
    document.getElementById('wra-backfill-summary').innerHTML =
      `官方正本回補 <strong>${nz(wb.rows_upserted)} 列</strong>已入庫；CQD 交叉比對一致率由 <strong>${pc(wb.cqd_before_pct)}</strong> 提升至 <strong>${pc(wb.cqd_after_pct)}</strong>（±2pp，單位 pp）；2014–2015 寶二有效覆蓋 <strong>${nz(wb.bao2_days_valid)}／${nz(wb.bao2_calendar_days)}</strong> 天。`;
  } else {
    wbBody.innerHTML = '<tr><td colspan="3">尚未產生 WRA 回補稽核報告（repair_audit_report.json 不存在），本區塊留白待補。</td></tr>';
    document.getElementById('wra-backfill-summary').textContent = '（repair_audit_report.json 尚未產生，本區塊為降級佔位。）';
  }
}

// ── M3 CODiS 全 39 站氣象補抓（automation.weather_daily，唯讀）──────────
const cd = DATA.codis_39 || {};
const cdBody = document.getElementById('codis-tbody');
if (cdBody) {
  if (cd.present) {
    const cdItems = [
      ['CODiS 目標站數', nz(cd.stations_targeted) + ' 站', `run_id：${cd.run_id || 'codis_all39_20261227'}`],
      ['已入庫站數', nz(cd.stations_in_db) + ' 站', `已完成 ${nz(cd.stations_done)}／${nz(cd.stations_targeted)} 站補抓，失敗月份 0`],
      ['automation.weather_daily 總列數', nz(autoDb.weather_daily_cnt) + ' 列', `DB 即時唯讀統計；區內站數 ${nz(autoDb.weather_daily_stations)} 站`],
      ['資料期間', `${cd.min_date ?? '—'} ～ ${cd.max_date ?? '—'}`, '2016-01-01 起至 2026-11-30 全期日資料'],
    ];
    cdBody.innerHTML = cdItems.map(it =>
      `<tr><td><strong>${esc(it[0])}</strong></td><td class="num">${esc(it[1])}</td><td>${esc(it[2])}</td></tr>`
    ).join('');
    document.getElementById('codis-summary').innerHTML =
      `全 <strong>${esc(nz(cd.stations_targeted))} 站</strong> CODiS 補抓完成，<strong>${esc(nz(cd.stations_in_db))} 站</strong>資料入庫 automation.weather_daily，共 <strong>${esc(nz(autoDb.weather_daily_cnt))} 列</strong>（${esc(cd.min_date ?? '—')} ～ ${esc(cd.max_date ?? '—')}）。` +
      (cd.missing_note
        ? ` <strong>${esc(cd.missing_note)}</strong>（該站為 2026 年新設站，CODiS 尚無歷史日資料可回補，非補抓失敗）。`
        : (cd.stations_in_db != null && cd.stations_targeted != null && cd.stations_in_db < cd.stations_targeted
            ? ' 補抓站數與入庫站數差異原因待補（無法即時查核 automation.weather_daily 站號）。'
            : ''));
  } else {
    cdBody.innerHTML = '<tr><td colspan="3">尚未產生 CODiS 39 站補抓進度檔，本區塊留白待補。</td></tr>';
    document.getElementById('codis-summary').textContent = '（codis_all39 進度檔尚未產生，本區塊為降級佔位。）';
  }
}

// ── 執行期安全網：所有未包覆的表格自動加上水平捲動容器 ─────────────────
document.querySelectorAll('table').forEach(t => {
  if (!t.closest('.table-wrap')) {
    const wrap = document.createElement('div');
    wrap.className = 'table-wrap';
    t.parentNode.insertBefore(wrap, t);
    wrap.appendChild(t);
  }
});

// Tab 3: Weather exclusions & observation time offsets
if (hasChart) {
  const ex = DATA.weather_exclusions.primary_top10 || [];
  // 排除原因轉人話：變數代碼 → 中文、站碼 → 站名（例：pp01|72D080|*0.0 → 雨量｜桃改五峰（*0.0））
  const VAR_CN = { pp01: '雨量', wd01: '風向', ps01: '氣壓', rh01: '濕度', tx01: '氣溫' };
  const STATION_CN = {};
  (DATA.stations || []).forEach(s => {
    if (s && s.stno) STATION_CN[s.stno] = String(s.stname || s.stno).replace(/分場$/, '');
  });
  const prettyReason = (reason) => {
    const raw = String(reason || '').replace(/\|code:/g, '|').replace(/^code:/, '');
    const parts = raw.split('|').map(p => p.trim()).filter(Boolean);
    if (parts.length >= 2) {
      const varCn = VAR_CN[parts[0]] || parts[0];
      const stCn = STATION_CN[parts[1]] || parts[1];
      const tail = parts.slice(2).join('｜');
      return tail ? `${varCn}｜${stCn}（${tail}）` : `${varCn}｜${stCn}`;
    }
    return raw;
  };
  new Chart(document.getElementById('exclusionChart'), {
    type: 'bar',
    data: {
      labels: ex.map(x => prettyReason(x.reason)),
      datasets: [{ label: '排除候選數', data: ex.map(x => x.count), backgroundColor: '#8b1e2d' }]
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } }
    }
  });
  const topOff = DATA.observation_time_audit.top_offsets || {};
  const offKeys = Object.keys(topOff).sort((a, b) => Number(a) - Number(b));
  new Chart(document.getElementById('offsetChart'), {
    type: 'bar',
    data: {
      labels: offKeys.map(k => (Number(k) > 0 ? '+' : '') + k + ' 天'),
      datasets: [{ label: '列數', data: offKeys.map(k => topOff[k]), backgroundColor: '#b4690e' }]
    },
    options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } } }
  });
}
const oa = DATA.observation_time_audit || {};
document.getElementById('obs-summary-text').textContent =
  `總列數 ${oa.total_rows ?? '—'}，日期不一致 ${oa.mismatch_rows ?? '—'} 筆（主要集中在 2016–2017 年，偏移 -4 天佔 228 筆），目前均保守排除於目標日之外。`;

document.getElementById('stations-tbody').innerHTML = DATA.stations.map(s =>
  `<tr><td><code>${esc(s.stno)}</code></td><td>${esc(s.stname)}</td>` +
  `<td>${s.is_rain_only ? '<span class="badge badge-warn">雨量站</span>' : '<span class="badge badge-ok">氣象／農業站</span>'}</td>` +
  `<td>${esc(s.opened)}</td><td>${esc(s.first_row)}</td><td>${esc(s.last_row)}</td><td class="num">${esc((s.rows ?? 0).toLocaleString())}</td>` +
  `<td>${esc(s.last_complete_six || '—')}</td></tr>`
).join('');

document.getElementById('holdout-tbody').innerHTML = DATA.holdout_designs.map(h =>
  `<tr><td><code>${esc(h.design)}</code></td><td>${esc(h.split)}</td><td class="num">h${esc(h.horizon)}</td>` +
  `<td>${esc(h.target_start)} ～ ${esc(h.target_end)}</td><td class="num">${esc(h.kept ?? '—')}</td>` +
  `<td class="num"><strong>${esc(h.lt_30 ?? 0)}</strong></td></tr>`
).join('');

const wra = DATA.wra_warnings || {};
if (wra.present) {
  const dist = Object.entries(wra.by_level || {}).map(([k, v]) => `${k}: ${v} 筆`).join('｜');
  document.getElementById('wra-stats').innerHTML =
    `全台共 <strong>${esc(wra.total)}</strong> 筆（${esc(wra.first_date)} ～ ${esc(wra.last_date)}），新竹／寶二 <strong>${esc(wra.hsinchu_count)}</strong> 筆（${esc(dist)}）。`;
  document.getElementById('wra-tbody').innerHTML = (wra.recent_hsinchu || []).map(r =>
    `<tr><td style="white-space:nowrap;">${esc(r.date)}</td><td><span class="badge ${esc(r.level.includes('限水') ? 'badge-danger' : 'badge-warn')}">${esc(r.level)}</span></td><td>${esc(r.title)}</td></tr>`
  ).join('');
}

// ── Tab 4：5×5 風險矩陣試算器（L 機率 × I 衝擊 = 1～25 分）────────────
const IMPACT_NAMES = { 1: 'I1 正常', 2: 'I2 稍緊', 3: 'I3 一階', 4: 'I4 二階', 5: 'I5 三階' };
const L_NAMES = { 1: 'L1 正常', 2: 'L2 稍緊', 3: 'L3 警戒', 4: 'L4 高風險', 5: 'L5 大旱' };
const ALERT_BANDS = [
  { max: 4,  cls: 'mx-b1', badge: 'badge-blue',   label: '藍燈｜水情正常' },
  { max: 9,  cls: 'mx-b2', badge: 'badge-green',  label: '綠燈｜水情正常但需留意' },
  { max: 14, cls: 'mx-b3', badge: 'badge-yellow', label: '黃燈｜水情稍緊' },
  { max: 19, cls: 'mx-b4', badge: 'badge-orange', label: '橘燈｜應加強減壓與應變' },
  { max: 25, cls: 'mx-b5', badge: 'badge-danger', label: '紅燈｜高度限水警戒' }
];
const GUIDES = {
  1: '水情穩定：維持日常蓄水調度即可，持續觀察天氣預報即可。',
  2: '水情稍緊：留意天氣預報與上游來水，必要時提前準備抽水與減水方案。',
  3: '水情警戒：啟動節水宣導與水源調度滾動檢討，追蹤每日蓄水率變化。',
  4: '高風險：啟動減水與抗旱機制，通知用水大戶盤點替代水源。',
  5: '大旱：啟動限水與緊急應變，並對外發布枯旱資訊與抗旱計畫。'
};
function alertBand(score) { return ALERT_BANDS.find(b => score <= b.max) || ALERT_BANDS[ALERT_BANDS.length - 1]; }
renderRegionalData();
function peToLevel(pe) {
  if (pe < 15) return 1;
  if (pe < 30) return 2;
  if (pe < 50) return 3;
  if (pe < 75) return 4;
  return 5;
}
let curLevel = 3, curImpact = 3;

// 5×5 矩陣版面（一次產出，之後只更新 .sel 與內容）
const matrixWrap = document.getElementById('matrix-wrap');
if (matrixWrap) {
  let html = '<div class="mx-cell mx-head mx-rowhead">L ＼ I</div>';
  for (let i = 1; i <= 5; i++) html += `<div class="mx-cell mx-head">${IMPACT_NAMES[i]}</div>`;
  for (let l = 1; l <= 5; l++) {
    html += `<div class="mx-cell mx-rowhead">${L_NAMES[l]}</div>`;
    for (let i = 1; i <= 5; i++) {
      const sc = l * i;
      html += `<div class="mx-cell ${alertBand(sc).cls}" data-l="${l}" data-i="${i}">${sc}</div>`;
    }
  }
  matrixWrap.innerHTML = html;
}

function updateMatrix() {
  const pe = Number(document.getElementById('rng-pe').value);
  const lvl = peToLevel(pe);
  curLevel = lvl;
  const score = lvl * curImpact;
  const band = alertBand(score);
  document.getElementById('lbl-pe').textContent = `${pe}%（${L_NAMES[lvl]}）`;
  document.getElementById('lbl-impact').textContent = IMPACT_NAMES[curImpact];
  document.getElementById('risk-score').textContent = String(score);
  document.getElementById('risk-badge').innerHTML = `<span class="badge ${band.badge}">${band.label}</span>`;
  document.getElementById('risk-guide').innerHTML =
    `<strong>${lvl} × ${curImpact} = ${score} 分（${band.label.split('｜')[0]}）</strong><br>${GUIDES[lvl]}`;
  // 矩陣選取格
  document.querySelectorAll('#matrix-wrap .mx-cell[data-l]').forEach(c => {
    c.classList.toggle('sel', Number(c.dataset.l) === lvl && Number(c.dataset.i) === curImpact);
  });
  // 預設鈕同步
  document.querySelectorAll('#pe-presets .btn-preset').forEach(b => {
    b.classList.toggle('active', Number(b.dataset.pe) === pe);
  });
}
document.getElementById('rng-pe').addEventListener('input', updateMatrix);
document.querySelectorAll('#pe-presets .btn-preset').forEach(btn => {
  btn.addEventListener('click', () => {
    document.getElementById('rng-pe').value = btn.dataset.pe;
    updateMatrix();
  });
});
document.querySelectorAll('#impact-levels .btn-lvl').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('#impact-levels .btn-lvl').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    curImpact = Number(btn.dataset.level);
    updateMatrix();
  });
});
if (matrixWrap) {
  matrixWrap.addEventListener('click', ev => {
    const cell = ev.target.closest('.mx-cell[data-l]');
    if (!cell) return;
    const l = Number(cell.dataset.l), i = Number(cell.dataset.i);
    // 反推對應的機率門檻中位數，直接把滑桿與衝擊等級帶到該格
    const peMid = { 1: 8, 2: 22, 3: 38, 4: 62, 5: 88 }[l];
    document.getElementById('rng-pe').value = peMid;
    curImpact = i;
    document.querySelectorAll('#impact-levels .btn-lvl').forEach(b => {
      b.classList.toggle('active', Number(b.dataset.level) === i);
    });
    updateMatrix();
  });
}
updateMatrix();

// ── ⓘ 資訊提示元件（零 CDN；滑鼠停留顯示，點擊切換）────────────────────
const JARGON = [
  ['RMSE (pp)', '均方根誤差（百分點）：預測值與實際蓄水率差距「平方平均再開根號」，數字越小表示預測越準。'],
  ['MAE (pp)', '平均絕對誤差（百分點）：預測值與實際蓄水率差距的平均值，數字越小表示預測越準。'],
  ['MAE', '平均絕對誤差：預測值與實際值差距取絕對值後的平均，數字越小越準。'],
  ['CQD 交叉比對', '交叉比對（Cross-Validation）：把同一批資料切成兩半互相驗證，檢查模型有沒有「背答案」。'],
  ['NOAA ONI', 'NOAA 熱帶太平洋海溫指數：用來判斷聖嬰／反聖嬰（偏濕／偏乾）氣候情境的官方月季指標。'],
  ['Hold-out 乾旱考場', '保留考場（Hold-out）：先完全不让模型看的資料，留到最後一次考試，專門測試模型在真正枯旱時會不會失準。'],
  ['選擇偏誤', '選擇偏誤（Selection Bias）：挑資料或挑指標時不自覺挑了好看的，會讓結果比實際樂觀。'],
  ['寶二核心實證凍結基準（20260920）', '鎖定快照：2026/09/20 當天把正式資料封存不再更動，確保論文數字可重現、可被口委覆核。'],
  ['6 道品質閘門', '品質閘門：資料進模型前必過的六道自動檢查，任何一道不過就整批退回，不讓髒資料混進來。'],
  ["Cohen's κ", 'Cohen\'s κ（卡培係數）：衡量兩個模型（或人與模型）判斷一致程度並扣除巧合一致的校正值，1 代表完全一致。'],
  ["Cohen\u2019s κ", 'Cohen\u2019s κ（卡培係數）：衡量兩個模型（或人與模型）判斷一致程度並扣除巧合一致的校正值，1 代表完全一致。'],
  ['Kappa', 'Kappa（卡培係數 Cohen\'s κ）：衡量兩個模型（或人與模型）判斷一致程度並扣除巧合一致的校正值，1 代表完全一致。'],
  ['pp', '百分點（percentage point）：兩個百分比直接相減的差值，不是相對變化比例。']
];
function buildTip(tipText) {
  const btn = document.createElement('span');
  btn.className = 'info-tip';
  btn.setAttribute('role', 'button');
  btn.setAttribute('tabindex', '0');
  btn.setAttribute('aria-label', '說明');
  btn.textContent = 'ⓘ';
  const pop = document.createElement('span');
  pop.className = 'tip-pop';
  pop.textContent = tipText;
  btn.appendChild(pop);
  return btn;
}
// 只在「完整單字」邊界命中，避免把 Kappa 拆成 Kapp + a（ⓘ 永遠排在整詞之後）
const WORD_CHAR = /[A-Za-z0-9_]/;
function findJargonTerm(text) {
  let best = null;
  for (const [term, tip] of JARGON) {
    let idx = text.indexOf(term);
    while (idx >= 0) {
      const before = idx > 0 ? text.charAt(idx - 1) : '';
      const after = text.charAt(idx + term.length) || '';
      const atBoundary = !WORD_CHAR.test(before) && !WORD_CHAR.test(after);
      if (atBoundary && (!best || idx < best.idx || (idx === best.idx && term.length > best.term.length))) {
        best = { idx, term, tip };
        break;
      }
      idx = text.indexOf(term, idx + 1);
    }
  }
  return best;
}
function decorateJargon(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(n) {
      if (!n.nodeValue || !n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
      const p = n.parentElement;
      if (!p) return NodeFilter.FILTER_REJECT;
      if (p.closest('script, style, code, .tip-pop, .info-tip, .jargon-wrap')) return NodeFilter.FILTER_REJECT;
      return JARGON.some(j => n.nodeValue.includes(j[0])) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
    }
  });
  const hits = [];
  while (walker.nextNode()) hits.push(walker.currentNode);
  hits.forEach(node => {
    const frag = document.createDocumentFragment();
    let rest = node.nodeValue, guard = 0;
    while (rest && guard++ < 60) {
      const best = findJargonTerm(rest);
      if (!best) { frag.appendChild(document.createTextNode(rest)); break; }
      if (best.idx > 0) frag.appendChild(document.createTextNode(rest.slice(0, best.idx)));
      const wrap = document.createElement('span');
      wrap.className = 'jargon-wrap';
      wrap.appendChild(document.createTextNode(best.term));
      wrap.appendChild(buildTip(best.tip));
      frag.appendChild(wrap);
      rest = rest.slice(best.idx + best.term.length);
    }
    node.parentNode.replaceChild(frag, node);
  });
}
document.addEventListener('click', ev => {
  const tip = ev.target.closest('.info-tip');
  if (!tip) {
    document.querySelectorAll('.info-tip.open').forEach(t => t.classList.remove('open'));
    return;
  }
  ev.stopPropagation();
  const wasOpen = tip.classList.contains('open');
  document.querySelectorAll('.info-tip.open').forEach(t => t.classList.remove('open'));
  if (!wasOpen) tip.classList.add('open');
});
document.addEventListener('keydown', ev => {
  if (ev.key !== 'Enter' && ev.key !== ' ') return;
  const tip = ev.target.closest && ev.target.closest('.info-tip');
  if (!tip) return;
  ev.preventDefault();
  tip.classList.toggle('open');
});
decorateJargon(document.body);
</script>
</body>
</html>
"""


def build_chartjs_block() -> tuple[str, bool]:
    """回傳 (script 區塊, 是否成功內嵌本地 Chart.js)。

    規則：只使用本地 vendor 檔案離線內嵌；若檔案不存在或讀取失敗，
    回傳明確的離線提示並讓前端優雅降級——絕不產生任何外部 <script src="http...">。
    """
    try:
        if CHART_VENDOR_PATH.exists():
            js = CHART_VENDOR_PATH.read_text(encoding="utf-8")
            if js.strip():
                # 避免 JS 內容中的 </script 提前閉合 HTML <script> 標籤
                safe = re.sub(r"</script", r"<\\/script", js, flags=re.IGNORECASE)
                header = "/* Chart.js 4.4.4 — local vendor inlined (offline, no CDN) */"
                return f"<script>\n{header}\n{safe}\n</script>", True
    except Exception:
        pass

    fallback = (
        "<script>\n"
        "/* 離線降級：本地 Chart.js vendor 檔案（data/dashboard/vendor/chart.umd.min.js）\n"
        "   不存在或讀取失敗，已停用所有圖表繪製；數據卡片、表格與試算器仍可正常使用。 */\n"
        "window.__CHART_VENDOR_MISSING__ = true;\n"
        "document.documentElement.setAttribute('data-chart-vendor', 'missing');\n"
        "</script>"
    )
    return fallback, False


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = build_payload()
    chart_block, chart_inlined = build_chartjs_block()
    payload["chartjs"] = {
        "vendor_path": str(CHART_VENDOR_PATH),
        "inlined": chart_inlined,
        "vendor_bytes": CHART_VENDOR_PATH.stat().st_size if CHART_VENDOR_PATH.exists() else 0,
        "external_cdn_requests": 0,
    }
    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2)
    summary_path = OUT_DIR / "status_summary.json"
    summary_path.write_text(payload_json, encoding="utf-8")

    # 避免 HTML 內 </script> 提早閉合
    embedded = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    html = HTML_TEMPLATE.replace("__CHARTJS_BLOCK__", chart_block)
    html = html.replace("__PAYLOAD_JSON__", embedded)
    html_path = OUT_DIR / "thesis_dashboard.html"
    html_path.write_text(html, encoding="utf-8")

    print(f"OK summary: {summary_path} ({summary_path.stat().st_size} bytes)")
    print(f"OK dashboard: {html_path} ({html_path.stat().st_size} bytes)")
    # 容器內 ROOT_COPY.parent 為 /（唯讀），僅於宿主可寫目錄複製根目錄副本
    if ROOT_COPY.parent != Path("/") and os.access(ROOT_COPY.parent, os.W_OK):
        try:
            shutil.copy2(html_path, ROOT_COPY)
        except PermissionError as exc:
            print(f"WARN root copy unavailable: {exc}")
        else:
            print(f"OK root copy: {ROOT_COPY} ({ROOT_COPY.stat().st_size} bytes)")
    else:
        print(f"SKIP root copy: {ROOT_COPY.parent} 不可寫（容器模式）")
    print(f"DB connected: {payload['environment']['docker_db']}")
    print(f"Chart.js inlined from local vendor: {chart_inlined} (external CDN requests: 0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
