import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import patch

from ncll_tracker.grid_geometry import GRID_PATH
from ncll_tracker.client import HttpConfig
from ncll_tracker.consolidation import MASTER_NAME, consolidate
from ncll_tracker.desktop import progress_model
from ncll_tracker.run import OperationCancelled, Run, extraction_lock
from ncll_tracker.snapshots import catalog, latest_master
from ncll_tracker.workflow import application_directory, initialize, read_settings, refresh, validated_grid
from main import main
from test_extraction import HttpQueue, ROW, TABLE_ROW, csv_content, page, populated, response
import test_extraction


def transport():
    return HttpQueue(response(populated(1)), response(csv_content(ROW), "text/csv"),
                     response(page([TABLE_ROW]), "application/json"))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "Tracker é test"
        (self.root / "config").mkdir(parents=True)
        shutil.copyfile(GRID_PATH, self.root / "config" / GRID_PATH.name)
        self.data = self.root / "data"
        (self.data / "runs").mkdir(parents=True)

    def fixture(self, day, status="Granted"):
        instant = datetime.fromisoformat(f"2026-12-{day:02}T12:00:00+00:00")
        with patch("ncll_tracker.run.datetime", wraps=datetime) as clock:
            clock.now.return_value = instant
            run = Run.create(self.data / "runs", "full", GRID_PATH, HttpConfig(delay=0), 3, 2)
        row = list(ROW)
        row[12] = status
        queue = HttpQueue(response(populated(1)), response(csv_content(row), "text/csv"),
                          response(page([TABLE_ROW]), "application/json"))
        self.assertTrue(run.execute(test_extraction.RunTests.mock_client(queue, [])))
        return run.path.name

    def test_multiple_same_month_order_and_stale_replay(self):
        first, second = self.fixture(5, "In progress"), self.fixture(7)
        refresh(self.root, run_id=first, offline_only=True)
        refresh(self.root, run_id=second, offline_only=True)
        master = (self.data / "master" / MASTER_NAME).read_bytes()
        history, errors = catalog(self.data)
        self.assertEqual(errors, [])
        self.assertEqual([item.snapshot.run_id for item in history], [first, second])
        self.assertEqual(history[1].summary["previous_snapshot"]["run_id"], first)
        self.assertEqual(history[1].summary["change_counts"]["STATUS_CHANGED"], 1)
        replay = refresh(self.root, run_id=first, offline_only=True)
        self.assertFalse(replay["published_latest"])
        self.assertEqual((self.data / "master" / MASTER_NAME).read_bytes(), master)
        self.assertEqual(latest_master(self.data, history).snapshot.run_id, second)
        self.assertTrue(all(item.path.is_dir() for item in history))

    def test_older_run_can_be_archived_without_rolling_back_master(self):
        older, newer = self.fixture(2), self.fixture(8, "In progress")
        refresh(self.root, run_id=newer, offline_only=True)
        self.assertFalse(refresh(self.root, run_id=older, offline_only=True)["published_latest"])
        history, _ = catalog(self.data)
        self.assertEqual([item.snapshot.run_id for item in history], [older, newer])
        self.assertEqual(latest_master(self.data, history).snapshot.run_id, newer)

    def test_legacy_migration_is_idempotent_and_keeps_original(self):
        first = self.fixture(5)
        consolidate(self.data, first)
        legacy = self.data / "archive" / "2026-12" / MASTER_NAME
        original = legacy.read_bytes()
        for _ in range(2):
            state = initialize(self.root)
            self.assertEqual(len(state["history"]), 1)
            snapshot = state["latest"]
            self.assertEqual((snapshot.snapshot.run_id, snapshot.summary["mode"]), (first, "baseline"))
            self.assertEqual(snapshot.summary["new_authorizations"], [])
        self.assertEqual(legacy.read_bytes(), original)

    def test_integrated_network_fixture_success_and_extraction_failure(self):
        failure = HttpQueue(response(status=403))
        with self.assertRaises(ValueError):
            refresh(self.root, client_factory=test_extraction.RunTests.mock_client(failure, []))
        self.assertFalse((self.data / "master" / MASTER_NAME).exists())
        events = []
        result = refresh(self.root, emit=events.append, client_factory=test_extraction.RunTests.mock_client(transport(), []))
        self.assertEqual(result["records"], 1)
        self.assertTrue(result["published_latest"])
        self.assertIn("Consolidation", [entry.get("stage") for entry in events])

    def test_mandatory_stage_failures_preserve_master_and_recover(self):
        first, second = self.fixture(5), self.fixture(7, "In progress")
        refresh(self.root, run_id=first, offline_only=True)
        master = self.data / "master" / MASTER_NAME
        original = master.read_bytes()
        for target in ("ncll_tracker.workflow.prepare_consolidation", "ncll_tracker.snapshots.comparison_files", "ncll_tracker.workflow.publish_latest"):
            with patch(target, side_effect=OSError("fixture failure")), self.assertRaisesRegex(OSError, "fixture failure"):
                refresh(self.root, run_id=second, offline_only=True)
            self.assertEqual(master.read_bytes(), original)
        self.assertEqual(len(catalog(self.data)[0]), 2)  # Successful archive commit preceded the injected publication failure.
        self.assertIn(second, [item["run_id"] for item in initialize(self.root)["resumable"]])
        unused = HttpQueue()
        refresh(self.root, run_id=second, client_factory=test_extraction.RunTests.mock_client(unused, []))
        self.assertEqual(unused.sessions, [])
        self.assertNotEqual(master.read_bytes(), original)

    def test_cooperative_cancellation_and_checkpoint_resume(self):
        cancel = Event()
        queue = HttpQueue(response(populated(1)))

        def observe(event):
            if event["event"] == "http_response":
                cancel.set()

        with self.assertRaises(OperationCancelled):
            refresh(self.root, cancel=cancel, emit=observe, client_factory=test_extraction.RunTests.mock_client(queue, []))
        candidate = initialize(self.root)["resumable"][0]
        interrupted = Run.open(self.data / "runs", candidate["run_id"])
        self.assertEqual(interrupted.jobs["3900-nationwide"]["status"], "interrupted")
        self.assertFalse((self.data / "master" / MASTER_NAME).exists())
        refresh(self.root, run_id=candidate["run_id"], client_factory=test_extraction.RunTests.mock_client(transport(), []))
        resumed = Run.open(self.data / "runs", candidate["run_id"])
        self.assertEqual(resumed.jobs["3900-nationwide"]["attempt_count"], 2)

    def test_concurrent_lock(self):
        with extraction_lock(self.data / "runs"), self.assertRaises(RuntimeError):
            refresh(self.root)

    def test_cli_resume_preserves_archived_manifest_identity(self):
        identifier = self.fixture(6)
        refresh(self.root, run_id=identifier, offline_only=True)
        manifest = self.data / "runs" / identifier / "manifest.json"
        before = manifest.read_bytes()
        with patch("ncll_tracker.cli.RUNS", self.data / "runs"):
            self.assertEqual(main(["--resume", "--run-id", identifier]), 0)
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(catalog(self.data)[1], [])

    def test_paths_settings_and_grid_validation(self):
        self.assertEqual(application_directory(False, source=self.root / "ncll_tracker" / "workflow.py"), self.root)
        self.assertEqual(application_directory(True, executable=self.root / "NCLL_Tracker.exe"), self.root)
        self.assertEqual(read_settings(self.root), HttpConfig())
        settings = self.root / "config" / "settings.json"
        settings.write_text(json.dumps({"delay": 1}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "at least 3"):
            read_settings(self.root)
        self.assertFalse(initialize(self.root)["new_ready"])
        grid = validated_grid(self.root)
        grid.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum"):
            validated_grid(self.root)
        grid.unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            validated_grid(self.root)

    def test_adaptive_gui_progress_model(self):
        state = progress_model({}, {"event": "http_request", "stage": "search", "search_id": "3900-nationwide", "planned": 1})
        self.assertEqual(state["stage"], "Nationwide search")
        state = progress_model(state, {"event": "overflow_split", "planned": 108, "completed": 1})
        self.assertEqual((state["completed"], state["planned"]), (1, 108))
        state = progress_model(state, {"event": "http_request", "stage": "table:0", "search_id": "grid-1"})
        self.assertEqual((state["stage"], state["search_id"]), ("CSV reconciliation", "grid-1"))
