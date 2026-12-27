# -*- coding: utf-8 -*-
"""
Phase 0 氣象站配對定案腳本：
結合 `CWA_Station_List.csv`（891 站）、`110年度全臺839子集水區範圍圖_UTF8.shp`（若有匹配）與
`key_reservoirs.geojson`，為北／中／南三大科學園區 8 座關鍵水庫鎖定 CWA CODiS 測站清單，
產出正式設定檔 `config/parks_config.json` 與 `data/gis_phase0/selected_cwa_stations.geojson`。
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = REPO_ROOT.parent
GIS_DIR = REPO_ROOT / "data" / "gis_phase0"
CONFIG_PATH = REPO_ROOT / "config" / "parks_config.json"
STATION_CSV = WORKSPACE_ROOT / "03. 資料" / "08. 氣溫資料" / "CWA_Station_List.csv"

# 竹科（寶二）已通過前期稽核鎖定之核心 5 站 + 2 新站觀察名單
LOCKED_HSINCHU_CORE = ["C0D580", "C0D550", "72D080", "C1D410", "C1D420"]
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
            "lon": round(lon, 5),
            "lat": round(lat, 5),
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


def main() -> int:
    stations = load_cwa_stations()
    st_map = {s["stno"]: s for s in stations}
    res_fc = json.loads((GIS_DIR / "key_reservoirs.geojson").read_text(encoding="utf-8"))
    res_list = [f["properties"] for f in res_fc["features"]]

    parks_meta = {
        "hsinchu": {
            "park_id": "hsinchu",
            "park_name": "新竹科學園區（北科）",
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

        if res["reservoir_id"] == 23:
            # 寶山第二水庫：強制沿用已稽核之 5 核心站 + 2 觀察站
            for code in LOCKED_HSINCHU_CORE + LOCKED_HSINCHU_WATCH:
                s = st_map.get(code)
                if not s:
                    continue
                d_km = round(haversine_km(rlon, rlat, s["lon"], s["lat"]), 2)
                role = "locked_core_gold" if code in LOCKED_HSINCHU_CORE else "new_station_watch"
                rec = {**s, "distance_km": d_km, "pair_role": role, "data_source_contract": "CWA CODiS 網頁品管檔（Gold）"}
                paired.append(rec)
                selected_features_by_key[(code, res["name"])] = rec
        else:
            # 其他 7 座水庫：篩選 active 且設站 <= 2015 年，25 km 內依距離排序挑最多 3 氣象全項站 + 2 雨量站
            cands = []
            for s in stations:
                if not s["active"] or s["opened_year"] is None or s["opened_year"] > 2015:
                    continue
                if "雷達" in s["stname"]:
                    continue
                d_km = haversine_km(rlon, rlat, s["lon"], s["lat"])
                if d_km <= 25.0:
                    cands.append((d_km, s))
            cands.sort(key=lambda x: x[0])
            full_picks = [(d, s) for d, s in cands if s["station_class"] == "weather_full"][:3]
            rain_picks = [(d, s) for d, s in cands if s["station_class"] == "rain_only"][:2]
            for d_km, s in sorted(full_picks + rain_picks, key=lambda x: x[0]):
                rec = {
                    **s,
                    "distance_km": round(d_km, 2),
                    "pair_role": "candidate_phase_b",
                    "data_source_contract": "CWA CODiS 網頁品管檔（待下載稽核）",
                }
                paired.append(rec)
                selected_features_by_key[(s["stno"], res["name"])] = rec

        parks_meta[pid]["reservoirs"].append({
            **res,
            "paired_cwa_stations": paired,
        })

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
