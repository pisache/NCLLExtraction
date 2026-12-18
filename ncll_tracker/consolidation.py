"""Validate and consolidate one completed 3900 MHz extraction offline."""

import codecs
import csv
import io
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ncll_tracker.grid_geometry import Location, read_grid
from ncll_tracker.client import (EXPECTED_HEADER, SEARCH_LIMIT, SUCCESS, csv_record_key, read_csv_rows,
                         read_table_page, table_record_key)
from ncll_tracker.run import Run, atomic_json, atomic_write, digest, extraction_lock, geographic_form, search_form
from ncll_tracker.subdivision import uncovered


MASTER_NAME = "NCLL_Canada_Masterlist.csv"
INITIAL_RUN = "20261214T230911332306Z-full"
EXPORT_STATUSES = SUCCESS - {"empty"}


@dataclass(frozen=True)
class TableMatch:
    station_id: str | None
    path: str
    record_number: int


@dataclass(frozen=True)
class Occurrence:
    row: tuple
    search_id: str
    csv_path: str
    record_number: int
    candidates: tuple[TableMatch, ...]

    @property
    def station_id(self):
        ids = {item.station_id for item in self.candidates}
        return next(iter(ids)) if len(ids) == 1 else None


def _location(job):
    form = job["parameters"]
    return Location(float(form["latitude"]), float(form["longitude"]), int(form["searchRadius"]))


def validate_plan(run):
    manifest = run.manifest
    root = run.jobs["3900-nationwide"]
    if root["parent_id"] is not None or root["parameters"] != search_form() or root["kind"] != "nationwide":
        raise ValueError("The saved nationwide search is invalid.")
    if bool(root["status"] == "split") != manifest["grid_activated"]:
        raise ValueError("Grid activation disagrees with the nationwide outcome.")
    if manifest["grid_activated"]:
        expected = {location.search_id: geographic_form(location)
                    for location in read_grid(run.path / manifest["grid_file"])}
        if set(root["children"]) != expected.keys() or any(run.jobs[sid]["kind"] != "grid"
                or run.jobs[sid]["parameters"] != form for sid, form in expected.items()):
            raise ValueError("The fallback plan differs from the validated grid.")
    pending, seen = [root["search_id"]], set()
    while pending:
        sid = pending.pop()
        job = run.jobs[sid]
        if sid in seen or job["search_id"] != sid or job["parameters"]["band"] != "3900":
            raise ValueError(f"Invalid or repeated search {sid} in the search plan.")
        seen.add(sid)
        children = job["children"]
        if job["status"] not in SUCCESS | {"split"} or bool(children) != (job["status"] == "split"):
            raise ValueError(f"Incomplete or inconsistent search {sid} ({job['status']}).")
        if any(run.jobs[child]["parent_id"] != sid for child in children):
            raise ValueError(f"Invalid child references for {sid}.")
        if children and sid != root["search_id"]:
            locations = [_location(run.jobs[child]) for child in children]
            if any(run.jobs[child]["parameters"] != geographic_form(location)
                   for child, location in zip(children, locations)) or not uncovered(_location(job), locations).is_empty:
                raise ValueError(f"Subdivisions do not preserve the area of {sid}.")
        pending.extend(children)
    if seen != run.jobs.keys():
        raise ValueError("The completed plan contains searches disconnected from the nationwide search.")


def checked_artifact(run_path, relative, checksum, folder, seen):
    path = Path(relative)
    if path.is_absolute() or len(path.parts) != 2 or path.parts[0] != folder or path.name in (".", ".."):
        raise ValueError(f"Invalid {folder} artifact reference {relative}.")
    source = (run_path / path).resolve()
    if source.parent != (run_path.resolve() / folder) or source in seen:
        raise ValueError(f"Duplicated or out-of-run artifact {relative}.")
    seen.add(source)
    body = source.read_bytes()
    if digest(body) != checksum:
        raise ValueError(f"Checksum mismatch for {relative}.")
    return body


