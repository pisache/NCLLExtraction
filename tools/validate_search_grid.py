"""Validate and optionally plot the 3900 MHz search grid against both boundary sources."""

import argparse
import json
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import LineString, mapping, shape

from ncll_tracker.grid_geometry import (GEOD, GRID_PATH, PR_CODES, PROJECT, RESERVE_KM, UNPROJECT, area_km2,
                           load_boundaries, polygons, read_grid)


def audit_distances(target, locations):
    """Independently check WGS84 distances at boundary samples and interior points."""
    samples = []
    for polygon in polygons(target):
        samples.append(polygon.representative_point().coords[0])
        for ring in (polygon.exterior, *polygon.interiors):
            line = LineString(ring)
            positions = np.arange(0, line.length, 20_000)
            samples.extend(shapely.get_coordinates(shapely.line_interpolate_point(line, positions)))
    longitude, latitude = UNPROJECT.transform(*np.array(samples).T)
    nearest = np.full(len(samples), np.inf)
    best_margin = np.full(len(samples), -np.inf)
    for location in locations:
        _, _, distance = GEOD.inv(np.full(len(samples), location.longitude),
                                  np.full(len(samples), location.latitude), longitude, latitude)
        nearest = np.minimum(nearest, distance)
        best_margin = np.maximum(best_margin, location.radius_km * 1000 - distance)
    farthest = int(np.argmax(nearest))
    return {"samples": len(samples), "max_nearest_km": float(nearest[farthest] / 1000),
            "farthest_sample_lat_lon": [float(latitude[farthest]), float(longitude[farthest])],
            "min_sample_margin_km": float(best_margin.min() / 1000),
            "samples_outside_search_radius": int(np.count_nonzero(best_margin < 0))}


def validate(boundaries, locations):
    coverage = shapely.union_all([location.inner_disk() for location in locations])
    target = boundaries.target
    gap = target.difference(coverage)
    uncov = {"ISED Tier 5": area_km2(boundaries.tier5.difference(coverage))}
    for code, (name, geometry) in sorted(boundaries.provinces.items()):
        uncov[f"{code} {name}"] = area_km2(geometry.difference(coverage))
    audit = audit_distances(target, locations)
    summary = {
        "search_locations": len(locations),
        "province_and_territory_count": len(boundaries.provinces),
        "tier5_service_areas": boundaries.tier5_count,
        "target_km2": area_km2(target),
        "uncovered_km2": area_km2(gap),
        "uncovered_components": sum(1 for _ in polygons(gap)),
        "uncovered_km2_by_source_or_jurisdiction": uncov,
        "geodesic_audit": audit,
        "passed": gap.is_empty and audit["samples_outside_search_radius"] == 0,
    }
    return summary, coverage, gap


def write_gaps(path, gap):
    features = []
    for polygon in polygons(gap):
        geographic = shapely.transform(shapely.segmentize(polygon, 10_000), UNPROJECT.transform,
                                       interleaved=False)
        features.append({"type": "Feature", "geometry": mapping(geographic),
                         "properties": {"area_km2": area_km2(polygon)}})
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}), encoding="utf-8")


def load_land(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    features = data["features"]
    if len(features) != len(PR_CODES) or {feature["properties"]["PRUID"] for feature in features} != PR_CODES:
        raise ValueError("Expected the Statistics Canada cartographic layer for all 13 jurisdictions.")
    # This generalized GeoJSON is a drawing layer and never enters a geometry overlay.
    return [shapely.transform(shape(feature["geometry"]), PROJECT.transform, interleaved=False)
            for feature in features]


def plot(path, boundaries, locations, coverage, gap, land=None):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    from shapely.plotting import plot_polygon

    figure, axis = plt.subplots(figsize=(12, 10), layout="constrained", facecolor="#f1f6f9")
    axis.set_facecolor("#f1f6f9")
    plot_polygon(coverage, ax=axis, facecolor="#cce4ef", edgecolor="#75a5be", linewidth=0.7, add_points=False)
    plot_polygon(boundaries.target, ax=axis, facecolor="#6ba39d", edgecolor="#2c615e", linewidth=0.55,
                 add_points=False)
    for _, region in boundaries.provinces.values():
        plot_polygon(region, ax=axis, facecolor="none", edgecolor="#e5f3ef", linewidth=0.45, add_points=False)
    if land is not None:
        for region in land:
            plot_polygon(region, ax=axis, facecolor="#a8c8a3", edgecolor="#315951", linewidth=0.35,
                         add_points=False)
    for location in locations:
        plot_polygon(location.inner_disk(), ax=axis, facecolor="none", edgecolor="#355e79", alpha=0.33,
                     linewidth=0.45, add_points=False)
    axis.scatter(*zip(*(location.xy for location in locations)), color="#102e41", s=9, zorder=5)
    if not gap.is_empty:
        plot_polygon(gap, ax=axis, facecolor="#e05b44", edgecolor="#9b2c21", linewidth=0.7, add_points=False)
    handles = [Line2D([], [], color="#102e41", marker="o", linestyle="None", markersize=5,
                      label=f"{len(locations)} search centres"),
               Patch(facecolor="#cce4ef", edgecolor="#75a5be", label=f"Validated footprint ({RESERVE_KM} km reserve)"),
               Patch(facecolor="#6ba39d", edgecolor="#2c615e", label="Census and ISED Tier 5 target")]
    if land is not None:
        handles.append(Patch(facecolor="#a8c8a3", edgecolor="#315951", label="Land and islands"))
    if not gap.is_empty:
        handles.append(Patch(facecolor="#e05b44", label="Uncovered target"))
    axis.legend(handles=handles, loc="lower left", frameon=True, facecolor="#f9fcfd", labelcolor="#102e41")
    axis.axis("off")
    axis.set_aspect("equal")
    figure.suptitle("Canada · 3900 MHz NCLL search grid", fontsize=23, fontweight="bold", color="#102e41")
    figure.savefig(path, dpi=170, facecolor=figure.get_facecolor())
    plt.close(figure)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--statcan", type=Path, required=True)
    parser.add_argument("--ised", type=Path, required=True)
    parser.add_argument("--grid", type=Path, default=GRID_PATH)
    parser.add_argument("--plot", type=Path)
    parser.add_argument("--land", type=Path, help="Optional Statistics Canada WGS84 cartographic GeoJSON for the plot.")
    parser.add_argument("--gaps", type=Path)
    args = parser.parse_args()
    boundaries = load_boundaries(args.statcan, args.ised)
    locations = read_grid(args.grid)
    summary, coverage, gap = validate(boundaries, locations)
    print(json.dumps(summary, ensure_ascii=True, indent=2))
    if args.gaps:
        write_gaps(args.gaps, gap)
    if args.plot:
        land = load_land(args.land) if args.land else None
        plot(args.plot, boundaries, locations, coverage, gap, land)
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
