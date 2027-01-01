# -*- coding: utf-8 -*-
"""
Phase 0 氣象站配對定案腳本：
結合 `CWA_Station_List.csv`（891 站）、`RESERVOIR.zip` 官方集水區與
`key_reservoirs.geojson`，為北／中／南三大科學園區 8 座關鍵水庫鎖定 CWA CODiS 測站清單，
產出正式設定檔 `config/parks_config.json` 與 `data/gis_phase0/selected_cwa_stations.geojson`。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import zipfile
from pathlib import Path
from typing import Any

from pyproj import Transformer
from shapely.geometry import Point, shape
from shapely.ops import transform, unary_union

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
GIS_DIR = REPO_ROOT / "data" / "gis_phase0"
CONFIG_PATH = REPO_ROOT / "config" / "parks_config.json"
STATION_CSV = WORKSPACE_ROOT / "03. 資料" / "08. 氣溫資料" / "CWA_Station_List.csv"

# 竹科（寶二）已通過前期稽核鎖定之核心 5 站 + 2 新站觀察名單
LOCKED_HSINCHU_CORE = ["72D080", "C0D550", "C0D580", "C1D410", "C1D420"]
LOCKED_HSINCHU_WATCH = ["C0D760", "C2D790"]


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def parse_start_year(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    for sep in ("/", "-"):
        if sep in s:
            try:
                return int(s.split(sep)[0])
            except ValueError:
                return None
    return None


def classify_station(stno: str, st_type: str) -> str:
    # 依 CWA 站碼慣例：C1/O1/U1 多為純雨量站；C0/72/46 多為氣象或農業全項站
    if stno.startswith("C1") or "雨量" in (st_type or ""):
        return "rain_only"
    return "weather_full"


def load_cwa_stations() -> list[dict[str, Any]]:
    rows = []
    for enc in ("utf-8-sig", "utf-8", "cp950"):
        try:
            with STATION_CSV.open("r", encoding=enc, newline="") as f:
                raw_rows = list(csv.DictReader(f))
            break
        except UnicodeDecodeError:
            continue
    else:
        raise RuntimeError("Cannot decode CWA_Station_List.csv")

    for r in raw_rows:
        try:
            lat = float(str(r.get("latitude", "")).strip())
            lon = float(str(r.get("longitude", "")).strip())
        except ValueError:
            continue
        stno = str(r.get("stno", "")).strip()
        if not stno or stno.endswith("雷達"):
            continue
        st_out = str(r.get("st_outdt", "")).strip()
        is_out = str(r.get("is_out", "")).strip().lower() in {"1", "true", "y", "yes"} or bool(st_out)
        rows.append({
            "stno": stno,
            "stname": str(r.get("stname", "")).strip(),
            "lon": lon,
            "lat": lat,
            "height": str(r.get("height", "")).strip(),
            "city": str(r.get("city", "")).strip(),
            "opened": str(r.get("st_crtdt", "")).strip(),
            "opened_year": parse_start_year(r.get("st_crtdt", "")),
            "closed": st_out,
            "active": not is_out,
            "st_type": str(r.get("st_type", "")).strip(),
            "station_class": classify_station(stno, str(r.get("st_type", ""))),
        })
    return rows


WATERSHED_ZIP = WORKSPACE_ROOT / "03. 資料" / "05. 集水區" / "RESERVOIR.zip"
WATERSHED_NAMES = {
    23: ("寶山第二水庫", "寶山第二水庫(上坪堰)"),
    22: ("寶山水庫",),
    49: ("永和山水庫", "永和山水庫(田美攔河堰)"),
    106: ("鯉魚潭水庫", "士林攔河堰"),
    30: ("德基水庫",),
    39: ("曾文水庫",),
    56: ("烏山頭水庫",),
    12: ("南化水庫", "甲仙攔河堰"),
}


def load_watersheds(project: Transformer) -> dict[int, Any]:
    """優先使用未簡化的官方 EPSG:3826 圖資，僅在 ZIP 缺失時改用 GeoJSON。"""
    try:
        source = zipfile.ZipFile(WATERSHED_ZIP, "r")
    except FileNotFoundError:
        path = GIS_DIR / "reservoir_watersheds.geojson"
        features = json.loads(path.read_text(encoding="utf-8"))["features"]
        return {
            int(f["properties"]["reservoir_id"]): transform(project.transform, shape(f["geometry"]))
            for f in features
        }

    parts = {name: [] for names in WATERSHED_NAMES.values() for name in names}
    with source:
        import shapefile

        streams = {
            ext: io.BytesIO(source.read(f"reservoir.{ext}"))
            for ext in ("shp", "shx", "dbf")
        }
        with shapefile.Reader(**streams, encoding="utf-8") as reader:
            for item in reader.iterShapeRecords():
                name = item.record["Name"].strip()
                if name not in parts:
                    continue
                geom = shape(item.shape.__geo_interface__)
                if not geom.is_valid:
                    geom = geom.buffer(0)
                if geom.is_empty or not geom.is_valid:
                    raise ValueError(f"Invalid source geometry for {name}")
                parts[name].append(geom)

    missing = [name for name, polygons in parts.items() if not polygons]
    if missing:
        raise ValueError(f"Missing official names: {missing}")
    return {
        rid: unary_union([geom for name in names for geom in parts[name]])
        for rid, names in WATERSHED_NAMES.items()
    }


def select_stations(rid: int, inside: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if rid == 23:
        by_code = {s["stno"]: s for s in inside}
        return [by_code[c] for c in LOCKED_HSINCHU_CORE + LOCKED_HSINCHU_WATCH if c in by_code]

    ranked = sorted(
        (s for s in inside if s["opened_year"] is not None),
        key=lambda s: (s["opened_year"], s["stno"]),
    )
    long_term = [s for s in ranked if s["opened_year"] <= 2015]
    if len(long_term) >= 3:
        return long_term[:4]
    historical = [s for s in ranked if s["opened_year"] <= 2020]
    return (historical or ranked)[:4]


def main() -> int:
    project = Transformer.from_crs("EPSG:4326", "EPSG:3826", always_xy=True)
    watersheds = load_watersheds(project)
    candidates = [
        (s, Point(*project.transform(s["lon"], s["lat"])))
        for s in load_cwa_stations()
        if s["active"] and "雷達" not in s["stname"]
    ]
    res_fc = json.loads((GIS_DIR / "key_reservoirs.geojson").read_text(encoding="utf-8"))
    res_list = [f["properties"] for f in res_fc["features"]]

    parks_meta = {
        "hsinchu": {
            "park_id": "hsinchu",
            "park_name": "新竹科學園區（竹科）",
            "phase": "Phase A（論文深度實證核心：完整 10 年 CODiS 氣象＋v3 LSTM 精準機率＋5×5 風險矩陣）",
            "polygon_source": "OpenStreetMap relation/10351419（附本機手繪 SHP 對照圖層）",
            "primary_reservoir_id": 23,
            "reservoirs": [],
        },
        "central": {
            "park_id": "central",
            "park_name": "中部科學園區（中科）",
            "phase": "Phase A（即時日報＋CQD 週基準＋全台預警＋mcode 5×5）；Phase B 升級完整 LSTM",
            "polygon_source": "OpenStreetMap relation/18292760,18292761 + way/272519550",
            "primary_reservoir_id": 106,
            "reservoirs": [],
        },
        "southern": {
            "park_id": "southern",
            "park_name": "南部科學園區（南科）",
            "phase": "Phase A（即時日報＋CQD 週基準＋全台預警＋mcode 5×5）；Phase B 升級完整 LSTM",
            "polygon_source": "國科會南科管理局官方分區圖（台南園區＋高雄園區合併外框）",
            "primary_reservoir_id": 39,
            "reservoirs": [],
        },
    }

    selected_features_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for res in res_list:
        pid = res["park_id"]
        rlon, rlat = float(res["lon"]), float(res["lat"])
        paired: list[dict[str, Any]] = []

        rid = res["reservoir_id"]
        geom = watersheds[rid]
        inside = [s for s, pt in candidates if geom.contains(pt)]
        for s in select_stations(rid, inside):
            code = s["stno"]
            role = "watershed_inside_official"
            contract = "CWA CODiS 網頁品管檔（待下載稽核）"
            if rid == 23:
                role = "locked_core_gold" if code in LOCKED_HSINCHU_CORE else "new_station_watch"
                contract = "CWA CODiS 網頁品管檔（Gold）"
            rec = {
                **s,
                "distance_km": round(haversine_km(rlon, rlat, s["lon"], s["lat"]), 2),
                "watershed_relation": "集水區內",
                "pair_role": role,
                "data_source_contract": contract,
            }
            paired.append(rec)
            selected_features_by_key[(code, res["name"])] = rec

        reservoir = {**res, "paired_cwa_stations": paired}
        if rid == 22 and not inside:
            reservoir["shared_watershed_note"] = (
                "直接集水區（3.03 km²）內無氣象測站；與寶山第二水庫共用頭前溪上坪攔河堰（229.95 km²）引水。"
            )
        parks_meta[pid]["reservoirs"].append(reservoir)

    # 去重產出測站 GeoJSON（同站服務多水庫時合併 reservoir 清單）
    by_stno: dict[str, dict[str, Any]] = {}
    for (stno, rname), rec in selected_features_by_key.items():
        if stno not in by_stno:
            by_stno[stno] = {**rec, "serves_reservoirs": [rname]}
        elif rname not in by_stno[stno]["serves_reservoirs"]:
            by_stno[stno]["serves_reservoirs"].append(rname)

    st_features = [
        {
            "type": "Feature",
            "properties": v,
            "geometry": {"type": "Point", "coordinates": [v["lon"], v["lat"]]},
        }
        for v in sorted(by_stno.values(), key=lambda x: x["stno"])
    ]
    st_out = GIS_DIR / "selected_cwa_stations.geojson"
    st_out.write_text(
        json.dumps({"type": "FeatureCollection", "features": st_features}, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )

    config = {
        "schema_version": "phase0_2026-12-26",
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(),
        "crs": "EPSG:4326",
        "data_contract": "DATA_CONTRACT.md",
        "thesis_spec": "THESIS_SPEC.md",
        "station_list_source": "03. 資料/08. 氣溫資料/CWA_Station_List.csv (891 stations)",
        "gis_layers": {
            "science_parks": "data/gis_phase0/science_parks.geojson",
            "hsp_manual_compare": "data/gis_phase0/hsp_manual_compare.geojson",
            "taiwan_counties": "data/gis_phase0/taiwan_counties.geojson",
            "key_reservoirs": "data/gis_phase0/key_reservoirs.geojson",
            "key_reservoir_polygons": "data/gis_phase0/key_reservoir_polygons.geojson",
            "reservoir_watersheds": "data/gis_phase0/reservoir_watersheds.geojson",
            "selected_cwa_stations": "data/gis_phase0/selected_cwa_stations.geojson",
        },
        "parks": list(parks_meta.values()),
    }
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    print(f"OK parks_config.json | unique_cwa_stations={len(st_features)}")
    for p in config["parks"]:
        print(f"\n=== {p['park_name']} ({p['park_id']}) ===")
        for r in p["reservoirs"]:
            codes = [f"{s['stno']}({s['stname']},{s['station_class']},{s['distance_km']}km)" for s in r["paired_cwa_stations"]]
            print(f"  {r['name']} [{r['station_no']}] latest={r['latest_storage_pct']}% -> {', '.join(codes)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