def read_accepted(run):
    occurrences, artifacts = [], set()
    for sid, job in sorted(run.jobs.items()):
        status = job["status"]
        if status not in EXPORT_STATUSES:
            if (job.get("csv_path") or job.get("table_files") or (status == "empty" and any(
                    job[key] != 0 for key in ("reported_count", "assigned_rows", "ncll_rows")))):
                raise ValueError(f"Unexpected artifacts or result count for {sid}.")
            continue
        if type(job["reported_count"]) is not int or not 0 < job["reported_count"] <= SEARCH_LIMIT:
            raise ValueError(f"Invalid populated result count for {sid}.")
        relative = job["csv_path"]
        content = checked_artifact(run.path, relative, job["csv_sha256"], "raw", artifacts)
        if status == "bom_only":
            if content != codecs.BOM_UTF8 or job["assigned_rows"] != 0:
                raise ValueError(f"Invalid BOM-only export for {sid}.")
            rows = []
        else:
            rows = read_csv_rows(content)
        if bool(rows) != (status == "populated") or len(rows) != job["csv_rows"]:
            raise ValueError(f"Unexpected CSV row count for {sid}.")

        offset, total = 0, None
        candidates = defaultdict(list)
        for page in job["table_files"]:
            if (total is not None and offset >= total) or page["offset"] != offset:
                raise ValueError(f"Unexpected table page for {sid} at offset {offset}.")
            table_path = page["path"]
            body = checked_artifact(run.path, table_path, page["sha256"], "table", artifacts)
            total, entries = read_table_page(body, offset, total, job["reported_count"])
            for index, entry in enumerate(entries, offset + 1):
                if entry["stationType"] == "NCLL_STATION":
                    station = entry.get("stationId")
                    if station is not None and not isinstance(station, str):
                        raise ValueError(f"Invalid stationId type in {table_path}, row {index}.")
                    key = table_record_key(entry)
                    candidates[key].append(TableMatch(station if station and station.strip() else None, table_path, index))
            offset += len(entries)
        if (total is None or total != offset or total != job["assigned_rows"]
                or len(rows) != job["ncll_rows"]
                or Counter(map(csv_record_key, rows)) != Counter({key: len(group) for key, group in candidates.items()})):
            raise ValueError(f"Archived table reconciliation failed for {sid}.")
        occurrences.extend(Occurrence(row, sid, relative, index, tuple(candidates[csv_record_key(row)]))
                           for index, row in enumerate(rows, 1))
    return occurrences


def load_completed_run(data, run_id):
    run = Run.open(data / "runs", run_id)
    summary = json.loads((run.path / "run_summary.json").read_bytes())
    m = run.manifest
    if (any(info.get("mode") != "full" or info.get("completion_status") != "complete"
            or info.get("run_id") != run_id for info in (m, summary))
            or summary.get("eligible_for_consolidation") is not True or summary.get("unresolved") != []
            or not m.get("completion_timestamp") or m["completion_timestamp"] != summary.get("completion_timestamp")
            or m["start_timestamp"] != summary.get("start_timestamp") or summary["planned_searches"] != len(run.jobs)):
        raise ValueError("The extraction run is incomplete or ineligible for consolidation.")
    start = datetime.fromisoformat(m["start_timestamp"])
    finish = datetime.fromisoformat(m["completion_timestamp"])
    if start.tzinfo is None or finish.tzinfo is None or finish < start:
        raise ValueError("The run timestamps are invalid.")
    validate_plan(run)
    occurrences = read_accepted(run)
    counts = Counter(job["status"] for job in run.jobs.values())
    if (counts != summary["status_counts"] or len(occurrences) != summary["downloaded_ncll_rows_before_deduplication"]
            or (run_id == INITIAL_RUN and len(occurrences) != 1205)
            or sum(counts[status] for status in EXPORT_STATUSES) != summary["reconciled_exports"]):
        raise ValueError("Verified input totals disagree with the completed extraction summary.")
    return run, start.astimezone(timezone.utc).strftime("%Y-%m"), occurrences


