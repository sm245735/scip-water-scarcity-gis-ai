# -*- coding: utf-8 -*-
"""
臺灣北・中・南科學園區水資源風險監控儀表板 v2（Leaflet WebGIS 單檔自包含 HTML）。
產出（三處位元組一致）：
  - data/dashboard/taiwan_science_parks_map.html
  - D:/master_thesis/台灣三大科學園區水資源圖台雛型.html（既有副本）
  - D:/master_thesis/臺灣北・中・南科學園區水資源風險監控儀表板.html（v2 正名副本）
Leaflet 資產一律走本地 vendor 離線內嵌，絕不引用任何外部 CDN。
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from shapely.geometry import shape

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
GIS_DIR = REPO_ROOT / "data" / "gis_phase0"
OUT_DIR = REPO_ROOT / "data" / "dashboard"
ROOT_COPY = WORKSPACE_ROOT / "台灣三大科學園區水資源圖台雛型.html"
ROOT_COPY_V2 = WORKSPACE_ROOT / "臺灣北・中・南科學園區水資源風險監控儀表板.html"

TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8))


def clean_val(v: Any) -> Any:
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, dict):
        return {str(k): clean_val(x) for k, x in v.items()}
    if isinstance(v, list):
        return [clean_val(x) for x in v]
    return v


def read_json(p: Path) -> dict[str, Any]:
    return json.loads(p.read_text(encoding="utf-8"))


def load_vendor_asset(name: str) -> str:
    """讀取本地 Leaflet 資產（離線自包含用），不存在時直接拋錯而非靜默降級。"""
    p = REPO_ROOT / "data" / "dashboard" / "vendor" / name
    if not p.exists():
        raise FileNotFoundError(
            f"缺少離線 Leaflet 資產：{p}。請將 leaflet.css / leaflet.js 放入 data/dashboard/vendor/。"
        )
    return p.read_text(encoding="utf-8")


# ----------------------------------------------------------------------------- #
# 園區主基地錨點（MultiPolygon 取面積最大單一 Polygon → representative_point）
# ----------------------------------------------------------------------------- #
def compute_park_anchors(geojson: dict[str, Any]) -> dict[str, list[float]]:
    """回傳 {park_id: [lat, lon]}；錨點取園區主基地多邊形的代表點（Leaflet [lat, lon]）。"""
    anchors: dict[str, list[float]] = {}
    for feat in geojson.get("features", []):
        props = feat.get("properties") or {}
        park_id = props.get("park_id")
        if not park_id:
            continue
        geom_data = feat.get("geometry")
        if not geom_data:
            continue
        try:
            geom = shape(geom_data)
        except Exception:
            continue
        if geom.geom_type == "Polygon":
            polys = [geom]
        elif geom.geom_type == "MultiPolygon":
            polys = list(geom.geoms)
        else:
            continue
        if not polys:
            continue
        main = max(polys, key=lambda g: g.area)  # 主基地：竹科新竹基地／中科台中園區／南科台南園區
        pt = main.representative_point()
        anchors[str(park_id)] = [round(pt.y, 5), round(pt.x, 5)]
    return anchors


def attach_anchors_to_parks(config: dict[str, Any], anchors: dict[str, list[float]]) -> None:
    """把 anchor 寫進各園區設定（就地修改）。"""
    for park in config.get("parks", []):
        a = anchors.get(str(park.get("park_id")))
        if a:
            park["anchor"] = [round(float(a[0]), 5), round(float(a[1]), 5)]


# ----------------------------------------------------------------------------- #
# 唯讀 DB 查詢
# ----------------------------------------------------------------------------- #
def _psql(sql: str, timeout: int = 20) -> str | None:
    try:
        pg_host = os.environ.get("PGHOST", "").strip()
        cmd = (
            [
                "psql", "-h", pg_host, "-p", os.environ.get("PGPORT", "5432"),
                "-U", os.environ.get("PGUSER", "thesis"),
                "-d", os.environ.get("PGDATABASE", "thesis_recovery"),
                "-t", "-A",
            ]
            if pg_host
            else ["docker", "exec", "-i", "thesis-recovery-db-1", "psql", "-U", "thesis", "-d", "thesis_recovery", "-t", "-A"]
        )
        proc = subprocess.run(
            cmd,
            input=sql, text=True, encoding="utf-8", capture_output=True, timeout=timeout, check=False
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and raw:
            return raw
    except Exception:
        pass
    return None


def query_latest_risk_and_oni() -> dict[str, Any]:
    sql = """
    SELECT json_build_object(
      'oni', (
        SELECT json_build_object('year', year, 'season', season, 'oni_value', oni_value, 'enso_phase', enso_phase)
        FROM automation.noaa_oni_monthly
        ORDER BY year DESC, CASE season
          WHEN 'NDJ' THEN 12 WHEN 'OND' THEN 11 WHEN 'SON' THEN 10 WHEN 'ASO' THEN 9
          WHEN 'JAS' THEN 8 WHEN 'JJA' THEN 7 WHEN 'MJJ' THEN 6 WHEN 'AMJ' THEN 5
          WHEN 'MAM' THEN 4 WHEN 'FMA' THEN 3 WHEN 'JFM' THEN 2 WHEN 'DJF' THEN 1 ELSE 0 END DESC
        LIMIT 1
      ),
      'warnings_hsinchu', (SELECT COUNT(*) FROM automation.wra_drought_warnings WHERE is_hsinchu_bao2),
      'warnings_total', (SELECT COUNT(*) FROM automation.wra_drought_warnings),
      'bao2_latest_score', (
        SELECT json_build_object('score_date', score_date::text, 'storage_rate', storage_rate, 'composite_risk', composite_risk, 'alert_level', alert_level)
        FROM risk.daily_scores ORDER BY score_date DESC LIMIT 1
      )
    );
    """
    raw = _psql(sql, timeout=15)
    if raw and "{" in raw:
        try:
            return json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception:
            pass
    return {}


def query_recent_warnings() -> dict[str, list[dict[str, Any]]]:
    """唯讀取 automation.wra_drought_warnings，依北／中／南各取最新 5 筆；失敗靜默回空陣列。"""
    empty: dict[str, list[dict[str, Any]]] = {"north": [], "central": [], "south": []}
    cols = "warning_date::text AS warning_date, level::text AS level, reservoir_name, region, title"
    sql = f"""
    SELECT json_build_object(
      'north', (SELECT json_agg(t) FROM (SELECT {cols} FROM automation.wra_drought_warnings
                WHERE is_hsinchu_bao2 OR reservoir_name ~ '寶山|永和山' OR region ~ '新竹'
                ORDER BY warning_date DESC LIMIT 5) t),
      'central', (SELECT json_agg(t) FROM (SELECT {cols} FROM automation.wra_drought_warnings
                WHERE reservoir_name ~ '鯉魚潭|德基' OR region ~ '臺中|台中|苗栗'
                ORDER BY warning_date DESC LIMIT 5) t),
      'south', (SELECT json_agg(t) FROM (SELECT {cols} FROM automation.wra_drought_warnings
                WHERE reservoir_name ~ '曾文|烏山頭|南化' OR region ~ '臺南|台南|嘉義'
                ORDER BY warning_date DESC LIMIT 5) t)
    );
    """
    raw = _psql(sql, timeout=25)
    if raw and "{" in raw:
        try:
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            return {
                "north": data.get("north") or [],
                "central": data.get("central") or [],
                "south": data.get("south") or [],
            }
        except Exception:
            pass
    return empty


# ----------------------------------------------------------------------------- #
# M2 真實資料庫串接（唯讀；失敗一律靜默降級）
# ----------------------------------------------------------------------------- #
def _psql_json_obj(sql: str, timeout: int = 20) -> dict[str, Any]:
    """把 psql -t -A 輸出解析成 JSON 物件；任何失敗皆靜默回 {}（離線仍可產出 HTML）。"""
    raw = _psql(sql, timeout=timeout)
    if raw and "{" in raw:
        try:
            return json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception:
            pass
    return {}


def query_park_water_usage() -> dict[str, Any]:
    """只輸出最新月明細與各年摘要，離線建置時略過。"""
    try:
        data = _psql_json_obj("""
            WITH latest AS (
                SELECT max(period_month) AS period_month
                FROM automation.nstc_park_water_usage WHERE usage_cmd IS NOT NULL
            ), sites AS (
                SELECT park_id, roc_year, ad_year, sub_park_name, is_main_site,
                       avg(usage_cmd) AS site_avg, array_agg(month) AS months
                FROM automation.nstc_park_water_usage WHERE usage_cmd IS NOT NULL
                GROUP BY park_id, roc_year, ad_year, sub_park_name, is_main_site
            )
            SELECT json_build_object(
                'current', (SELECT json_agg(r ORDER BY usage_cmd DESC NULLS LAST, sub_park_name)
                            FROM automation.nstc_park_water_usage r JOIN latest USING (period_month)),
                'sites', (SELECT json_agg(s ORDER BY ad_year) FROM sites s))
        """)
        current = data.get("current")
        if not current:
            return {}

        def pct(amount, usage):
            return round(amount / usage * 100, 2) if usage > 0 else None

        parks = {}
        for park in ("hsinchu", "central", "southern"):
            rows = [r for r in current if r["park_id"] == park]
            main = next((r for r in rows if r["is_main_site"]), {})
            total = sum((r["usage_cmd"] or 0 for r in rows), 0.0)
            reclaimed = sum((r["reclaimed_cmd"] or 0 for r in rows), 0.0)
            main_cmd = float(main.get("usage_cmd") or 0)
            main_water = float(main.get("reclaimed_cmd") or 0)
            years = {}
            for site in data["sites"]:
                if site["park_id"] != park:
                    continue
                year = years.setdefault(site["ad_year"], dict(
                    roc_year=site["roc_year"], ad_year=site["ad_year"], months=set(),
                    total_avg_cmd=0.0, main_avg_cmd=0.0))
                year["months"].update(site["months"])
                year["total_avg_cmd"] += site["site_avg"]
                if site["is_main_site"]:
                    year["main_avg_cmd"] += site["site_avg"]
            for year in years.values():
                year["months"] = len(year["months"])
            parks[park] = dict(
                latest_total_cmd=total, latest_main_cmd=main_cmd, main_site_name=main.get("sub_park_name"),
                latest_reclaimed_cmd=reclaimed, latest_reclaimed_pct=pct(reclaimed, total),
                main_reclaimed_cmd=main_water, main_reclaimed_pct=pct(main_water, main_cmd),
                reclaimed_note=next((r["reclaimed_note"] for r in rows if r["reclaimed_note"]), None),
                sub_parks=[{k: r[k] for k in ("sub_park_name", "is_main_site", "usage_cmd", "reclaimed_cmd")}
                           for r in rows], yearly_avg=list(years.values()))
        first = current[0]
        total = sum(p["latest_total_cmd"] for p in parks.values())
        reclaimed = sum(p["latest_reclaimed_cmd"] for p in parks.values())
        return dict(source_url=first["source_url"], release_date=first["release_date"],
                    latest_period=first["period_month"], latest_roc_label=f"{first['roc_year']}年{first['month']}月",
                    total_cmd=total, total_main_cmd=sum(p["latest_main_cmd"] for p in parks.values()),
                    total_reclaimed_cmd=reclaimed, total_reclaimed_pct=pct(reclaimed, total), by_park=parks)
    except Exception:
        return {}


def query_model_registry() -> dict[str, list[dict[str, Any]]]:
    """唯讀 risk.model_registry；依 park_id 分組、horizon ASC。失敗靜默回空字典。"""
    sql = """
    SELECT json_build_object(
      'rows', COALESCE((SELECT json_agg(t) FROM (
        SELECT park_id, horizon, model_version, role, last_trained_at, train_data_latest,
               inference_data_latest, val_rmse, val_mae, qc_passed, promoted_reason, artifact_path
        FROM risk.model_registry
        ORDER BY park_id ASC, horizon ASC
      ) t), '[]'::json)
    );
    """
    data = _psql_json_obj(sql, timeout=25)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in data.get("rows") or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("park_id") or "").strip()
        if not pid:
            continue
        grouped.setdefault(pid, []).append(row)
    for pid in grouped:
        grouped[pid].sort(key=lambda r: (r.get("horizon") if r.get("horizon") is not None else 999))
    return grouped


_MX_COLS = (
    "score_date, park_id, horizon, prob_scarcity_pct, likelihood_level, impact_level, "
    "risk_score, alert_light, evidence_quote, source_url, source_published_at, "
    "bulletin_id, scorer_model, prob_model_version"
)


def query_matrix_5x5() -> dict[str, Any]:
    """唯讀 risk.matrix_5x5_daily。

    回傳 {"latest_by_park": {park_id: {...}}, "history_by_park": {park_id: [ ... ]}}：
      - latest_by_park：每園區 horizon=14 最新一筆，並附 h7 摘要欄位
      - history_by_park：每園區近 6 筆歷史 5×5 事件
    """
    sql = f"""
    SELECT json_build_object(
      'latest14', COALESCE((SELECT json_agg(t) FROM (
          SELECT DISTINCT ON (park_id) {_MX_COLS}
          FROM risk.matrix_5x5_daily WHERE horizon = 14
          ORDER BY park_id, score_date DESC, computed_at DESC) t), '[]'::json),
      'latest7', COALESCE((SELECT json_agg(t) FROM (
          SELECT DISTINCT ON (park_id) {_MX_COLS}
          FROM risk.matrix_5x5_daily WHERE horizon = 7
          ORDER BY park_id, score_date DESC, computed_at DESC) t), '[]'::json),
      'history', COALESCE((SELECT json_agg(t) FROM (
          SELECT * FROM (
            SELECT h.*, ROW_NUMBER() OVER (
                     PARTITION BY h.park_id ORDER BY h.score_date DESC, h.horizon DESC) AS rn
            FROM (
              SELECT DISTINCT ON (park_id, score_date) {_MX_COLS}
              FROM risk.matrix_5x5_daily
              ORDER BY park_id, score_date DESC, horizon DESC
            ) h
          ) z WHERE z.rn <= 6) t), '[]'::json)
    );
    """
    data = _psql_json_obj(sql, timeout=30)
    latest_by_park: dict[str, dict[str, Any]] = {}
    for row in data.get("latest14") or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("park_id") or "").strip()
        if not pid:
            continue
        rec = dict(row)
        rec["h7"] = None
        latest_by_park[pid] = rec
    for row in data.get("latest7") or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("park_id") or "").strip()
        target = latest_by_park.get(pid)
        if target is not None:
            target["h7"] = {k: row.get(k) for k in (
                "score_date", "horizon", "prob_scarcity_pct", "likelihood_level", "impact_level",
                "risk_score", "alert_light", "evidence_quote", "source_url", "source_published_at",
                "bulletin_id", "scorer_model", "prob_model_version")}
    history_by_park: dict[str, list[dict[str, Any]]] = {}
    for row in data.get("history") or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("park_id") or "").strip()
        if not pid:
            continue
        rec = dict(row)
        rec.pop("rn", None)
        history_by_park.setdefault(pid, []).append(rec)
    return {"latest_by_park": latest_by_park, "history_by_park": history_by_park}


_NEWS_IMPACT_COLS = ("impact_level", "impact_light", "impact_source", "impact_rationale")


def _news_bulletin_impact_columns() -> list[str]:
    """檢查 automation.news_bulletins 是否已建立 impact_* 欄位。

    批次 3B：impact_level / impact_light / impact_source / impact_rationale
    可能尚未於資料庫建立；此時回傳空清單，查詢會自動略過該欄位（不中斷）。
    """
    sql = """
    SELECT json_build_object('cols', COALESCE((
      SELECT json_agg(c.column_name ORDER BY c.column_name)
      FROM information_schema.columns c
      WHERE c.table_schema = 'automation' AND c.table_name = 'news_bulletins'
        AND c.column_name IN ('impact_level', 'impact_light', 'impact_source', 'impact_rationale')
    ), '[]'::json));
    """
    data = _psql_json_obj(sql, timeout=10)
    cols = data.get("cols") or []
    return [str(c) for c in cols if isinstance(c, str) and c in _NEWS_IMPACT_COLS]


def query_recent_bulletins() -> dict[str, Any]:
    """唯讀 automation.news_bulletins：每園區最新 8 筆 + 全國氣象署長期展望最新 5 筆。

    批次 3B：若 DB 已建立 impact_level / impact_light / impact_source /
    impact_rationale 欄位，一併帶入離線快照；欄位不存在時自動略過。
    """
    impact_cols = _news_bulletin_impact_columns()
    imp_select = (", " + ", ".join(impact_cols)) if impact_cols else ""
    b_imp = (", " + ", ".join("b." + c for c in impact_cols)) if impact_cols else ""
    cols = ("id, park_id, source_type, source_name, published_date, published_at, "
            "title, content, url, is_provisional" + imp_select)
    sql = f"""
    SELECT json_build_object(
      'by_park', COALESCE((SELECT json_agg(t) FROM (
          SELECT * FROM (
            SELECT b.id, b.park_id, b.source_type, b.source_name, b.published_date, b.published_at,
                   b.title, b.content, b.url, b.is_provisional{b_imp},
                   ROW_NUMBER() OVER (PARTITION BY b.park_id
                     ORDER BY b.published_at DESC NULLS LAST, b.published_date DESC, b.id DESC) AS rn
            FROM automation.news_bulletins b
            WHERE b.park_id IN ('hsinchu', 'central', 'southern')
              AND b.source_type IN ('park_news', 'wra_bulletin', 'wra_drought_warning')
              /* 批次 3B：排除測試用新聞（標題含「(測試)」／「（測試）」） */
              AND b.title NOT LIKE '%(測試)%' AND b.title NOT LIKE '%（測試）%'
              /* 批次 2B：排除與水情無關的一般性新聞噪音；水旱預警與水利署通報一律保留 */
              AND (
                b.source_type IN ('wra_drought_warning', 'wra_bulletin')
                OR (b.title || ' ' || COALESCE(b.content, '')) !~
                   '(防減災系統|盤點用地|NCDR 天氣與氣候監測|天氣與氣候監測 - NCDR)'
              )
          ) z WHERE z.rn <= 8) t), '[]'::json),
      'national', COALESCE((SELECT json_agg(t) FROM (
          SELECT {cols}
          FROM automation.news_bulletins
          WHERE park_id = 'national' AND source_type = 'cwa_outlook'
            AND title NOT LIKE '%(測試)%' AND title NOT LIKE '%（測試）%'
          ORDER BY published_at DESC NULLS LAST, id DESC LIMIT 5) t), '[]'::json)
    );
    """
    data = _psql_json_obj(sql, timeout=30)
    by_park: dict[str, list[dict[str, Any]]] = {"hsinchu": [], "central": [], "southern": []}
    for row in data.get("by_park") or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("park_id") or "").strip()
        if not pid:
            continue
        rec = dict(row)
        rec.pop("rn", None)
        for c in _NEWS_IMPACT_COLS:
            rec.setdefault(c, None)
        by_park.setdefault(pid, []).append(rec)
    out: dict[str, Any] = dict(by_park)
    national: list[dict[str, Any]] = []
    for row in data.get("national") or []:
        if not isinstance(row, dict):
            continue
        rec = dict(row)
        for c in _NEWS_IMPACT_COLS:
            rec.setdefault(c, None)
        national.append(rec)
    out["national_outlook"] = national
    return out


def load_m2_audit_meta() -> dict[str, Any]:
    """唯讀載入 M2 稽核產物（QC 6 閘門摘要 + Kappa 三方驗證 + 人工黃金標註檔存在性）。"""
    meta: dict[str, Any] = {
        "qc_summary": None,
        "qc_totals": None,
        "qc_reservoirs": [],
        "kappa_report": None,
        "human_gold_file": None,
        "human_gold_available": False,
        "source_paths": {},
    }
    qc_path = REPO_ROOT / "data" / "automation" / "qc_m2" / "qc_summary_8reservoirs.json"
    if qc_path.exists():
        try:
            qc = read_json(qc_path)
            rows: list[dict[str, Any]] = []
            for r in qc.get("reservoirs") or []:
                g6 = r.get("gate6_time_replay") or {}
                rows.append({
                    "reservoir_id": r.get("reservoir_id"),
                    "reservoir_name": r.get("reservoir_name"),
                    "park_id": r.get("park_id"),
                    "gate1_physical_failures": r.get("gate1_physical_failures"),
                    "gate2_obs_date_mismatch": r.get("gate2_obs_date_mismatch"),
                    "gate3_single_day_jumps": r.get("gate3_single_day_jumps"),
                    "gate4_cqd_discrepancies": r.get("gate4_cqd_discrepancies"),
                    "quarantine_records": r.get("quarantine_records"),
                    "gate6_all_bit_exact": bool(g6.get("all_bit_exact")),
                })
            meta["qc_reservoirs"] = rows
            meta["qc_totals"] = qc.get("totals") or None
            meta["qc_summary"] = {
                "generated_at": qc.get("generated_at"),
                "totals": qc.get("totals") or None,
                "reservoirs": rows,
            }
            meta["source_paths"]["qc_summary"] = "data/automation/qc_m2/qc_summary_8reservoirs.json"
        except Exception:
            pass
    kappa_path = REPO_ROOT / "data" / "automation" / "scoring_m2" / "kappa_report_30.json"
    if kappa_path.exists():
        try:
            k = read_json(kappa_path)
            meta["kappa_report"] = {
                "rater_a": k.get("rater_a"),
                "rater_b": k.get("rater_b"),
                "n_compared": k.get("n_compared"),
                "exact_agreement_rate": k.get("exact_agreement_rate"),
                "kappa_unweighted": k.get("kappa_unweighted"),
                "kappa_linear_weighted": k.get("kappa_linear_weighted"),
                "kappa_quadratic_weighted": k.get("kappa_quadratic_weighted"),
                "n_disagreements": k.get("n_disagreements"),
            }
            meta["source_paths"]["kappa_report"] = "data/automation/scoring_m2/kappa_report_30.json"
        except Exception:
            pass
    gold = REPO_ROOT / "data" / "automation" / "human_gold_25.csv"
    if gold.exists():
        meta["human_gold_file"] = "data/automation/human_gold_25.csv"
        meta["human_gold_available"] = True
        meta["source_paths"]["human_gold"] = "data/automation/human_gold_25.csv"
    return meta


# ----------------------------------------------------------------------------- #
# ML 模型中繼 metadata（唯讀）
# ----------------------------------------------------------------------------- #
def _utc_to_taipei_str(s: str | None) -> str | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return None


def build_model_meta() -> dict[str, Any]:
    meta: dict[str, Any] = {
        "frozen_model_name": "recovery_lstm_v2（凍結基準）",
        "last_trained_at": "2026-09-20",
        "train_data_end": "2022-12-31",
        "val_period": "2023",
        "test_period": "2024–2025",
        "live_reservoir_latest": None,
        "live_weather_latest": None,
        "retrain_policy": "每晚抓新資料 → 過 6 道品質閘門 → 重訓 Challenger → 驗證集不退步才接班為 Champion（待 M2 排程啟用）",
        "champion_status": "穩定服役中（v2 凍結基準）",
    }
    cfg_path = REPO_ROOT / "data" / "research" / "recovery_lstm_v2" / "config.json"
    if cfg_path.exists():
        try:
            cfg = read_json(cfg_path)
            fixed = cfg.get("fixed_config") or {}
            splits = fixed.get("splits") or {}
            if isinstance(splits.get("train"), list) and splits["train"]:
                meta["train_data_end"] = str(splits["train"][-1])
            if isinstance(splits.get("val"), list) and splits["val"]:
                meta["val_period"] = str(splits["val"][-1])[:4]
            if isinstance(splits.get("test"), list) and len(splits["test"]) >= 2:
                meta["test_period"] = f"{str(splits['test'][0])[:4]}–{str(splits['test'][-1])[:4]}"
            ts = _utc_to_taipei_str(cfg.get("generated_at_utc"))
            if ts:
                meta["last_trained_at"] = f"{ts}（台北時間）"
        except Exception:
            pass
    st_path = OUT_DIR / "status_summary.json"
    if st_path.exists():
        try:
            st = read_json(st_path)
            db = st.get("db") or {}
            auto = db.get("automation") or {}
            meta["live_reservoir_latest"] = auto.get("bao2_daily_latest_date") or db.get("reservoir_daily_max")
            meta["live_weather_latest"] = auto.get("weather_daily_max") or db.get("weather_max")
        except Exception:
            pass
    return meta


# ----------------------------------------------------------------------------- #
# v3 研究產物 bundle（唯讀；任一檔案缺失或損毀皆靜默略過該區塊）
# ----------------------------------------------------------------------------- #
def _slim_map(src: Any, keep: tuple[str, ...]) -> dict[str, Any]:
    """僅挑出指定欄位（值非 dict 者原樣保留）。"""
    if not isinstance(src, dict):
        return {}
    return {k: src[k] for k in keep if k in src}


def load_v3_bundle() -> dict[str, Any]:
    """唯讀載入 v3_20261227 研究產物並嵌入 payload["v3_bundle"]。

    來源：
      - data/research/v3_20261227/v3_summary.json
      - data/research/v3_20261227/models/backtest_2021/{park}.csv
      - data/automation/wra_backfill_20261227/repair_audit_report.json
      - data/research/v3_20261227/snapshot/codis_39_stratified_audit.json

    任一檔案不存在或解析失敗 → 靜默略過該區塊；全部失敗時回傳 {}。
    """
    bundle: dict[str, Any] = {}
    v3_dir = REPO_ROOT / "data" / "research" / "v3_20261227"

    # ---- v3_summary.json：實驗摘要（只留指定區塊） ----
    summary_p = v3_dir / "v3_summary.json"
    if summary_p.exists():
        try:
            s = read_json(summary_p)
            exp1 = s.get("experiment1_retrain") or {}
            exp3 = s.get("experiment3_probability") or {}
            bundle["experiment1_retrain"] = {"parks": exp1.get("parks") or {}}
            bundle["experiment2_ablations"] = s.get("experiment2_ablations") or {}
            bundle["experiment3_probability"] = {
                "calibration": exp3.get("calibration") or {},
                "latest_forecast": exp3.get("latest_forecast") or {},
            }
            bundle["v2_reference"] = s.get("v2_reference") or {}
        except Exception:
            pass

    # ---- models/backtest_2021/{park}.csv：2021 大旱逐日回測（304 天） ----
    backtest: dict[str, Any] = {}
    for park in ("hsinchu", "central", "southern"):
        csv_p = v3_dir / "models" / "backtest_2021" / f"{park}.csv"
        if not csv_p.exists():
            continue
        try:
            rows: list[dict[str, Any]] = []
            with csv_p.open("r", encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    rows.append({str(k): v for k, v in row.items()})
            if rows:
                backtest[park] = {"days": len(rows), "rows": rows}
        except Exception:
            continue
    if backtest:
        bundle["backtest_2021"] = backtest

    # ---- WRA 補值稽核報告：只取 totals_by_reason 與精簡 quarantine_repair_stats ----
    audit_p = REPO_ROOT / "data" / "automation" / "wra_backfill_20261227" / "repair_audit_report.json"
    if audit_p.exists():
        try:
            a = read_json(audit_p)
            slim_q = _slim_map(
                a.get("quarantine_repair_stats"),
                (
                    "quarantine_list_rows", "quarantine_list_unique_dates",
                    "cqd_discrepancy_rows", "cqd_discrepancy_unique_dates",
                    "official_returned_qc_ok", "official_missing_or_zero",
                    "official_anomalous_negative_or_over100", "official_not_returned",
                    "diff_vs_old_db_gt_2pp", "diff_vs_old_db_le_2pp",
                    "cqd_within_2pp_rate_before_repair_pct",
                    "cqd_within_2pp_rate_after_repair_pct",
                ),
            )
            bundle["repair_audit"] = {
                "totals_by_reason": a.get("totals_by_reason") or {},
                "quarantine_repair_stats": slim_q,
            }
        except Exception:
            pass

    # ---- CODiS 分層稽核：只取 station_count 與高山負溫驗證 ----
    codis_p = v3_dir / "snapshot" / "codis_39_stratified_audit.json"
    if codis_p.exists():
        try:
            c = read_json(codis_p)
            bundle["codis_audit"] = {
                "station_count": c.get("station_count"),
                "alpine_negative_temperature_validation": c.get("alpine_negative_temperature_validation") or {},
            }
        except Exception:
            pass

    return bundle


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>臺灣三大科學園區水資源風險監控儀表板</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2016%2016%22%3E%3Cpath%20fill%3D%22%230369a1%22%20d%3D%22M8%200Q2%207%202%2010a6%206%200%200%200%2012%200Q14%207%208%200%22%2F%3E%3Cpath%20fill%3D%22%2314b8a6%22%20stroke%3D%22white%22%20d%3D%22M3%2010Q5%208%208%2010t5%200a5%205%200%200%201-10%200Z%22%2F%3E%3C%2Fsvg%3E" />
<style id="leaflet-css">__LEAFLET_CSS__</style>
<script id="leaflet-js">__LEAFLET_JS__</script>
<style>
  :root {
    --bg: #f4f6f9;
    --panel: #ffffff;
    --ink: #161b22;
    --muted: #5b6573;
    --line: #dde2ea;
    --accent: #8b1e2d; /* 政大酒紅 */
    --blue: #1d5b9b;
    --green: #1b7a4f;
    --amber: #b4690e;
    --red: #b42318;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; overflow: hidden; overscroll-behavior: none; margin: 0; font-family: "Noto Sans TC", "Microsoft JhengHei", system-ui, sans-serif; color: var(--ink); background: var(--bg); }
  .app { display: grid; grid-template-rows: 60px 1fr; height: 100vh; height: 100dvh; height: var(--app-h, 100dvh); overflow: hidden; }
  header {
    background: var(--panel);
    border-bottom: 2px solid var(--accent);
    padding: 0 20px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand { display: flex; flex-direction: column; }
  .brand small { font-size: 11px; color: var(--accent); font-weight: 700; letter-spacing: .06em; }
  .brand h1 { margin: 0; font-size: 17px; font-weight: 700; }
  .nav-pills { display: flex; gap: 6px; flex-wrap: wrap; }
  .nav-pill {
    border: 1px solid var(--line);
    background: #fff;
    color: var(--ink);
    padding: 6px 12px;
    border-radius: 999px;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
    transition: all .15s;
  }
  .nav-pill:hover { border-color: var(--accent); color: var(--accent); }
  .nav-pill.active { background: var(--accent); border-color: var(--accent); color: #fff; }
  .workspace {
    display: grid;
    grid-template-columns: 1fr 520px;
    height: 100%;
    min-height: 0;
    position: relative;
    transition: grid-template-columns .2s ease;
  }
  @media (max-width: 1360px) and (min-width: 961px) {
    .workspace { grid-template-columns: 1fr 460px; }
  }
  @media (max-width: 960px) {
    .workspace { grid-template-columns: 1fr; grid-template-rows: 52vh 1fr; }
    .aside-toggle-btn { display: none !important; }
  }
  .workspace.aside-collapsed { grid-template-columns: 1fr 0px; }
  .workspace.aside-collapsed aside { padding: 0; border-left: none; overflow: hidden; }
  #map { width: 100%; height: 100%; background: #dbeafe; position: relative; }
  aside {
    background: var(--panel);
    border-left: 1px solid var(--line);
    overflow-y: auto;
    padding: 16px 18px 28px;
    font-size: 13.5px;
    line-height: 1.55;
  }
  .aside-toggle-btn {
    position: absolute; top: 12px; right: 520px; z-index: 550;
    display: inline-flex; align-items: center; gap: 4px;
    border: 1px solid var(--line); background: rgba(255,255,255,.96);
    color: var(--accent); font-family: inherit; font-size: 12px; font-weight: 700;
    padding: 5px 11px; border-radius: 999px; cursor: pointer;
    box-shadow: 0 3px 10px rgba(16,24,40,.12);
    transition: right .2s ease, background .15s, border-color .15s;
  }
  .aside-toggle-btn:hover { border-color: var(--accent); background: #fdf6f7; }
  .workspace.aside-collapsed .aside-toggle-btn { right: 12px; }
  @media (max-width: 1360px) and (min-width: 961px) {
    .aside-toggle-btn { right: 460px; }
    .workspace.aside-collapsed .aside-toggle-btn { right: 12px; }
  }
  .section { margin-bottom: 16px; padding-bottom: 14px; border-bottom: 1px solid var(--line); }
  .section:last-child { border-bottom: none; }
  .section h2 { margin: 0 0 8px; font-size: 15.5px; font-weight: 700; color: var(--ink); display: flex; justify-content: space-between; align-items: center; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
  .b-ok { background: #e6f4ed; color: var(--green); }
  .b-warn { background: #fef3e2; color: var(--amber); }
  .b-danger { background: #fdecec; color: var(--red); }
  .b-blue { background: #e8f0fa; color: var(--blue); }
  .b-accent { background: #f9eef0; color: var(--accent); }
  .b-connected { background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; }
  .res-card {
    border: 1px solid var(--line);
    border-left: 4px solid var(--blue);
    border-radius: 6px;
    padding: 9px 11px;
    margin-bottom: 8px;
    background: #fcfcfd;
    font-size: 13px;
  }
  .res-top { display: flex; justify-content: space-between; align-items: baseline; }
  .res-pct { font-size: 19px; font-weight: 800; font-variant-numeric: tabular-nums; }
  .bar-bg { height: 7px; border-radius: 4px; background: #e5e7eb; margin: 5px 0; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 4px; }
  .meta-line { font-size: 12px; color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 4px; }
  th, td { padding: 5px 4px; border-bottom: 1px solid #eef0f4; text-align: left; }
  th { background: #f4f6f9; font-weight: 700; }
  .note { font-size: 12.5px; color: var(--muted); line-height: 1.55; }
  .offline-note { display: none; padding: 12px; background: #fef3e2; color: var(--amber); font-size: 12.5px; }

  /* ---------- 5×5 風險矩陣 ---------- */
  .mx-title { font-size: 11px; font-weight: 800; color: var(--muted); letter-spacing: .04em; margin: 8px 0 2px; }
  .matrix-grid {
    display: grid;
    grid-template-columns: 28px repeat(5, 1fr);
    gap: 3px;
    font-size: 11px;
    margin-top: 4px;
  }
  .mx-cell {
    position: relative;
    height: 42px;
    border-radius: 4px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    /* 批次 3B：未命中格為淡色調背景 → 深色墨水（#1f2937），確保 1–25 每格數字都清晰高對比 */
    color: #1f2937;
    background: #e5e7eb;
    background: color-mix(in srgb, var(--risk-color) 22%, white);
    transition: transform .18s ease;
    overflow: hidden;
  }
  /* 有徽章時：分數穩定錨定左下角，徽章固定右上角，兩者 bounding rect 絕不重疊 */
  .mx-cell.has-tags { align-items: flex-end; justify-content: flex-start; padding: 0 0 3px 6px; }
  .mx-cell:not(.hit):hover { box-shadow: inset 0 0 0 2px var(--risk-color); }
  .mx-hdr { background: transparent; color: var(--muted); font-weight: 700; height: 22px; display: flex; align-items: center; justify-content: center; }
  .mx-cell.hit {
    background: var(--risk-color);
    color: var(--hit-ink);
    transform: scale(1.12);
    z-index: 3;
    border: 2px solid var(--risk-color);
    animation: pulseRing 2.6s ease-out infinite;
  }
  .mx-cell.hit::after {                      /* 白色內框 */
    content: '';
    position: absolute;
    inset: 2px;
    border: 2px solid #ffffff;
    border-radius: 3px;
    pointer-events: none;
  }
  @keyframes pulseRing {
    0%   { box-shadow: 0 0 0 0 rgba(255,255,255,0.85), 0 0 0 0 rgba(17,24,39,0.45); }
    70%  { box-shadow: 0 0 0 6px rgba(255,255,255,0.00), 0 0 0 14px rgba(17,24,39,0.00); }
    100% { box-shadow: 0 0 0 0 rgba(255,255,255,0.00), 0 0 0 0 rgba(17,24,39,0.00); }
  }
  .mx-score { position: relative; z-index: 1; font-variant-numeric: tabular-nums; }
  .mx-tags { position: absolute; top: 2px; right: 2px; display: flex; gap: 1px; z-index: 2; }
  .mx-tags b {
    width: 13px; height: 13px; border-radius: 50%;
    background: #ffffff; color: #111827;
    font-size: 8.5px; font-weight: 800; line-height: 1;
    display: inline-flex; align-items: center; justify-content: center;
    border: 1px solid #111827;
  }

  /* ---------- 浮動圖層開關 ---------- */
  .layer-fab-wrap { position: absolute; top: 82px; left: 10px; z-index: 800; }
  /* Leaflet 縮放／圖層控制永遠低於開啟中的側邊欄 */
  .leaflet-top, .leaflet-bottom { z-index: 750; }
  .layer-fab {
    width: 34px; height: 34px; padding: 0;
    border: 1px solid var(--line);
    background: rgba(255,255,255,0.96);
    color: var(--ink);
    border-radius: 6px;
    box-shadow: 0 2px 8px rgba(16,24,40,0.18);
    display: flex; align-items: center; justify-content: center;
    cursor: pointer;
    transition: background .15s, color .15s, border-color .15s, box-shadow .15s;
  }
  .layer-fab:hover { border-color: var(--accent); color: var(--accent); box-shadow: 0 3px 12px rgba(16,24,40,0.24); }
  .layer-fab.open { background: var(--accent); border-color: var(--accent); color: #fff; }
  .home-fab { position: absolute; top: 40px; left: 0; }
  .layer-popover {
    position: absolute;
    top: 80px; left: 0;
    width: 288px;
    background: rgba(255,255,255,0.98);
    border: 1px solid var(--line);
    border-radius: 8px;
    box-shadow: 0 10px 28px rgba(16,24,40,0.20);
    padding: 10px 12px 11px;
    display: none;
  }
  .layer-popover.open { display: block; }
  .layer-pop-title {
    font-size: 11.5px; font-weight: 800; color: var(--accent);
    letter-spacing: .05em; margin-bottom: 7px;
    padding-bottom: 5px; border-bottom: 1px solid var(--line);
  }
  .layer-toggles label { display: flex; align-items: center; gap: 6px; font-size: 12px; margin-bottom: 5px; cursor: pointer; line-height: 1.35; }
  .legend-dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }

  /* ---------- 結果卡 / 燈號 ---------- */
  .risk-card { border: 1px solid var(--line); border-top: 3px solid var(--edge, #1d5b9b); border-radius: 8px; padding: 11px 13px 12px; background: #fff; }
  .risk-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .risk-title { font-size: 13px; font-weight: 800; }
  .risk-score-row { display: flex; align-items: flex-end; justify-content: space-between; gap: 10px; margin-top: 7px; }
  .risk-score { font-size: 32px; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; color: var(--edge, #1d5b9b); }
  .risk-unit { font-size: 13px; font-weight: 700; color: var(--muted); margin-left: 3px; }
  .risk-axes { font-size: 12px; font-weight: 700; text-align: right; line-height: 1.65; }
  .axis-k { display: inline-block; min-width: 17px; text-align: center; background: var(--ink); color: #fff; border-radius: 4px; font-size: 10.5px; font-weight: 800; margin-right: 4px; }
  .axis-lbl { color: var(--muted); font-weight: 600; font-size: 11px; }
  .light-badge { display: inline-flex; align-items: center; gap: 4px; padding: 3px 10px; border-radius: 999px; font-size: 11.5px; font-weight: 800; letter-spacing: .04em; }
  /* 水利署五級燈號配色（對齊 THESIS_SPEC.md 與 score_matrix_5x5.py::score_to_light） */
  .light-blue { background: #e8f0fa; color: #1d5b9b; }   /* 1–4 藍燈 */
  .light-green { background: #e6f4ed; color: #1b7a4f; }  /* 5–9 綠燈 */
  .light-yellow { background: #fef6e0; color: #ca8a04; } /* 10–14 黃燈 */
  .light-orange { background: #fdeee0; color: #ea580c; } /* 15–19 橘燈 */
  .light-red { background: #fdecec; color: #b42318; }    /* 20–25 紅燈 */
  .risk-note { font-size: 12.5px; color: var(--muted); line-height: 1.55; margin-top: 8px; padding-top: 7px; border-top: 1px dashed var(--line); }

  /* ---------- 園區摘要卡 ---------- */
  .park-cards { display: grid; gap: 8px; }
  .park-card { border: 1px solid var(--line); border-left: 4px solid var(--blue); border-radius: 8px; padding: 10px 12px; background: #fcfcfd; cursor: pointer; transition: transform .15s, box-shadow .15s; }
  .park-card:hover { transform: translateY(-1px); box-shadow: 0 6px 16px rgba(16,24,40,0.10); }
  .park-card-top { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
  .park-card-name { font-size: 13px; font-weight: 800; }
  .park-card-sub { font-size: 11px; color: var(--muted); margin-top: 3px; line-height: 1.45; }

  /* ---------- 分頁 ---------- */
  .back-btn { border: 1px solid var(--line); background: #fff; color: var(--accent); font-weight: 700; font-size: 12.5px; padding: 7px 13px; border-radius: 999px; cursor: pointer; transition: all .15s; }
  .back-btn:hover { border-color: var(--accent); background: #fdf6f7; }
  .tabs { display: flex; gap: 6px; margin: 2px 0 10px; }
  .tab-btn { flex: 1; border: 1px solid var(--line); background: #fff; color: var(--ink); padding: 8px 6px; border-radius: 8px; font-size: 12px; font-weight: 700; cursor: pointer; transition: all .15s; }
  .tab-btn:hover { border-color: var(--accent); color: var(--accent); }
  .tab-btn.active { background: var(--ink); border-color: var(--ink); color: #fff; }
  .kv-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
  .kv { border: 1px solid var(--line); border-radius: 8px; padding: 8px 10px; background: #fcfcfd; }
  .kv-wide { grid-column: 1 / -1; }
  .kv-k { display: block; font-size: 11.5px; font-weight: 700; color: var(--muted); letter-spacing: .04em; margin-bottom: 3px; }
  .kv-v { display: block; font-size: 14px; font-weight: 700; line-height: 1.55; }
  .kv-sub { font-weight: 600; color: var(--muted); font-size: 12px; }
  .sub-card { border: 1px solid var(--line); border-radius: 8px; padding: 9px 11px; margin-top: 8px; background: #fff; }
  .sub-title { font-size: 13.5px; font-weight: 800; color: var(--accent); letter-spacing: .03em; margin-bottom: 5px; overflow-wrap: anywhere; word-break: break-word; }
  .warn-item { display: flex; gap: 6px; align-items: flex-start; padding: 6px 0; border-bottom: 1px dashed #eef0f4; font-size: 11.5px; }
  .warn-date { font-variant-numeric: tabular-nums; font-weight: 700; white-space: nowrap; }
  .warn-title { color: var(--muted); line-height: 1.45; }
  .empty-note { font-size: 11.5px; color: var(--muted); padding: 6px 0; }

  /* ---------- 園區官方日用水量（國科會 G-1 用水量表） ---------- */
  .water-usage-card { border-left: 3px solid var(--accent); }
  .water-card-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
  .water-card-title { margin-bottom: 0; flex: 1 1 auto; min-width: 0; }
  .water-tbl-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  .water-tbl { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 0; }
  .water-tbl th { background: #f4f6f9; font-size: 11px; color: var(--muted); font-weight: 700; text-align: left; white-space: nowrap; padding: 4px 8px 4px 0; border-bottom: 1px solid var(--line); }
  .water-tbl th.num { text-align: right; padding-right: 0; }
  .water-tbl td { padding: 5px 8px 5px 0; border-bottom: 1px dashed #eef0f4; white-space: nowrap; }
  .water-tbl td.num { text-align: right; font-variant-numeric: tabular-nums; padding-right: 0; }
  .water-tbl tr.water-total td { font-weight: 800; border-bottom: 0; border-top: 1px solid var(--line); }
  .water-reclaim-line { font-size: 12.5px; font-weight: 700; margin-top: 9px; line-height: 1.6; }
  .water-reclaim-note { font-size: 11px; color: var(--muted); margin-top: 3px; line-height: 1.55; overflow-wrap: anywhere; }
  .water-trend-line { font-size: 12px; color: var(--muted); margin-top: 7px; line-height: 1.75; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .water-src-line { font-size: 11px; color: var(--muted); margin-top: 7px; padding-top: 5px; border-top: 1px dashed var(--line); line-height: 1.7; overflow-wrap: anywhere; }
  .water-src-line a { color: var(--accent); font-weight: 700; }

  /* ---------- 純離線互動 SVG 時序圖（v3，零外部依賴） ---------- */
  .chart-mode-row { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 7px; }
  .chart-mode-btn {
    font-family: inherit; font-size: 11px; font-weight: 700; line-height: 1.5;
    padding: 3px 10px; cursor: pointer; border-radius: 6px;
    border: 1px solid var(--line); background: #fff; color: var(--muted);
  }
  .chart-mode-btn:hover { border-color: var(--accent); color: var(--accent); }
  .chart-mode-btn.active { border-color: var(--accent); background: #f9eef0; color: var(--accent); }
  .chart-host { width: 100%; }
  .chart-host svg { display: block; width: 100%; height: auto; }
  .chart-legend { display: flex; gap: 13px; flex-wrap: wrap; font-size: 10.5px; color: var(--muted); margin-top: 6px; }
  .chart-legend .lg { display: inline-block; width: 18px; height: 0; border-top-width: 2px; border-top-style: solid; vertical-align: middle; margin-right: 5px; }
  .chart-note { font-size: 10.5px; color: var(--muted); margin-top: 6px; line-height: 1.55; }
  .v3-mini-table { width: 100%; font-size: 11px; }

  /* ---------- 缺水情境模擬器 + 離線匯出 ---------- */
  .badge.b-sim { background: #fff1e6; color: #c2410c; border: 1px solid #fdba74; }
  .sim-badge-wrap { display: flex; align-items: center; gap: 8px; margin: 0 0 8px; }
  .sim-badge-wrap[hidden] { display: none !important; }
  .sim-badge-note { font-size: 10.5px; color: var(--muted); }
  .whatif { margin-top: 10px; border: 1px solid var(--line); border-radius: 8px; background: #fffdfa; }
  #sim-toggle {
    width: 100%; text-align: left; background: transparent; border: 0;
    padding: 9px 11px; font-size: 12.5px; font-weight: 800; color: #c2410c; cursor: pointer;
  }
  #sim-toggle:focus-visible { outline: 2px solid #ea580c; outline-offset: -2px; }
  .whatif-body { padding: 6px 11px 11px; border-top: 1px dashed var(--line); }
  .whatif-body[hidden] { display: none !important; }
  .whatif-presets { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 4px; }
  .sim-preset {
    font-size: 11px; padding: 4px 9px; border: 1px solid #fdba74; border-radius: 999px;
    background: #fff; color: #9a3412; cursor: pointer;
  }
  .sim-preset:hover { background: #fff7ed; }
  .sim-preset.active { background: #ffedd5; border-color: #ea580c; font-weight: 700; }
  .whatif-row { display: flex; align-items: center; gap: 8px; margin-top: 8px; font-size: 11.5px; }
  .whatif-row label { font-weight: 700; color: var(--muted); white-space: nowrap; }
  .whatif-row input[type="range"] { flex: 1; min-width: 120px; }
  .whatif-val { font-variant-numeric: tabular-nums; font-weight: 800; color: #c2410c; min-width: 42px; text-align: right; }
  .sim-impact-group { display: flex; gap: 4px; flex-wrap: wrap; }
  .sim-impact {
    font-size: 11px; padding: 3px 9px; border: 1px solid var(--line); border-radius: 6px;
    background: #fff; color: var(--ink); cursor: pointer; font-weight: 700;
  }
  .sim-impact.active { background: #ea580c; border-color: #ea580c; color: #fff; }
  .whatif-hint { font-size: 10.5px; color: var(--muted); margin: 9px 0 0; line-height: 1.55; }
  .export-row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
  .export-row button {
    font-size: 11.5px; padding: 6px 11px; border: 1px solid var(--line);
    border-radius: 6px; background: #fff; color: var(--ink); cursor: pointer;
  }
  .export-row button:hover { background: #f4f6f9; }
  @keyframes simPulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(234, 88, 12, .55); }
    50% { box-shadow: 0 0 0 8px rgba(234, 88, 12, 0); }
  }
  /* 批次 3B：模擬命中格 = 深色底 + 深色墨水 + 橘色外框（外框是唯一辨識訊號，數字仍須可讀） */
  .mx-cell.sim-cell { outline: 2px solid #ea580c; outline-offset: -2px; animation: simPulse 1.3s ease-in-out infinite; z-index: 4; }

  /* ============================================================
     批次 3A：左側可收合導覽側邊欄 + 後台管理視圖骨架（純 CSS）
     主調：政大酒紅 #8b1e2d；白底炭黑高對比
     ============================================================ */
  .shell {
    display: grid;
    overflow: hidden;
    grid-template-columns: 220px 1fr;
    height: 100%;
    min-height: 0;
    position: relative;
    transition: grid-template-columns .18s ease;
  }
  .shell.sidebar-collapsed { grid-template-columns: 56px 1fr; }
  .shell.sidebar-collapsed .sb-label,
  .shell.sidebar-collapsed .sb-foot-text,
  .shell.sidebar-collapsed .sb-group-title { display: none; }
  .shell.sidebar-collapsed .sb-item { justify-content: center; padding-left: 0; padding-right: 0; }
  .shell.sidebar-collapsed .sb-foot { padding-left: 8px; padding-right: 8px; text-align: center; }
  .shell.sidebar-collapsed .sb-ico { margin: 0; }

  .sidebar {
    background: #1c2128;
    color: #e6edf3;
    display: flex;
    flex-direction: column;
    border-right: 1px solid #2d333b;
    overflow-y: auto;
    z-index: 1200;
    padding: 10px 0 0;
  }
  .sb-toggle {
    width: 34px;
    height: 34px;
    border: 1px solid var(--line);
    border-radius: 6px;
    background: #fff;
    color: var(--ink);
    cursor: pointer;
    font-size: 16px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .sb-toggle:hover { border-color: var(--accent); color: var(--accent); }
  .header-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .header-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
  .status-pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 11.5px;
    font-weight: 700;
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid var(--line);
    background: #f8fafc;
    color: #475569;
    white-space: nowrap;
  }
  .status-pill.online { background: #e6f4ed; color: var(--green); border-color: #bfe3d0; }
  .status-pill.offline { background: #f1f3f6; color: #64748b; border-color: #e2e6ec; }

  .sb-group-title {
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: .1em;
    color: #8b98a5;
    padding: 14px 14px 6px;
  }
  button.sb-item,
  a.sb-item {
    display: flex;
    align-items: center;
    gap: 9px;
    width: 100%;
    text-align: left;
    padding: 9px 14px;
    border: 0;
    border-left: 3px solid transparent;
    background: transparent;
    color: #c9d1d9;
    font-family: inherit;
    font-size: 13px;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;
    transition: background .15s ease, color .15s ease;
  }
  button.sb-item:hover,
  a.sb-item:hover { background: #2d333b; color: #ffffff; }
  button.sb-item.active,
  a.sb-item.active { background: #2d333b; color: #ffffff; border-left-color: #8b1e2d; }
  .sb-ico { font-size: 15px; line-height: 1; flex-shrink: 0; }
  .sb-label { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .sb-foot {
    margin-top: auto;
    padding: 12px 14px;
    border-top: 1px solid #2d333b;
    font-size: 10.5px;
    line-height: 1.6;
    color: #8b98a5;
  }
  .sb-foot-text { word-break: break-word; }

  .sb-backdrop {
    position: absolute;
    inset: 0;
    background: rgba(15, 23, 42, .45);
    display: none;
    z-index: 1150;
  }

  .view-stage { position: relative; height: 100%; min-height: 0; overflow: hidden; }
  .view-pane { height: 100%; min-height: 0; }
  [hidden] { display: none !important; }

  /* ---------- 3D 臺灣水資源指揮中心（iframe 容器 + 深色工具列） ---------- */
  #view-3d {
    display: flex;
    flex-direction: column;
    height: 100%;
    min-height: 0;
    background: #07111f;
  }
  .cc3d-toolbar {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    padding: 8px 14px;
    background: #0b192c;
    border-bottom: 1px solid rgba(56, 189, 248, .25);
    color: #eaf6ff;
    font-size: 13px;
    line-height: 1.45;
  }
  .cc3d-toolbar-title { font-weight: 700; letter-spacing: .2px; white-space: nowrap; }
  .cc3d-toolbar-sub { color: #8fb6cf; font-size: 11.5px; font-weight: 400; }
  .cc3d-toolbar-spacer { flex: 1 1 auto; }
  .cc3d-toolbar-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .cc3d-toolbar .btn-secondary {
    background: rgba(56, 189, 248, .08);
    border-color: rgba(56, 189, 248, .35);
    color: #d9f0ff;
  }
  .cc3d-toolbar .btn-secondary:hover {
    background: rgba(56, 189, 248, .18);
    border-color: rgba(56, 189, 248, .62);
    color: #ffffff;
  }
  .cc3d-frame {
    width: 100%;
    flex: 1 1 auto;
    min-height: 0;
    border: 0;
    background: #07111f;
    display: block;
  }
  .cc3d-offline {
    display: flex;
    align-items: center;
    justify-content: center;
    flex: 1 1 auto;
    min-height: 0;
    padding: 28px 24px;
    text-align: center;
    color: #cfe8f7;
    background: #07111f;
    font-size: 13.5px;
    line-height: 1.8;
  }
  @media (max-width: 720px) {
    .cc3d-toolbar { flex-wrap: nowrap; justify-content: space-between; padding: 5px 10px; gap: 6px; }
    .cc3d-toolbar-title { min-width: 0; font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; }
    .cc3d-toolbar-spacer { display: none; }
    .cc3d-toolbar-actions { width: auto; flex-shrink: 0; flex-wrap: nowrap; }
  }

  .admin-page { height: 100%; overflow-y: auto; padding: 20px 24px 40px; background: var(--bg); }
  .admin-head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin-bottom: 14px;
  }
  .admin-head h2 { margin: 0 0 4px; font-size: 18px; font-weight: 800; }
  .admin-sub { margin: 0; font-size: 12.5px; color: var(--muted); line-height: 1.6; }
  .admin-banner {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    background: #fff7ed;
    border: 1px solid #f6c99a;
    border-left: 4px solid var(--amber);
    border-radius: 8px;
    padding: 12px 14px;
    margin-bottom: 16px;
  }
  .admin-banner strong { font-size: 13px; }
  .admin-banner p { margin: 4px 0 0; font-size: 12px; color: var(--muted); line-height: 1.6; }
  .admin-banner-body { min-width: 0; }
  .admin-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 16px;
    margin-bottom: 16px;
  }
  .admin-card {
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 16px 18px 18px;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .admin-card h3 { margin: 0 0 4px; font-size: 14px; font-weight: 700; }
  .admin-card .note { margin: 0 0 12px; }
  .admin-card-wide { margin-bottom: 16px; }

  /* ---------- 資料健康總覽：紅綠燈面板（批次 3B-2 新增） ---------- */
  .health-summary-bar { margin-bottom: 16px; }
  .health-dual-track { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; margin-bottom:16px; }
  .health-overall { padding:16px; background:#f8fafc; border:1px solid var(--line); border-radius:12px; overflow-wrap:anywhere; }
  .health-track-heading { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-bottom:10px; font-weight:800; }
  .health-track-heading .health-badge { font-size:15px; }
  #health-filter-bar { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
  #health-filter-bar button { padding:7px 12px; border:1px solid #cbd5e1; border-radius:999px; background:white; color:#334155; cursor:pointer; font-weight:700; }
  #health-filter-bar button:hover { border-color:#0369a1; }
  #health-filter-bar button.active { background:#075985; color:white; border-color:#075985; }
  .health-filter-empty { padding:16px; background:#ecfdf5; color:#166534; border-radius:10px; }
  .health-overall-title { font-size: 13px; font-weight: 800; }
  .health-overall-sub { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
  .health-badge {
    display: inline-flex; align-items: center; justify-content: center;
    min-width: 78px; padding: 6px 16px; border-radius: 999px;
    font-size: 13px; font-weight: 800; letter-spacing: .08em;
    border: 1px solid transparent; white-space: nowrap;
  }
  .health-pass { background: #dcfce7; color: #166534; border-color: #16a34a; }
  .health-warn { background: #fef9c3; color: #854d0e; border-color: #ca8a04; }
  .health-fail { background: #fee2e2; color: #991b1b; border-color: #dc2626; }
  .health-skip { background: #f1f5f9; color: #334155; border-color: #64748b; }
  .health-kpis { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-top: 14px; }
  .health-kpi { background: #fff; border: 1px solid var(--line); border-left: 4px solid var(--line); border-radius: 8px; padding: 10px 12px; }
  .health-kpi-pass { border-left-color: #16a34a; }
  .health-kpi-warn { border-left-color: #ca8a04; }
  .health-kpi-fail { border-left-color: #dc2626; }
  .health-kpi-total { border-left-color: #1d5b9b; }
  .health-kpi-skip { border-left-color: #64748b; }
  .health-kpi-label { display: block; font-size: 11.5px; color: var(--muted); }
  .health-kpi-value { display: block; font-size: 22px; font-weight: 800; margin-top: 2px; line-height: 1.2; }
  .health-meta-row { display: flex; flex-wrap: wrap; gap: 8px 24px; margin-top: 14px; padding-top: 10px; border-top: 1px dashed var(--line); }
  .health-meta-label { font-size: 11px; color: var(--muted); margin-right: 6px; }
  .health-meta-value { font-size: 12.5px; font-weight: 700; }
  .health-warn-summary {
    margin-top: 12px; padding: 9px 12px; border-radius: 8px;
    background: #fffbeb; border: 1px solid #fde68a; color: #854d0e;
    font-size: 12.5px; line-height: 1.6;
  }
  .health-warn-summary[hidden] { display: none; }
  .health-skip-note { margin-top: 9px; font-size: 11.5px; color: var(--muted); line-height: 1.55; }
  .health-skip-note[hidden] { display: none; }
  .health-dims-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(228px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .health-dim-card {
    width: 100%; text-align: left; font: inherit; cursor: pointer;
    background: #fff; border: 1px solid var(--line); border-left: 4px solid var(--line);
    border-radius: 10px; padding: 12px 14px; color: inherit;
  }
  .health-dim-card:hover { box-shadow: 0 2px 10px rgba(8, 29, 54, .10); }
  .health-dim-card:focus-visible { outline: 2px solid #1d5b9b; outline-offset: 2px; }
  .health-dim-card.is-pass { border-left-color: #16a34a; }
  .health-dim-card.is-warn { border-left-color: #ca8a04; }
  .health-dim-card.is-fail { border-left-color: #dc2626; }
  .health-dim-card.is-skip { border-left-color: #64748b; }
  .health-dim-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .health-dim-code { font-size: 11px; font-weight: 800; letter-spacing: .08em; color: var(--muted); }
  .health-dim-title { font-size: 13.5px; font-weight: 700; margin: 6px 0 8px; line-height: 1.45; }
  .health-dim-counts { font-size: 12px; color: var(--muted); }
  /* 維度卡片：標題與統計明確分成兩行（避免黏成同一行） */
  .health-dim-card .health-dim-title { display: block; margin: 6px 0 0; }
  .health-dim-card .health-dim-counts { display: block; margin-top: 6px; font-size: 12.5px; color: #475569; }
  .health-details { margin-bottom: 10px; border: 1px solid var(--line); border-radius: 10px; background: #fff; overflow: hidden; }
  .health-details > summary {
    list-style: none; cursor: pointer; padding: 10px 14px; font-size: 13px; font-weight: 700;
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  }
  .health-details > summary::-webkit-details-marker { display: none; }
  .health-details > summary::before { content: "▸"; color: var(--muted); font-size: 11px; }
  .health-details[open] > summary::before { content: "▾"; }
  .health-details-body { padding: 0 14px 12px; }
  .health-details-note { font-size: 11.5px; color: var(--muted); margin: 0 0 8px; }
  .health-table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
  .admin-table.health-table { min-width: 620px; table-layout: fixed; }
  .health-table th, .health-table td { padding: 8px 10px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
  .health-table th { background: #f8fafc; font-weight: 700; color: var(--ink); white-space: nowrap; }
  .admin-table.health-table th { font-size: 12.5px; }
  .admin-table.health-table td { font-size: 13.5px; line-height: 1.5; white-space: normal; overflow-wrap: anywhere; }
  .admin-table.health-table th:nth-child(1) { width: 15%; }
  .admin-table.health-table th:nth-child(2) { width: 23%; }
  .admin-table.health-table th:nth-child(3) { width: 27%; }
  .admin-table.health-table th:nth-child(4) { width: 35%; }
  .health-fix-cell { background: #fffbeb; }
  .health-fix-cell.is-fail { background: #fef2f2; }
  .health-id-cell { font:11.5px monospace; color:#64748b; overflow-wrap:anywhere; }
  .health-origin-pill { display:inline-block; box-sizing:border-box; max-width:100%; margin-top:4px; padding:3px 7px; border-radius:999px; font-size:11px; font-weight:700; }
  .origin-official { background:#e0f2fe; color:#075985; }
  .origin-automation { background:#fee2e2; color:#991b1b; }
  .origin-review { background:#fef3c7; color:#92400e; }
  /* 單位白話說明（pp＝百分點） */
  .health-unit-note { font-size: 12.5px; color: #334155; margin-top: 6px; line-height: 1.6; }
  .health-empty { font-size: 12px; color: var(--muted); padding: 10px 0; }
  @media (max-width: 720px) {
    .health-dual-track { grid-template-columns:minmax(0,1fr); }
    .admin-table.health-table { min-width:0; }
    .admin-table.health-table th, .admin-table.health-table td { white-space:normal; overflow-wrap:anywhere; padding:6px 3px; font-size:12px; }
    .admin-table.health-table th:nth-child(1) { width:25%; }
    .admin-table.health-table th:nth-child(4) { width:25%; }
    .health-origin-pill { padding:3px; border-radius:8px; }
    .health-table .health-status-chip { min-width:0; padding:2px; font-size:10px; }
    .health-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .health-dims-grid { grid-template-columns: minmax(0, 1fr); }
    .health-summary-bar { padding: 14px 13px 16px; }
    .health-meta-row { gap: 6px 14px; }
  }

  /* ---------- 水情與氣象新聞頁面（乾淨報紙風卡片；批次 3 新增） ---------- */
  .news-filter-row { display: flex; flex-wrap: wrap; gap: 12px 20px; align-items: center; }
  .news-filter-group { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .news-filter-group > label { font-size: 12.5px; font-weight: 700; color: var(--muted); }
  .news-pill {
    border: 1px solid var(--line); background: #fff; color: var(--ink);
    border-radius: 999px; padding: 5px 12px; font-size: 12.5px; font-weight: 600;
    font-family: inherit; cursor: pointer;
  }
  .news-pill:hover { border-color: #8b1e2d; color: #8b1e2d; }
  .news-pill.active { background: #8b1e2d; border-color: #8b1e2d; color: #fff; }
  .news-pill:focus-visible { outline: 2px solid #8b1e2d; outline-offset: 1px; }
  #news-source-filter, #news-search-input {
    border: 1px solid var(--line); border-radius: 6px; background: #fff; color: var(--ink);
    padding: 6px 9px; font-size: 12.5px; font-family: inherit; max-width: 100%;
  }
  #news-search-input { min-width: 200px; }
  .news-check { font-size: 12.5px; color: var(--ink); display: inline-flex; align-items: center; gap: 6px; }
  .news-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 12px; }
  .news-card {
    background: #fff; border: 1px solid var(--line); border-top: 3px solid var(--ink);
    border-radius: 4px; padding: 12px 14px 14px; min-width: 0;
  }
  /* 批次 3B：MOEA 五級水情衝擊燈號（I1 藍燈～I5 紅燈）左側色條 */
  .news-card.imp-lvl-5 { border-left: 4px solid #dc2626; }
  .news-card.imp-lvl-4 { border-left: 4px solid #ea580c; }
  .news-card.imp-lvl-3 { border-left: 4px solid #ca8a04; }
  .news-card.imp-lvl-2 { border-left: 4px solid #16a34a; }
  .news-card.imp-lvl-1 { border-left: 4px solid #2563eb; }
  .news-card.imp-lvl-0 { border-left: 4px solid #94a3b8; }
  .news-imp-badge {
    display: inline-flex; align-items: center;
    border-radius: 999px; padding: 2px 9px; font-size: 11.5px; font-weight: 700;
    line-height: 1.6; border: 1px solid transparent; cursor: help; white-space: nowrap;
  }
  .news-imp-badge.imp-5 { background: #fef2f2; color: #991b1b; border-color: #fecaca; }
  .news-imp-badge.imp-4 { background: #fff7ed; color: #9a3412; border-color: #fed7aa; }
  .news-imp-badge.imp-3 { background: #fefce8; color: #854d0e; border-color: #fde68a; }
  .news-imp-badge.imp-2 { background: #f0fdf4; color: #166534; border-color: #bbf7d0; }
  .news-imp-badge.imp-1 { background: #eff6ff; color: #1e40af; border-color: #bfdbfe; }
  .news-imp-badge.imp-0 { background: #f8fafc; color: #475569; border-color: #e2e8f0; }
  .news-src-chip {
    display: inline-flex; align-items: center; border-radius: 999px; padding: 1px 8px;
    font-size: 10.5px; font-weight: 600; background: #f8fafc; color: #64748b;
    border: 1px solid #e2e8f0; white-space: nowrap;
  }
  .news-src-chip.src-wra_official { background: #f0f9ff; color: #075985; border-color: #bae6fd; }
  .news-src-chip.src-minimax_m4 { background: #f5f3ff; color: #5b21b6; border-color: #ddd6fe; }
  .news-src-chip.src-rule_scored { background: #fafaf5; color: #57534e; border-color: #e7e5e4; }
  .news-reprint-line { margin-top: 8px; font-size: 11.5px; color: var(--muted); line-height: 1.7; }
  .news-reprint-line a { color: #8b1e2d; font-weight: 700; text-decoration: none; }
  .news-reprint-line a:hover { text-decoration: underline; }
  .news-pill .pill-count { font-variant-numeric: tabular-nums; opacity: .7; margin-left: 5px; }
  #news-impact-pills { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .news-filter-label { font-size: 12.5px; font-weight: 700; color: var(--muted); }
  #news-sort-select {
    border: 1px solid var(--line); border-radius: 6px; background: #fff; color: var(--ink);
    padding: 6px 9px; font-size: 12.5px; font-family: inherit;
  }
  .news-card-meta { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 8px; }
  .news-card-title { font-size: 14.5px; font-weight: 700; line-height: 1.5; margin-bottom: 6px; }
  .news-card-title a { color: var(--ink); text-decoration: none; }
  .news-card-title a:hover { color: #8b1e2d; text-decoration: underline; }
  .news-card-summary { font-size: 12.5px; color: var(--muted); line-height: 1.65; }
  .news-card-date { font-size: 11.5px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .news-empty {
    padding: 18px; background: #fff; border: 1px dashed var(--line);
    border-radius: 8px; color: var(--muted); font-size: 13px;
  }
  .news-more-wrap { margin-top: 16px; text-align: center; }
  .btn-link-news {
    border: 1px solid var(--line); background: #fff; color: #8b1e2d; border-radius: 999px;
    padding: 1px 9px; font-size: 11px; font-weight: 700; font-family: inherit;
    cursor: pointer; margin-left: 6px; white-space: nowrap;
  }
  .btn-link-news:hover { background: #8b1e2d; border-color: #8b1e2d; color: #fff; }

  /* ---------- 純離線 ⓘ 說明氣泡（Tippy 風格，零外部 CDN / 零外部 JS） ---------- */
  .info-tip {
    display: inline-flex; align-items: center; justify-content: center;
    width: 16px; height: 16px; border-radius: 50%;
    border: 1px solid #94a3b8; background: #f8fafc; color: #475569;
    font-size: 10.5px; font-weight: 700; font-style: normal; font-family: inherit;
    cursor: help; margin-left: 4px; vertical-align: middle; line-height: 1;
    padding: 0; flex-shrink: 0;
  }
  .info-tip:hover, .info-tip:focus, .info-tip:focus-visible {
    border-color: #8b1e2d; color: #8b1e2d; background: #fff; outline: none;
  }
  #tippy-pop {
    position: fixed; z-index: 9999; max-width: 300px; padding: 9px 12px; border-radius: 8px;
    background: #1e293b; color: #f8fafc; font-size: 12.5px; line-height: 1.55;
    box-shadow: 0 8px 24px rgba(15,23,42,.28);
    pointer-events: none; opacity: 0; transition: opacity .12s ease;
  }
  #tippy-pop.show { opacity: 1; }

  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 16px;
  }
  .kpi-card {
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 10px 12px;
    min-width: 0;
  }
  .kpi-label { font-size: 11px; color: var(--muted); font-weight: 600; }
  .kpi-value {
    font-size: 17px;
    font-weight: 800;
    font-variant-numeric: tabular-nums;
    margin-top: 3px;
    word-break: break-word;
  }
  /* 批次 2B：KPI 補充說明（例如新聞通報總數 vs. 水情相關筆數） */
  .kpi-sub {
    font-size: 10.5px;
    color: var(--muted);
    margin-top: 2px;
    line-height: 1.35;
  }
  .kpi-sub:empty { display: none; }
  .terminal-box {
    background: #0f172a;
    color: #e2e8f0;
    font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
    font-size: 11.5px;
    line-height: 1.6;
    padding: 10px 12px;
    border-radius: 8px;
    max-height: 260px;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-word;
    margin: 8px 0 0;
  }
  .admin-table-wrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; }
  .admin-table { width: 100%; border-collapse: collapse; font-size: 11.5px; margin-top: 0; min-width: 880px; }
  .admin-table th,
  .admin-table td { padding: 7px 9px; border-bottom: 1px solid #eef0f4; text-align: left; white-space: nowrap; }
  .admin-table thead th { background: #f4f6f9; font-weight: 700; }

  /* 批次 2B：模型登錄表（risk.model_registry）在 1440px 桌面完整可見，
     右側「操作」欄不需水平捲動即可完整顯示。 */
  .admin-table-models { font-size: 12px; }
  .admin-table-models th,
  .admin-table-models td { padding: 7px 6px; font-size: 12px; }
  .admin-table-models td.cell-model-version {
    white-space: normal;
    word-break: break-all;
    max-width: 165px;
    line-height: 1.35;
  }
  .admin-table-models td.cell-reason {
    white-space: normal;
    max-width: 220px;
    min-width: 130px;
    line-height: 1.35;
    overflow-wrap: anywhere;
  }
  .admin-table-models td.cell-role,
  .admin-table-models td.cell-qc,
  .admin-table-models td.cell-action { white-space: nowrap; }
  .admin-table-models td.cell-action { text-align: right; }

  /* 批次 2B：背景任務歷史表的摘要欄（原始 JSON 太長時截斷，完整內容以 title 提示） */
  .admin-table td.cell-summary {
    max-width: 230px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .btn-primary {
    background: #8b1e2d;
    color: #fff;
    border: 1px solid #8b1e2d;
    border-radius: 6px;
    padding: 8px 14px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 700;
    cursor: pointer;
  }
  .btn-primary:hover { background: #741a26; border-color: #741a26; }
  .btn-primary:disabled { opacity: .5; cursor: not-allowed; }
  .btn-secondary {
    background: #fff;
    color: var(--ink);
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 7px 13px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn-secondary:hover { border-color: var(--accent); color: var(--accent); }
  .btn-danger {
    background: #fff;
    color: var(--red);
    border: 1px solid #e4b7b4;
    border-radius: 6px;
    padding: 7px 13px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn-danger:hover { background: #fdecec; border-color: var(--red); }

  .form-grid { display: grid; gap: 12px; }
  .form-row > label { display: block; font-size: 11.5px; font-weight: 700; color: var(--muted); margin-bottom: 5px; }
  .check-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; margin-bottom: 4px; }
  .check-row label { display: inline-flex; align-items: center; gap: 5px; font-size: 12.5px; margin: 0 10px 0 0; font-weight: 500; color: var(--ink); }
  .form-grid select,
  .form-grid input[type="text"] {
    font-family: inherit;
    font-size: 12.5px;
    padding: 6px 8px;
    border: 1px solid var(--line);
    border-radius: 6px;
    background: #fff;
    color: var(--ink);
    max-width: 100%;
  }
  .btn-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }

  .ops-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }
  .promote-modal {
    margin-top: 14px;
    border: 1px solid #e4b7b4;
    border-left: 4px solid #8b1e2d;
    background: #fdf7f8;
    border-radius: 8px;
    padding: 12px 14px;
  }
  .promote-modal h4 { margin: 0 0 6px; font-size: 13px; font-weight: 700; }
  .promote-target { font-size: 12px; color: var(--muted); line-height: 1.6; margin: 0 0 8px; word-break: break-word; }
  .copy-cli-box {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    background: #fff;
    border: 1px dashed var(--line);
    border-radius: 6px;
    padding: 8px 10px;
  }
  .copy-cli-box code {
    font-family: "SFMono-Regular", Consolas, monospace;
    font-size: 11.5px;
    color: var(--ink);
    background: #f4f6f9;
    padding: 3px 6px;
    border-radius: 4px;
    word-break: break-all;
  }
  .msg-box {
    margin-top: 10px;
    font-size: 12px;
    line-height: 1.6;
    color: var(--muted);
    min-height: 18px;
  }
  .msg-box.error { color: var(--red); font-weight: 700; }
  .msg-box.ok { color: var(--green); font-weight: 700; }

  @media (max-width: 960px) {
    .shell { grid-template-columns: 1fr; }
    .sidebar {
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 240px;
      transform: translateX(-100%);
      transition: transform .2s ease;
    }
    .shell.mobile-open .sidebar { transform: translateX(0); }
    .shell.mobile-open .sb-backdrop { display: block; }
    .sidebar { z-index: 1200; }
    .sb-backdrop { z-index: 1150; }
    .brand h1 { font-size: 14px; }
    .admin-page { padding: 14px 12px 32px; }
    header { padding: 0 10px; }
    .admin-grid { grid-template-columns: 1fr; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .brand { min-width: 0; overflow: hidden; }
    .brand h1,
    .brand small { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  }

  /* ---------- 手機版 RWD（390px 等窄螢幕） ---------- */
  @media (max-width: 768px) {
    .app { grid-template-rows: auto 1fr; }
    header {
      flex-wrap: wrap;
      height: auto;
      min-height: 0;
      padding: 6px 10px;
      gap: 4px 8px;
      align-items: flex-start;
    }
    .header-left, .header-right { flex-wrap: wrap; max-width: 100%; min-width: 0; }
    .brand { min-width: 0; max-width: 100%; white-space: normal; overflow: visible; }
    .brand h1 {
      font-size: 13px;
      line-height: 1.25;
      white-space: normal;
      overflow: visible;
      text-overflow: clip;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .brand small { white-space: normal; overflow-wrap: anywhere; font-size: 10px; line-height: 1.3; }
    .nav-pills { flex-wrap: wrap; max-width: 100%; }
    .nav-pill { padding: 5px 9px; font-size: 11.5px; }
    header .user-chip { flex-wrap: wrap; max-width: 100%; padding: 2px 5px 2px 9px; font-size: 11px; gap: 5px; }
    aside { width: 100%; max-width: 100%; min-width: 0; padding: 12px 12px 24px; }
    .kpi-grid { grid-template-columns: 1fr; }
    .risk-head, .park-card-top, .result-head, .card-head { flex-wrap: wrap; row-gap: 4px; max-width: 100%; }
    .kv-grid { grid-template-columns: 1fr; }
    .table-wrap, .risk-table-wrap, .admin-table-wrap { max-width: 100%; overflow-x: auto; }
    .map-sim-banner { max-width: calc(100% - 20px); font-size: 12px; padding: 6px 12px; }
  }

  /* ===== 批次 5：背景任務來源篩選 + 資料表瀏覽（唯讀） ===== */
  .job-source-filters {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin: 8px 0 10px;
  }
  .job-source-filters .jsf-btn {
    font-family: inherit;
    font-size: 11.5px;
    font-weight: 700;
    color: var(--muted);
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 4px 12px;
    cursor: pointer;
  }
  .job-source-filters .jsf-btn:hover { border-color: #c9a2a8; color: var(--accent); }
  .job-source-filters .jsf-btn.active {
    background: #8b1e2d;
    border-color: #8b1e2d;
    color: #fff;
  }
  .badge.b-job-sched { background: #e8f0fa; color: var(--blue); border: 1px solid #c9dcf3; }
  .badge.b-job-manual { background: #f1efec; color: #6b6259; border: 1px solid #e2ddd6; }

  .db-group { margin-top: 12px; }
  .db-group h4 {
    margin: 0 0 6px;
    font-size: 12px;
    font-weight: 800;
    color: var(--accent);
    letter-spacing: .02em;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .db-group-count { font-size: 10.5px; font-weight: 600; color: var(--muted); }
  .db-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(212px, 1fr)); gap: 8px; }
  .db-card {
    display: flex;
    flex-direction: column;
    gap: 2px;
    text-align: left;
    font-family: inherit;
    background: #fff;
    border: 1px solid var(--line);
    border-left: 3px solid #dfe4ea;
    border-radius: 8px;
    padding: 8px 10px;
    cursor: pointer;
  }
  .db-card:hover { border-color: #c9a2a8; border-left-color: #8b1e2d; background: #fdfafb; }
  .db-card.active {
    border-color: #8b1e2d;
    border-left-color: #8b1e2d;
    background: #fbf5f6;
    box-shadow: 0 0 0 1px rgba(139, 30, 45, .12);
  }
  .db-card-label { font-size: 12.5px; font-weight: 700; color: var(--ink); }
  .db-card-name {
    font-size: 10.5px;
    color: var(--muted);
    font-family: ui-monospace, Menlo, Consolas, monospace;
    word-break: break-all;
  }
  .db-card-meta { font-size: 10.5px; color: var(--muted); }
  .db-toolbar {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
    margin: 8px 0 10px;
  }
  .db-toolbar input[type="search"],
  .db-toolbar select {
    font-family: inherit;
    font-size: 12px;
    padding: 5px 8px;
    border: 1px solid var(--line);
    border-radius: 6px;
    background: #fff;
    color: var(--ink);
  }
  .db-toolbar input[type="search"] { min-width: 220px; flex: 1 1 220px; }
  .db-table { min-width: 900px; }
  .db-table th.sortable { cursor: pointer; user-select: none; white-space: nowrap; }
  .db-table th.sortable:hover { background: #eceff3; color: var(--accent); }
  .db-sort-arrow { font-size: 10px; }
  .db-table td { white-space: nowrap; }
  .db-cell-btn {
    font-family: inherit;
    font-size: 11.5px;
    color: var(--ink);
    background: transparent;
    border: 1px dashed transparent;
    border-radius: 4px;
    padding: 1px 4px;
    cursor: pointer;
    max-width: 320px;
    display: inline-block;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    vertical-align: bottom;
    text-align: left;
  }
  .db-cell-btn:hover { border-color: #c9a2a8; background: #fdf6f7; }
  .db-pagination {
    display: flex;
    gap: 10px;
    align-items: center;
    justify-content: center;
    margin-top: 10px;
    font-size: 12px;
    color: var(--muted);
  }
  .db-pagination .btn-secondary:disabled { opacity: .5; cursor: not-allowed; }
  .modal-card.db-cell-card { width: min(720px, 100%); }
  .modal-card.db-cell-card pre { max-height: 52vh; }

  @media (max-width: 768px) {
    .db-grid { grid-template-columns: 1fr; }
    .db-toolbar input[type="search"] { min-width: 0; width: 100%; flex: 1 1 100%; }
    .db-toolbar .btn-secondary, .db-toolbar select { flex: 1 1 auto; }
    .db-pagination { flex-wrap: wrap; }
  }

  /* ---------- 使用者身分 / RBAC / 內嵌彈窗（Batch 4） ---------- */
  .user-chip {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 4px 6px 4px 12px;
    font-size: 11.5px;
    line-height: 1.4;
    color: var(--ink);
    white-space: nowrap;
  }
  .user-chip #user-chip-label { display: inline-flex; align-items: center; gap: 6px; }
  .btn-mini {
    background: #fff;
    color: var(--ink);
    border: 1px solid var(--line);
    border-radius: 999px;
    padding: 3px 9px;
    font-family: inherit;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn-mini:hover { border-color: var(--accent); color: var(--accent); }
  .btn-mini:disabled { opacity: .5; cursor: not-allowed; }
  .role-badge {
    display: inline-block;
    padding: 1px 8px;
    border-radius: 999px;
    font-size: 10px;
    font-weight: 700;
    border: 1px solid transparent;
    white-space: nowrap;
  }
  .role-badge-admin { background: #fdf2f4; color: var(--accent); border-color: #e8c7cc; }
  .role-badge-analyst { background: #eef4fb; color: var(--blue); border-color: #c6d9ee; }
  .role-badge-viewer { background: #f1f3f6; color: #64748b; border-color: #e2e6ec; }
  .readonly-banner {
    display: flex;
    align-items: center;
    gap: 8px;
    background: #f1f5f9;
    border: 1px solid #d9dfe7;
    border-left: 4px solid #64748b;
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 14px;
    font-size: 12px;
    line-height: 1.6;
    color: #475569;
  }
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, .45);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 900;
    padding: 20px;
  }
  .modal-card {
    background: #fff;
    border: 1px solid var(--line);
    border-radius: 12px;
    box-shadow: 0 18px 48px rgba(15, 23, 42, .22);
    width: min(460px, 100%);
    max-height: 88vh;
    overflow-y: auto;
    padding: 20px 22px 22px;
  }
  .modal-card h3 { margin: 0 0 4px; font-size: 15px; font-weight: 800; }
  .modal-card .note { margin: 0 0 14px; }
  .form-grid input[type="password"],
  .form-grid input[type="email"] {
    font-family: inherit;
    font-size: 12.5px;
    padding: 6px 8px;
    border: 1px solid var(--line);
    border-radius: 6px;
    background: #fff;
    color: var(--ink);
    width: 100%;
    max-width: 100%;
  }

  /* ===== 批次 4：地圖浮動標籤（Label）與模擬模式橫幅 ===== */
  .map-lbl-wrap { pointer-events: none; }
  .map-lbl-wrap > span { position: absolute; white-space: nowrap; }
  .map-lbl-park {
    left: 0; top: -12px;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    transform: translate(calc(-100% - 6px), -50%);
    background: rgba(255,255,255,.95);
    border: 1.5px solid #8b1e2d;
    color: #8b1e2d;
    border-radius: 999px;
    padding: 1px 8px 1px 2px;
    font-size: 12px;
    font-weight: 700;
    line-height: 1.55;
    pointer-events: none;
    box-shadow: 0 1px 4px rgba(0,0,0,.16);
  }
  .map-lbl-park-score {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border-radius: 999px;
    padding: 0 6px;
    font-size: 10.5px;
    font-weight: 800;
    line-height: 1.55;
    font-variant-numeric: tabular-nums;
  }
  .map-lbl-park-name { font-weight: 700; white-space: nowrap; }
  .map-lbl-park.sim-park-lbl {
    background: #fff5f5;
    box-shadow: 0 1px 6px rgba(180,35,24,.28);
  }
  .map-lbl-res {
    left: 10px; top: -9px;
    display: inline-block;
    background: #fff;
    color: #161b22;
    border: 1px solid #d9dfe7;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1.5;
    pointer-events: none;
    box-shadow: 0 1px 4px rgba(0,0,0,.18);
  }
  .map-lbl-res.sim-lbl {
    background: #c2410c;
    color: #fff;
    border-color: #9a3412;
    font-weight: 800;
  }
  /* ---------- 全臺總覽（zoom <= 8）水庫標籤錯位：8 個標籤零重疊 ---------- */
  #map.map-overview-zoom .map-lbl-res.lbl-res-10401 { transform: translate(10%, -145%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-10405 { transform: translate(16%, -15%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-10501 { transform: translate(-105%, 35%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-20101 { transform: translate(-92%, -125%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-20201 { transform: translate(12%, -50%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-30502 { transform: translate(12%, -135%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-30501 { transform: translate(-108%, -30%); }
  #map.map-overview-zoom .map-lbl-res.lbl-res-30503 { transform: translate(12%, 25%); }
  /* 總覽模式下 南科 園區標籤下移，避開 烏山頭 水庫標籤（維持零重疊；非總覽視圖維持預設偏移） */
  #map.map-overview-zoom .map-lbl-park.lbl-park-southern { transform: translate(calc(-100% - 6px), 62%) !important; }
  .map-lbl-stn {
    left: 8px; top: -8px;
    display: inline-block;
    background: #f1f3f6;
    color: #475569;
    border: 1px solid #e2e6ec;
    border-radius: 3px;
    padding: 0 5px;
    font-size: 10.5px;
    font-weight: 600;
    line-height: 1.5;
    pointer-events: none;
  }
  .map-sim-banner {
    position: absolute; top: 12px; left: 50%; transform: translateX(-50%);
    z-index: 540; background: #9a3412; color: #fff; padding: 8px 16px;
    border-radius: 999px; font-size: 13px; font-weight: 700;
    display: flex; align-items: center; gap: 10px;
    box-shadow: 0 6px 20px rgba(0,0,0,.28);
  }
  .map-sim-banner[hidden] { display: none !important; }
  #map-sim-reset {
    background: #fff; color: #9a3412; border: none; border-radius: 999px;
    padding: 3px 12px; font-size: 12px; font-weight: 700; cursor: pointer;
    pointer-events: auto;
    white-space: nowrap; flex-shrink: 0;
  }
  .layer-sub-title {
    margin: 8px 0 2px; padding-top: 6px;
    border-top: 1px dashed #d9dfe7;
    font-size: 11px; font-weight: 700; color: var(--accent); letter-spacing: .04em;
  }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="header-left">
      <button type="button" id="sidebar-toggle" class="sb-toggle" aria-label="展開或收合側邊欄" aria-expanded="true" title="展開或收合側邊欄">☰</button>
      <div class="brand">
        <small>NCCU MEPA ｜ Steve Yang</small>
        <h1>臺灣三大科學園區水資源風險監控儀表板</h1>
      </div>
    </div>
    <div class="header-right">
      <div class="user-chip" id="user-chip" hidden>
        <span id="user-chip-label">👤 —</span>
        <button type="button" class="btn-secondary btn-mini" id="btn-open-pw-modal">🔑 改密碼</button>
        <button type="button" class="btn-secondary btn-mini" id="btn-logout">登出</button>
      </div>
      <div class="nav-pills" id="park-nav" hidden style="display:none">
        <button class="nav-pill active" data-park="all">全臺總覽</button>
        <button class="nav-pill" data-park="hsinchu">竹科</button>
        <button class="nav-pill" data-park="central">中科</button>
        <button class="nav-pill" data-park="southern">南科</button>
      </div>
    </div>
  </header>

  <div class="shell" id="app-shell">
    <nav class="sidebar" id="app-sidebar" aria-label="主導覽側邊欄">
      <div class="sb-group-title">風險監控</div>
      <button type="button" class="sb-item active" data-view="3d" aria-current="page"><span class="sb-ico">🧊</span><span class="sb-label">3D 水資源指揮中心</span></button>
      <button type="button" class="sb-item" data-view="news"><span class="sb-ico">📰</span><span class="sb-label">水情與氣象新聞</span></button>

      <div id="sb-admin-section" hidden>
        <div class="sb-group-title">後台管理</div>
        <button type="button" class="sb-item" data-view="admin-models"><span class="sb-ico">🛠️</span><span class="sb-label">模型訓練與管理</span></button>
        <button type="button" class="sb-item" data-view="admin-ops"><span class="sb-ico">⚙️</span><span class="sb-label">資料管線與稽核</span></button>
        <button type="button" class="sb-item" data-view="admin-users" id="sb-item-users" hidden><span class="sb-ico">👥</span><span class="sb-label">使用者管理</span></button>
        <button type="button" class="sb-item" data-view="admin-db"><span class="sb-ico">🗄️</span><span class="sb-label">資料表瀏覽</span></button>
        <button type="button" class="sb-item" data-view="admin-health"><span class="sb-ico">🩺</span><span class="sb-label">資料健康總覽</span></button>
      </div>

      <div class="sb-group-title">深度分析</div>
      <a class="sb-item" id="sb-thesis-link" href="./論文資料視覺化儀表板.html" target="_blank" rel="noopener noreferrer"><span class="sb-ico">📊</span><span class="sb-label">論文資料儀表板</span></a>

    </nav>

    <div class="sb-backdrop" id="sb-backdrop"></div>

    <div class="view-stage">
      <div class="view-pane" id="view-map" hidden>
  <div class="workspace" id="map-workspace">
    <div id="map">
      <div id="offline-note" class="offline-note">
        目前無法載入 Leaflet 圖磚或腳本（離線環境），但右側三大科學園區水庫蓄水率、異常稽核與 CWA 測站定案清單仍可正常瀏覽。
      </div>

      <!-- 批次 4：模擬模式地圖頂端醒目橫Banner + 一鍵恢復實測 -->
      <div class="map-sim-banner" id="map-sim-banner" hidden><span id="map-sim-banner-text">模擬模式中</span><button type="button" id="map-sim-reset">恢復實測</button></div>

      <!-- 圖層開關：地圖左上角浮動 icon（+ / − 縮放鍵正下方） -->
      <div class="layer-fab-wrap" id="layer-fab-wrap">
        <button type="button" class="layer-fab" id="layer-fab" title="圖層開關" aria-label="圖層開關" aria-expanded="false">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M12 2.6 2.6 7.2 12 11.8l9.4-4.6L12 2.6Z"></path>
            <path d="M2.6 12 12 16.6 21.4 12"></path>
            <path d="M2.6 16.4 12 21l9.4-4.6"></path>
          </svg>
        </button>
        <button type="button" class="layer-fab home-fab" id="home-fab" title="回到全臺總覽（重設地圖視角）" aria-label="回到全臺總覽">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M3 10.5 12 3l9 7.5"></path>
            <path d="M5 9.5V20h5v-6h4v6h5V9.5"></path>
          </svg>
        </button>
        <div class="layer-popover" id="layer-popover" role="dialog" aria-label="圖層開關">
          <div class="layer-pop-title">圖層開關</div>
          <div class="layer-toggles">
            <label><input type="checkbox" id="lyr-counties" checked /> 台灣縣市界線（COUNTY_MOI_1140318）</label>
            <label><input type="checkbox" id="lyr-parks" checked /> 三大科學園區範圍（<span style="color:#8b1e2d;font-weight:700;">■</span> 官方／OSM 定案）</label>
            <label><input type="checkbox" id="lyr-manual" checked /> 竹科手繪範圍對照（虛線）</label>
            <label><input type="checkbox" id="lyr-res" checked /> 8 座關鍵水庫與庫區多邊形</label>
            <label><input type="checkbox" id="lyr-links" checked /> 園區 ↔ 供應水庫供水關係線</label>
            <label><input type="checkbox" id="lyr-stations" checked /> CWA 測站（<span class="legend-dot" style="background:#1d5b9b;"></span>氣象／農業 <span class="legend-dot" style="background:#1b7a4f;"></span>雨量）</label>

            <div class="layer-sub-title">地圖標籤（Label）</div>
            <label><input type="checkbox" id="lyr-lbl-parks" checked /> 科學園區名稱與未來 14 天風險分數</label>
            <label><input type="checkbox" id="lyr-lbl-res" checked /> 顯示水庫名稱與蓄水率標籤</label>
            <label><input type="checkbox" id="lyr-lbl-stations" /> 顯示 CWA 測站名稱（預設關閉防擁擠）</label>

            <div class="layer-sub-title">免費底圖（免費免 Key）</div>
            <label><input type="radio" name="basemap-src" value="none" checked /> 無底圖（純縣市向量，離線最清晰）</label>
            <label><input type="radio" name="basemap-src" value="nlsc_emap" /> 🗺️ 內政部國土測繪中心・臺灣通用電子地圖（免費免 Key）</label>
            <label><input type="radio" name="basemap-src" value="nlsc_photo" /> 🛰️ 內政部國土測繪中心・臺灣正射衛星影像（免費免 Key）</label>
            <span class="meta-line" id="basemap-status"></span>
          </div>
        </div>
      </div>
    </div>

    <button type="button" class="aside-toggle-btn" id="right-panel-toggle" title="收合或展開右側資訊欄" aria-expanded="true">» 收合資訊</button>

    <aside>
      <!-- 園區層（第 2 層）返回鈕 -->
      <div class="section" id="park-mode-head" hidden>
        <button type="button" class="back-btn" id="back-all">← 返回全臺總覽</button>
      </div>

      <!-- 置頂：結果卡 + 5×5 風險矩陣 -->
      <div class="section" id="risk-section">
        <h2 id="panel-title">全臺科學園區總風險 <span><span class="badge b-connected">模型已連線</span><button type="button" class="info-tip" data-tip="模型已連線＝儀表板已實際連上資料庫並取得真實評分，不是離線示範資料。" aria-label="說明">i</button></span></h2>
        <div id="result-card"></div>
        <div class="mx-title">5×5 風險矩陣｜橫軸 I1–I5（衝擊）× 縱軸 L1–L5（機率）</div>
        <div id="matrix-grid" class="matrix-grid"></div>
        <div class="risk-note" id="risk-note">縱軸 L 由底層精準機率 P(E) 映射；橫軸 I 由 MiniMax M4（mcode）對齊經濟部旱災計畫五級燈號評分（附 GPT-6.3 Astra 30 筆盲測抽檢）。</div>

        <!-- 缺水情境模擬器（預設折疊；純前端離線運算，不回寫資料庫） -->
        <div class="sim-badge-wrap" id="sim-badge" hidden>
          <span class="badge b-sim">模擬模式中</span>
          <span class="sim-badge-note">離線前端推估（敏感度試算），未回寫任何資料庫</span>
        </div>
        <div class="whatif" id="whatif-panel">
          <div style="display:flex;align-items:center;gap:6px;">
            <button type="button" id="sim-toggle" style="flex:1;" aria-expanded="false" aria-controls="sim-body">🧪 缺水情境模擬器</button><button type="button" class="info-tip" data-tip="缺水情境模擬器＝純前端離線試算：調整蓄水率假設看風險燈號如何變化，不會重新推論模型，也不回寫資料庫。" aria-label="說明">i</button>
          </div>
          <div class="whatif-body" id="sim-body" hidden>
            <div class="whatif-presets">
              <button type="button" class="sim-preset" data-sim-preset="live">即時實測（重置）</button>
              <button type="button" class="sim-preset" data-sim-preset="dry_yellow">偏乾黃燈（蓄水率 32%／衝擊 I3）</button>
              <button type="button" class="sim-preset" data-sim-preset="drought2021">2021 大旱重演（蓄水率 12%／衝擊 I5）</button>
            </div>
            <div class="whatif-row">
              <label for="sim-storage">蓄水率</label>
              <input type="range" id="sim-storage" min="5" max="100" step="1" value="80" aria-describedby="sim-storage-val" />
              <span class="whatif-val" id="sim-storage-val">80%</span>
            </div>
            <div class="whatif-row">
              <span class="whatif-lbl" style="font-weight:700;color:var(--muted);">衝擊軸 I</span>
              <span class="sim-impact-group" role="group" aria-label="衝擊等級 I1 至 I5">
                <button type="button" class="sim-impact" data-sim-impact="1" aria-pressed="false">I1</button>
                <button type="button" class="sim-impact" data-sim-impact="2" aria-pressed="false">I2</button>
                <button type="button" class="sim-impact" data-sim-impact="3" aria-pressed="false">I3</button>
                <button type="button" class="sim-impact" data-sim-impact="4" aria-pressed="false">I4</button>
                <button type="button" class="sim-impact" data-sim-impact="5" aria-pressed="false">I5</button>
              </span>
            </div>
            <p class="whatif-hint">模擬僅影響本頁顯示（前端即時重算 L×I 與 5×5 矩陣高亮脈衝），不會回寫資料庫；點「即時實測（重置）」可精準還原原值。</p>
          </div>
        </div>

        <!-- 一鍵離線匯出（純前端 Blob，零網路依賴） -->
        <div class="export-row">
          <button type="button" id="export-json-btn">匯出風險摘要 JSON</button>
          <button type="button" id="export-csv-btn">匯出風險摘要 CSV</button>
        </div>
      </div>

      <!-- 全臺層（第 1 層）：園區摘要卡 -->
      <div class="section" id="all-park-section" hidden>
        <h2 id="all-park-title">三大科學園區摘要 <span class="badge b-blue">點擊卡片鑽取</span></h2>
        <div id="park-cards" class="park-cards"></div>
      </div>

      <!-- 全臺層：水庫與測站總表 -->
      <div class="section" id="all-detail-section" hidden>
        <h2>供應水庫最新蓄水率與品質狀態 <span class="badge b-blue">WRA</span></h2>
        <div id="reservoir-list"></div>
        <h2 style="margin-top:16px">鎖定之 CWA CODiS 測站清單 <span class="badge b-ok" id="station-count-badge">0 站</span></h2>
        <div style="max-height:220px; overflow-y:auto;">
          <table>
            <thead><tr><th>站碼</th><th>站名</th><th>類型</th><th>設站</th><th>距庫(km)</th></tr></thead>
            <tbody id="station-tbody"></tbody>
          </table>
        </div>
      </div>

      <!-- 園區層（第 2/3 層）：分頁透視 -->
      <div class="section" id="park-detail-section" hidden>
        <div class="tabs" id="park-tabs" role="tablist" aria-label="園區視角分頁">
          <button type="button" class="tab-btn active" role="tab" aria-selected="true" data-tab="ml">ML 模型透視</button>
          <button type="button" class="tab-btn" role="tab" aria-selected="false" data-tab="llm">LLM 文本透視</button>
          <button type="button" class="tab-btn" role="tab" aria-selected="false" data-tab="detail">水庫與測站明細</button>
        </div>
        <div id="tab-panel" role="tabpanel"></div>
      </div>

      <div class="section">
        <h2>圖資與資料來源說明</h2>
        <div class="note" id="source-note"></div>
      </div>
    </aside>
  </div>
      </div><!-- /.view-pane#view-map -->

      <div class="view-pane" id="view-3d">
        <div class="cc3d-toolbar">
          <span class="cc3d-toolbar-title">🧊 3D 臺灣水資源指揮中心</span>
          <span class="cc3d-toolbar-spacer"></span>
          <span class="cc3d-toolbar-actions">
            <a class="btn-secondary btn-mini" id="link-fullscreen-3d" href="/3d" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center;">↗ 全螢幕開啟</a>
          </span>
        </div>
        <iframe id="frame-3d" class="cc3d-frame" data-src="/3d" title="3D 臺灣水資源指揮中心"></iframe>
        <div id="cc3d-offline-msg" class="cc3d-offline" hidden>離線預覽模式（file://）無法載入本機 /3d 服務，請透過 Docker 網頁服務（https://tw-water-risk.site/ 或 http://127.0.0.1:8780/）開啟。</div>
      </div>

      <div class="view-pane admin-page" id="view-news" hidden>
        <div class="admin-head">
          <div>
            <h2>📰 水情與氣象新聞總覽</h2>
            <p class="admin-sub">收錄水利署枯旱預警、氣象署長期展望與三大科學園區水情公告（預設過濾高度水情／氣象相關）</p>
          </div>
          <span class="badge b-blue" id="news-total-badge">0 筆</span>
        </div>

        <div class="admin-card admin-card-wide">
          <h3>篩選條件</h3>
          <p class="note">資料來源：<code>automation.news_bulletins</code>（在線模式讀取 <code>/api/news</code>；離線預覽模式使用內嵌快照）。每頁 30 筆。</p>
          <div class="news-filter-row">
            <div class="news-filter-group" role="group" aria-label="園區篩選">
              <button type="button" class="news-pill active" data-news-park="all" aria-pressed="true">全臺</button>
              <button type="button" class="news-pill" data-news-park="hsinchu" aria-pressed="false">竹科</button>
              <button type="button" class="news-pill" data-news-park="central" aria-pressed="false">中科</button>
              <button type="button" class="news-pill" data-news-park="southern" aria-pressed="false">南科</button>
              <button type="button" class="news-pill" data-news-park="national" aria-pressed="false">全臺展望</button>
            </div>
            <div class="news-filter-group">
              <label for="news-source-filter">來源</label>
              <select id="news-source-filter">
                <option value="all">全部來源</option>
                <option value="wra_drought_warning">水利署枯旱預警</option>
                <option value="cwa_outlook">氣象署長期展望</option>
                <option value="park_news">園區新聞</option>
                <option value="wra_bulletin">水利署供水通報</option>
              </select>
            </div>
            <div class="news-filter-group">
              <label for="news-sort-select">排序</label>
              <select id="news-sort-select">
                <option value="date_desc">最新發布優先</option>
                <option value="impact_desc">水情衝擊 高→低</option>
                <option value="impact_asc">水情衝擊 低→高</option>
              </select>
            </div>
            <div class="news-filter-group">
              <input type="search" id="news-search-input" placeholder="關鍵字搜尋（標題／內容）" aria-label="新聞關鍵字搜尋" />
              <button type="button" class="btn-secondary" id="btn-news-search">搜尋</button>
            </div>
            <div class="news-filter-group">
              <label class="news-check" for="news-water-only"><input type="checkbox" id="news-water-only" checked /> 僅顯示高度水情／氣象相關（過濾一般防災新聞）</label>
            </div>
          </div>
          <div class="news-filter-row" style="margin-top:12px;">
            <div class="news-filter-group">
              <span class="news-filter-label">水情衝擊等級</span>
              <div id="news-impact-pills" role="group" aria-label="水情衝擊等級篩選">
                <button type="button" class="news-pill active" data-news-impact="all" aria-pressed="true">全部等級<span class="pill-count" data-impact-count="all"></span></button>
                <button type="button" class="news-pill" data-news-impact="5" aria-pressed="false">I5 紅燈<span class="pill-count" data-impact-count="5"></span></button>
                <button type="button" class="news-pill" data-news-impact="4" aria-pressed="false">I4 橘燈<span class="pill-count" data-impact-count="4"></span></button>
                <button type="button" class="news-pill" data-news-impact="3" aria-pressed="false">I3 黃燈<span class="pill-count" data-impact-count="3"></span></button>
                <button type="button" class="news-pill" data-news-impact="2" aria-pressed="false">I2 綠燈<span class="pill-count" data-impact-count="2"></span></button>
                <button type="button" class="news-pill" data-news-impact="1" aria-pressed="false">I1 藍燈<span class="pill-count" data-impact-count="1"></span></button>
              </div>
            </div>
          </div>
        </div>

        <div class="news-list" id="news-list-grid"></div>

        <div class="news-more-wrap">
          <button type="button" class="btn-secondary" id="btn-news-more">載入更多（每頁 30 筆）</button>
        </div>
      </div><!-- /.view-pane#view-news -->

      <div class="view-pane admin-page" id="view-admin-models" hidden>
        <div class="readonly-banner" id="readonly-banner-models" hidden>🔒 目前帳號為檢視者（viewer），僅具唯讀權限：模型重訓、模型晉升與維運動作皆已停用。</div>
        <div class="admin-head">
          <div>
            <h2>🛠️ 模型訓練與管理</h2>
            <p class="admin-sub">選擇性手動重訓（寫入新目錄 <code>manual_runs/</code>）與選項 A 守門登錄</p>
          </div>
          <button type="button" class="btn-secondary" id="btn-detect-backend">🔄 偵測本機後台</button>
        </div>

        <div class="admin-banner" id="offline-banner-models">
          <div class="admin-banner-body">
            <strong>目前為離線預覽模式，後台操作按鈕尚未啟用。</strong>
            <p>請雙擊 <code>D:\master_thesis\啟動儀表板與後台.bat</code> 即可啟用按鈕（或按右上「🔄 偵測本機後台」重新連線）。</p>
          </div>
          <div class="copy-cli-box">
            <code>D:\master_thesis\啟動儀表板與後台.bat</code>
            <button type="button" class="btn-secondary" id="btn-copy-cli-models">📋 一鍵複製指令</button>
          </div>
        </div>

        <div class="admin-grid">
          <div class="admin-card">
            <h3>手動重新訓練模型</h3>
            <p class="note">重訓產物寫入新目錄 <code>manual_runs/</code>，不覆寫現行 Champion；通過選項 A 守門判定後才可登錄並手動晉升。</p>
            <div class="form-grid">
              <div class="form-row">
                <label>園區</label>
                <div class="check-row">
                  <label><input type="checkbox" name="retrain-park" value="hsinchu" checked /> 竹科</label>
                  <label><input type="checkbox" name="retrain-park" value="central" checked /> 中科</label>
                  <label><input type="checkbox" name="retrain-park" value="southern" checked /> 南科</label>
                </div>
              </div>
              <div class="form-row">
                <label>預測期（天）</label>
                <div class="check-row">
                  <label><input type="checkbox" name="retrain-horizon" value="7" checked /> 7 天</label>
                  <label><input type="checkbox" name="retrain-horizon" value="14" checked /> 14 天</label>
                </div>
              </div>
              <div class="form-row">
                <label>訓練模式</label>
                <div class="check-row">
                  <label><input type="radio" name="retrain-mode" value="quick" checked /> 快速（Persistence + Ridge + RF，約 10–30 秒）</label>
                  <label><input type="radio" name="retrain-mode" value="full" /> 完整（另加 LSTM，約 3–6 分鐘）</label>
                </div>
              </div>
              <div class="form-row">
                <label for="retrain-start-year">訓練起年</label>
                <select id="retrain-start-year">
                  <option value="2016" selected>2016</option>
                  <option value="2014">2014</option>
                </select>
              </div>
              <div class="form-row">
                <label>選項</label>
                <div class="check-row">
                  <label><input type="checkbox" id="opt-auto-gate" checked /> 訓練後執行選項 A 守門判定</label>
                  <label><input type="checkbox" id="opt-dry-run" /> 乾跑模式（不寫 DB / 不存大檔）</label>
                  <label><input type="checkbox" id="opt-rebuild-after" /> 成功後重繪地圖儀表板</label>
                </div>
              </div>
              <div class="btn-row">
                <button type="button" class="btn-primary" id="btn-start-retrain">🚀 開始重新訓練</button>
                <button type="button" class="btn-danger" id="btn-cancel-job" disabled>⛔ 取消任務</button>
              </div>
              <div class="msg-box" id="retrain-msg"></div>
            </div>
          </div>

          <div class="admin-card">
            <h3>即時執行終端機日誌</h3>
            <p class="note">顯示目前／最近任務 ID、狀態徽章、耗時時間與逐行日誌輸出。</p>
            <div class="form-grid">
              <div class="form-row">
                <label>目前／最近任務 ID</label>
                <div class="meta-line" id="term-job-id">—</div>
              </div>
              <div class="form-row">
                <label>狀態</label>
                <div><span class="badge b-blue" id="term-status-badge">尚未啟動</span></div>
              </div>
              <div class="form-row">
                <label>耗時</label>
                <div class="meta-line" id="term-elapsed">—</div>
              </div>
            </div>
            <pre class="terminal-box" id="admin-terminal-log">尚未啟動任何任務。</pre>
          </div>
        </div>

        <div class="admin-card admin-card-wide">
          <div class="admin-head">
            <div>
              <h3><code>risk.model_registry</code> 模型登錄與 Champion/Challenger 管理</h3>
              <p class="admin-sub">誤差單位為 pp（percentage point）；<code>qc_passed=false</code> 永遠禁止晉升；驗證集退步預設攔截（需人工覆寫並填寫原因）。</p>
            </div>
            <button type="button" class="btn-secondary" id="btn-refresh-models">🔄 整理模型登錄</button>
          </div>
          <div class="admin-table-wrap">
            <table class="admin-table admin-table-models">
              <thead>
                <tr><th>園區</th><th>期數</th><th>模型版本</th><th>角色</th><th>Val RMSE (pp)</th><th>Val MAE (pp)</th><th>QC</th><th>訓練資料截止</th><th>守門／晉升原因</th><th>操作</th></tr>
              </thead>
              <tbody id="admin-models-tbody"></tbody>
            </table>
          </div>

          <div class="promote-modal" id="promote-box" hidden>
            <h4>人工覆寫晉升確認</h4>
            <p class="promote-target" id="promote-target">尚未選擇目標模型。</p>
            <div class="form-grid">
              <div class="form-row">
                <label for="promote-reason">晉升／覆寫原因（必填）</label>
                <input type="text" id="promote-reason" placeholder="例：守門誤判，經人工複核確認新模型優於現行 Champion" />
              </div>
              <div class="form-row">
                <div class="check-row">
                  <label><input type="checkbox" id="promote-override" /> 我已人工複核，確認要覆寫守門判定進行晉升</label>
                </div>
              </div>
              <div class="btn-row">
                <button type="button" class="btn-primary" id="btn-confirm-promote">✅ 確認晉升</button>
                <button type="button" class="btn-secondary" id="btn-cancel-promote">取消</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="view-pane admin-page" id="view-admin-ops" hidden>
        <div class="readonly-banner" id="readonly-banner-ops" hidden>🔒 目前帳號為檢視者（viewer），僅具唯讀權限：維運動作按鈕已停用，僅可檢視狀態與稽核紀錄。</div>
        <div class="admin-head">
          <div>
            <h2>⚙️ 資料管線與稽核</h2>
            <p class="admin-sub">檢查本機後台、PostgreSQL 與保護區狀態，並手動觸發一鍵維運動作。</p>
          </div>
          <button type="button" class="btn-secondary" id="btn-refresh-status">🔄 重新檢查狀態</button>
        </div>

        <div class="admin-banner" id="offline-banner-ops">
          <div class="admin-banner-body">
            <strong>目前為離線預覽模式，維運動作按鈕尚未啟用。</strong>
            <p>請雙擊 <code>D:\master_thesis\啟動儀表板與後台.bat</code> 即可啟用按鈕（或按右上「🔄 重新檢查狀態」重新連線）。</p>
          </div>
          <div class="copy-cli-box">
            <code>D:\master_thesis\啟動儀表板與後台.bat</code>
            <button type="button" class="btn-secondary" id="btn-copy-cli-ops">📋 一鍵複製指令</button>
          </div>
        </div>

        <div class="kpi-grid" id="ops-kpi-grid">
          <div class="kpi-card"><div class="kpi-label">後台連線</div><div class="kpi-value" data-kpi="backend">—</div></div>
          <div class="kpi-card"><div class="kpi-label">PostgreSQL</div><div class="kpi-value" data-kpi="postgres">—</div></div>
          <div class="kpi-card"><div class="kpi-label">保護區 manifest<button type="button" class="info-tip" data-tip="保護區 manifest＝所有唯讀資料來源的清單與版本指紋（檔名、日期、筆數），用來證明同一批輸入。" aria-label="說明">i</button></div><div class="kpi-value" data-kpi="manifest">—</div></div>
          <div class="kpi-card"><div class="kpi-label">v2 標記檔<button type="button" class="info-tip" data-tip="v2 標記檔＝資料管線第 2 版執行後留下的版本標記檔，記錄該次執行的輸入版本與時間。" aria-label="說明">i</button></div><div class="kpi-value" data-kpi="v2_marker">—</div></div>
          <div class="kpi-card"><div class="kpi-label">WRA 回補列數<button type="button" class="info-tip" data-tip="WRA 回補列數＝自水利署 WRA 開放資料回補的紀錄筆數，代表資料涵蓋量。" aria-label="說明">i</button></div><div class="kpi-value" data-kpi="wra_rows">—</div></div>
          <div class="kpi-card"><div class="kpi-label">CODiS 氣象列數<button type="button" class="info-tip" data-tip="CODiS 氣象列數＝中央氣象署 CODiS 觀測資料筆數，為模型的氣象輸入來源。" aria-label="說明">i</button></div><div class="kpi-value" data-kpi="codis_rows">—</div></div>
          <div class="kpi-card"><div class="kpi-label">新聞通報數</div><div class="kpi-value" data-kpi="news_rows">—</div><div class="kpi-sub" data-kpi-sub="news_rows"></div></div>
          <div class="kpi-card"><div class="kpi-label">風險矩陣列數</div><div class="kpi-value" data-kpi="matrix_rows">—</div></div>
          <div class="kpi-card"><div class="kpi-label">每晚自動排程</div><div class="kpi-value" data-kpi="scheduler">—</div><div class="kpi-sub" id="kpi-scheduler-sub"></div></div>
        </div>

        <div class="ops-grid">
          <div class="admin-card">
            <h3>抓取最新水情新聞</h3>
            <p class="note">自動抓取中央氣象署、水利署與園區公告，更新 automation.news_bulletins。</p>
            <button type="button" class="btn-secondary" data-ops-action="crawl_news">📰 抓取最新水情新聞</button>
          </div>
          <div class="admin-card">
            <h3>執行 6 道品質閘門</h3>
            <p class="note">跑完 M2 六道品質閘門與檢疫隔離（quarantine）檢查，產出稽核報告。</p>
            <button type="button" class="btn-secondary" data-ops-action="run_qc_gates">🛡️ 執行 6 道品質閘門</button>
          </div>
          <div class="admin-card">
            <h3>更新 5×5 風險矩陣</h3>
            <p class="note">依最新評分結果重算 risk.matrix_5x5_daily（可能性 × 影響度）。</p>
            <button type="button" class="btn-secondary" data-ops-action="score_matrix_5x5">📐 更新 5×5 風險矩陣</button>
          </div>
          <div class="admin-card">
            <h3>重建兩份儀表板</h3>
            <p class="note">重新產生地圖儀表板與論文資料視覺化儀表板兩份 HTML。</p>
            <button type="button" class="btn-secondary" data-ops-action="rebuild_dashboards">🖥️ 重建兩份儀表板</button>
          </div>
          <div class="admin-card">
            <h3>執行全部單元測試</h3>
            <p class="note">跑完整 pytest 測試套件，確認 M2／M3 閘門契約未被破壞。</p>
            <button type="button" class="btn-secondary" data-ops-action="run_tests">✅ 執行全部單元測試</button>
          </div>
        </div>

        <div class="admin-card admin-card-wide">
          <h3>背景任務歷史佇列（最新 50 筆）</h3>
          <p class="note">點選任一任務列即可於下方檢視該任務的完整日誌。</p>
          <div class="job-source-filters" id="job-source-filters">
            <button type="button" class="jsf-btn active" data-job-source="all">全部</button>
            <button type="button" class="jsf-btn" data-job-source="scheduler">🤖 自動排程</button>
            <button type="button" class="jsf-btn" data-job-source="manual">🖱️ 手動觸發</button>
          </div>
          <div class="admin-table-wrap">
            <table class="admin-table">
              <thead>
                <tr><th>來源</th><th>任務 ID</th><th>動作</th><th>狀態</th><th>開始時間</th><th>結束時間</th><th>耗時</th><th>摘要</th></tr>
              </thead>
              <tbody id="admin-jobs-tbody"></tbody>
            </table>
          </div>
          <pre class="terminal-box" id="ops-job-log">點選任一任務即可檢視日誌。</pre>
        </div>
      </div>
      <div class="view-pane admin-page" id="view-admin-users" hidden>
        <div class="admin-head">
          <div>
            <h2>👥 使用者維護管理</h2>
            <p class="admin-sub">建立帳號、調整角色權限、重設密碼與檢視登入稽核紀錄（僅限 admin）。</p>
          </div>
          <button type="button" class="btn-secondary" id="btn-refresh-users">🔄 重新整理</button>
        </div>

        <div class="msg-box" id="users-msg"></div>

        <div class="admin-card admin-card-wide">
          <h3>➕ 新增使用者</h3>
          <p class="note">初始密碼至少 10 碼；可要求該帳號下次登入時強制變更密碼。</p>
          <div class="form-grid">
            <div class="admin-grid">
              <div class="form-row">
                <label for="new-user-username">帳號（username，必填）</label>
                <input type="text" id="new-user-username" autocomplete="off" />
              </div>
              <div class="form-row">
                <label for="new-user-display">顯示名稱</label>
                <input type="text" id="new-user-display" autocomplete="off" />
              </div>
              <div class="form-row">
                <label for="new-user-email">Email</label>
                <input type="text" id="new-user-email" autocomplete="off" />
              </div>
              <div class="form-row">
                <label for="new-user-role">角色</label>
                <select id="new-user-role">
                  <option value="user" selected>一般使用者（檢視結果與分析）</option>
                  <option value="admin">管理人員（完整後台與系統管理）</option>
                </select>
              </div>
              <div class="form-row">
                <label for="new-user-password">初始密碼（至少 10 碼）</label>
                <input type="password" id="new-user-password" autocomplete="new-password" />
              </div>
              <div class="form-row">
                <div class="check-row">
                  <label><input type="checkbox" id="new-user-must-change" /> 要求下次登入時變更密碼</label>
                </div>
              </div>
            </div>
            <div class="btn-row">
              <button type="button" class="btn-primary" id="btn-create-user">✅ 建立使用者</button>
            </div>
          </div>
        </div>

        <div class="admin-card admin-card-wide">
          <h3>使用者帳號列表</h3>
          <p class="note">檢視帳號角色、啟用狀態、登入失敗／鎖定情形與最後登入時間。</p>
          <div class="admin-table-wrap">
            <table class="admin-table">
              <thead>
                <tr><th>帳號</th><th>顯示名稱</th><th>Email</th><th>角色</th><th>狀態</th><th>失敗／鎖定</th><th>最後登入</th><th>操作</th></tr>
              </thead>
              <tbody id="admin-users-tbody"></tbody>
            </table>
          </div>
        </div>

        <div class="admin-card admin-card-wide">
          <h3>📋 系統登入與操作稽核紀錄（最新 50 筆）</h3>
          <p class="note">記錄登入成功／失敗、帳號異動與維運操作等稽核事件。</p>
          <div class="admin-table-wrap">
            <table class="admin-table">
              <thead>
                <tr><th>時間</th><th>帳號</th><th>動作</th><th>結果</th><th>IP</th><th>詳情</th></tr>
              </thead>
              <tbody id="admin-audit-tbody"></tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="view-pane admin-page" id="view-admin-db" hidden>
        <div class="admin-head">
          <div>
            <h2>🗄️ 資料表瀏覽（唯讀）</h2>
            <p class="admin-sub">免連線工具直接檢視自動化、風險矩陣與唯讀保護區共 <span id="db-table-count-label">17</span> 張 PostgreSQL 資料表</p>
          </div>
          <button type="button" class="btn-secondary" id="db-refresh">🔄 重新整理</button>
        </div>

        <div class="msg-box" id="db-msg"></div>
        <div class="offline-note" id="db-offline-note">離線預覽模式無法即時查詢 PostgreSQL，請開啟 Docker 後台後使用。</div>

        <div class="admin-card admin-card-wide">
          <h3>資料表目錄</h3>
          <p class="note">依功能分組列出可查詢的資料表；點選任一卡片即可檢視其內容（唯讀）。</p>
          <div id="db-catalog"></div>
        </div>

        <div class="admin-card admin-card-wide">
          <h3 id="db-table-title">尚未選擇資料表</h3>
          <p class="note" id="db-table-desc">請先於上方目錄點選一張資料表。</p>
          <div class="db-toolbar" id="db-toolbar">
            <input type="search" id="db-search-input" placeholder="關鍵字搜尋（僅作用於本表）" />
            <button type="button" class="btn-secondary" id="db-search-btn">🔍 搜尋</button>
            <button type="button" class="btn-secondary" id="db-clear-btn">✖ 清除</button>
            <select id="db-page-size">
              <option value="25">每頁 25 筆</option>
              <option value="50">每頁 50 筆</option>
              <option value="100">每頁 100 筆</option>
            </select>
            <button type="button" class="btn-secondary" id="db-export-csv">📥 匯出本頁 CSV</button>
          </div>
          <div class="admin-table-wrap">
            <table class="admin-table db-table">
              <thead id="db-thead"></thead>
              <tbody id="db-tbody"></tbody>
            </table>
          </div>
          <div class="db-pagination" id="db-pagination">
            <button type="button" class="btn-secondary" id="db-prev">← 上一頁</button>
            <span id="db-page-info">第 1 / 1 頁（共 0 筆）</span>
            <button type="button" class="btn-secondary" id="db-next">下一頁 →</button>
          </div>
        </div>
      </div>
      <div class="view-pane admin-page" id="view-admin-health" hidden>
        <div class="admin-head">
          <div>
            <h2>🩺 資料健康總覽</h2>
            <p class="admin-sub">7 大維度 × 32 項自動化品質體檢（紅綠燈即時監控，每晚 22:30 隨排程自動更新）</p>
          </div>
          <div class="btn-row">
            <button type="button" class="btn-primary" id="btn-run-health">🔄 立即重新健檢</button>
            <button type="button" class="btn-secondary" id="btn-refresh-health">↻ 載入最新報告</button>
          </div>
        </div>

        <div class="msg-box" id="health-msg"></div>
        <div class="offline-note" id="health-offline-note">離線預覽模式無法載入資料健康報告，請開啟 Docker 後台後再試。</div>

        <div class="admin-card admin-card-wide health-summary-bar" id="health-summary-bar">
          <div class="health-dual-track">
            <div class="health-overall">
              <div class="health-track-heading">🤖 自動化處理狀態<span class="health-badge health-skip" id="health-overall-badge">—</span></div>
              <div class="health-overall-title" id="health-overall-title">尚未載入健檢報告</div>
              <div class="health-overall-sub">排程抓取、入庫、品管隔離、保護區與模型一致性檢核</div>
            </div>
            <div class="health-overall">
              <div class="health-track-heading">🔎 資料正確性檢核<span class="health-badge health-skip" id="health-audit-badge">—</span></div>
              <div class="health-overall-title" id="health-audit-title">尚未載入健檢報告</div>
              <div class="health-overall-sub">官方原始停測、上游異常隔離、真實颱風豪雨與唯讀舊表提示</div>
            </div>
          </div>
          <div class="health-kpis">
            <div class="health-kpi health-kpi-pass"><span class="health-kpi-label">通過 (PASS)</span><span class="health-kpi-value" id="health-count-pass">—</span></div>
            <div class="health-kpi health-kpi-warn"><span class="health-kpi-label">警告 (WARN)</span><span class="health-kpi-value" id="health-count-warn">—</span></div>
            <div class="health-kpi health-kpi-fail"><span class="health-kpi-label">異常 (FAIL)</span><span class="health-kpi-value" id="health-count-fail">—</span></div>
            <div class="health-kpi health-kpi-total"><span class="health-kpi-label">總檢查數</span><span class="health-kpi-value" id="health-count-total">—</span></div>
            <div class="health-kpi health-kpi-skip"><span class="health-kpi-label">略過 (SKIP)</span><span class="health-kpi-value" id="health-count-skip">—</span></div>
          </div>
          <div class="health-meta-row">
            <div><span class="health-meta-label">最後健檢時間</span><span class="health-meta-value" id="health-checked-at">—</span></div>
            <div><span class="health-meta-label">執行環境</span><span class="health-meta-value" id="health-runtime-env">—</span></div>
            <div><span class="health-meta-label">檢查執行耗時</span><span class="health-meta-value" id="health-duration">—</span></div>
          </div>
          <div class="health-warn-summary" id="health-warn-summary" hidden></div>
          <div class="health-skip-note" id="health-skip-note" hidden></div>
          <div class="health-unit-note">💡 單位說明：pp＝百分點（percentage points），例如蓄水率由 50% 變 40% 是下降 10 個百分點（10 pp），而非下降 10%。</div>
        </div>

        <div class="health-dims-grid" id="health-dimensions-grid"></div>

        <div id="health-filter-bar" role="group" aria-label="依檢查來源篩選"></div>
        <div id="health-details-list"></div>
      </div>
    </div><!-- /.view-stage -->
  </div><!-- /.shell -->
<div class="modal-backdrop" id="db-cell-modal" hidden>
  <div class="modal-card db-cell-card" role="dialog" aria-modal="true" aria-labelledby="db-cell-title">
    <h3 id="db-cell-title">🔎 儲存格內容</h3>
    <p class="note">唯讀檢視（內容無法編輯）。點擊背景或按 Esc 可關閉。</p>
    <pre class="terminal-box" id="db-cell-body"></pre>
    <div class="btn-row">
      <button type="button" class="btn-primary" id="db-cell-close">關閉</button>
    </div>
  </div>
</div>
<div class="modal-backdrop" id="pw-modal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="pw-title">
    <h3 id="pw-title">🔑 修改密碼</h3>
    <p class="note">請輸入目前密碼與新密碼；新密碼至少 10 碼，且需與確認欄一致。</p>
    <div class="form-grid">
      <div class="form-row">
        <label for="pw-current">目前密碼</label>
        <input type="password" id="pw-current" autocomplete="current-password" />
      </div>
      <div class="form-row">
        <label for="pw-new">新密碼（至少 10 碼）</label>
        <input type="password" id="pw-new" autocomplete="new-password" />
      </div>
      <div class="form-row">
        <label for="pw-confirm">確認新密碼</label>
        <input type="password" id="pw-confirm" autocomplete="new-password" />
      </div>
      <div class="msg-box" id="pw-msg"></div>
      <div class="btn-row">
        <button type="button" class="btn-primary" id="btn-save-pw">✅ 儲存新密碼</button>
        <button type="button" class="btn-secondary" id="btn-close-pw">取消</button>
      </div>
    </div>
  </div>
</div>

<div class="modal-backdrop" id="user-edit-modal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="ue-title">
    <h3 id="ue-title">編輯使用者</h3>
    <p class="note">調整顯示名稱、Email、角色與啟用狀態；填入新密碼即可一併重設（至少 10 碼）。</p>
    <div class="form-grid">
      <div class="form-row">
        <label for="ue-display">顯示名稱</label>
        <input type="text" id="ue-display" autocomplete="off" />
      </div>
      <div class="form-row">
        <label for="ue-email">Email</label>
        <input type="text" id="ue-email" autocomplete="off" />
      </div>
      <div class="form-row">
        <label for="ue-role">角色</label>
        <select id="ue-role">
          <option value="user">一般使用者（檢視結果與分析）</option>
          <option value="admin">管理人員（完整後台與系統管理）</option>
        </select>
      </div>
      <div class="form-row">
        <div class="check-row">
          <label><input type="checkbox" id="ue-active" checked /> 帳號啟用</label>
        </div>
      </div>
      <div class="form-row">
        <label for="ue-new-password">新密碼（留空＝不變更）</label>
        <input type="password" id="ue-new-password" autocomplete="new-password" />
      </div>
      <div class="form-row">
        <div class="check-row">
          <label><input type="checkbox" id="ue-must-change" /> 要求下次登入時變更密碼</label>
        </div>
      </div>
      <div class="msg-box" id="ue-msg"></div>
      <div class="btn-row">
        <button type="button" class="btn-primary" id="btn-save-user-edit">✅ 儲存變更</button>
        <button type="button" class="btn-secondary" id="btn-close-user-edit">取消</button>
      </div>
    </div>
  </div>
</div>
</div><!-- /.app -->

<script id="map-data" type="application/json">__MAP_DATA__</script>
<script>
function syncAppViewportHeight() {
  const h = Math.round((window.visualViewport && window.visualViewport.height) || window.innerHeight || 0);
  if (h > 0) document.documentElement.style.setProperty('--app-h', h + 'px');
}
syncAppViewportHeight();
window.addEventListener('resize', syncAppViewportHeight);
window.addEventListener('orientationchange', syncAppViewportHeight);
if (window.visualViewport) window.visualViewport.addEventListener('resize', syncAppViewportHeight);

const D = JSON.parse(document.getElementById('map-data').textContent);
const hasLeaflet = typeof window.L !== 'undefined';
if (!hasLeaflet) document.getElementById('offline-note').style.display = 'block';

let map, layers = {};
const PARK_COLORS = { hsinchu: '#8b1e2d', central: '#1d5b9b', southern: '#1b7a4f' };
const PARK_TAG = { hsinchu: '竹', central: '中', southern: '南' };
const PARK_SHORT = { hsinchu: '竹科（新竹基地）', central: '中科（台中園區）', southern: '南科（台南園區）' };
const PARK_WARN_KEY = { hsinchu: 'north', central: 'central', southern: 'south' };
let activeParkId = 'all';
const parkBoundsById = {};
let isProgrammaticMove = false;
let progMoveTimer = null;
let currentTab = 'ml';
let chartMode = 'drought2021';

function pctColor(pct) {
  if (pct === null || pct === undefined) return '#64748b';
  if (pct < 20) return '#b42318';
  if (pct < 35) return '#d97706';
  if (pct < 60) return '#1d5b9b';
  return '#1b7a4f';
}

/* 水利署五級燈號配色：1–4 藍燈、5–9 綠燈、10–14 黃燈、15–19 橘燈、20–25 紅燈
   （嚴格對齊 THESIS_SPEC.md 與 score_matrix_5x5.py::score_to_light） */
function lightOf(score) {
  if (score >= 20) return { label: '紅燈', cls: 'light-red', color: '#b42318' };
  if (score >= 15) return { label: '橘燈', cls: 'light-orange', color: '#ea580c' };
  if (score >= 10) return { label: '黃燈', cls: 'light-yellow', color: '#ca8a04' };
  if (score >= 5) return { label: '綠燈', cls: 'light-green', color: '#1b7a4f' };
  return { label: '藍燈', cls: 'light-blue', color: '#1d5b9b' };
}

/* 衝擊軸 I1–I5 → 五級燈號（I1 藍／I2 綠／I3 黃／I4 橘／I5 紅） */
const IMPACT_LIGHT_LABELS = ['藍燈', '綠燈', '黃燈', '橘燈', '紅燈'];
const IMPACT_LIGHT_CLS = ['light-blue', 'light-green', 'light-yellow', 'light-orange', 'light-red'];
const IMPACT_LIGHT_COLORS = ['#1d5b9b', '#1b7a4f', '#ca8a04', '#ea580c', '#b42318'];
function impactLight(level) {
  const i = Math.min(5, Math.max(1, Number(level) || 1));
  return { label: IMPACT_LIGHT_LABELS[i - 1], cls: IMPACT_LIGHT_CLS[i - 1], color: IMPACT_LIGHT_COLORS[i - 1] };
}

/* 所有 DB 文字一律經過 escHtml() 跳脫，確保無 XSS */
function escHtml(s) {
  if (s === null || s === undefined) return '';
  return String(s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

/* 專有名詞白話說明氣泡（純離線 Tippy 風格；零外部 CDN / 零外部 JS） */
function tipIcon(text) {
  return '<button type="button" class="info-tip" data-tip="' + escHtml(text) + '" aria-label="說明">i</button>';
}

/* ---------- 純離線 ⓘ 說明氣泡控制器（事件委派；零外部依賴） ---------- */
(function () {
  let tipAnchor = null;
  function tipPop() { return document.getElementById('tippy-pop'); }
  function hideTip() {
    const pop = tipPop();
    if (!pop) return;
    pop.classList.remove('show');
    pop.setAttribute('aria-hidden', 'true');
    tipAnchor = null;
  }
  function showTip(anchor) {
    const pop = tipPop();
    if (!pop || !anchor) return;
    const text = anchor.getAttribute('data-tip') || '';
    if (!text) return;
    pop.textContent = text;
    pop.classList.add('show');
    pop.setAttribute('aria-hidden', 'false');
    const r = anchor.getBoundingClientRect();
    const pw = pop.offsetWidth || 200;
    const ph = pop.offsetHeight || 40;
    const margin = 10;
    let left = r.left + r.width / 2 - pw / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - pw - margin));
    let top = r.bottom + 8;
    if (top + ph > window.innerHeight - margin) top = Math.max(margin, r.top - ph - 8);
    pop.style.left = Math.round(left) + 'px';
    pop.style.top = Math.round(top) + 'px';
    tipAnchor = anchor;
  }
  function tipFrom(target) {
    if (!target || !target.closest) return null;
    return target.closest('.info-tip[data-tip]');
  }
  document.addEventListener('mouseover', function (e) {
    const t = tipFrom(e.target);
    if (t) showTip(t);
  });
  document.addEventListener('focusin', function (e) {
    const t = tipFrom(e.target);
    if (t) showTip(t);
  });
  document.addEventListener('mouseout', function (e) {
    const t = tipFrom(e.target);
    if (!t || t !== tipAnchor) return;
    const rel = e.relatedTarget;
    if (rel && rel.closest && rel.closest('.info-tip') === t) return;
    hideTip();
  });
  document.addEventListener('focusout', function (e) {
    const t = tipFrom(e.target);
    if (t && t === tipAnchor) hideTip();
  });
  document.addEventListener('click', function (e) {
    const t = tipFrom(e.target);
    if (t) { e.preventDefault(); e.stopPropagation(); showTip(t); return; }
    hideTip();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' || e.key === 'Esc') hideTip();
  });
  window.addEventListener('scroll', hideTip, true);
  window.addEventListener('resize', hideTip);
})();

/* ---------- 右側資訊欄收合 / 展開（切換後自動 invalidateSize 避免地圖灰塊） ---------- */
(function () {
  const btn = document.getElementById('right-panel-toggle');
  const ws = document.getElementById('map-workspace');
  if (!btn || !ws) return;
  btn.addEventListener('click', function () {
    const collapsed = ws.classList.toggle('aside-collapsed');
    btn.textContent = collapsed ? '« 展開資訊' : '» 收合資訊';
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    setTimeout(function () {
      if (typeof map !== 'undefined' && map && typeof map.invalidateSize === 'function') map.invalidateSize();
    }, 220);
  });
})();

/* 僅允許 http:// 或 https:// 開頭之 URL（阻擋 javascript: 等 XSS 向量） */
function safeUrl(u) {
  if (!u) return null;
  const s = String(u).trim();
  return /^https?:\/\//i.test(s) ? s : null;
}

/* ISO 時間字串 → 台北時間（UTC+8）簡潔顯示 */
function fmtTaipei(s) {
  if (!s) return '—';
  const d = new Date(s);
  if (isNaN(d.getTime())) return String(s);
  const t = new Date(d.getTime() + 8 * 3600 * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${t.getUTCFullYear()}-${p(t.getUTCMonth() + 1)}-${p(t.getUTCDate())} ${p(t.getUTCHours())}:${p(t.getUTCMinutes())}`;
}

/* M2 真實評分：優先讀 risk.matrix_5x5_daily；該園區無 DB 紀錄時才降級 Phase 0 蓄水率估算 */
function riskOf(park) {
  const primary = (park.reservoirs && park.reservoirs[0]) || null;
  const pct = primary && primary.latest_storage_pct !== null && primary.latest_storage_pct !== undefined
    ? Number(primary.latest_storage_pct) : 80;
  const db = (D.matrix_5x5_latest || {})[park.park_id] || null;
  if (db) {
    const L = Number(db.likelihood_level) || 1;
    const I = Number(db.impact_level) || 1;
    return {
      park, primary, pct, db, h7: db.h7 || null, fallback: false,
      L, I, score: Number(db.risk_score) || (L * I),
      prob: db.prob_scarcity_pct, alertLight: db.alert_light,
      evidence: db.evidence_quote, sourceUrl: db.source_url,
      sourcePublishedAt: db.source_published_at, scoreDate: db.score_date,
      scorerModel: db.scorer_model, probModelVersion: db.prob_model_version
    };
  }
  const L = pct < 20 ? 5 : pct < 35 ? 4 : pct < 50 ? 3 : pct < 70 ? 2 : 1;
  const I = 1;
  return {
    park, primary, pct, db: null, h7: null, fallback: true,
    L, I, score: L * I, prob: null, alertLight: null, evidence: null,
    sourceUrl: null, sourcePublishedAt: null, scoreDate: null,
    scorerModel: null, probModelVersion: null
  };
}

/* ---------- 園區官方日用水量（國科會 G-1 用水量表） ---------- */
/* CMD → 「XX.XX 萬」；null / undefined / 非數值回「—」 */
function fmtWanCmd(cmd) {
  if (cmd === null || cmd === undefined || cmd === '' || isNaN(Number(cmd))) return '—';
  return (Number(cmd) / 10000).toFixed(2) + ' 萬';
}
/* CMD → 千分位整數字串 */
function fmtCmdInt(cmd) {
  if (cmd === null || cmd === undefined || cmd === '' || isNaN(Number(cmd))) return '—';
  return Math.round(Number(cmd)).toLocaleString('en-US');
}
/* 百分比（已為百分比數值時補 %） */
function fmtPctVal(v) {
  if (v === null || v === undefined || v === '' || isNaN(Number(v))) return '—';
  return Number(v).toFixed(2) + '%';
}
/* 取 D.park_water_usage；空物件或無 by_park 時回 null（呼叫端自行隱藏卡片） */
function parkWaterUsage() {
  const pw = (typeof D !== 'undefined' && D) ? (D.park_water_usage || {}) : {};
  if (!pw || !pw.by_park || typeof pw.by_park !== 'object') return null;
  if (!Object.keys(pw.by_park).length) return null;
  return pw;
}
/* 卡片底部來源列（URL 經 safeUrl 檢查、錨點經 escHtml 跳脫） */
function parkWaterSrcHtml(pw) {
  const u = safeUrl(pw && pw.source_url);
  const label = '國科會統計資料庫 G-1 用水量表 ↗';
  const link = u
    ? `<a href="${escHtml(u)}" target="_blank" rel="noopener noreferrer">${label}</a>`
    : escHtml(label.replace(' ↗', ''));
  const rel = (pw && pw.release_date) ? `｜發行日：${escHtml(pw.release_date)}` : '';
  return `資料來源：${link}${rel}｜每日排程同步`;
}

/* 全臺總覽：三大科學園區官方日用水量對照卡 */
function parkWaterCardAllHtml() {
  const pw = parkWaterUsage();
  if (!pw) return '';
  const defs = [
    { id: 'hsinchu', name: '竹科' },
    { id: 'central', name: '中科' },
    { id: 'southern', name: '南科' }
  ];
  const rows = [];
  let sumMain = 0, sumTotal = 0, sumRec = 0, hasMain = false, hasTotal = false;
  for (const d of defs) {
    const pk = pw.by_park[d.id];
    if (!pk) {
      rows.push(`<tr><td>${escHtml(d.name)}</td><td class="num">—</td><td class="num">—</td><td class="num">—</td></tr>`);
      continue;
    }
    const main = Number(pk.latest_main_cmd);
    const total = Number(pk.latest_total_cmd);
    const rec = Number(pk.latest_reclaimed_cmd);
    if (!isNaN(main)) { sumMain += main; hasMain = true; }
    if (!isNaN(total)) { sumTotal += total; hasTotal = true; }
    if (!isNaN(rec)) sumRec += rec;
    rows.push(`<tr>
      <td>${escHtml(d.name)}</td>
      <td class="num">${escHtml(fmtWanCmd(pk.latest_main_cmd))}</td>
      <td class="num">${escHtml(fmtWanCmd(pk.latest_total_cmd))}</td>
      <td class="num">${escHtml(fmtPctVal(pk.latest_reclaimed_pct))}</td>
    </tr>`);
  }
  const totalPct = (hasTotal && sumTotal > 0) ? (sumRec / sumTotal * 100).toFixed(2) + '%' : '—';
  const totalRow = `<tr class="water-total">
    <td>合計</td>
    <td class="num">${hasMain ? escHtml(fmtWanCmd(sumMain)) : '—'}</td>
    <td class="num">${hasTotal ? escHtml(fmtWanCmd(sumTotal)) : '—'}</td>
    <td class="num">${escHtml(totalPct)}</td>
  </tr>`;
  return `<div class="sub-card water-usage-card">
    <div class="water-card-head">
      <div class="sub-title water-card-title">💧 三大科學園區官方日用水量</div>
      <span class="badge b-accent">${escHtml(pw.latest_roc_label || '—')}</span>
      ${tipIcon('單位 CMD＝公噸/日。此為實際日用水量（含再生水），與水利署核定計畫上限（三區合計約 131 萬 CMD）不同；X 基地重複列已排除。')}
    </div>
    <div class="water-tbl-wrap">
      <table class="water-tbl">
        <thead><tr><th>園區</th><th class="num">主基地（萬噸/日）</th><th class="num">全轄區（萬噸/日）</th><th class="num">再生水占比</th></tr></thead>
        <tbody>${rows.join('')}${totalRow}</tbody>
      </table>
    </div>
    <div class="water-src-line">${parkWaterSrcHtml(pw)}</div>
  </div>`;
}

/* 單一園區：官方日用水量與再生水結構卡 */
function parkWaterCardSingleHtml(parkId) {
  const pw = parkWaterUsage();
  if (!pw) return '';
  const pk = pw.by_park[parkId];
  if (!pk) return '';
  const mainName = pk.main_site_name || '主基地';

  let reclaimLine = '';
  const rec = pk.latest_reclaimed_cmd;
  if (rec !== null && rec !== undefined && rec !== '' && !isNaN(Number(rec))) {
    let t = `再生水：${escHtml(fmtCmdInt(rec))} CMD（占全轄 ${escHtml(fmtPctVal(pk.latest_reclaimed_pct))}`;
    const mrec = Number(pk.main_reclaimed_cmd);
    if (!isNaN(mrec) && mrec > 0) t += `；主基地 ${escHtml(fmtPctVal(pk.main_reclaimed_pct))}`;
    t += '）';
    reclaimLine = `<div class="water-reclaim-line">${t}</div>`;
  }

  const note = pk.reclaimed_note
    ? `<div class="water-reclaim-note">官方註記：${escHtml(pk.reclaimed_note)}</div>` : '';

  const ya = Array.isArray(pk.yearly_avg)
    ? pk.yearly_avg.slice().sort((a, b) => (Number(a.ad_year) || 0) - (Number(b.ad_year) || 0))
    : [];
  const trend = ya.map(y => {
    const m = Number(y.months) || 0;
    const suffix = (m > 0 && m < 12) ? `(1–${m}月)` : '';
    return `${escHtml(y.roc_year)}年${suffix} ${escHtml(fmtWanCmd(y.total_avg_cmd))}`;
  }).join(' → ');
  const trendLine = trend ? `<div class="water-trend-line">歷年全轄日均：${trend}</div>` : '';

  return `<div class="sub-card water-usage-card">
    <div class="water-card-head">
      <div class="sub-title water-card-title">💧 官方日用水量與再生水結構</div>
      <span class="badge b-accent">${escHtml(pw.latest_roc_label || '—')}</span>
      ${tipIcon('單位 CMD＝公噸/日。此為實際日用水量（含再生水），與水利署核定計畫上限（三區合計約 131 萬 CMD）不同；X 基地重複列已排除。')}
    </div>
    <div class="kv-grid">
      <div class="kv">
        <span class="kv-k">全轄區日均</span>
        <span class="kv-v">${escHtml(fmtWanCmd(pk.latest_total_cmd))} CMD<br/><span class="kv-sub">${escHtml(fmtCmdInt(pk.latest_total_cmd))} CMD</span></span>
      </div>
      <div class="kv">
        <span class="kv-k">主基地（${escHtml(mainName)}）</span>
        <span class="kv-v">${escHtml(fmtWanCmd(pk.latest_main_cmd))} CMD<br/><span class="kv-sub">${escHtml(fmtCmdInt(pk.latest_main_cmd))} CMD</span></span>
      </div>
    </div>
    ${reclaimLine}
    ${note}
    ${trendLine}
    <div class="water-src-line">${parkWaterSrcHtml(pw)}</div>
  </div>`;
}

function buildMatrix(hits, simCell) {
  const grid = document.getElementById('matrix-grid');
  const map2 = new Map();
  hits.forEach(h => {
    const k = `${h.L}-${h.I}`;
    if (!map2.has(k)) map2.set(k, { L: h.L, I: h.I, tags: [] });
    const cell = map2.get(k);
    if (h.tag && cell.tags.indexOf(h.tag) === -1) cell.tags.push(h.tag);
  });
  let html = '<div class="mx-hdr"></div>';
  for (let i = 1; i <= 5; i++) html += `<div class="mx-hdr">I${i}</div>`;
  for (let l = 5; l >= 1; l--) {
    html += `<div class="mx-hdr">L${l}</div>`;
    for (let i = 1; i <= 5; i++) {
      const score = l * i;
      const bg = score >= 20 ? '#b42318' : score >= 15 ? '#ea580c' : score >= 10 ? '#ca8a04' : score >= 5 ? '#1b7a4f' : '#1d5b9b';
      const hit = map2.get(`${l}-${i}`);
      const hasTags = !!(hit && hit.tags.length);
      const isSim = !!(simCell && simCell.L === l && simCell.I === i);
      const cls = ' mx-cell' + (hit ? ' hit' : '') + (hasTags ? ' has-tags' : '') + (isSim ? ' sim-cell' : '');
      const tags = hasTags
        ? `<span class="mx-tags">${hit.tags.map(t => `<b>${escHtml(t)}</b>`).join('')}</span>` : '';
      const tip = `L${l} × I${i} = ${score}${hit ? '（命中）' : ''}${isSim ? '（模擬情境）' : ''}`;
      const hitInk = score >= 10 && score < 20 ? '#111827' : '#fff';
      html += `<div class="${cls}" style="--risk-color:${bg};--hit-ink:${hitInk}" title="${tip}"><span class="mx-score">${score}</span>${tags}</div>`;
    }
  }
  grid.innerHTML = html;
}

function reservoirCardsHtml(parks) {
  return parks.flatMap(p => p.reservoirs).map(r => {
    const pct = r.latest_storage_pct;
    const c = pctColor(pct);
    const hasWarn = (r.db_out_of_range > 0) || (r.db_single_day_jumps > 0);
    return `<div class="res-card" style="border-left-color:${PARK_COLORS[r.park_id]}">
      <div class="res-top">
        <div><strong>${r.name}</strong> <span style="font-size:11px;color:var(--muted);">[${r.station_no}] ${r.role}</span></div>
        <div class="res-pct" style="color:${c}">${pct !== null && pct !== undefined ? Number(pct).toFixed(1) + '%' : '—'}</div>
      </div>
      <div class="bar-bg"><div class="bar-fill" style="width:${Math.min(100, Math.max(0, pct ?? 0))}%; background:${c};"></div></div>
      <div class="meta-line">
        有效蓄水量：${r.latest_effective_storage ?? '—'} / ${r.latest_effective_capacity ?? '—'} 萬 m³（${r.latest_date ?? '—'}）<br/>
        舊表稽核：時間錯位 <strong>${r.db_obs_mismatch ?? '—'}</strong>｜單日跳變 <strong>${r.db_single_day_jumps ?? 0}</strong>｜超界 <strong style="color:${(r.db_out_of_range||0)>0?'#b42318':'inherit'}">${r.db_out_of_range ?? 0}</strong>
        ${hasWarn ? ' <span class="badge b-danger">須過 6 道閘門</span>' : ''}
      </div>
    </div>`;
  }).join('');
}

function stationRows(parks) {
  const seen = new Set();
  const rows = [];
  parks.forEach(p => p.reservoirs.forEach(r => {
    (r.paired_cwa_stations || []).forEach(s => {
      if (!seen.has(s.stno)) { seen.add(s.stno); rows.push(s); }
    });
  }));
  rows.sort((a, b) => a.distance_km - b.distance_km);
  return rows;
}

function stationRowsHtml(rows) {
  return rows.map(s =>
    `<tr><td><code>${s.stno}</code></td><td>${s.stname}</td>` +
    `<td>${s.station_class === 'rain_only' ? '<span class="badge b-ok">雨量</span>' : '<span class="badge b-blue">氣象</span>'}</td>` +
    `<td>${s.opened_year ?? '—'}</td><td>${s.distance_km}</td></tr>`
  ).join('');
}

/* ================================================================
   v3 純離線互動 SVG 時序圖（自繪 SVG，零 CDN／零外部依賴）
   ================================================================ */
const CHART_W = 348, CHART_H = 168;
const CHART_PL = 30, CHART_PR = 10, CHART_PT = 10, CHART_PB = 22;
const CHART_IW = CHART_W - CHART_PL - CHART_PR;   /* 308 */
const CHART_IH = CHART_H - CHART_PT - CHART_PB;   /* 136 */

const CHART_COLOR = {
  actual: '#161b22',
  pred: '#8b1e2d',
  alert: '#ea580c',
  grid: '#e5e7eb',
  axis: '#9aa3af'
};

function numOrNull(v) {
  if (v === null || v === undefined) return null;
  const s = String(v).trim();
  if (s === '') return null;
  const n = Number(s);
  return isFinite(n) ? n : null;
}

/* Y 軸固定 0%–100% 量尺 */
function chartY(v) {
  const n = Number(v);
  if (!isFinite(n)) return NaN;
  const c = Math.max(0, Math.min(100, n));
  return CHART_PT + CHART_IH * (1 - c / 100);
}
function chartX(i, n) {
  if (!n || n <= 1) return CHART_PL + CHART_IW / 2;
  return CHART_PL + (CHART_IW * i) / (n - 1);
}
function svgPolyline(pts) {
  return pts.map((p, i) => (i === 0 ? 'M' : 'L') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' ');
}
function svgText(x, y, s, anchor, size, fill, weight) {
  const a = anchor || 'middle';
  const fs = size || 8;
  const fl = fill || CHART_COLOR.axis;
  const w = weight ? ' font-weight="' + weight + '"' : '';
  return '<text x="' + x + '" y="' + y + '" text-anchor="' + a + '" font-size="' + fs + '" fill="' + fl + '"' + w + '>' + escHtml(s) + '</text>';
}

/* 0 / 30 / 60 / 100 格線；30% 為警戒水平點線 */
function svgGrid() {
  return [0, 30, 60, 100].map(v => {
    const y = chartY(v);
    const isAlert = v === 30;
    const line = '<line x1="' + CHART_PL + '" y1="' + y.toFixed(1) + '" x2="' + (CHART_W - CHART_PR) + '" y2="' + y.toFixed(1) +
      '" stroke="' + (isAlert ? CHART_COLOR.alert : CHART_COLOR.grid) + '" stroke-width="' + (isAlert ? 1.2 : 1) + '"' +
      (isAlert ? ' stroke-dasharray="4,3"' : '') + '/>';
    const lbl = svgText(CHART_PL - 4, y + 3, v + '%', 'end', 8, isAlert ? CHART_COLOR.alert : CHART_COLOR.axis, isAlert ? '700' : '');
    const tag = isAlert ? svgText(CHART_W - CHART_PR - 1, y - 3.5, '30% 警戒', 'end', 7.5, CHART_COLOR.alert, '700') : '';
    return line + lbl + tag;
  }).join('');
}
function svgFrame() {
  return '<rect x="' + CHART_PL + '" y="' + CHART_PT + '" width="' + CHART_IW + '" height="' + CHART_IH +
    '" fill="none" stroke="#eef0f4" stroke-width="1"/>' + svgGrid();
}
function chartLegendHtml(items) {
  return '<div class="chart-legend">' + items.map(it =>
    '<span><i class="lg" style="border-top-color:' + it.c + ';' + (it.dash ? 'border-top-style:dashed;' : '') + '"></i>' + escHtml(it.t) + '</span>'
  ).join('') + '</div>';
}

/* 自動探測回測預測欄位（pred_lstm_h14 / lstm_h14 / pred_h14 …） */
function detectBacktestPredKey(rows) {
  const keys = new Set();
  rows.forEach(r => { if (r && typeof r === 'object') Object.keys(r).forEach(k => keys.add(k)); });
  const prefer = ['pred_lstm_h14', 'lstm_h14', 'pred_h14', 'pred_lstm_h7', 'pred_lstm'];
  const extra = [];
  keys.forEach(k => { if (/^pred.*lstm/i.test(k) && prefer.indexOf(k) < 0) extra.push(k); });
  const all = prefer.filter(k => keys.has(k)).concat(extra);
  let best = null, bestN = 0;
  all.forEach(k => {
    let n = 0;
    for (let i = 0; i < rows.length; i++) {
      const v = rows[i] ? rows[i][k] : null;
      if (numOrNull(v) !== null) n++;
    }
    if (n > bestN) { bestN = n; best = k; }
  });
  return bestN > 0 ? best : (all[0] || null);
}

/* ---------- 模式一：2021 百年大旱回測 ---------- */
function buildSvgDrought2021(parkId, bundle) {
  const bt = (bundle.backtest_2021 || {})[parkId];
  const rows = (bt && Array.isArray(bt.rows)) ? bt.rows.filter(r => r && typeof r === 'object') : [];
  if (!rows.length) return '';
  const n = rows.length;
  const predKey = detectBacktestPredKey(rows);

  const actualPts = [], predPts = [];
  rows.forEach((r, i) => {
    const x = chartX(i, n);
    const a = numOrNull(r.actual);
    if (a !== null) actualPts.push([x, chartY(a)]);
    const p = predKey ? numOrNull(r[predKey]) : null;
    if (p !== null) predPts.push([x, chartY(p)]);
  });
  if (!actualPts.length && !predPts.length) return '';

  const byIdx = new Map();
  rows.forEach((r, i) => byIdx.set(i, r));

  const keyIdx = new Set();
  for (let i = 0; i < n; i += 10) keyIdx.add(i);
  keyIdx.add(0); keyIdx.add(n - 1);

  const warnIdx = new Set();
  rows.forEach((r, i) => {
    const w = (r && r.warnings !== undefined && r.warnings !== null) ? String(r.warnings).trim() : '';
    if (w !== '') warnIdx.add(i);
  });
  warnIdx.forEach(i => keyIdx.add(i));

  const mkTip = (r) => {
    const a = numOrNull(r.actual);
    const p = predKey ? numOrNull(r[predKey]) : null;
    return (r.date || '') + '｜實際 ' + (a === null ? '—' : a.toFixed(1) + '%') +
      '｜預測 ' + (p === null ? '—' : p.toFixed(1) + '%');
  };

  let hover = '';
  keyIdx.forEach(i => {
    const r = byIdx.get(i);
    if (!r) return;
    const x = chartX(i, n);
    const a = numOrNull(r.actual);
    const p = predKey ? numOrNull(r[predKey]) : null;
    const tip = '<title>' + escHtml(mkTip(r)) + '</title>';
    if (a !== null) hover += '<circle cx="' + x.toFixed(1) + '" cy="' + chartY(a).toFixed(1) + '" r="4.5" fill="transparent">' + tip + '</circle>';
    if (p !== null) hover += '<circle cx="' + x.toFixed(1) + '" cy="' + chartY(p).toFixed(1) + '" r="4.5" fill="transparent">' + tip + '</circle>';
  });

  let warns = '';
  warnIdx.forEach(i => {
    const r = byIdx.get(i);
    if (!r) return;
    const a = numOrNull(r.actual);
    const y = a === null ? chartY(30) : chartY(a);
    const x = chartX(i, n);
    const txt = (r.date || '') + '｜預警：' + String(r.warnings).trim();
    warns += '<circle cx="' + x.toFixed(1) + '" cy="' + y.toFixed(1) + '" r="2.6" fill="' + CHART_COLOR.alert +
      '" stroke="#fff" stroke-width="0.8"><title>' + escHtml(txt) + '</title></circle>';
  });

  const pathActual = actualPts.length
    ? '<path d="' + svgPolyline(actualPts) + '" fill="none" stroke="' + CHART_COLOR.actual + '" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>' : '';
  const pathPred = predPts.length
    ? '<path d="' + svgPolyline(predPts) + '" fill="none" stroke="' + CHART_COLOR.pred + '" stroke-width="1.4" stroke-dasharray="4,2" stroke-linejoin="round" stroke-linecap="round"/>' : '';

  const xLabels = svgText(CHART_PL, CHART_H - 5, rows[0].date || '', 'start', 7.5) +
    svgText(CHART_W - CHART_PR, CHART_H - 5, rows[n - 1].date || '', 'end', 7.5);

  const legend = chartLegendHtml([
    { c: CHART_COLOR.actual, t: '實際蓄水率（實測）' },
    { c: CHART_COLOR.pred, t: 'LSTM h14 回測預測', dash: true },
    { c: CHART_COLOR.alert, t: '預警發生日' }
  ]);

  return '<svg viewBox="0 0 ' + CHART_W + ' ' + CHART_H + '" style="width:100%;height:auto;" role="img" aria-label="2021 百年大旱回測時序圖">' +
    svgFrame() + pathActual + pathPred + warns + hover + xLabels + '</svg>' + legend +
    '<div class="chart-note">回測資料：data/research/v3_20261227/models/backtest_2021/' + escHtml(parkId) +
    '.csv（' + n + ' 天）｜預測欄位自動探測：<code>' + escHtml(predKey || '—') + '</code></div>';
}

/* ---------- 模式二：近期實測＋未來 7/14 天推論 ---------- */
function buildSvgLatest(parkId, bundle) {
  const lf = (((bundle.experiment3_probability || {}).latest_forecast) || {})[parkId];
  const recent = (lf && Array.isArray(lf.recent_actual_30d)) ? lf.recent_actual_30d.filter(r => r && typeof r === 'object') : [];
  const fcAll = (lf && Array.isArray(lf.forecast)) ? lf.forecast.filter(r => r && typeof r === 'object') : [];
  if (!recent.length && !fcAll.length) return '';

  const xs = [];
  recent.forEach(r => { const d = r.date || ''; if (d && xs.indexOf(d) < 0) xs.push(d); });
  const fcByDate = {};
  fcAll.forEach(f => {
    const d = f.target_date || '';
    if (!d) return;
    if (!fcByDate[d]) fcByDate[d] = [];
    fcByDate[d].push(f);
  });
  const fcDates = Object.keys(fcByDate).filter(d => xs.indexOf(d) < 0);
  const total = xs.length + fcDates.length;
  if (total < 2) return '';

  const xOf = (d) => {
    const i = xs.indexOf(d);
    return chartX(i >= 0 ? i : xs.length + fcDates.indexOf(d), total);
  };

  const actualPts = [];
  recent.forEach(r => {
    const a = numOrNull(r.actual);
    const d = r.date || '';
    if (a === null || !d || xs.indexOf(d) < 0) return;
    actualPts.push({ x: xOf(d), y: chartY(a), row: r });
  });

  const pickPrimary = (arr) => {
    let p = arr.find(f => String(f.model || '').toLowerCase().indexOf('lstm') >= 0);
    if (!p) p = arr.find(f => String(f.model || '').toLowerCase().indexOf('ridge') >= 0);
    return p || arr[0];
  };

  const fcPts = [];
  fcDates.forEach(d => {
    const prim = pickPrimary(fcByDate[d]);
    const pv = numOrNull(prim.pred);
    if (pv === null) return;
    fcPts.push({ x: xOf(d), y: chartY(pv), f: prim, all: fcByDate[d], date: d });
  });
  if (!actualPts.length && !fcPts.length) return '';

  let errBars = '', errDots = '', fcHover = '';
  fcPts.forEach(pt => {
    const f = pt.f;
    const lo = numOrNull(f.lower_1sigma);
    const hi = numOrNull(f.upper_1sigma);
    if (lo !== null && hi !== null) {
      errBars += '<line x1="' + pt.x.toFixed(1) + '" y1="' + chartY(lo).toFixed(1) + '" x2="' + pt.x.toFixed(1) +
        '" y2="' + chartY(hi).toFixed(1) + '" stroke="#64748b" stroke-width="1" stroke-dasharray="2,2"/>';
      errDots += '<circle cx="' + pt.x.toFixed(1) + '" cy="' + chartY(lo).toFixed(1) + '" r="1.8" fill="#fff" stroke="#64748b" stroke-width="1"/>' +
        '<circle cx="' + pt.x.toFixed(1) + '" cy="' + chartY(hi).toFixed(1) + '" r="1.8" fill="#fff" stroke="#64748b" stroke-width="1"/>';
    }
    const prob = numOrNull(f.prob_lt30_pct);
    const ridge = pt.all.find(x => String(x.model || '').toLowerCase().indexOf('ridge') >= 0);
    const rv = ridge ? numOrNull(ridge.pred) : null;
    const rp = ridge ? numOrNull(ridge.prob_lt30_pct) : null;
    const tip = pt.date + '｜' + (f.model || '—') + ' h' + (f.horizon || '—') +
      ' 預測 ' + (numOrNull(f.pred) === null ? '—' : Number(f.pred).toFixed(1) + '%') +
      '｜±1σ ' + (lo === null ? '—' : lo.toFixed(1) + '%') + '～' + (hi === null ? '—' : hi.toFixed(1) + '%') +
      '｜P(<30%) ' + (prob === null ? '—' : prob.toFixed(1) + '%') +
      (rv === null ? '' : '｜Ridge ' + rv.toFixed(1) + '%（P ' + (rp === null ? '—' : rp.toFixed(1) + '%') + '）');
    fcHover += '<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) + '" r="5" fill="transparent"><title>' + escHtml(tip) + '</title></circle>';
    fcHover += '<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) + '" r="2.4" fill="' + CHART_COLOR.pred + '"/>';
  });

  const combo = actualPts.map(p => [p.x, p.y]).concat(fcPts.map(p => [p.x, p.y]));
  const pathCombo = combo.length
    ? '<path d="' + svgPolyline(combo) + '" fill="none" stroke="' + CHART_COLOR.pred + '" stroke-width="1.5" stroke-dasharray="4,2" stroke-linejoin="round" stroke-linecap="round"/>' : '';
  const pathActual = actualPts.length
    ? '<path d="' + svgPolyline(actualPts.map(p => [p.x, p.y])) + '" fill="none" stroke="' + CHART_COLOR.actual + '" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>' : '';

  let actHover = '';
  actualPts.forEach((p, i) => {
    if (i % 5 !== 0 && i !== actualPts.length - 1) return;
    const r = p.row;
    const a = numOrNull(r.actual);
    const tip = (r.date || '') + '｜實際 ' + (a === null ? '—' : a.toFixed(1) + '%');
    actHover += '<circle cx="' + p.x.toFixed(1) + '" cy="' + p.y.toFixed(1) + '" r="4.5" fill="transparent"><title>' + escHtml(tip) + '</title></circle>';
  });

  const origin = lf.origin_date ? svgText(CHART_W - CHART_PR, CHART_PT + 6, '基準日 ' + lf.origin_date, 'end', 7.5, CHART_COLOR.axis) : '';
  const xLabels = svgText(CHART_PL, CHART_H - 5, xs[0] || '', 'start', 7.5) +
    svgText(CHART_W - CHART_PR, CHART_H - 5, (fcDates[fcDates.length - 1] || xs[xs.length - 1] || ''), 'end', 7.5);

  const legend = chartLegendHtml([
    { c: CHART_COLOR.actual, t: '近 30 日實測蓄水率' },
    { c: CHART_COLOR.pred, t: '未來 h7／h14 預測', dash: true },
    { c: '#64748b', t: '±1σ 誤差區間', dash: true },
    { c: CHART_COLOR.alert, t: '30% 警戒水平', dash: true }
  ]);

  return '<svg viewBox="0 0 ' + CHART_W + ' ' + CHART_H + '" style="width:100%;height:auto;" role="img" aria-label="近期實測與未來推論時序圖">' +
    svgFrame() + errBars + errDots + pathActual + pathCombo + actHover + fcHover + origin + xLabels + '</svg>' + legend +
    '<div class="chart-note">推論基準日：' + escHtml(lf.origin_date || '—') + '｜實測 ' + actualPts.length + ' 天｜推論點 ' + fcPts.length +
    ' 個（h7／h14）｜P(&lt;30%) 為機率模型輸出</div>';
}

/* 對外統一的圖表入口（無資料時回傳空字串） */
function buildSvgChart(parkId, mode) {
  const bundle = (D && D.v3_bundle) ? D.v3_bundle : {};
  if (mode === 'latest') return buildSvgLatest(parkId, bundle);
  return buildSvgDrought2021(parkId, bundle);
}

/* ================================================================
   v3 三園區模型績效 / 選擇偏誤 / 機率校準 / 消融亮點
   ================================================================ */
const V3_MODELS = [
  ['persistence', '持續性基準 Persistence'],
  ['ridge', 'Ridge'],
  ['random_forest', 'Random Forest'],
  ['lstm', 'LSTM']
];

function v3ParkBundle(parkId) {
  const b = (D && D.v3_bundle) ? D.v3_bundle : {};
  const p = (((b.experiment1_retrain) || {}).parks || {})[parkId];
  return (p && typeof p === 'object') ? p : null;
}
function fmtPp(v, digits) {
  const n = numOrNull(v);
  if (n === null) return '—';
  return n.toFixed(digits === undefined ? 2 : digits);
}
function fmtFracPct(v) {
  const n = numOrNull(v);
  if (n === null) return '—';
  return (n * 100).toFixed(1) + '%';
}

/* 四模型 × h7/h14 績效表（單位一律 pp） */
function v3PerfTableHtml(parkId) {
  const p = v3ParkBundle(parkId);
  if (!p) return '<div class="empty-note">暫無該模式資料</div>';
  const hz = p.horizons || {};
  let body = '';
  ['7', '14'].forEach(h => {
    const hh = hz[h] || {};
    const models = hh.models || {};
    const hTest = numOrNull(hh.n_test);
    V3_MODELS.forEach(md => {
      const m = models[md[0]] || null;
      const val = (m && m.val) ? m.val : null;
      const te = (m && m.test) ? m.test : null;
      const valR = val ? numOrNull(val.rmse_pp) : null;
      const testR = te ? numOrNull(te.rmse_pp) : null;
      const testM = te ? numOrNull(te.mae_pp) : null;
      const nT = te ? numOrNull(te.n) : null;
      const n = nT === null ? hTest : nT;
      const small = (n !== null && n < 30);
      body += '<tr>' +
        '<td><strong>h' + escHtml(h) + '</strong></td>' +
        '<td>' + escHtml(md[1]) + '</td>' +
        '<td>' + escHtml(fmtPp(valR)) + '</td>' +
        '<td>' + escHtml(fmtPp(testR)) + '</td>' +
        '<td>' + escHtml(fmtPp(testM)) + '</td>' +
        '<td>' + (n === null ? '—' : escHtml(n)) + (small ? ' <span class="badge b-warn">小樣本</span>' : '') + '</td>' +
        '</tr>';
    });
  });
  if (!body) return '<div class="empty-note">暫無該模式資料</div>';
  return '<table class="v3-mini-table">' +
    '<thead><tr><th>視窗</th><th>模型</th><th>val RMSE (pp)</th><th>test RMSE (pp)</th><th>test MAE (pp)</th><th>n_test</th></tr></thead>' +
    '<tbody>' + body + '</tbody></table>' +
    '<div class="chart-note">單位一律為百分點 (pp)，即蓄水率百分點之誤差絕對值；非比例式指標。n_test &lt; 30 者標示「小樣本」。</div>';
}

/* 選擇偏誤：測試可用日 vs 總日數 */
function v3BiasHtml(parkId) {
  const p = v3ParkBundle(parkId);
  const sb = (p && Array.isArray(p.selection_bias)) ? p.selection_bias : [];
  if (!sb.length) return '<div class="empty-note">暫無選擇偏誤統計。</div>';
  let body = '';
  sb.forEach(s => {
    const total = numOrNull(s.n_test_days);
    const avail = numOrNull(s.n_available);
    const excl = numOrNull(s.n_excluded);
    const share = (total && avail !== null) ? (avail / total * 100) : null;
    body += '<tr>' +
      '<td><strong>h' + escHtml(s.horizon) + '</strong></td>' +
      '<td>' + (avail === null ? '—' : escHtml(avail)) + ' / ' + (total === null ? '—' : escHtml(total)) +
        (share === null ? '' : '<span class="kv-sub">（' + share.toFixed(1) + '%）</span>') + '</td>' +
      '<td>' + (excl === null ? '—' : escHtml(excl)) + '</td>' +
      '<td>' + escHtml(fmtPp(s.median_storage_available_pp)) + '</td>' +
      '<td>' + escHtml(fmtPp(s.median_storage_excluded_pp)) + '</td>' +
      '<td>' + escHtml(fmtFracPct(s.pct_available_below_30pct)) + '</td>' +
      '<td>' + escHtml(fmtFracPct(s.pct_excluded_below_30pct)) + '</td>' +
      '</tr>';
  });
  return '<table class="v3-mini-table">' +
    '<thead><tr><th>視窗</th><th>測試可用日 / 總日數</th><th>排除日</th><th>可用中位蓄水率 (pp)</th><th>排除中位蓄水率 (pp)</th><th>可用 &lt;30% 比例</th><th>排除 &lt;30% 比例</th></tr></thead>' +
    '<tbody>' + body + '</tbody></table>' +
    '<div class="chart-note">選擇偏誤：低蓄水日較易因特徵缺值而被排除，故測試集偏向高蓄水情境；「&lt;30% 比例」原始值為比例，表中已 ×100 呈現為 %。</div>';
}

/* 機率校準：Brier Score / ROC-AUC */
function v3CalibrationHtml(parkId) {
  const b = (D && D.v3_bundle) ? D.v3_bundle : {};
  const cal = ((((b.experiment3_probability) || {}).calibration) || {})[parkId];
  if (!cal || typeof cal !== 'object') return '<div class="empty-note">暫無機率校準資料。</div>';
  let body = '';
  ['7', '14'].forEach(h => {
    const hm = cal[h] || {};
    Object.keys(hm).forEach(mk => {
      const c = hm[mk] || {};
      const v = c.val || {};
      const brier = numOrNull(v.brier_score);
      const auc = numOrNull(v.roc_auc);
      const aucHtml = (auc === null)
        ? '<span class="badge b-warn">單一類別</span>'
        : escHtml(auc.toFixed(4));
      body += '<tr>' +
        '<td><strong>h' + escHtml(h) + '</strong></td>' +
        '<td>' + escHtml(mk) + '</td>' +
        '<td>' + (brier === null ? '—' : escHtml(brier.toFixed(6))) + '</td>' +
        '<td>' + aucHtml + '</td>' +
        '<td>' + (v.n === undefined || v.n === null ? '—' : escHtml(v.n)) + '</td>' +
        '<td>' + escHtml(fmtFracPct(v.observed_below30_rate)) + '</td>' +
        '<td>' + (numOrNull(v.mean_prob_lt30_pct) === null ? '—' : escHtml(Number(v.mean_prob_lt30_pct).toFixed(3)) + '%') + '</td>' +
        '</tr>';
    });
  });
  if (!body) return '<div class="empty-note">暫無機率校準資料。</div>';
  return '<table class="v3-mini-table">' +
    '<thead><tr><th>視窗</th><th>模型</th><th>Brier Score</th><th>ROC-AUC</th><th>n</th><th>觀測低於30%比例</th><th>平均預測 P(&lt;30%)</th></tr></thead>' +
    '<tbody>' + body + '</tbody></table>' +
    '<div class="chart-note">ROC-AUC 為 null 代表驗證集僅含單一類別事件（無正負樣本可分），以「單一類別」標示；Brier Score 越小越佳。</div>';
}

/* 寶二三大消融摘要：v2 vs v3_iso011 vs v3_repaired */
function v3AblationHtml() {
  const b = (D && D.v3_bundle) ? D.v3_bundle : {};
  const abl = (b.experiment2_ablations || {});
  const cont = abl.contamination_2021_01_22 || {};
  const variants = [
    ['v2_raw', 'v2 原始（含污染）'],
    ['v3_iso011', 'v3 隔離 01/01 起'],
    ['v3_repaired', 'v3 隔離＋補值修復']
  ];
  let body = '';
  variants.forEach(vt => {
    const data = cont[vt[0]];
    if (!data || typeof data !== 'object') return;
    ['7', '14'].forEach(h => {
      const hh = data[h] || {};
      const models = hh.models || {};
      ['ridge', 'lstm'].forEach(mk => {
        const m = models[mk] || null;
        const val = (m && m.val) ? m.val : null;
        const te = (m && m.test) ? m.test : null;
        const nT = te ? numOrNull(te.n) : null;
        const n = nT === null ? numOrNull(hh.n_test) : nT;
        const small = (n !== null && n < 30);
        body += '<tr>' +
          '<td><strong>' + escHtml(vt[1]) + '</strong></td>' +
          '<td>h' + escHtml(h) + '</td>' +
          '<td>' + escHtml(mk) + '</td>' +
          '<td>' + escHtml(fmtPp(val ? val.rmse_pp : null)) + '</td>' +
          '<td>' + escHtml(fmtPp(te ? te.rmse_pp : null)) + '</td>' +
          '<td>' + escHtml(fmtPp(te ? te.mae_pp : null)) + '</td>' +
          '<td>' + (n === null ? '—' : escHtml(n)) + (small ? ' <span class="badge b-warn">小樣本</span>' : '') + '</td>' +
          '</tr>';
      });
    });
  });
  if (!body) return '<div class="empty-note">暫無消融實驗資料。</div>';
  const cw = Array.isArray(abl.contaminated_window) ? abl.contaminated_window.join(' ~ ') : '—';
  const rp = numOrNull(abl.repaired_points);
  return '<table class="v3-mini-table">' +
    '<thead><tr><th>實驗變體</th><th>視窗</th><th>模型</th><th>val RMSE (pp)</th><th>test RMSE (pp)</th><th>test MAE (pp)</th><th>n_test</th></tr></thead>' +
    '<tbody>' + body + '</tbody></table>' +
    '<div class="chart-note">污染區間：' + escHtml(cw) + '｜補值修復點數：' + (rp === null ? '—' : escHtml(rp)) +
    '｜本表僅呈現寶二（寶山水庫）系列實驗，單位同為 pp。</div>';
}

function renderMLTab(park) {
  const m = D.model_meta || {};
  const risk = riskOf(park);
  const pr = risk.primary;
  const oni = (D.db_meta && D.db_meta.oni) || {};
  const oniAsOf = (oni.year !== undefined && oni.season) ? `${oni.season} ${oni.year}` : '—';
  const reg = ((D.model_registry_by_park || {})[park.park_id]) || [];
  const regRows = reg.map(r => {
    const hz = (r.horizon === null || r.horizon === undefined) ? '—' : `h${Number(r.horizon)}`;
    const roleRaw = String(r.role || '').toLowerCase();
    const roleTxt = roleRaw === 'champion' ? 'Champion' : (roleRaw === 'challenger' ? 'Challenger' : (r.role || '—'));
    const rmse = (r.val_rmse === null || r.val_rmse === undefined) ? 'Phase A 基準' : Number(r.val_rmse).toFixed(4);
    const rmae = (r.val_mae === null || r.val_mae === undefined) ? 'Phase A 基準' : Number(r.val_mae).toFixed(4);
    const qcBadge = r.qc_passed === true ? '<span class="badge b-ok">QC 通過</span>'
      : (r.qc_passed === false ? '<span class="badge b-danger">QC 未通過</span>' : '<span class="badge b-warn">QC 未評</span>');
    return `<tr>
      <td><strong>${escHtml(hz)}</strong></td>
      <td>${escHtml(r.model_version || '—')}</td>
      <td>${escHtml(roleTxt)}</td>
      <td>${escHtml(rmse)}</td>
      <td>${escHtml(rmae)}</td>
      <td>${qcBadge}</td>
      <td>${escHtml(fmtTaipei(r.last_trained_at))}</td>
      <td>${escHtml(r.train_data_latest || '—')}</td>
      <td>${escHtml(r.inference_data_latest || '—')}</td>
    </tr>`;
  }).join('');
  const promoted = reg.filter(r => r.promoted_reason)
    .map(r => `<strong>h${escHtml(r.horizon)}</strong>：${escHtml(r.promoted_reason)}`).join('<br/>');
  const audit = D.m2_audit_meta || {};
  const qcRows = (audit.qc_reservoirs || []).filter(r => r.park_id === park.park_id);
  const qcHtml = qcRows.map(r => `<tr>
      <td>${escHtml(r.reservoir_name || r.reservoir_id || '—')}</td>
      <td>${escHtml(r.gate1_physical_failures ?? 0)}</td>
      <td>${escHtml(r.gate2_obs_date_mismatch ?? 0)}</td>
      <td>${escHtml(r.gate3_single_day_jumps ?? 0)}</td>
      <td>${escHtml(r.gate4_cqd_discrepancies ?? 0)}</td>
      <td>${escHtml(r.quarantine_records ?? 0)}</td>
      <td>${r.gate6_all_bit_exact ? '<span class="badge b-ok">bit-exact</span>' : '<span class="badge b-danger">不一致</span>'}</td>
    </tr>`).join('');
  const totals = audit.qc_totals || null;
  const totalsLine = totals
    ? `全臺 8 庫合計：閘門1 物理失敗 <strong>${escHtml(totals.gate1_physical_failures ?? '—')}</strong>｜閘門2 觀測日期錯位 <strong>${escHtml(totals.gate2_obs_date_mismatch ?? '—')}</strong>｜閘門3 單日跳變 <strong>${escHtml(totals.gate3_single_day_jumps ?? '—')}</strong>｜閘門4 CQD 不一致 <strong>${escHtml(totals.gate4_cqd_discrepancies ?? '—')}</strong>｜隔離紀錄 <strong>${escHtml(totals.quarantine_records ?? '—')}</strong>`
    : '（未載入 M2 QC 摘要）';
  const chartHtml = buildSvgChart(park.park_id, chartMode) || '<div class="empty-note">暫無該模式資料</div>';
  // ---- 冠軍 vs 挑戰者：較新的 Challenger 重訓時間（併入「最後訓練時間」） ----
  const champRow = reg.find(r => String(r.role || '').toLowerCase() === 'champion');
  const champTs = champRow ? Date.parse(champRow.last_trained_at || '') : NaN;
  let latestChallenger = null;
  reg.forEach(r => {
    if (String(r.role || '').toLowerCase() !== 'challenger') return;
    const t = Date.parse(r.last_trained_at || '');
    if (isNaN(t)) return;
    if (!isNaN(champTs) && t <= champTs) return;
    if (!latestChallenger || Date.parse(latestChallenger.last_trained_at) < t) latestChallenger = r;
  });
  const challengerLine = latestChallenger
    ? `<br/><span class="kv-sub">最新重訓（候補）：${escHtml(fmtTaipei(latestChallenger.last_trained_at))}</span>`
    : '';
  return `
  <div class="sub-card">
    <div class="sub-title">v3 離線互動時序圖｜${escHtml(PARK_SHORT[park.park_id] || park.park_name)}</div>
    <div class="chart-mode-row">
      <button type="button" class="chart-mode-btn${chartMode === 'drought2021' ? ' active' : ''}" data-chart-mode="drought2021">2021 百年大旱回測</button>
      <button type="button" class="chart-mode-btn${chartMode === 'latest' ? ' active' : ''}" data-chart-mode="latest">近期實測＋未來 7/14 天推論</button>
    </div>
    <div class="chart-host" data-chart-park="${escHtml(park.park_id)}">${chartHtml}</div>
  </div>
  <div class="sub-card">
    <div class="sub-title">v3 四模型績效比較（h7／h14）</div>
    ${v3PerfTableHtml(park.park_id)}
  </div>
  <div class="sub-card">
    <div class="sub-title">選擇偏誤與機率校準</div>
    ${v3BiasHtml(park.park_id)}
    ${v3CalibrationHtml(park.park_id)}
  </div>
  ${park.park_id === 'hsinchu' ? `<div class="sub-card">
    <div class="sub-title">寶二（寶山水庫）三大消融摘要（v2 vs v3_iso011 vs v3_repaired）</div>
    ${v3AblationHtml()}
  </div>` : ''}
  <div class="kv-grid">
    <div class="kv kv-wide">
      <span class="kv-k">模型版本 / Champion 狀態</span>
      <span class="kv-v">${escHtml(m.frozen_model_name ?? '—')}<br/><span class="kv-sub">${escHtml(m.champion_status ?? '—')}</span></span>
    </div>
    <div class="kv">
      <span class="kv-k">最後訓練時間${tipIcon('現役冠軍是透過「退步不接班」守門選出的最佳穩定版；較新的 12-27 重訓版本因驗證誤差略高，目前留在候補席，並非系統沒更新！')}</span>
      <span class="kv-v">${escHtml(m.last_trained_at ?? '—')}${challengerLine}</span>
    </div>
    <div class="kv">
      <span class="kv-k">訓練資料最新時間</span>
      <span class="kv-v">${escHtml(m.train_data_end ?? '—')}<br/><span class="kv-sub">驗證 ${escHtml(m.val_period ?? '—')}｜測試 ${escHtml(m.test_period ?? '—')}</span></span>
    </div>
    <div class="kv">
      <span class="kv-k">推論資料最新時間</span>
      <span class="kv-v">水庫：${escHtml(m.live_reservoir_latest ?? '—')}<br/><span class="kv-sub">氣象：${escHtml(m.live_weather_latest ?? '—')}</span></span>
    </div>
    <div class="kv">
      <span class="kv-k">NOAA ONI（as-of）季狀態${tipIcon('NOAA ONI＝海洋熱指數（Oceanic Niño Index），用來判斷聖嬰／反聖嬰（El Niño／La Niña）階段；as-of 代表資料截止到哪一期。')}</span>
      <span class="kv-v">${escHtml(oniAsOf)}<br/><span class="kv-sub">${escHtml(oni.oni_value ?? '—')}°C｜${escHtml(oni.enso_phase ?? '—')}</span></span>
    </div>
    <div class="kv kv-wide">
      <span class="kv-k">每晚自動重訓 PK 規則</span>
      <span class="kv-v" style="font-weight:600;">每晚過 6 道閘門重訓 Challenger → 驗證集 RMSE 不退步才接班為 Champion</span>
    </div>
  </div>
  <div class="sub-card">
    <div class="sub-title">${escHtml(PARK_SHORT[park.park_id] || park.park_name)}｜risk.model_registry 真實模型登錄（h7／h14）${tipIcon('risk.model_registry＝模型登錄表，記錄每個模型版本的角色（Champion／Challenger）、驗證誤差、QC 狀態與訓練時間。')}</div>
    ${regRows ? `<table>
      <thead><tr><th>視窗</th><th>模型版本</th><th>角色</th><th>val RMSE</th><th>val MAE</th><th>QC</th><th>最後訓練</th><th>訓練資料最新</th><th>推論資料最新</th></tr></thead>
      <tbody>${regRows}</tbody>
    </table>
    ${promoted ? `<div class="note" style="margin-top:6px;">接班原因：${promoted}</div>` : ''}`
      : '<div class="empty-note">DB 中查無此園區之 model_registry 紀錄。</div>'}
  </div>
  <div class="sub-card">
    <div class="sub-title">6 道品質閘門真實攔截數${tipIcon('來源：data/automation/qc_m2/qc_summary_8reservoirs.json。依序檢查物理邊界、日期錯位、單日跳變、CQD 跨來源差異、滑動視窗連坐隔離與時間回放防洩漏。')}</div>
    ${qcHtml ? `<table>
      <thead><tr><th>水庫</th><th>閘門1 物理</th><th>閘門2 日期錯位</th><th>閘門3 單日跳變</th><th>閘門4 CQD</th><th>閘門5 隔離</th><th>閘門6 時序重播</th></tr></thead>
      <tbody>${qcHtml}</tbody>
    </table>` : '<div class="empty-note">未載入 QC 摘要。</div>'}
    <div class="note" style="margin-top:6px;">${totalsLine}</div>
  </div>
  <div class="sub-card">
    <div class="sub-title">主供應水庫最新輸入摘要</div>
    <div class="note">
      ${pr ? `<strong>${escHtml(pr.name)}</strong>［${escHtml(pr.station_no)}］${pr.role ? '｜' + escHtml(pr.role) : ''}<br/>
      蓄水率：<strong>${escHtml(pr.latest_storage_pct ?? '—')}%</strong>（${escHtml(pr.latest_date ?? '—')}）<br/>
      有效蓄水量：${escHtml(pr.latest_effective_storage ?? '—')} / ${escHtml(pr.latest_effective_capacity ?? '—')} 萬 m³`
      : '暫無主供應水庫資料'}
    </div>
  </div>
  <div class="sub-card">
    <div class="sub-title">推論特徵摘要</div>
    <div class="note">LSTM v2 凍結基準輸入：pp01_avg / tx01_avg / tx02_avg / rh01_avg / wd01_avg / ps01_avg / storage（7 項 × 14 天視窗 → 7/14 天預測水準）</div>
  </div>`;
}

function renderLLMTab(park) {
  const risk = riskOf(park);
  const rec = risk.db || {};
  const il = impactLight(rec.impact_level);
  const totalLight = lightOf(Number(rec.risk_score) || 0);
  const srcUrl = safeUrl(rec.source_url);
  const audit = D.m2_audit_meta || {};
  const kappa = audit.kappa_report || {};
  const key = PARK_WARN_KEY[park.park_id] || '';
  const warns = ((D.recent_warnings_by_park || {})[key]) || [];
  const bulletins = ((D.bulletins_by_park || {})[park.park_id]) || [];
  const national = D.national_outlook || [];
  const history = ((D.matrix_5x5_history || {})[park.park_id]) || [];
  const rowsHtml = warns.map(w => `
    <div class="warn-item">
      <span class="warn-date">${escHtml(w.warning_date ?? '—')}</span>
      <span class="badge ${(w.level || '').indexOf('限水') >= 0 ? 'b-danger' : 'b-warn'}">${escHtml(w.level ?? '—')}</span>
      <span class="warn-title">${escHtml(w.title ?? '—')}${w.reservoir_name ? `（${escHtml(w.reservoir_name)}／${escHtml(w.region ?? '—')}）` : ''}</span>
    </div>`).join('');
  const bulletHtml = bulletins.map(b => {
    const u = safeUrl(b.url);
    const titleHtml = u
      ? `<a href="${escHtml(u)}" target="_blank" rel="noopener noreferrer">${escHtml(b.title || '—')}</a>`
      : escHtml(b.title || '—');
    return `<div class="warn-item">
      <span class="warn-date">${escHtml(b.published_date || '—')}</span>
      <span class="badge b-blue">${escHtml(b.source_type || '—')}</span>
      ${b.is_provisional ? '<span class="badge b-warn">provisional</span>' : '<span class="badge b-ok">正式</span>'}
      <span class="warn-title">${titleHtml}</span>
    </div>`;
  }).join('');
  const natHtml = national.map(n => {
    const u = safeUrl(n.url);
    const titleHtml = u
      ? `<a href="${escHtml(u)}" target="_blank" rel="noopener noreferrer">${escHtml(n.title || '—')}</a>`
      : escHtml(n.title || '—');
    return `<div class="warn-item">
      <span class="warn-date">${escHtml(n.published_date || '—')}</span>
      <span class="badge b-accent">CWA 長期展望</span>
      <span class="warn-title">${titleHtml}</span>
    </div>`;
  }).join('');
  const histHtml = history.map(h => `<tr>
      <td>${escHtml(h.score_date || '—')}</td>
      <td>L${escHtml(h.likelihood_level ?? '—')}</td>
      <td>I${escHtml(h.impact_level ?? '—')}</td>
      <td>${escHtml(h.risk_score ?? '—')}</td>
      <td><span class="light-badge ${lightOf(Number(h.risk_score) || 0).cls}">${escHtml(h.alert_light || '')}</span></td>
      <td>${escHtml(h.evidence_quote || '—')}</td>
    </tr>`).join('');
  return `
  <div class="sub-card" style="margin-top:0;">
    <div class="sub-title">最新 mcode 5×5 衝擊評分依據</div>
    ${rec.score_date ? `<div class="note">
      衝擊等級：<span class="light-badge ${il.cls}">I${escHtml(rec.impact_level)} ${escHtml(il.label)}</span>
      ｜機率等級：<strong>L${escHtml(rec.likelihood_level)}</strong>
      ｜風險分數：<strong>${escHtml(rec.risk_score)}</strong> / 25
      ｜總評燈號：<span class="light-badge ${totalLight.cls}">${escHtml(rec.alert_light || totalLight.label)}</span>
      <br/>
      評分模型：<code>${escHtml(rec.scorer_model || '—')}</code>｜機率模型：<code>${escHtml(rec.prob_model_version || '—')}</code>
      ｜評估基準日：<strong>${escHtml(rec.score_date || '—')}</strong>｜原文發布：${escHtml(fmtTaipei(rec.source_published_at))}
      ｜P(E)：<strong>${rec.prob_scarcity_pct != null ? Number(rec.prob_scarcity_pct).toFixed(2) + '%' : '—'}</strong>
      <br/>
      證據句：「${escHtml(rec.evidence_quote || '—')}」
      ${srcUrl ? `<br/><a href="${escHtml(srcUrl)}" target="_blank" rel="noopener noreferrer">查看原文 ↗</a>` : ''}
    </div>` : '<div class="empty-note">目前無 M2 真實 5×5 評分紀錄（DB 未連線或尚未產出）。</div>'}
  </div>
  <div class="sub-card">
    <div class="sub-title">三方驗證進度｜MiniMax M4 vs GPT-6.3 Astra（30 筆獨立盲測）</div>
    <table>
      <thead><tr><th>指標</th><th>數值</th></tr></thead>
      <tbody>
        <tr><td>比較筆數</td><td>${escHtml(kappa.n_compared ?? '—')}</td></tr>
        <tr><td>完全一致率</td><td>${kappa.exact_agreement_rate != null ? (Number(kappa.exact_agreement_rate) * 100).toFixed(1) + '%' : '—'}</td></tr>
        <tr><td>Cohen's κ（無加權）</td><td>${kappa.kappa_unweighted != null ? Number(kappa.kappa_unweighted).toFixed(4) : '—'}</td></tr>
        <tr><td>κ（線性加權）</td><td>${kappa.kappa_linear_weighted != null ? Number(kappa.kappa_linear_weighted).toFixed(4) : '—'}</td></tr>
        <tr><td>κ（平方加權）</td><td>${kappa.kappa_quadratic_weighted != null ? Number(kappa.kappa_quadratic_weighted).toFixed(4) : '—'}</td></tr>
        <tr><td>不一致筆數</td><td>${escHtml(kappa.n_disagreements ?? '—')}</td></tr>
      </tbody>
    </table>
    <div class="note" style="margin-top:6px;">待使用者親標：<code>${escHtml(audit.human_gold_file || 'data/automation/human_gold_25.csv')}</code>（25 篇）${audit.human_gold_available ? '｜檔案已存在，待逐篇人工評分' : '｜尚未建立'}</div>
  </div>
  <div class="sub-card">
    <div class="sub-title">${escHtml(PARK_SHORT[park.park_id] || park.park_name)}｜automation.news_bulletins 最新條目（最多 8 筆）</div>
    ${bulletHtml || '<div class="empty-note">暫無符合條件之條目紀錄。</div>'}
  </div>
  <div class="sub-card">
    <div class="sub-title">橫軸 I1–I5｜對齊經濟部旱災計畫五級燈號配分表</div>
    <table>
      <thead><tr><th>衝擊</th><th>判定條件</th><th>配分</th></tr></thead>
      <tbody>
        <tr><td><strong>I1</strong></td><td>無顯著衝擊：供水正常，未有旱災通報</td><td>1</td></tr>
        <tr><td><strong>I2</strong></td><td>輕微衝擊：蓄水偏降，出現「水情稍緊」通報</td><td>2</td></tr>
        <tr><td><strong>I3</strong></td><td>中度衝擊：進入一階限水，民生與工業用水開始管制</td><td>3</td></tr>
        <tr><td><strong>I4</strong></td><td>嚴重衝擊：二階限水或啟動跨區水源調度</td><td>4</td></tr>
        <tr><td><strong>I5</strong></td><td>極嚴重衝擊：三階限水、工業用水大幅限縮或停產</td><td>5</td></tr>
      </tbody>
    </table>
  </div>
  <div class="sub-card">
    <div class="sub-title">歷史 5×5 事件回查（risk.matrix_5x5_daily，近 6 筆）${tipIcon('risk.matrix_5x5_daily＝資料庫中「可能性 L × 影響度 I」5×5 每日評分表，是本儀表板風險燈號的正式來源。')}</div>
    ${histHtml ? `<table>
      <thead><tr><th>評分日</th><th>L</th><th>I</th><th>分數</th><th>燈號</th><th>證據句</th></tr></thead>
      <tbody>${histHtml}</tbody>
    </table>` : '<div class="empty-note">暫無歷史 5×5 事件紀錄。</div>'}
  </div>
  <div class="sub-card">
    <div class="sub-title">氣象署長期展望（national／cwa_outlook）</div>
    ${natHtml || '<div class="empty-note">暫無長期展望紀錄。</div>'}
  </div>
  <div class="sub-card">
    <div class="sub-title">${escHtml(PARK_SHORT[park.park_id] || park.park_name)}｜水利署真實歷史通報（最新 5 筆）</div>
    ${rowsHtml || '<div class="empty-note">暫無符合條件之歷史通報紀錄。</div>'}
  </div>
  <div class="risk-note">縱軸 L 由底層精準機率 P(E) 映射；橫軸 I 由 MiniMax M4（mcode）對齊經濟部旱災計畫五級燈號評分（附 GPT-6.3 Astra 30 筆盲測抽檢）。</div>`;
}

function renderDetailTab(park) {
  const rows = stationRows([park]);
  return `
  <div class="sub-card" style="margin-top:0;">
    <div class="sub-title">供應水庫蓄水率與舊表異常警示</div>
    ${reservoirCardsHtml([park])}
  </div>
  <div class="sub-card">
    <div class="sub-title">已鎖定之 CWA CODiS 測站（${rows.length} 站）</div>
    <div style="max-height:220px; overflow-y:auto;">
      <table>
        <thead><tr><th>站碼</th><th>站名</th><th>類型</th><th>設站</th><th>距庫(km)</th></tr></thead>
        <tbody>${stationRowsHtml(rows)}</tbody>
      </table>
    </div>
  </div>`;
}

function renderTabPanel(park) {
  const panel = document.getElementById('tab-panel');
  if (currentTab === 'llm') panel.innerHTML = renderLLMTab(park);
  else if (currentTab === 'detail') panel.innerHTML = renderDetailTab(park);
  else panel.innerHTML = renderMLTab(park);
  hardenExternalLinks(panel);
}

function renderPanel(parkId) {
  activeParkId = parkId;
  const isAll = parkId === 'all';
  const parks = isAll ? D.config.parks : D.config.parks.filter(p => p.park_id === parkId);
  const risks = parks.map(riskOf);

  document.getElementById('park-mode-head').hidden = isAll;
  document.getElementById('all-park-section').hidden = !isAll;
  document.getElementById('all-detail-section').hidden = !isAll;
  document.getElementById('park-detail-section').hidden = isAll;
  /* 批次 3B：renderPanel 一律渲染實測值 → 模擬旗標歸零，避免摘要卡與結果卡數字不同調 */
  SIM_ACTIVE = false;
  const _simBadge = document.getElementById('sim-badge');
  if (_simBadge) _simBadge.hidden = true;

  if (isAll) {
    document.getElementById('panel-title').innerHTML = `全臺科學園區總風險 <span><span class="badge b-connected">模型已連線</span>${tipIcon('模型已連線＝儀表板已實際連上資料庫並取得真實評分，不是離線示範資料。')}</span>`;
    document.getElementById('source-note').innerHTML = D.config.parks.map(p =>
      `• <strong>${p.park_name}</strong>：${p.polygon_source}${p.anchor ? `｜主基地錨點 <code>${p.anchor[0]}, ${p.anchor[1]}</code>` : ''}`
    ).join('<br/>');
  } else {
    const p = parks[0];
    document.getElementById('panel-title').innerHTML = `${escHtml(p.park_name)} 風險 <span><span class="badge b-connected">模型已連線｜${escHtml(p.park_id)}</span>${tipIcon('模型已連線＝儀表板已實際連上資料庫並取得真實評分，不是離線示範資料。')}</span>`;
    document.getElementById('source-note').innerHTML =
      `園區邊界來源：<strong>${p.polygon_source}</strong><br/>` +
      `主基地錨點：<code>${p.anchor ? p.anchor[0] + ', ' + p.anchor[1] : '—'}</code>（面積最大單一 Polygon 代表點）<br/>` +
      `氣象訓練層契約：一律走 CWA CODiS 網頁品管月檔（Gold），即時 API 不得直接混入訓練集。`;
  }

  // ---- 置頂結果卡 + 矩陣 ----
  const worst = risks.reduce((a, b) => (b.score > a.score ? b : a), risks[0] || { score: 0, L: 1, I: 1 });
  const light = lightOf(worst.score);
  const cardTitle = isAll ? '全臺科學園區總風險' : `${PARK_SHORT[parkId] || parks[0].park_name} 風險`;
  const probTxt = (worst.prob !== null && worst.prob !== undefined) ? Number(worst.prob).toFixed(2) + '%' : '—';
  const h7Prob = (worst.h7 && worst.h7.prob_scarcity_pct !== null && worst.h7.prob_scarcity_pct !== undefined)
    ? Number(worst.h7.prob_scarcity_pct).toFixed(2) + '%' : '—';
  const worstSrc = safeUrl(worst.sourceUrl);
  const jumpPark = (worst && worst.park && worst.park.park_id) ? String(worst.park.park_id) : String(parkId || 'all');
  const jumpNewsHtml = '<button type="button" class="btn-link-news" data-jump-news="' + escHtml(jumpPark) + '">全部相關新聞 →</button>';
  const PE_PARK_SHORT = { hsinchu: '竹科', central: '中科', southern: '南科' };
  const peTable = risks.map(r => {
    const rl = lightOf(r.score);
    const parkShort = PE_PARK_SHORT[r.park.park_id] || escHtml(PARK_SHORT[r.park.park_id] || r.park.park_name);
    return `<tr>
      <td style="white-space:nowrap;">${parkShort}</td>
      <td style="white-space:nowrap;">L${escHtml(r.L)}×I${escHtml(r.I)}</td>
      <td style="white-space:nowrap;">${escHtml(r.score)}</td>
      <td style="white-space:nowrap;">${r.prob != null ? Number(r.prob).toFixed(2) + '%' : '—'}</td>
      <td style="white-space:nowrap;">${(r.h7 && r.h7.prob_scarcity_pct != null) ? Number(r.h7.prob_scarcity_pct).toFixed(2) + '%' : '—'}</td>
      <td style="white-space:nowrap;">${escHtml(r.scoreDate || '—')}</td>
      <td style="white-space:nowrap;"><span class="light-badge ${rl.cls}">${escHtml(rl.label)}</span></td>
    </tr>`;
  }).join('');
  document.getElementById('result-card').innerHTML = `
    <div class="risk-card" style="--edge:${light.color}">
      <div class="risk-head">
        <div class="risk-title">${escHtml(cardTitle)}</div>
        <span class="light-badge ${light.cls}">${escHtml(light.label)}</span>
      </div>
      <div class="risk-score-row">
        <div class="risk-score">${escHtml(worst.score)}<span class="risk-unit">/ 25 分</span></div>
        <div class="risk-axes">
          <div><span class="axis-k">L</span>${escHtml(worst.L)}<span class="axis-lbl">（機率等級）</span></div>
          <div><span class="axis-k">I</span>${escHtml(worst.I)}<span class="axis-lbl">（衝擊等級）</span></div>
        </div>
      </div>
      <div class="kv-grid" style="margin-top:9px;">
        <div class="kv">
          <span class="kv-k">精準缺水警戒機率 P(E)（未來 14 天跌破 30%）${tipIcon('P(E)＝「事件 E 發生」的機率。這裡 E 指未來 14 天內主要供水水庫蓄水率跌破 30%（供水風險門檻）；數值越高代表越可能觸發警戒。')}</span>
          <span class="kv-v">${escHtml(probTxt)}<br/><span class="kv-sub">h7 對照：${escHtml(h7Prob)}</span></span>
        </div>
        <div class="kv">
          <span class="kv-k">評估基準日</span>
          <span class="kv-v">${escHtml(worst.scoreDate || '—')}<br/><span class="kv-sub">${worst.fallback ? 'Phase 0 降級估算（DB 無紀錄）' : 'risk.matrix_5x5_daily 真實評分' + tipIcon('risk.matrix_5x5_daily＝資料庫中「可能性 L × 影響度 I」5×5 每日評分表，是本儀表板風險燈號的正式來源。')}</span></span>
        </div>
      </div>
      ${worst.evidence ? `<div class="risk-note">證據句：「${escHtml(worst.evidence)}」<span style="font-size:11.5px;color:var(--muted);">（截至評估日最新官方通報／相關新聞）</span>${worstSrc ? `｜<a href="${escHtml(worstSrc)}" target="_blank" rel="noopener noreferrer">查看原文 ↗</a>` : ''}${jumpNewsHtml}</div>` : `<div class="risk-note">${jumpNewsHtml}</div>`}
    </div>
    ${isAll ? `<div class="sub-card">
      <div class="sub-title">全臺三園區 M2 真實評分（P(E) 對照）</div>
      <div style="overflow-x:auto;">
      <table>
        <thead><tr><th style="white-space:nowrap;">園區</th><th style="white-space:nowrap;">L×I</th><th style="white-space:nowrap;">分數</th><th style="white-space:nowrap;">P(E) h14</th><th style="white-space:nowrap;">P(E) h7</th><th style="white-space:nowrap;">基準日</th><th style="white-space:nowrap;">燈號</th></tr></thead>
        <tbody>${peTable}</tbody>
      </table>
      </div>
    </div>` : ''}
    ${isAll ? parkWaterCardAllHtml() : parkWaterCardSingleHtml(parkId)}`;
  const fallbackParks = risks.filter(r => r.fallback).map(r => escHtml(r.park.park_name)).join('、');
  document.getElementById('risk-note').innerHTML =
    `縱軸 L 由底層精準機率 P(E) 映射；橫軸 I 由 MiniMax M4（mcode）對齊經濟部旱災計畫五級燈號評分（附 GPT-6.3 Astra 30 筆盲測抽檢）。`
    + (fallbackParks ? `<br/><strong>降級提示：</strong>${fallbackParks} 尚無 DB 評分紀錄，該園區已降級為 Phase 0 蓄水率估算。` : '');

  const hits = risks.map(r => ({
    L: r.L, I: r.I,
    tag: isAll ? (PARK_TAG[r.park.park_id] || '') : ''
  }));
  buildMatrix(hits);

  // ---- 第 1 層：園區摘要卡 ----
  if (isAll) {
    document.getElementById('park-cards').innerHTML = risks.map(r => {
      const lt = lightOf(r.score);
      return `<div class="park-card" data-park="${r.park.park_id}" style="border-left-color:${PARK_COLORS[r.park.park_id]}">
        <div class="park-card-top">
          <span class="park-card-name">${PARK_TAG[r.park.park_id]}｜${r.park.park_name}</span>
          <span class="light-badge ${lt.cls}">${lt.label}</span>
        </div>
        <div class="park-card-sub">
          主供應水庫：${escHtml(r.primary ? r.primary.name : '—')}｜蓄水率 <strong>${r.primary && r.primary.latest_storage_pct !== null && r.primary.latest_storage_pct !== undefined ? Number(r.primary.latest_storage_pct).toFixed(1) + '%' : '—'}</strong><br/>
          風險定位：L${escHtml(r.L)}（機率等級）× I${escHtml(r.I)}（衝擊等級）＝ ${escHtml(r.score)} / 25 分<br/>
          ${r.fallback
            ? '<span class="badge b-warn">Phase 0 降級估算</span>'
            : `P(E) h14：<strong>${r.prob != null ? Number(r.prob).toFixed(2) + '%' : '—'}</strong>｜P(E) h7：<strong>${(r.h7 && r.h7.prob_scarcity_pct != null) ? Number(r.h7.prob_scarcity_pct).toFixed(2) + '%' : '—'}</strong>｜基準日 ${escHtml(r.scoreDate || '—')}`}
        </div>
      </div>`;
    }).join('');

    syncAllParkSummaryTitle();
    document.getElementById('reservoir-list').innerHTML = reservoirCardsHtml(D.config.parks);
    const rows = stationRows(D.config.parks);
    document.getElementById('station-count-badge').textContent = `${rows.length} 站`;
    document.getElementById('station-tbody').innerHTML = stationRowsHtml(rows);
  } else {
    renderTabPanel(parks[0]);
  }
  hardenExternalLinks();
}

function overviewLatLngBounds() {
  const pts = [];
  const push = (c) => { if (c && c.length >= 2) pts.push(c); };
  const walk = (g) => {
    if (!g) return;
    if (g.type === 'Point') push(g.coordinates);
    else if (g.type === 'LineString' || g.type === 'MultiPoint') (g.coordinates || []).forEach(push);
    else if (g.type === 'Polygon' || g.type === 'MultiLineString') (g.coordinates || []).forEach(r => (r || []).forEach(push));
    else if (g.type === 'MultiPolygon') (g.coordinates || []).forEach(p => (p || []).forEach(r => (r || []).forEach(push)));
  };
  ((D.science_parks || {}).features || []).forEach(f => walk(f.geometry));
  ((D.key_reservoirs || {}).features || []).forEach(f => {
    const p = f.properties || {};
    const lat = Number(p.lat), lon = Number(p.lon);
    if (isFinite(lat) && isFinite(lon)) pts.push([lon, lat]);
  });
  const b = L.latLngBounds([]);
  pts.forEach(c => b.extend([Number(c[1]), Number(c[0])]));
  if (!b.isValid()) return L.latLngBounds([[22.8, 119.9], [25.3, 121.6]]);
  return b;
}

function finishMapMove() {
  clearTimeout(progMoveTimer);
  isProgrammaticMove = false;
}

function selectPark(parkId, opts = { syncMap: true }) {
  document.querySelectorAll('.nav-pill').forEach(b => b.classList.toggle('active', b.dataset.park === parkId));
  renderPanel(parkId);
  const _as = document.querySelector('aside'); if (_as) _as.scrollTop = 0;
  if (!hasLeaflet || !map || opts.syncMap === false) return;
  const bounds = parkBoundsById[parkId];
  if (parkId !== 'all' && !bounds) return;
  isProgrammaticMove = true;
  clearTimeout(progMoveTimer);
  progMoveTimer = setTimeout(finishMapMove, 950);
  if (parkId === 'all') {
    if ((window.innerWidth || 0) <= 768) {
      // 窄螢幕（390px 等）：fitBounds + 上下留白，避免 竹科／寶二 標籤被頂欄裁切
      map.fitBounds(overviewLatLngBounds(), {
        paddingTopLeft: [12, 48], paddingBottomRight: [12, 16], animate: true, duration: 0.7,
      });
    } else {
      map.flyTo([23.75, 120.75], 8, { duration: 0.7 });
    }
  } else {
    map.flyToBounds(bounds, {
      paddingTopLeft: [32, 60], paddingBottomRight: [32, 32], maxZoom: 11, duration: 0.7,
    });
  }
}

document.querySelectorAll('.nav-pill').forEach(btn => btn.addEventListener('click', () => selectPark(btn.dataset.park)));
document.getElementById('back-all').addEventListener('click', () => selectPark('all'));
document.getElementById('park-cards').addEventListener('click', e => {
  const card = e.target.closest('.park-card');
  if (card) selectPark(card.dataset.park);
});
document.getElementById('park-tabs').addEventListener('click', e => {
  const btn = e.target.closest('.tab-btn');
  if (!btn) return;
  currentTab = btn.dataset.tab;
  document.querySelectorAll('#park-tabs .tab-btn').forEach(b => b.classList.toggle('active', b === btn));
  syncTabAria();
  const p = D.config.parks.find(x => x.park_id === activeParkId);
  if (p) renderTabPanel(p);
});

/* ---------- v3 時序圖模式切換（事件委派，重繪後不需重新綁定） ---------- */
document.addEventListener('click', e => {
  const btn = (e.target && e.target.closest) ? e.target.closest('[data-chart-mode]') : null;
  if (!btn) return;
  const mode = btn.dataset.chartMode;
  if (!mode) return;
  e.preventDefault();
  chartMode = mode;
  document.querySelectorAll('[data-chart-mode]').forEach(b => {
    b.classList.toggle('active', b.dataset.chartMode === mode);
  });
  const host = document.querySelector('.chart-host');
  if (!host) return;
  const pid = host.getAttribute('data-chart-park') || '';
  host.innerHTML = buildSvgChart(pid, mode) || '<div class="empty-note">暫無該模式資料</div>';
});

/* ---------- 圖層開關浮動按鈕 ---------- */
(function () {
  const fab = document.getElementById('layer-fab');
  const pop = document.getElementById('layer-popover');
  fab.addEventListener('click', e => {
    e.stopPropagation();
    const open = pop.classList.toggle('open');
    fab.classList.toggle('open', open);
    fab.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  pop.addEventListener('click', e => e.stopPropagation());
  function closeLayers() {
    pop.classList.remove('open');
    fab.classList.remove('open');
    fab.setAttribute('aria-expanded', 'false');
  }
  document.addEventListener('click', closeLayers);
  document.getElementById('home-fab').addEventListener('click', () => {
    closeLayers();
    selectPark('all', { syncMap: true });
  });
})();

/* ============================================================
   模組 A：缺水情境模擬器（純前端、零網路依賴）
   ============================================================ */
/* 批次 3B：模擬模式旗標（var 宣告，任何函式皆可安全參照，不受 TDZ 影響） */
var SIM_ACTIVE = false;
/* 批次 3B：模擬模式時，園區摘要卡標題須明示「實測基準對照」，
   避免使用者看到上方「25 分紅燈模擬」與下方「1 分藍燈實測」而困惑 */
function syncAllParkSummaryTitle() {
  const h = document.getElementById('all-park-title');
  if (!h) return;
  if (SIM_ACTIVE) {
    h.innerHTML = '三大科學園區摘要（以下為實測基準對照） <span class="badge b-sim">實測基準</span>';
  } else {
    h.innerHTML = '三大科學園區摘要 <span class="badge b-blue">點擊卡片鑽取</span>';
  }
}
const SIM = { active: false, storage: 80, impact: 3, preset: 'live' };
const SIM_PRESETS = {
  live:        { storage: null, impact: null },
  dry_yellow:  { storage: 32,  impact: 3 },
  drought2021: { storage: 12,  impact: 5 },
};

/* 蓄水率 → 機率等級 L（對齊旱災五級燈號之保守切點；僅供前端敏感度試算） */
function simLevelFromStorage(pct) {
  if (pct >= 60) return 1;
  if (pct >= 45) return 2;
  if (pct >= 35) return 3;
  if (pct >= 20) return 4;
  return 5;
}
/* 模擬情境下之 P(E) 推估（前端啟發式，非模型重推論） */
function simProbFrom(pct, impact) {
  const raw = (40 - pct) * 2.5 + (impact - 1) * 3;
  return Math.max(0, Math.min(100, Math.round(raw * 10) / 10));
}
function simPresetLabel() {
  if (SIM.preset === 'dry_yellow') return '偏乾黃燈';
  if (SIM.preset === 'drought2021') return '2021 大旱重演';
  if (SIM.preset === 'live') return '即時實測';
  return '自訂情境';
}
function simRisks() {
  const isAll = activeParkId === 'all';
  const parks = isAll ? D.config.parks : D.config.parks.filter(p => p.park_id === activeParkId);
  const L = simLevelFromStorage(Number(SIM.storage));
  const I = Number(SIM.impact);
  return parks.map(park => {
    const primary = (park.reservoirs && park.reservoirs[0]) || null;
    return {
      park, primary, L, I, score: L * I,
      prob: simProbFrom(Number(SIM.storage), I),
      scoreDate: '模擬推估（非實測）', fallback: false, evidence: null, h7: null,
    };
  });
}
function renderSimPanel() {
  SIM_ACTIVE = true;
  const risks = simRisks();
  if (!risks.length) return;
  const worst = risks.reduce((a, b) => (b.score > a.score ? b : a), risks[0]);
  const light = lightOf(worst.score);
  const isAll = activeParkId === 'all';
  const SIM_PARK_SHORT = { hsinchu: '竹科', central: '中科', southern: '南科' };
  const cardTitle = isAll
    ? '全臺科學園區總風險（模擬）'
    : `${PARK_SHORT[activeParkId] || worst.park.park_name} 風險（模擬）`;
  const rows = risks.map(r => {
    const rl = lightOf(r.score);
    /* 批次 3B：修正多餘單字（北／中／南）欄位 → 與實測表一致顯示「竹科／中科／南科」 */
    const parkShort = SIM_PARK_SHORT[r.park.park_id] || r.park.park_name;
    return `<tr>
      <td style="white-space:nowrap;">${escHtml(parkShort)}</td>
      <td style="white-space:nowrap;">L${escHtml(r.L)}×I${escHtml(r.I)}</td>
      <td>${escHtml(r.score)}</td>
      <td>${Number(r.prob).toFixed(1)}%</td>
      <td>—</td>
      <td>${escHtml(r.scoreDate)}</td>
      <td><span class="light-badge ${rl.cls}">${escHtml(rl.label)}</span></td>
    </tr>`;
  }).join('');
  document.getElementById('result-card').innerHTML = `
    <div class="risk-card" style="--edge:${light.color}">
      <div class="risk-head">
        <div class="risk-title">${escHtml(cardTitle)}</div>
        <span class="light-badge ${light.cls}">${escHtml(light.label)}</span>
      </div>
      <div class="risk-score-row">
        <div class="risk-score">${escHtml(worst.score)}<span class="risk-unit">/ 25 分</span></div>
        <div class="risk-axes">
          <div><span class="axis-k">L</span>${escHtml(worst.L)}<span class="axis-lbl">（機率等級）</span></div>
          <div><span class="axis-k">I</span>${escHtml(worst.I)}<span class="axis-lbl">（衝擊等級）</span></div>
        </div>
      </div>
      <div class="kv-grid" style="margin-top:9px;">
        <div class="kv">
          <span class="kv-k">模擬蓄水率假設（主供應水庫）</span>
          <span class="kv-v">${escHtml(SIM.storage)}%<br/><span class="kv-sub">對應機率等級 L${escHtml(worst.L)}</span></span>
        </div>
        <div class="kv">
          <span class="kv-k">模擬推估 P(E)（未來 14 天跌破 30%）</span>
          <span class="kv-v">${Number(worst.prob).toFixed(1)}%<br/><span class="kv-sub">情境：${escHtml(simPresetLabel())}</span></span>
        </div>
      </div>
      <div class="risk-note">模擬結果為離線前端敏感度試算（未重新推論模型、未回寫資料庫），僅供決策參考。</div>
    </div>
    ${isAll ? `<div class="sub-card">
      <div class="sub-title">全臺三園區模擬評分</div>
      <table>
        <thead><tr><th>園區</th><th>L×I</th><th>分數</th><th>P(E) h14</th><th>P(E) h7</th><th>基準日</th><th>燈號</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>` : ''}`;
  const hits = risks.map(r => ({
    L: r.L, I: r.I,
    tag: isAll ? (PARK_TAG[r.park.park_id] || '') : ''
  }));
  buildMatrix(hits, { L: worst.L, I: worst.I });
  document.getElementById('risk-note').innerHTML =
    `<strong>模擬模式中：</strong>蓄水率 ${escHtml(SIM.storage)}% → L${escHtml(worst.L)}（機率等級），衝擊 I${escHtml(worst.I)}，總分 ${escHtml(worst.score)}/25（${escHtml(light.label)}）。`
    + `<br/>此為離線前端試算，未回寫資料庫；點「即時實測（重置）」可精準還原實測值。`;
  document.getElementById('sim-badge').hidden = false;
  syncAllParkSummaryTitle();
  hardenExternalLinks();
}
function simSyncUI() {
  const slider = document.getElementById('sim-storage');
  const val = document.getElementById('sim-storage-val');
  if (slider) slider.value = SIM.storage;
  if (val) val.textContent = SIM.storage + '%';
  document.querySelectorAll('.sim-impact').forEach(b => {
    const on = Number(b.dataset.simImpact) === Number(SIM.impact);
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  document.querySelectorAll('.sim-preset').forEach(b => {
    b.classList.toggle('active', b.dataset.simPreset === SIM.preset);
  });
}
function simApplyPreset(name) {
  const p = SIM_PRESETS[name];
  if (!p) return;
  SIM.preset = name;
  if (name === 'live') {
    SIM.active = false;
    const badge = document.getElementById('sim-badge');
    if (badge) badge.hidden = true;
    simSyncUI();
    renderPanel(activeParkId);   // 精準還原實測值
    syncSimToMap();             // 批次 4：地圖同步還原實測配色與 Label
    return;
  }
  SIM.storage = p.storage;
  SIM.impact = p.impact;
  SIM.active = true;
  simSyncUI();
  renderSimPanel();
  syncSimToMap();               // 批次 4：地圖同步重塗模擬燈號配色
}
(function initSimulator() {
  const toggle = document.getElementById('sim-toggle');
  const body = document.getElementById('sim-body');
  if (!toggle || !body) return;
  toggle.addEventListener('click', () => {
    const opening = body.hidden;
    body.hidden = !opening;
    toggle.setAttribute('aria-expanded', opening ? 'true' : 'false');
    if (opening) {
      // 僅展開面板，待使用者點選預設情境或拖動滑桿時才進入模擬模式
      simSyncUI();
    }
  });
  document.querySelectorAll('.sim-preset').forEach(b => {
    b.addEventListener('click', () => simApplyPreset(b.dataset.simPreset));
  });
  const slider = document.getElementById('sim-storage');
  const val = document.getElementById('sim-storage-val');
  if (slider) slider.addEventListener('input', () => {
    SIM.storage = Number(slider.value);
    SIM.active = true;
    SIM.preset = 'custom';
    if (val) val.textContent = SIM.storage + '%';
    simSyncUI();
    renderSimPanel();
    syncSimToMap();             // 批次 4：滑桿自訂情境即時連動地圖
  });
  document.querySelectorAll('.sim-impact').forEach(b => {
    b.addEventListener('click', () => {
      SIM.impact = Number(b.dataset.simImpact);
      SIM.active = true;
      SIM.preset = 'custom';
      simSyncUI();
      renderSimPanel();
      syncSimToMap();           // 批次 4：衝擊軸變動即時連動地圖
    });
  });
  // 批次 4：地圖頂端橫幅「恢復實測」一鍵還原（右側 + 地圖）
  const mapReset = document.getElementById('map-sim-reset');
  if (mapReset) mapReset.addEventListener('click', () => {
    const liveBtn = document.querySelector('.sim-preset[data-sim-preset="live"]');
    if (liveBtn) liveBtn.click();
    else { SIM.active = false; syncSimToMap(); }
  });
  simSyncUI();
})();

/* ============================================================
   模組 B：一鍵離線匯出（純前端 Blob + <a download>，零網路依賴）
   ============================================================ */
function exportSummaryRows() {
  const isAll = activeParkId === 'all';
  const parks = isAll ? D.config.parks : D.config.parks.filter(p => p.park_id === activeParkId);
  return parks.map(park => {
    const r = riskOf(park);
    const lt = lightOf(r.score);
    return {
      park_id: park.park_id,
      park_name: park.park_name,
      likelihood_level: r.L,
      impact_level: r.I,
      risk_score: r.score,
      alert_light: lt.label,
      prob_scarcity_pct_h14: r.prob == null ? null : Number(r.prob),
      prob_scarcity_pct_h7: (r.h7 && r.h7.prob_scarcity_pct != null) ? Number(r.h7.prob_scarcity_pct) : null,
      score_date: r.scoreDate || null,
      fallback: !!r.fallback,
      simulated: SIM.active,
      sim_storage_pct: SIM.active ? Number(SIM.storage) : null,
      sim_impact_level: SIM.active ? Number(SIM.impact) : null,
    };
  });
}
function csvCell(v) {
  if (v === null || v === undefined) return '';
  const s = String(v);
  return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}
function downloadFile(filename, text, mime) {
  try {
    const blob = new Blob([text], { type: (mime || 'text/plain') + ';charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(url); a.remove(); }, 0);
  } catch (err) {
    if (window.console && console.warn) console.warn('離線匯出失敗：', err);
  }
}
function exportRiskJSON() {
  const rows = exportSummaryRows();
  const out = {
    generated_at: D.generated_at || null,
    exported_at: new Date().toISOString(),
    scope: activeParkId,
    scope_label: activeParkId === 'all' ? '全臺總覽' : (PARK_SHORT[activeParkId] || activeParkId),
    simulation: SIM.active
      ? { active: true, storage_pct: Number(SIM.storage), impact_level: Number(SIM.impact), preset: SIM.preset }
      : { active: false },
    rows,
  };
  downloadFile('risk_summary_' + activeParkId + '.json', JSON.stringify(out, null, 2), 'application/json');
}
function exportRiskCSV() {
  const rows = exportSummaryRows();
  const cols = Object.keys(rows.length ? rows[0] : { park_id: '', park_name: '' });
  const lines = [cols.join(',')];
  rows.forEach(r => lines.push(cols.map(c => csvCell(r[c])).join(',')));
  downloadFile('risk_summary_' + activeParkId + '.csv', '\ufeff' + lines.join('\r\n'), 'text/csv');
}
(function initExport() {
  const jb = document.getElementById('export-json-btn');
  const cb = document.getElementById('export-csv-btn');
  if (jb) jb.addEventListener('click', exportRiskJSON);
  if (cb) cb.addEventListener('click', exportRiskCSV);
})();

/* ============================================================
   模組 C：無障礙與安全修正（tab 語意 / Escape 關閉 / 外連安全）
   ============================================================ */
function syncTabAria() {
  document.querySelectorAll('#park-tabs .tab-btn').forEach(b => {
    b.setAttribute('role', 'tab');
    b.setAttribute('aria-selected', b.classList.contains('active') ? 'true' : 'false');
  });
}
function hardenExternalLinks(root) {
  const scope = root || document;
  scope.querySelectorAll('a[href]').forEach(a => {
    const href = a.getAttribute('href') || '';
    if (!/^https?:/i.test(href)) return;
    a.setAttribute('target', '_blank');
    a.setAttribute('rel', 'noopener noreferrer');
  });
}
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  const pop = document.getElementById('layer-popover');
  const fab = document.getElementById('layer-fab');
  if (pop && pop.classList.contains('open')) {
    pop.classList.remove('open');
    if (fab) {
      fab.classList.remove('open');
      fab.setAttribute('aria-expanded', 'false');
    }
  }
});
syncTabAria();
hardenExternalLinks();

/* 批次 4：地圖標籤小工具（水庫簡稱 / Label 圖示） */
const RES_SHORT = { 23: '寶二', 22: '寶山', 49: '永和山', 106: '鯉魚潭', 30: '德基', 39: '曾文', 56: '烏山頭', 12: '南化' };
function resShortName(r) {
  const id = Number(r && r.reservoir_id);
  if (RES_SHORT[id]) return RES_SHORT[id];
  const n = String((r && r.name) || '').replace(/水庫$/, '');
  return n.length > 3 ? n.slice(0, 3) : n;
}
function resLabelIcon(text, sim, code) {
  const codeCls = code ? ` lbl-res-${String(code)}` : '';
  return L.divIcon({
    className: 'map-lbl-wrap',
    html: `<span class="map-lbl-res${sim ? ' sim-lbl' : ''}${codeCls}">${escHtml(text)}</span>`,
    iconSize: [0, 0],
  });
}

function parkLabelIcon(pid, shortPark, borderCol, score, isSim) {
  const safeScore = Math.min(25, Math.max(1, Math.round(Number(score) || 1)));
  const light = lightOf(safeScore);
  const scoreInk = safeScore >= 10 && safeScore < 15 ? '#111827' : '#fff';
  const nameInk = safeScore >= 10 && safeScore < 15 ? '#92400e' : light.color;
  const html = `<span class="map-lbl-park lbl-park-${escHtml(pid)}${isSim ? ' sim-park-lbl' : ''}" style="border-color:${light.color};color:${nameInk};">` +
    `<span class="map-lbl-park-score" style="background:${light.color};color:${scoreInk};">${safeScore}/25</span>` +
    `<span class="map-lbl-park-name">${escHtml(shortPark)}</span></span>`;
  return L.divIcon({ className: 'map-lbl-wrap', html, iconSize: [0, 0], iconAnchor: [0, 0] });
}

if (hasLeaflet && !(document.getElementById('view-map') && document.getElementById('view-map').hidden)) {
  map = L.map('map', { zoomControl: true }).setView([23.75, 120.75], 8);

  // 全臺總覽（zoom <= 8）→ 掛上 #map.map-overview-zoom，套用 8 個水庫標籤零重疊錯位
  const overviewMapEl = document.getElementById('map');
  const syncOverviewZoomClass = () => {
    if (!map || !overviewMapEl) return;
    overviewMapEl.classList.toggle('map-overview-zoom', map.getZoom() <= 8);
  };
  map.on('zoomend', syncOverviewZoomClass);
  syncOverviewZoomClass();
  if ((window.innerWidth || 0) <= 768) {
    map.fitBounds(overviewLatLngBounds(), {
      paddingTopLeft: [12, 48], paddingBottomRight: [12, 16], animate: false,
    });
  }

  // 圖層面板點擊不穿透到地圖
  const fabWrap = document.getElementById('layer-fab-wrap');
  L.DomEvent.disableClickPropagation(fabWrap);
  L.DomEvent.disableScrollPropagation(fabWrap);

  // 批次 4：免費免 Key 底圖（取代需 API Key 的 CARTO）；離線時靜默失敗
  const BASEMAP_SOURCES = {
    none: null,
    nlsc_emap: {
      url: 'https://wmts.nlsc.gov.tw/wmts/EMAP/default/GoogleMapsCompatible/{z}/{y}/{x}',
      attribution: '內政部國土測繪中心・臺灣通用電子地圖',
      maxZoom: 18,
    },
    nlsc_photo: {
      url: 'https://wmts.nlsc.gov.tw/wmts/PHOTO2/default/GoogleMapsCompatible/{z}/{y}/{x}',
      attribution: '內政部國土測繪中心・臺灣正射衛星影像',
      maxZoom: 18,
    },
  };
  const BLANK_TILE = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
  layers.basemap = null;
  function setBasemap(src) {
    const def = (BASEMAP_SOURCES && BASEMAP_SOURCES[src]) || null;
    const status = document.getElementById('basemap-status');
    if (layers.basemap) { map.removeLayer(layers.basemap); layers.basemap = null; }
    if (!def) { if (status) status.textContent = '無底圖（純縣市向量）'; return; }
    try {
      const tl = L.tileLayer(def.url, {
        attribution: def.attribution,
        maxZoom: def.maxZoom,
        opacity: 0.9,
        errorTileUrl: BLANK_TILE,
      });
      tl.on('tileerror', function () { /* 離線環境靜默忽略圖磚錯誤 */ });
      tl.on('load', function () {
        const s = document.getElementById('basemap-status');
        if (s) s.textContent = '免費底圖已連線';
      });
      tl.addTo(map);
      layers.basemap = tl;
      if (status) status.textContent = '免費底圖載入中…';
    } catch (err) {
      if (status) status.textContent = '免費底圖不可用（已靜默忽略）';
    }
  }
  document.querySelectorAll('input[name="basemap-src"]').forEach(r => {
    r.addEventListener('change', e => { if (e.target.checked) setBasemap(e.target.value); });
  });

  layers.counties = L.geoJSON(D.taiwan_counties, {
    style: { color: '#64748b', weight: 1.1, fillColor: '#f8fafc', fillOpacity: 0.94 },
  }).addTo(map);

  layers.parks = L.geoJSON(D.science_parks, {
    style: f => ({ color: PARK_COLORS[f.properties.park_id] || '#8b1e2d', weight: 2.5, fillOpacity: 0.32 }),
    onEachFeature: (f, lyr) => {
      const p = f.properties;
      if (p.park_id && lyr.getBounds && lyr.getBounds().isValid()) {
        const bounds = parkBoundsById[p.park_id] ||= L.latLngBounds([]);
        bounds.extend(lyr.getBounds());
      }
      /* 批次 5：園區多邊形彈窗補官方日用水量（G-1 用水量表） */
      const pwAll = (typeof D !== 'undefined' && D) ? (D.park_water_usage || {}) : {};
      const pkW = (pwAll.by_park || {})[p.park_id] || null;
      let waterPop = '';
      if (pkW) {
        const wSrc = safeUrl(pwAll.source_url);
        const wPct = fmtPctVal(pkW.latest_reclaimed_pct);
        waterPop = `<br/>日用水量（${escHtml(pwAll.latest_roc_label || '—')}）：全轄 <strong>${escHtml(fmtWanCmd(pkW.latest_total_cmd))} CMD</strong>／主基地 ${escHtml(fmtWanCmd(pkW.latest_main_cmd))} CMD（再生水 ${escHtml(wPct)}）`
          + (wSrc ? `<br/><a href="${escHtml(wSrc)}" target="_blank" rel="noopener noreferrer">國科會 G-1 用水量表 ↗</a>` : '');
      }
      lyr.bindPopup(`<strong>${p.name}</strong><br/>面積：約 ${p.area_km2} km²<br/>來源：${p.source}${waterPop}`);
      lyr.on('click', () => selectPark(p.park_id));
      // 批次 4：保存原始實測配色與園區 id，供模擬器即時重塗／還原
      lyr._park_id = p.park_id;
      lyr._origStyle = { color: PARK_COLORS[p.park_id] || '#8b1e2d', weight: 2.5, fillOpacity: 0.32 };
    }
  }).addTo(map);

  layers.manual = L.geoJSON(D.hsp_manual_compare, {
    style: { color: '#111827', weight: 2, dashArray: '6,5', fillOpacity: 0.05 },
    onEachFeature: (f, lyr) => lyr.bindPopup(`<strong>${f.properties.name}</strong><br/>面積：約 ${f.properties.area_km2} km²<br/>來源：${f.properties.source}`),
  }).addTo(map);

  // 園區主基地 ↔ 供應水庫連線（起點固定使用 D.park_anchors 主基地代表點）
  const anchors = D.park_anchors || {};
  for (const [id, anchor] of Object.entries(anchors)) {
    if (!parkBoundsById[id] && anchor && anchor.length === 2) {
      parkBoundsById[id] = L.latLngBounds([anchor]);
    }
  }

  // invalidateSize 可單獨觸發 moveend，避免側欄收合改變選取園區。
  let viewMoving = false;
  map.on('movestart', () => { viewMoving = true; });
  map.on('moveend', () => {
    const moved = viewMoving;
    viewMoving = false;
    if (isProgrammaticMove) {
      finishMapMove();
      return;
    }
    if (!moved || !document.getElementById('view-map').getClientRects().length) return;
    const z = map.getZoom();
    const center = map.getCenter();
    const viewBounds = map.getBounds();
    const parks = Object.entries(parkBoundsById);
    if (z >= 9) {
      const nearest = parks.map(([id, bounds]) => ({
        id, visible: viewBounds.intersects(bounds), distance: center.distanceTo(bounds.getCenter()),
      })).sort((a, b) => b.visible - a.visible || a.distance - b.distance)[0];
      if (nearest && nearest.id !== activeParkId && (nearest.visible || nearest.distance <= 55000)) {
        selectPark(nearest.id, { syncMap: false });
      }
    } else if (z <= 8 && activeParkId !== 'all' &&
               parks.filter(([, bounds]) => viewBounds.contains(bounds.getCenter())).length >= 2) {
      selectPark('all', { syncMap: false });
    }
  });
  const linkLines = [];
  D.config.parks.forEach(p => {
    const anchor = anchors[p.park_id];
    let start = null;
    if (anchor && anchor.length === 2) {
      start = [Number(anchor[0]), Number(anchor[1])];   // [lat, lon]
    } else {
      const pf = D.science_parks.features.find(f => f.properties.park_id === p.park_id);
      if (pf) {
        const c = L.geoJSON(pf).getBounds().getCenter();
        start = [c.lat, c.lng];
      }
    }
    if (!start) return;
    p.reservoirs.forEach(r => {
      const line = L.polyline([start, [r.lat, r.lon]], {
        color: PARK_COLORS[p.park_id], weight: 1.8, dashArray: '4,5', opacity: 0.7
      });
      // 批次 4：保留每條供水線對應的園區 id 與原始配色
      line._park_id = p.park_id;
      line._origStyle = { color: PARK_COLORS[p.park_id], weight: 1.8, dashArray: '4,5', opacity: 0.7 };
      linkLines.push(line);
    });
  });
  layers.linkLines = linkLines;
  layers.links = L.layerGroup(linkLines).addTo(map);

  // 水庫多邊形 + 點位（批次 4：分開保存，供模擬器即時重塗）
  const resGroup = L.layerGroup();
  layers.resPolys = L.geoJSON(D.key_reservoir_polygons, {
    style: f => ({ color: pctColor(f.properties.latest_storage_pct), weight: 1.8, fillOpacity: 0.45 }),
    onEachFeature: (f, lyr) => {
      lyr._res = f.properties;
      lyr._origStyle = { color: pctColor(f.properties.latest_storage_pct), weight: 1.8, fillOpacity: 0.45 };
    }
  }).addTo(resGroup);
  layers.resPoints = [];
  L.geoJSON(D.key_reservoirs, {
    pointToLayer: (f, ll) => L.circleMarker(ll, {
      radius: f.properties.reservoir_id === 23 ? 9 : 7,
      fillColor: pctColor(f.properties.latest_storage_pct),
      color: '#fff', weight: 2, fillOpacity: 0.95
    }),
    onEachFeature: (f, lyr) => {
      const r = f.properties;
      lyr.bindPopup(`<strong>${r.name}</strong> [${r.station_no}]<br/>2026-12-23 蓄水率：<strong>${r.latest_storage_pct ?? '—'}%</strong><br/>角色：${r.role}<br/>舊表跳變警示：${r.db_single_day_jumps} 筆`);
      lyr.on('click', () => selectPark(r.park_id));
      // 批次 4：保存水庫識別資訊與原始配色
      lyr._res = r;
      lyr._reservoir_id = r.reservoir_id;
      lyr._park_id = r.park_id;
      lyr._name = r.name;
      lyr._latest_storage_pct = r.latest_storage_pct;
      lyr._origStyle = {
        fillColor: pctColor(r.latest_storage_pct), color: '#fff', weight: 2, fillOpacity: 0.95
      };
      layers.resPoints.push(lyr);
    }
  }).addTo(resGroup);
  layers.res = resGroup.addTo(map);

  layers.stations = L.geoJSON(D.selected_cwa_stations, {
    pointToLayer: (f, ll) => L.circleMarker(ll, {
      radius: 4.5,
      fillColor: f.properties.station_class === 'rain_only' ? '#1b7a4f' : '#1d5b9b',
      color: '#fff', weight: 1, fillOpacity: 0.9
    }),
    onEachFeature: (f, lyr) => {
      const s = f.properties;
      lyr.bindPopup(`<strong>${s.stname}（${s.stno}）</strong><br/>類型：${s.station_class === 'rain_only' ? '雨量站' : '氣象／農業站'}<br/>設站：${s.opened}<br/>服務水庫：${(s.serves_reservoirs||[]).join('、')}`);
    }
  }).addTo(map);

  // ===== 批次 4：三組獨立地圖標籤圖層（Label） =====
  const labelsParks = [];
  const parkById = Object.create(null);
  D.config.parks.forEach(park => { parkById[park.park_id] = park; });
  const seenParkIds = new Set();
  (D.science_parks.features || []).forEach(f => {
    const p = f.properties || {};
    const pid = p.park_id;
    if (!pid || seenParkIds.has(pid)) return;
    seenParkIds.add(pid);
    const liveScore = parkById[pid] ? riskOf(parkById[pid]).score : 1;
    let pos = null;
    const a = anchors[pid];
    if (a && a.length === 2) pos = [Number(a[0]), Number(a[1])];
    else {
      const c = L.geoJSON(f).getBounds().getCenter();
      pos = [c.lat, c.lng];
    }
    const col = PARK_COLORS[pid] || '#8b1e2d';
    const shortPark = { hsinchu: '竹科', central: '中科', southern: '南科' }[pid] || (p.name || '');
    const mk = L.marker(pos, {
      icon: parkLabelIcon(pid, shortPark, col, liveScore, false),
      interactive: false, keyboard: false, zIndexOffset: 500,
    });
    mk._park_id = pid;
    mk._short = shortPark;
    mk._park_color = col;
    mk._live_score = liveScore;
    mk._sim = false;
    labelsParks.push(mk);
  });
  layers.labelsParks = L.layerGroup(labelsParks).addTo(map);

  const labelsRes = [];
  (D.key_reservoirs.features || []).forEach(f => {
    const r = f.properties || {};
    const lat = Number(r.lat), lon = Number(r.lon);
    if (!isFinite(lat) || !isFinite(lon)) return;
    const short = resShortName(r);
    const pct = r.latest_storage_pct;
    const txt = (pct === null || pct === undefined) ? `${short} —` : `${short} ${Number(pct).toFixed(1)}%`;
    const resCode = r.station_no || r.reservoir_code || '';
    const mk = L.marker([lat, lon], {
      icon: resLabelIcon(txt, false, resCode), interactive: false, keyboard: false, zIndexOffset: 600,
    });
    mk._res = r; mk._short = short; mk._label_text = txt; mk._sim = false; mk._code = resCode;
    labelsRes.push(mk);
  });
  layers.labelsRes = L.layerGroup(labelsRes).addTo(map);

  const labelsStations = [];
  (D.selected_cwa_stations.features || []).forEach(f => {
    const s = f.properties || {};
    const c = (f.geometry || {}).coordinates || [];
    const lat = Number(s.lat !== undefined && s.lat !== null ? s.lat : c[1]);
    const lon = Number(s.lon !== undefined && s.lon !== null ? s.lon : c[0]);
    if (!isFinite(lat) || !isFinite(lon)) return;
    const mk = L.marker([lat, lon], {
      icon: L.divIcon({
        className: 'map-lbl-wrap',
        html: `<span class="map-lbl-stn">${escHtml(s.stname || '')}</span>`,
        iconSize: [0, 0],
      }),
      interactive: false, keyboard: false, zIndexOffset: 400,
    });
    labelsStations.push(mk);
  });
  // 測站名稱標籤預設不加入地圖（勾選 #lyr-lbl-stations 才顯示，避免擁擠）
  layers.labelsStations = L.layerGroup(labelsStations);

  const toggleMap = [
    ['lyr-counties', 'counties'],
    ['lyr-parks', 'parks'],
    ['lyr-manual', 'manual'],
    ['lyr-res', 'res'],
    ['lyr-links', 'links'],
    ['lyr-stations', 'stations'],
  ];
  toggleMap.forEach(([id, key]) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('change', e => {
      if (!layers[key]) return;
      if (e.target.checked) map.addLayer(layers[key]);
      else map.removeLayer(layers[key]);
    });
  });
  // 批次 4：Label 開關（園區＋水庫預設開啟、測站名稱預設關閉）
  const labelToggleMap = [
    ['lyr-lbl-parks', 'labelsParks'],
    ['lyr-lbl-res', 'labelsRes'],
    ['lyr-lbl-stations', 'labelsStations'],
  ];
  labelToggleMap.forEach(([id, key]) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('change', e => {
      if (!layers[key]) return;
      if (e.target.checked) map.addLayer(layers[key]);
      else map.removeLayer(layers[key]);
    });
  });
}

/* ============================================================
   批次 4：模擬器 ⇄ 地圖全面連動（重塗配色 / Label / 橫幅）
   ============================================================ */
function eachLayerOf(grp, cb) {
  if (!grp) return;
  if (typeof grp.eachLayer === 'function') { grp.eachLayer(cb); return; }
  if (Array.isArray(grp)) grp.forEach(cb);
}
function simPresetLabelOf(preset) {
  if (preset === 'dry_yellow') return '偏乾黃燈';
  if (preset === 'drought2021') return '2021 大旱重演';
  if (preset === 'live') return '即時實測';
  return '自訂情境';
}
/* simState = null → 實測模式；否則 { storage, impact, preset } */
window.applySimToMap = function (simState) {
  const banner = document.getElementById('map-sim-banner');
  const bannerText = document.getElementById('map-sim-banner-text');
  if (!simState) {
    // ---- 實測模式：隱藏橫幅、還原全部原始配色與 Label ----
    if (banner) banner.hidden = true;
    eachLayerOf(layers.parks, l => { if (l._origStyle) l.setStyle(l._origStyle); });
    eachLayerOf(layers.links, l => { if (l._origStyle) l.setStyle(l._origStyle); });
    eachLayerOf(layers.resPolys, l => { if (l._origStyle) l.setStyle(l._origStyle); });
    eachLayerOf(layers.resPoints, l => { if (l._origStyle) l.setStyle(l._origStyle); });
    eachLayerOf(layers.labelsParks, mk => {
      if (!mk._sim) return;
      mk._sim = false;
      mk.setIcon(parkLabelIcon(mk._park_id, mk._short, mk._park_color, mk._live_score, false));
    });
    eachLayerOf(layers.labelsRes, mk => {
      if (!mk._sim) return;
      mk._sim = false;
      mk.setIcon(resLabelIcon(mk._label_text, false, mk._code));
    });
    return;
  }
  // ---- 模擬模式：計算五級燈號 → 全圖重塗 ----
  const storage = Number(simState.storage);
  const impact = Number(simState.impact) || 3;
  const lv = simLevelFromStorage(storage);
  const score = lv * impact;
  const light = lightOf(score);
  const color = light.color;
  if (banner) banner.hidden = false;
  if (bannerText) {
    bannerText.textContent = `🧪 模擬模式：${simPresetLabelOf(simState.preset)}｜蓄水率 ${storage}%｜I${impact} → ${score}/25 分（${light.label}）`;
  }
  eachLayerOf(layers.parks, l => l.setStyle({ color, weight: 3.5, fillOpacity: 0.55 }));
  eachLayerOf(layers.links, l => l.setStyle({ color, weight: 3, opacity: 0.95 }));
  eachLayerOf(layers.resPolys, l => l.setStyle({ color, weight: 2.5, fillOpacity: 0.55 }));
  eachLayerOf(layers.resPoints, l => l.setStyle({ fillColor: color, color: '#fff', weight: 2, fillOpacity: 0.95 }));
  eachLayerOf(layers.labelsParks, mk => {
    mk._sim = true;
    mk.setIcon(parkLabelIcon(mk._park_id, mk._short, color, score, true));
  });
  eachLayerOf(layers.labelsRes, mk => {
    mk._sim = true;
    mk.setIcon(resLabelIcon(`${mk._short || ''} ${Math.round(storage)}% 模`, true, mk._code));
  });
};
function syncSimToMap() {
  if (typeof window.applySimToMap !== 'function') return;
  if (!SIM.active) { window.applySimToMap(null); return; }
  window.applySimToMap({ storage: Number(SIM.storage), impact: Number(SIM.impact), preset: SIM.preset });
}

renderPanel('all');

/* ============================================================================
   批次 3B：側邊欄導覽 + 後台管理與手動重訓（雙模式控制器）
   ------------------------------------------------------------------------
   模式 A（同源 HTTP）：API_BASE = ''，啟動時自動偵測 /api/health
   模式 B（本機離線 file:）：不自動探測（避免 console 紅色 network error），
           以內嵌 D.model_registry_by_park / D.m2_audit_meta 渲染離線畫面，
           僅在使用者主動點「🔄 偵測本機後台」時才探測 127.0.0.1:8765
   ========================================================================== */
const isHttpOrigin = (location.protocol === 'http:' || location.protocol === 'https:');
let API_BASE = '';
let backendOnline = false;
let activeJobId = null;
let jobTimer = null;
let opsJobTimer = null;
let adminModelRows = [];
let promoteTarget = null;
let currentAdminView = '3d';
const CLI_CMD = 'D:\\master_thesis\\啟動儀表板與後台.bat';
const ORIG_THESIS_HREF = (document.getElementById('sb-thesis-link') || {}).getAttribute
  ? document.getElementById('sb-thesis-link').getAttribute('href')
  : './論文資料視覺化儀表板.html';

function adminById(id) { return document.getElementById(id); }
function adminByAll(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }
function adminSetHidden(node, hide) {
  if (!node) return;
  node.hidden = !!hide;
  node.style.display = hide ? 'none' : '';
}

/* ---------- 小工具 ---------- */
function fmtNum(v, digits) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return '—';
  return n.toFixed(digits === undefined ? 4 : digits);
}
function fmtCount(v) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return n.toLocaleString('en-US');
}
function fmtDuration(sec) {
  if (sec === null || sec === undefined || sec === '') return '—';
  const n = Number(sec);
  if (!isFinite(n)) return '—';
  if (n < 60) return n + ' 秒';
  const m = Math.floor(n / 60);
  return m + ' 分 ' + (n - m * 60) + ' 秒';
}
function statusLabel(s) {
  const k = String(s || '').toLowerCase();
  if (k === 'running') return '執行中';
  if (k === 'pending' || k === 'queued') return '等待中';
  if (k === 'completed' || k === 'completed_ok' || k === 'success' || k === 'succeeded' || k === 'ok') return '完成';
  if (k === 'partial' || k === 'partially_completed' || k === 'partially_completed_ok') return '部分完成';
  if (k === 'failed' || k === 'error') return '失敗';
  if (k === 'cancelled' || k === 'canceled') return '已取消';
  return s ? String(s) : '—';
}
function statusBadgeClass(s) {
  const k = String(s || '').toLowerCase();
  if (k === 'completed' || k === 'completed_ok' || k === 'success' || k === 'succeeded' || k === 'ok') return 'b-ok';
  if (k === 'partial' || k === 'partially_completed' || k === 'partially_completed_ok') return 'b-warn';
  if (k === 'failed' || k === 'error') return 'b-danger';
  if (k === 'cancelled' || k === 'canceled') return 'b-warn';
  return 'b-blue';
}

/* ---------- 後台連線狀態 ---------- */
function setBackendPill(online) {
  const pill = adminById('backend-status-pill');
  if (!pill) return;
  pill.textContent = online ? '🟢 後台連線中' : '⚪ 離線預覽';
  pill.classList.toggle('online', !!online);
  pill.classList.toggle('offline', !online);
  pill.title = online ? '本機後台已連線' : '離線預覽模式：本機後台尚未啟動';
}
function setOfflineBanners(hidden) {
  ['offline-banner-models', 'offline-banner-ops'].forEach(function (id) {
    adminSetHidden(adminById(id), !!hidden);
  });
}
function setThesisLink(href) {
  const a = adminById('sb-thesis-link');
  if (!a) return;
  a.setAttribute('href', href || ORIG_THESIS_HREF || './論文資料視覺化儀表板.html');
}
function setMsgBox(id, html, kind) {
  const n = adminById(id);
  if (!n) return;
  n.innerHTML = html;
  n.classList.remove('ok', 'error');
  if (kind) n.classList.add(kind);
}
function getAdminCsrfToken() {
  if (sessionCsrfToken) return sessionCsrfToken;
  const m = document.querySelector('meta[name="admin-csrf-token"]');
  return m ? (m.getAttribute('content') || '') : '';
}
async function apiRequest(path, options) {
  const extra = options || {};
  const headers = Object.assign({ 'Accept': 'application/json' }, extra.headers || {});
  const tok = getAdminCsrfToken();
  if (tok) headers['X-Admin-Token'] = tok;
  const opts = Object.assign({}, extra, { headers: headers });
  const res = await fetch(API_BASE + path, opts);
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  return { ok: res.ok, status: res.status, data: data || {} };
}

/* ---------- 視圖切換與側邊欄 ---------- */
function closeMobileDrawer() {
  const shell = adminById('app-shell');
  if (shell) shell.classList.remove('mobile-open');
  const tg = adminById('sidebar-toggle');
  if (tg) tg.setAttribute('aria-expanded', 'false');
}
/* ---------- 3D 視圖（iframe）生命週期：延遲載入 / 暫停 / 恢復 ---------- */
function getFrame3D() { return adminById('frame-3d'); }
function postToFrame3D(msg) {
  const frame = getFrame3D();
  if (!frame || !frame.contentWindow) return;
  try { frame.contentWindow.postMessage(msg, location.origin); } catch (err) { /* 忽略跨網域訊息錯誤 */ }
}
function pause3D() {
  const frame = getFrame3D();
  if (!frame || !isHttpOrigin) return;
  if (!frame.getAttribute('src')) return;
  postToFrame3D({ type: 'PAUSE_3D' });
}
function enter3D() {
  const frame = getFrame3D();
  const offline = adminById('cc3d-offline-msg');
  if (!frame) return;
  if (!isHttpOrigin) {
    adminSetHidden(frame, true);
    if (offline) adminSetHidden(offline, false);
    return;
  }
  if (offline) adminSetHidden(offline, true);
  adminSetHidden(frame, false);
  if (!frame.getAttribute('src')) {
    frame.setAttribute('src', frame.dataset.src || '/3d');
  } else {
    postToFrame3D({ type: 'RESUME_3D' });
  }
}
function bind3DControls() {
  /* 重新載入 3D 按鈕已移除，此處保留函式以維持既有呼叫端相容性。 */
}
function switchAdminView(view) {
  const target = (view === 'admin-models' || view === 'admin-ops' || view === 'admin-db' || view === 'admin-health' || view === 'news' || view === '3d') ? view : '3d';
  const prev = currentAdminView;
  if (prev === '3d' && target !== '3d') pause3D();
  currentAdminView = target;
  ['map', 'admin-models', 'admin-ops', 'admin-db', 'admin-health', 'news', '3d'].forEach(function (v) {
    adminSetHidden(adminById('view-' + v), v !== target);
  });
  adminByAll('.sb-item[data-view]').forEach(function (btn) {
    const on = (btn.dataset.view === target);
    btn.classList.toggle('active', on);
    if (on) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  const pn = adminById('park-nav');
  if (pn) pn.style.display = 'none';
  if (window.innerWidth <= 960) closeMobileDrawer();
  setTimeout(function () {
    if (typeof map !== 'undefined' && map && typeof map.invalidateSize === 'function') map.invalidateSize();
  }, 200);
  if (target === '3d') { bind3DControls(); enter3D(); return; }
  if (target === 'news') { loadNewsPage(true); return; }
  if (target === 'admin-db') {
    if (backendOnline) loadDbBrowserTables();
    else showDbOfflineNotice();
    return;
  }
  if (target === 'admin-health') {
    if (backendOnline) loadDataHealth();
    else showHealthOfflineNotice();
    return;
  }
  if (backendOnline) {
    if (target === 'admin-models') refreshModels();
    if (target === 'admin-ops') { refreshStatus(); refreshJobs(); }
  }
}
function bindSidebar() {
  const tg = adminById('sidebar-toggle');
  if (tg) {
    tg.addEventListener('click', function () {
      const shell = adminById('app-shell');
      if (!shell) return;
      if (window.innerWidth > 960) {
        const collapsed = shell.classList.toggle('sidebar-collapsed');
        tg.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      } else {
        const opened = shell.classList.toggle('mobile-open');
        tg.setAttribute('aria-expanded', opened ? 'true' : 'false');
      }
      setTimeout(function () {
        if (typeof map !== 'undefined' && map && typeof map.invalidateSize === 'function') map.invalidateSize();
      }, 200);
    });
  }
  const bd = adminById('sb-backdrop');
  if (bd) bd.addEventListener('click', closeMobileDrawer);
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' || e.key === 'Esc') {
      const shell = adminById('app-shell');
      if (shell && shell.classList.contains('mobile-open')) closeMobileDrawer();
    }
  });
  adminByAll('.sb-item[data-view]').forEach(function (btn) {
    btn.addEventListener('click', function () { switchAdminView(btn.dataset.view); });
  });
  const pn = adminById('park-nav');
  if (pn) pn.addEventListener('click', function () {
    if (currentAdminView !== 'map') switchAdminView('map');
  });
}

/* ---------- 模型登錄表 ---------- */
function roleBadgeHtml(role) {
  const k = String(role || '').toLowerCase();
  if (k === 'champion') return '<span class="badge b-ok">champion</span>';
  if (k === 'challenger') return '<span class="badge b-warn">challenger</span>';
  if (k === 'retired') return '<span class="badge" style="background:#eef1f5;color:#475569;border-color:#dfe4ea">retired</span>';
  return '<span class="badge b-blue">' + escHtml(role || '—') + '</span>';
}
function renderAdminModels(rows, offline) {
  const tbody = adminById('admin-models-tbody');
  if (!tbody) return;
  adminModelRows = (rows || []).filter(function (r) { return r && typeof r === 'object'; });
  if (!adminModelRows.length) {
    tbody.innerHTML = '<tr><td colspan="10">' +
      (offline ? '離線預覽：內嵌模型登錄快照為空（尚未產出 risk.model_registry 資料）。'
               : '目前沒有模型登錄紀錄。') + '</td></tr>';
    return;
  }
  const body = adminModelRows.map(function (r) {
    const hz = (r.horizon === null || r.horizon === undefined || r.horizon === '')
      ? '—' : 'h' + escHtml(r.horizon);
    const qcOk = (r.qc_passed === true);
    const qcBadge = qcOk
      ? '<span class="badge b-ok">✅ 通過</span>'
      : '<span class="badge b-danger">❌ 未通過</span>';
    let action;
    if (offline) {
      action = '<span class="badge">需連線</span>';
    } else if (!qcOk) {
      action = '<span class="badge b-danger" style="opacity:.7;">QC 未過</span>';
    } else if (String(r.role || '').toLowerCase() === 'champion') {
      action = '<span class="badge b-ok">現行 Champion</span>';
    } else {
      action = '<button type="button" class="btn-secondary" data-promote-id="' + escHtml(r.model_id || '') + '">設為 Champion</button>';
    }
    const reasonRaw = String(r.promoted_reason || '');
    const reasonText = reasonRaw ? reasonRaw : '—';
    const reasonShort = reasonRaw.length > 160 ? reasonRaw.slice(0, 160) + '…' : reasonRaw;
    return '<tr>' +
      '<td><strong>' + escHtml(r.park_id || '—') + '</strong></td>' +
      '<td>' + hz + '</td>' +
      '<td class="cell-model-version">' + escHtml(r.model_version || '—') + '</td>' +
      '<td class="cell-role">' + roleBadgeHtml(r.role) + '</td>' +
      '<td>' + escHtml(fmtNum(r.val_rmse, 4)) + '</td>' +
      '<td>' + escHtml(fmtNum(r.val_mae, 4)) + '</td>' +
      '<td class="cell-qc">' + qcBadge + '</td>' +
      '<td>' + escHtml(r.train_data_latest || '—') + '</td>' +
      '<td class="cell-reason"' + (reasonRaw ? ' title="' + escHtml(reasonText) + '"' : '') + '>' + escHtml(reasonShort) + '</td>' +
      '<td class="cell-action">' + action + '</td>' +
      '</tr>';
  }).join('');
  tbody.innerHTML = body;
}
function renderOfflineModels() {
  const byPark = (typeof D !== 'undefined' && D.model_registry_by_park) ? D.model_registry_by_park : {};
  const rows = [];
  Object.keys(byPark).forEach(function (pid) {
    (byPark[pid] || []).forEach(function (r) {
      if (!r || typeof r !== 'object') return;
      const h = (r.horizon === null || r.horizon === undefined) ? 'x' : r.horizon;
      rows.push({
        model_id: [pid, 'h' + h, r.model_version || 'na'].join('-'),
        park_id: r.park_id || pid,
        horizon: r.horizon,
        model_version: r.model_version,
        role: r.role,
        val_rmse: r.val_rmse,
        val_mae: r.val_mae,
        qc_passed: r.qc_passed,
        train_data_latest: r.train_data_latest,
        inference_data_latest: r.inference_data_latest,
        promoted_reason: r.promoted_reason,
        artifact_path: r.artifact_path,
        last_trained_at: r.last_trained_at
      });
    });
  });
  rows.sort(function (a, b) {
    const pa = String(a.park_id || '').localeCompare(String(b.park_id || ''));
    if (pa !== 0) return pa;
    return (Number(a.horizon) || 0) - (Number(b.horizon) || 0);
  });
  renderAdminModels(rows, true);
}
async function refreshModels() {
  if (!backendOnline) { renderOfflineModels(); return; }
  try {
    const r = await apiRequest('/api/models');
    if (r.ok && r.data && Array.isArray(r.data.rows)) {
      renderAdminModels(r.data.rows, false);
    } else {
      renderAdminModels([], false);
    }
  } catch (e) {
    setMsgBox('retrain-msg', '⚠️ 模型登錄載入失敗：' + escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

/* ---------- 選項 A 晉升確認 ---------- */
function promoteTargetText(r) {
  return '目標模型：' + (r.park_id || '—') + ' ｜ ' +
    (r.horizon !== null && r.horizon !== undefined ? 'h' + r.horizon : '—') + ' ｜ 版本 ' + (r.model_version || '—') +
    ' ｜ 目前角色 ' + (r.role || '—') +
    ' ｜ Val RMSE ' + fmtNum(r.val_rmse, 4) + ' pp ｜ Val MAE ' + fmtNum(r.val_mae, 4) + ' pp' +
    ' ｜ QC ' + (r.qc_passed === true ? '已通過' : '未通過');
}
function openPromoteBox(r) {
  promoteTarget = r;
  const box = adminById('promote-box');
  if (!box) return;
  const t = adminById('promote-target');
  if (t) t.textContent = promoteTargetText(r);
  const g = box.querySelector('.promote-guard');
  if (g && g.parentNode) g.parentNode.removeChild(g);
  box.hidden = false;
  box.style.display = 'block';
}
function closePromoteBox() {
  const box = adminById('promote-box');
  if (!box) return;
  box.hidden = true;
  box.style.display = 'none';
  promoteTarget = null;
}
function setPromoteGuard(text) {
  const box = adminById('promote-box');
  if (!box) return;
  let g = box.querySelector('.promote-guard');
  if (!g) {
    g = document.createElement('div');
    g.className = 'promote-guard msg-box error';
    g.style.marginTop = '8px';
    box.appendChild(g);
  }
  g.textContent = text;
}
async function confirmPromote() {
  if (!promoteTarget) {
    setPromoteGuard('尚未選擇目標模型，請先於模型登錄表點選「設為 Champion」。');
    return;
  }
  const reasonEl = adminById('promote-reason');
  const ovrEl = adminById('promote-override');
  const reason = reasonEl ? String(reasonEl.value || '').trim() : '';
  const override = ovrEl ? !!ovrEl.checked : false;
  if (reason.length < 4) {
    setPromoteGuard('請填寫至少 4 個字元的晉升／覆寫原因後再送出。');
    return;
  }
  const payload = { model_id: promoteTarget.model_id, manual_override: override, reason: reason };
  try {
    const r = await apiRequest('/api/models/promote', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (r.ok) {
      setPromoteGuard('✅ 晉升已登錄，模型登錄表重新整理中…');
      setTimeout(function () { closePromoteBox(); }, 1200);
      refreshModels();
      return;
    }
    if (r.status === 409 && r.data && r.data.requires_override) {
      const why = r.data.reason || r.data.guard_reason || r.data.message || r.data.detail || '守門判定未通過（後台未提供原因）';
      setPromoteGuard('⛔ 守門判定攔截：' + why +
        '。若你已人工複核確認要覆寫，請勾選「強制人工覆寫」並填寫至少 4 字理由後再次送出。');
      return;
    }
    const why = (r.data && (r.data.error || r.data.message)) || ('HTTP ' + r.status);
    setPromoteGuard('❌ 晉升失敗：' + why);
  } catch (e) {
    setPromoteGuard('❌ 晉升失敗（連線錯誤）：' + (e && e.message ? e.message : '未知錯誤'));
  }
}

/* ---------- 手動重訓 ---------- */
function collectRetrainParams() {
  const parks = adminByAll('input[name="retrain-park"]:checked').map(function (i) { return i.value; });
  const horizons = adminByAll('input[name="retrain-horizon"]:checked').map(function (i) { return Number(i.value); });
  const modeEl = document.querySelector('input[name="retrain-mode"]:checked');
  const yearEl = adminById('retrain-start-year');
  const g = adminById('opt-auto-gate');
  const d = adminById('opt-dry-run');
  const rb = adminById('opt-rebuild-after');
  return {
    parks: parks,
    horizons: horizons,
    mode: modeEl ? modeEl.value : 'quick',
    train_start_year: yearEl ? Number(yearEl.value) : null,
    auto_gate: g ? !!g.checked : false,
    dry_run: d ? !!d.checked : false,
    rebuild_after: rb ? !!rb.checked : false
  };
}
async function startRetrain() {
  if (!backendOnline) {
    setMsgBox('retrain-msg',
      '目前為離線預覽模式，請雙擊 <code>' + escHtml(CLI_CMD) + '</code> 啟動本機後台後再點重訓。', 'error');
    return;
  }
  const p = collectRetrainParams();
  if (!p.parks.length) { setMsgBox('retrain-msg', '⚠️ 請至少勾選 1 個園區。', 'error'); return; }
  if (!p.horizons.length) { setMsgBox('retrain-msg', '⚠️ 請至少勾選 1 個預測期（7 或 14 天）。', 'error'); return; }
  setMsgBox('retrain-msg', '⏳ 已送出重訓請求，等待後台回應…', 'ok');
  const payload = Object.assign({ action: 'retrain_models' }, p);
  try {
    const r = await apiRequest('/api/jobs/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify(payload)
    });
    const d = r.data || {};
    if (r.status === 202 || r.ok) {
      const jobId = d.job_id || d.id || d.active_job_id || null;
      if (jobId) {
        startPolling('models', jobId, 'admin-terminal-log');
        setMsgBox('retrain-msg', '🚀 重訓任務已啟動（任務 ID：' + escHtml(jobId) + '），日誌串流中…', 'ok');
      } else {
        setMsgBox('retrain-msg', '✅ 後台已接受請求（未回傳任務 ID），請查看即時終端機日誌。', 'ok');
      }
      refreshJobs();
      return;
    }
    if (r.status === 409) {
      const ex = d.job_id || d.active_job_id || null;
      setMsgBox('retrain-msg', '⚠️ 已有任務正在執行' + (ex ? '（任務 ID：' + escHtml(ex) + '）' : '') +
        '，已切換至該任務日誌。', 'error');
      if (ex) startPolling('models', ex, 'admin-terminal-log');
      return;
    }
    setMsgBox('retrain-msg', '❌ 啟動失敗：' + escHtml(d.error || d.message || ('HTTP ' + r.status)), 'error');
  } catch (e) {
    setMsgBox('retrain-msg', '❌ 啟動失敗（連線錯誤）：' + escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}
async function cancelJob() {
  if (!backendOnline || !activeJobId) {
    setMsgBox('retrain-msg', '⚠️ 目前沒有可取消的執行中任務。', 'error');
    return;
  }
  try {
    const r = await apiRequest('/api/jobs/' + encodeURIComponent(activeJobId) + '/cancel', {
      method: 'POST', headers: { 'Accept': 'application/json' }
    });
    if (r.ok || r.status === 202) {
      setMsgBox('retrain-msg', '⛔ 已送出取消指令（任務 ID：' + escHtml(activeJobId) + '）。', 'ok');
    } else {
      setMsgBox('retrain-msg', '❌ 取消失敗：' +
        escHtml((r.data && (r.data.error || r.data.message)) || ('HTTP ' + r.status)), 'error');
    }
  } catch (e) {
    setMsgBox('retrain-msg', '❌ 取消失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

/* ---------- 任務日誌輪詢 ---------- */
function stopPolling(kind) {
  if (kind === 'ops') {
    if (opsJobTimer) { clearInterval(opsJobTimer); opsJobTimer = null; }
  } else {
    if (jobTimer) { clearInterval(jobTimer); jobTimer = null; }
  }
}
function startPolling(kind, jobId, logId) {
  stopPolling(kind);
  activeJobId = jobId;
  const cancel = adminById('btn-cancel-job');
  if (cancel) cancel.disabled = false;
  const jid = adminById('term-job-id');
  if (jid) jid.textContent = String(jobId);
  pollJobOnce(kind, jobId, logId);
  const timer = setInterval(function () { pollJobOnce(kind, jobId, logId); }, 1000);
  if (kind === 'ops') opsJobTimer = timer; else jobTimer = timer;
}
async function pollJobOnce(kind, jobId, logId) {
  let r = null;
  try { r = await apiRequest('/api/jobs/' + encodeURIComponent(jobId)); }
  catch (e) { return; }
  if (!r) return;
  const job = (r.data && (r.data.job || r.data)) || {};
  const status = String(job.status || '').toLowerCase();
  const tail = job.log_tail || job.log_preview || '';
  const box = adminById(logId);
  if (box && tail) {
    box.textContent = String(tail);
    box.scrollTop = box.scrollHeight;
  }
  const badge = adminById('term-status-badge');
  if (badge) {
    badge.textContent = statusLabel(status);
    badge.className = 'badge ' + statusBadgeClass(status);
  }
  const jid = adminById('term-job-id');
  if (jid) jid.textContent = String(job.job_id || jobId);
  const elp = adminById('term-elapsed');
  if (elp) elp.textContent = fmtDuration(job.duration_sec);
  if (status && status !== 'running' && status !== 'pending' && status !== 'queued') {
    stopPolling(kind);
    const cancel = adminById('btn-cancel-job');
    if (cancel) cancel.disabled = true;
    refreshModels();
    refreshStatus();
    refreshJobs();
  }
}

/* ---------- 資料管線與稽核 ---------- */
function kpiSet(kpi, value) {
  const n = document.querySelector('#ops-kpi-grid [data-kpi="' + kpi + '"]');
  if (!n) return;
  n.textContent = value;
}
/* 批次 2B：KPI 補充說明（例如「水情相關 673 筆」） */
function kpiSubSet(kpi, value) {
  const n = document.querySelector('#ops-kpi-grid [data-kpi-sub="' + kpi + '"]');
  if (!n) return;
  n.textContent = (value === null || value === undefined) ? '' : String(value);
}
/* 批次 2B：從 /api/status 回應中取出 news_water_rows（整數），找不到回傳 null */
function newsWaterRowsOf(s) {
  const src = s || {};
  const cands = [
    src.news_water_rows,
    src.news && src.news.water_rows,
    src.row_counts && src.row_counts['news_water_rows'],
    src.row_counts && src.row_counts['automation.news_bulletins_water']
  ];
  for (let i = 0; i < cands.length; i++) {
    const v = cands[i];
    if (typeof v === 'number' && isFinite(v)) return v;
  }
  return null;
}
function renderOpsStatus(statusObj) {
  const s = statusObj || {};
  const rc = s.row_counts || {};
  const rf = s.recovery_flags || {};
  const rm = s.recovery_manifest || {};
  const v2 = rf['recovery_baselines_v2/COMPLETED.flag'] || {};
  const codis = (rc['automation.weather_daily'] !== undefined) ? rc['automation.weather_daily'] : rc['recovery.weather'];
  kpiSet('backend', backendOnline ? '🟢 已連線' : '⚪ 離線');
  kpiSet('postgres', s.db_connected ? '✅ 已連線' : '❌ 未連線');
  kpiSet('manifest', rm.exists ? (rm.sha256_ok ? '✅ sha256 通過' : '⚠️ sha256 不符') : '❌ 缺少 manifest');
  kpiSet('v2_marker', (v2.exists && v2.non_empty) ? '✅ COMPLETED' : '❌ 缺少 COMPLETED.flag');
  kpiSet('wra_rows', fmtCount(rc['automation.wra_reservoir_official_backfill']));
  kpiSet('codis_rows', fmtCount(codis));
  kpiSet('news_rows', fmtCount(rc['automation.news_bulletins']));
  const nwr = newsWaterRowsOf(s);
  kpiSubSet('news_rows', (nwr === null) ? '' : ('水情相關 ' + fmtCount(nwr) + ' 筆'));
  kpiSet('matrix_rows', fmtCount(rc['risk.matrix_5x5_daily']));
  const scheduler = s.scheduler || {};
  const sub = adminById('kpi-scheduler-sub');
  if (scheduler.present && scheduler.alive && scheduler.enabled) {
    const fmtTime = fmtIsoTime(scheduler.next_run_at).slice(0, 16);
    const lastStatusText = scheduler.last_status === 'success' ? '成功' :
      scheduler.last_status === 'failed' ? '失敗' : '尚未執行';
    kpiSet('scheduler', `🟢 運作中（每日 ${scheduler.schedule_time}）`);
    if (sub) sub.textContent = `下次：${fmtTime}｜上次：${lastStatusText}`;
  } else if (scheduler.present && scheduler.alive) {
    kpiSet('scheduler', '⏸️ 已暫停');
    if (sub) sub.textContent = 'SCHEDULER_ENABLED=false';
  } else {
    kpiSet('scheduler', '⚪ 未啟動');
    if (sub) sub.textContent = '尚未偵測到 Docker 排程心跳';
  }
  const log = adminById('ops-job-log');
  if (log && !log.textContent) {
    log.textContent = '狀態檢查完成。可於上方 KPI 卡檢視後台／資料庫狀態，並點選下方任一任務列檢視完整日誌。';
  }
}
function renderOfflineOps() {
  const audit = (typeof D !== 'undefined' && D.m2_audit_meta) ? D.m2_audit_meta : {};
  const totals = audit.qc_totals || {};
  const kappa = audit.kappa_report || {};
  const paths = audit.source_paths || {};
  kpiSet('backend', '⚪ 離線預覽');
  kpiSet('postgres', '— 離線無法查詢');
  kpiSet('manifest', paths.qc_summary ? '✅ QC 摘要存在' : '❌ 缺 QC 摘要');
  kpiSet('v2_marker', audit.human_gold_available ? '✅ 人工黃金檔存在' : '❌ 缺人工黃金檔');
  kpiSet('wra_rows', fmtCount(totals.gate1_physical_failures));
  kpiSet('codis_rows', fmtCount(totals.gate2_obs_date_mismatch));
  kpiSet('news_rows', fmtCount(totals.quarantine_records));
  kpiSet('matrix_rows', fmtCount(kappa.n_compared));
  kpiSet('scheduler', '離線預覽');
  const sub = adminById('kpi-scheduler-sub');
  if (sub) sub.textContent = '';
  const log = adminById('ops-job-log');
  if (log) {
    log.textContent =
      '離線預覽模式：以下為內嵌之 M2 稽核摘要（QC 六閘門總計 + Kappa 三方驗證）。\n' +
      '閘門1 物理失敗：' + fmtCount(totals.gate1_physical_failures) +
      '｜閘門2 觀測日期錯位：' + fmtCount(totals.gate2_obs_date_mismatch) +
      '｜閘門3 單日跳變：' + fmtCount(totals.gate3_single_day_jumps) +
      '｜閘門4 CQD 不一致：' + fmtCount(totals.gate4_cqd_discrepancies) +
      '｜隔離紀錄：' + fmtCount(totals.quarantine_records) + '\n' +
      'Kappa 報告：三方比較筆數 ' + fmtCount(kappa.n_compared) +
      '｜線性加權 Kappa ' + fmtNum(kappa.kappa_linear_weighted, 4) +
      '｜Quadratic 加權 Kappa ' + fmtNum(kappa.kappa_quadratic_weighted, 4) + '\n' +
      '註：離線模式無法查詢 PostgreSQL 實際列數，KPI 顯示的是離線可得的稽核指標。\n' +
      '請雙擊 ' + CLI_CMD + ' 啟動本機後台後再使用維運按鈕。';
  }
}
async function refreshStatus() {
  if (!backendOnline) { renderOfflineOps(); return; }
  try {
    const r = await apiRequest('/api/status');
    if (r.ok && r.data) {
      renderOpsStatus(r.data);
      const aj = r.data.active_job_id;
      if (aj && !jobTimer && !opsJobTimer) startPolling('ops', aj, 'ops-job-log');
    }
  } catch (e) { /* 靜默：狀態刷新失敗不噴錯 */ }
}
/* 批次 2B：ISO 時間戳轉為易讀格式；統一轉為台北時間（UTC+8，含秒）
   —— run_daily_pipeline 回傳 UTC（Z / +00:00），子步驟回傳 +08:00，
   直接去掉位移會造成兩者相差 8 小時，故一律換算為台北時間。 */
function fmtTaipeiSeconds(d) {
  const t = new Date(d.getTime() + 8 * 3600 * 1000);
  const p = function (n) { return String(n).padStart(2, '0'); };
  return t.getUTCFullYear() + '-' + p(t.getUTCMonth() + 1) + '-' + p(t.getUTCDate()) +
    ' ' + p(t.getUTCHours()) + ':' + p(t.getUTCMinutes()) + ':' + p(t.getUTCSeconds());
}
function fmtIsoTime(v) {
  if (v === null || v === undefined) return '—';
  let s = String(v).trim();
  if (!s) return '—';
  /* 有明確時區位移（Z / +08:00 / -05:00）時交由 Date 換算；無位移者視為 UTC。 */
  const hasOffset = /([+-]\d{2}:?\d{2}|Z)$/i.test(s);
  const d = new Date(hasOffset ? s : s.replace(' ', 'T') + 'Z');
  if (!isNaN(d.getTime())) return fmtTaipeiSeconds(d);
  /* 無法解析時退回清理後的原始字串 */
  s = s.replace(/([+-]\d{2}:?\d{2}|Z)$/i, '');
  s = s.replace('T', ' ');
  s = s.replace(/\.\d+$/, '');
  s = s.replace(/\s+/g, ' ').trim();
  return s || '—';
}
/* 批次 2B：清理任務摘要中的原始 JSON 片段 */
function fmtJobSummary(raw) {
  const s = String(raw === null || raw === undefined ? '' : raw).replace(/\s+/g, ' ').trim();
  if (!s) return { text: '—', title: '' };
  const jsonish = (s.indexOf('"registered_at":') >= 0) || (s.indexOf('[summary]') >= 0) ||
                  (s.charAt(0) === '{') || (s.charAt(0) === '[');
  if (jsonish) return { text: '重訓完成（點擊檢視完整日誌）', title: s };
  const cleaned = s.replace(/^[\[{]+/, '').replace(/[\]}]+$/, '').replace(/"/g, '').trim();
  return { text: cleaned || '—', title: s };
}
/* 批次 2B：背景任務來源篩選（全部 / 自動排程 / 手動觸發） */
let currentJobSource = 'all';
function renderJobsHistory(jobs) {
  const tbody = adminById('admin-jobs-tbody');
  if (!tbody) return;
  const list = (jobs || []).slice(0, 50);
  if (!list.length) {
    tbody.innerHTML = '<tr><td colspan="8">尚無背景任務紀錄。</td></tr>';
    return;
  }
  tbody.innerHTML = list.map(function (j) {
    const sumRaw = (j.summary !== undefined && j.summary !== null && j.summary !== '')
      ? j.summary : j.log_preview;
    const sum = fmtJobSummary(sumRaw);
    const isSched = String(j.source || '').toLowerCase() === 'scheduler';
    const srcBadge = isSched
      ? '<span class="badge b-job-sched">🤖 自動排程</span>'
      : '<span class="badge b-job-manual">🖱️ 手動觸發</span>';
    return '<tr data-job-id="' + escHtml(j.job_id || '') + '" style="cursor:pointer;">' +
      '<td>' + srcBadge + '</td>' +
      '<td><strong>' + escHtml(j.job_id || '—') + '</strong></td>' +
      '<td>' + escHtml(j.action || '—') + '</td>' +
      '<td><span class="badge ' + statusBadgeClass(j.status) + '">' + escHtml(statusLabel(j.status)) + '</span></td>' +
      '<td>' + escHtml(fmtIsoTime(j.started_at)) + '</td>' +
      '<td>' + escHtml(fmtIsoTime(j.finished_at)) + '</td>' +
      '<td>' + escHtml(fmtDuration(j.duration_sec)) + '</td>' +
      '<td class="cell-summary"' + (sum.title ? ' title="' + escHtml(sum.title) + '"' : '') + '>' + escHtml(sum.text) + '</td>' +
      '</tr>';
  }).join('');
}
async function refreshJobs() {
  if (!backendOnline) return;
  try {
    const src = currentJobSource || 'all';
    const r = await apiRequest('/api/jobs?source=' + encodeURIComponent(src));
    if (r.ok && r.data) renderJobsHistory(r.data.jobs || []);
  } catch (e) { /* 靜默 */ }
}
async function loadJobLog(jobId) {
  const log = adminById('ops-job-log');
  if (!backendOnline) {
    if (log) log.textContent = '離線預覽模式：無法載入任務日誌（需啟動本機後台）。';
    return;
  }
  try {
    const r = await apiRequest('/api/jobs/' + encodeURIComponent(jobId));
    const job = (r && r.data && (r.data.job || r.data)) || {};
    if (log) {
      const raw = (job.log_tail !== undefined && job.log_tail !== null && job.log_tail !== '')
        ? job.log_tail : job.log_preview;
      let text = '';
      if (Array.isArray(raw)) {
        /* log_tail 為陣列時逐行接合（不可用 String(array)，否則會變成逗號分隔） */
        text = raw.join('\n');
      } else if (raw !== null && raw !== undefined && typeof raw === 'object') {
        try { text = JSON.stringify(raw, null, 2); } catch (e) { text = String(raw); }
      } else {
        text = raw === null || raw === undefined ? '' : String(raw);
      }
      log.textContent = text || '（此任務沒有日誌輸出）';
      log.scrollTop = log.scrollHeight;
    }
  } catch (e) {
    if (log) log.textContent = '任務日誌載入失敗：' + (e && e.message ? e.message : '未知錯誤');
  }
}
async function runOpsAction(action) {
  if (!backendOnline) {
    const log = adminById('ops-job-log');
    if (log) {
      log.textContent = '目前為離線預覽模式，維運動作尚未啟用。\n' +
        '請雙擊 ' + CLI_CMD + ' 啟動本機後台（或點右上「🔄 重新檢查狀態」）後再執行：' + action;
    }
    return;
  }
  const log = adminById('ops-job-log');
  if (log) log.textContent = '⏳ 已送出維運動作：' + action + '，等待後台回應…';
  try {
    const r = await apiRequest('/api/jobs/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({ action: action })
    });
    const d = r.data || {};
    if (r.status === 202 || r.ok) {
      const jobId = d.job_id || d.id || d.active_job_id || null;
      if (jobId) {
        startPolling('ops', jobId, 'ops-job-log');
      } else if (log) {
        log.textContent = '✅ 後台已接受維運動作：' + action;
      }
      refreshJobs();
      return;
    }
    if (r.status === 409) {
      const ex = d.job_id || d.active_job_id || null;
      if (log) {
        log.textContent = '⚠️ 已有任務正在執行' + (ex ? '（任務 ID：' + ex + '）' : '') +
          '，已切換至該任務日誌。';
      }
      if (ex) startPolling('ops', ex, 'ops-job-log');
      return;
    }
    if (log) log.textContent = '❌ 維運動作失敗：' + (d.error || d.message || ('HTTP ' + r.status));
  } catch (e) {
    if (log) log.textContent = '❌ 維運動作失敗（連線錯誤）：' + (e && e.message ? e.message : '未知錯誤');
  }
}

/* ---------- 剪貼簿 ---------- */
function fallbackCopy(text, feedbackId) {
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    setMsgBox(feedbackId, (ok ? '✅ 已複製到剪貼簿：' : '⚠️ 複製失敗，請手動複製：') + text, ok ? 'ok' : 'error');
  } catch (e) {
    setMsgBox(feedbackId, '⚠️ 複製失敗，請手動複製：' + text, 'error');
  }
}
function copyText(text, feedbackId) {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      navigator.clipboard.writeText(text).then(function () {
        setMsgBox(feedbackId, '✅ 已複製到剪貼簿：' + text, 'ok');
      }, function () {
        fallbackCopy(text, feedbackId);
      });
      return;
    }
  } catch (e) { /* 落到 fallback */ }
  fallbackCopy(text, feedbackId);
}

/* ---------- 後台偵測 / 啟動 ---------- */
async function detectBackend() {
  const target = 'http://127.0.0.1:8765';
  setMsgBox('retrain-msg', '🔄 正在偵測本機後台（127.0.0.1:8765）…', 'ok');
  try {
    const res = await fetch(target + '/api/health', { headers: { 'Accept': 'application/json' } });
    if (!res.ok) {
      setMsgBox('retrain-msg', '⚠️ 偵測失敗：後台回應 HTTP ' + res.status +
        '（請確認 admin_server.py 是否已啟動於 8765 埠）。', 'error');
      return;
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (data && data.ok === false) {
      setMsgBox('retrain-msg', '⚠️ 偵測失敗：後台回應 ok=false。', 'error');
      return;
    }
    API_BASE = target;
    backendOnline = true;
    setBackendPill(true);
    setOfflineBanners(true);
    setThesisLink('/thesis');
    setMsgBox('retrain-msg', '✅ 已連上本機後台（127.0.0.1:8765），後台功能已啟用。', 'ok');
    await Promise.all([refreshModels(), refreshStatus(), refreshJobs()]);
  } catch (e) {
    setMsgBox('retrain-msg', '⚠️ 偵測失敗：本機後台似乎尚未啟動（連線錯誤）。請雙擊 <code>' +
      escHtml(CLI_CMD) + '</code> 後再試一次。', 'error');
  }
}
async function bootBackend() {
  if (isHttpOrigin) {
    /* HTTP 模式統一由 bootAuth() 取得 /api/auth/me 後依角色決定是否呼叫後台 API（避免一般使用者觸發 403 噪音） */
    setThesisLink('/thesis');
    return;
  }
  /* file: 協定 → 不自動探測 127.0.0.1，避免離線開啟時瀏覽器噴紅色 network error */
  backendOnline = false;
  setBackendPill(false);
  setOfflineBanners(false);
  setThesisLink(ORIG_THESIS_HREF);
  const admSec = adminById('sb-admin-section');
  if (admSec) admSec.hidden = false; /* 離線預覽維持原有後台唯讀預覽 */
  renderOfflineModels();
  renderOfflineOps();
}

/* ---------- 事件綁定 ---------- */
function bindAdminModels() {
  const b1 = adminById('btn-detect-backend');
  if (b1) b1.addEventListener('click', detectBackend);
  const b2 = adminById('btn-refresh-models');
  if (b2) b2.addEventListener('click', function () {
    if (backendOnline) refreshModels(); else renderOfflineModels();
  });
  const b3 = adminById('btn-start-retrain');
  if (b3) b3.addEventListener('click', startRetrain);
  const b4 = adminById('btn-cancel-job');
  if (b4) b4.addEventListener('click', cancelJob);
  const b5 = adminById('btn-confirm-promote');
  if (b5) b5.addEventListener('click', confirmPromote);
  const b6 = adminById('btn-cancel-promote');
  if (b6) b6.addEventListener('click', closePromoteBox);
  const b7 = adminById('btn-copy-cli-models');
  if (b7) b7.addEventListener('click', function () { copyText(CLI_CMD, 'retrain-msg'); });
  const tbody = adminById('admin-models-tbody');
  if (tbody) {
    tbody.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const btn = t.closest('[data-promote-id]');
      if (!btn) return;
      const id = btn.getAttribute('data-promote-id');
      const row = adminModelRows.filter(function (r) { return String(r.model_id) === String(id); })[0];
      if (row) openPromoteBox(row);
    });
  }
}
function bindAdminOps() {
  const b1 = adminById('btn-refresh-status');
  if (b1) b1.addEventListener('click', function () {
    if (backendOnline) refreshStatus(); else renderOfflineOps();
  });
  const b2 = adminById('btn-copy-cli-ops');
  if (b2) b2.addEventListener('click', function () { copyText(CLI_CMD, 'ops-job-log'); });
  adminByAll('[data-ops-action]').forEach(function (btn) {
    btn.addEventListener('click', function () { runOpsAction(btn.getAttribute('data-ops-action')); });
  });
  const tbody = adminById('admin-jobs-tbody');
  if (tbody) {
    tbody.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const tr = t.closest('tr[data-job-id]');
      if (!tr) return;
      const jobId = tr.getAttribute('data-job-id');
      if (jobId) loadJobLog(jobId);
    });
  }
  const srcHost = adminById('job-source-filters');
  if (srcHost) {
    srcHost.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const btn = t.closest('[data-job-source]');
      if (!btn) return;
      const src = btn.getAttribute('data-job-source') || 'all';
      currentJobSource = src;
      adminByAll('#job-source-filters [data-job-source]').forEach(function (b) {
        b.classList.toggle('active', b === btn);
      });
      refreshJobs();
    });
  }
}
function initBatch3B() {
  bindSidebar();
  bind3DControls();
  bindAdminModels();
  bindAdminOps();
  bootBackend();
}
initBatch3B();

/* ==========================================================================
   批次 4：身分驗證（/api/auth/me）＋ 使用者管理 / 改密碼
   —— 僅於 script 區塊尾端追加，未更動任何 CSS 或 HTML
   ========================================================================== */
let currentUser = null;
let sessionCsrfToken = '';
let editingUserId = null;
let editingUserMode = 'edit';
let adminUserRows = [];

/* 覆寫既有 getAdminCsrfToken：優先使用 session 的 csrf_token，其次 meta */
function getAdminCsrfToken() {
  if (sessionCsrfToken) return sessionCsrfToken;
  const m = document.querySelector('meta[name="admin-csrf-token"]');
  return m ? (m.getAttribute('content') || '') : '';
}

/* ---------- 角色對照（兩級：管理人員 admin / 一般使用者 user） ---------- */
function roleLabelOf(role) {
  const k = String(role || '').toLowerCase();
  if (k === 'admin') return '管理人員';
  if (k === 'user') return '一般使用者';
  return k || '未知角色';
}
function userRoleBadgeHtml(role) {
  const k = String(role || '').toLowerCase();
  if (k === 'admin') return '<span class="badge b-blue">管理人員</span>';
  if (k === 'user') return '<span class="badge" style="background:#eef1f5;color:#475569;border-color:#dfe4ea">一般使用者</span>';
  return '<span class="badge">' + escHtml(role || '—') + '</span>';
}
function userById(userId) {
  const list = adminUserRows || [];
  for (let i = 0; i < list.length; i++) {
    if (String(list[i].user_id) === String(userId)) return list[i];
  }
  return null;
}

/* ---------- 視圖切換：包裝既有 switchAdminView，新增 admin-users 與角色攔截 ---------- */
const _switchAdminViewBase = switchAdminView;
switchAdminView = function (view) {
  /* 'news' 與 '3d' 為一般使用者亦可使用的公開視圖，不列入 admin-only 判定 */
  const isAdminView = (view === 'admin-models' || view === 'admin-ops' || view === 'admin-users' || view === 'admin-db' || view === 'admin-health');
  if (isHttpOrigin && currentUser && String(currentUser.role || '').toLowerCase() !== 'admin' && isAdminView) {
    return _switchAdminViewBase('map');
  }
  if (view === 'admin-users') { showAdminUsersView(); return; }
  return _switchAdminViewBase(view);
};

function showAdminUsersView() {
  const prev = currentAdminView;
  if (prev === '3d') pause3D();
  currentAdminView = 'admin-users';
  ['map', 'admin-models', 'admin-ops', 'admin-db', 'admin-health', 'news', '3d'].forEach(function (v) {
    adminSetHidden(adminById('view-' + v), true);
  });
  adminSetHidden(adminById('view-admin-users'), false);
  adminByAll('.sb-item[data-view]').forEach(function (btn) {
    const on = (btn.dataset.view === 'admin-users');
    btn.classList.toggle('active', on);
    if (on) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  const pn = adminById('park-nav');
  if (pn) pn.style.display = 'none';
  if (window.innerWidth <= 960) closeMobileDrawer();
  if (isHttpOrigin) loadUsersAndAudit();
}

/* ---------- 身分驗證啟動（僅 http/https；file:// 絕不呼叫） ---------- */
async function bootAuth() {
  if (!isHttpOrigin) {
    enter3D();
    return;
  }
  try {
    const res = await fetch('/api/auth/me', { headers: { 'Accept': 'application/json' } });
    if (res.status === 401) { location.href = '/login'; return; }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (res.status !== 200 || !data || !data.user) return;
    const user = data.user;
    currentUser = user;
    sessionCsrfToken = data.csrf_token || '';
    const role = String((user.role) || '').toLowerCase();
    backendOnline = true;
    setOfflineBanners(true);
    setThesisLink('/thesis');
    renderUserChip(user);
    applyRolePermissions(user);
    /* 驗證成功後載入預設 3D 視圖的 iframe。 */
    if (isHttpOrigin && typeof switchAdminView === 'function') {
      switchAdminView('3d');
    }
    if (role === 'admin') {
      const pill = adminById('backend-status-pill');
      if (pill) { pill.hidden = false; pill.style.display = ''; }
      setBackendPill(true);
      Promise.all([refreshModels(), refreshStatus(), refreshJobs()]).catch(function () {});
    } else {
      const pill = adminById('backend-status-pill');
      if (pill) { pill.hidden = true; pill.style.display = 'none'; }
    }
    if (user.must_change_password === true) {
      openPasswordModal('首次登入請先修改密碼');
    }
  } catch (e) { /* 靜默：離線或後端未啟動時不噴 console error */ }
}

function renderUserChip(user) {
  const chip = adminById('user-chip');
  if (chip) { chip.hidden = false; chip.classList.remove('hidden'); }
  const label = adminById('user-chip-label');
  if (label) {
    const name = user.display_name || user.username || '—';
    label.textContent = '👤 ' + name + '（' + roleLabelOf(user.role) + '）';
  }
}

function applyRolePermissions(user) {
  const role = String((user && user.role) || '').toLowerCase();
  const admSec = adminById('sb-admin-section');
  const sbUsers = adminById('sb-item-users');
  if (role === 'admin') {
    if (admSec) { admSec.hidden = false; admSec.removeAttribute('hidden'); admSec.style.display = ''; }
    if (sbUsers) { sbUsers.hidden = false; sbUsers.classList.remove('hidden'); sbUsers.removeAttribute('hidden'); }
  } else {
    if (admSec) { admSec.hidden = true; admSec.style.display = 'none'; }
    if (sbUsers) { sbUsers.hidden = true; sbUsers.style.display = 'none'; }
    adminSetHidden(adminById('view-admin-db'), true);
    adminSetHidden(adminById('view-admin-health'), true);
    const rb = adminById('btn-start-retrain');
    if (rb) { rb.disabled = true; rb.setAttribute('aria-disabled', 'true'); }
    adminByAll('[data-ops-action]').forEach(function (btn) {
      btn.disabled = true; btn.setAttribute('aria-disabled', 'true');
    });
    if (currentAdminView !== 'map' && currentAdminView !== 'news' && currentAdminView !== '3d') switchAdminView('map');
  }
}

/* ---------- 資料健康總覽（批次 3B-2：7 維度 × 32 項紅綠燈品質體檢） ---------- */
const HEALTH_DIM_TITLES = {
  D1: '新鮮度與排程連動',
  D2: '時間軸缺洞與覆蓋率（2016–2026）',
  D3: '物理邊界與缺測碼洩漏',
  D4: '跨來源交叉對帳',
  D5: '文本品質與防未來洩漏',
  D6: '設定檔、DB、GIS 與模型一致性',
  D7: '保護區與可重現性'
};
const HEALTH_STATUS_META = {
  PASS: { cls: 'health-pass', card: 'is-pass', label: 'PASS' },
  WARN: { cls: 'health-warn', card: 'is-warn', label: 'WARN' },
  FAIL: { cls: 'health-fail', card: 'is-fail', label: 'FAIL' },
  SKIP: { cls: 'health-skip', card: 'is-skip', label: 'SKIP' }
};
function healthMeta(status) {
  const key = String(status || '').toUpperCase();
  return HEALTH_STATUS_META[key] || HEALTH_STATUS_META.SKIP;
}
function healthBadge(status) {
  const m = healthMeta(status);
  return '<span class="health-badge ' + m.cls + '">' + escHtml(m.label) + '</span>';
}
function healthChip(status) {
  const m = healthMeta(status);
  return '<span class="health-status-chip ' + m.cls + '">' + escHtml(m.label) + '</span>';
}
function healthInt(v) {
  const n = Number(v);
  return isFinite(n) ? n : 0;
}
function healthSetText(id, value) {
  const n = adminById(id);
  if (!n) return;
  n.textContent = (value === null || value === undefined || value === '') ? '—' : String(value);
}
function healthCountsOf(dim, rows) {
  if (dim && dim.counts && typeof dim.counts === 'object') {
    const d = dim.counts;
    return {
      total: healthInt(d.total),
      pass: healthInt(d.pass),
      warn: healthInt(d.warn),
      fail: healthInt(d.fail),
      skip: healthInt(d.skip)
    };
  }
  const c = { total: 0, pass: 0, warn: 0, fail: 0, skip: 0 };
  (rows || []).forEach(function (x) {
    const s = String(x.status || 'SKIP').toUpperCase();
    c.total += 1;
    if (s === 'PASS') c.pass += 1;
    else if (s === 'WARN') c.warn += 1;
    else if (s === 'FAIL') c.fail += 1;
    else c.skip += 1;
  });
  return c;
}
function healthCountText(counts) {
  const c = counts || {};
  const total = healthInt(c.total);
  const pass = healthInt(c.pass);
  const parts = [pass + '/' + total + ' PASS'];
  if (healthInt(c.warn)) parts.push(healthInt(c.warn) + ' WARN');
  if (healthInt(c.fail)) parts.push(healthInt(c.fail) + ' FAIL');
  if (healthInt(c.skip)) parts.push(healthInt(c.skip) + ' SKIP');
  return parts.join(' • ');
}
function healthRuntimeLabel(env) {
  const k = String(env || '').toLowerCase();
  if (k === 'docker') return 'Docker 容器';
  if (k === 'host') return '主機直跑（host）';
  return env || '—';
}

function healthDimRowsOf(rep, dim) {
  const checks = (rep && Array.isArray(rep.checks)) ? rep.checks : [];
  const id = String((dim && dim.id) || '');
  if (dim && Array.isArray(dim.checks) && dim.checks.length) return dim.checks;
  return checks.filter(function (c) { return String(c.dimension) === id; });
}
/* 彙總層級的 PASS / WARN / FAIL / SKIP 統計；確保加總嚴格等於總檢查數 */
function healthSummaryCounts(rep) {
  const r = rep || {};
  const raw = (r.counts && typeof r.counts === 'object') ? r.counts : {};
  const c = {
    total: healthInt(raw.total),
    pass: healthInt(raw.pass),
    warn: healthInt(raw.warn),
    fail: healthInt(raw.fail),
    skip: healthInt(raw.skip)
  };
  if (c.total <= 0 || (c.pass + c.warn + c.fail + c.skip) !== c.total) {
    const dims = Array.isArray(r.dimensions) ? r.dimensions : [];
    const checks = Array.isArray(r.checks) ? r.checks : [];
    const buckets = [];
    if (dims.length) {
      dims.forEach(function (d) { buckets.push(healthCountsOf(d, healthDimRowsOf(r, d))); });
    } else if (checks.length) {
      buckets.push(healthCountsOf(null, checks));
    }
    const acc = { total: 0, pass: 0, warn: 0, fail: 0, skip: 0 };
    buckets.forEach(function (dc) {
      acc.total += healthInt(dc.total);
      acc.pass += healthInt(dc.pass);
      acc.warn += healthInt(dc.warn);
      acc.fail += healthInt(dc.fail);
      acc.skip += healthInt(dc.skip);
    });
    if (acc.total > 0) {
      c.total = acc.total;
      c.pass = acc.pass;
      c.warn = acc.warn;
      c.fail = acc.fail;
      c.skip = acc.skip;
    }
  }
  /* 最後保險：四類加總必須等於總檢查數，差額一律歸入 SKIP */
  if (c.total > 0 && (c.pass + c.warn + c.fail + c.skip) !== c.total) {
    const diff = c.total - c.pass - c.warn - c.fail;
    c.skip = diff > 0 ? diff : 0;
  }
  return c;
}
function healthDimShortTitle(dim) {
  const id = String((dim && dim.id) || '');
  const raw = (dim && dim.title) || HEALTH_DIM_TITLES[id] || id || '未命名維度';
  return String(raw).replace(/（[^）]*）\s*$/, '').trim() || '未命名維度';
}
/* P2-3：警告 / 異常的白話摘要（列出涉入的維度名稱） */
function renderHealthWarnSummary(rep, counts) {
  const box = adminById('health-warn-summary');
  if (!box) return;
  const warn = healthInt(counts.warn);
  const fail = healthInt(counts.fail);
  if (!warn && !fail) { box.hidden = true; box.textContent = ''; return; }
  const dims = Array.isArray(rep.dimensions) ? rep.dimensions : [];
  const names = [];
  dims.forEach(function (d) {
    const dc = healthCountsOf(d, healthDimRowsOf(rep, d));
    if (!healthInt(dc.warn) && !healthInt(dc.fail)) return;
    const title = healthDimShortTitle(d);
    names.push(String(d.id || '') === 'D4' ? title + '（多為已查證之官方限制或跨來源口徑差異）' : title);
  });
  const head = fail ? '異常與警告分布於：' : '警告分布於：';
  box.textContent = names.length
    ? head + names.join('、') + '。'
    : head + warn + ' 項警告、' + fail + ' 項異常，請展開下方維度明細檢視細節。';
  box.hidden = false;
}
/* P1-1：略過項的白話說明 */
function renderHealthSkipNote(rep, counts) {
  const box = adminById('health-skip-note');
  if (!box) return;
  if (!healthInt(counts.skip)) { box.hidden = true; box.textContent = ''; return; }
  const checks = (rep && Array.isArray(rep.checks)) ? rep.checks : [];
  const isApiLiveSkip = checks.some(function (c) {
    return String(c.id || '') === 'd6_api_live_health' && String(c.status || '').toUpperCase() === 'SKIP';
  });
  box.textContent = isApiLiveSkip
    ? '略過項為排程內部執行時未啟用的選填即時 API 檢查。'
    : '略過項代表該執行環境未啟用的選填檢查。';
  box.hidden = false;
}
const HEALTH_ORIGINS = {
  automation_issue: ['origin-automation', '⚙️ 自動化／系統異常'],
  pending_review: ['origin-review', '🔎 待人工檢核異常'],
  official_limitation: ['origin-official', '📌 官方資料限制']
};
function resolveIssueOrigin(c) {
  const status = String(c.status).toUpperCase();
  if (status !== 'WARN' && status !== 'FAIL') return status === 'PASS' ? 'pass' : 'skip';
  if (Object.hasOwn(HEALTH_ORIGINS, c.issue_origin)) return c.issue_origin;
  if (c.is_official_limitation === true) return 'official_limitation';
  // 舊報告以排程、系統一致性與保護區維度判定管線問題。
  const dim = String(c.dimension || String(c.id).split('_')[0]).toUpperCase();
  return ['D1', 'D6', 'D7'].includes(dim) ? 'automation_issue' : 'pending_review';
}
function healthRowStatus(rows) {
  const counts = healthCountsOf(null, rows);
  return counts.fail ? 'FAIL' : counts.warn ? 'WARN' : counts.pass ? 'PASS' : 'SKIP';
}
function healthGroups(rep) {
  const groups = new Map();
  for (const dim of Array.isArray(rep.dimensions) ? rep.dimensions : []) {
    groups.set(String(dim.id), { ...dim, checks: [] });
  }
  for (const c of Array.isArray(rep.checks) ? rep.checks : []) {
    const id = String(c.dimension || '未分類');
    if (!groups.has(id)) groups.set(id, { id, checks: [] });
    groups.get(id).checks.push(c);
  }
  for (const dim of Array.isArray(rep.dimensions) ? rep.dimensions : []) {
    const group = groups.get(String(dim.id));
    if (!group.checks.length && Array.isArray(dim.checks)) {
      group.checks = dim.checks.map(c => ({ dimension: dim.id, ...c }));
    }
  }
  return Array.from(groups.values()).map(d => ({ ...d, status: d.status || healthRowStatus(d.checks) }));
}
function renderHealthSummary(report) {
  const rep = report || {};
  const track = rep.dual_track || {};
  const issues = rep.checks.filter(c => resolveIssueOrigin(c) === 'automation_issue');
  const status = String(track.automation_status || (issues.length ? healthRowStatus(issues) :
    healthRowStatus(rep.checks) === 'SKIP' ? 'SKIP' : 'PASS')).toUpperCase();
  const badge = adminById('health-overall-badge');
  const m = healthMeta(status);
  badge.className = 'health-badge ' + m.cls;
  badge.textContent = m.label;
  const headline = status === 'SKIP' ? '尚無可判斷的檢查結果' :
    '自動化管線' + (status === 'PASS' ? '運作正常' : '需關注') + '（' + issues.length + ' 項系統異常）';
  healthSetText('health-overall-title', track.automation_headline || headline);
  const pending = healthInt(track.pending_review_count ?? rep.checks.filter(c => resolveIssueOrigin(c) === 'pending_review').length);
  const official = rep.checks.filter(c => resolveIssueOrigin(c) === 'official_limitation').length;
  const audit = adminById('health-audit-badge');
  audit.className = 'health-badge ' + (pending > 0 ? 'origin-review' : 'origin-official');
  audit.textContent = pending > 0 ? '需檢核' : '0 項待檢核';
  healthSetText('health-audit-title', track.data_audit_headline ||
    pending + ' 項待人工檢核異常｜' + official + ' 項官方資料限制留存備查');
  const counts = healthSummaryCounts(rep);
  healthSetText('health-count-pass', healthInt(counts.pass));
  healthSetText('health-count-warn', healthInt(counts.warn));
  healthSetText('health-count-fail', healthInt(counts.fail));
  healthSetText('health-count-total', healthInt(counts.total));
  healthSetText('health-count-skip', healthInt(counts.skip));
  healthSetText('health-checked-at', rep.checked_at_taipei || '—');
  healthSetText('health-runtime-env', healthRuntimeLabel(rep.runtime_env));
  const durNum = Number(rep.duration_sec);
  const dur = (rep.duration_sec === null || rep.duration_sec === undefined || !isFinite(durNum))
    ? '—' : (durNum.toFixed(2) + ' 秒');
  healthSetText('health-duration', dur);
  renderHealthWarnSummary(rep, counts);
  renderHealthSkipNote(rep, counts);
}
function renderHealthDimensionCard(dim, rows) {
  const id = String(dim.id || '');
  const title = dim.title || HEALTH_DIM_TITLES[id] || id || '未命名維度';
  const status = String(dim.status || 'SKIP').toUpperCase();
  const m = healthMeta(status);
  const counts = healthCountsOf(dim, rows);
  return '<button type="button" class="health-dim-card ' + m.card + '" data-health-dim="' + escHtml(id) + '"' +
    ' aria-label="檢視 ' + escHtml(title) + ' 明細">' +
    '<span class="health-dim-top"><span class="health-dim-code">' + escHtml(id) + '</span>' + healthBadge(status) + '</span>' +
    '<span class="health-dim-title">' + escHtml(title) + '</span>' +
    '<span class="health-dim-counts">' + escHtml(healthCountText(counts)) + '</span>' +
    '</button>';
}
function renderHealthCheckTable(rows) {
  if (!rows || !rows.length) return '<p class="health-empty">此維度沒有檢查項目。</p>';
  let html = '<div class="admin-table-wrap"><table class="admin-table health-table"><thead><tr>' +
    '<th>狀態</th><th>檢查項目</th><th>結果摘要</th><th>查證說明／處置建議</th></tr></thead><tbody>';
  rows.forEach(function (c) {
    const status = String(c.status || 'SKIP').toUpperCase();
    const fixCls = status === 'FAIL' ? 'health-fix-cell is-fail' : (status === 'WARN' ? 'health-fix-cell' : '');
    const fix = c.actionable_fix ? escHtml(c.actionable_fix) : '—';
    const origin = HEALTH_ORIGINS[resolveIssueOrigin(c)];
    const pill = origin ? '<br><span class="health-origin-pill ' + escHtml(origin[0]) + '">' + escHtml(origin[1]) + '</span>' : '';
    html += '<tr>' +
      '<td>' + healthChip(status) + pill + '</td>' +
      '<td><strong>' + escHtml(c.title || '未命名檢查') + '</strong><br><span class="health-id-cell">' + escHtml(c.id || '') + '</span></td>' +
      '<td>' + escHtml(c.summary || '—') + '</td>' +
      '<td class="' + fixCls + '">' + fix + '</td>' +
      '</tr>';
  });
  html += '</tbody></table></div>';
  return html;
}
function renderHealthReservoirDetails(rep) {
  const data = (rep && rep.reservoir_freshness_summary) || null;
  let rows = '';
  let n = 0;
  if (data && typeof data === 'object') {
    Object.keys(data).forEach(function (key) {
      const r = data[key] || {};
      n += 1;
      const age = (r.age_days === null || r.age_days === undefined) ? '—' : (r.age_days + ' 天');
      rows += '<tr>' +
        '<td class="health-id-cell">水庫 #' + escHtml(key) + '</td>' +
        '<td>' + escHtml(r.latest || '—') + '</td>' +
        '<td>' + escHtml(age) + '</td>' +
        '<td>' + healthChip(r.status || 'SKIP') + '</td>' +
        '</tr>';
    });
  }
  const body = rows
    ? '<div class="admin-table-wrap"><table class="admin-table health-table"><thead><tr><th>水庫</th><th>最新觀測日</th><th>資料天齡</th><th>狀態</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
    : '<p class="health-empty">報告未提供水庫新鮮度摘要。</p>';
  return '<details class="health-details"><summary><span class="health-dim-code">水庫</span>' +
    '<span class="health-dim-title" style="margin:0">8 座關鍵水庫最新觀測日</span>' +
    '<span class="health-dim-counts">' + (n ? n + ' 座' : '無資料') + '</span></summary>' +
    '<div class="health-details-body">' + body + '</div></details>';
}
function renderHealthStationDetails(rep) {
  const data = (rep && rep.station_coverage_summary) || null;
  let rows = '';
  let n = 0;
  if (data && typeof data === 'object') {
    Object.keys(data).forEach(function (key) {
      const s = data[key] || {};
      n += 1;
      const missing = Array.isArray(s.missing_months) ? s.missing_months.length : 0;
      const total = (s.total === null || s.total === undefined) ? '—' : String(s.total);
      rows += '<tr>' +
        '<td class="health-id-cell">' + escHtml(key) + '</td>' +
        '<td>' + escHtml(s.latest || '—') + '</td>' +
        '<td>' + escHtml(total) + '</td>' +
        '<td>' + escHtml(String(missing)) + '</td>' +
        '</tr>';
    });
  }
  const body = rows
    ? '<div class="admin-table-wrap"><table class="admin-table health-table"><thead><tr><th>測站</th><th>最新資料月</th><th>總筆數</th><th>缺漏月數</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
    : '<p class="health-empty">報告未提供測站覆蓋摘要。</p>';
  return '<details class="health-details"><summary><span class="health-dim-code">測站</span>' +
    '<span class="health-dim-title" style="margin:0">23 座集水區測站覆蓋摘要</span>' +
    '<span class="health-dim-counts">' + (n ? n + ' 座' : '無資料') + '</span></summary>' +
    '<div class="health-details-body">' + body + '</div></details>';
}
function renderHealthFilters(rep) {
  const bar = adminById('health-filter-bar');
  const labels = {
    all: '全部', automation_issue: '⚙️ 自動化異常', pending_review: '🔎 待人工檢核',
    official_limitation: '📌 官方資料限制', pass: '✅ 通過'
  };
  bar.innerHTML = Object.entries(labels).map(([key, label]) => {
    const count = key === 'all' ? rep.checks.length : rep.checks.filter(c => resolveIssueOrigin(c) === key).length;
    return '<button type="button" data-hfilter="' + escHtml(key) + '">' + escHtml(label + ' (' + count + ')') + '</button>';
  }).join('');
  function selectFilter(key) {
    bar.querySelectorAll('button').forEach(btn => {
      const active = btn.dataset.hfilter === key;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', String(active));
    });
    renderHealthDetailsList(rep, key);
  }
  bar.onclick = ev => {
    const btn = ev.target.closest('[data-hfilter]');
    if (btn) selectFilter(btn.dataset.hfilter);
  };
  selectFilter('all');
}
function renderHealthDetailsList(rep, filter) {
  const wrap = adminById('health-details-list');
  if (!wrap) return;
  const all = filter === 'all';
  let html = '';
  rep.dimensions.forEach(function (dim) {
    const rows = all ? dim.checks : dim.checks.filter(c => resolveIssueOrigin(c) === filter);
    if (!rows.length) return;
    const id = String(dim.id || '');
    const title = dim.title || HEALTH_DIM_TITLES[id] || id || '未命名維度';
    const status = healthRowStatus(rows);
    const counts = healthCountsOf(null, rows);
    const open = (!all || counts.warn || counts.fail) ? ' open' : '';
    html += '<details class="health-details" id="health-detail-' + escHtml(id) + '"' + open + '>' +
      '<summary><span class="health-dim-code">' + escHtml(id) + '</span>' + healthBadge(status) +
      '<span class="health-dim-title" style="margin:0">' + escHtml(title) + '</span>' +
      '<span class="health-dim-counts">' + escHtml(healthCountText(counts)) + '</span></summary>' +
      '<div class="health-details-body">' + renderHealthCheckTable(rows) + '</div></details>';
  });
  if (!html) {
    const message = filter === 'automation_issue' ? '✅ 目前無自動化／系統異常，排程、入庫與品管流程均運作正常！' :
      filter === 'pending_review' ? '✅ 目前無待人工檢核異常，所有已知異常皆已分類處置！' :
      '目前沒有符合此篩選條件的檢查項目。';
    html = '<div role="status" class="health-filter-empty">' + escHtml(message) + '</div>';
  }
  if (all) html += renderHealthReservoirDetails(rep) + renderHealthStationDetails(rep);
  wrap.innerHTML = html;
}
function renderDataHealth(report) {
  const dimensions = healthGroups(report || {});
  const rep = { ...report, dimensions, checks: dimensions.flatMap(d => d.checks) };
  renderHealthSummary(rep);
  const grid = adminById('health-dimensions-grid');
  if (grid) {
    grid.innerHTML = dimensions.length
      ? dimensions.map(d => renderHealthDimensionCard(d, d.checks)).join('')
      : '<p class="health-empty">報告未提供維度資料。</p>';
  }
  renderHealthFilters(rep);
}
function renderHealthEmptyState() {
  const badge = adminById('health-overall-badge');
  if (badge) { badge.className = 'health-badge health-skip'; badge.textContent = '—'; }
  healthSetText('health-count-pass', '—');
  healthSetText('health-count-warn', '—');
  healthSetText('health-count-fail', '—');
  healthSetText('health-count-total', '—');
  healthSetText('health-count-skip', '—');
  healthSetText('health-checked-at', '—');
  healthSetText('health-runtime-env', '—');
  healthSetText('health-duration', '—');
  const warnBox = adminById('health-warn-summary');
  if (warnBox) { warnBox.hidden = true; warnBox.textContent = ''; }
  const skipBox = adminById('health-skip-note');
  if (skipBox) { skipBox.hidden = true; skipBox.textContent = ''; }
  const audit = adminById('health-audit-badge');
  audit.className = 'health-badge health-skip';
  audit.textContent = '—';
  healthSetText('health-overall-title', '尚未載入健檢報告');
  healthSetText('health-audit-title', '尚未載入健檢報告');
  const bar = adminById('health-filter-bar');
  bar.onclick = null;
  bar.innerHTML = '';
  const grid = adminById('health-dimensions-grid');
  if (grid) grid.innerHTML = '<p class="health-empty">尚無維度資料。</p>';
  const list = adminById('health-details-list');
  if (list) list.innerHTML = '';
}
function showHealthOfflineNotice() {
  bindDataHealthControls();
  const offline = adminById('health-offline-note');
  if (offline) adminSetHidden(offline, false);
  renderHealthEmptyState();
  setMsgBox('health-msg', '⚠ 目前為離線預覽模式，無法載入資料健康報告；請啟動 Docker 後台後再試。', 'error');
}
async function loadDataHealth() {
  bindDataHealthControls();
  const offline = adminById('health-offline-note');
  if (offline) adminSetHidden(offline, true);
  if (!backendOnline || !isHttpOrigin) { showHealthOfflineNotice(); return; }
  setMsgBox('health-msg', '⏳ 載入最新資料健康報告…', '');
  try {
    const r = await apiRequest('/api/data-health');
    if (!r.ok) {
      setMsgBox('health-msg', '⚠ 載入資料健康報告失敗（HTTP ' + escHtml(r.status) + '），請稍後再試。', 'error');
      return;
    }
    const data = r.data || {};
    if (data.exists === false || !data.report) {
      renderHealthEmptyState();
      setMsgBox('health-msg', 'ℹ ' + escHtml(data.message || '尚未產生資料健康報告，請點擊「立即重新健檢」。'), 'error');
      return;
    }
    renderDataHealth(data.report);
    setMsgBox('health-msg', '✅ 已載入最新資料健康報告。', 'ok');
  } catch (e) {
    setMsgBox('health-msg', '⚠ 載入資料健康報告時發生錯誤，請稍後再試。', 'error');
  }
}
async function runDataHealth() {
  bindDataHealthControls();
  const btn = adminById('btn-run-health');
  if (btn) { btn.disabled = true; btn.textContent = '健檢執行中…'; }
  setMsgBox('health-msg', '⏳ 健檢執行中（約需 30–120 秒，請勿關閉頁面）…', '');
  try {
    const r = await apiRequest('/api/data-health/run', { method: 'POST' });
    if (r.ok && r.data && r.data.ok) {
      if (r.data.report) renderDataHealth(r.data.report);
      const durNum = Number(r.data.duration_sec);
      const dur = (r.data.duration_sec === null || r.data.duration_sec === undefined || !isFinite(durNum))
        ? '—' : durNum.toFixed(2);
      setMsgBox('health-msg', '✅ 健檢執行完成，結果已更新（操作總耗時 ' + escHtml(dur) + ' 秒，含程序啟動與寫檔）。', 'ok');
    } else {
      const raw = (r.data && r.data.message) ? r.data.message : '健康檢查執行失敗，請稍後再試。';
      let friendly = raw;
      if (r.status === 409) friendly = '健檢已在執行中，請稍候再試。';
      else if (r.status === 504) friendly = '健檢逾時，請稍候再試。';
      else if (r.status === 403) friendly = '權限不足，僅管理人員可執行健檢。';
      else if (r.status === 500) friendly = '健檢執行失敗，請確認後台服務與資料庫狀態。';
      setMsgBox('health-msg', '⚠ ' + escHtml(friendly), 'error');
    }
  } catch (e) {
    setMsgBox('health-msg', '⚠ 健檢執行失敗，請確認後台服務是否運作。', 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '🔄 立即重新健檢'; }
  }
}
let _healthControlsBound = false;
function bindDataHealthControls() {
  if (_healthControlsBound) return;
  const run = adminById('btn-run-health');
  if (run) run.addEventListener('click', function () { runDataHealth(); });
  const refresh = adminById('btn-refresh-health');
  if (refresh) refresh.addEventListener('click', function () { loadDataHealth(); });
  const grid = adminById('health-dimensions-grid');
  if (grid) {
    grid.addEventListener('click', function (ev) {
      const t = ev.target;
      const card = (t && t.closest) ? t.closest('[data-health-dim]') : null;
      if (!card) return;
      const detailId = 'health-detail-' + card.getAttribute('data-health-dim');
      if (!adminById(detailId)) adminById('health-filter-bar').querySelector('[data-hfilter="all"]')?.click();
      const det = adminById(detailId);
      if (!det) return;
      det.open = true;
      try { det.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (e) { det.scrollIntoView(); }
    });
  }
  _healthControlsBound = true;
}

/* ---------- 使用者列表 / 稽核紀錄 ---------- */
async function loadUsersAndAudit() {
  if (!isHttpOrigin) return;
  try {
    const res = await Promise.all([apiRequest('/api/users'), apiRequest('/api/audit-logs')]);
    renderUsersTable(res[0]);
    renderAuditTable(res[1]);
    if (res[0].ok && res[1].ok) {
      setMsgBox('users-msg', '✅ 已載入使用者清單與稽核紀錄。', 'ok');
    } else {
      setMsgBox('users-msg', '⚠️ 部分資料載入失敗（使用者 HTTP ' + res[0].status +
        '／稽核 HTTP ' + res[1].status + '），請確認帳號是否具 manage_users 權限。', 'error');
    }
  } catch (e) {
    setMsgBox('users-msg', '❌ 載入失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

function renderUsersTable(res) {
  const tbody = adminById('admin-users-tbody');
  if (!tbody) return;
  const rows = (res && res.ok && res.data && Array.isArray(res.data.users)) ? res.data.users : [];
  adminUserRows = rows;
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="8">' +
      (res && res.ok ? '目前沒有使用者資料。'
                     : '無法載入使用者清單（HTTP ' + (res ? res.status : '?') + '）。') +
      '</td></tr>';
    return;
  }
  const html = rows.map(function (u) {
    const id = escHtml(u.user_id);
    const active = (u.is_active !== false);
    const failed = Number(u.failed_attempts || 0);
    const locked = !!u.locked_until;
    const stateCell = active
      ? '<span class="badge b-ok">啟用</span>'
      : '<span class="badge" style="background:#eef1f5;color:#475569;border-color:#dfe4ea">停用</span>';
    const lockCell = (failed > 0 || locked)
      ? '<span class="badge b-warn">失敗 ' + escHtml(failed) + (locked ? '／鎖定' : '') + '</span>'
      : '<span class="badge b-ok">正常</span>';
    const mustCell = u.must_change_password ? '<br><span class="badge b-warn">需改密碼</span>' : '';
    const toggleLabel = active ? '停用' : '啟用';
    const actions =
      '<button type="button" class="btn-secondary btn-mini" data-action="edit" data-user-id="' + id + '">編輯</button> ' +
      '<button type="button" class="btn-secondary btn-mini" data-action="reset-pw" data-user-id="' + id + '">重設密碼</button> ' +
      '<button type="button" class="btn-secondary btn-mini" data-action="toggle-active" data-user-id="' + id + '">' + toggleLabel + '</button> ' +
      '<button type="button" class="btn-secondary btn-mini" data-action="unlock" data-user-id="' + id + '">解鎖</button>';
    return '<tr data-user-id="' + id + '">' +
      '<td>' + escHtml(u.username || '—') + mustCell + '</td>' +
      '<td>' + escHtml(u.display_name || '—') + '</td>' +
      '<td>' + escHtml(u.email || '—') + '</td>' +
      '<td>' + userRoleBadgeHtml(u.role) + '</td>' +
      '<td>' + stateCell + '</td>' +
      '<td>' + lockCell + '</td>' +
      '<td>' + escHtml(fmtTaipei(u.last_login_at)) + '</td>' +
      '<td>' + actions + '</td>' +
    '</tr>';
  }).join('');
  tbody.innerHTML = html;
}

function auditDetailObj(detail) {
  if (!detail) return {};
  if (typeof detail === 'object') return detail;
  try {
    const p = JSON.parse(String(detail));
    return (p && typeof p === 'object') ? p : { detail: String(detail) };
  } catch (e) { return { detail: String(detail) }; }
}
function auditResultHtml(log) {
  const d = auditDetailObj(log.detail_json);
  const et = String(log.event_type || '').toLowerCase();
  const bad = (et.indexOf('fail') >= 0) || (et.indexOf('denied') >= 0) ||
    (d.success === false) || (d.ok === false) ||
    (String(d.result || '').toLowerCase() === 'failed');
  return bad ? '<span class="badge b-warn">失敗</span>' : '<span class="badge b-ok">成功</span>';
}
function auditSummaryHtml(log) {
  const d = auditDetailObj(log.detail_json);
  const keys = Object.keys(d);
  if (!keys.length) return '—';
  const parts = keys.map(function (k) {
    let v = d[k];
    if (v !== null && typeof v === 'object') v = JSON.stringify(v);
    return escHtml(k) + '：' + escHtml(v);
  });
  let s = parts.join('、');
  if (s.length > 160) s = s.slice(0, 160) + '…';
  return s;
}
function renderAuditTable(res) {
  const tbody = adminById('admin-audit-tbody');
  if (!tbody) return;
  const logs = (res && res.ok && res.data && Array.isArray(res.data.logs)) ? res.data.logs : [];
  if (!logs.length) {
    tbody.innerHTML = '<tr><td colspan="6">' +
      (res && res.ok ? '目前沒有稽核紀錄。'
                     : '無法載入稽核紀錄（HTTP ' + (res ? res.status : '?') + '）。') +
      '</td></tr>';
    return;
  }
  tbody.innerHTML = logs.map(function (log) {
    const target = log.target_type
      ? escHtml(log.target_type) + (log.target_id ? ' #' + escHtml(log.target_id) : '')
      : '—';
    return '<tr>' +
      '<td>' + escHtml(fmtTaipei(log.created_at)) + '</td>' +
      '<td>' + escHtml(log.actor_username || '—') + '</td>' +
      '<td>' + escHtml(log.event_type || '—') + '</td>' +
      '<td>' + auditResultHtml(log) + '</td>' +
      '<td>' + escHtml(log.client_ip || '—') + '</td>' +
      '<td>' + auditSummaryHtml(log) + '<br><span style="font-size:10.5px;color:var(--muted)">目標：' + target + '</span></td>' +
    '</tr>';
  }).join('');
}

/* ---------- 使用者操作 ---------- */
async function toggleUserActive(userId) {
  const u = userById(userId);
  if (!u) return;
  const isActive = (u.is_active !== false);
  try {
    const r = await apiRequest('/api/users/' + encodeURIComponent(u.user_id) + '/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({ is_active: !isActive })
    });
    if (r.ok) {
      setMsgBox('users-msg', '✅ 已' + (isActive ? '停用' : '啟用') + '帳號：' + escHtml(u.username || '') + '。', 'ok');
      loadUsersAndAudit();
    } else {
      setMsgBox('users-msg', '❌ 操作失敗：' +
        escHtml((r.data && (r.data.message || r.data.error)) || ('HTTP ' + r.status)), 'error');
    }
  } catch (e) {
    setMsgBox('users-msg', '❌ 操作失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

async function unlockUser(userId) {
  const u = userById(userId);
  if (!u) return;
  try {
    const r = await apiRequest('/api/users/' + encodeURIComponent(u.user_id) + '/unlock', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({})
    });
    if (r.ok) {
      setMsgBox('users-msg', '✅ 已解除帳號鎖定：' + escHtml(u.username || '') + '。', 'ok');
      loadUsersAndAudit();
    } else {
      setMsgBox('users-msg', '❌ 解鎖失敗：' +
        escHtml((r.data && (r.data.message || r.data.error)) || ('HTTP ' + r.status)), 'error');
    }
  } catch (e) {
    setMsgBox('users-msg', '❌ 解鎖失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

function openUserEditModal(userId, mode) {
  const u = userById(userId);
  if (!u) return;
  editingUserId = u.user_id;
  editingUserMode = mode || 'edit';
  const disp = adminById('ue-display'); if (disp) disp.value = u.display_name || '';
  const mail = adminById('ue-email'); if (mail) mail.value = u.email || '';
  const role = adminById('ue-role'); if (role) role.value = String(u.role || 'user');
  const act = adminById('ue-active'); if (act) act.checked = (u.is_active !== false);
  const np = adminById('ue-new-password'); if (np) np.value = '';
  const mc = adminById('ue-must-change'); if (mc) mc.checked = !!u.must_change_password;
  setMsgBox('ue-msg', '');
  const title = adminById('ue-title');
  if (title) {
    title.textContent = (editingUserMode === 'reset-pw' ? '🔑 重設密碼：' : '編輯使用者：') +
      (u.username || '');
  }
  const modal = adminById('user-edit-modal');
  if (modal) modal.hidden = false;
  const focus = editingUserMode === 'reset-pw' ? adminById('ue-new-password') : adminById('ue-display');
  if (focus) setTimeout(function () { focus.focus(); }, 0);
}
function closeUserEditModal() {
  const modal = adminById('user-edit-modal');
  if (modal) modal.hidden = true;
  editingUserId = null;
  editingUserMode = 'edit';
}

async function saveUserEdit() {
  if (editingUserId === null || editingUserId === undefined) return;
  const u = userById(editingUserId);
  const np = adminById('ue-new-password');
  const pw = np ? String(np.value || '') : '';
  const mcEl = adminById('ue-must-change');
  const mustChange = mcEl ? !!mcEl.checked : true;
  const disp = adminById('ue-display');
  const mail = adminById('ue-email');
  const role = adminById('ue-role');
  const act = adminById('ue-active');
  const id = encodeURIComponent(editingUserId);
  try {
    if (pw) {
      const r = await apiRequest('/api/users/' + id + '/reset-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ new_password: pw, must_change_password: mustChange })
      });
      if (!r.ok) {
        setMsgBox('ue-msg', '❌ 重設密碼失敗：' +
          escHtml((r.data && (r.data.message || r.data.error)) || ('HTTP ' + r.status)), 'error');
        return;
      }
      /* 僅在使用者同時異動了個人資料時，才補送 update */
      const changed = !u || (
        String(disp ? disp.value : '') !== String(u.display_name || '') ||
        String(mail ? mail.value : '') !== String(u.email || '') ||
        String(role ? role.value : '') !== String(u.role || '') ||
        !!(act && act.checked) !== (u.is_active !== false)
      );
      if (changed) {
        const r2 = await apiRequest('/api/users/' + id + '/update', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
          body: JSON.stringify({
            display_name: disp ? disp.value : '',
            email: mail ? mail.value : '',
            role: role ? role.value : 'user',
            is_active: !!(act && act.checked)
          })
        });
        if (!r2.ok) {
          setMsgBox('ue-msg', '⚠️ 密碼已重設，但個人資料更新失敗：' +
            escHtml((r2.data && (r2.data.message || r2.data.error)) || ('HTTP ' + r2.status)), 'error');
          return;
        }
      }
      setMsgBox('ue-msg', '✅ 已更新使用者資料。', 'ok');
    } else {
      const r = await apiRequest('/api/users/' + id + '/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({
          display_name: disp ? disp.value : '',
          email: mail ? mail.value : '',
          role: role ? role.value : 'user',
          is_active: !!(act && act.checked)
        })
      });
      if (!r.ok) {
        setMsgBox('ue-msg', '❌ 更新失敗：' +
          escHtml((r.data && (r.data.message || r.data.error)) || ('HTTP ' + r.status)), 'error');
        return;
      }
      setMsgBox('ue-msg', '✅ 已更新使用者資料。', 'ok');
    }
    setTimeout(function () { closeUserEditModal(); loadUsersAndAudit(); }, 600);
  } catch (e) {
    setMsgBox('ue-msg', '❌ 儲存失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

async function createUser() {
  const un = adminById('new-user-username');
  const dp = adminById('new-user-display');
  const em = adminById('new-user-email');
  const ro = adminById('new-user-role');
  const pw = adminById('new-user-password');
  const mc = adminById('new-user-must-change');
  const username = un ? String(un.value || '').trim() : '';
  const displayName = dp ? String(dp.value || '').trim() : '';
  const email = em ? String(em.value || '').trim() : '';
  const role = ro ? String(ro.value || 'user') : 'user';
  const password = pw ? String(pw.value || '') : '';
  const mustChange = mc ? !!mc.checked : true;
  if (!username) { setMsgBox('users-msg', '⚠️ 請填寫帳號（username）。', 'error'); return; }
  if (!password || password.length < 10) {
    setMsgBox('users-msg', '⚠️ 初始密碼至少 10 碼。', 'error'); return;
  }
  try {
    const r = await apiRequest('/api/users', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({
        username: username,
        display_name: displayName || username,
        email: email,
        role: role,
        password: password,
        must_change_password: mustChange
      })
    });
    if (r.ok) {
      setMsgBox('users-msg', '✅ 已建立使用者：' + escHtml(username) + '。', 'ok');
      if (pw) pw.value = '';
      if (un) un.value = '';
      if (dp) dp.value = '';
      if (em) em.value = '';
      loadUsersAndAudit();
    } else {
      setMsgBox('users-msg', '❌ 建立失敗：' +
        escHtml((r.data && (r.data.message || r.data.error)) || ('HTTP ' + r.status)), 'error');
    }
  } catch (e) {
    setMsgBox('users-msg', '❌ 建立失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}

/* ---------- 改密碼 / 登出 ---------- */
function openPasswordModal(hint) {
  ['pw-current', 'pw-new', 'pw-confirm'].forEach(function (id) {
    const n = adminById(id); if (n) n.value = '';
  });
  setMsgBox('pw-msg', hint ? escHtml(hint) : '');
  const modal = adminById('pw-modal');
  if (modal) modal.hidden = false;
  const cur = adminById('pw-current');
  if (cur) setTimeout(function () { cur.focus(); }, 0);
}
function closePasswordModal() {
  const modal = adminById('pw-modal');
  if (modal) modal.hidden = true;
}
async function savePasswordChange() {
  const cur = adminById('pw-current');
  const nw = adminById('pw-new');
  const cf = adminById('pw-confirm');
  const currentPassword = cur ? String(cur.value || '') : '';
  const newPassword = nw ? String(nw.value || '') : '';
  const confirmPassword = cf ? String(cf.value || '') : '';
  if (!currentPassword) { setMsgBox('pw-msg', '⚠️ 請輸入目前密碼。', 'error'); return; }
  if (newPassword.length < 10) { setMsgBox('pw-msg', '⚠️ 新密碼至少 10 碼。', 'error'); return; }
  if (newPassword !== confirmPassword) { setMsgBox('pw-msg', '⚠️ 兩次輸入的新密碼不一致。', 'error'); return; }
  try {
    const r = await apiRequest('/api/auth/change-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword })
    });
    if (r.ok) {
      setMsgBox('pw-msg', '✅ 密碼已更新，1 秒後自動關閉視窗。', 'ok');
      if (currentUser) currentUser.must_change_password = false;
      setTimeout(function () { closePasswordModal(); }, 1000);
    } else {
      setMsgBox('pw-msg', '❌ 變更失敗：' +
        escHtml((r.data && (r.data.message || r.data.error)) || ('HTTP ' + r.status)), 'error');
    }
  } catch (e) {
    setMsgBox('pw-msg', '❌ 變更失敗（連線錯誤）：' +
      escHtml(e && e.message ? e.message : '未知錯誤'), 'error');
  }
}
async function doLogout() {
  try {
    await apiRequest('/api/auth/logout', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify({})
    });
  } catch (e) { /* 即使登出 API 失敗也要跳轉登入頁 */ }
  location.href = '/login';
}

/* ---------- 事件綁定 ---------- */
function bindAuthAndUserEvents() {
  const bind = function (id, fn) {
    const n = adminById(id);
    if (n) n.addEventListener('click', fn);
  };
  bind('btn-logout', doLogout);
  bind('btn-open-pw-modal', function () { openPasswordModal(''); });
  bind('btn-close-pw', closePasswordModal);
  bind('btn-save-pw', savePasswordChange);
  bind('btn-close-user-edit', closeUserEditModal);
  bind('btn-save-user-edit', saveUserEdit);
  bind('btn-refresh-users', function () { loadUsersAndAudit(); });
  bind('btn-create-user', createUser);
  const tbody = adminById('admin-users-tbody');
  if (tbody) {
    tbody.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const btn = t.closest('[data-action]');
      if (!btn) return;
      const action = btn.getAttribute('data-action');
      const userId = btn.getAttribute('data-user-id');
      if (!action || !userId) return;
      if (action === 'edit') openUserEditModal(userId, 'edit');
      else if (action === 'reset-pw') openUserEditModal(userId, 'reset-pw');
      else if (action === 'toggle-active') toggleUserActive(userId);
      else if (action === 'unlock') unlockUser(userId);
    });
  }
}
bindAuthAndUserEvents();
bootAuth();

/* ---------- 批次 3：水情與氣象新聞頁面（管理人員與一般使用者皆可瀏覽） ---------- */
const NEWS_WATER_RE = /水庫|蓄水|缺水|乾旱|枯旱|降雨|梅雨|颱風|水情|供水|限水|旱象|雨量|抗旱|河川|氣象|聖嬰|反聖嬰|展望/;
const NEWS_PAGE_SIZE = 30;
const NEWS_SOURCE_LABEL = {
  wra_drought_warning: '水利署枯旱預警',
  cwa_outlook: '氣象署長期展望',
  park_news: '園區新聞',
  wra_bulletin: '水利署供水通報'
};
const NEWS_PARK_LABEL = { hsinchu: '竹科', central: '中科', southern: '南科', national: '全臺展望' };
/* 批次 3B：經濟部旱災計畫五級水情衝擊燈號（THESIS_SPEC.md / 5×5 矩陣 I 軸） */
const NEWS_IMPACT_LEVELS = {
  5: { label: 'I5 紅燈', color: '#dc2626', soft: '#fef2f2', text: '#991b1b' },
  4: { label: 'I4 橘燈', color: '#ea580c', soft: '#fff7ed', text: '#9a3412' },
  3: { label: 'I3 黃燈', color: '#ca8a04', soft: '#fefce8', text: '#854d0e' },
  2: { label: 'I2 綠燈', color: '#16a34a', soft: '#f0fdf4', text: '#166534' },
  1: { label: 'I1 藍燈', color: '#2563eb', soft: '#eff6ff', text: '#1e40af' },
  0: { label: '未評分', color: '#94a3b8', soft: '#f8fafc', text: '#475569' }
};
/* 批次 3B：衝擊評分依據來源（impact_source） */
const NEWS_IMPACT_SOURCE_LABEL = {
  wra_official: '水利署官方',
  minimax_m4: 'AI 評分',
  rule_scored: '規則初判'
};
const newsState = {
  park: 'all', source: 'all', q: '', waterOnly: true,
  impact: 'all', sort: 'date_desc', impactCounts: null,
  offset: 0, total: 0, mode: 'offline'
};
/* 批次 2B：已載入的新聞（供跨頁統計「同日轉載」） */
let newsRenderedItems = [];

/* 離線 file:/// 模式：合併 D.bulletins_by_park 與 D.national_outlook */
function collectOfflineNews() {
  const out = [];
  const byPark = (D.bulletins_by_park || {});
  Object.keys(byPark).forEach(function (pid) {
    const list = Array.isArray(byPark[pid]) ? byPark[pid] : [];
    list.forEach(function (it) {
      if (!it || typeof it !== 'object') return;
      if (newsIsTestTitle(it)) return;   /* 批次 3B：排除測試用新聞 */
      const row = Object.assign({}, it);
      if (!row.park_id) row.park_id = pid;
      out.push(row);
    });
  });
  const nat = Array.isArray(D.national_outlook) ? D.national_outlook : [];
  nat.forEach(function (it) {
    if (!it || typeof it !== 'object') return;
    if (newsIsTestTitle(it)) return;     /* 批次 3B：排除測試用新聞 */
    const row = Object.assign({}, it);
    if (!row.park_id) row.park_id = 'national';
    out.push(row);
  });
  return out;
}

function newsMatchesWater(it) {
  const t = String((it && it.title) || '') + ' ' + String((it && it.content) || '');
  return NEWS_WATER_RE.test(t);
}

/* 批次 3B：取單則新聞的衝擊等級（1~5；無評分回 0） */
function newsImpactLevel(it) {
  const v = Number((it && it.impact_level) || 0);
  if (!v || isNaN(v) || v < 1 || v > 5) return 0;
  return Math.round(v);
}

/* 前端過濾（園區／來源／關鍵字／水情／衝擊等級），與後端 /api/news 條件一致
   skipImpact=true 時不套用 impact 條件（供 impact_counts 統計用） */
function newsFilterItems(items, skipImpact) {
  const park = newsState.park, source = newsState.source;
  const q = String(newsState.q || '').trim().toLowerCase();
  const impact = skipImpact ? 'all' : String(newsState.impact || 'all');
  return (items || []).filter(function (it) {
    if (!it || typeof it !== 'object') return false;
    if (newsIsTestTitle(it)) return false;   /* 批次 3B：排除測試用新聞 */
    if (park && park !== 'all' && String(it.park_id || '') !== park) return false;
    if (source && source !== 'all' && String(it.source_type || '') !== source) return false;
    if (newsState.waterOnly && !newsMatchesWater(it)) return false;
    if (impact && impact !== 'all' && newsImpactLevel(it) !== Number(impact)) return false;
    if (q) {
      const hay = (String(it.title || '') + ' ' + String(it.content || '') + ' ' + String(it.source_name || '')).toLowerCase();
      if (hay.indexOf(q) < 0) return false;
    }
    return true;
  });
}

/* 批次 3B：日期排序鍵（published_date 為 YYYY-MM-DD；缺失時回 0） */
function newsDateSortKey(it) {
  const d = String((it && it.published_date) || '').trim().slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return 0;
  const t = Date.parse(d + 'T00:00:00Z');
  return isNaN(t) ? 0 : t;
}

/* 批次 3B：離線模式排序（date_desc / impact_desc / impact_asc），與後端 ORDER BY 一致 */
function newsSortItems(items) {
  const arr = (items || []).slice();
  const mode = String(newsState.sort || 'date_desc');
  const byDate = function (a, b) {
    const d = newsDateSortKey(b) - newsDateSortKey(a);
    if (d !== 0) return d;
    return String((b && b.published_at) || '').localeCompare(String((a && a.published_at) || ''));
  };
  if (mode === 'impact_desc' || mode === 'impact_asc') {
    const dir = (mode === 'impact_desc') ? 1 : -1;
    arr.sort(function (a, b) {
      const d = (newsImpactLevel(b) - newsImpactLevel(a)) * dir;
      if (d !== 0) return d;
      return byDate(a, b);
    });
    return arr;
  }
  arr.sort(byDate);
  return arr;
}

/* 批次 3B：統計各衝擊等級筆數（1~5；對應後端 impact_counts） */
function newsComputeImpactCounts(items) {
  const counts = { '1': 0, '2': 0, '3': 0, '4': 0, '5': 0 };
  (items || []).forEach(function (it) {
    const lvl = newsImpactLevel(it);
    if (lvl >= 1 && lvl <= 5) counts[String(lvl)] += 1;
  });
  return counts;
}

/* 批次 3B：更新衝擊等級篩選膠囊上的即時筆數 */
function newsUpdateImpactPillCounts() {
  const counts = newsState.impactCounts || null;
  adminByAll('#news-impact-pills [data-impact-count]').forEach(function (el) {
    const key = String(el.getAttribute('data-impact-count') || '');
    let n = 0;
    if (counts) {
      if (key === 'all') {
        n = ['1', '2', '3', '4', '5'].reduce(function (a, k) { return a + (Number(counts[k]) || 0); }, 0);
      } else {
        n = Number(counts[key]) || 0;
      }
    }
    el.textContent = n > 0 ? String(n) : '';
  });
}

/* 批次 2B：去掉標題／摘要尾端的「- 媒體名稱」等來源後綴 */
function newsStripMediaSuffix(s, sourceName) {
  let t = String(s || '').trim();
  const src = String(sourceName || '').trim();
  if (src && src.length >= 2) {
    const seps = [' - ', ' － ', ' — ', ' ・ ', ' | ', ' ', '-', '－', '—', '・'];
    for (let i = 0; i < seps.length; i++) {
      const suf = seps[i] + src;
      if (t.length > suf.length && t.slice(-suf.length) === suf) {
        t = t.slice(0, t.length - suf.length).trim();
        break;
      }
    }
  }
  return t;
}
/* 批次 2B：比較用正規化字串（去空白與常見標點） */
function newsNormalizeKey(s) {
  return String(s || '')
    .toLowerCase()
    .replace(/[\s　]+/g, '')
    .replace(/[「」『』"'（）()\[\]【】《》〈〉,，。.、；;：:!！?？~～\-–—_·|/\\+*=<>]/g, '');
}
/* 批次 2B：摘要是否與標題重複（完全相同或幾乎相同） */
function newsSnippetIsDuplicate(titleKey, snippetKey) {
  if (!snippetKey) return true;
  if (!titleKey) return false;
  if (snippetKey === titleKey) return true;
  const longer = titleKey.length >= snippetKey.length ? titleKey : snippetKey;
  const shorter = titleKey.length >= snippetKey.length ? snippetKey : titleKey;
  if (shorter.length >= 4 && longer.indexOf(shorter) === 0 && (longer.length - shorter.length) <= 3) return true;
  return false;
}
function newsSummaryText(it) {
  let s = String((it && (it.content || it.summary)) || '');
  s = s.replace(/\s+/g, ' ').trim();
  if (s.length > 160) s = s.slice(0, 160) + '…';
  return s;
}
/* 批次 3B：轉載比對用標題正規化
   - wra_drought_warning／wra_bulletin（官方通報）：完全不裁切後綴 → 「－台中」「－苗栗」各自獨立
   - park_news／cwa_outlook：僅裁切尾端「 - 媒體名稱」（半形連字號），不動全形「－」地區標示
   - 其他來源：一律不裁切 */
function newsReprintTitleKey(it) {
  const st = String((it && it.source_type) || '');
  let t = String((it && it.title) || '').trim();
  if (st === 'wra_drought_warning' || st === 'wra_bulletin') return newsNormalizeKey(t);
  const src = String((it && it.source_name) || '').trim();
  if (src && src.length >= 2) {
    const seps = [' - ', ' – ', ' — ', ' | '];
    for (let i = 0; i < seps.length; i++) {
      const suf = seps[i] + src;
      if (t.length > suf.length && t.slice(-suf.length) === suf) {
        t = t.slice(0, t.length - suf.length).trim();
        break;
      }
    }
  }
  return newsNormalizeKey(t);
}
/* 批次 3B：轉載索引 key = 同園區 + 同日 + 完全相同之正規化標題
   wra_drought_warning 回傳 '' → 永不與任何項目合併（官方乾旱警示各自成卡） */
function newsSameDayKey(it) {
  const st = String((it && it.source_type) || '');
  if (st === 'wra_drought_warning') return '';
  const pid = String((it && it.park_id) || '').trim();
  const d = String((it && it.published_date) || '').trim().slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return '';
  const t = newsReprintTitleKey(it);
  if (!t) return '';
  return pid + '||' + d + '||' + t;
}
/* 批次 3B：測試用新聞（標題含「(測試)」／「（測試）」）一律排除 */
function newsIsTestTitle(it) {
  const t = String((it && it.title) || '');
  return t.indexOf('(測試)') !== -1 || t.indexOf('（測試）') !== -1;
}
function newsCardHtml(it, opts) {
  const o = opts || {};
  const u = safeUrl(it.url);
  const title = String(it.title || '—');
  const titleHtml = u
    ? '<a href="' + escHtml(u) + '" target="_blank" rel="noopener noreferrer">' + escHtml(title) + '</a>'
    : escHtml(title);
  const srcType = String(it.source_type || '');
  const srcLabel = NEWS_SOURCE_LABEL[srcType] || srcType || '—';
  const parkId = String(it.park_id || '');
  const parkLabel = NEWS_PARK_LABEL[parkId] || parkId || '—';
  const general = newsMatchesWater(it) ? '' :
    '<span class="badge" style="background:#eef1f5;color:#475569;border-color:#dfe4ea">一般公告</span>';
  /* 批次 3B：舊的「同日轉載」徽章已移除（實際轉載合併改由下方 footer 呈現，
     舊徽章曾把「－台中」與「－苗栗」等不同官方通報誤標為轉載） */
  /* 批次 3B：MOEA 五級衝擊燈號徽章 + 評分依據來源小晶片 */
  const lvl = newsImpactLevel(it);
  const impMeta = NEWS_IMPACT_LEVELS[lvl] || NEWS_IMPACT_LEVELS[0];
  const rationale = String((it && it.impact_rationale) || '').trim();
  const impTip = rationale || (impMeta.label + '：本則尚未附衝擊評分理由');
  const impBadge = '<span class="news-imp-badge imp-' + lvl + '" title="' + escHtml(impTip) + '">'
    + escHtml(impMeta.label) + '</span>';
  const basisKey = String((it && it.impact_source) || '').trim();
  const basisChip = basisKey
    ? '<span class="news-src-chip src-' + escHtml(basisKey) + '">'
      + escHtml(NEWS_IMPACT_SOURCE_LABEL[basisKey] || basisKey) + '</span>'
    : '';
  /* 批次 3B：同日他媒轉載 footer（可點擊連到轉載網址） */
  const reprints = (o.reprints || []).filter(function (o2) { return o2 && (o2.url || o2.source_name); });
  const reprintHtml = reprints.length
    ? '<div class="news-reprint-line">同日他媒轉載：' + reprints.map(function (o2) {
        const u = safeUrl(o2.url);
        const nm = String(o2.source_name || '其他媒體');
        return u
          ? '<a href="' + escHtml(u) + '" target="_blank" rel="noopener noreferrer">' + escHtml(nm) + ' ↗</a>'
          : escHtml(nm);
      }).join('、') + '</div>'
    : '';
  /* 批次 2B：摘要為空或與標題重複時，不再重複渲染摘要段落 */
  const titleKey = newsNormalizeKey(newsStripMediaSuffix(title, it.source_name));
  const snippet = newsSummaryText(it);
  const snippetKey = newsNormalizeKey(newsStripMediaSuffix(snippet, it.source_name));
  const summaryHtml = newsSnippetIsDuplicate(titleKey, snippetKey)
    ? '' : '<div class="news-card-summary">' + escHtml(snippet) + '</div>';
  return '<article class="news-card imp-lvl-' + lvl + '">' +
    '<div class="news-card-meta">' +
      impBadge +
      basisChip +
      '<span class="badge b-blue">' + escHtml(srcLabel) + '</span>' +
      '<span class="badge">' + escHtml(parkLabel) + '</span>' +
      general +
      '<span class="news-card-date">' + escHtml(String(it.published_date || '—')) + '</span>' +
    '</div>' +
    '<div class="news-card-title">' + titleHtml + '</div>' +
    summaryHtml +
    reprintHtml +
  '</article>';
}

/* 批次 3B：真正「同日 + 同正規化標題」的轉載合併 → 僅保留一張卡（取衝擊最高者） */
function newsGroupReprints(items) {
  const groups = Object.create(null);
  const order = [];
  (items || []).forEach(function (it, idx) {
    if (!it || typeof it !== 'object') return;
    const k = newsSameDayKey(it) || ('__uid#' + idx);
    if (!groups[k]) {
      groups[k] = { primary: it, others: [] };
      order.push(k);
      return;
    }
    const g = groups[k];
    if (newsImpactLevel(it) > newsImpactLevel(g.primary)) {
      g.others.push(g.primary);
      g.primary = it;
    } else {
      g.others.push(it);
    }
  });
  return order.map(function (k) { return groups[k]; });
}

function renderNewsList(items, append, total) {
  const grid = adminById('news-list-grid');
  if (!grid) return;
  const arr = Array.isArray(items) ? items : [];
  if (!append) newsRenderedItems = [];
  newsRenderedItems = newsRenderedItems.concat(arr);
  if (!newsRenderedItems.length) {
    if (!append) {
      grid.innerHTML = '<div class="news-empty">目前沒有符合條件的新聞紀錄（可取消「僅顯示高度水情／氣象相關」、更換園區或來源後再試）。</div>';
    }
  } else {
    /* 批次 3B：同日同標題的轉載合併為一張卡，其餘他媒列為 footer 連結 */
    const groups = newsGroupReprints(newsRenderedItems);
    grid.innerHTML = groups.map(function (g) {
      return newsCardHtml(g.primary, { reprints: g.others || [] });
    }).join('');
  }
  const badge = adminById('news-total-badge');
  if (badge) badge.textContent = String(total) + ' 筆';
}

function setNewsMoreVisible(show) {
  const btn = adminById('btn-news-more');
  if (btn) btn.hidden = !show;
}

/* loadNewsPage(reset)：在線走 /api/news；離線走內嵌快照（零 fetch、零 console error） */
async function loadNewsPage(reset) {
  const grid = adminById('news-list-grid');
  if (!grid) return;
  if (reset) newsState.offset = 0;
  const limit = NEWS_PAGE_SIZE;
  const offset = newsState.offset;
  let items = null;
  let total = 0;
  newsState.impactCounts = null;
  if (isHttpOrigin) {
    try {
      const qs = new URLSearchParams();
      qs.set('park', newsState.park);
      qs.set('source_type', newsState.source);
      qs.set('q', String(newsState.q || ''));
      qs.set('water_only', newsState.waterOnly ? '1' : '0');
      qs.set('impact', String(newsState.impact || 'all'));
      qs.set('sort', String(newsState.sort || 'date_desc'));
      qs.set('limit', String(limit));
      qs.set('offset', String(offset));
      const res = await apiRequest('/api/news?' + qs.toString());
      if (res && res.ok && res.data && Array.isArray(res.data.items)) {
        items = res.data.items;
        total = Number(res.data.total) || 0;
        newsState.mode = 'online';
        if (res.data.impact_counts && typeof res.data.impact_counts === 'object') {
          newsState.impactCounts = res.data.impact_counts;
        }
      }
    } catch (e) { items = null; }
  }
  if (!items) {
    const filtered = newsFilterItems(collectOfflineNews());
    const sorted = newsSortItems(filtered);
    total = sorted.length;
    items = sorted.slice(offset, offset + limit);
    newsState.mode = 'offline';
    newsState.impactCounts = newsComputeImpactCounts(newsFilterItems(collectOfflineNews(), true));
  }
  if (!newsState.impactCounts) {
    newsState.impactCounts = newsComputeImpactCounts(items);
  }
  newsUpdateImpactPillCounts();
  newsState.total = total;
  renderNewsList(items, !reset, total);
  newsState.offset = offset + (items ? items.length : 0);
  setNewsMoreVisible(newsState.offset < total);
}

function applyNewsParkFilter(park, skipLoad) {
  newsState.park = park || 'all';
  adminByAll('.news-pill[data-news-park]').forEach(function (b) {
    const on = (b.dataset.newsPark === newsState.park);
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  if (!skipLoad) loadNewsPage(true);
}

/* 批次 3B：套用水情衝擊等級篩選（all / 1~5） */
function applyNewsImpactFilter(lvl, skipLoad) {
  newsState.impact = String(lvl || 'all');
  adminByAll('#news-impact-pills [data-news-impact]').forEach(function (b) {
    const on = (String(b.getAttribute('data-news-impact')) === newsState.impact);
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  if (!skipLoad) loadNewsPage(true);
}

function bindNewsEvents() {
  adminByAll('.news-pill[data-news-park]').forEach(function (b) {
    b.addEventListener('click', function () { applyNewsParkFilter(b.dataset.newsPark); });
  });
  const src = adminById('news-source-filter');
  if (src) {
    src.addEventListener('change', function () {
      newsState.source = src.value || 'all';
      loadNewsPage(true);
    });
  }
  const kw = adminById('news-search-input');
  const doSearch = function () {
    newsState.q = kw ? String(kw.value || '') : '';
    loadNewsPage(true);
  };
  const btnSearch = adminById('btn-news-search');
  if (btnSearch) btnSearch.addEventListener('click', doSearch);
  if (kw) {
    kw.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === 'Enter') { e.preventDefault(); doSearch(); }
    });
  }
  const wo = adminById('news-water-only');
  if (wo) {
    wo.addEventListener('change', function () {
      newsState.waterOnly = !!wo.checked;
      loadNewsPage(true);
    });
  }
  const more = adminById('btn-news-more');
  if (more) more.addEventListener('click', function () { loadNewsPage(false); });
  /* 批次 3B：排序下拉（date_desc / impact_desc / impact_asc） */
  const sortSel = adminById('news-sort-select');
  if (sortSel) {
    sortSel.addEventListener('change', function () {
      newsState.sort = sortSel.value || 'date_desc';
      loadNewsPage(true);
    });
  }
  /* 批次 3B：衝擊等級膠囊（全部等級 / I5~I1） */
  adminByAll('#news-impact-pills [data-news-impact]').forEach(function (b) {
    b.addEventListener('click', function () {
      applyNewsImpactFilter(b.getAttribute('data-news-impact'));
    });
  });
  /* 右側風險卡「全部相關新聞 →」捷徑 */
  document.addEventListener('click', function (e) {
    const t = e.target;
    if (!t || typeof t.closest !== 'function') return;
    const jump = t.closest('[data-jump-news]');
    if (!jump) return;
    e.preventDefault();
    applyNewsParkFilter(jump.getAttribute('data-jump-news') || 'all', true);
    switchAdminView('news');
  });
}
bindNewsEvents();

/* ==========================================================================
   批次 5：資料表瀏覽（唯讀，PostgreSQL）
   —— 後端：GET /api/admin/db/tables、GET /api/admin/db/table
   ========================================================================== */
let dbTables = [];
let dbCurrent = null;
let dbPage = 1;
let dbPageSize = 25;
let dbQuery = '';
let dbOrderCol = '';
let dbOrderDir = 'desc';
let dbRows = [];
let dbCols = [];
let dbTotal = 0;
let dbTotalPages = 0;
const DB_GROUP_ORDER = ['自動化即時', '風險與模型', '唯讀保護區'];

function dbSetMsg(html, kind) {
  const n = adminById('db-msg');
  if (!n) return;
  n.innerHTML = html;
  n.classList.remove('ok', 'error');
  if (kind) n.classList.add(kind);
}
function showDbOfflineNotice() {
  const note = adminById('db-offline-note');
  if (note) {
    note.style.display = 'block';
    note.textContent = '離線預覽模式無法即時查詢 PostgreSQL，請開啟 Docker 後台後使用。';
  }
  const host = adminById('db-catalog');
  if (host) {
    host.innerHTML = '<p class="note">離線預覽模式無法即時查詢 PostgreSQL，請開啟 Docker 後台後使用。</p>';
  }
  dbSetMsg('<span class="note">離線預覽模式：資料表瀏覽需要後台連線，請啟動本機後台後再試。</span>');
}
function dbNormalizeColumns(cols) {
  if (!Array.isArray(cols)) return [];
  const out = [];
  cols.forEach(function (c) {
    if (typeof c === 'string') { out.push({ name: c }); return; }
    if (c && typeof c === 'object') {
      const n = c.name || c.column || c.col || c.column_name || '';
      if (n) out.push({ name: String(n), type: c.type || c.data_type || '' });
      return;
    }
    if (c !== null && c !== undefined) out.push({ name: String(c) });
  });
  return out;
}
function dbCellText(v) {
  if (v === null || v === undefined) return { text: '—', raw: '', isNull: true };
  if (typeof v === 'object') {
    let s = '';
    try { s = JSON.stringify(v); } catch (e) { s = String(v); }
    return { text: s.length > 60 ? s.slice(0, 60) + '…' : s, raw: s };
  }
  const s = String(v);
  return { text: s.length > 60 ? s.slice(0, 60) + '…' : s, raw: s };
}
function renderDbCatalog() {
  const host = adminById('db-catalog');
  if (!host) return;
  if (!dbTables.length) { host.innerHTML = '<p class="note">尚未載入資料表目錄。</p>'; return; }
  const cntLbl = adminById('db-table-count-label');
  if (cntLbl) cntLbl.textContent = String(dbTables.length);
  const groups = {};
  dbTables.forEach(function (t) {
    const g = (t && t.group) ? String(t.group) : '其他';
    if (!groups[g]) groups[g] = [];
    groups[g].push(t);
  });
  const order = DB_GROUP_ORDER.concat(Object.keys(groups).filter(function (g) {
    return DB_GROUP_ORDER.indexOf(g) < 0;
  }));
  let html = '';
  order.forEach(function (g) {
    if (!groups[g]) return;
    html += '<div class="db-group"><h4>' + escHtml(g) +
      '<span class="db-group-count">' + groups[g].length + ' 張</span></h4><div class="db-grid">';
    groups[g].forEach(function (t) {
      const active = (dbCurrent && dbCurrent.name === t.name) ? ' active' : '';
      const rc = (t.row_count === null || t.row_count === undefined) ? '—' : String(t.row_count);
      const ld = t.latest_date ? String(t.latest_date).slice(0, 10) : '';
      html += '<button type="button" class="db-card' + active + '" data-db-table="' + escHtml(t.name) + '">' +
        '<span class="db-card-label">' + escHtml(t.label || t.name) + '</span>' +
        '<span class="db-card-name">' + escHtml(t.name) + '</span>' +
        '<span class="db-card-meta">' + escHtml(rc) + ' 筆' +
        (ld ? ' · 最新 ' + escHtml(ld) : '') + '</span>' +
        '</button>';
    });
    html += '</div></div>';
  });
  host.innerHTML = html;
}
function renderDbTable() {
  const thead = adminById('db-thead');
  const tbody = adminById('db-tbody');
  if (!thead || !tbody) return;
  if (!dbCols.length) {
    thead.innerHTML = '';
    tbody.innerHTML = '<tr><td colspan="1">請先於上方目錄選擇一張資料表。</td></tr>';
    return;
  }
  thead.innerHTML = '<tr>' + dbCols.map(function (c) {
    const name = c.name;
    const arrow = (dbOrderCol === name)
      ? ' <span class="db-sort-arrow">' + (dbOrderDir === 'asc' ? '▲' : '▼') + '</span>' : '';
    return '<th class="sortable" data-db-sort="' + escHtml(name) + '">' + escHtml(name) + arrow + '</th>';
  }).join('') + '</tr>';
  if (!dbRows.length) {
    tbody.innerHTML = '<tr><td colspan="' + dbCols.length + '">此查詢條件下沒有資料。</td></tr>';
    return;
  }
  tbody.innerHTML = dbRows.map(function (row, ri) {
    return '<tr>' + dbCols.map(function (c) {
      const f = dbCellText(row ? row[c.name] : null);
      const title = (f.raw && f.raw.length > 60) ? ' title="' + escHtml(f.raw) + '"' : '';
      return '<td><button type="button" class="db-cell-btn"' + title +
        ' data-db-row="' + ri + '" data-db-col="' + escHtml(c.name) + '">' +
        escHtml(f.text) + '</button></td>';
    }).join('') + '</tr>';
  }).join('');
}
function updateDbPagination() {
  const info = adminById('db-page-info');
  if (info) info.textContent = '第 ' + dbPage + ' / ' + dbTotalPages + ' 頁（共 ' + dbTotal + ' 筆）';
  const prev = adminById('db-prev');
  const next = adminById('db-next');
  if (prev) prev.disabled = (dbPage <= 1);
  if (next) next.disabled = (dbPage >= dbTotalPages);
}
async function loadDbBrowserTables() {
  if (!backendOnline || !isHttpOrigin) { showDbOfflineNotice(); return; }
  const note = adminById('db-offline-note');
  if (note) { note.style.display = 'none'; note.textContent = '離線預覽模式無法即時查詢 PostgreSQL，請開啟 Docker 後台後使用。'; }
  dbSetMsg('⏳ 載入資料表目錄…');
  try {
    const r = await apiRequest('/api/admin/db/tables');
    const d = (r && r.data) || {};
    if (!r.ok || !d.ok) {
      dbSetMsg('❌ 資料表目錄載入失敗：' + escHtml((d && (d.error || d.message)) || ('HTTP ' + r.status)), 'error');
      return;
    }
    dbTables = Array.isArray(d.tables) ? d.tables : [];
    renderDbCatalog();
    dbSetMsg('✅ 已載入 ' + dbTables.length + ' 張資料表。', 'ok');
    if (!dbCurrent && dbTables.length) selectDbTable(dbTables[0].name);
  } catch (e) {
    dbSetMsg('❌ 資料表目錄載入失敗：' + escHtml((e && e.message) ? e.message : '未知錯誤'), 'error');
  }
}
async function selectDbTable(name) {
  if (!name) return;
  let meta = null;
  for (let i = 0; i < dbTables.length; i++) {
    if (dbTables[i] && dbTables[i].name === name) { meta = dbTables[i]; break; }
  }
  dbCurrent = meta || { name: name };
  dbPage = 1;
  dbQuery = '';
  dbOrderCol = dbCurrent.default_order_col || '';
  dbOrderDir = 'desc';
  const si = adminById('db-search-input');
  if (si) si.value = '';
  const ttl = adminById('db-table-title');
  if (ttl) ttl.textContent = dbCurrent.label || dbCurrent.name;
  const desc = adminById('db-table-desc');
  if (desc) {
    desc.textContent = (dbCurrent.description || '') +
      (dbCurrent.primary_key ? '（主鍵：' + dbCurrent.primary_key + '）' : '');
  }
  renderDbCatalog();
  await loadDbTableRows();
}
async function loadDbTableRows() {
  if (!dbCurrent) return;
  if (!backendOnline || !isHttpOrigin) { showDbOfflineNotice(); return; }
  dbSetMsg('⏳ 查詢資料表中…');
  const params = [];
  params.push('name=' + encodeURIComponent(dbCurrent.name));
  params.push('page=' + encodeURIComponent(String(dbPage)));
  params.push('page_size=' + encodeURIComponent(String(dbPageSize)));
  if (dbQuery) params.push('q=' + encodeURIComponent(dbQuery));
  if (dbOrderCol) {
    params.push('order_col=' + encodeURIComponent(dbOrderCol));
    params.push('order_dir=' + encodeURIComponent(dbOrderDir));
  }
  try {
    const r = await apiRequest('/api/admin/db/table?' + params.join('&'));
    const d = (r && r.data) || {};
    if (!r.ok || !d.ok) {
      dbSetMsg('❌ 查詢失敗：' + escHtml((d && (d.error || d.message)) || ('HTTP ' + r.status)), 'error');
      return;
    }
    dbCols = dbNormalizeColumns(d.columns);
    dbRows = Array.isArray(d.rows) ? d.rows : [];
    dbTotal = Number(d.total) || 0;
    dbTotalPages = Number(d.total_pages) || 1;
    dbPage = Number(d.page) || dbPage;
    dbOrderCol = d.order_col || dbOrderCol;
    dbOrderDir = d.order_dir || dbOrderDir;
    renderDbTable();
    updateDbPagination();
    dbSetMsg('✅ ' + escHtml(d.label || dbCurrent.label || dbCurrent.name) +
      '：第 ' + dbPage + ' / ' + dbTotalPages + ' 頁（共 ' + dbTotal + ' 筆）。', 'ok');
  } catch (e) {
    dbSetMsg('❌ 查詢失敗：' + escHtml((e && e.message) ? e.message : '未知錯誤'), 'error');
  }
}
function dbCsvCell(v) {
  let s;
  if (v === null || v === undefined) s = '';
  else if (typeof v === 'object') { try { s = JSON.stringify(v); } catch (e) { s = String(v); } }
  else s = String(v);
  /* 防止 CSV 公式注入（= + - @ 開頭） */
  if (/^[=+@]/.test(s) || (s.charAt(0) === '-' && !/^-?\d/.test(s))) s = "'" + s;
  return '"' + s.replace(/"/g, '""') + '"';
}
function exportDbPageCsv() {
  if (!dbCols.length || !dbRows.length) { dbSetMsg('目前沒有可匯出的資料。', 'error'); return; }
  const lines = [];
  lines.push(dbCols.map(function (c) { return dbCsvCell(c.name); }).join(','));
  dbRows.forEach(function (row) {
    lines.push(dbCols.map(function (c) { return dbCsvCell(row ? row[c.name] : null); }).join(','));
  });
  const csv = '\ufeff' + lines.join('\r\n');
  try {
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = (dbCurrent && dbCurrent.name ? dbCurrent.name : 'table') + '_page' + dbPage + '.csv';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    dbSetMsg('✅ 已匯出本頁 ' + dbRows.length + ' 筆資料（UTF-8 BOM CSV）。', 'ok');
  } catch (e) {
    dbSetMsg('❌ CSV 匯出失敗：' + escHtml((e && e.message) ? e.message : '未知錯誤'), 'error');
  }
}
function openDbCellModal(col, val) {
  const m = adminById('db-cell-modal');
  const title = adminById('db-cell-title');
  const body = adminById('db-cell-body');
  if (!m) return;
  let text;
  if (val === null || val === undefined) text = '（NULL）';
  else if (typeof val === 'object') {
    try { text = JSON.stringify(val, null, 2); } catch (e) { text = String(val); }
  } else text = String(val);
  if (title) title.textContent = '🔎 ' + col;
  if (body) body.innerHTML = escHtml(text);
  adminSetHidden(m, false);
}
function closeDbCellModal() {
  adminSetHidden(adminById('db-cell-modal'), true);
}
function bindDbBrowser() {
  const rf = adminById('db-refresh');
  if (rf) rf.addEventListener('click', function () { loadDbBrowserTables(); });
  const catalog = adminById('db-catalog');
  if (catalog) {
    catalog.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const card = t.closest('[data-db-table]');
      if (!card) return;
      selectDbTable(card.getAttribute('data-db-table'));
    });
  }
  const thead = adminById('db-thead');
  if (thead) {
    thead.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const th = t.closest('th[data-db-sort]');
      if (!th) return;
      const col = th.getAttribute('data-db-sort');
      if (!col) return;
      if (dbOrderCol === col) dbOrderDir = (dbOrderDir === 'asc' ? 'desc' : 'asc');
      else { dbOrderCol = col; dbOrderDir = 'asc'; }
      dbPage = 1;
      loadDbTableRows();
    });
  }
  const tbody = adminById('db-tbody');
  if (tbody) {
    tbody.addEventListener('click', function (e) {
      const t = e.target;
      if (!t || typeof t.closest !== 'function') return;
      const btn = t.closest('.db-cell-btn');
      if (!btn) return;
      const ri = Number(btn.getAttribute('data-db-row'));
      const col = btn.getAttribute('data-db-col');
      if (!col) return;
      const row = dbRows[ri];
      openDbCellModal(col, row ? row[col] : null);
    });
  }
  const sb = adminById('db-search-btn');
  if (sb) sb.addEventListener('click', function () {
    const si = adminById('db-search-input');
    dbQuery = si ? String(si.value || '').trim() : '';
    dbPage = 1;
    loadDbTableRows();
  });
  const cb = adminById('db-clear-btn');
  if (cb) cb.addEventListener('click', function () {
    const si = adminById('db-search-input');
    if (si) si.value = '';
    dbQuery = '';
    dbPage = 1;
    loadDbTableRows();
  });
  const ps = adminById('db-page-size');
  if (ps) ps.addEventListener('change', function () {
    dbPageSize = Number(ps.value) || 25;
    dbPage = 1;
    loadDbTableRows();
  });
  const ex = adminById('db-export-csv');
  if (ex) ex.addEventListener('click', exportDbPageCsv);
  const prev = adminById('db-prev');
  if (prev) prev.addEventListener('click', function () {
    if (dbPage <= 1) return;
    dbPage -= 1;
    loadDbTableRows();
  });
  const next = adminById('db-next');
  if (next) next.addEventListener('click', function () {
    if (dbPage >= dbTotalPages) return;
    dbPage += 1;
    loadDbTableRows();
  });
  const modal = adminById('db-cell-modal');
  if (modal) {
    modal.addEventListener('click', function (e) {
      if (e.target === modal) closeDbCellModal();
    });
  }
  const closeBtn = adminById('db-cell-close');
  if (closeBtn) closeBtn.addEventListener('click', closeDbCellModal);
  document.addEventListener('keydown', function (e) {
    if (e && e.key === 'Escape') closeDbCellModal();
  });
}
bindDbBrowser();
</script>
<div id="tippy-pop" role="tooltip" aria-hidden="true"></div>
</body>
</html>
"""


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    config = read_json(REPO_ROOT / "config" / "parks_config.json")
    science_parks = read_json(GIS_DIR / "science_parks.geojson")

    park_anchors = compute_park_anchors(science_parks)
    attach_anchors_to_parks(config, park_anchors)

    model_registry = query_model_registry()
    m2_matrix = query_matrix_5x5()
    bulletins = query_recent_bulletins()
    m2_audit = load_m2_audit_meta()

    payload = clean_val({
        "generated_at": dt.datetime.now(TAIPEI_TZ).isoformat(),
        "config": config,
        "science_parks": science_parks,
        "hsp_manual_compare": read_json(GIS_DIR / "hsp_manual_compare.geojson"),
        "taiwan_counties": read_json(GIS_DIR / "taiwan_counties.geojson"),
        "key_reservoirs": read_json(GIS_DIR / "key_reservoirs.geojson"),
        "key_reservoir_polygons": read_json(GIS_DIR / "key_reservoir_polygons.geojson"),
        "selected_cwa_stations": read_json(GIS_DIR / "selected_cwa_stations.geojson"),
        "park_anchors": park_anchors,
        "model_meta": build_model_meta(),
        "recent_warnings_by_park": query_recent_warnings(),
        "park_water_usage": query_park_water_usage(),
        "db_meta": query_latest_risk_and_oni(),
        # ---- M2 真實資料庫串接 ----
        "model_registry_by_park": model_registry,
        "matrix_5x5_latest": m2_matrix.get("latest_by_park") or {},
        "matrix_5x5_history": m2_matrix.get("history_by_park") or {},
        "bulletins_by_park": {k: v for k, v in bulletins.items() if k != "national_outlook"},
        "national_outlook": bulletins.get("national_outlook") or [],
        "m2_audit_meta": m2_audit,
        # ---- v3 研究產物 bundle（唯讀；缺失時自動為 {}） ----
        "v3_bundle": load_v3_bundle(),
    })
    embedded = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("</", "<\\/")
    leaflet_css = load_vendor_asset("leaflet.css").replace("</style", r"<\/style")
    leaflet_js = load_vendor_asset("leaflet.js").replace("</script", r"<\/script")
    html = HTML_TEMPLATE.replace("__LEAFLET_CSS__", leaflet_css)
    html = html.replace("__LEAFLET_JS__", leaflet_js)
    html = html.replace("__MAP_DATA__", embedded)
    out_p = OUT_DIR / "taiwan_science_parks_map.html"
    out_p.write_text(html, encoding="utf-8")
    print(f"OK map prototype: {out_p} ({out_p.stat().st_size} bytes)")
    # 容器內 ROOT_COPY.parent 為 /（唯讀），僅於宿主可寫目錄複製根目錄副本
    for label, dst in (("root copy", ROOT_COPY), ("v2 root copy", ROOT_COPY_V2)):
        if dst.parent != Path("/") and os.access(dst.parent, os.W_OK):
            shutil.copy2(out_p, dst)
            print(f"OK {label}: {dst} ({dst.stat().st_size} bytes)")
        else:
            print(f"SKIP {label}: {dst.parent} 不可寫（容器模式）")
    print(f"OK park_anchors: {park_anchors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
