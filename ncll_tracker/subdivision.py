"""Conservative WGS84 coverage validation for overflowing circular searches."""

import math

from shapely import union_all
from shapely.geometry import Point

from ncll_tracker.grid_geometry import GEOD, LAT_LIMITS, LON_LIMITS, Location, polygons


QUAD_SEGMENTS = 48


def planar_offset(parent, child):
    bearing, _, distance = GEOD.inv(parent.longitude, parent.latitude, child.longitude, child.latitude)
    angle = math.radians(bearing)
    return distance * math.sin(angle), distance * math.cos(angle)


def _centre(parent, x, y, radius):
    bearing = math.degrees(math.atan2(x, y))
    lon, lat, _ = GEOD.fwd(parent.longitude, parent.latitude, bearing, math.hypot(x, y))
    return Location(round(min(max(lat, LAT_LIMITS[0]), LAT_LIMITS[1]), 6),
                    round(min(max(lon, LON_LIMITS[0]), LON_LIMITS[1]), 6), radius)


def uncovered(parent, children):
    """Outer parent minus inscribed, reserve-reduced child disks in the parent plane."""
    parent_metres = parent.radius_km * 1000
    # At this scale the WGS84 inverse AEQD maps a planar path to a path of
    # no greater length. Use the actual submitted, rounded child coordinates.
    outer = Point(0, 0).buffer((parent_metres + 0.1) / math.cos(math.pi / (4 * QUAD_SEGMENTS)),
                                quad_segs=QUAD_SEGMENTS)
    reserve = max(250, 0.015 * parent_metres)
    footprints = []
    for child in children:
        if not (LAT_LIMITS[0] <= child.latitude <= LAT_LIMITS[1]
                and LON_LIMITS[0] <= child.longitude <= LON_LIMITS[1]
                and 0 < child.radius_km < parent.radius_km
                and child.latitude == round(child.latitude, 6) and child.longitude == round(child.longitude, 6)):
            raise ValueError("Child search exceeds the geographic, precision, or radius constraints.")
        if child.radius_km * 1000 > reserve:
            footprints.append(Point(planar_offset(parent, child)).buffer(child.radius_km * 1000 - reserve,
                                                                         quad_segs=QUAD_SEGMENTS))
    return outer.difference(union_all(footprints))


def subdivide(parent):
    """Return smaller circles and a persisted proof, or report unresolved geometry."""
    half = parent.radius_km * 500
    max_radius = parent.radius_km - 1
    if max_radius < 1:
        return [], {"valid": False, "uncovered_km2": uncovered(parent, []).area / 1_000_000,
                    "reason": "No smaller positive integer radius is available."}
    start_radius = min(max_radius, math.ceil(parent.radius_km * 0.75))
    best_gap = uncovered(parent, [])
    for radius in sorted({start_radius, min(max_radius, math.ceil(parent.radius_km * 0.9)), max_radius}):
        children = list(dict.fromkeys(_centre(parent, x, y, radius)
                                      for x, y in ((-half, -half), (half, -half), (-half, half), (half, half))))
        gap = uncovered(parent, children)
        for _ in range(8):
            if gap.is_empty:
                break
            part = max(polygons(gap), key=lambda item: (item.area, item.bounds))
            additional = _centre(parent, *part.representative_point().coords[0], radius)
            if additional in children:
                break
            repaired = uncovered(parent, [*children, additional])
            if repaired.area >= gap.area:
                break
            children.append(additional)
            gap = repaired
        if gap.is_empty:
            return children, {"valid": True, "uncovered_km2": 0,
                              "reserve_m": max(250, 15 * parent.radius_km), "child_count": len(children)}
        if gap.area < best_gap.area:
            best_gap = gap
    return [], {"valid": False, "uncovered_km2": best_gap.area / 1_000_000,
                "bounds_parent_aeqd_m": list(best_gap.bounds),
                "reason": "Smaller permitted circles could not certify coverage of the full parent disk."}
