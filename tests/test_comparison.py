import codecs
import csv
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ncll_tracker.grid_geometry import GRID_PATH
from ncll_tracker.client import EXPECTED_HEADER, HttpConfig
from ncll_tracker.comparison import Record, Snapshot, compare_month, compare_snapshots, load_snapshot, render_changes
from ncll_tracker.consolidation import MASTER_NAME, consolidate
from ncll_tracker.run import Run
from test_extraction import HttpQueue, csv_content, page, populated, response
import test_extraction


CONTOUR = "POLYGON ((0 0, 2 0, 2 2, 0 2, 0 0))"
EXTENDED = "POLYGON ((0 0, 3 0, 3 2, 0 2, 0 0))"
DISTANT = "POLYGON ((6 6, 8 6, 8 8, 6 8, 6 6))"


def record(number=1, *, auth="00001-001", account="00001", name="Réseau du Nord", station="0071",
           status="Granted", frequency="3910", bandwidth="20", contour=CONTOUR, reference="Ref",
           licence="Low power", antenna="Outdoor", date="2026-01-01"):
    return Record(number, (account, name, auth, reference, "NCLL", "3900 MHz", licence, contour, antenna,
                           frequency, bandwidth, date, status), station)


def snapshot(month, *records, scope=("3900", "grid")):
    return Snapshot(month, records, "synthetic", "synthetic-checksum", scope)


def compare(old, new):
    return compare_snapshots(snapshot("2026-10", *old), snapshot("2026-12", *new))


