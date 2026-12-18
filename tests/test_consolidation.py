import codecs
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ncll_tracker.grid_geometry import GRID_PATH
import test_extraction
from ncll_tracker.client import EXPECTED_HEADER, HttpConfig, SearchError, read_csv_rows
from ncll_tracker.consolidation import (MASTER_NAME, Occurrence, TableMatch, analyze, consolidate, csv_bytes, publish)
from ncll_tracker.run import Run, digest
from test_extraction import HttpQueue, TABLE_ROW, csv_content, page, populated, response


ROW = test_extraction.ROW.copy()
ROW[7] = "POLYGON ((0 0, 2 0, 0 2, 0 0))"


def source(row=ROW, search="a", number=1, stations=("21",)):
    return Occurrence(tuple(row), search, f"raw/{search}.csv", number,
                      tuple(TableMatch(station, f"table/{search}.json", i) for i, station in enumerate(stations, 1)))


class IdentityTests(unittest.TestCase):
    def test_overlap_removes_redundancy_but_preserves_within_search_multiplicity(self):
        original = source(stations=("21", "21"))
        inputs = [original, replace(original, record_number=2), source(search="b")]
        master, provenance, duplicates, conflicts, counts = analyze(inputs)
        self.assertEqual(master, [tuple(ROW)] * 2)
        self.assertEqual(provenance[0]["output_record_numbers"], [1, 2])
        self.assertEqual(len(provenance[0]["sources"]), 3)
        self.assertEqual(counts["within_search_repeated_occurrences"], 1)
        self.assertEqual(counts["duplicate_occurrences_removed"], 1)
        self.assertEqual(duplicates[0][2:6], (3, 2, 1, 1))
        self.assertFalse(conflicts)

    def test_one_account_keeps_multiple_authorizations_and_authorization_variants(self):
        another = ROW.copy()
        another[2] = "00456-001"
        variant = ROW.copy()
        variant[7] = "POLYGON ((0 0, 1 0, 0 1, 0 0))"
        variant[9:11] = ["3920", "10"]
        variant[12] = "Pending"
        inputs = [source(), source(another, stations=("22",)), source(variant, stations=("21",))]
        master, _, _, conflicts, counts = analyze(inputs)
        self.assertEqual(set(master), {tuple(ROW), tuple(another), tuple(variant)})
        self.assertEqual((counts["unique_accounts"], counts["unique_authorizations"]), (1, 2))
        self.assertEqual(counts["authorizations_with_distinct_rows"], 1)
        self.assertIn("Contour, Centre frequency (MHz), Bandwidth (MHz), Authorization status", conflicts[0][3])

    def test_ambiguous_table_matches_are_never_assigned_or_collapsed(self):
        inputs = [source(stations=("21", "22")), source(search="b", stations=("21", "22"))]
        master, provenance, _, conflicts, counts = analyze(inputs)
        self.assertEqual(len(master), 2)
        self.assertEqual(counts["ambiguous_csv_occurrences"], 2)
        self.assertTrue(all(record["station_id"] is None for record in provenance))
        self.assertEqual(len(provenance[0]["sources"][0]["candidate_table_rows"]), 2)
        self.assertIn("unresolved_station_mapping", {entry[0] for entry in conflicts})

    def test_conflicting_station_ids_keep_distinct_rows_and_identical_appearances(self):
        another = ROW.copy()
        another[2] = "00456-001"
        master, _, _, conflicts, counts = analyze([source(), source(search="b", stations=("22",)), source(another)])
        self.assertEqual(len(master), 3)
        self.assertEqual(counts["stations_with_multiple_authorizations"], 1)
        self.assertEqual({entry[0] for entry in conflicts}, {"station_multiple_authorizations", "complete_row_multiple_station_candidates"})

    def test_missing_station_is_retained_and_missing_required_ids_are_rejected(self):
        _, _, _, conflicts, counts = analyze([source(stations=(None,))])
        self.assertEqual(counts["missing_identifiers"]["station_id_table_rows"], 1)
        self.assertIn("unresolved_station_mapping", {entry[0] for entry in conflicts})
        for index in (0, 2):
            invalid = ROW.copy()
            invalid[index] = ""
            with self.assertRaisesRegex(SearchError, "Missing"):
                read_csv_rows(csv_content(invalid))

    def test_utf8_wkt_leading_zeros_and_stable_order(self):
        french = ROW.copy()
        french[1] = "Réseau de l’Île-du-Prince-Édouard"
        french[2] = "00999-001"
        french[7] = "POLYGON ((-1 0, 1 0, 0 1, -1 0))"
        inputs = [source(french), source(stations=("22",))]
        first = csv_bytes(EXPECTED_HEADER, analyze(inputs)[0])
        second = csv_bytes(EXPECTED_HEADER, analyze(reversed(inputs))[0])
        self.assertEqual(first, second)
        self.assertTrue(first.startswith(codecs.BOM_UTF8))
        self.assertEqual(read_csv_rows(first), [tuple(ROW), tuple(french)])


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        (self.data / "runs").mkdir()

    def run_fixture(self, make_complete=True, content=None, table=None):
        run = Run.create(self.data / "runs", "full", GRID_PATH, HttpConfig(delay=0), 3, 2)
        if make_complete:
            transport = HttpQueue(response(populated(1)), response(content if content is not None else csv_content(ROW), "text/csv"),
                                  response(table if table is not None else page([TABLE_ROW]), "application/json"))
            self.assertTrue(run.execute(test_extraction.RunTests.mock_client(transport, [])))
        return run

    def test_publication_rejects_an_incomplete_run_and_damaged_artifacts(self):
        master = self.data / "master" / MASTER_NAME
        run = self.run_fixture(False)
        with self.assertRaises((OSError, ValueError)):
            consolidate(self.data, run.manifest["run_id"])
        self.assertFalse(master.exists())
        run = self.run_fixture()
        job = run.jobs["3900-nationwide"]
        for relative in (job["csv_path"], job["table_files"][0]["path"]):
            with self.subTest(file=relative):
                artifact = run.path / relative
                original = artifact.read_bytes()
                artifact.write_bytes(original + b"X")
                with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                    consolidate(self.data, run.manifest["run_id"])
                self.assertFalse(master.exists())
                artifact.write_bytes(original)

    def test_header_only_and_bom_only_exports(self):
        fixtures = [(csv_content(), page([{"stationType": "FIXED_SATELLITE"}])), (codecs.BOM_UTF8, page([]))]
        for content, table in fixtures:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as other:
                original = self.data
                self.data = Path(other)
                (self.data / "runs").mkdir()
                try:
                    run = self.run_fixture(content=content, table=table)
                    summary = consolidate(self.data, run.manifest["run_id"])
                    self.assertEqual(summary["master_records"], 0)
                    self.assertEqual((self.data / "master" / MASTER_NAME).read_bytes(), csv_content())
                finally:
                    self.data = original

    def test_replay_is_identical_and_unrelated_same_month_run_cannot_overwrite(self):
        run = self.run_fixture()
        result = consolidate(self.data, run.manifest["run_id"])
        master = self.data / "master" / MASTER_NAME
        archive = self.data / "archive" / result["archive_month"] / MASTER_NAME
        verified = master.read_bytes()
        self.assertEqual(verified, archive.read_bytes())
        self.assertEqual(digest(verified), result["csv_sha256"])
        self.assertEqual(result, consolidate(self.data, run.manifest["run_id"]))
        other = self.run_fixture()
        with self.assertRaisesRegex(ValueError, "different or unverified snapshot"):
            consolidate(self.data, other.manifest["run_id"])
        self.assertEqual((master.read_bytes(), archive.read_bytes()), (verified, verified))

    def test_atomic_master_replace_failure_preserves_previous_snapshot(self):
        path = self.data / "master" / MASTER_NAME
        publish(self.data, "2026-11", {"run_id": "old"}, b"old", {})
        previous_replace = Path.replace

        def fail_latest(source, destination):
            if destination == path:
                raise OSError("simulated replace failure")
            return previous_replace(source, destination)

        with patch.object(Path, "replace", fail_latest), self.assertRaises(OSError):
            publish(self.data, "2026-12", {"run_id": "new"}, b"new", {})
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(list(path.parent.iterdir()), [path])
        publish(self.data, "2026-12", {"run_id": "new"}, b"new", {})
        self.assertEqual(path.read_bytes(), b"new")
