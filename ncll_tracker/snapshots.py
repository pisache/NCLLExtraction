"""Immutable snapshot directories and recoverable publication of the latest CSV."""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ncll_tracker.client import SearchError
from ncll_tracker.comparison import Record, Snapshot, compare_snapshots, load_snapshot, render_changes, render_summary
from ncll_tracker.consolidation import MASTER_NAME, prepare_consolidation
from ncll_tracker.run import atomic_json, atomic_write, digest


METADATA = "snapshot_metadata.json"
ARTIFACTS = {MASTER_NAME, "changes.csv", "change_summary.json", "change_summary.md"}
VALIDATION_ERRORS = (OSError, ValueError, KeyError, TypeError, ArithmeticError, SearchError)


@dataclass(frozen=True)
class ArchivedSnapshot:
    path: Path
    metadata: dict
    snapshot: Snapshot
    summary: dict

    @property
    def order(self):
        return (datetime.fromisoformat(self.metadata["extraction_start"]), self.snapshot.run_id)


def make_snapshot(run, month, metadata, rows, audit):
    stations = {index: group["station_id"] for group in audit["record_provenance.json"]
                for index in group["output_record_numbers"]}
    records = tuple(Record(index, row, stations[index]) for index, row in enumerate(rows, 1))
    return Snapshot(month, records, metadata["run_id"], metadata["csv_sha256"],
                    (run.manifest["band"], run.manifest["grid_sha256"]), metadata["extraction_start"])


def load_archived(data, directory):
    metadata = json.loads((directory / METADATA).read_bytes())
    run, month, identity, content, rows, audit = prepare_consolidation(data, directory.name)
    if (metadata["schema_version"] != 1 or directory.parent.name != month or metadata["archive_month"] != month
            or any(metadata.get(key) != value for key, value in identity.items())
            or metadata["extraction_completion"] != run.manifest["completion_timestamp"]
            or set(metadata["artifacts"]) != ARTIFACTS):
        raise ValueError(f"Snapshot metadata disagrees with the completed run {directory.name}.")
    for name, checksum in metadata["artifacts"].items():
        if digest((directory / name).read_bytes()) != checksum:
            raise ValueError(f"Snapshot checksum mismatch for {directory.name}/{name}.")
    if (directory / MASTER_NAME).read_bytes() != content:
        raise ValueError(f"Archived rows disagree with the completed run {directory.name}.")
    snapshot = make_snapshot(run, month, identity, rows, audit)
    summary = json.loads((directory / "change_summary.json").read_bytes())
    previous = summary["previous_snapshot"]
    if (summary["comparison_validation_status"] != "validated" or summary["current_snapshot"]["run_id"] != directory.name
            or summary["current_snapshot"]["csv_sha256"] != snapshot.checksum
            or (previous["run_id"] if previous else None) != metadata["previous_run_id"]):
        raise ValueError(f"Comparison metadata is inconsistent for {directory.name}.")
    return ArchivedSnapshot(directory, metadata, snapshot, summary)


def catalog(data):
    snapshots, errors = [], []
    for directory in sorted((data / "archive").glob("????-??/*-full")):
        if directory.is_dir():
            try:
                snapshots.append(load_archived(data, directory))
            except VALIDATION_ERRORS as error:
                errors.append(f"{directory.name} — {error}")
    return sorted(snapshots, key=lambda item: item.order), errors


def latest_master(data, history):
    master = data / "master" / MASTER_NAME
    if not master.is_file():
        return None
    checksum = digest(master.read_bytes())
    return next((item for item in reversed(history) if item.snapshot.checksum == checksum), None)


def comparison_files(previous, current):
    summary, entries = compare_snapshots(previous, current)
    summary.update(skipped_months=[], missing_months=[])
    return summary, {"changes.csv": render_changes(entries, previous.month if previous else None, current.month,
                                                   (previous.run_id if previous else "", current.run_id)),
                     "change_summary.md": render_summary(summary).replace(b"monthly summary", b"snapshot summary", 1),
                     "change_summary.json": (json.dumps(summary, indent=2, ensure_ascii=False) + "\n").encode("utf-8")}


