"""Boundary inputs and conservative coverage geometry for the 3900 MHz grid."""

import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import shapefile
import shapely
from pyproj import Geod, Transformer
from shapely.geometry import Point, Polygon, shape


BAND = "3900"
SEARCH_RADIUS_KM = 300
RESERVE_KM = 10
# EPSG:3347's minimum LCC point scale is about 0.970. Use a lower bound.
MIN_SCALE = 0.96
BUFFER_QUADRANT_SEGMENTS = 48
LAT_LIMITS = (41, 90)
LON_LIMITS = (-141, -45)
FIELDS = ("search_id", "band", "latitude", "longitude", "radius_km")
GRID_PATH = Path("config/search_grid_3900.csv")
PR_CODES = frozenset("10 11 12 13 24 35 46 47 48 59 60 61 62".split())
PROJECT = Transformer.from_crs(4326, 3347, always_xy=True)
UNPROJECT = Transformer.from_crs(3347, 4326, always_xy=True)
EQUAL_AREA = Transformer.from_crs(3347, 6931, always_xy=True)
GEOD = Geod(ellps="WGS84")


def polygons(geometry):
    if geometry.geom_type == "Polygon" and not geometry.is_empty:
        yield geometry
    elif hasattr(geometry, "geoms"):
        for part in geometry.geoms:
            yield from polygons(part)


def valid_area(geometry):
    return shapely.union_all(list(polygons(shapely.make_valid(geometry))))


@dataclass(frozen=True)
class Boundaries:
    provinces: dict
    tier5: object
    target: object
    tier5_count: int


def load_statcan(statcan_path):
    data = json.loads(statcan_path.read_text(encoding="utf-8-sig"))
    if data.get("spatialReference", {}).get("wkid") != 3347 or data.get("exceededTransferLimit"):
        raise ValueError("Expected the complete Statistics Canada layer in EPSG:3347.")
    provinces = {}
    for feature in data["features"]:
        code = feature["attributes"]["PRUID"]
        name = feature["attributes"]["PRNAME"]
        rings = feature["geometry"]["rings"]
        # Esri's exterior and interior ring conventions match the shapefile format.
        polygon = shape(shapefile.Shape(shapeType=shapefile.POLYGON, points=[p for r in rings for p in r],
                                      parts=list(_ring_offsets(rings))).__geo_interface__)
        if code in provinces:
            raise ValueError(f"Duplicate Statistics Canada jurisdiction {code}.")
        provinces[code] = (name, valid_area(polygon))
    if provinces.keys() != PR_CODES or any(geometry.is_empty for _, geometry in provinces.values()):
        raise ValueError("Expected nonempty data for all 13 Statistics Canada jurisdictions.")
    return provinces


def load_boundaries(statcan_path, ised_path):
    provinces = load_statcan(statcan_path)
    with ZipFile(ised_path) as archive:
        member, = [name for name in archive.namelist() if Path(name).name.startswith("Tier5_Niveau5_2021 ")]
        root = ElementTree.fromstring(archive.read(member))
    placemarks = root.findall(".//{*}Placemark")
    areas = [_kml_area(placemark) for placemark in placemarks if placemark.findall(".//{*}Polygon")]
    if len(areas) != 654 or any(area.is_empty for area in areas):
        raise ValueError(f"Expected 654 nonempty ISED Tier 5 polygons, found {len(areas)} service areas.")
    tier5 = shapely.union_all(areas)
    target = shapely.union_all([tier5, *(geometry for _, geometry in provinces.values())])
    return Boundaries(provinces, tier5, target, len(areas))


def _ring_offsets(rings):
    offset = 0
    for ring in rings:
        yield offset
        offset += len(ring)


def _kml_ring(element):
    return [tuple(map(float, token.split(",")[:2])) for token in element.text.split()]


def _kml_area(placemark):
    parts = []
    for element in placemark.findall(".//{*}Polygon"):
        shell = _kml_ring(element.find("{*}outerBoundaryIs//{*}coordinates"))
        holes = [_kml_ring(ring) for ring in element.findall("{*}innerBoundaryIs//{*}coordinates")]
        geographic = Polygon(shell, holes)
        # Preserve long edges through reprojection. At Canadian latitudes, 0.01° is at most 1.12 km.
        dense = shapely.segmentize(geographic, 0.01)
        parts.append(valid_area(shapely.transform(dense, PROJECT.transform, interleaved=False)))
    return shapely.union_all(parts)


@dataclass(frozen=True, order=True)
class Location:
    latitude: float
    longitude: float
    radius_km: int = SEARCH_RADIUS_KM

    @property
    def search_id(self):
        lat = round(self.latitude * 1_000_000)
        lon = round(-self.longitude * 1_000_000)
        return f"{BAND}-N{lat:08d}-W{lon:09d}-R{self.radius_km:03d}"

    @property
    def xy(self):
        return PROJECT.transform(self.longitude, self.latitude)

    @classmethod
    def from_xy(cls, x, y):
        longitude, latitude = UNPROJECT.transform(x, y)
        latitude = min(max(latitude, LAT_LIMITS[0]), LAT_LIMITS[1])
        longitude = min(max(longitude, LON_LIMITS[0]), LON_LIMITS[1])
        return cls(round(latitude, 6), round(longitude, 6))

    def inner_disk(self, reserve_km=RESERVE_KM):
        radius = (self.radius_km - reserve_km) * 1000 * MIN_SCALE
        if radius <= 0:
            raise ValueError("The radius must exceed the coverage reserve.")
        return Point(self.xy).buffer(radius, quad_segs=BUFFER_QUADRANT_SEGMENTS)


def write_grid(path, locations):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(FIELDS)
        for location in sorted(locations):
            writer.writerow((location.search_id, BAND, f"{location.latitude:.6f}",
                             f"{location.longitude:.6f}", location.radius_km))


def read_grid(path):
    locations = []
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("Unexpected grid CSV header.")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Incorrect number of columns at line {reader.line_num}.")
            if not all(re.fullmatch(r"-?\d+(?:\.\d{1,6})?", row[key]) for key in ("latitude", "longitude")):
                raise ValueError(f"Invalid coordinate precision at line {reader.line_num}.")
            location = Location(float(row["latitude"]), float(row["longitude"]), int(row["radius_km"]))
            if (row["band"] != BAND or not LAT_LIMITS[0] <= location.latitude <= LAT_LIMITS[1]
                    or not LON_LIMITS[0] <= location.longitude <= LON_LIMITS[1]
                    or not RESERVE_KM < location.radius_km <= SEARCH_RADIUS_KM
                    or row["search_id"] != location.search_id):
                raise ValueError(f"Out-of-scope or inconsistent search at line {reader.line_num}.")
            locations.append(location)
    if not locations or len(set(locations)) != len(locations):
        raise ValueError("Expected a nonempty grid with unique searches.")
    return locations


def area_km2(geometry):
    return shapely.transform(geometry, EQUAL_AREA.transform, interleaved=False).area / 1_000_000
