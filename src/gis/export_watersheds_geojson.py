"""Export official reservoir and diversion weir catchments as compact WGS84 GeoJSON."""
import io
import json
import zipfile
from pathlib import Path

import shapefile
from pyproj import Transformer
from shapely.geometry import mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

try:
    from shapely import transform
    from inspect import signature
    if "interleaved" not in signature(transform).parameters:
        raise ImportError
except ImportError:
    from shapely.ops import transform as transform_xy

    def project_geometry(geom, project):
        return transform_xy(project, geom)
else:
    def project_geometry(geom, project):
        return transform(geom, project, interleaved=False)

SOURCE = Path(r"D:\master_thesis\03. 資料\05. 集水區\RESERVOIR.zip")
OUTPUT = Path(__file__).resolve().parents[2] / "data/gis_phase0/reservoir_watersheds.geojson"
RESERVOIRS = (
    (23, "hsinchu", ("寶山第二水庫", "寶山第二水庫(上坪堰)")),
    (22, "hsinchu", ("寶山水庫",)),
    (49, "hsinchu", ("永和山水庫", "永和山水庫(田美攔河堰)")),
    (106, "central", ("鯉魚潭水庫", "士林攔河堰")),
    (30, "central", ("德基水庫",)),
    (39, "southern", ("曾文水庫",)),
    (56, "southern", ("烏山頭水庫",)),
    (12, "southern", ("南化水庫", "甲仙攔河堰")),
)


def read_source():
    wanted = {name for _, _, names in RESERVOIRS for name in names}
    rows = {}
    with zipfile.ZipFile(SOURCE, "r") as archive:
        streams = {
            ext: io.BytesIO(archive.read(f"reservoir.{ext}"))
            for ext in ("shp", "shx", "dbf")
        }
        with shapefile.Reader(**streams, encoding="utf-8") as reader:
            for item in reader.iterShapeRecords():
                record = item.record
                name = record["Name"].strip()
                if name not in wanted:
                    continue
                geom = shape(item.shape.__geo_interface__)
                if not geom.is_valid:
                    geom = geom.buffer(0)
                if geom.is_empty or not geom.is_valid:
                    raise ValueError(f"Invalid source geometry for {name}")
                rows.setdefault(name, []).append((
                    (record["UNIT"] or "").strip(),
                    (record["NOTE"] or "").strip(),
                    geom,
                ))
    missing = wanted - rows.keys()
    if missing:
        raise ValueError(f"Missing official names: {sorted(missing)}")
    return rows


def properties(rid, park, names, parts, area):
    notes = dict.fromkeys(note for _, note, _ in parts if note)
    return {
        "reservoir_id": rid,
        "park_id": park,
        "name": names[0],
        "official_names": "＋".join(names),
        "area_km2": round(area / 1e6, 2),
        "unit": next((unit for unit, _, _ in parts if unit), ""),
        "note": "；".join(notes)[:90],
        "source_system": "經濟部水利署 水利空間資訊服務平台",
        "source_dataset": "水庫集水區圖資 (RESERVOIR.shp)",
        "build_date": "2023-05-05",
        "source_url": "https://gic.wra.gov.tw/gis/gic/API/Google/DownLoad.aspx?fname=RESERVOIR&filetype=SHP",
    }


def rounded_ring(ring):
    points = []
    for x, y in ring.coords:
        point = (round(x, 4), round(y, 4))
        if not points or points[-1] != point:
            points.append(point)
    if not points:
        raise ValueError("Empty ring")
    if points[-1] != points[0]:
        points.append(points[0])
    if len(set(points)) < 3:
        raise ValueError("Ring collapsed after rounding")
    return points


def rounded_geometry(geom):
    multi = geom.geom_type == "MultiPolygon"
    polygons = []
    for polygon in geom.geoms if multi else [geom]:
        polygon = orient(polygon, sign=1.0)
        polygons.append([rounded_ring(r) for r in (polygon.exterior, *polygon.interiors)])
    result = shape({"type": geom.geom_type, "coordinates": polygons if multi else polygons[0]})
    return result


def compact(geom, tolerance):
    simplified = geom.simplify(tolerance, preserve_topology=True)
    try:
        result = rounded_geometry(simplified)
        if not result.is_valid:
            result = rounded_geometry(result.buffer(0))
        if not result.is_empty and result.is_valid:
            return mapping(result)
    except ValueError:
        pass  # A small ring collapsed on the four-decimal grid.
    if simplified.is_empty or not simplified.is_valid:
        raise ValueError("Invalid simplified watershed")
    return mapping(simplified)


def main():
    rows = read_source()
    project = Transformer.from_crs(3826, 4326, always_xy=True).transform
    features = []
    geometries = []
    for rid, park, names in RESERVOIRS:
        parts = [row for name in names for row in rows[name]]
        merged = unary_union([geom for _, _, geom in parts])
        props = properties(rid, park, names, parts, merged.area)
        features.append({"type": "Feature", "properties": props})
        geometries.append(project_geometry(merged, project))

    for tolerance in (0.0018, 0.0022, 0.0028, 0.0034, 0.004, 0.005, 0.006):
        for feature, geom in zip(features, geometries):
            feature["geometry"] = compact(geom, tolerance)
        payload = json.dumps({"type": "FeatureCollection", "features": features},
                             ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(payload) < 45000:
            break
    else:
        raise ValueError("GeoJSON must be smaller than 45 KB")
    OUTPUT.write_bytes(payload)
    print(OUTPUT, len(payload), "bytes", "tolerance", tolerance)
    for feature in features:
        print(feature["properties"], feature["geometry"]["type"])


if __name__ == "__main__":
    main()