def commit_snapshot(data, prepared, history, notify, check_cancel):
    run, month, identity, content, rows, audit = prepared
    current = make_snapshot(run, month, identity, rows, audit)
    existing = next((item for item in history if item.snapshot.run_id == current.run_id), None)
    if existing:
        return existing
    parent = data / "archive" / month
    destination = parent / current.run_id
    if destination.exists():
        raise ValueError(f"Snapshot {current.run_id} already exists and could not be validated.")
    current_order = (datetime.fromisoformat(identity["extraction_start"]), current.run_id)
    previous = next((item.snapshot for item in reversed(history) if item.order < current_order
                     and item.snapshot.scope == current.scope), None)
    notify("Change detection", "Comparing with the preceding validated snapshot." if previous else "Preparing the baseline.")
    summary, files = comparison_files(previous, current)
    if previous:
        summary["previous_extraction"] = next(item.metadata["extraction_start"] for item in history
                                              if item.snapshot.run_id == previous.run_id)
    summary["current_extraction"] = identity["extraction_start"]
    dates = f"Current extraction `{summary['current_extraction']}`."
    if previous:
        dates += f" Previous extraction `{summary['previous_extraction']}`."
    header, rest = files["change_summary.md"].split(b"\n\n", 1)
    files["change_summary.md"] = header + b"\n\n" + dates.encode("utf-8") + b"\n\n" + rest
    files["change_summary.json"] = (json.dumps(summary, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    files[MASTER_NAME] = content
    metadata = {**identity, "schema_version": 1, "archive_month": month,
                "extraction_completion": run.manifest["completion_timestamp"],
                "previous_run_id": previous.run_id if previous else None,
                "artifacts": {name: digest(body) for name, body in files.items()}}
    parent.mkdir(parents=True, exist_ok=True)
    audit_path = data / "audit" / current.run_id
    audit_path.mkdir(parents=True, exist_ok=True)
    staging = parent / f".writing-{uuid4().hex}"
    staging.mkdir()
    try:
        for name, body in files.items():
            atomic_write(staging / name, body)
            if digest((staging / name).read_bytes()) != metadata["artifacts"][name]:
                raise ValueError(f"Staged snapshot checksum mismatch for {name}.")
        atomic_json(staging / METADATA, metadata)
        for name, body in audit.items():
            if isinstance(body, bytes):
                atomic_write(audit_path / name, body)
            else:
                atomic_json(audit_path / name, body)
        check_cancel()
        notify("Publishing results", "Committing the validated snapshot.")
        staging.rename(destination)
    finally:
        if staging.exists():
            for name in files.keys() | {METADATA}:
                (staging / name).unlink(missing_ok=True)
            staging.rmdir()
    return ArchivedSnapshot(destination, metadata, current, summary)


def migrate_legacy(data, history, notify=lambda *_: None, check_cancel=lambda: None):
    for legacy in sorted((data / "archive").glob("????-??/snapshot.json")):
        legacy_snapshot = load_snapshot(data, legacy.parent.name)
        if any(item.snapshot.run_id == legacy_snapshot.run_id for item in history):
            continue
        prepared = prepare_consolidation(data, legacy_snapshot.run_id)
        if prepared[3] != (legacy.parent / MASTER_NAME).read_bytes():
            raise ValueError("The legacy CSV bytes differ from the validated consolidation.")
        item = commit_snapshot(data, prepared, history, notify, check_cancel)
        history = sorted([*history, item], key=lambda entry: entry.order)
    return history


def publish_latest(data, item, history):
    if any(entry.order > item.order for entry in history):
        return False
    body = (item.path / MASTER_NAME).read_bytes()
    if digest(body) != item.snapshot.checksum:
        raise ValueError("Publication source checksum mismatch.")
    master = data / "master" / MASTER_NAME
    master.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(master, body)
    return True
