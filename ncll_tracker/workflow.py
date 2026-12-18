"""Portable settings and manually initiated extraction-to-publication workflow."""

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile

from ncll_tracker.client import Client, HttpConfig, SUCCESS
from ncll_tracker.consolidation import prepare_consolidation
from ncll_tracker.run import (GRID_NAME, VALIDATED_GRID_SHA256, OperationCancelled, Run, atomic_json, digest,
                      extraction_lock, utc_now)
from ncll_tracker.snapshots import (VALIDATION_ERRORS, catalog, commit_snapshot, latest_master, migrate_legacy,
                            publish_latest)

VERSION = "1.0.1"
SETTING_NAMES = ("delay", "connect_timeout", "read_timeout", "attempts")


def application_directory(frozen=None, executable=None, source=None):
    if frozen is None:
        frozen = getattr(sys, "frozen", False)
    if frozen:
        return Path(executable or sys.executable).resolve().parent
    return Path(source or __file__).resolve().parents[1]


def validate_storage(root):
    try:
        with NamedTemporaryFile(dir=root, prefix=".ncll-write-check-"):
            pass
        data = root / "data"
        data.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=data, prefix=".ncll-write-check-"):
            pass
    except OSError as error:
        raise ValueError(f"The application needs a writable folder: {root}. {error}") from error
    return data


def read_settings(root):
    path = root / "config" / "settings.json"
    try:
        settings = json.loads(path.read_bytes()) if path.exists() else {}
        if not isinstance(settings, dict) or any(name not in SETTING_NAMES for name in settings):
            raise ValueError("Unknown settings keys.")
        values = HttpConfig(**settings)
        for key in SETTING_NAMES[:-1]:
            number = getattr(values, key)
            if type(number) not in (int, float) or not math.isfinite(number) or number <= 0:
                raise ValueError(f"{key} must be a positive finite number.")
        if values.delay < 3 or type(values.attempts) is not int or not 1 <= values.attempts <= 8:
            raise ValueError("Delay must be at least 3 seconds and attempts must be an integer from 1 to 8.")
        return values
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid {path.name}: {error}") from error


def validated_grid(root):
    path = root / "config" / GRID_NAME
    if not path.is_file():
        raise ValueError(f"Missing validated search grid at {path}. Restore the distribution's config folder.")
    if digest(path.read_bytes()) != VALIDATED_GRID_SHA256:
        raise ValueError(f"The search grid checksum is invalid: {path}.")
    return path


def progress_counts(run):
    jobs = run.jobs.values()
    return {"planned": len(run.jobs), "completed": sum(job["status"] in SUCCESS | {"split"} for job in jobs),
            "rows": sum((job.get("csv_rows") or 0) for job in jobs if job["status"] == "populated"),
            "retries": sum(max(0, job["attempt_count"] - 1) for job in jobs)}


def workspace_state(data):
    history, warnings = catalog(data)
    new_ready = True
    try:
        validated_grid(data.parent)
        read_settings(data.parent)
    except ValueError as error:
        warnings.append(str(error))
        new_ready = False
    latest = latest_master(data, history)
    if latest is None and (data / "master" / "NCLL_Canada_Masterlist.csv").exists():
        warnings.append("The master checksum does not match a validated snapshot.")
    archived = {item.snapshot.run_id for item in history}
    pending = history[-1].snapshot.run_id if history and history[-1] != latest else None
    resumable, durations = [], []
    for folder in sorted((data / "runs").glob("*-full"), reverse=True):
        try:
            run = Run.open(data / "runs", folder.name)
            summary_file = folder / "run_summary.json"
            if run.manifest["completion_status"] == "complete" and summary_file.exists():
                duration = json.loads(summary_file.read_bytes()).get("elapsed_seconds")
                if isinstance(duration, (int, float)) and duration > 0:
                    durations.append(duration)
            if folder.name not in archived or folder.name == pending:
                resumable.append({"run_id": folder.name, "timestamp": run.manifest["start_timestamp"],
                                  "status": run.manifest["completion_status"], **progress_counts(run)})
        except VALIDATION_ERRORS as error:
            warnings.append(f"Could not open run {folder.name} — {error}")
    return {"data": data, "history": history, "latest": latest, "warnings": warnings, "resumable": resumable,
            "duration": median(durations[:5]) if durations else None, "new_ready": new_ready}


