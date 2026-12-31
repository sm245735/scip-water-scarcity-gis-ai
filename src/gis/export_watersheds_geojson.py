"""Export selected official subwatersheds as compact WGS84 GeoJSON."""
import json
from pathlib import Path

import shapefile
from pyproj import Transformer
from shapely.geometry import mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import transform, unary_union

SOURCE = Path(r"D:\master_thesis\03. 資料\05. 集水區\110年度全臺839子集水區範圍圖_UTF8\110年度全臺839子集水區範圍圖_UTF8.shp")
OUTPUT = Path(__file__).resolve().parents[2] / "data/gis_phase0/reservoir_watersheds.geojson"
RESERVOIRS = (
    (23, "hsinchu", "寶山第二水庫", (1340007,)),
    (22, "hsinchu", "寶山水庫", (1300015,)),
    (49, "hsinchu", "永和山水庫", (1340013,)),
    (106, "central", "鯉魚潭水庫", (1400016,)),
    (30, "central", "德基水庫", (1420013,)),
    (39, "southern", "曾文水庫", (1630013, 1630015, 1630019)),
    (56, "southern", "烏山頭水庫", (1630023,)),
    (12, "southern", "南化水庫", (1630012,)),
)


def read_source():
    wanted = {ws for *_, ids in RESERVOIRS for ws in ids}
    rows = {}
    with shapefile.Reader(str(SOURCE), encoding="utf-8") as reader:
        for index, record in enumerate(reader.iterRecords()):
            ws = int(record["WS_ID"])
            if ws in wanted:
                if ws in rows:
                    raise ValueError(f"Duplicate WS_ID {ws}")
                geom = shape(reader.shape(getattr(record, "oid", index)).__geo_interface__)
                rows[ws] = (record["BASIN_NAME"], record["WS_NAME"], geom)
    if wanted - rows.keys():
        raise ValueError(f"Missing WS_IDs {wanted - rows.keys()}")
    return rows


def rounded_ring(ring):
    points = []
    for x, y in ring.coords:
        point = (round(x, 4), round(y, 4))
        if not points or points[-1] != point:
            points.append(point)
    if points[-1] != points[0]:
        points.append(points[0])
    if len(set(points)) < 3:
        raise ValueError("Ring collapsed after rounding")
    return points


def compact(geom, tolerance):
    geom = geom.simplify(tolerance, preserve_topology=True)
    multi = geom.geom_type == "MultiPolygon"
    polygons = []
    for polygon in geom.geoms if multi else [geom]:
        polygon = orient(polygon, sign=1.0)
        polygons.append([rounded_ring(r) for r in (polygon.exterior, *polygon.interiors)])
    result = shape({"type": geom.geom_type, "coordinates": polygons if multi else polygons[0]})
    if result.is_empty or not result.is_valid:
        raise ValueError("Invalid geometry after rounding")
    return mapping(result)


def main():
    rows = read_source()
    project = Transformer.from_crs(3826, 4326, always_xy=True).transform
    features = []
    geometries = []
    for rid, park, name, ids in RESERVOIRS:
        merged = unary_union([rows[i][2] for i in ids])
        props = {
            "reservoir_id": rid, "park_id": park, "name": name,
            "basin_name": rows[ids[0]][0],
            "ws_name": "＋".join(rows[i][1] for i in ids),
            "area_km2": round(merged.area / 1e6, 2),
        }
        features.append({"type": "Feature", "properties": props})
        geometries.append(transform(project, merged))

    for step in range(12, 31):
        for feature, geom in zip(features, geometries):
            feature["geometry"] = compact(geom, step / 10000)
        payload = json.dumps({"type": "FeatureCollection", "features": features},
                             ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(payload) < 35000:
            break
    else:
        raise ValueError("GeoJSON exceeds 35 KB")
    OUTPUT.write_bytes(payload)
    print(OUTPUT, len(payload), "bytes", "tolerance", step / 10000)
    for feature in features:
        print(feature["properties"], feature["geometry"]["type"])


if __name__ == "__main__":
    main()
