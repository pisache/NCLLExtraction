"""Generate the deterministic Canada-wide geographic search grid for NCLL 3900."""

import argparse
import math
from pathlib import Path

import shapely

from ncll_tracker.grid_geometry import GRID_PATH, Location, load_boundaries, polygons, write_grid


SPACING_M = 430_000
ROW_STEP_M = SPACING_M * math.sqrt(3) / 2


def generate(target):
    xmin, ymin, xmax, ymax = target.bounds
    candidates = {}
    shapely.prepare(target)
    for row in range(math.floor(ymin / ROW_STEP_M) - 1, math.ceil(ymax / ROW_STEP_M) + 2):
        offset = (row % 2) * SPACING_M / 2
        for column in range(math.floor(xmin / SPACING_M) - 1, math.ceil(xmax / SPACING_M) + 2):
            location = Location.from_xy(column * SPACING_M + offset, row * ROW_STEP_M)
            disk = location.inner_disk()
            if target.intersects(disk):
                candidates[location] = disk

    # Patch boundary-clamping gaps using representative interior points of the largest gaps first.
    for _ in range(200):
        uncovered = target.difference(shapely.union_all(list(candidates.values())))
        if uncovered.is_empty:
            break
        gap = max(polygons(uncovered), key=lambda part: (part.area, part.bounds))
        location = Location.from_xy(*gap.representative_point().coords[0])
        disk = location.inner_disk()
        if location in candidates or not disk.intersects(gap):
            raise ValueError(f"Cannot cover the gap near projected bounds {gap.bounds} from a permitted centre.")
        candidates[location] = disk
    else:
        raise ValueError("Grid repair did not converge.")

    # Least useful first. Every removal is proven by a fresh full-target overlay.
    priority = sorted(candidates, key=lambda location: (target.intersection(candidates[location]).area, location))
    for location in priority:
        disk = candidates.pop(location)
        if not shapely.union_all(list(candidates.values())).covers(target):
            candidates[location] = disk
    return sorted(candidates)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--statcan", type=Path, required=True)
    parser.add_argument("--ised", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=GRID_PATH)
    args = parser.parse_args()
    boundaries = load_boundaries(args.statcan, args.ised)
    locations = generate(boundaries.target)
    write_grid(args.output, locations)
    print(f"Wrote {len(locations)} search locations to {args.output}")


if __name__ == "__main__":
    main()
