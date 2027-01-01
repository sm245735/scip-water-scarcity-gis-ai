"""Build the self-contained Taiwan command center snapshot."""
import json
import math
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from . import db_bridge
else:
    import db_bridge

try:
    if __package__:
        from . import build_map_prototype as prototype
    else:
        import build_map_prototype as prototype
except Exception:
    # The map's optional GIS dependencies may be absent offline.
    prototype = None

STATION_FIELDS = ("stno", "stname", "station_class", "height", "distance_km",
                  "opened_year", "city", "pair_role", "watershed_relation")
WATERSHED_FIELDS = "name official_names area_km2 unit note source_system source_dataset build_date source_url"

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

try:
    from src.automation.fetch_news_bulletins import is_long_term_infra_pr
except ImportError:
    def is_long_term_infra_pr(title, content=""):
        text = f"{title} {content}"
        return bool(re.search("珍珠串|完工|動土|韌性網|防減災系統|揭牌|典禮|參訪|評鑑|招商|擴廠|開工|基礎建設|管線工程|計畫打造", text)
                    and not re.search("限水|減壓|枯旱|旱災|休耕|警戒|水情燈號|暴雨|豪雨|颱風|偏乾|梅雨|降雨機率|缺水危機", text))


GIS = ROOT / "data/gis_phase0"
OUTPUT = ROOT / "data/dashboard/command_center_3d.html"
RESERVOIR_PROFILES = {
    23: {
        "type_badge": "離槽式水庫（越域引水）",
        "water_source": "頭前溪支流上坪溪（經上坪攔河堰引水隧道引入）",
        "dam_type": "中央心層分區滾壓土石壩（壩高 61 m）",
        "operation": "與寶山水庫聯通運用，肩負竹科高耗水半導體核心供水",
        "hydro_trait": "直接集水面積僅 2.84 km²，須仰賴上坪攔河堰（229.95 km²）越域引水蓄存；庫容精巧但產業需水剛性高，枯水期降幅顯著快於大型在槽水庫。",
    },
    22: {
        "type_badge": "離槽式水庫（共用上坪堰）",
        "water_source": "頭前溪上坪溪（與寶二共用上坪攔河堰引水）",
        "dam_type": "土石壩（壩高 34.5 m）",
        "operation": "與寶山第二水庫聯合調度，供應新竹民生與竹科用水",
        "hydro_trait": "直接集水面積僅 3.03 km²（區內無氣象測站），且有效容量為八庫最小（約 501 萬 m³），主要依賴上坪堰引水補充並與寶二互為調度。",
    },
    49: {
        "type_badge": "離槽式水庫（無閘門溢洪）",
        "water_source": "中港溪支流南庄溪（經田美攔河堰導水路引水）",
        "dam_type": "土石壩＋無水門自由溢洪道",
        "operation": "苗栗地區主供應，並跨區備援支援竹科用水",
        "hydro_trait": "直接集水區僅 4.73 km²，主要水源來自田美攔河堰（143.41 km²）越域引水，屬竹科乾旱期間的關鍵跨區備援水庫。",
    },
    106: {
        "type_badge": "離槽兼在槽（跨流域＋鋸齒堰）",
        "water_source": "景山溪（52.78 km²）＋大安溪士林攔河堰越域引水（450.04 km²）",
        "dam_type": "土石壩＋全臺唯一大型鋸齒堰自由溢洪道",
        "operation": "士林水力發電尾水入庫，主供大臺中民生與中科",
        "hydro_trait": "兼具大安溪越域引水與發電尾水調節功能，為中部科學園區最核心的公共給水水庫。",
    },
    30: {
        "type_badge": "在槽式高山薄拱壩",
        "water_source": "大甲溪上游高山流域（600.02 km²）",
        "dam_type": "混凝土雙曲線薄拱壩（壩高 180 m，全臺最高）",
        "operation": "大甲溪多目標水力發電串聯最上游樞紐，下游銜接石岡壩支援中科",
        "hydro_trait": "直接集水區為八庫最大，水情受高山地形降雨與台電發電放水調度雙重影響。",
    },
    39: {
        "type_badge": "在槽式巨型土石壩（全臺最大）",
        "water_source": "曾文溪上游流域（484.57 km²）",
        "dam_type": "土石壩（壩高 133 m，有效容量約 4.87 億 m³ 全臺第一）",
        "operation": "與烏山頭水庫串聯運用，兼顧嘉南農業灌溉與南科供水",
        "hydro_trait": "庫容龐大具跨季蓄豐濟枯能力，但南部豐枯季降雨懸殊，連年少颱時仍具高度枯旱風險。",
    },
    56: {
        "type_badge": "串聯離槽式水庫（珊瑚潭）",
        "water_source": "直接集水區（77.61 km²）＋曾文水庫放水經東口攔河堰引入",
        "dam_type": "半水力沖填土石壩（嘉南大圳核心）",
        "operation": "與曾文水庫串聯聯合運用，穩定嘉南灌溉與南科工業用水",
        "hydro_trait": "雖自有集水區有限，但因承接曾文水庫發電尾水，實際蓄水高度連動曾文上游水情。",
    },
    12: {
        "type_badge": "在槽＋越域引水聯合型",
        "water_source": "後堀溪（108.52 km²）＋高屏溪旗山溪甲仙攔河堰越域引水（404.68 km²）",
        "dam_type": "中央不透水心層分區土石壩",
        "operation": "與高屏堰聯通，雙向支援臺南（南科）與大高雄民生工業",
        "hydro_trait": "高度仰賴甲仙攔河堰豐水期越域引水，為南部科學園區雙核心水源之一。",
    },
}

DROUGHT = {
    12: (7.89, "2021-05-30"), 22: (6.66, "2021-05-25"),
    23: (2.61, "2021-05-30"), 30: (1.10, "2021-05-24"),
    39: (3.59, "2021-05-30"), 49: (2.08, "2021-05-24"),
    56: (34.33, "2021-05-27"), 106: (0.98, "2021-05-29"),
}
QUERIES = {
    "latest": """
        SELECT DISTINCT ON (reservoir_id) reservoir_id, obs_date,
               storage_rate_pct AS storage_rate, effective_storage,
               (to_jsonb(w)->>'effective_capacity')::float8 AS effective_capacity
        FROM automation.wra_reservoir_official_backfill w
        WHERE storage_rate_pct BETWEEN 0 AND 100
        ORDER BY reservoir_id, obs_date DESC, fetched_at DESC""",
    "minimum": """
        SELECT DISTINCT ON (reservoir_id) reservoir_id,
               storage_rate AS min_2021_rate, data_date AS min_2021_date
        FROM public.reservoir_daily
        WHERE data_date BETWEEN '2021-04-01' AND '2021-06-30'
          AND storage_rate BETWEEN 0.01 AND 100
        ORDER BY reservoir_id, storage_rate, data_date""",
    "risk": """
        SELECT DISTINCT ON (park_id) park_id, likelihood_level, impact_level,
               risk_score, alert_light AS risk_light,
               prob_scarcity_pct / 100.0 AS prob_lt30, score_date + horizon AS target_date
        FROM risk.matrix_5x5_daily WHERE horizon = 14
        ORDER BY park_id, score_date DESC, computed_at DESC""",
    "usage": """
        SELECT DISTINCT ON (park_id) park_id, period_month, sum(usage_cmd) AS usage_cmd,
               sum(reclaimed_cmd) AS reclaimed_cmd,
               100.0 * sum(reclaimed_cmd) / nullif(sum(usage_cmd), 0) AS reclaimed_pct,
               min(source_url) AS source_url
        FROM automation.nstc_park_water_usage WHERE usage_cmd IS NOT NULL
        GROUP BY park_id, period_month ORDER BY park_id, period_month DESC""",
}


def query_rows(sql):
    try:
        rows = db_bridge.query_json(f"SELECT json_agg(t) FROM ({sql}) t", timeout=6)
        json.dumps(rows, allow_nan=False)
        return {row.get("park_id", row.get("reservoir_id")): row for row in rows or []}
    except Exception:
        # Each source can be absent independently on offline installations.
        return {}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def rounded(coords):
    if isinstance(coords, list):
        return [rounded(c) for c in coords]
    return round(coords, 4)


def compact_ring(coords):
    points = []
    for pt in rounded(coords):
        if not points or pt != points[-1]:
            points.append(pt)
    if points and points[0] != points[-1]:
        points.append(points[0])
    if len(points) < 4 or len(set(map(tuple, points))) != len(points) - 1:
        return []
    # Integer grid avoids cancellation for tiny triangles after rounding.
    grid = [(round(x * 10000), round(y * 10000)) for x, y in points]
    if not sum(x * v - y * u for (x, y), (u, v) in zip(grid, grid[1:])):
        return []
    return points


def compact_polygons(collection, fields):
    features = []
    for feature in collection["features"]:
        geom = feature["geometry"]
        single = geom["type"] == "Polygon"
        coords = geom["coordinates"]
        polygons = []
        for poly in ([coords] if single else coords):
            rings = [compact_ring(r) for r in poly]
            if rings and rings[0]:
                polygons.append([r for r in rings if r])
        if polygons:
            features.append(dict(type="Feature",
                                 properties={k: feature["properties"].get(k) for k in fields.split()},
                                 geometry=dict(type=geom["type"], coordinates=polygons[0] if single else polygons)))
    return dict(type="FeatureCollection", features=features)


def cwa_stations():
    fields = "stno stname height city station_class serves_reservoirs".split()
    stations = []
    for feature in read_json(GIS / "selected_cwa_stations.geojson")["features"]:
        lon, lat = rounded(feature["geometry"]["coordinates"])
        stations.append(dict(lon=lon, lat=lat, **{k: feature["properties"].get(k) for k in fields}))
    return stations


def anchor(geometry):
    # Use the centroid of the largest exterior ring for multi-site parks.
    def centroid(poly):
        ring = poly[0]
        area = sx = sy = 0
        for (x, y), (u, v) in zip(ring, ring[1:]):
            cross = x*v - u*y
            area += cross
            sx += (x+u)*cross
            sy += (y+v)*cross
        return abs(area), sx/(3*area), sy/(3*area)

    _, lon, lat = max(centroid(p) for p in geometry["coordinates"])
    return round(lon, 5), round(lat, 5)


def clean_json(value):
    if isinstance(value, dict):
        return {str(k): clean_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def optional_section(name):
    if prototype is None:
        return {}
    try:
        result = getattr(prototype, name)()
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}


def slim_v3(value):
    if isinstance(value, dict):
        return {k: slim_v3(v) for k, v in value.items()
                if k not in ("rows", "recent_actual_30d")}
    if isinstance(value, list):
        return [slim_v3(v) for v in value]
    return value


def v3_summary():
    bundle = slim_v3(optional_section("load_v3_bundle"))
    # The map loader omits the experiment settings from the summary.
    if bundle and "meta" not in bundle:
        try:
            meta = read_json(ROOT / "data/research/v3_20261227/v3_summary.json")["meta"]
            bundle["meta"] = {k: v for k, v in meta.items() if k not in ("project_root", "env")}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return bundle


def load_v4():
    try:
        return read_json(ROOT / "data/research/v4_ensemble_20261231/v4_ensemble_summary.json")
    except (OSError, ValueError):
        return {}


def load_v5():
    try:
        summary = read_json(ROOT / "data/research/v5_watershed_only_20270101/v5_watershed_summary.json")
        return summary if isinstance(summary, dict) else {}
    except (OSError, ValueError):
        return {}


def forecasts():
    sql = """
        SELECT json_agg(t) FROM (
            SELECT id, park_id, source_name, published_at, published_date, title, content, url
            FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY park_id ORDER BY published_at DESC NULLS LAST, published_date DESC, id DESC
                ) AS rn
                FROM automation.news_bulletins
                WHERE source_type = 'cwa_forecast_7d' AND park_id IN ('hsinchu','central','southern')
            ) ranked WHERE rn <= 2 ORDER BY park_id, rn
        ) t
    """
    try:
        rows = db_bridge.query_json(sql, timeout=6)
    except Exception:
        return {}
    grouped = {}
    for row in rows or []:
        grouped.setdefault(row["park_id"], []).append(row)
    return grouped


def drawer_sections():
    audit = optional_section("load_m2_audit_meta")
    if prototype is None:
        try:
            report = read_json(ROOT / "data/automation/scoring_m2/kappa_report_30.json")
            audit = {"kappa_report": {key: report.get(key) for key in (
                "n_compared", "exact_agreement_rate", "kappa_unweighted")}}
        except (OSError, ValueError):
            pass
    matrix = optional_section("query_matrix_5x5")
    bulletins = optional_section("query_recent_bulletins")
    latest = matrix.get("latest_by_park") or {}
    history = matrix.get("history_by_park") or {}
    for rows in [latest.values(), *history.values()]:
        for row in rows:
            if is_long_term_infra_pr(row.get("evidence_quote") or ""):
                row.update(evidence_quote=None, source_url=None)
    outlook = bulletins.get("national_outlook")
    usage = optional_section("query_park_water_usage").copy()
    if "total_cmd" in usage:
        usage.setdefault("grand_total", usage["total_cmd"])
    return {
        "model_registry_by_park": optional_section("query_model_registry"),
        "matrix_5x5_latest": latest,
        "matrix_5x5_history": history,
        "v4_ensemble": load_v4(),
        "v5_watershed": load_v5(),
        "cwa_forecast_7d_by_park": forecasts(),
        "bulletins_by_park": {
            k: [r for r in rows if not is_long_term_infra_pr(r.get("title") or "", r.get("content") or "")]
            for k, rows in bulletins.items() if k != "national_outlook"
        },
        "national_outlook": outlook[:5] if isinstance(outlook, list) else [],
        "m2_audit_meta": audit,
        "v3_bundle": v3_summary(),
        "park_water_usage": usage,
    }


def watershed_lookup(features):
    """Use original rings, before rounding coordinates for the browser."""
    try:
        from shapely.geometry import Point, shape
        from shapely.affinity import scale
    except ImportError:
        return lambda station, ids: None

    polygons = {str(f["properties"]["reservoir_id"]): shape(f["geometry"])
                for f in features if f["properties"].get("official_names")}

    def relation(station, ids):
        lon, lat = station.get("lon"), station.get("lat")
        if lon is None or lat is None:
            return None
        point = Point(lon, lat)
        distances = []
        for rid in ids:
            polygon = polygons.get(str(rid))
            if polygon is None or polygon.is_empty:
                continue
            if polygon.contains(point):
                return "集水區內"
            local = scale(polygon, xfact=math.cos(math.radians(lat)), origin=point)
            distances.append(local.distance(point) * 111.32)
        return f"外圍鄰近（約 {min(distances):.1f} km）" if distances else None

    return relation


def payload():
    db = {name: query_rows(sql) for name, sql in QUERIES.items()}
    counties = read_json(GIS / "taiwan_counties.geojson")
    for feature in counties["features"]:
        geom = feature["geometry"]
        geom["coordinates"] = rounded(geom["coordinates"])
    sites = read_json(GIS / "science_parks.geojson")
    anchors = {f["properties"]["park_id"]: anchor(f["geometry"]) for f in sites["features"]}
    basins = GIS / "reservoir_watersheds.geojson"
    if not basins.exists():
        basins = GIS / "key_reservoir_polygons.geojson"
    collection = read_json(basins)
    relation = watershed_lookup(collection["features"])
    watersheds = compact_polygons(collection, "reservoir_id park_id " + WATERSHED_FIELDS)
    metadata = {str(p["reservoir_id"]): {k: p[k] for k in WATERSHED_FIELDS.split()}
                for p in (f["properties"] for f in watersheds["features"])}
    parks, reservoirs, edges = [], [], []
    stations = {}
    for park in read_json(ROOT / "config/parks_config.json")["parks"]:
        pid = park["park_id"]
        lon, lat = anchors[pid]
        info = dict(park_id=pid, name={"hsinchu": "竹科", "central": "中科", "southern": "南科"}[pid],
                    lon=lon, lat=lat)
        for source, keys in [
            ("risk", "likelihood_level impact_level risk_score risk_light prob_lt30 target_date"),
            ("usage", "usage_cmd reclaimed_cmd reclaimed_pct period_month source_url"),
        ]:
            info.update({k: db[source].get(pid, {}).get(k) for k in keys.split()})
        parks.append(info)
        for r in park["reservoirs"]:
            rid = r["reservoir_id"]
            stations[str(rid)] = [
                {**{key: station.get(key) for key in STATION_FIELDS},
                 "watershed_relation": relation(station, [rid])}
                for station in r.get("paired_cwa_stations", [])
            ]
            low, date = DROUGHT[rid]
            edge = dict(park_id=pid, reservoir_id=rid, name=r["name"], role=r["role"])
            edges.append(edge)
            item = dict(edge, profile=RESERVOIR_PROFILES.get(rid),
                        lon=r["lon"], lat=r["lat"], obs_date=r["latest_date"],
                        storage_rate=r["latest_storage_pct"], effective_storage=r["latest_effective_storage"],
                        effective_capacity=r["latest_effective_capacity"], min_2021_rate=low, min_2021_date=date)
            for source in ("latest", "minimum"):
                item.update({k: v for k, v in db[source].get(rid, {}).items() if v is not None})
            reservoirs.append(item)
    observations = cwa_stations()
    ids = {r["name"]: r["reservoir_id"] for r in reservoirs}
    for station in observations:
        served = station.get("serves_reservoirs") or []
        station["watershed_relation"] = relation(station, [ids[n] for n in served if n in ids])
    live = all(DROUGHT.keys() <= db[k].keys() for k in ("latest", "minimum")) and all(
        anchors.keys() <= db[k].keys() for k in ("risk", "usage"))
    return dict(taiwan_counties=counties, reservoirs=reservoirs, parks=parks, supply_edges=edges,
                science_parks=compact_polygons(sites, "park_id name area_km2"),
                watersheds=watersheds, watershed_meta_by_reservoir=metadata,
                cwa_stations=observations,
                generated_at=datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
                data_mode="live_db" if live else "fallback",
                paired_stations_by_reservoir=stations, **drawer_sections())