def csv_bytes(header, rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def row_id(row):
    return digest(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def analyze(occurrences):
    occurrences = list(occurrences)
    by_row, by_auth, station_auth, by_key = (defaultdict(list), defaultdict(set), defaultdict(set), defaultdict(set))
    table_buckets, conflicts = {}, []

    def flag(kind, identifier, rows, detail):
        conflicts.append((kind, identifier, json.dumps(sorted(map(row_id, rows))), detail))

    for item in occurrences:
        row = item.row
        key = csv_record_key(row)
        by_row[row].append(item)
        by_auth[row[2]].add(row)
        by_key[key].add(row)
        table_buckets[item.search_id, key] = item.candidates
        for match in item.candidates:
            if match.station_id is not None:
                station_auth[match.station_id].add(row[2])
    variants = {auth: rows for auth, rows in by_auth.items() if len(rows) > 1}
    for auth, rows in variants.items():
        changed = [column for index, column in enumerate(EXPECTED_HEADER) if len({row[index] for row in rows}) > 1]
        flag("authorization_variants", auth, rows, ", ".join(changed))
    multi_auth = {station: auths for station, auths in station_auth.items() if len(auths) > 1}
    for station, auths in multi_auth.items():
        flag("station_multiple_authorizations", station, set().union(*(by_auth[auth] for auth in auths)),
             ", ".join(sorted(auths)))

    master, provenance, duplicates = [], [], []
    ambiguous, within_search, ambiguous_keys = 0, 0, 0
    multi_station_rows = 0
    for row, group in sorted(by_row.items(), key=lambda entry: (entry[0][2], entry[0])):
        identifier = row_id(row)
        known = defaultdict(list)
        unknown = []
        for item in sorted(group, key=lambda item: (item.search_id, item.record_number)):
            if item.station_id is None:
                unknown.append(item)
            else:
                known[item.station_id].append(item)
        ambiguous += len(unknown)
        candidate_ids = {match.station_id for item in group for match in item.candidates if match.station_id is not None}
        if len(candidate_ids) > 1:
            multi_station_rows += 1
            flag("complete_row_multiple_station_candidates", identifier, {row}, ", ".join(sorted(candidate_ids)))
        if unknown:
            flag("unresolved_station_mapping", identifier, {row}, f"Retained {len(unknown)} ambiguous occurrences separately.")
        if not row[1].strip() or not row[7].strip():
            flag("missing_export_attribute", identifier, {row}, "Missing licensee name or contour.")
        _, _, frequency, bandwidth = csv_record_key(row)
        if bandwidth / 2 > min(frequency - 3900, 3980 - frequency):
            flag("occupied_band_edge", identifier, {row}, "Centre frequency plus or minus half the bandwidth exceeds 3900–3980 MHz.")

        first = len(master)
        for station, entries in sorted(known.items()):
            emit_group(master, provenance, row, identifier, station, entries,
                       max(Counter(item.search_id for item in entries).values()))
        for entry in unknown:
            emit_group(master, provenance, row, identifier, None, [entry], 1)
        retained = len(master) - first
        repeated = len(group) - len({item.search_id for item in group})
        within_search += repeated
        if len(group) > 1:
            duplicates.append((identifier, row[2], len(group), retained, len(group) - retained, repeated, len(unknown)))
    for matches in table_buckets.values():
        ambiguous_keys += len({match.station_id for match in matches}) > 1
    removed = sum(entry[4] for entry in duplicates)
    if set(master) != by_row.keys() or len(master) + removed != len(occurrences):
        raise ValueError("Master rows and duplicate accounting do not match the source records.")
    statistics = {
        "raw_records": len(occurrences), "unique_complete_rows": len(by_row), "master_records": len(master),
        "duplicate_occurrences_removed": removed, "unique_authorizations": len(by_auth),
        "unique_accounts": len({row[0] for row in by_row}),
        "unique_licensee_names": len({row[1] for row in by_row if row[1].strip()}),
        "unique_station_ids": len(station_auth), "authorizations_with_distinct_rows": len(variants),
        "stations_with_multiple_authorizations": len(multi_auth), "rows_with_multiple_station_candidates": multi_station_rows,
        "within_search_repeated_occurrences": within_search, "ambiguous_csv_occurrences": ambiguous,
        "ambiguous_table_buckets": ambiguous_keys, "reconciliation_keys_with_distinct_rows": sum(len(rows) > 1 for rows in by_key.values()),
        "missing_identifiers": {"authorization": 0, "account": 0,
                                "station_id_table_rows": sum(match.station_id is None for bucket in table_buckets.values() for match in bucket),
                                "licensee_name_csv_rows": sum(not item.row[1].strip() for item in occurrences)},
        "conflicts_by_type": dict(Counter(entry[0] for entry in conflicts)),
        "by_licence_type": dict(Counter(row[6] for row in master)),
        "by_bandwidth_mhz": dict(Counter(format(csv_record_key(row)[3].normalize(), "f") for row in master)),
        "by_authorization_status": dict(Counter(row[12] for row in master)),
        "top_licensees": sorted(Counter(row[1] for row in master).items(), key=lambda pair: (-pair[1], pair[0]))[:20],
    }
    return master, provenance, duplicates, sorted(conflicts), statistics


def emit_group(master, provenance, row, identifier, station, entries, copies):
    first = len(master) + 1
    master.extend([row] * copies)
    provenance.append({"row_sha256": identifier, "output_record_numbers": list(range(first, first + copies)),
                       "station_id": station,
                       "sources": [{"search_id": item.search_id, "csv_path": item.csv_path,
                                    "csv_record_number": item.record_number,
                                    "candidate_table_rows": [{"station_id": match.station_id, "path": match.path,
                                                              "assigned_record_number": match.record_number}
                                                             for match in item.candidates]} for item in entries]})


def publish(data, month, snapshot, content, audit):
    archives = data / "archive"
    historical = archives / month
    latest = data / "master"
    audit_path = data / "audit" / snapshot["run_id"]
    if historical.exists():
        metadata = historical / "snapshot.json"
        csv_path = historical / MASTER_NAME
        if not metadata.is_file() or not csv_path.is_file() or json.loads(metadata.read_bytes()) != snapshot or csv_path.read_bytes() != content:
            raise ValueError(f"Archive month {month} already holds a different or unverified snapshot.")
    if archives.exists() and any(path.is_dir() and len(path.name) == 7 and path.name > month
                                 and (path / "snapshot.json").is_file() for path in archives.iterdir()):
        raise ValueError("A newer historical snapshot exists. The latest master would move backwards.")
    for directory in (archives, latest, audit_path):
        directory.mkdir(parents=True, exist_ok=True)
    for name, artifact in audit.items():
        if isinstance(artifact, bytes):
            atomic_write(audit_path / name, artifact)
        else:
            atomic_json(audit_path / name, artifact)
    if not historical.exists():
        staging = archives / f".writing-{uuid4().hex}"
        staging.mkdir()
        try:
            atomic_write(staging / MASTER_NAME, content)
            atomic_json(staging / "snapshot.json", snapshot)
            staging.rename(historical)
        finally:
            if staging.exists():
                (staging / MASTER_NAME).unlink(missing_ok=True)
                (staging / "snapshot.json").unlink(missing_ok=True)
                staging.rmdir()
    atomic_write(latest / MASTER_NAME, content)


def prepare_consolidation(data, run_id):
    run, month, occurrences = load_completed_run(data, run_id)
    rows, provenance, duplicates, conflicts, statistics = analyze(occurrences)
    content = csv_bytes(EXPECTED_HEADER, rows)
    if read_csv_rows(content) != rows:
        raise ValueError("Master CSV did not round-trip without changes.")
    snapshot = {"run_id": run_id, "extraction_start": run.manifest["start_timestamp"],
                "csv_sha256": digest(content), "manifest_sha256": digest((run.path / "manifest.json").read_bytes())}
    summary = {**snapshot, "archive_month": month, "master_path": f"data/master/{MASTER_NAME}", **statistics}
    audit = {"consolidation_summary.json": summary, "record_provenance.json": provenance,
             "duplicate_analysis.csv": csv_bytes(("row_sha256", "authorization_number", "raw_occurrences", "retained",
                                                  "removed", "within_search_repeats", "ambiguous_occurrences"), duplicates)}
    if conflicts:
        audit["record_conflicts.csv"] = csv_bytes(("type", "identifier", "row_sha256s", "detail"), conflicts)
    return run, month, snapshot, content, rows, audit


def consolidate(data, run_id):
    with extraction_lock(data / "runs"):
        _, month, snapshot, content, _, audit = prepare_consolidation(data, run_id)
        publish(data, month, snapshot, content, audit)
        return audit["consolidation_summary.json"]