def initialize(root):
    data = validate_storage(root)
    with extraction_lock(data / "runs"):
        history, errors = catalog(data)
        if not errors:
            migrate_legacy(data, history)
    return workspace_state(data)


def refresh(root, *, run_id=None, offline_only=False, cancel=None, emit=lambda _: None, client_factory=Client):
    data = validate_storage(root)
    run = None

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise OperationCancelled("Cancelled by operator. Saved work can be resumed.")

    def notify(stage, message):
        event = {"event": "stage", "stage": stage, "message": message, "timestamp": utc_now()}
        if run:
            run.event("workflow_stage", stage=stage, message=message)
            event.update(run_id=run.path.name, **progress_counts(run))
        emit(event)

    def observe(event):
        if event["event"] == "workflow_stage":
            return
        emit(dict(event, run_id=run.path.name, **progress_counts(run)))

    with extraction_lock(data / "runs"):
        try:
            notify("Initializing", "Checking the archive and saved configuration.")
            history, errors = catalog(data)
            if errors:
                raise ValueError("Restore the invalid snapshots before publishing. " + " ".join(errors))
            history = migrate_legacy(data, history, notify, check_cancel)
            check_cancel()
            if run_id:
                run = Run.open(data / "runs", run_id)
                if run.manifest["mode"] != "full":
                    raise ValueError("A full extraction run is required.")
            else:
                if offline_only:
                    raise ValueError("Select a completed extraction run for offline processing.")
                run = Run.create(data / "runs", "full", validated_grid(root), read_settings(root), 3, 2)
            run.observer = observe
            if run.manifest["completion_status"] != "complete":
                if offline_only:
                    raise ValueError("Complete the extraction before offline processing.")
                deferred = data / "runs" / ".ised-defer.json"
                if deferred.exists():
                    cooldown = json.loads(deferred.read_bytes())
                    if datetime.now(timezone.utc) < datetime.fromisoformat(cooldown["until"]):
                        raise ValueError(f"ISED requests are deferred until {cooldown['until']}. {cooldown['reason']}")
                notify("Nationwide search", f"Using the saved search plan for {run.path.name}.")
                if not run.execute(client_factory, cancel=cancel):
                    check_cancel()
                    raise ValueError(run.manifest.get("stop_reason") or "Some searches remain unresolved. See the detailed log.")
            check_cancel()
            notify("Consolidation", "Validating the completed extraction and consolidating records.")
            prepared = prepare_consolidation(data, run.path.name)
            notify("Consolidation", f"Validated {len(prepared[4]):,} distinct master records.")
            item = commit_snapshot(data, prepared, history, notify, check_cancel)
            history = [entry for entry in history if entry.snapshot.run_id != item.snapshot.run_id] + [item]
            check_cancel()
            notify("Publishing results", "Checking the latest master publication order.")
            published = publish_latest(data, item, history)
            result = {"status": "completed", "run_id": run.path.name, "archived_path": str(item.path),
                      "published_latest": published, "records": item.summary["current_record_count"]}
            atomic_json(run.path / "workflow_summary.json", result)
            notify("Completed", f"Archived {result['records']:,} records." if published else
                   "Historical snapshot validated and retained in the archive.")
            return result
        except Exception as error:
            stopped = isinstance(error, OperationCancelled)
            if run:
                atomic_json(run.path / "workflow_summary.json", {"status": "cancelled" if stopped else "failed",
                                                               "run_id": run.path.name, "error": str(error)})
            notify("Cancelled" if stopped else "Failed", str(error))
            raise