HTML = r'''<!doctype html>
<html lang="zh-Hant"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>3D 臺灣水資源指揮中心</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg' viewBox='0 0 32 32'%3E%3Cpath fill='%235be5ee' d='M16 1Q-6 30 16 31Q38 30 16 1'/%3E%3C/svg%3E">
<style>
:root{
  --ink:#eafaff; --dim:#9dc7d8; --cyan:#38bdf8; --teal:#5eead4;
  --glass:rgba(8,22,40,.80); --edge:rgba(56,189,248,.28);
  --shadow:0 14px 38px rgba(0,0,0,.45);
}
*{box-sizing:border-box}
html,body{height:100%;height:100dvh;overflow:hidden}
body{
  margin:0;overflow:hidden;color:var(--ink);overflow:hidden;
  font:14px/1.6 "Microsoft JhengHei","PingFang TC","Noto Sans TC",system-ui,-apple-system,sans-serif;
  background:
    radial-gradient(ellipse 68% 52% at 50% 38%, rgba(23,84,124,.80) 0%, rgba(11,34,56,.92) 45%, rgba(5,14,28,.99) 100%),
    linear-gradient(180deg,#050e1c 0%,#0b2238 100%);
}
canvas{display:block}
.card{
  position:fixed;z-index:4;background:var(--glass);
  backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);
  border:1px solid var(--edge);border-radius:14px;box-shadow:var(--shadow);
}
button,select{font:inherit;color:inherit;background:rgba(11,34,56,.85);
  border:1px solid rgba(56,189,248,.35);border-radius:9px;padding:5px 9px;cursor:pointer;
  transition:background .15s,color .15s,border-color .15s}
button:hover{border-color:var(--teal);background:rgba(21,66,92,.9)}
button[aria-pressed=true]{background:linear-gradient(180deg,#5eead4,#22b8cf);color:#04202b;border-color:#7df0e2;font-weight:700}
select{max-width:100%}

/* ---------- HUD ---------- */
#hud{z-index:5;top:14px;left:14px;width:332px;max-width:calc(100vw - 28px);padding:12px 13px 11px}
@media(min-width:769px){#hud{max-height:calc(100vh - 28px);overflow-y:auto;scrollbar-width:thin}}
#hud.collapsed{padding-bottom:9px}
.hud-row{display:flex;align-items:flex-start;gap:8px}
.hud-title{flex:1;min-width:0}
#hud h1{margin:0;font-size:16.5px;letter-spacing:.4px;
  background:linear-gradient(92deg,#eafaff,#7dd3fc);-webkit-background-clip:text;background-clip:text;color:transparent}
.hud-sub{display:flex;align-items:center;gap:6px;margin-top:5px;flex-wrap:wrap}
.chip{font-size:11.5px;color:#bfe9f7;background:rgba(56,189,248,.12);
  border:1px solid rgba(56,189,248,.3);border-radius:999px;padding:1px 9px}
.mini{font-size:11.5px;padding:3px 8px;border-radius:999px}
.lbl{font-size:10.5px;letter-spacing:2px;color:#7fb2c8;margin:10px 0 4px}
.row{display:flex;flex-wrap:wrap;gap:5px}
.row button{font-size:12px;padding:5px 8px}
#hud-history-slot:empty{display:none}
#hud.collapsed #hud-history-slot,#hud.collapsed .hud-sub{display:none}
#hud.collapsed .hud-body,#hud.collapsed .info{display:none}
.info{margin-top:9px;font-size:12px;line-height:1.65;color:#cfeaf5;
  background:rgba(4,18,32,.72);border:1px solid rgba(56,189,248,.2);border-radius:10px;padding:8px 10px}
.info b{color:#7ee3f5}
.info .key{margin-top:6px;padding-top:6px;border-top:1px dashed rgba(56,189,248,.25)}
.summary{margin-top:10px;padding:8px 9px;border-radius:10px;
  background:rgba(4,18,32,.62);border:1px solid rgba(56,189,248,.2)}
.sum-head{display:flex;justify-content:space-between;align-items:baseline;font-size:11.5px;color:#a8d4e4}
.sum-head b{font-size:17px;letter-spacing:.5px}
.sum-parks{display:flex;gap:7px;flex-wrap:wrap;margin-top:6px}
.sum-park{display:inline-flex;align-items:center;gap:4px;font-size:11.5px;color:#dff4fb;
  border:1px solid var(--c);border-radius:999px;padding:1px 8px;background:rgba(255,255,255,.03)}
.sum-park i{width:8px;height:8px;border-radius:50%;background:var(--c);
  box-shadow:0 0 8px var(--c);display:inline-block}

/* ---------- detail card ---------- */
#detail-card{z-index:5;right:14px;top:62px;bottom:auto;width:340px;padding:11px 12px 12px;display:flex;flex-direction:column;
  max-height:calc(100vh - 76px);box-sizing:border-box}
@media(min-width:769px){#detail-card.wide{width:480px}}
#detail-card.collapsed #tabs,#detail-card.collapsed #widen{display:none}
#tabs{display:flex;gap:2px;margin-top:9px;background:#051627;border-radius:9px;padding:3px}
#tabs button{flex:auto;padding:6px 2px;font-size:12px;white-space:nowrap;border:0;background:none;color:#96bbd0}
#tabs [aria-selected=true]{color:#cfffff;background:#16445b;box-shadow:inset 0 -2px #5eead4}
#detail{min-height:0;max-height:calc(100vh - 205px);overflow-y:auto;overscroll-behavior:contain;scrollbar-width:thin;
  scrollbar-color:#32647d transparent;overflow-wrap:anywhere;font-variant-numeric:tabular-nums;padding-right:4px}
#detail h3{font-size:13px;color:#a5f3fc;border-top:1px solid var(--edge);margin:12px 0 6px;padding-top:9px}
#detail a{color:#89dcff;text-underline-offset:3px}
#detail article{padding:7px 0;border-bottom:1px solid #ffffff19}
#detail .reservoir-profile{white-space:normal;overflow-wrap:anywhere;line-height:1.6}
#detail .reservoir-profile p{margin:6px 0 0}
#detail .reservoir-profile strong{display:block;color:#a5f3fc}
#detail small{display:block;color:#9fc2d6;font-size:11px}
#detail .station-link{display:block;width:100%;text-align:left;margin:7px 0;padding:10px;background:#0f2537;
  border:1px solid #32647d;border-radius:9px;white-space:normal;line-height:1.7;color:#e6f7ff;cursor:pointer}
#detail .station-link:is(:hover,:focus-visible){border-color:#5eead4}
#detail .station-link b,#detail .gain{color:#5eead4}
#detail .weather{font-size:14px;line-height:1.7;background:#0b1623;padding:10px;border-radius:9px}
#detail .weather small,#detail .station-link small{font-size:12.5px}
#detail .weather footer{border-top:1px solid var(--edge);margin-top:10px;padding:8px;background:#061c2b}
#detail .weather footer .kv{font-size:13px}
#detail .weather .kv{flex-wrap:wrap;gap:2px 8px;padding:6px 0}
#detail .weather .kv :is(span,b){white-space:normal;max-width:100%}
#detail .weather .kv b{margin-left:auto}
#detail .weather-date{background:#0f2537;color:#a5f3fc;padding:7px;margin:8px 0}
#detail .ablation :is(td,th):first-child{width:18%}
#detail table{width:100%;font-size:11px;border-collapse:collapse;text-align:right;table-layout:fixed}
#detail th,#detail td{padding:4px 2px;border-bottom:1px solid #ffffff12}
#detail th{color:#91c5da;background:#103047}
#detail :is(td,th):first-child{text-align:left;width:31%}
#detail .badge{display:inline-block;border-radius:5px;padding:1px 5px;font-size:11px;background:#19465d;color:white}
.matrix{display:grid;grid-template-columns:24px repeat(5,1fr);gap:4px;text-align:center;color:#9fc2d6;font-size:11px;padding:4px}
.matrix b{border-radius:4px;line-height:22px}
.matrix .current{outline:2px solid white;box-shadow:0 0 10px white}
#detail-card.collapsed .dc-body{display:none}
.dc-head{display:flex;gap:6px;align-items:center}
.dc-head select{flex:1;min-width:0;font-size:12.5px}
.dc-body{margin-top:9px;font-size:12.5px;line-height:1.6}
.dc-row{display:flex;align-items:center;justify-content:space-between;gap:8px}
.dc-name{font-size:15px;font-weight:700;letter-spacing:.5px}
.pill,.park-badge,.matrix b,#detail .badge{color:#ffffff;text-shadow:0 1px 2px rgba(0,0,0,0.45)}
.pill.yellow,.park-badge.yellow{color:#0b1623;text-shadow:none}
.pill{font-size:11.5px;border-radius:999px;padding:1px 9px;font-weight:700;
  background:var(--c);box-shadow:0 0 14px color-mix(in srgb,var(--c) 55%,transparent)}
.tag{display:inline-block;margin:7px 0 8px;font-size:11px;border-radius:6px;padding:2px 8px;letter-spacing:.5px}
.tag.live{background:rgba(56,189,248,.16);color:#8fe0ff;border:1px solid rgba(56,189,248,.4)}
.tag.sim{background:rgba(251,146,60,.16);color:#fdba74;border:1px solid rgba(251,146,60,.45)}
.kv{display:flex;justify-content:space-between;gap:8px;align-items:center;padding:3px 0;border-bottom:1px dashed rgba(120,190,215,.16)}
.kv span{color:#8fbfd2;white-space:nowrap}
.kv b{font-weight:600;text-align:right;color:#e6f7ff;white-space:nowrap;flex-shrink:0}
.hero{font-size:38px;line-height:1.05;font-weight:800;letter-spacing:-1px;margin:4px 0 2px}
.hero small{font-size:17px;font-weight:600;margin-left:2px;opacity:.8}
.bar{position:relative;height:10px;border-radius:999px;background:rgba(255,255,255,.08);
  overflow:visible;margin:8px 0 4px;border:1px solid rgba(120,190,215,.22)}
.bar i{position:absolute;left:0;top:0;bottom:0;border-radius:999px;box-shadow:0 0 12px currentColor}
.bar .mark{position:absolute;top:-5px;width:2px;height:20px;background:#facc15;box-shadow:0 0 8px #facc15}
.barlab{display:flex;justify-content:space-between;font-size:10.5px;color:#9dc7d8}
.dc-sub{margin:9px 0 5px;font-size:11px;letter-spacing:1px;color:#7fb2c8}
.chips{display:flex;flex-wrap:wrap;gap:5px}
.chips button{font-size:11.5px;padding:3px 8px;border-radius:999px}
.note{font-size:11px;color:#8fbfd2;margin-top:8px;line-height:1.55}

/* ---------- offline tooltip (Tippy-style, zero CDN) ---------- */
.mini-tip{display:inline-flex;align-items:center;justify-content:center;
  width:16px;height:16px;padding:0;margin-left:5px;vertical-align:-2px;
  font-size:10px;line-height:1;border-radius:50%;
  color:#8fe0ff;background:rgba(56,189,248,.12);
  border:1px solid rgba(56,189,248,.55);cursor:help;
  transition:background .15s,color .15s,border-color .15s}
.mini-tip:hover,.mini-tip:focus-visible{background:rgba(94,234,212,.22);
  border-color:var(--teal);color:#d9fff6}
#cc3d-tippy{position:fixed;z-index:30;max-width:240px;padding:7px 10px;
  border-radius:7px;font-size:12px;line-height:1.45;
  background:rgba(4,16,30,0.96);color:#e6fbff;
  border:1px solid rgba(94,234,212,0.45);
  box-shadow:0 8px 24px rgba(0,0,0,0.45);
  pointer-events:none;opacity:0;transition:opacity .15s;
  white-space:normal;word-break:break-word}
#cc3d-tippy.show{opacity:1}

/* ---------- legend ---------- */
#legend{left:14px;bottom:14px;padding:9px 11px;font-size:11.5px;width:max-content;max-width:calc(100vw - 520px)}
.lg-row,.lg-scale,.lg-i{flex-wrap:nowrap;white-space:nowrap}
.lg-row{display:flex;align-items:center;gap:7px;margin:2px 0}
.lg-t{color:#8fbfd2;white-space:nowrap;letter-spacing:.5px}
.lg-scale{display:flex;align-items:center;gap:7px}
.lg-i{display:inline-flex;align-items:center;gap:3px;color:#cfe9f4}
.lg-i b{width:9px;height:9px;border-radius:2px;background:var(--c);display:inline-block;
  box-shadow:0 0 7px var(--c)}

/* ---------- 3D labels ---------- */
#labels{position:fixed;inset:0;z-index:3;pointer-events:none;overflow:hidden}
.station-lbl{position:absolute;transform:translate(-50%,-50%);white-space:nowrap;visibility:hidden;
  font-size:10.5px;line-height:1.25;letter-spacing:.2px;color:#eafaff;
  padding:1px 6px;border-radius:999px;background:rgba(4,18,30,.86);
  border:1px solid rgba(52,211,153,.72);box-shadow:0 2px 8px rgba(0,0,0,.48);
  pointer-events:auto;cursor:pointer;z-index:2}
.station-lbl.rain{border-color:rgba(125,211,252,.78);color:#dff4ff}
@media (max-width:768px){.station-lbl{font-size:9.5px;padding:1px 5px}}
.site-label{position:absolute;transform:translate(-50%,-50%);white-space:nowrap;
  font-size:11.5px;letter-spacing:.3px;color:#eafaff;padding:1px 8px;border-radius:999px;
  background:rgba(4,17,31,.78);border:1px solid rgba(56,189,248,.45);
  box-shadow:0 2px 10px rgba(0,0,0,.5)}
.res-lbl,.park-badge{pointer-events:auto;cursor:pointer;transition:filter .15s,box-shadow .15s}
.res-lbl:hover,.park-badge:hover{filter:brightness(1.18)}
#detail .ml{overflow-x:auto}
#detail .ml table{table-layout:auto;white-space:normal;overflow-wrap:anywhere}
#detail .ml :is(td,th):first-child{width:auto}
#detail .park-card{width:100%;margin:3px 0;display:flex;justify-content:space-between;align-items:center}
#detail summary{cursor:pointer;color:#a5f3fc;margin-top:12px}
.site-label b{font-weight:700}
.park-badge{position:absolute;transform:translate(-50%,-50%);white-space:nowrap;
  font-size:11.5px;font-weight:700;padding:2px 9px;border-radius:999px;
  background:var(--c);box-shadow:0 0 14px var(--c),0 3px 10px rgba(0,0,0,.5)}
#toast{position:fixed;left:50%;bottom:74px;transform:translateX(-50%);z-index:9;
  font-size:12.5px;padding:7px 16px;border-radius:999px;opacity:0;transition:opacity .25s;
  background:rgba(6,24,42,.92);border:1px solid rgba(94,234,212,.5);color:#d9fff6}
#fx-pop{background:linear-gradient(145deg,#102e46,#061626);padding:10px;border-radius:12px;accent-color:#56ddee}
#fx-pop label{display:flex;align-items:center;justify-content:space-between;min-height:28px}
.mini[aria-pressed=true],.hud-sub .mini[aria-expanded=true]{background:#155e75;color:white;border-color:#67e8f9}
#detail .ml article,#detail .weather{background:#082334;border:1px solid #215064;border-radius:12px;padding:9px;margin:8px 0}
#detail .weather .badge{border-radius:999px;padding:3px 9px;font-size:13px}
#detail .ml article h3,#detail .overview h3{border:0;padding:0;margin:4px 0}
#detail .ml .watershed{border-left:3px solid #5eead4;background:#093131}
#detail .overview{line-height:1.3}
#detail .overview :is(td,th){padding:1px 2px;white-space:nowrap;font-size:12px}
#detail .overview article{padding:5px 8px;margin:5px 0}
@media(min-width:769px){
  #detail-card:not(.wide):has(.ml.overview){width:400px}
  #detail .overview .horizons{float:right}
  #detail .overview table{clear:both}
  #detail .overview :is(td,th){padding-block:0;line-height:1.25}
}
#detail .votes tr:nth-last-child(-n+2){color:#99f6e4;background:#104056;font-weight:700}
.ml strong{font-size:28px;color:#67e8f9}
.sum-head b{font-size:23px;white-space:nowrap}
.sum-park{cursor:pointer;color:white;background:#103046}
.lil-gui.root{display:none!important}
#history-bar{position:fixed;top:12px;right:14px;z-index:6;display:flex;align-items:center;gap:6px;
  padding:6px 10px;border-radius:10px;background:rgba(8,22,40,0.84);border:1px solid rgba(56,189,248,0.32);
  backdrop-filter:blur(10px);font-size:12px;white-space:nowrap;width:480px;max-width:calc(100vw - 634px)}
#history-bar.active{border-color:#5eead4;box-shadow:0 0 14px rgba(94,234,212,.28)}
#history-preset{flex:1;min-width:0;max-width:none}
.date-wrap{position:relative;display:inline-flex;align-items:center;justify-content:center;min-width:112px;height:30px;padding:0 10px;
  background:#0b2238;border:1px solid #35617a;border-radius:6px;cursor:pointer;flex:0 0 auto;margin-left:auto;transition:border-color .15s,box-shadow .15s}
.date-wrap:hover,.date-wrap:focus-within{border-color:#5eead4}
.date-wrap.has-date{border-color:#5eead4}
.date-face{font-size:12px;color:#bfe9f7;white-space:nowrap;pointer-events:none;font-variant-numeric:tabular-nums}
.date-wrap.has-date .date-face{color:#99f6e4;font-weight:700}
#history-date{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer;border:0;margin:0;padding:0;
  -webkit-appearance:none;appearance:none;color-scheme:dark;font-size:16px}
#history-date::-webkit-calendar-picker-indicator{position:absolute;inset:0;width:100%;height:100%;margin:0;padding:0;cursor:pointer;opacity:0}
.hb-title,.verification strong{color:#a5f3fc;font-weight:700}
.verification article{margin-top:8px;padding:8px;background:#102b42;border-radius:8px}
.comparison{display:grid;grid-template-columns:repeat(3,1fr);gap:4px;margin:6px 0;text-align:center;font-size:11px}
.comparison b{display:block;font-size:17px;color:#fff}
@media(max-width:1100px){.hb-title{display:none}}
#hud-history-slot #history-bar{position:static;top:auto;right:auto;display:flex;width:100%;max-width:none;
  margin:8px 0 3px;padding:7px 8px;flex-wrap:wrap;gap:6px;box-sizing:border-box;
  background:rgba(4,18,32,.68);border-radius:10px;backdrop-filter:none}
#hud-history-slot #history-bar .hb-title{display:inline;font-size:11.5px;width:100%;margin-bottom:1px}
#hud-history-slot #history-preset{flex:1 1 155px;min-width:0;max-width:none;font-size:12px}
#hud-history-slot .date-wrap{margin-left:0;max-width:100%}
@media (max-width:768px){
  body{font-size:13px}
  #hud{left:8px;right:8px;top:8px;width:auto;max-width:none;padding:9px 10px;
    max-height:calc(100% - 88px);overflow:auto}
  #hud h1{font-size:14.5px}
  #hud.collapsed{right:auto;padding:4px}
  #hud.collapsed .hud-title{display:none}
  #hud-toggle{padding:9px 13px;font-size:13px;white-space:nowrap}
  #detail-card{left:8px;right:8px;bottom:max(8px,env(safe-area-inset-bottom));top:auto;width:auto;max-height:52%;padding:9px 10px;overflow:hidden}
  #detail{flex:1 1 auto;min-height:0;max-height:none}
  body:has(#detail-card:not(.collapsed)) .station-lbl{display:none}
  #toast{top:56px;bottom:auto}
  #detail .weather{margin:0;padding:5px 8px}
  #detail .weather h3{display:inline-block;margin:0 0 4px 6px;padding:0;border:0}
  #detail .weather .badge{padding:1px 6px;font-size:12px}
  #detail .weather-date{padding:3px 6px;margin:4px 0}
  #detail .weather .kv{padding:2px 0}
  #widen{display:none}
  #legend{display:none}
  .lil-gui.root{display:none !important}
  .row button{font-size:11.5px;padding:4px 7px}
}
</style>
<script type="importmap">
{"imports":{
 "three": "/3d-libs/three/three.module.js",
 "three/addons/": "/3d-libs/three/jsm/",
 "cannon-es": "/3d-libs/cannon-es/cannon-es.js",
 "lil-gui": "/3d-libs/lil-gui/lil-gui.esm.min.js"
}}
</script></head><body>
<div id="history-bar">
  <span class="hb-title">📅 歷史驗證</span>
  <select id="history-preset" aria-label="選擇歷史標竿日">
    <option value="">即時狀況（最新）</option>
    <option value="2021-05-29">2021-05-29｜百年大旱谷底</option>
    <option value="2021-05-15">2021-05-15｜大旱高峰（14日驗證）</option>
    <option value="2021-04-15">2021-04-15｜大旱升溫預警</option>
    <option value="2021-06-07">2021-06-07｜梅雨解旱轉折</option>
    <option value="2023-05-30">2023-05-30｜南部枯旱紅燈</option>
    <option value="2024-02-29">2024-02-29｜三園區測試期對照</option>
  </select>
  <span class="date-wrap" id="history-date-wrap">
    <span class="date-face" id="history-date-face" aria-hidden="true">📅 選擇日期</span>
    <input type="date" id="history-date" min="2014-01-01" max="2026-12-30" aria-label="選擇歷史日期">
  </span>
</div>

<header id="hud" class="card">
  <div class="hud-row">
    <div class="hud-title">
      <h1>水情資訊概要</h1>
    </div>
    <button id="hud-toggle" class="mini" aria-expanded="true">🎛️ 收合</button>
  </div>
  <div id="hud-history-slot"></div>
  <div class="hud-sub">
    <span id="stamp" class="chip">載入中…</span>
    <button id="info-btn" class="mini" aria-expanded="false" aria-label="說明">ⓘ 說明</button>
    <button id="fx-btn" class="mini" aria-expanded="false">✨ 特效</button>
  </div>
  <div id="fx-pop" class="info" hidden>
    <label>自動旋轉<input type="checkbox" data-fx="autoRotate"></label>
    <label>旋轉速度<input type="range" data-fx="autoSpeed" min=".1" max="2" step=".05"></label>
    <label>供水連線<input type="checkbox" data-fx="arcs"></label>
    <label>輸送流速<input type="range" data-fx="flowSpeed" min=".1" max="3" step=".05"></label>
    <label>顯示標籤<input type="checkbox" data-fx="labels"></label>
    <label>地形高度<input type="range" data-fx="terrain" min=".4" max="1.8" step=".05"></label>
    <div class="lbl key">GIS 圖層疊加</div>
    <label>水庫集水區<input type="checkbox" data-fx="watersheds"></label>
    <label>科學園區範圍<input type="checkbox" data-fx="parkPolys"></label>
    <label><span id="fx-stations-lbl">氣象觀測站</span><input type="checkbox" data-fx="stations"></label>
  </div>
  <div id="info-pop" class="info" hidden>
    <b>說明：</b><br>
    <b>水柱</b>＝水庫的蓄水率，越高代表水越充足；顏色由藍→綠→黃→橘→紅代表愈來愈缺水。<br>
    <b>園區光柱與光環</b>＝本研究建構之 5×5 缺水風險矩陣，五級分色對齊經濟部水利署水情燈號（1–25 分，藍燈最安全、紅燈最危急）。<br>
    2021 百年大旱為 2021 年 5 月各水庫歷史最低蓄水率狀況。
    <div class="key">
      <b>圖例：</b>蓄水率 <span style="color:#60a5fa">≥70%</span> /
      <span style="color:#4ade80">50–70%</span> /
      <span style="color:#facc15">30–50%</span> /
      <span style="color:#fb923c">15–30%</span> /
      <span style="color:#f87171">&lt;15%</span><br><b>園區燈號</b> <span style="color:#60a5fa">藍 1–4</span> / <span style="color:#4ade80">綠 5–9</span> / <span style="color:#facc15">黃 10–14</span> / <span style="color:#fb923c">橘 15–19</span> / <span style="color:#f87171;white-space:nowrap">紅 20–25</span>
    </div>
  </div>
  <div class="hud-body">
    <div class="lbl">情境切換</div>
    <div class="row" id="modes"></div>
    <div class="lbl">觀測範圍</div>
    <div class="row" id="focus"></div>
    <div class="summary" id="summary"></div>
  </div>
</header>

<aside id="detail-card" class="card">
  <div class="dc-head">
    <select id="sites" aria-label="選擇觀測範圍"><option value="-1">全臺（三大科學園區總覽）</option></select>
    <button id="widen" class="mini">⤢ 加寬</button>
    <button id="detail-toggle" class="mini">收合</button>
  </div>
  <div role="tablist" id="tabs" aria-label="分析內容">
    <button role="tab" data-ctab="overview" aria-selected="true">概覽</button>
    <button role="tab" data-ctab="ml">ML 模型</button>
    <button role="tab" data-ctab="llm">新聞文本</button>
    <button role="tab" data-ctab="detail">水庫與測站</button>
  </div>
  <div class="dc-body" id="detail" aria-live="polite">正在載入地圖…</div>

</aside>

<div id="legend" class="card">
  <div class="lg-row"><span class="lg-t">水庫蓄水率</span>
    <span class="lg-scale">
      <span class="lg-i"><b style="--c:#2563eb"></b>≥70%</span>
      <span class="lg-i"><b style="--c:#16a34a"></b>50–70</span>
      <span class="lg-i"><b style="--c:#eab308"></b>30–50</span>
      <span class="lg-i"><b style="--c:#ea580c"></b>15–30</span>
      <span class="lg-i"><b style="--c:#dc2626"></b>&lt;15%</span>
    </span>
  </div>
  <div class="lg-row"><span class="lg-t">園區風險燈</span>
    <span class="lg-scale">
      <span class="lg-i"><b style="--c:#1d5b9b"></b>藍 1–4</span>
      <span class="lg-i"><b style="--c:#15803d"></b>綠 5–9</span>
      <span class="lg-i"><b style="--c:#eab308"></b>黃 10–14</span>
      <span class="lg-i"><b style="--c:#ea580c"></b>橘 15–19</span>
      <span class="lg-i"><b style="--c:#dc2626"></b>紅 20–25</span>
    </span>
  </div>
  <div class="lg-row"><span class="lg-t">GIS 圖層</span>
    <span class="lg-scale">
      <span class="lg-i"><b style="--c:#14b8a6"></b>水庫集水區</span>
      <span class="lg-i"><b style="--c:#ffb703"></b>科學園區</span>
      <span class="lg-i"><b style="--c:#34d399"></b>氣象站</span>
      <span class="lg-i"><b style="--c:#7dd3fc"></b>雨量站</span>
    </span>
  </div>
</div>

<div id="labels"></div>
<div id="toast"></div>
<div id="cc3d-tippy" role="tooltip" aria-hidden="true"></div>

<script id="cc3d-data" type="application/json">__DATA__</script>
<script type="module">
import * as T from "three";
import {OrbitControls} from "three/addons/controls/OrbitControls.js";
import * as C from "cannon-es";
import GUI from "lil-gui";

const el=id=>document.getElementById(id);
const data=JSON.parse(el("cc3d-data").textContent);
el("fx-stations-lbl").textContent="氣象觀測站 ("+data.cwa_stations.length+")";
const state=window.__CC3D_STATE__={focusedPark:null,mlHorizon:"d14",activeTab:"overview",
  historyDate:null,historyData:null,historyLoaded:false,selectedStation:null,visibleStationLabels:0,
  layers:{watersheds:true,parkPolys:true,stations:true},
  layerCounts:{watersheds:data.watersheds.features.length,parkPolys:data.science_parks.features.length,
    stations:data.cwa_stations.length},
  ready:false,data:data,mode:"realtime",paused:false,selected:-1,selectedTarget:{kind:"overview",name:"全臺"},
  frames:0,physicsTicks:0,reservoirCount:data.reservoirs.length,parkCount:data.parks.length,rates:[]
};

/* ---------------- constants ---------------- */
const ORIGIN={lon:120.95,lat:23.65},SX=3.1,SZ=3.3;
const point=(lon,lat,y=0)=>new T.Vector3((lon-ORIGIN.lon)*SX,y,(ORIGIN.lat-lat)*SZ);
const at=(r,y)=>point(r.lon,r.lat,y);
const clamp=T.MathUtils.clamp;
const fmt=(n,d=1)=>(n==null||Number.isNaN(Number(n)))?"—":Number(n).toLocaleString("zh-TW",{maximumFractionDigits:d});
const hex=c=>"#"+c.toString(16).padStart(6,"0");
const lerp=(a,b,t)=>a+(b-a)*t;

const STORAGE_LEVELS=[
  {min:70,color:0x2563eb,glow:0x38bdf8,label:"充足"},
  {min:50,color:0x16a34a,glow:0x4ade80,label:"正常"},
  {min:30,color:0xeab308,glow:0xfacc15,label:"偏低"},
  {min:15,color:0xea580c,glow:0xfb923c,label:"警戒"},
  {min:-1,color:0xdc2626,glow:0xf87171,label:"危急"}
];
const storageLevel=p=>STORAGE_LEVELS.find(l=>p>=l.min)||STORAGE_LEVELS[4];
const RISK_LIGHTS=[
  {max:4,color:0x1d5b9b,glow:0x38bdf8,label:"藍燈"},
  {max:9,color:0x15803d,glow:0x4ade80,label:"綠燈"},
  {max:14,color:0xeab308,glow:0xfacc15,label:"黃燈"},
  {max:19,color:0xea580c,glow:0xfb923c,label:"橘燈"},
  {max:25,color:0xdc2626,glow:0xf87171,label:"紅燈"}
];
for(const light of RISK_LIGHTS) light.text=light.color===0xeab308?"#0b1623":"#ffffff";
const riskLight=s=>s==null?{color:0x475569,glow:0x94a3b8,label:"無資料",text:"#ffffff"}:
  RISK_LIGHTS.find(l=>s<=l.max)||RISK_LIGHTS[4];
const SHORT={22:"寶山",23:"寶二",49:"永和山",106:"鯉魚潭",30:"德基",39:"曾文",56:"烏山頭",12:"南化"};
const OFFSETS={22:[32,-38],23:[58,22],49:[-65,34],106:[-48,0],30:[42,2],39:[46,-18],56:[-48,-2],12:[46,22]};
const ELEV={"南投縣":0.42,"臺中市":0.42,"花蓮縣":0.42,"新北市":0.42,"臺北市":0.40,"桃園市":0.40,
  "宜蘭縣":0.40,"苗栗縣":0.38,"新竹縣":0.38,"嘉義縣":0.38,"屏東縣":0.36,"彰化縣":0.32,
  "雲林縣":0.30,"嘉義市":0.30,"新竹市":0.30,"臺東縣":0.30,"高雄市":0.28,"臺南市":0.26,
  "基隆市":0.26,"澎湖縣":0.24,"金門縣":0.24,"連江縣":0.24};
const OUTLY={"金門縣":1,"連江縣":1};

const modes={
  realtime:{title:"📡 即時狀況",label:"即時狀況",delta:0},
  drought_2021:{title:"🔥 2021 百年大旱",label:"2021 乾旱情境",delta:null},
  rain_boost:{title:"🌧️ 豪雨補水 (+25pp)",label:"豪雨補水情境",delta:25},
  dry_shock:{title:"🏜️ 連旱衝擊 (-35pp)",label:"連旱衝擊情境",delta:-35}
};

/* ---------------- renderer / scene ---------------- */
const scene=new T.Scene();
scene.fog=new T.FogExp2(0x07111f,0.022);
const camera=new T.PerspectiveCamera(39,1,0.05,220);
const renderer=new T.WebGLRenderer({antialias:true,alpha:true,powerPreference:"high-performance"});
renderer.setPixelRatio(Math.min(window.devicePixelRatio||1,2));
renderer.shadowMap.enabled=true;
renderer.shadowMap.type=T.PCFSoftShadowMap;
if("outputColorSpace" in renderer && T.SRGBColorSpace) renderer.outputColorSpace=T.SRGBColorSpace;
document.body.appendChild(renderer.domElement);

const controls=new OrbitControls(camera,renderer.domElement);
controls.enableDamping=true;
controls.dampingFactor=0.07;
controls.maxPolarAngle=1.46;
controls.minDistance=1.2;
controls.maxDistance=52;
controls.autoRotate=true;
controls.autoRotateSpeed=0.45;

const keyLight=new T.DirectionalLight(0xffe3bf,2.5);
keyLight.position.set(6,11,5);
keyLight.castShadow=true;
keyLight.shadow.mapSize.set(2048,2048);
keyLight.shadow.camera.left=-14;
keyLight.shadow.camera.right=14;
keyLight.shadow.camera.top=14;
keyLight.shadow.camera.bottom=-14;
keyLight.shadow.camera.near=1;
keyLight.shadow.camera.far=46;
keyLight.shadow.bias=-0.0006;
scene.add(keyLight);
scene.add(new T.HemisphereLight(0xbfe9ff,0x062033,1.15));
const rimLight=new T.PointLight(0x38bdf8,26,30,2);
rimLight.position.set(0.9,2.6,-4.8);
scene.add(rimLight);
const fillLight=new T.PointLight(0x5eead4,9,20,2);
fillLight.position.set(-4.8,1.8,3.4);
scene.add(fillLight);

/* ---------------- ocean grid, halo, radar rings ---------------- */
const oceanGrid=new T.GridHelper(90,90,0x14496b,0x0a2b45);
oceanGrid.position.y=-0.035;
oceanGrid.material.transparent=true;
oceanGrid.material.opacity=0.45;
scene.add(oceanGrid);

function radialTexture(inner,middle,outer){
  const c=document.createElement("canvas");c.width=c.height=256;
  const x=c.getContext("2d");
  const g=x.createRadialGradient(128,128,6,128,128,128);
  g.addColorStop(0,inner);g.addColorStop(0.42,middle);g.addColorStop(1,outer);
  x.fillStyle=g;x.fillRect(0,0,256,256);
  const t=new T.CanvasTexture(c);
  if(T.SRGBColorSpace) t.colorSpace=T.SRGBColorSpace;
  return t;
}
const halo=new T.Mesh(new T.CircleGeometry(17,64),new T.MeshBasicMaterial({
  map:radialTexture("rgba(86,190,255,0.42)","rgba(24,110,170,0.14)","rgba(5,14,28,0)"),
  transparent:true,opacity:0.9,depthWrite:false,blending:T.AdditiveBlending}));
halo.rotation.x=-Math.PI/2;
halo.position.set(-0.4,-0.02,0.4);
scene.add(halo);

const radar=new T.Group();
for(let i=0;i<6;i++){
  const ring=new T.Mesh(new T.RingGeometry(1.2+i*1.3,1.27+i*1.3,96),new T.MeshBasicMaterial({
    color:0x38bdf8,transparent:true,opacity:0.16,side:T.DoubleSide,depthWrite:false,blending:T.AdditiveBlending}));
  ring.rotation.x=-Math.PI/2;
  ring.position.y=0.015;
  radar.add(ring);
}
radar.position.set(-0.4,0,0.4);
scene.add(radar);

/* ---------------- counties ---------------- */
function polygonShape([outer,...holes]){
  const ring=coords=>coords.map(pt=>{const v=point(pt[0],pt[1]);return new T.Vector2(v.x,-v.z);});
  const shape=new T.Shape(ring(outer));
  shape.holes=holes.map(h=>new T.Path(ring(h)));
  return shape;
}
const countyMeshes=[];
const coastLines=new T.Group();
scene.add(coastLines);
data.taiwan_counties.features.forEach(feature=>{
  const g=feature.geometry;
  const pr=feature.properties||{};
  const cname=String(pr.county||pr.name||pr.COUNTY||"");
  const depth=ELEV[cname]??0.26;
  const far=OUTLY[cname]?1:0;
  const shapes=[];
  for(const poly of (g.type==="Polygon"?[g.coordinates]:g.coordinates)){
    shapes.push(polygonShape(poly));
  }
  const geo=new T.ExtrudeGeometry(shapes,{depth:depth,bevelEnabled:true,bevelThickness:0.028,
    bevelSize:0.022,bevelSegments:2,curveSegments:1});
  geo.rotateX(-Math.PI/2);
  geo.computeBoundingBox();
  geo.translate(0,-geo.boundingBox.min.y,0);
  geo.computeVertexNormals();
  const fill=[0x1b6682,0x1f7694,0x256f8a][countyMeshes.length%3];
  const mat=new T.MeshStandardMaterial({color:far?0x0d2b3e:fill,roughness:0.84,metalness:0.06,
    transparent:!!far,opacity:far?0.24:1,emissive:0x0a2538,emissiveIntensity:0.75});
  const mesh=new T.Mesh(geo,mat);
  mesh.castShadow=true;
  mesh.receiveShadow=true;
  mesh.userData.county=cname;
  mesh.userData.baseColor=mat.color.clone();
  scene.add(mesh);
  countyMeshes.push(mesh);
  const addLine=(ring,y,color,opacity)=>{
    const pts=ring.map(pt=>{const v=point(pt[0],pt[1]);return new T.Vector3(v.x,y,v.z);});
    const line=new T.Line(new T.BufferGeometry().setFromPoints(pts),
      new T.LineBasicMaterial({color:color,transparent:true,opacity:opacity}));
    coastLines.add(line);
  };
  for(const poly of (g.type==="Polygon"?[g.coordinates]:g.coordinates)){
    addLine(poly[0],0.045,0x38bdf8,far?0.24:0.45);
    addLine(poly[0],depth+0.035,0x7dd3fc,far?0.24:0.88);
  }
});

/* ---------------- GIS overlays ---------------- */
const terrainRay=new T.Raycaster(),downVec=new T.Vector3(0,-1,0);
function terrainTopY(lon,lat){
  terrainRay.set(point(lon,lat,5),downVec);
  const hits=terrainRay.intersectObjects(countyMeshes,false);
  return hits.length?hits[0].point.y:0.36;
}
function polygonMaxY(rings){
  const outer=rings[0],n=outer.length-1,count=Math.min(11,n);
  let lon=0,lat=0;
  const bounds=new T.Box3();
  for(let i=0;i<n;i++){
    const [x,y]=outer[i];
    lon+=x; lat+=y;
    bounds.expandByPoint(point(x,y));
  }
  let top=terrainTopY(lon/n,lat/n);
  for(let i=0;i<count;i++) top=Math.max(top,terrainTopY(...outer[Math.floor(i*n/count)]));
  // A narrow county crossing can fall between samples. Bound its bevel too.
  for(const mesh of countyMeshes){
    const box=mesh.geometry.boundingBox;
    if(box.max.x>=bounds.min.x&&box.min.x<=bounds.max.x&&
       box.max.z>=bounds.min.z&&box.min.z<=bounds.max.z) top=Math.max(top,box.max.y);
  }
  return top;
}
const watershedLayer=new T.Group(),parkPolyLayer=new T.Group(),stationLayer=new T.Group();
const gisLayers={watersheds:watershedLayer,parkPolys:parkPolyLayer,stations:stationLayer};
scene.add(watershedLayer,parkPolyLayer,stationLayer);
function addPolygons(layer,collection,style){
  for(const {geometry:g,properties} of collection.features){
    for(const rings of (g.type==="Polygon"?[g.coordinates]:g.coordinates)){
      const baseY=polygonMaxY(rings);
      function place(obj,lift,opacity){
        obj.userData={baseY,lift,opacity,parkId:properties.park_id};
        obj.position.y=baseY+lift;
        obj.renderOrder=-style.offset*2+(obj.isLine?1:0);
        layer.add(obj);
      }
      const geo=new T.ShapeGeometry(polygonShape(rings));
      geo.rotateX(-Math.PI/2);
      place(new T.Mesh(geo,new T.MeshBasicMaterial({
        color:style.fill,opacity:style.face[0],transparent:true,depthWrite:false,side:T.DoubleSide,
        polygonOffset:true,polygonOffsetFactor:style.offset,polygonOffsetUnits:style.offset
      })),style.lift,style.face);
      for(const coords of rings){
        const pts=coords.map(([x,y])=>point(x,y,0));
        place(new T.Line(new T.BufferGeometry().setFromPoints(pts),new T.LineBasicMaterial({
          color:style.line,opacity:style.edge[0],transparent:true,depthWrite:false
        })),style.lift+style.extra,style.edge);
      }
    }
  }
}
// Opacity triples are national, focused and dimmed.
addPolygons(watershedLayer,data.watersheds,{fill:0x14b8a6,line:0x5eead4,offset:-1,
  lift:0.014,extra:0.004,face:[0.34,0.48,0.06],edge:[0.95,1.0,0.18]});
addPolygons(parkPolyLayer,data.science_parks,{fill:0xffb703,line:0xfef08a,offset:-2,
  lift:0.032,extra:0.005,face:[0.68,0.82,0.14],edge:[1.0,1.0,0.30]});
const stemGeo=new T.CylinderGeometry(0.009,0.009,0.12),pinGeo=new T.OctahedronGeometry(0.044);
const dotGeo=new T.CircleGeometry(0.032,16).rotateX(-Math.PI/2);
for(const s of data.cwa_stations){
  const group=new T.Group(),baseY=terrainTopY(s.lon,s.lat);
  group.position.copy(point(s.lon,s.lat,baseY));
  group.userData={kind:"station",station:s,baseY,lift:0};
  const color=s.station_class==="rain_only"?0x7dd3fc:0x34d399;
  const stem=new T.Mesh(stemGeo,new T.MeshBasicMaterial({color,transparent:true}));
  const head=new T.Mesh(pinGeo,new T.MeshStandardMaterial({color,emissive:color,transparent:true}));
  const dot=new T.Mesh(dotGeo,new T.MeshBasicMaterial({color,transparent:true,opacity:0.9,depthWrite:false}));
  dot.position.y=0.012;
  stem.position.y=0.06;
  head.position.y=0.14;
  group.add(stem,head,dot);
  stationLayer.add(group);
}
function fadeLayers(blend){
  const park=data.parks.find(p=>p.park_id===state.focusedPark);
  for(const layer of [watershedLayer,parkPolyLayer]){
    for(const obj of layer.children){
      const {opacity,parkId}=obj.userData;
      const target=opacity[!park?0:parkId===park.park_id?1:2];
      obj.material.opacity=T.MathUtils.lerp(obj.material.opacity,target,blend);
    }
  }
  const names=park?supplyFor(park).map(r=>r.name):[];
  for(const group of stationLayer.children){
    const serves=group.userData.station.serves_reservoirs;
    const target=!park||names.some(name=>serves?.includes(name))?1:0.2;
    for(const {material} of group.children){
      material.userData.baseOpacity??=material.opacity;
      material.opacity=T.MathUtils.lerp(material.opacity,target*material.userData.baseOpacity,blend);
    }
  }
}

/* ---------------- reservoirs ---------------- */
const world=new C.World();
world.gravity.set(0,-9.82,0);
const levels=data.reservoirs.map(()=>{
  const b=new C.Body({mass:1,linearDamping:0.99});
  world.addBody(b);
  return b;
});
const SHELL_H=1.16;
const reservoirs=data.reservoirs.map((r,idx)=>{
  const group=new T.Group();
  group.position.copy(at(r,0));
  const shell=new T.Mesh(new T.CylinderGeometry(0.17,0.195,SHELL_H,32,1,true),
    new T.MeshPhysicalMaterial({color:0x9adcff,transparent:true,opacity:0.17,roughness:0.07,
      metalness:0.0,clearcoat:0.9,clearcoatRoughness:0.15,side:T.DoubleSide,depthWrite:false}));
  shell.position.y=SHELL_H/2;
  group.add(shell);
  const cap=new T.Mesh(new T.TorusGeometry(0.182,0.016,10,40),
    new T.MeshStandardMaterial({color:0x38bdf8,emissive:0x38bdf8,emissiveIntensity:1.4,roughness:0.3}));
  cap.rotation.x=Math.PI/2;
  cap.position.y=SHELL_H;
  group.add(cap);
  const base=new T.Mesh(new T.CylinderGeometry(0.215,0.235,0.05,32),
    new T.MeshStandardMaterial({color:0x0c2c42,roughness:0.5,metalness:0.3,emissive:0x061523}));
  base.position.y=0.025;
  group.add(base);
  const liquid=new T.Mesh(new T.CylinderGeometry(0.145,0.145,1,28),
    new T.MeshStandardMaterial({color:0x2563eb,emissive:0x38bdf8,emissiveIntensity:1.1,
      roughness:0.22,metalness:0.25,transparent:true,opacity:0.93}));
  liquid.position.y=0.05;
  liquid.scale.y=0.02;
  group.add(liquid);
  const ripple=new T.Mesh(new T.RingGeometry(0.23,0.33,48),new T.MeshBasicMaterial({
    color:0x38bdf8,transparent:true,opacity:0,side:T.DoubleSide,depthWrite:false,blending:T.AdditiveBlending}));
  ripple.rotation.x=-Math.PI/2;
  ripple.position.y=0.06;
  group.add(ripple);
  group.userData={kind:"reservoir",index:idx,id:r.reservoir_id,name:r.name};
  scene.add(group);
  return {r:r,group:group,liquid:liquid,ripple:ripple,cap:cap,pulse:0,label:null};
});

/* ---------------- science park beacons ---------------- */
const parks=data.parks.map((p,idx)=>{
  const group=new T.Group();
  group.position.copy(at(p,0));
  const pad=new T.Mesh(new T.CylinderGeometry(0.16,0.19,0.05,8),
    new T.MeshStandardMaterial({color:0x0d2f47,roughness:0.55,metalness:0.35,emissive:0x08202f,transparent:true,opacity:0.55}));
  pad.position.y=0.025;
  pad.rotation.y=Math.PI/8;
  group.add(pad);
  const pillarMat=new T.MeshStandardMaterial({color:0x1d5b9b,emissive:0x38bdf8,emissiveIntensity:1.4,
    transparent:true,opacity:0.58,roughness:0.3,metalness:0.15});
  const pillar=new T.Mesh(new T.CylinderGeometry(0.075,0.1,1.35,20),pillarMat);
  pillar.position.y=0.72;
  group.add(pillar);
  const rings=[];
  for(let i=0;i<3;i++){
    const ring=new T.Mesh(new T.RingGeometry(0.32,0.385,56),new T.MeshBasicMaterial({
      color:0x38bdf8,transparent:true,opacity:0.45,side:T.DoubleSide,depthWrite:false,blending:T.AdditiveBlending}));
    ring.rotation.x=-Math.PI/2;
    ring.position.y=0.065;
    group.add(ring);
    rings.push(ring);
  }
  const crystalMat=new T.MeshStandardMaterial({color:0x38bdf8,emissive:0x38bdf8,emissiveIntensity:1.8,
    roughness:0.12,metalness:0.7});
  const crystal=new T.Mesh(new T.OctahedronGeometry(0.17,0),crystalMat);
  crystal.position.y=1.58;
  group.add(crystal);
  const halo=new T.PointLight(0x38bdf8,7,7,2);
  halo.position.y=1.25;
  group.add(halo);
  group.userData={kind:"park",index:idx,id:p.park_id,name:p.name};
  scene.add(group);
  return {p:p,group:group,pillar:pillar,crystal:crystal,rings:rings,halo:halo,label:null};
});

/* ---------------- supply arcs + flowing orbs ---------------- */
const arcs=new T.Group();
scene.add(arcs);
const flows=[];
for(const edge of data.supply_edges){
  const res=data.reservoirs.find(r=>r.reservoir_id===edge.reservoir_id);
  const park=data.parks.find(p=>p.park_id===edge.park_id);
  if(!res||!park) continue;
  const start=at(res,0.3), end=at(park,0.25);
  const mid=start.clone().lerp(end,0.5);
  mid.y=0.95+start.distanceTo(end)*0.15;
  const curve=new T.QuadraticBezierCurve3(start,mid,end);
  const tube=new T.Mesh(new T.TubeGeometry(curve,44,0.013,8,false),new T.MeshBasicMaterial({
    color:0x70e3ff,transparent:true,opacity:0.72,blending:T.AdditiveBlending,depthWrite:false}));
  arcs.add(tube);
  const orbs=[];
  for(let i=0;i<3;i++){
    const orb=new T.Mesh(new T.SphereGeometry(0.048,14,10),new T.MeshBasicMaterial({
      color:0x9df3ff,transparent:true,opacity:0.95,blending:T.AdditiveBlending,depthWrite:false}));
    arcs.add(orb);
    orbs.push({mesh:orb,offset:i/3});
  }
  flows.push({curve,orbs,tube,parkId:edge.park_id});
}

/* ---------------- raindrop physics pool ---------------- */
const dropGeo=new T.CylinderGeometry(0.02,0.008,0.65,8);
const dropMat=new T.MeshStandardMaterial({color:0x7dd3fc,emissive:0x7dd3fc,emissiveIntensity:1.8,
  transparent:true,opacity:0.88,roughness:0.08});
const drops=[];
for(let i=0;i<45;i++){
  const body=new C.Body({mass:0.02,shape:new C.Sphere(0.036),linearDamping:0.01});
  world.addBody(body);
  const mesh=new T.Mesh(dropGeo,dropMat);

  mesh.visible=false;
  scene.add(mesh);
  drops.push({body:body,mesh:mesh,active:false});
}
const ripplePool=[];
for(let i=0;i<30;i++){
  const m=new T.Mesh(new T.RingGeometry(0.05,0.13,32),new T.MeshBasicMaterial({
    color:0x7dd3fc,transparent:true,opacity:0,side:T.DoubleSide,depthWrite:false,blending:T.AdditiveBlending}));
  m.rotation.x=-Math.PI/2;
  m.visible=false;
  scene.add(m);
  ripplePool.push({mesh:m,life:0});
}
function spawnRipple(x,z,color){
  const slot=ripplePool.find(r=>!r.mesh.visible)||ripplePool[0];
  slot.mesh.visible=true;
  slot.mesh.position.set(x,0.09,z);
  slot.mesh.material.color.set(color);
  slot.mesh.material.opacity=0.85;
  slot.mesh.scale.setScalar(0.35);
  slot.life=1;
}
function startDrop(d){
  d.active=true;
  d.body.position.set((Math.random()-0.5)*5.4,1.7+Math.random()*3.4,(Math.random()-0.5)*10.8);
  d.body.velocity.set((Math.random()-0.5)*0.8,-7-Math.random()*6,(Math.random()-0.5)*0.8);
  d.mesh.visible=true;
}
function burstRain(){
  drops.forEach(startDrop);
  for(const o of reservoirs) o.pulse=1;
  showToast("已觸發降雨物理波紋 · 45 顆雨滴落下");
}
function showToast(text){
  const t=el("toast");
  t.textContent=text;
  t.style.opacity="1";
  clearTimeout(showToast.timer);
  showToast.timer=setTimeout(()=>{t.style.opacity="0";},2400);
}

/* ---------------- HTML overlays ---------------- */
const labelHost=el("labels");
function makeOverlay(cls){
  const d=document.createElement("div");
  d.className=cls;
  labelHost.appendChild(d);
  return d;
}
for(const o of reservoirs){
  const d=makeOverlay("site-label res-lbl");
  o.label=d;
  const off=OFFSETS[o.r.reservoir_id]||[0,-24];
  o.offset=off;
  o.anchor=o.group.position.clone().setY(SHELL_H+0.12);
}
for(const o of parks){
  const d=makeOverlay("park-badge");
  o.label=d;
  o.offset=[-86,-46];
  o.anchor=o.group.position.clone().setY(1.05);
}
const stationOverlays=stationLayer.children.map(group=>{
  const {station,baseY}=group.userData;
  const label=makeOverlay("station-lbl"+(station.station_class==="rain_only"?" rain":""));
  label.textContent=station.stname;
  label.onclick=e=>{e.stopPropagation();openStation(station);};
  return {station,label,baseY,anchor:group.position.clone().setY(baseY+0.20),offset:[0,-12],isStation:true};
});
const sites=[...data.parks,...data.reservoirs];
for(const o of [...reservoirs,...parks]){
  const siteIndex=sites.indexOf(o.r??o.p);
  o.label.addEventListener("click",e=>{e.stopPropagation();focusSite(siteIndex);});
}
sites.forEach((s,i)=>{
  const label=(s.reservoir_id?"水庫・":"園區・")+s.name;
  el("sites").add(new Option(label,i));
});

/* ---------------- selection & detail card ---------------- */
function reservoirIndex(r){return data.reservoirs.indexOf(r);}
function scenarioScore(park){
  if(state.historyLoaded) return historicalRisk(park).score;
  const live=park.risk_score==null?null:Number(park.risk_score);
  if(state.mode==="realtime") return live==null?0:live;
  if(state.mode==="rain_boost") return Math.max(1,Math.round((live==null?12:live)*0.45));
  if(state.mode==="dry_shock") return Math.min(25,Math.round((live==null?12:live)+9));
  return droughtRule(park).score;
}
function supplyFor(park){
  return data.reservoirs.filter(r=>data.supply_edges.some(e=>
    e.park_id===park.park_id&&e.reservoir_id===r.reservoir_id));
}
function droughtRule(park){
  const worst=supplyFor(park).filter(r=>r.min_2021_rate!=null)
    .sort((a,b)=>a.min_2021_rate-b.min_2021_rate)[0];
  const rate=worst?.min_2021_rate??100;
  const [limit,score]=[[3,24],[8,21],[15,17],[30,13],[Infinity,9]].find(([limit])=>rate<limit);
  return {worst,score,threshold:limit===Infinity?"≥30%":"&lt;"+limit+"%"};
}
function simulationDetail(park,score,light){
  const live=park.risk_score;
  let basis,rule;
  if(state.mode==="drought_2021"){
    const {worst,threshold}=droughtRule(park);
    basis="2021/4–6 各水庫最低蓄水率組合情境（非同一天實測）";
    if(worst) basis+="<br>"+esc(worst.name)+" "+esc(worst.min_2021_rate)+"%（"+esc(worst.min_2021_date)+"）";
    rule=worst?"轄下最乾水庫 "+threshold:"無最低蓄水率資料，採預設分數";
  }else{
    const rain=state.mode==="rain_boost";
    basis="各水庫蓄水率"+(rain?"增加 25":"減少 35")+" 個百分點（限 0–100%）";
    rule=(live==null?"預設 12 分":"即時分數")+(rain?" × 0.45，四捨五入，最低 1 分":" + 9，最高 25 分");
  }
  const reference=live==null?"即時分數缺資料":
    riskLight(live).label+" "+esc(live)+"/25（可能性 "+fmt(park.likelihood_level,0)+" × 衝擊 "+
    fmt(park.impact_level,0)+"，14 日枯水機率 "+(park.prob_lt30==null?"—":fmt(park.prob_lt30*100,1)+"%")+"）";
  return '<div class="dc-sub">模擬依據</div>'+basis+"<p>"+rule+"，觸發"+light.label+"模擬警示 "+score+"/25</p>"+
    '<div class="info" style="color:#9cb6c8">即時模型基準（非模擬）<br>目標日 '+esc(park.target_date)+"："+reference+"</div>";
}
function esc(s){
  return String(s??"—").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function link(url,title,optional=false){
  const label=esc(title);
  if(typeof url==="string"&&/^https?:\/\/[^\s/]/i.test(url)&&URL.canParse(url))
    return '<a href="'+esc(url)+'" target="_blank" rel="noopener noreferrer">'+label+'</a>';
  return optional?"":label;
}
const heading=t=>"<h3>"+esc(t)+"</h3>";
const muted=t=>"<small>"+esc(t)+"</small>";
const kv=(k,v)=>'<div class="kv"><span>'+esc(k)+'</span><b>'+esc(v)+'</b></div>';
const palette=["#1d5b9b","#15803d","#eab308","#ea580c","#dc2626"];
const paint=i=>' style="background:'+(palette[i-1]??"#19465d")+';color:'+(Number(i)===3?"#0b1623;text-shadow:none":"#ffffff")+'"';
const badge=(text,i)=>'<span class="badge"'+paint(i)+'>'+esc(text)+'</span>';
const impact=i=>badge("I"+fmt(i,0),i);
const list=(rows,render)=>rows?.length?rows.map(render).join(""):muted("暫無資料");
function table(headers,rows){
  if(!rows?.length) return muted("暫無資料");
  return "<table><thead><tr>"+headers.map(h=>"<th>"+esc(h)+"</th>").join("")+
    "</tr></thead><tbody>"+rows.map(row=>"<tr>"+row.map(cell=>"<td>"+cell+"</td>").join("")+"</tr>").join("")+"</tbody></table>";
}
// NSTC G-1, November 2026. Use only when the entire usage feed is unavailable.
const parkUsage=data.park_water_usage?.total_cmd!=null?data.park_water_usage:{
  latest_roc_label:"115年11月（歷史快照）",total_cmd:785940,total_reclaimed_cmd:80802,total_reclaimed_pct:10.28,
  by_park:{
    hsinchu:{latest_total_cmd:248114,latest_reclaimed_cmd:1072,latest_reclaimed_pct:0.43},
    central:{latest_total_cmd:185496,latest_reclaimed_cmd:9409,latest_reclaimed_pct:5.07},
    southern:{latest_total_cmd:352330,latest_reclaimed_cmd:70321,latest_reclaimed_pct:19.96}
  }
};
function usage(id){
  const g=parkUsage,u=g?.by_park?.[id];
  return u?kv("國科會 G-1",g.latest_roc_label)+kv("日用水量",fmt(u.latest_total_cmd,0)+" m³/日")+
    kv("再生水",fmt(u.latest_reclaimed_cmd,0)+" m³/日（"+fmt(u.latest_reclaimed_pct,2)+"%）"):muted("國科會 G-1 暫無資料");
}
function matrix(p){
  const L=Number(p?.likelihood_level),I=Number(p?.impact_level);
  let grid='<div class="matrix"><span></span>';
  for(let i=1;i<=5;i++) grid+="<span>I"+i+"</span>";
  for(let l=5;l>=1;l--){
    grid+="<span>L"+l+"</span>";
    for(let i=1;i<=5;i++){
      const n=l*i;
      const names=p?[]:data.parks.filter(a=>Number(a.likelihood_level)===l&&Number(a.impact_level)===i);
      grid+='<b class="'+(names.length||l===L&&i===I?"current":"")+'"'+paint(Math.min(5,1+Math.floor(n/5)))+'>'+
        (names.length?names.map(a=>esc(a.name)).join("<br>"):n)+'</b>';
    }
  }
  if(!p) return heading("5×5 全臺三園區對照矩陣")+muted("即時基準 · 縱軸 L＝缺水可能性｜橫軸 I＝水情衝擊")+grid+"</div>";
  return heading("5×5 風險矩陣")+kv("即時基準 (L×I)",L&&I?L+" × "+I+" = "+L*I:"—")+grid+"</div>";
}
function totals(){
  const g=parkUsage;
  return tipHeading("國科會科學園區每日用水統計","資料表代號：國科會 G-1（含各分園區月報平均日用水量）")+(g?.total_cmd!=null?
    muted(g.latest_roc_label)+kv("每日用水量",fmt(g.total_cmd,0)+" CMD")+
    kv("再生水",fmt(g.total_reclaimed_cmd,0)+" CMD（"+fmt(g.total_reclaimed_pct,2)+"%）"):muted("暫無資料"));
}
function overview(){
  const sim=state.mode!=="realtime",rates=state.rates;
  return heading("全臺總覽")+muted(sim?"模擬 · "+modes[state.mode].label:data.data_mode==="fallback"?"離線快照":"即時基準")+
    data.parks.map((p,i)=>{
      const score=scenarioScore(p);
      return '<button class="park-card" data-fly="'+i+'"><b>'+esc(p.name)+'</b>'+
        (sim?"即時 "+fmt(p.risk_score,0)+" → 模擬 ":"")+
        (score?riskPill(score):"暫無資料")+"</button>";
    }).join("")+kv("園區用水來源水庫平均蓄水率",fmt(rates.reduce((a,b)=>a+b,0)/rates.length)+"%")+
    totals()+matrix();
}
const tipHeading=(title,tip)=>'<h3>'+title+' <button class="mini-tip" data-tip="'+esc(tip)+'">ⓘ</button></h3>';
function watershedModels(id,h){
  const v=data.v5_watershed;
  if(!Object.keys(v?.parks??{}).length) return "";
  let html=heading("🌿 v5 純集水區模型（僅集水區內測站・HistGBDT）")+muted("僅採用水利署官方集水區內測站，排除外圍站。第四個基模型由 v4 的 LSTM 改為 v5 的 HistGBDT，差異無法單獨歸因於測站篩選。");
  if(id){
    const run=v.parks[id]?.[h],d=run?.latest_decision;
    const names={persistence:"持續性基準",ridge:"Ridge",random_forest:"隨機森林",hist_gbdt:"HistGBDT",
      weighted_ensemble:"加權集成",autogluon_tabular:"AutoGluon Tabular"};
    if(d){
      html+=kv("v5 預測蓄水率",pct(d.final_pred_pct))+muted(d.origin_date+" → "+d.target_date);
      if(d.ensemble_source==="snapshot_ridge_rf_fallback") html+=muted("本期集成採 Ridge 與隨機森林備援預測。");
    }
    html+=run?table(["模型","測試 RMSE (pp)","測試 MAE (pp)"],Object.entries(names).map(([key,name])=>{
      const m=run.base_models?.[key]??run[key];
      return [name,fmt(m?.rmse_pp,3),fmt(m?.mae_pp,3)];
    })):muted("本預測期暫無資料");
  }else{
    html=heading("🌿 v5 純集水區模型 vs v4 預測總覽")+
      table(["園區","v4","v5","差異 Δ (pp)"],data.parks.map(p=>{
        const [a,b]=[data.v4_ensemble,v].map(version=>version?.parks?.[p.park_id]?.[h]?.latest_decision?.final_pred_pct);
        return [esc(p.name),pct(a),pct(b),a==null||b==null?"—":fmt(b-a,2)];
      }));
  }
  const rows=v.ablation_vs_v4?.filter(r=>!id||r.park===id),s=v.ablation_summary;
  if(!rows?.length) return html;
  html+=heading("v5 vs v4 誤差對照表（"+rows.length+" 任務）")+
    muted("比較排除外圍測站前後的誤差變化。RMSE 單位 pp，越低越準。");
  if(!id&&s) html+="<b>平均最佳 RMSE 變化 "+fmt(s.mean_delta_best_rmse,3)+" pp · v5 勝 "+s.v5_wins+" 場 · v4 勝 "+s.v4_wins+" 場"+
    (s.ties?" · 平手 "+s.ties+" 場":"")+"</b>";
  return html+'<div class="ablation">'+table(["園區/期","v4","v5","差異 Δ (pp)","勝出"],
    rows.map(r=>[esc(data.parks.find(p=>p.park_id===r.park)?.name??r.park)+" "+esc(r.horizon),
      fmt(r.v4_best_test_rmse,3),fmt(r.v5_best_test_rmse,3),
      r.delta_best_rmse<0?'<b class="gain">'+fmt(r.delta_best_rmse,3)+'</b>':fmt(r.delta_best_rmse,3),
      r.winner==="tie"?"平手":esc(r.winner)]))+"</div>"+
    muted("Δ 為 v5 減 v4。依驗證集選出最佳模型，表列測試 RMSE。")+
    (id?"":muted("v5 同時以 HistGBDT 取代 LSTM，差異無法單獨歸因於測站篩選。"));
}
function models(id){
  const names={persistence:"持續性基準",ridge:"線性迴歸 (Ridge)",random_forest:"隨機森林 (RF)",lstm:"深度學習 (LSTM)"};
  const h=state.mlHorizon;
  const buttons=["d7","d14"].map(key=>'<button class="mini" data-horizon="'+key+'" aria-pressed="'+(key===h)+'">'+key.slice(1)+" 天後"+(id?" ("+key+")":"")+"</button>").join(" ");
  const weight=v=>pct(v==null?null:v*100);
  const cards=data.parks.filter(p=>!id||p.park_id===id).map(p=>{
    const run=data.v4_ensemble?.parks?.[p.park_id]?.[h],d=run?.latest_decision;
    if(!d) return heading(p.name)+muted("暫無資料");
    const dates=muted(d.origin_date+" → "+d.target_date)+
      (d.ensemble_source==="snapshot_ridge_rf_fallback"?muted("本期集成採 Ridge 與 RF 備援預測，四模型表決為歷史測試結果。"):"");
    const final=pct(d.final_pred_pct),ensemble=pct(d.ensemble_pred_pct),ag=pct(d.autogluon_pred_pct);
    if(!id) return "<article>"+heading(p.name)+dates+table(["最終綜合判定","加權集成","AutoGluon"],[["<b>"+final+"</b>",ensemble,ag]])+"</article>";
    const metrics=m=>[fmt(m?.rmse_pp,2),fmt(m?.mae_pp,2)];
    const rows=Object.entries(names).map(([key,name])=>{
      const m=run.base_models?.[key];
      return [name,weight(m?.weight),...metrics(m)];
    });
    rows.push(["等權平均表決","各 25%",...metrics(run.mean_vote)],["加權集成表決","100%",...metrics(run.weighted_ensemble)]);
    return "<article>"+heading("📦 v4 基準模型（含外圍測站・LSTM）")+dates+kv("v4 預測蓄水率",final)+
      kv("複合集成 · 權重 "+weight(d.blend_weights?.ensemble),ensemble)+kv("AutoGluon · 權重 "+weight(d.blend_weights?.autogluon),ag)+
      kv("模型共識差距","±"+fmt(d.consensus_diff_pp,2)+" pp")+kv("估計低於 30% 機率",pct(d.est_prob_lt30_pct))+
      '</article><article class="votes">'+heading("🗳️ 複合式集成表決（4 模型＋加權投票）")+
      muted("模型權重依 2023 驗證誤差反比計算")+table(["模型","模型權重","測試 RMSE (pp)","測試 MAE (pp)"],rows)+
      "</article><article>"+heading("🤖 AutoGluon 對照模型（Bagged Stacking）")+
      "<strong>"+ag+"</strong>"+kv("同批測試 RMSE",fmt(run.ag_common_test?.rmse_pp,2)+" pp")+
      kv("全測試期 RMSE",fmt(run.ag_all_test?.rmse_pp,2)+" pp（n="+fmt(run.ag_all_test?.n,0)+"）")+
      table(["前三名模型","驗證 RMSE","測試 RMSE"],run.leaderboard_top5?.slice(0,3).map(r=>
        [esc(r.model),fmt(r.score_val,3),fmt(r.score_test,3)]))+"</article>";
  }).join("");
  const watershed=watershedModels(id,h);
  if(!id) return '<div class="ml overview"><span class="horizons">'+buttons+"</span>"+watershed+heading("📦 v4 基準模型明細")+cards+"</div>";
  return '<div class="ml">'+buttons+cards+(watershed?'<article class="watershed">'+watershed+"</article>":"")+muted("MAE／RMSE 單位為百分點（pp），越低越準。")+"</div>";
}
const titleKey=r=>String(r.title??"").normalize("NFKC").replace(/\s+-\s+.*$/u,"").replace(/[\s\p{P}\p{S}]/gu,"");
function uniqueNews(rows){
  const best=new Map();
  const quality=r=>(r.impact_rationale?.trim().length??0)+(r.impact_level!=null?1:0);
  for(const r of rows){
    const key=titleKey(r);
    if(!best.has(key)||quality(r)>quality(best.get(key))) best.set(key,r);
  }
  return [...best.values()].sort((a,b)=>String(b.published_date).localeCompare(String(a.published_date)));
}
function forecast(r){
  const raw=r.published_at??r.published_date;
  const iso=/^(\d{4}-\d{2}-\d{2})T([01]\d:[0-5]\d|2[0-3]:[0-5]\d)/.exec(raw);
  const published=iso&&Number.isFinite(Date.parse(raw))&&new Date(iso[1]).toISOString().startsWith(iso[1])
    ?"發布時間："+iso[1]+" "+iso[2]:raw;
  const text=[r.title,r.content].filter(Boolean).join("\n").normalize("NFKC");
  const county=r.source_name?.split("｜").pop()??"";
  const rain=text.match(/降雨(?:機率|概率)?[\s:為]*([0-9]{1,3})\s*%/);
  const temp=text.match(/(?:氣溫|溫度)\s*:?\s*(-?\d{1,2})\s*[至到~–-]\s*(-?\d{1,2})/i)||
    text.match(/(-?\d{1,2})\s*(?:°C|度|°)?\s*[至到~–-]\s*(-?\d{1,2})\s*(?:°C|度|°)/i);
  const lines=String(r.content??"").split(/\r?\n/).filter(Boolean);
  const preview=lines.slice(0,2).map(esc).join("<br>");
  return '<article class="weather">'+badge(county+(rain?" 降雨 "+rain[1]+"%":" 降雨機率未提供"),1)+
    (temp?" "+temp[1]+"–"+temp[2]+"°C":"")+muted(published)+link(r.url,r.title)+
    "<p>"+preview+"</p>"+(lines.length>2?"<details><summary>其餘預報</summary>"+lines.slice(2).map(esc).join("<br>")+"</details>":"")+"</article>";
}
function news(id){
  const group=data.parks.filter(p=>!id||p.park_id===id),k=data.m2_audit_meta?.kappa_report;
  const outlook=uniqueNews(data.national_outlook??[]),seen=new Set(outlook.map(titleKey));
  const items=uniqueNews(group.flatMap(p=>data.bulletins_by_park?.[p.park_id]??[])).filter(r=>!seen.has(titleKey(r)));
  const weather=group.map(p=>{
    const rows=data.cwa_forecast_7d_by_park?.[p.park_id];
    if(!rows?.length) return muted(p.name+" 暫無預報");
    const hasRain=r=>/降雨(?:機率|概率)?[\s:為]*[0-9]{1,3}\s*%/.test([r.title,r.content].filter(Boolean).join("\n").normalize("NFKC"));
    const sorted=[...rows].sort((a,b)=>(hasRain(b)?1:0)-(hasRain(a)?1:0));
    const moreLabel=sorted[1]&&String(sorted[1].title||"").includes("一週")?"展開一週天氣預報":"更多預報內容";
    return forecast(sorted[0])+(sorted[1]?"<details><summary>"+moreLabel+"</summary>"+forecast(sorted[1])+"</details>":"");
  }).join("");
  const article=r=>"<article>"+impact(r.impact_level)+" "+esc(r.published_date)+" · "+esc(r.source_name)+"<br>"+
    link(r.url,r.title)+muted(r.impact_rationale)+"</article>";
  return heading("🌦️ 中央氣象署官方 7 天預報與降雨機率")+weather+
    heading("最新 5×5 衝擊評分依據")+group.map(p=>{
      const m=data.matrix_5x5_latest?.[p.park_id];
      return "<article>"+esc(p.name)+" "+(m?impact(m.impact_level)+" <b>"+fmt(m.likelihood_level)+"×"+fmt(m.impact_level)+" = "+fmt(m.risk_score)+"</b><p>"+
        esc(m.evidence_quote??"暫無短期水情引文")+"</p>"+
        link(m.source_url,"原文連結 ↗",true):muted("暫無資料"))+"</article>";
    }).join("")+
    tipHeading("AI 評分信度檢核（雙模型盲測）","MiniMax M4 與 GPT-6.3 Astra 各自獨立盲評。κ 衡量扣除偶然同分後的一致程度，可另以 human_gold_25.csv 人工標註交叉檢核。")+
    (k?.n_compared?"抽檢 "+fmt(k.n_compared,0)+" 篇｜兩 AI 完全同分 "+fmt(k.exact_agreement_rate*100)+"%｜一致性指標 κ = "+
      fmt(k.kappa_unweighted,3)+(k.kappa_unweighted>0.8?"（極高一致）":""):muted("暫無資料"))+
    heading("氣象署長期展望")+list(outlook,r=>"<article>"+muted(r.published_date)+link(r.url,r.title)+"</article>")+
    heading("近期短期水情與天氣新聞")+list(items,article);
}
function watershedCard(r){
  const m=data.watershed_meta_by_reservoir?.[String(r.reservoir_id)];
  if(!m?.official_names) return "";
  return "<article><b>官方集水區</b> "+esc(m.official_names)+"（"+fmt(m.area_km2,2)+" km²）"+
    "<br>主管機關："+esc(m.unit)+(m.note?muted(m.note):"")+
    "<br>圖資來源："+esc(m.source_system)+"（"+esc(m.build_date)+"） "+link(m.source_url,"官方來源 ↗")+"</article>";
}
const pairedStations=r=>data.paired_stations_by_reservoir?.[String(r.reservoir_id)]??[];
function reservoirProfileCard(s){
  const pr=s.profile;
  if(!pr) return "";
  const field=(label,value)=>"<p><strong>"+label+"</strong>"+esc(value)+"</p>";
  return heading("🏛️ 水庫特性")+'<article class="reservoir-profile">'+badge(pr.type_badge)+
    field("主要水源",pr.water_source)+field("壩型／特色",pr.dam_type)+field("調度機制",pr.operation)+
    "<p>"+esc(pr.hydro_trait)+"</p></article>"+watershedCard(s)+
    "<p>集水區內配對測站："+pairedStations(s).length+" 站</p>";
}
function water(p,selected){
  const id=p?.park_id,g=parkUsage,u=g?.by_park?.[id];
  const supply=p?supplyFor(p).sort((a,b)=>Number(b===selected)-Number(a===selected)):data.reservoirs;
  return (p?heading("園區供水水庫明細"):totals()+data.parks.map(a=>heading(a.name)+usage(a.park_id)).join("")+heading("科學園區用水來源水庫狀況"))+list(supply,r=>{
    const idx=reservoirIndex(r);
    return '<article><div class="dc-row"><b>'+esc(r.name)+' · '+fmt(state.rates[idx])+'%</b><button class="mini" data-fly="'+
      (idx+data.parks.length)+'">前往</button></div>'+muted((state.historyDate??modes[state.mode].label)+" · 2021 最低 "+fmt(r.min_2021_rate)+"%")+
      muted((state.historyLoaded?"歷史":"即時")+"有效蓄水量／容量 "+fmt(state.historyLoaded?observation(r).effective_storage:r.effective_storage,0)+" / "+fmt(r.effective_capacity,0)+" 萬 m³")+"</article>";
  })+(p?heading("國科會 G-1 官方每日用水量")+usage(id)+muted(u?.reclaimed_note)+
    heading("113–115 年趨勢（m³/日）")+table(["民國年","園區日均","主園區日均"],u?.yearly_avg?.filter(y=>y.roc_year>=113&&y.roc_year<=115)
      .map(y=>[esc(y.roc_year),fmt(y.total_avg_cmd,0),fmt(y.main_avg_cmd,0)])):"")+link(g?.source_url,"國科會 G-1 來源 ↗",true)+
    heading("已配對 CWA CODiS 氣象／雨量測站")+
    "<article><b>集水區與測站空間配對來源說明</b><br>集水區圖資：經濟部水利署 水利空間資訊服務平台《水庫集水區圖資》（RESERVOIR.shp，建置日 2023-05-05） "+
    link(data.watershed_meta_by_reservoir?.[String(supply[0]?.reservoir_id)]?.source_url,"官方圖資下載 ↗",true)+
    "<br>氣象／雨量測站：中央氣象署（CWA）CODiS 氣候資料服務系統。依官方集水區空間疊套、距庫距離與設站年限篩選。</article>"+
    list(supply,r=>{
      const stations=pairedStations(r);
      const header='<div class="tag live">'+esc(r.name)+'</div>'+
        (r.profile?.type_badge?"<br>"+badge(r.profile.type_badge):"")+watershedCard(r);
      if(!stations.length && r.reservoir_id===22)
        return header+"<article>直接集水區（3.03 km²）內無氣象測站；本庫與寶山第二水庫共用頭前溪上坪攔河堰（229.95 km²）引水，水文監測共參寶二上坪堰集水區測站。</article>";
      return header+list(stations,s=>'<button class="station-link" data-station-stno="'+esc(s.stno)+'">'+badge(stationType(s))+
      " "+esc(s.stno)+" "+esc(s.stname)+muted("海拔 "+(s.height??"—")+" · 距庫 "+fmt(s.distance_km,2)+" km · "+(s.opened_year??"—")+" 設站")+
      (s.watershed_relation==="集水區內"?badge(s.watershed_relation,2):s.watershed_relation?
        '<small style="color:#bae6fd">'+esc(s.watershed_relation)+'</small>':"")+" <b>📊 查看氣象數據 →</b></button>");
    });
}
const observation=r=>state.historyData?.reservoirs?.[String(r.reservoir_id)]??{};
function historicalRisk(p){
  const row=state.historyData.parks?.[p.park_id]?.matrix_5x5;
  if(row?.risk_score!=null && row.is_exact_date!==false &&
     (row.score_date??(row.is_exact_date?state.historyDate:null))===state.historyDate)
    return {score:Number(row.risk_score),source:"5×5 歷史紀錄"};
  const rates=supplyFor(p).map(r=>state.rates[reservoirIndex(r)]).filter(v=>v!=null);
  if(!rates.length) return {score:null,source:"無水位資料"};
  const low=Math.min(...rates);
  return {score:low<15?22:low<30?17:low<50?12:low<70?7:2,source:"水位對應燈號"};
}
function riskPill(score){
  const light=riskLight(score);
  return '<span class="pill'+(light.text==="#0b1623"?" yellow":"")+'" style="--c:'+hex(light.color)+'">'+light.label+
    (score==null?"":" "+fmt(score,0)+"/25")+"</span>";
}
const pct=v=>v==null?"—":fmt(v,2)+"%";
function verification(park){
  const res=state.historyData,date=esc(state.historyDate);
  let html='<section class="verification"><strong>🕰️ 歷史預測成效驗證（'+date+'）</strong>';
  if(!res.has_any_prediction) html+='<p>此日期非 2021 回測或 v3 測試區間（2023–2025），僅還原 8 座水庫當日實測蓄水率。點選上方「歷史標竿日」即可檢視 14 天前預測 vs 實際對照。</p>';
  for(const p of park?[park]:data.parks){
    const h=res.parks?.[p.park_id]??{},row=h.matrix_5x5,risk=historicalRisk(p);
    const model=h.pred_h14_model??"",err=h.abs_err_h14_pp;
    html+='<article><button class="mini" data-fly="'+data.parks.indexOf(p)+'">'+esc(p.name)+'</button> '+
      riskPill(risk.score)+" "+risk.source;
    if(res.has_any_prediction){
      html+='<div class="comparison"><div>14 天前預測<b>'+pct(h.pred_h14_pct)+'</b></div>'+
        '<div>當日實際蓄水率<b>'+pct(h.actual_storage_pct)+'</b></div>'+
        '<div>誤差<b>'+(err==null?"—":fmt(err,2)+" pp")+'</b></div></div>';
      if(h.pred_h14_pct!=null){
        const inferredModel=model||(h.pred_source==="backtest_2021"?(h.pred_ridge_h14_pct!=null&&h.pred_h14_pct===h.pred_ridge_h14_pct?"ridge":h.pred_lstm_h14_pct!=null?"lstm":""):"");
        html+=muted((h.origin_date_h14??"—")+" → "+date+" ・ "+
          (/^ridge$/i.test(inferredModel)?"線性迴歸 Ridge":/^lstm$/i.test(inferredModel)?"LSTM":inferredModel||"模型未註明"));
      }
      else html+=muted("此園區無 14 天前預測資料");
      if(err!=null) html+='<div><span class="badge">'+(err<=5?"✅ 誤差低於 5pp（精準預警）":
        err<=10?"🟡 誤差 5–10pp（趨勢吻合）":"⚠️ 劇烈波動誤差")+'</span></div>';
      if(h.prob_lt30_h14_pct!=null) html+=kv("14 天前缺水機率 (<30%)",pct(h.prob_lt30_h14_pct));
    }
    html+='<div>當日公報矩陣 ・ '+(row?.risk_score==null?"未登錄（上列燈號係由實測蓄水率推算）":
      (risk.source==="5×5 歷史紀錄"?"當日 "+date:"最近紀錄 "+esc(row.score_date??"日期未提供"))+
      " "+riskPill(Number(row.risk_score)))+'</div>';
    if(park) html+=supplyFor(p).map(r=>kv(r.name,pct(state.rates[reservoirIndex(r)]))).join("");
    html+="</article>";
  }
  return html+"</section>";
}
function select(i){
  state.selected=i;
  el("sites").value=String(i);
  const s=sites[i],box=el("detail");
  for(const b of el("focus").children) b.setAttribute("aria-pressed",b.dataset.focus===(s?.park_id??"overview"));
  box.scrollTop=0;
  if(i===-1){
    state.selectedTarget={kind:"overview",name:"全臺"};
    box.innerHTML=state.activeTab==="ml"?models():state.activeTab==="llm"?news():
      state.activeTab==="overview"?(state.historyLoaded?verification():overview()):water();
    return;
  }
  state.selectedTarget={kind:s.reservoir_id?"reservoir":"park",id:s.reservoir_id??s.park_id,name:s.name};
  if(state.activeTab!=="overview"){
    const p=data.parks.find(p=>p.park_id===s.park_id);
    if(!p){box.textContent="暫無所屬園區資料";return;}
    box.innerHTML=(s.reservoir_id?'<span class="tag live">所屬園區：'+esc(p.name)+'</span>':"")+
      (state.activeTab==="ml"?models(p.park_id):state.activeTab==="llm"?news(p.park_id):water(p,s));
    return;
  }
  if(!s.reservoir_id){
    if(state.historyLoaded){box.innerHTML=verification(s);return;}
    const score=scenarioScore(s);
    const lt=riskLight(score);
    const simulated=state.mode!=="realtime";
    const served=data.supply_edges.filter(e=>e.park_id===s.park_id);
    const chips=served.map(e=>{
      const r=data.reservoirs.find(x=>x.reservoir_id===e.reservoir_id);
      if(!r) return "";
      const idx=reservoirIndex(r);
      const lv=storageLevel(state.rates[idx]??r.storage_rate??0);
      const mini=SHORT[r.reservoir_id]||r.name;
      return "<button data-idx=\""+(data.parks.length+idx)+"\" style=\"border-color:"+hex(lv.color)+
        ";color:"+hex(lv.glow)+"\">"+esc(mini)+" "+fmt(state.rates[idx]??r.storage_rate,1)+"%</button>";
    }).join("");
    box.innerHTML=
      "<div class=\"dc-row\"><span class=\"dc-name\">"+esc(s.name)+"</span>"+
      riskPill(score)+"</div>"+
      "<span class=\"tag "+(simulated?"sim":"live")+"\">"+(simulated?"情境模擬警示":"即時狀況 14 日 5×5")+"</span>"+
      (simulated?simulationDetail(s,score,lt):"<div class=\"kv\"><span>風險成因</span><b>可能性 "+fmt(s.likelihood_level,0)+" × 衝擊 "+fmt(s.impact_level,0)+"</b></div>"+
      "<div class=\"kv\"><span>14 日後枯水機率</span><b>"+fmt((s.prob_lt30??0)*100,1)+"%</b></div>"+
      "<div class=\"kv\"><span>評估目標日</span><b>"+esc(s.target_date)+"</b></div>")+
      usage(s.park_id)+matrix(s)+
      "<div class=\"dc-sub\">供水水庫（點擊跳轉）</div><div class=\"chips\">"+chips+"</div>"+
      "<p class=\"note\">"+(simulated?"此分數為「"+modes[state.mode].label+"」的模擬結果，僅供情境對照。":
        "此分數為本研究 14 日 5×5 缺水風險矩陣之即時評估值（五級分色對齊經濟部水利署水情燈號）。")+"</p>";
    box.querySelectorAll(".chips button").forEach(b=>{
      b.onclick=()=>{const idx=Number(b.dataset.idx);focusSite(idx);};
    });
  }else{
    const idx=reservoirIndex(s);
    if(state.historyLoaded){
      const obs=observation(s);
      box.innerHTML=heading(s.name)+kv("歷史蓄水率",pct(state.rates[idx]))+
        kv("觀測日期",obs.obs_date??"—")+kv("有效蓄水量（萬 m³）",fmt(obs.effective_storage,2));
      return;
    }
    const rate=state.rates[idx]??s.storage_rate??0;
    const lv=storageLevel(rate);
    const parkName=(data.parks.find(p=>p.park_id===s.park_id)||{}).name??"—";
    const min=s.min_2021_rate==null?0:s.min_2021_rate;
    box.innerHTML=
      "<div class=\"dc-row\"><span class=\"dc-name\">"+esc(SHORT[s.reservoir_id]||s.name)+
      "<small style=\"font-size:11px;color:#8fbfd2\"> "+esc(s.name)+"</small></span>"+
      "<span class=\"pill"+(lv.color===0xeab308?" yellow":"")+"\" style=\"--c:"+hex(lv.color)+"\">"+lv.label+"</span></div>"+
      "<div class=\"hero\" style=\"color:"+hex(lv.glow)+"\">"+fmt(rate,1)+"<small>%</small></div>"+
      "<div class=\"bar\"><i style=\"width:"+clamp(rate,0,100)+"%;background:"+hex(lv.color)+";color:"+hex(lv.glow)+"\"></i>"+
      "<span class=\"mark\" style=\"left:"+clamp(min,0,100)+"%\" title=\"2021 最低\"></span></div>"+
      "<div class=\"barlab\"><span>目前情境 "+fmt(rate,1)+"%</span><span>2021 最低 "+fmt(min,1)+"%（"+esc(s.min_2021_date)+"）</span></div>"+
      "<div class=\"kv\" style=\"margin-top:6px\"><span>有效蓄水量</span><b>"+fmt(s.effective_storage,0)+" / "+fmt(s.effective_capacity,0)+" 萬 m³</b></div>"+
      "<div class=\"kv\"><span>觀測日期 <button type=\"button\" class=\"mini-tip\" data-tip=\"經濟部水利署（Water Resources Agency, WRA）自動化取得資料\" aria-label=\"資料來源說明\">ⓘ</button></span><b>"+esc(s.obs_date)+"</b></div>"+
      "<div class=\"kv\"><span>供應園區</span><b>"+esc(parkName)+"</b></div>"+
      "<div class=\"kv\"><span>供水角色</span><b>"+esc(s.role)+"</b></div>"+
      "<p class=\"note\">黃色標記＝2021 年 5 月大旱時的最低蓄水率。</p>"+reservoirProfileCard(s);
  }
}

/* ---------------- scenario modes ---------------- */
function applyParkVisuals(){
  for(const o of parks){
    const score=scenarioScore(o.p);
    const lt=riskLight(score);
    o.score=score;
    o.light=lt;
    o.pillar.material.color.set(lt.color);
    o.pillar.material.emissive.set(lt.glow);
    o.crystal.material.color.set(lt.glow);
    o.crystal.material.emissive.set(lt.glow);
    o.halo.color.set(lt.glow);
    for(const r of o.rings) r.material.color.set(lt.glow);
    o.label.style.setProperty("--c",hex(lt.color));
    o.label.classList.toggle("yellow",lt.text==="#0b1623");
    o.label.textContent=(score==null?"":score+"/25 ")+o.p.name+
      (state.historyLoaded?" · "+historicalRisk(o.p).source:"");
  }
}
function updateSummary(){
  const p=data.parks.find(a=>a.park_id===state.focusedPark);
  const names={hsinchu:"竹科",central:"中科",southern:"南科"};
  const supply=p?supplyFor(p):data.reservoirs;
  const valid=supply.map(r=>state.rates[reservoirIndex(r)]).filter(v=>v!=null);
  const avg=valid.length?valid.reduce((a,b)=>a+b,0)/valid.length:null;
  const title=p?names[p.park_id]+" 供水水庫":"科學園區用水來源水庫";
  const pill=(site,text,color)=>'<button class="sum-park" data-fly="'+sites.indexOf(site)+'" style="--c:'+color+'"><i></i>'+esc(text)+'</button>';
  el("summary").innerHTML='<div class="sum-head"><span>'+title+"平均蓄水率（"+esc(state.historyDate??modes[state.mode].label)+
    '）</span><b style="color:'+hex(storageLevel(avg).glow)+'">'+fmt(avg)+'%</b></div><div class="sum-parks">'+
    (p?[p]:data.parks).map(a=>{
      const score=scenarioScore(a)||null,light=riskLight(score);
      return pill(a,names[a.park_id]+" "+(p?light.label+" ":"")+(score??"—")+"/25",hex(light.glow));
    }).join("")+(p?supply.map(r=>{
      const rate=state.rates[reservoirIndex(r)];
      return pill(r,SHORT[r.reservoir_id]+" "+fmt(rate,0)+"%",hex(storageLevel(rate).glow));
    }).join(""):"")+"</div>";
}
el("summary").onclick=e=>{
  const fly=e.target.closest("[data-fly]");
  if(fly) focusSite(Number(fly.dataset.fly));
};
const preset=el("history-preset"),dateInput=el("history-date");
let historyRequest=0;
function syncHistory(){
  const date=state.historyDate??"";
  dateInput.value=date;
  const dateFace=el("history-date-face"), dateWrap=el("history-date-wrap");
  if(dateFace) dateFace.textContent=date?"📅 "+date.replace(/-/g,"/"):"📅 選擇日期";
  if(dateWrap) dateWrap.classList.toggle("has-date",!!date);
  preset.value=date;
  el("history-bar").classList.toggle("active",!!date);
  el("stamp").textContent=date?"歷史回放模式 ・ "+date:liveStamp;
}
async function loadHistory(dateStr){
  if(!dateStr){setMode("realtime");return;}
  const request=++historyRequest;
  if(location.protocol==="file:"){
    syncHistory();
    showToast("請透過儀表板伺服器開啟歷史驗證。");
    return;
  }
  let res;
  try{
    const response=await fetch("/api/3d-history?date="+encodeURIComponent(dateStr));
    if(!response.ok) throw new Error();
    res=await response.json();
    if(!res?.ok||res.date!==dateStr||!res.reservoirs) throw new Error();
  }catch{
    if(request===historyRequest){
      syncHistory();
      showToast("暫時無法載入歷史資料，已保留目前畫面。請稍後再試。");
    }
    return;
  }
  if(request!==historyRequest) return;
  setMode("realtime",res);
  if(!state.selectedStation){
    if(sites[state.selected]?.reservoir_id) focusSite(-1);
    el("tabs").querySelector('[data-ctab="overview"]').click();
  }
  cardOpen=true;
  syncCard();
  if(isMobile()){hud.dataset.open="0";syncHud();}
}
preset.onchange=()=>loadHistory(preset.value);
dateInput.addEventListener("click",()=>{try{dateInput.showPicker?.();}catch{}});
dateInput.onchange=()=>{
  if(dateInput.validity.valid) loadHistory(dateInput.value);
  else {dateInput.reportValidity();syncHistory();}
};
function setMode(mode,history=null){
  if(!Object.hasOwn(modes,mode)) return;
  ++historyRequest;
  state.historyData=history;
  state.historyDate=history?.date??null;
  state.historyLoaded=history!=null;
  syncHistory();
  state.mode=mode;
  const tint=mode==="realtime"?0x0a2538:mode==="rain_boost"?0x075075:0x60300c;
  const dry=mode==="drought_2021"||mode==="dry_shock";
  const amber=new T.Color(0x4d3420);
  for(const mesh of countyMeshes){
    mesh.material.emissive.setHex(tint).lerp(amber,dry?0.5:0);
    mesh.material.color.copy(mesh.userData.baseColor).lerp(amber,dry?0.82:0);
  }
  const cfg=modes[mode];
  state.rates=data.reservoirs.map(r=>{
    if(history){
      const obs=observation(r);
      const rate=obs.storage_rate??obs.storage_rate_pct;
      return rate!=null&&Number.isFinite(Number(rate))?Number(rate):null;
    }
    if(mode==="drought_2021") return clamp(r.min_2021_rate??r.storage_rate??0,0,100);
    return clamp((r.storage_rate??0)+(cfg.delta||0),0,100);
  });
  levels.forEach((b,i)=>{b.target=0.05+clamp(state.rates[i]??0,0,100)*0.0095;});
  reservoirs.forEach((o,i)=>{
    const lv=state.rates[i]==null?riskLight(null):storageLevel(state.rates[i]);
    o.liquid.material.color.set(lv.color);
    o.liquid.material.emissive.set(lv.glow);
    o.liquid.material.emissiveIntensity=1.15;
    o.cap.material.color.set(lv.glow);
    o.cap.material.emissive.set(lv.glow);
    o.ripple.material.color.set(mode==="rain_boost"?0x38bdf8:lv.glow);
    o.pulse=1;
    const short=SHORT[o.r.reservoir_id]||o.r.name;
    const obs=history?observation(o.r):null;
    o.label.innerHTML="<b>"+esc(short)+"</b> "+(history?pct(state.rates[i]):fmt(state.rates[i],1)+"%")+
      (obs?.is_exact_date===false?" · "+esc(obs.obs_date??"最近觀測"):"");
  });
  applyParkVisuals();
  for(const b of el("modes").children) b.setAttribute("aria-pressed",!history&&b.dataset.mode===mode);
  updateSummary();
  if(state.selectedStation) renderStation(state.selectedStation);
  else select(state.selected);
}

/* ---------------- camera focus with exponential lerp ---------------- */
const camGoal={active:false,pos:new T.Vector3(),target:new T.Vector3()};
let cameraSite=-1;
function focusSite(i,resize=false){
  if(!resize) state.selectedStation=null;
  cameraSite=i;
  const s=sites[i];
  const park=!!s&&!s.reservoir_id;
  state.focusedPark=s?.park_id??null;
  updateSummary();
  const served=park?supplyFor(s):[];
  for(const o of parks) o.dim=park&&o.p!==s;
  for(const o of reservoirs) o.dim=park&&!served.includes(o.r);
  let pos,target;
  if(i<0){
    target=new T.Vector3(isMobile()?-0.35:0.65,0,0.15);
    pos=isMobile()?new T.Vector3(-0.35,20.5,16.5):new T.Vector3(-0.35,14.5,11.8);
  }else if(park){
    const servedNames=served.map(r=>r.name);
    const parkStations=data.cwa_stations.filter(st=>servedNames.some(n=>st.serves_reservoirs?.includes(n)));
    const focusPts=[s,...served,...parkStations];
    const bounds=new T.Box3().setFromPoints(focusPts.map(site=>at(site,0.55)));
    for(const obj of watershedLayer.children){
      if(obj.userData.parkId===s.park_id) bounds.expandByObject(obj);
    }
    bounds.min.y=Math.min(bounds.min.y,0);
    bounds.max.y=Math.max(bounds.max.y,SHELL_H+0.12);
    target=bounds.getCenter(new T.Vector3());
    if(!isMobile()) target.x+=0.18;
    const radius=bounds.getBoundingSphere(new T.Sphere()).radius+target.distanceTo(bounds.getCenter(new T.Vector3()));
    const halfFov=Math.atan(Math.tan(T.MathUtils.degToRad(camera.fov/2))*Math.min(1,camera.aspect));
    const distance=Math.max(s.park_id==="southern"?6:5,1.12*radius/Math.sin(halfFov));
    pos=target.clone().add(new T.Vector3(0.65,4,3.3).setLength(distance));
  }else{
    target=at(s,0.2);
    pos=target.clone().add(new T.Vector3(0.9,2.7,2.5));
  }
  camGoal.pos.copy(pos);
  camGoal.target.copy(target);
  camGoal.active=true;
  if(!state.selectedStation) select(i);
}
renderer.domElement.addEventListener("pointerdown",()=>{camGoal.active=false;});
renderer.domElement.addEventListener("wheel",()=>{camGoal.active=false;},{passive:true});

/* ---------------- HUD buttons ---------------- */
function button(group,title,fn){
  const b=document.createElement("button");
  b.textContent=title;
  b.onclick=fn;
  el(group).appendChild(b);
  return b;
}
for(const key of Object.keys(modes)){
  const b=button("modes",modes[key].title,()=>setMode(key));
  b.dataset.mode=key;
}
button("focus","全臺",()=>focusSite(-1)).dataset.focus="overview";
data.parks.forEach((p,i)=>button("focus",p.name,()=>focusSite(i)).dataset.focus=p.park_id);
el("sites").onchange=e=>focusSite(Number(e.target.value));

/* ---------------- raycast picking ---------------- */
const pickables=[];
for(const o of reservoirs) pickables.push(o.group);
for(const o of parks) pickables.push(o.group);
const siteCount=pickables.length;
let stationReqSeq=0;
const stationType=s=>s.station_class==="rain_only"?"雨量站":"綜觀氣象站";
const stationReservoirs=s=>data.reservoirs.filter(r=>
  pairedStations(r).some(t=>t.stno===s.stno)||s.serves_reservoirs?.includes(r.name));
function stationTargetDate(station){
  if(state.historyLoaded&&state.historyDate) return state.historyDate;
  if(state.mode!=="drought_2021") return null;
  return stationReservoirs(station).find(r=>r.min_2021_date)?.min_2021_date||"2021-05-30";
}
function openStation(s){
  state.selectedStation=s;
  cardOpen=true;
  syncCard();
  renderStation(s);
}
function stationReadings(s,w,requestedDate){
  const range=w.total_rows>0?kv("歷史訓練資料區間",w.min_date+" ～ "+w.max_date+"，共 "+w.total_rows+" 日"):"";
  const source=w.source==="automation"?"中央氣象署 CODiS 自動化資料庫":
    w.source==="recovery"?"中央氣象署歷史回補檔 (recovery)":w.source;
  const training='<footer><strong>模型訓練資料來源與涵蓋區間</strong>'+range+kv("資料來源",source||"—")+"</footer>";
  if(!w.has_data) return "<p>此站在查詢期間沒有實測紀錄。</p>"+muted(w.message||"請嘗試其他日期。")+training;
  const rain=n=>{
    const days=w["rain_"+n+"d_days"];
    return fmt(w["rain_"+n+"d"],2)+(days!=null&&days<n?"（實測 "+days+"/"+n+" 日）":"");
  };
  const met=value=>s.station_class==="rain_only"?"—（雨量站僅測降雨）":fmt(value,2);
  return kv("觀測日期",w.obs_date)+((requestedDate||w.requested_date)&&!w.is_exact_date?muted("查詢當日缺測，以下為其他日期的觀測值。"):"")+
    kv("日降雨量 (mm)",fmt(w.pp01,2))+
    (state.mode==="drought_2021"&&w.pp01>0?muted("（註：當日若有降雨，逕流匯入與水庫蓄水率回補仍有時間遞延）"):"")+
    kv("近 7 日累積雨量 (mm)",rain(7))+kv("近 14 日累積雨量 (mm)",rain(14))+
    kv("日平均氣溫 (°C)",met(w.tx01))+kv("日最高氣溫 (°C)",met(w.tx02))+kv("平均相對濕度 (%)",met(w.rh01))+
    kv("平均風速 (m/s)",met(w.wd01))+kv("測站氣壓 (hPa)",met(w.ps01))+training;
}
async function renderStation(s){
  const seq=++stationReqSeq,date=stationTargetDate(s),box=el("detail");
  const context=date?(state.historyLoaded?"歷史驗證日":"2021 百年大旱最低蓄水日")+" · "+date:
    state.mode==="realtime"?"即時最新實測":"最新實測 · 模擬情境僅供背景基準參考";
  const reservoirs=stationReservoirs(s);
  box.innerHTML='<section class="weather"><button class="mini" data-station-back>← 返回</button>'+
    heading("🌦️ 氣象測站實測明細")+"<b>"+esc(s.stname)+"（"+esc(s.stno)+"）</b> "+badge(stationType(s))+
    (s.watershed_relation?" "+badge(s.watershed_relation):"")+
    '<div class="weather-date">'+esc(context)+'</div><div role="status">正在載入實測資料…</div>'+
    kv("對應水庫",reservoirs.map(r=>r.name).join("、")||"—")+kv("海拔",s.height)+
    muted("本測站每日觀測值經延遲 1 日防洩漏處理後，作為所屬水庫 7／14 日蓄水率預測模型之氣象輸入特徵。")+"</section>";
  box.scrollTop=0;
  const status=box.querySelector('[role="status"]'),params=new URLSearchParams({stno:s.stno});
  if(date) params.set("date",date);
  let html;
  try{
    const res=await fetch("/api/station-weather?"+params);
    if(res.status===401) html="登入已逾時，請重新登入後再查詢。";
    else{
      if(!res.ok) throw new Error();
      const w=await res.json();
      if(!w.ok) throw new Error();
      html=stationReadings(s,w,date);
    }
  }catch{
    html="暫時無法取得測站資料，請確認網路連線並透過儀表板伺服器開啟，或稍後再試。";
  }
  if(seq===stationReqSeq&&state.selectedStation===s) status.innerHTML=html;
}
pickables.push(...stationLayer.children);
renderer.domElement.addEventListener("click",e=>{
  const rect=renderer.domElement.getBoundingClientRect();
  const mouse=new T.Vector2(((e.clientX-rect.left)/rect.width)*2-1,-((e.clientY-rect.top)/rect.height)*2+1);
  const ray=new T.Raycaster();
  ray.setFromCamera(mouse,camera);
  const hits=ray.intersectObjects(stationLayer.visible?pickables:pickables.slice(0,siteCount),true);
  if(!hits.length) return;
  let obj=hits[0].object;
  while(obj&&!obj.userData.kind) obj=obj.parent;
  if(!obj) return;
  if(obj.userData.kind==="station"){
    openStation(obj.userData.station);
    return;
  }
  const idx=obj.userData.kind==="park"?obj.userData.index:data.parks.length+obj.userData.index;
  focusSite(idx);
});

/* ---------------- lil-gui ---------------- */
const opts={autoRotate:true,autoSpeed:0.45,flowSpeed:1,labels:true,arcs:true,terrain:1,...state.layers};
const gui=new GUI();
gui.hide();
gui.domElement.style.setProperty('display', 'none', 'important');
for(const input of document.querySelectorAll("[data-fx]")){
  const key=input.dataset.fx, toggle=input.type==="checkbox";
  if(toggle) input.checked=opts[key]; else input.value=opts[key];
  input.oninput=()=>{
    const v=opts[key]=toggle?input.checked:input.valueAsNumber;
    if(key==="autoSpeed") controls.autoRotateSpeed=v;
    if(key==="labels") labelHost.style.display=v?"block":"none";
    if(key==="arcs") arcs.visible=v;
    if(gisLayers[key]) gisLayers[key].visible=state.layers[key]=v;
    if(key==="labels"||key==="stations") updateLabels();
    if(key==="terrain"){
      for(const o of stationOverlays) o.anchor.y=o.baseY*v+0.20;
      for(const m of countyMeshes) m.scale.y=v;
      coastLines.scale.y=v;
      for(const layer of Object.values(gisLayers)) for(const obj of layer.children){
        obj.position.y=obj.userData.baseY*v+obj.userData.lift;
      }
    }
  };
}

/* ---------------- HUD toggles ---------------- */
const hud=el("hud");
const historyBar=el("history-bar"), historySlot=el("hud-history-slot");
function syncHistoryPlacement(){
  const compact=window.innerWidth<=960;
  if(compact){
    if(historyBar.parentElement!==historySlot) historySlot.appendChild(historyBar);
  }else{
    if(historyBar.parentElement!==document.body) document.body.insertBefore(historyBar,hud);
  }
}
function isMobile(){return window.innerWidth<=768;}
let mobile=isMobile();
hud.dataset.open=mobile?"0":"1";
function syncHud(){
  const open=hud.dataset.open==="1";
  hud.classList.toggle("collapsed",!open);
  el("hud-toggle").textContent=open?"🎛️ 收合":"🎛️ 展開";
  el("hud-toggle").setAttribute("aria-expanded",open?"true":"false");
}
syncHistoryPlacement();
syncHud();
el("hud-toggle").onclick=()=>{hud.dataset.open=hud.dataset.open==="1"?"0":"1";syncHud();};
for(const key of ["info","fx"]) el(key+"-btn").onclick=()=>{
  const open=el(key+"-pop").hidden;
  hud.dataset.open="1";
  syncHud();
  for(const name of ["info","fx"]){
    const visible=name===key&&open;
    el(name+"-pop").hidden=!visible;
    el(name+"-btn").setAttribute("aria-expanded",String(visible));
  }
};
const card=el("detail-card");
let cardOpen=!isMobile();
function syncCard(){
  card.classList.toggle("collapsed",!cardOpen);
  el("detail-toggle").textContent=cardOpen?"收合":"展開詳情";
}
function defaultWidth(){
  card.classList.toggle("wide",!isMobile());
  el("widen").textContent=isMobile()?"⤢ 加寬":"⤡ 精簡";
}
defaultWidth();
syncCard();
el("detail-toggle").onclick=()=>{cardOpen=!cardOpen;syncCard();};
el("widen").onclick=e=>{
  e.currentTarget.textContent=card.classList.toggle("wide")?"⤡ 精簡":"⤢ 加寬";
};
for(const tab of el("tabs").children){
  tab.onclick=()=>{
    state.selectedStation=null;
    state.activeTab=tab.dataset.ctab;
    for(const item of el("tabs").children) item.setAttribute("aria-selected",item===tab);
    select(state.selected);
  };
}
el("detail").onclick=e=>{
  if(e.target.closest("[data-station-back]")){
    state.selectedStation=null;
    select(state.selected);
    return;
  }
  const stationLink=e.target.closest("[data-station-stno]");
  if(stationLink){
    const code=stationLink.dataset.stationStno;
    const station=data.cwa_stations.find(s=>s.stno===code)??
      Object.values(data.paired_stations_by_reservoir).flat().find(s=>s.stno===code);
    if(station) openStation(station);
    return;
  }
  const horizon=e.target.closest("[data-horizon]");
  if(horizon){
    state.mlHorizon=horizon.dataset.horizon;
    select(state.selected);
    return;
  }
  const fly=e.target.closest("[data-fly]");
  if(fly) focusSite(Number(fly.dataset.fly));
};


/* ---------------- offline tooltip (Tippy-style, zero CDN) ---------------- */
const tipEl=el("cc3d-tippy");
function tipTarget(node){
  let n=node;
  while(n&&n!==document.body){
    if(n.getAttribute&&n.getAttribute("data-tip")) return n;
    n=n.parentElement;
  }
  return null;
}
function showTip(target){
  if(!tipEl||!target) return;
  const text=target.getAttribute("data-tip");
  if(!text) return;
  tipEl.textContent=text;
  tipEl.classList.add("show");
  tipEl.setAttribute("aria-hidden","false");
  const r=target.getBoundingClientRect();
  tipEl.style.left="0px";
  tipEl.style.top="0px";
  const tw=tipEl.offsetWidth;
  const th=tipEl.offsetHeight;
  let left=r.left+r.width/2-tw/2;
  left=Math.max(8,Math.min(left,window.innerWidth-tw-8));
  let top=r.top-th-9;
  if(card.contains(target)){
    if(r.left>=tw+18){
      left=r.left-tw-10;
      top=r.top+(r.height-th)/2;
    }else top=r.bottom+8;
  }
  if(top<8) top=r.bottom+9;
  top=Math.max(8,Math.min(top,window.innerHeight-th-8));
  tipEl.style.left=left+"px";
  tipEl.style.top=top+"px";
}
function hideTip(){
  if(!tipEl) return;
  tipEl.classList.remove("show");
  tipEl.setAttribute("aria-hidden","true");
}
document.addEventListener("mouseover",e=>{
  const t=tipTarget(e.target);
  if(t) showTip(t);
});
document.addEventListener("mouseout",e=>{
  const t=tipTarget(e.target);
  const to=tipTarget(e.relatedTarget);
  if(t&&t!==to) hideTip();
});
document.addEventListener("focusin",e=>{
  const t=tipTarget(e.target);
  if(t) showTip(t);
});
document.addEventListener("focusout",e=>{
  const t=tipTarget(e.target);
  if(t) hideTip();
});
document.addEventListener("keydown",e=>{
  if(e.key==="Escape") hideTip();
});
window.addEventListener("scroll",hideTip,true);

/* ---------------- messaging ---------------- */
window.addEventListener("message",event=>{
  if(event.origin!==location.origin) return;
  const msg=event.data;
  const type=msg&&typeof msg==="object"?(msg.type??msg.mode):msg;
  if(type==="PAUSE_3D") state.paused=true;
  if(type==="RESUME_3D") state.paused=false;
  if(type==="SET_MODE"){
    const m=msg&&typeof msg==="object"?(msg.mode??msg.value):msg;
    setMode(m);
  }
});

/* ---------------- resize ---------------- */
function resize(){

  camera.aspect=window.innerWidth/window.innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(window.innerWidth,window.innerHeight);
  labelHost.style.width=window.innerWidth+"px";
  labelHost.style.height=window.innerHeight+"px";
}
window.addEventListener("resize",()=>{
  resize();
  syncHistoryPlacement();
  const m=isMobile();
  if(m!==mobile){
    mobile=m;
    hud.dataset.open=m?"0":"1";
    syncHud();
    cardOpen=!m;
    defaultWidth();
    syncCard();
    focusSite(cameraSite,true);
  }else if(sites[cameraSite]&&!sites[cameraSite].reservoir_id) focusSite(cameraSite,true);
});

/* ---------------- overlay placement ---------------- */
const proj=new T.Vector3();
function place({anchor,label:node,offset:off,fade=1,isStation=false}){
  proj.copy(anchor).project(camera);
  const visible=proj.z>-1&&proj.z<1&&(!isStation||(Math.abs(proj.x)<=1&&Math.abs(proj.y)<=1));
  node.style.visibility=visible?"visible":"hidden";
  node.style.opacity=visible?String(fade):"0";
  if(!visible) return;
  const x=(proj.x*0.5+0.5)*window.innerWidth+off[0];
  const y=(-proj.y*0.5+0.5)*window.innerHeight+off[1];
  const marginX=Math.max(isStation?0:48,node.offsetWidth/2+8);
  const marginY=node.offsetHeight/2+8;
  return {node,x:clamp(x,marginX,innerWidth-marginX),y:clamp(y,marginY,innerHeight-marginY),
    w:marginX-5,h:marginY-5,isStation};
}
function updateLabels(){
  state.visibleStationLabels=0;
  const selectedSite=sites[state.selected];
  const names=opts.labels&&opts.stations&&selectedSite?
    (selectedSite.reservoir_id?[selectedSite.name]:supplyFor(selectedSite).map(r=>r.name)):[];
  const visibleStations=stationOverlays.filter(o=>{
    if(names.some(n=>o.station.serves_reservoirs?.includes(n))) return true;
    o.label.style.visibility="hidden";
    return false;
  });
  if(!opts.labels) return;
  const boxes=[...reservoirs,...parks,...visibleStations].map(place).filter(Boolean);
  for(let pass=0;pass<8;pass++){
    let moved=false;
    for(let i=0;i<boxes.length;i++) for(let j=i+1;j<boxes.length;j++){
      const a=boxes[i],b=boxes[j];
      const dx=a.w+b.w-Math.abs(a.x-b.x),dy=a.h+b.h-Math.abs(a.y-b.y);
      if(dx<=0||dy<=0) continue;
      const vertical=dy<=dx,key=vertical?"y":"x",size=vertical?"h":"w";
      if(b.isStation&&!a.isStation){
        const gap=a[size]+b[size],limit=(vertical?innerHeight:innerWidth)-b[size]-5;
        let dir=b[key]<a[key]?-1:1;
        if(a[key]+dir*gap<b[size]+5||a[key]+dir*gap>limit) dir=-dir;
        b[key]=clamp(a[key]+dir*gap,b[size]+5,limit);
        moved=true;
        continue;
      }
      const [lo,hi]=a[key]<=b[key]?[a,b]:[b,a];
      const gap=lo[size]+hi[size],limit=(vertical?innerHeight:innerWidth)-hi[size]-5;
      lo[key]=clamp((lo[key]+hi[key]-gap)/2,lo[size]+5,limit-gap);
      hi[key]=lo[key]+gap;
      moved=true;
    }
    if(!moved) break;
  }
  for(const {node,x,y,isStation} of boxes){
    if(isStation) state.visibleStationLabels++;
    node.style.left=x+"px";
    node.style.top=y+"px";
  }
}

/* ---------------- animation loop ---------------- */
let last=performance.now();
let clock=0;
function frame(now){
  requestAnimationFrame(frame);
  const dt=Math.min((now-last)/1000,0.05);
  last=now;
  if(state.paused) return;
  state.frames++;
  clock+=dt;

  // damped reservoir column physics
  for(const b of levels) b.force.y=100*(b.target-b.position.y)-14*b.velocity.y;
  world.step(1/60,dt,4);
  state.physicsTicks++;
  reservoirs.forEach((o,i)=>{
    const h=Math.max(0.03,levels[i].position.y);
    o.liquid.scale.y=h;
    o.liquid.position.y=0.05+h/2;
    o.pulse=state.mode==="rain_boost"?1-((clock*0.72+i/8)%1):Math.max(0,o.pulse-dt*0.55);
    const g=1+(1-o.pulse)*3.1;
    o.ripple.scale.setScalar(g);
    o.ripple.material.opacity=o.pulse*(state.mode==="rain_boost"?1:0.75);
    o.cap.material.emissiveIntensity=1.1+o.pulse*1.6;
  });

  // raindrops
  for(const d of drops){
    if(!d.active&&state.mode==="rain_boost") startDrop(d);
    if(!d.active) continue;
    const p=d.body.position;
    d.mesh.position.set(p.x,p.y,p.z);
    if(p.y<=0.35){
      spawnRipple(p.x,p.z,0x7dd3fc);
      for(const o of reservoirs){
        const dx=o.group.position.x-p.x, dz=o.group.position.z-p.z;
        if(dx*dx+dz*dz<1.4) o.pulse=Math.max(o.pulse,0.7);
      }
      d.active=false;
      d.mesh.visible=false;
      d.body.position.set(0,-50,0);
      d.body.velocity.set(0,0,0);
    }
  }
  for(const r of ripplePool){
    if(!r.mesh.visible) continue;
    r.life-=dt*0.85;
    if(r.life<=0){r.mesh.visible=false;continue;}
    r.mesh.scale.setScalar(0.35+(1-r.life)*3.4);
    r.mesh.material.opacity=r.life*0.8;
  }

  // park beacons
  for(const o of parks){
    const sc=o.score!=null?o.score:scenarioScore(o.p);
    const urgency=sc>=20?1:sc>=15?0.78:sc>=10?0.52:0.3;
    o.crystal.rotation.y+=dt*(1.1+urgency*2.4);
    o.crystal.rotation.x+=dt*0.42;
    o.crystal.position.y=1.58+Math.sin(clock*2.2+o.p.lon)*0.06;
    o.rings.forEach((r,i)=>{
      const ph=((clock*(0.3+urgency*0.65)+i/3)%1);
      r.scale.setScalar(0.55+ph*2.7);
      r.material.opacity=(1-ph)*(0.12+urgency*0.6);
    });
    o.pillar.material.emissiveIntensity=0.75+urgency*1.7+Math.sin(clock*3.2)*0.25*urgency;
    o.crystal.material.emissiveIntensity=1.3+urgency*1.6+Math.sin(clock*4)*0.3*urgency;
    o.halo.intensity=2.5+urgency*8+Math.sin(clock*4.2)*1.4*urgency;
  }

  // radar rings
  radar.children.forEach((r,i)=>{
    const ph=((clock*0.09+i/6)%1);
    r.scale.setScalar(0.75+ph*0.5);
    r.material.opacity=0.2*(1-ph)+0.04;
  });
  oceanGrid.rotation.y=clock*0.006;

  // pipeline flow orbs
  const speed=opts.flowSpeed;
  for(const f of flows){
    for(const o of f.orbs){
      const t=(clock*0.18*speed+o.offset)%1;
      o.mesh.position.copy(f.curve.getPointAt(t));
      o.mesh.scale.setScalar(0.7+0.5*Math.sin(clock*6+o.offset*9));
    }
  }

  controls.autoRotate=opts.autoRotate&&!camGoal.active;
  // camera lerp
  if(camGoal.active){
    const k=1-Math.exp(-3.4*dt);
    camera.position.lerp(camGoal.pos,k);
    controls.target.lerp(camGoal.target,k);
    if(camera.position.distanceTo(camGoal.pos)<0.03){
      camera.position.copy(camGoal.pos);
      controls.target.copy(camGoal.target);
      camGoal.active=false;
    }
  }
  controls.update();

  const blend=1-Math.exp(-7*dt);
  fadeLayers(blend);
  for(const o of [...reservoirs,...parks]){
    o.fade=T.MathUtils.lerp(o.fade??1,o.dim?(o.p?0.22:0.24):1,blend);
    if(Math.abs(o.fade-1)<0.001) o.fade=1;
    for(const mesh of o.group.children){
      const mat=mesh.material;
      if(!mat) continue;
      mat.userData.baseOpacity??=mat.opacity;
      const animated=mesh===o.ripple||o.rings?.includes(mesh);
      mat.transparent=true;
      mat.opacity=(animated?mat.opacity:mat.userData.baseOpacity)*o.fade;
    }
    if(o.halo) o.halo.intensity*=o.fade;
  }
  updateLabels();
  for(const f of flows){
    const dim=state.focusedPark&&f.parkId!==state.focusedPark;
    f.fade=T.MathUtils.lerp(f.fade??1,dim?0.14:1,blend);
    if(Math.abs(f.fade-1)<0.001) f.fade=1;
    f.tube.material.opacity=0.72*f.fade;
    for(const orb of f.orbs) orb.mesh.material.opacity=0.95*f.fade;
  }

  renderer.render(scene,camera);
}

/* ---------------- boot ---------------- */
const liveStamp=(data.data_mode==="fallback"?"離線快照時間":"最後資料更新時間")+" ・ "+String(data.generated_at).replace("T"," ").slice(0,16);
resize();
focusSite(-1);
setMode("realtime");
state.ready=true;
requestAnimationFrame(frame);
</script></body></html>'''


def build(output=OUTPUT):
    data = clean_json(payload())
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    html = HTML.replace("__DATA__", raw.replace("</", r"<\/"))
    if output is None:
        sys.stdout.buffer.write(html.encode("utf8"))
        return data
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding="utf-8")
    return data


if __name__ == "__main__":
    if os.getenv("CC3D_STDOUT") == "1":
        build(None)
    else:
        snapshot = build()
        print(OUTPUT, snapshot["data_mode"])