class MatchingTests(unittest.TestCase):
    def test_identical_or_unstable_station_remains_exact(self):
        old = record()
        for current in (record(), record(station=None), record(station="8088")):
            with self.subTest(current=current.station):
                summary, entries = compare([old], [current])
                self.assertEqual(summary["unchanged_exact_records"], 1)
                self.assertEqual(summary["matched_with_missing_station_id"], int(current.station is None))
                self.assertEqual(summary["matched_with_changed_known_station_id"], int(current.station == "8088"))
                self.assertEqual(entries, [])

    def test_new_authorization_existing_name_and_multiple_accounts(self):
        old = record()
        summary, entries = compare([old], [old, record(2, auth="00002-001", account="00002", station="72")])
        self.assertEqual(summary["current_snapshot"]["unique_licensee_names"], 1)
        self.assertEqual(summary["current_snapshot"]["unique_accounts"], 2)
        self.assertEqual(summary["newly_observed_accounts"], ["00002"])
        self.assertEqual(entries[0]["types"], {"NEW_AUTHORIZATION", "NEW_ACCOUNT"})
        self.assertEqual(summary["sales_leads"][0]["new_authorizations"], ["00002-001"])

    def test_new_name_and_new_account_count_once_each_despite_multiple_records(self):
        old = record()
        current = [old, record(2, auth="00002-001", account="00002", name="Nouveau", station="72"),
                   record(3, auth="00003-001", account="00002", name="Nouveau", station="73")]
        summary, entries = compare([old], current)
        self.assertEqual(len(entries), 2)
        self.assertEqual(summary["newly_observed_licensee_names"], ["Nouveau"])
        self.assertEqual(summary["newly_observed_accounts"], ["00002"])
        self.assertEqual(summary["newly_listed_records"], 2)
        self.assertTrue(all(entry["types"] == {"NEW_AUTHORIZATION", "NEW_LICENSEE", "NEW_ACCOUNT"} for entry in entries))

    def test_same_account_name_change_and_missing_stations(self):
        summary, entries = compare([record(station=None)], [record(name="Nouveau nom", station="889")])
        self.assertEqual(entries[0]["types"], {"NEW_LICENSEE", "OTHER_MODIFIED"})
        self.assertEqual(entries[0]["fields"], ("Licensee name",))
        self.assertEqual(summary["newly_observed_accounts"], [])
        self.assertEqual(summary["possible_licensee_name_changes"][0]["account"], "00001")

    def test_multiple_attributes_and_status_transition(self):
        old = record(status="In progress")
        current = record(frequency="3920.00", bandwidth="10", contour=EXTENDED, licence="Medium power",
                         antenna="Indoor", date="2026-12-01", reference="Revised")
        summary, entries = compare([old], [current])
        self.assertEqual(summary["modified_records"], 1)
        self.assertEqual(summary["authorization_status_transitions"], [{"previous": "In progress", "current": "Granted", "records": 1}])
        self.assertEqual(entries[0]["types"], {"STATUS_CHANGED", "SPECTRUM_CHANGED", "CONTOUR_CHANGED", "OTHER_MODIFIED"})
        self.assertEqual(entries[0]["fields"], ("Licensee reference", "Licence type", "Contour", "Antenna location",
                                                "Centre frequency (MHz)", "Bandwidth (MHz)", "Effective date", "Authorization status"))
        text = render_changes(entries, "2026-10", "2026-12")
        before = next(csv.DictReader(io.StringIO(text.decode("utf-8-sig"))))["Previous values"]
        self.assertEqual(json.loads(before)["Centre frequency (MHz)"], "3910")

    def test_equivalent_polygon_order_and_numeric_format(self):
        summary, entries = compare([record()], [record(station=None, frequency="3910.0000", bandwidth="20.00",
                                                        contour=" polygon ((2 2, 2 0, 0 0, 0 2, 2 2)) ")])
        self.assertEqual(entries, [])
        self.assertEqual(summary["unchanged_records"], 1)
        self.assertEqual(summary["unchanged_exact_records"], 0)

    def test_invalid_geometry_is_reviewed_separately(self):
        summary, entries = compare([record()], [record(contour="INVALID")])
        self.assertEqual(summary["contour_changes"], 0)
        self.assertEqual(summary["geometry_review_only_records"], 1)
        self.assertEqual(len(summary["contour_comparison_reviews"]), 1)
        self.assertEqual(len(summary["geometry_issues"]), 1)
        self.assertTrue(entries[0]["notes"])

    def test_no_longer_listed_uses_old_record(self):
        old = record()
        summary, entries = compare([old], [])
        self.assertEqual(summary["records_no_longer_listed"], 1)
        result = render_changes(entries, "2026-10", "2026-12")
        self.assertTrue(result.startswith(codecs.BOM_UTF8))
        row = next(csv.DictReader(io.StringIO(result.decode("utf-8-sig"))))
        self.assertEqual(row["Authorization number"], old.authorization)
        self.assertEqual(row["Change types"], "NO_LONGER_LISTED")
        self.assertEqual(row["Current values"], "null")

    def test_duplicate_authorizations_with_distinct_assignments(self):
        left = record(frequency="3910", station=None)
        sibling = record(2, frequency="3930", contour=DISTANT, station=None)
        summary, entries = compare([left, sibling], [record(2, frequency="3910", station="changed", status="In progress"),
                                                   record(frequency="3930", contour=DISTANT, station=None)])
        self.assertEqual(summary["current_snapshot"]["duplicate_authorizations"], {"00001-001": 2})
        self.assertEqual(summary["unchanged_records"], 1)
        self.assertEqual(entries[0]["types"], {"STATUS_CHANGED"})

    def test_possible_authorization_reuse_and_station_renumbering_are_manual(self):
        for right in (record(account="00002", station="0071"), record(auth="00002-001", station="0071"),
                      record(contour=DISTANT, station="0072")):
            with self.subTest(right=right):
                summary, entries = compare([record()], [right])
                self.assertEqual(summary["new_authorizations"], [])
                self.assertEqual(summary["records_no_longer_listed"], 0)
                self.assertEqual(summary["ambiguous_matches"], 2)
                self.assertTrue(all("AMBIGUOUS_MATCH" in entry["types"] and entry["candidates"] for entry in entries))

    def test_splits_and_merges_stay_in_review_with_unmatched_records(self):
        left = record()
        children = [record(auth="00002-001", station="72", contour="POLYGON ((0 0,1 0,1 2,0 2,0 0))"),
                    record(2, auth="00003-001", station="73", contour="POLYGON ((1 0,2 0,2 2,1 2,1 0))")]
        for old, new, shape in (([left], children, "potential split"), (children, [left], "potential merge")):
            summary, entries = compare(old, new)
            self.assertEqual(len(entries), 3)
            self.assertEqual(summary["ambiguity_groups"][0]["patterns"], [shape])
            self.assertTrue(all("AMBIGUOUS_MATCH" in entry["types"] for entry in entries))

    def test_incompatible_scope_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "scope"):
            compare_snapshots(snapshot("2026-10", record()), snapshot("2026-12", record(), scope=("3900", "other")))


class OfflineArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        (self.data / "runs").mkdir()

    def create_snapshot(self, month, records):
        instant = datetime.fromisoformat(f"{month}-01T12:00:00+00:00")
        with patch("ncll_tracker.run.datetime", wraps=datetime) as clock:
            clock.now.return_value = instant
            run = Run.create(self.data / "runs", "full", GRID_PATH, HttpConfig(delay=0), 3, 2)
        # Use deterministic fixture times independent of the host's current month.
        with patch("ncll_tracker.run.utc_now", return_value=instant.astimezone(timezone.utc).isoformat()):
            table = [{"stationType": "NCLL_STATION", "stationId": item.station, "authorizationNumber": item.authorization,
                      "accountNumber": item.account, "centreFrequencyFormatted": item.row[9],
                      "bandwidthFormatted": item.row[10]} for item in records]
            http = HttpQueue(response(populated(len(records))), response(csv_content(*(item.row for item in records)), "text/csv"),
                             response(page(table), "application/json"))
            self.assertTrue(run.execute(test_extraction.RunTests.mock_client(http, [])))
        consolidate(self.data, run.manifest["run_id"])
        return run

    def test_baseline_then_synthetic_comparison_and_deterministic_outputs(self):
        old = [record(status="In progress"), record(2, auth="00002-001", account="00002", name="Absent", station="72"),
               record(3, auth="00003-001", account="00003", name="Stable", station="73")]
        current = [record(status="Granted", frequency="3920", bandwidth="10", contour=EXTENDED, name="Réseau renommé"),
                   old[2], record(3, auth="00004-001", account="00003", name="Stable", station="74"),
                   record(4, auth="00005-001", account="00004", name="Nouvelle société", station="75")]
        self.create_snapshot("2026-08", [old[0]])
        baseline = compare_month(self.data, "2026-08")
        self.assertEqual((baseline["mode"], baseline["emitted_rows"], baseline["new_authorizations"]), ("baseline", 0, []))
        self.assertEqual(baseline["newly_observed_licensee_names"], [])
        self.create_snapshot("2026-09", old)
        run = self.create_snapshot("2026-12", current)
        # Station evidence can be reconstructed when the separate audit file is absent.
        (self.data / "audit" / run.manifest["run_id"] / "record_provenance.json").unlink()
        master = self.data / "master" / MASTER_NAME
        before = master.read_bytes()
        directory = self.data / "archive" / "2026-12"
        (self.data / "archive" / "2026-11").mkdir()  # An invalid candidate, distinct from a missing October.
        measured = compare_month(self.data, "2026-12")
        saved = [directory.joinpath(name).read_bytes() for name in ("monthly_changes.csv", "monthly_summary.json", "monthly_summary.md")]
        self.assertEqual(measured, compare_month(self.data, "2026-12"))
        self.assertEqual(saved, [directory.joinpath(name).read_bytes() for name in ("monthly_changes.csv", "monthly_summary.json", "monthly_summary.md")])
        self.assertEqual(master.read_bytes(), before)
        self.assertEqual(measured["previous_snapshot"]["month"], "2026-09")
        self.assertEqual(measured["missing_months"], ["2026-10"])
        self.assertEqual([item["month"] for item in measured["skipped_months"]], ["2026-11"])
        self.assertEqual((measured["previous_record_count"], measured["current_record_count"], measured["net_record_count_change"]), (3, 4, 1))
        self.assertEqual(measured["new_authorizations"], ["00004-001", "00005-001"])
        self.assertEqual((measured["modified_records"], measured["unchanged_records"], measured["records_no_longer_listed"],
                          measured["ambiguous_matches"], measured["emitted_rows"]), (1, 1, 1, 0, 4))
        explicit = compare_month(self.data, "2026-12", "2026-08")
        self.assertEqual(explicit["previous_snapshot"]["month"], "2026-08")
        with self.assertRaisesRegex(ValueError, "failed validation"):
            compare_month(self.data, "2026-12", "2026-11")

    def test_rejects_modified_and_incomplete_snapshots_before_publication(self):
        run = self.create_snapshot("2026-12", [record()])
        directory = self.data / "archive" / "2026-12"
        archive = directory / MASTER_NAME
        pristine = archive.read_bytes()
        archive.write_bytes(pristine + b"X")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            compare_month(self.data, "2026-12")
        archive.write_bytes(pristine)
        provenance = self.data / "audit" / run.manifest["run_id"] / "record_provenance.json"
        saved_provenance = provenance.read_bytes()
        provenance.write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "provenance disagrees"):
            compare_month(self.data, "2026-12")
        provenance.write_bytes(saved_provenance)
        manifest_path = run.path / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["completion_status"] = "incomplete"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            load_snapshot(self.data, "2026-12")
        self.assertFalse((directory / "monthly_changes.csv").exists())
