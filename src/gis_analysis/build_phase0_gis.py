# -*- coding: utf-8 -*-
"""
Phase 0 空間資料定案腳本（唯讀來源，輸出統一為 EPSG:4326 GeoJSON 至 data/gis_phase0/）。
涵蓋：
  1. 北科（新竹科學園區）：OSM relation/10351419 ＋ 使用者手繪 SHP 對照圖層
  2. 中科（中部科學園區）：OSM relation/18292760（台中）、18292761（擴建）、way/272519550（后里七星）
  3. 南科（南部科學園區）：本機官方「南部科學園區使用分區.zip」解壓之台南園區／高雄園區使用分區 SHP（unary_union 外框）
  4. 台灣縣市底圖：COUNTY_MOI_1140318.shp（簡化輕量版）
  5. 8 座關鍵水庫點位與庫區多邊形（結合 wra_stations.json、public.reservoirs 與 2026-12-23 WRA 日報）
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pyproj
import requests
import shapefile
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, mapping, shape
from shapely.ops import linemerge, polygonize, transform, unary_union

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
OUT_DIR = REPO_ROOT / "data" / "gis_phase0"
STSP_DIR = OUT_DIR / "raw_unzipped" / "stsp" / "科技部南部科學園區管理局使用分區"

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

KEY_RESERVOIRS = [
    {"park_id": "hsinchu", "park_name": "新竹科學園區", "reservoir_id": 23, "station_no": "10405", "name": "寶山第二水庫", "role": "主供應（Phase A 深度模型）"},
    {"park_id": "hsinchu", "park_name": "新竹科學園區", "reservoir_id": 22, "station_no": "10401", "name": "寶山水庫", "role": "聯合供水"},
    {"park_id": "hsinchu", "park_name": "新竹科學園區", "reservoir_id": 49, "station_no": "10501", "name": "永和山水庫", "role": "備援支援"},
    {"park_id": "central", "park_name": "中部科學園區", "reservoir_id": 106, "station_no": "20101", "name": "鯉魚潭水庫", "role": "主供應"},
    {"park_id": "central", "park_name": "中部科學園區", "reservoir_id": 30, "station_no": "20201", "name": "德基水庫", "role": "上游調蓄／聯合供水"},
    {"park_id": "southern", "park_name": "南部科學園區", "reservoir_id": 39, "station_no": "30502", "name": "曾文水庫", "role": "主供應"},
    {"park_id": "southern", "park_name": "南部科學園區", "reservoir_id": 56, "station_no": "30501", "name": "烏山頭水庫", "role": "串聯調蓄"},
    {"park_id": "southern", "park_name": "南部科學園區", "reservoir_id": 12, "station_no": "30503", "name": "南化水庫", "role": "聯合供水"},
]


def round_coords(obj: Any, ndigits: int = 5) -> Any:
    if isinstance(obj, float):
        return round(obj, ndigits)
    if isinstance(obj, list):
        return [round_coords(x, ndigits) for x in obj]
    if isinstance(obj, dict):
        return {k: round_coords(v, ndigits) for k, v in obj.items()}
    return obj


def check_tw_bounds(geom, label: str) -> None:
    minx, miny, maxx, maxy = geom.bounds
    # 台灣本島＋離島（含澎金馬）寬鬆檢核；科學園區與水庫應落在台灣本島
    if not (118.0 <= minx <= 122.6 and 21.5 <= miny <= 26.5 and 118.0 <= maxx <= 122.6 and 21.5 <= maxy <= 26.5):
        raise ValueError(f"Bounds out of Taiwan range for {label}: {geom.bounds}")


def area_km2(geom_wgs84) -> float:
    proj = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:3826", always_xy=True).transform
    g_m = transform(proj, geom_wgs84)
    return round(g_m.area / 1e6, 3)


def read_shp_to_wgs84(shp_path: Path) -> list:
    prj_path = shp_path.with_suffix(".prj")
    if prj_path.exists():
        wkt = prj_path.read_text(encoding="utf-8", errors="ignore").strip()
        crs = pyproj.CRS.from_wkt(wkt)
    else:
        crs = pyproj.CRS.from_epsg(3826)
    transformer = pyproj.Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform
    sf = shapefile.Reader(str(shp_path), encoding="cp950")
    geoms = []
    for sr in sf.shapeRecords():
        try:
            g = shape(sr.shape.__geo_interface__)
            if not g.is_empty:
                if not g.is_valid:
                    g = g.buffer(0)
                g4326 = transform(transformer, g)
                geoms.append((g4326, dict(zip([f[0] for f in sf.fields[1:]], sr.record))))
        except Exception:
            continue
    return geoms


def fetch_overpass(query: str) -> dict:
    s = requests.Session()
    s.headers.update({"User-Agent": "nccu-master-thesis-phase0/1.0"})
    last_err = None
    for url in OVERPASS_URLS:
        try:
            r = s.post(url, data={"data": query}, timeout=45)
            if r.status_code == 200:
                return r.json()
            last_err = f"{url} HTTP {r.status_code}"
        except Exception as exc:
            last_err = f"{url} {exc}"
    raise RuntimeError(f"All Overpass endpoints failed: {last_err}")


def osm_element_to_geom(el: dict):
    """將 Overpass `out geom;` 的 way 或 relation 轉換為 Shapely Polygon / MultiPolygon。"""
    if el.get("type") == "way":
        pts = [(p["lon"], p["lat"]) for p in el.get("geometry", [])]
        if len(pts) >= 4:
            if pts[0] != pts[-1]:
                pts.append(pts[0])
            poly = Polygon(pts)
            return poly.buffer(0) if not poly.is_valid else poly
        return None
    if el.get("type") == "relation":
        outer_lines = []
        inner_lines = []
        for m in el.get("members", []):
            if m.get("type") != "way" or "geometry" not in m:
                continue
            pts = [(p["lon"], p["lat"]) for p in m["geometry"]]
            if len(pts) < 2:
                continue
            line = LineString(pts)
            if m.get("role") == "inner":
                inner_lines.append(line)
            else:
                outer_lines.append(line)
        outers = list(polygonize(linemerge(outer_lines))) if outer_lines else []
        inners = list(polygonize(linemerge(inner_lines))) if inner_lines else []
        if not outers:
            return None
        geom = unary_union(outers)
        if inners:
            geom = geom.difference(unary_union(inners))
        return geom.buffer(0) if not geom.is_valid else geom
    return None


def write_geojson(path: Path, features: list[dict]) -> None:
    fc = {"type": "FeatureCollection", "features": round_coords(features, 5)}
    path.write_text(json.dumps(fc, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    print(f"OK GeoJSON: {path.name} | features={len(features)} | size={path.stat().st_size} bytes")


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    park_features: list[dict] = []

    # 1. OSM: 新竹科學園區 + 中科（台中園區、擴建區、后里七星）
    q = """
    [out:json][timeout:45];
    (
      relation(10351419);
      relation(18292760);
      relation(18292761);
      way(272519550);
    );
    out geom;
    """
    osm = fetch_overpass(q)
    osm_geoms = {el["id"]: osm_element_to_geom(el) for el in osm.get("elements", [])}

    hsp_osm = osm_geoms.get(10351419)
    if hsp_osm and not hsp_osm.is_empty:
        check_tw_bounds(hsp_osm, "hsinchu_osm")
        park_features.append({
            "type": "Feature",
            "properties": {
                "park_id": "hsinchu",
                "name": "新竹科學園區（新竹基地）",
                "source": "OpenStreetMap relation/10351419",
                "official_level": "community_verified_polygon",
                "area_km2": area_km2(hsp_osm),
            },
            "geometry": mapping(hsp_osm.simplify(0.0001, preserve_topology=True)),
        })
    else:
        raise RuntimeError("Failed to build OSM polygon for Hsinchu Science Park")

    ctsp_parts = [g for eid in (18292760, 18292761, 272519550) if (g := osm_geoms.get(eid)) is not None]
    if ctsp_parts:
        ctsp_union = unary_union(ctsp_parts).simplify(0.0001, preserve_topology=True)
        check_tw_bounds(ctsp_union, "central_osm")
        park_features.append({
            "type": "Feature",
            "properties": {
                "park_id": "central",
                "name": "中部科學園區（台中園區／擴建／后里七星）",
                "source": "OpenStreetMap relation/18292760,18292761 + way/272519550",
                "official_level": "community_verified_polygon",
                "area_km2": area_km2(ctsp_union),
            },
            "geometry": mapping(ctsp_union),
        })

    # 2. 北科手繪對照圖層
    manual_shp = WORKSPACE_ROOT / "03. 資料" / "06. 科學園區範圍" / "新竹科學園區範圍(手繪).shp"
    manual_items = read_shp_to_wgs84(manual_shp)
    manual_feats = []
    if manual_items:
        mg = unary_union([g for g, _ in manual_items])
        check_tw_bounds(mg, "hsp_manual")
        manual_feats.append({
            "type": "Feature",
            "properties": {
                "park_id": "hsinchu",
                "name": "新竹科學園區（使用者手繪對照）",
                "source": "03. 資料/06. 科學園區範圍/新竹科學園區範圍(手繪).shp",
                "area_km2": area_km2(mg),
            },
            "geometry": mapping(mg),
        })
    write_geojson(OUT_DIR / "hsp_manual_compare.geojson", manual_feats)

    # 3. 南科官方使用分區（台南園區 + 高雄園區）合併外框
    stsp_parts = []
    stsp_sub = []
    for sub_name in ("台南園區使用分區.shp", "高雄園區使用分區.shp"):
        shp_p = STSP_DIR / sub_name
        if shp_p.exists():
            items = read_shp_to_wgs84(shp_p)
            sub_u = unary_union([g for g, _ in items]).buffer(0.0001).buffer(-0.0001).simplify(0.00015, preserve_topology=True)
            check_tw_bounds(sub_u, sub_name)
            stsp_parts.append(sub_u)
            stsp_sub.append(sub_name)
    if stsp_parts:
        stsp_union = unary_union(stsp_parts)
        park_features.append({
            "type": "Feature",
            "properties": {
                "park_id": "southern",
                "name": "南部科學園區（台南園區＋高雄園區）",
                "source": f"國科會南科管理局官方分區圖 ({', '.join(stsp_sub)})",
                "official_level": "official_agency_polygon",
                "area_km2": area_km2(stsp_union),
            },
            "geometry": mapping(stsp_union),
        })

    write_geojson(OUT_DIR / "science_parks.geojson", park_features)

    # 4. 台灣縣市底圖（輕量簡化）
    county_shp = WORKSPACE_ROOT / "03. 資料" / "03. GIS（shape file）" / "COUNTY_MOI_1140318.shp"
    county_feats = []
    sf = shapefile.Reader(str(county_shp), encoding="utf-8")
    fnames = [f[0] for f in sf.fields[1:]]
    tr = pyproj.Transformer.from_crs(
        pyproj.CRS.from_wkt(county_shp.with_suffix(".prj").read_text(encoding="utf-8", errors="ignore")),
        "EPSG:4326",
        always_xy=True,
    ).transform
    for sr in sf.shapeRecords():
        rec = dict(zip(fnames, sr.record))
        g = shape(sr.shape.__geo_interface__)
        if not g.is_valid:
            g = g.buffer(0)
        g4326 = transform(tr, g).simplify(0.006, preserve_topology=True)
        # 裁切掉過於偏遠的幾何或保留全縣市（Leaflet 會縮放至台灣本島）
        county_feats.append({
            "type": "Feature",
            "properties": {"county": rec.get("COUNTYNAME", ""), "code": rec.get("COUNTYCODE", "")},
            "geometry": mapping(g4326),
        })
    write_geojson(OUT_DIR / "taiwan_counties.geojson", county_feats)

    # 5. 8 座關鍵水庫點位與庫區多邊形
    wra_st = json.loads((REPO_ROOT / "data/recovery/source_probe/wra_stations.json").read_text(encoding="utf-8"))
    st_by_no = {x["StationNo"]: x for x in wra_st.get("Data", [])}
    st_by_name = {x["StationName"]: x for x in wra_st.get("Data", [])}

    fhy_daily = json.loads((REPO_ROOT / "data/automation/20261224/fhy_daily_latest.json").read_text(encoding="utf-8"))
    daily_by_no = {x["StationNo"]: x for x in fhy_daily.get("Data", [])}
    daily_update_time = fhy_daily.get("UpdataTime", "")

    audit_scan = json.loads((REPO_ROOT / "data/automation/20261224/data_contract_audit_scan.json").read_text(encoding="utf-8"))
    audit_by_name = {x["reservoir_name"]: x for x in audit_scan.get("reservoirs_summary", [])}
    jump_cnt_by_name: dict[str, int] = {}
    for j in audit_scan.get("single_day_jumps", []):
        nm = j["reservoir_name"]
        jump_cnt_by_name[nm] = jump_cnt_by_name.get(nm, 0) + 1

    # 從 PostGIS 取既有庫區多邊形
    db_sql = """
    SELECT COALESCE(json_agg(json_build_object(
      'reservoir_id', r.reservoir_id,
      'reservoir_name', r.reservoir_name,
      'geojson', ST_AsGeoJSON(ST_SimplifyPreserveTopology(r.boundary_geom, 0.0005))::json
    )), '[]'::json)
    FROM public.reservoirs r
    WHERE r.boundary_geom IS NOT NULL
      AND r.reservoir_name IN ('寶山第二水庫','寶山水庫','永和山水庫','鯉魚潭水庫','德基水庫','曾文水庫','烏山頭水庫','南化水庫');
    """
    proc = subprocess.run(
        ["docker", "exec", "-i", "thesis-recovery-db-1", "psql", "-U", "thesis", "-d", "thesis_recovery", "-t", "-A"],
        input=db_sql, text=True, encoding="utf-8", capture_output=True, timeout=30
    )
    raw = proc.stdout.strip()
    poly_rows = json.loads(raw[raw.find("["):raw.rfind("]") + 1]) if "[" in raw else []
    poly_by_id = {x["reservoir_id"]: x["geojson"] for x in poly_rows}

    res_pts = []
    res_polys = []
    for meta in KEY_RESERVOIRS:
        st = st_by_no.get(meta["station_no"]) or st_by_name.get(meta["name"]) or {}
        d_info = daily_by_no.get(st.get("StationNo", meta["station_no"])) or {}
        audit = audit_by_name.get(meta["name"]) or {}
        pt = st.get("Point") or {}
        lon, lat = pt.get("Longitude"), pt.get("Latitude")
        if (lon is None or lat is None) and meta["reservoir_id"] in poly_by_id:
            c = shape(poly_by_id[meta["reservoir_id"]]).centroid
            lon, lat = c.x, c.y
        if lon is None or lat is None:
            print(f"WARN: No coordinate for {meta['name']}")
            continue
        check_tw_bounds(Point(lon, lat), meta["name"])
        props = {
            **meta,
            "station_no": st.get("StationNo", meta["station_no"]),
            "lon": round(float(lon), 5),
            "lat": round(float(lat), 5),
            "latest_date": (d_info.get("Time") or "")[:10] or None,
            "latest_storage_pct": d_info.get("PercentageOfStorage"),
            "latest_effective_storage": d_info.get("EffectiveStorage"),
            "latest_effective_capacity": d_info.get("EffectiveCapacity") or st.get("EffectiveCapacity"),
            "wra_update_time": daily_update_time,
            "db_rows": audit.get("rows"),
            "db_obs_mismatch": audit.get("obs_date_mismatch"),
            "db_out_of_range": audit.get("out_of_range"),
            "db_single_day_jumps": jump_cnt_by_name.get(meta["name"], 0),
            "db_lt30_days": audit.get("lt30_days"),
            "db_min_storage": audit.get("min_storage"),
        }
        res_pts.append({"type": "Feature", "properties": props, "geometry": {"type": "Point", "coordinates": [props["lon"], props["lat"]]}})
        if meta["reservoir_id"] in poly_by_id:
            res_polys.append({"type": "Feature", "properties": props, "geometry": poly_by_id[meta["reservoir_id"]]})

    write_geojson(OUT_DIR / "key_reservoirs.geojson", res_pts)
    write_geojson(OUT_DIR / "key_reservoir_polygons.geojson", res_polys)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
