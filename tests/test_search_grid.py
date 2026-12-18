import csv
import os
import tempfile
import unittest
from pathlib import Path

from pyproj import Proj
from shapely.geometry import Point, box

from tools.generate_search_grid import generate
from ncll_tracker.grid_geometry import (FIELDS, GEOD, GRID_PATH, MIN_SCALE, RESERVE_KM, UNPROJECT,
                           Boundaries, Location, area_km2, load_boundaries, read_grid, write_grid)
from tools.validate_search_grid import validate


class SearchGridTest(unittest.TestCase):
    def test_generated_grid_is_deterministic_and_covers_all_components(self):
        x, y = Location(58, -100).xy
        target = box(x - 420_000, y - 200_000, x + 420_000, y + 200_000).union(
            Point(x + 650_000, y + 370_000).buffer(18_000))
        generated = generate(target)
        self.assertEqual(generated, generate(target))
        summary, _, gap = validate(Boundaries({}, target, target, 1), generated)
        self.assertTrue(summary["passed"])
        self.assertTrue(gap.is_empty)
        for location in generated:
            with self.subTest(location=location.search_id):
                reduced = [entry for entry in generated if entry != location]
                summary, _, _ = validate(Boundaries({}, target, target, 1), reduced)
                self.assertFalse(summary["passed"])

    def test_detects_uncovered_remote_component(self):
        home = Location(48, -123)
        arctic = Location(81, -75)
        main = Point(home.xy).buffer(30_000)
        island = Point(arctic.xy).buffer(5_000)
        target = main.union(island)
        summary, _, gap = validate(Boundaries({"62": ("Nunavut", island)}, target, target, 2), [home])
        self.assertFalse(summary["passed"])
        self.assertTrue(gap.equals(island))
        self.assertEqual(summary["uncovered_components"], 1)
        self.assertGreater(summary["uncovered_km2"], 0)
        self.assertAlmostEqual(summary["uncovered_km2_by_source_or_jurisdiction"]["62 Nunavut"], area_km2(island))

    def test_inscribed_coverage_reserve_at_southern_and_arctic_centres(self):
        projection = Proj("EPSG:3347")
        for latitude in range(35, 90):
            self.assertGreater(projection.get_factors(-100, latitude).meridional_scale, MIN_SCALE)
        for location in (Location(41, -45), Location(62, -100), Location(84, -141)):
            for x, y in location.inner_disk().exterior.coords[::8]:
                lon, lat = UNPROJECT.transform(x, y)
                _, _, metres = GEOD.inv(location.longitude, location.latitude, lon, lat)
                self.assertLess(metres, (location.radius_km - RESERVE_KM) * 1000)

    def test_csv_round_trip_keeps_ids_independent_of_input_order(self):
        locations = [Location(83.123456, -75), Location(48, -141), Location(41, -45)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "grid.csv"
            write_grid(path, locations)
            contents = path.read_bytes()
            write_grid(path, reversed(locations))
            self.assertEqual(path.read_bytes(), contents)
            self.assertEqual(read_grid(path), sorted(locations))

    def test_invalid_grid_rows_are_rejected(self):
        home = Location(48, -123)
        row = (home.search_id, "3900", "48.000000", "-123.000000", "300")
        invalid = [
            [row, row],
            [("incorrect-id", *row[1:])],
            [(row[0], "invalid", *row[2:])],
            [(row[0], row[1], "48.0000001", *row[3:])],
            [(row[0], row[1], "40.999999", *row[3:])],
            [(*row[:3], "-141.000001", row[4])],
            [(*row[:4], "301")],
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "grid.csv"
            for rows in invalid:
                with self.subTest(rows=rows):
                    with path.open("w", newline="", encoding="utf-8") as output:
                        writer = csv.writer(output)
                        writer.writerow(FIELDS)
                        writer.writerows(rows)
                    with self.assertRaises(ValueError):
                        read_grid(path)

    @unittest.skipUnless(os.environ.get("NCLL_STATCAN") and os.environ.get("NCLL_ISED"),
                         "Set NCLL_STATCAN and NCLL_ISED to run the full boundary integration test.")
    def test_committed_grid_matches_full_boundary_regeneration(self):
        boundaries = load_boundaries(Path(os.environ["NCLL_STATCAN"]), Path(os.environ["NCLL_ISED"]))
        committed = read_grid(GRID_PATH)
        regenerated = generate(boundaries.target)
        self.assertEqual(committed, regenerated)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "regenerated.csv"
            write_grid(path, regenerated)
            self.assertEqual(GRID_PATH.read_text(encoding="utf-8"), path.read_text(encoding="utf-8"))
        summary, _, gap = validate(boundaries, committed)
        self.assertTrue(summary["passed"])
        self.assertTrue(gap.is_empty)
        self.assertEqual(summary["province_and_territory_count"], 13)
        self.assertEqual(summary["tier5_service_areas"], 654)
        self.assertEqual(summary["geodesic_audit"]["samples_outside_search_radius"], 0)


if __name__ == "__main__":
    unittest.main()
