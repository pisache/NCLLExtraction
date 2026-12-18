"""Durable run state and adaptive planning for NCLL extraction."""

import csv
import hashlib
import io
import json
import os
import re
import tempfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ncll_tracker.grid_geometry import Location, read_grid
from ncll_tracker.client import Client, HttpConfig, RETRYABLE, SUCCESS, SearchError, search_form
from ncll_tracker.subdivision import subdivide


TERMINAL = SUCCESS | {"split", "unresolvable", "validation_error"}
SCHEMA_VERSION = 1
GRID_NAME = "search_grid_3900.csv"
VALIDATED_GRID_SHA256 = "9e66f92a90828a44bcd9652b33d82bc8d41190dbf688e03f6974a98d7d250e5b"


class OperationCancelled(Exception):
    """The operator requested a stop at a safe checkpoint."""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def digest(content):
    return hashlib.sha256(content).hexdigest()


def atomic_write(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        except BaseException:
            temporary.close()
            staging.unlink(missing_ok=True)
            raise
    try:
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def atomic_json(path, value):
    atomic_write(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


@contextmanager
def extraction_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".extraction.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0, os.SEEK_END)
                if not lock.tell():
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Another extraction process holds the run lock.") from error
        yield
        # Closing the descriptor releases the OS lock, including after process termination.


def geographic_form(location):
    return search_form(f"{location.latitude:.6f}", f"{location.longitude:.6f}", str(location.radius_km))


def new_job(search_id, kind, form, *, parent_id=None, depth=0, expected=None):
    return {"search_id": search_id, "kind": kind, "parameters": form, "parent_id": parent_id, "depth": depth,
            "expected_status": expected, "children": [], "status": "pending", "attempt_count": 0, "attempts": []}


class Run:
    def __init__(self, path, manifest):
        self.path = path
        self.manifest = manifest
        self.jobs = manifest["searches"]
        self.observer = None
        self.check_cancel = lambda: None

    @classmethod
    def create(cls, root, mode, grid, config, max_depth, stagnation_limit):
        grid_content = grid.read_bytes()
        if digest(grid_content) != VALIDATED_GRID_SHA256:
            raise ValueError("The input grid differs from the validated 3900 MHz grid.")
        run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}-{mode}"
        path = root / run_id
        path.mkdir()
        (path / "raw").mkdir()
        (path / "table").mkdir()
        atomic_write(path / GRID_NAME, grid_content)
        if mode == "test":
            initial = [new_job("test-vancouver", "test", geographic_form(Location(49.2827, -123.1207, 100)),
                               expected="populated"),
                       new_job("test-arctic-empty", "test", geographic_form(Location(80, -100, 1)), expected="empty"),
                       new_job("test-header-only", "test", search_form(authorization="011013027-001"),
                               expected="header_only")]
        else:
            initial = [new_job("3900-nationwide", "nationwide", search_form())]
        manifest = {"schema_version": SCHEMA_VERSION, "run_id": run_id, "mode": mode, "band": "3900",
                    "start_timestamp": utc_now(), "completion_timestamp": None, "completion_status": "incomplete",
                    "grid_sha256": digest(grid_content), "grid_file": GRID_NAME, "grid_activated": False,
                    "configuration": {"http": asdict(config), "max_depth": max_depth,
                                      "stagnation_limit": stagnation_limit},
                    "planned_search_ids": [job["search_id"] for job in initial],
                    "searches": {job["search_id"]: job for job in initial}}
        run = cls(path, manifest)
        run.checkpoint()
        return run

    @classmethod
    def open(cls, root, run_id):
        if not re.fullmatch(r"\d{8}T\d{12}Z-(?:test|full)", run_id):
            raise ValueError("Invalid run ID.")
        path = root / run_id
        manifest = json.loads((path / "manifest.json").read_bytes())
        if (manifest["schema_version"] != SCHEMA_VERSION or manifest["run_id"] != run_id
                or manifest["band"] != "3900" or manifest["grid_file"] != GRID_NAME
                or manifest["grid_sha256"] != VALIDATED_GRID_SHA256
                or digest((path / GRID_NAME).read_bytes()) != manifest["grid_sha256"]):
            raise ValueError("Saved run identity, configuration version, or grid checksum is invalid.")
        ids = manifest["planned_search_ids"]
        if len(ids) != len(set(ids)) or set(ids) != manifest["searches"].keys():
            raise ValueError("Saved search plan is inconsistent.")
        return cls(path, manifest)

    def event(self, event, **details):
        record = {"timestamp": utc_now(), "event": event, **details}
        with (self.path / "extraction.log").open("ab") as log:
            log.write(json.dumps(record, ensure_ascii=True).encode("utf-8") + b"\n")
            log.flush()
            os.fsync(log.fileno())
        if self.observer is not None:
            self.observer(record)

    def checkpoint(self):
        atomic_json(self.path / "manifest.json", self.manifest)
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(("search_id", "kind", "band", "latitude", "longitude", "radius_km", "authorization_filter",
                         "parent_id", "depth", "status", "reported_count", "csv_rows", "ncll_rows", "assigned_rows",
                         "attempt_count", "csv_sha256", "csv_path", "error"))
        for search_id in self.manifest["planned_search_ids"]:
            job = self.jobs[search_id]
            form = job["parameters"]
            writer.writerow((search_id, job["kind"], form["band"], form["latitude"], form["longitude"], form["searchRadius"],
                             form["authorizationNumber"], job["parent_id"], job["depth"], job["status"],
                             *(job.get(key) for key in ("reported_count", "csv_rows", "ncll_rows", "assigned_rows", "attempt_count",
                                                        "csv_sha256", "csv_path", "error"))))
        atomic_write(self.path / "search_results.csv", output.getvalue().encode("utf-8"))

    def _add_jobs(self, jobs):
        for job in jobs:
            identifier = job["search_id"]
            if identifier in self.jobs:
                raise ValueError(f"Duplicate planned search ID {identifier}.")
            self.jobs[identifier] = job
            self.manifest["planned_search_ids"].append(identifier)

    def recovery(self):
        for job in self.jobs.values():
            if job["status"] == "running":
                job["status"] = "interrupted"
                job["error"] = "Previous attempt stopped before checkpoint completion."
                job["attempts"][-1].update(status="interrupted", completion_timestamp=utc_now(), error=job["error"])
            if job["status"] not in {"populated", "header_only", "bom_only", "test_mismatch"}:
                continue
            if not job.get("csv_path") or not job.get("table_files"):
                if job["status"] != "test_mismatch":
                    job.update(status="corrupt_artifact", error="Checkpoint is missing required artifact references.")
                continue
            files = [{"path": job["csv_path"], "sha256": job["csv_sha256"]}, *job["table_files"]]
            for item in files:
                try:
                    intact = digest((self.path / item["path"]).read_bytes()) == item["sha256"]
                except OSError:
                    intact = False
                if not intact:
                    job.update(status="corrupt_artifact", error=f"Missing or altered artifact {item['path']}.")
                    self.event("artifact_invalid", search_id=job["search_id"], path=item["path"])
                    break
        self.checkpoint()

    def _overflow(self, job):
        identifier = job["search_id"]
        if job["kind"] == "nationwide":
            children = [new_job(location.search_id, "grid", geographic_form(location), parent_id=identifier)
                        for location in read_grid(self.path / GRID_NAME)]
            if len(children) != 107:
                raise ValueError("Validated grid must contain 107 searches.")
            self.manifest["grid_activated"] = True
        elif job["kind"] == "test":
            job.update(status="test_mismatch", error="Representative search unexpectedly overflowed.")
            return
        else:
            parent = self.jobs[job["parent_id"]]
            streak = parent.get("overflow_streak", 0) + 1 if (
                job["depth"] and job["reported_count"] >= parent["reported_count"]) else 0
            job["overflow_streak"] = streak
            config = self.manifest["configuration"]
            if streak >= config["stagnation_limit"] or job["depth"] >= config["max_depth"]:
                reason = "Overflow did not decrease across consecutive subdivisions." if streak >= config["stagnation_limit"] else "Subdivision depth limit reached."
                job.update(status="unresolvable", error=reason)
                return
            form = job["parameters"]
            location = Location(float(form["latitude"]), float(form["longitude"]), int(form["searchRadius"]))
            locations, coverage = subdivide(location)
            job["subdivision_coverage"] = coverage
            if not coverage["valid"]:
                job.update(status="unresolvable", error=coverage["reason"])
                return
            children = [new_job(f"{identifier}-c{index:02}", "subdivision", geographic_form(location),
                                parent_id=identifier, depth=job["depth"] + 1)
                        for index, location in enumerate(locations, 1)]
        self._add_jobs(children)
        job.update(status="split", children=[child["search_id"] for child in children])
        self.event("overflow_split", search_id=identifier, children=job["children"])

    def _run_job(self, job, client):
        identifier = job["search_id"]
        for retry in range(1, client.config.attempts + 1):
            self.check_cancel()
            attempt = {"number": job["attempt_count"] + 1, "start_timestamp": utc_now(), "status": "running",
                       "table_files": []}
            job["attempts"].append(attempt)
            job.update(attempt_count=attempt["number"], status="running", error=None, reported_count=None,
                       csv_rows=None, ncll_rows=None, assigned_rows=None, csv_path=None, csv_sha256=None, table_files=[])
            self.checkpoint()
            client.event = lambda event, **details: self.event(event, search_id=identifier, attempt=attempt["number"], **details)
            client.event("attempt_started")
            tag = f"{identifier}.a{attempt['number']:03}"

            def archive(offset, content):
                relative = f"table/{tag}.p{offset:04}.json"
                atomic_write(self.path / relative, content)
                attempt["table_files"].append({"path": relative, "sha256": digest(content), "offset": offset})

            try:
                result = client.search(job["parameters"], archive)
            except OperationCancelled:
                job.update(status="interrupted", error="Cancelled by operator.")
                attempt.update(status="interrupted", error=job["error"], completion_timestamp=utc_now())
                self.checkpoint()
                raise
            except SearchError as error:
                values = {"status": error.status, "error": str(error), "reported_count": error.reported,
                          "csv_rows": error.csv_rows, "ncll_rows": error.ncll_rows}
                job.update(values)
                attempt.update(values, completion_timestamp=utc_now())
                client.event("attempt_failed", status=error.status, error=str(error), retry_after=error.retry_after)
                wait = client.retry_delay(error, retry)
                stop = error.status == "access_denied" or (error.status == "rate_limited"
                        and (retry == client.config.attempts or wait > client.config.max_retry_wait))
                stop |= error.retry_after is not None and wait > client.config.max_retry_wait
                if stop:
                    self.manifest["stop_reason"] = f"{identifier}: {error}"
                    if error.status != "access_denied":
                        seconds = max(error.retry_after or 0, client.config.max_retry_wait)
                        until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
                        self.manifest["defer_until"] = until
                        atomic_json(self.path.parent / ".ised-defer.json", {"until": until, "reason": str(error)})
                self.checkpoint()
                if stop:
                    return False
                if error.status not in RETRYABLE or retry == client.config.attempts:
                    return True
                client.event("retry_scheduled", delay_seconds=wait)
                client.sleep(wait)
                continue

            values = {"status": result.status, "reported_count": result.reported, "csv_rows": result.csv_rows,
                      "ncll_rows": result.ncll_rows, "assigned_rows": result.assigned_rows}
            if result.csv_bytes is not None:
                relative = f"raw/{tag}.csv"
                atomic_write(self.path / relative, result.csv_bytes)
                values.update(csv_path=relative, csv_sha256=digest(result.csv_bytes))
            job.update(values, table_files=attempt["table_files"])
            attempt.update(values, completion_timestamp=utc_now())
            if result.status == "overflow":
                self._overflow(job)
            elif job["expected_status"] and job["expected_status"] != result.status:
                job.update(status="test_mismatch", error=f"Expected {job['expected_status']}, got {result.status}.")
            client.event("search_completed", status=job["status"], reported=result.reported, ncll_rows=result.ncll_rows)
            self.checkpoint()
            print(f"{identifier} {job['status']} (reported {result.reported}, NCLL {result.ncll_rows})", flush=True)
            return True

    def execute(self, client_factory=Client, *, cancel=None):
        def check_cancel():
            if cancel is not None and cancel.is_set():
                raise OperationCancelled("Cancelled by operator. Checkpoint saved.")

        self.check_cancel = check_cancel
        self.manifest.update(stop_reason=None, defer_until=None)
        self.recovery()
        if self.complete():
            # Resume verifies artifacts even when no more HTTP requests are needed.
            summary = self.finish()
            return summary["completion_status"] == "complete"
        self.manifest.update(completion_status="incomplete", completion_timestamp=None)
        self.checkpoint()
        self.event("execution_started")
        client = client_factory(HttpConfig(**self.manifest["configuration"]["http"]), self.event)
        if cancel is not None:
            client.check_cancel = check_cancel
            if client_factory is Client:
                def pause(seconds):
                    cancel.wait(seconds)
                    check_cancel()
                client.sleep = pause
        try:
            # The ordered plan grows as overflow branches are checkpointed.
            for identifier in self.manifest["planned_search_ids"]:
                check_cancel()
                job = self.jobs[identifier]
                if job["status"] not in TERMINAL and not self._run_job(job, client):
                    break
        except OperationCancelled as error:
            self.manifest["stop_reason"] = str(error)
        except KeyboardInterrupt:
            self.manifest["stop_reason"] = "Interrupted by operator."
        except Exception as error:
            self.manifest["stop_reason"] = f"{type(error).__name__}: {error}"
            self.event("execution_error", error=self.manifest["stop_reason"])
        finally:
            self.event("execution_stopped", reason=self.manifest["stop_reason"])
            summary = self.finish()
        return summary["completion_status"] == "complete"

    def complete(self):
        return all(job["status"] in SUCCESS | {"split"} and (job["status"] != "split" or job["children"])
                   for job in self.jobs.values())

    def _journal_metrics(self):
        count, seconds, started, previous = 0, 0.0, None, None
        log = self.path / "extraction.log"
        if not log.exists():
            return 0, 0.0
        for line in log.read_bytes().splitlines():
            try:
                data = json.loads(line)
            except ValueError:
                continue  # An interrupted log append does not invalidate the manifest.
            at = datetime.fromisoformat(data["timestamp"])
            match data["event"]:
                case "http_request":
                    count += 1
                case "execution_started":
                    if started is not None:
                        seconds += (previous - started).total_seconds()
                    started = at
                case "execution_stopped" if started is not None:
                    seconds += (at - started).total_seconds()
                    started = None
            previous = at
        if started is not None:
            seconds += (previous - started).total_seconds()
        return count, round(seconds, 3)

    def finish(self):
        complete = self.complete() and not self.manifest.get("stop_reason")
        status = "complete" if complete else "incomplete"
        self.manifest.update(completion_status=status,
                             completion_timestamp=(self.manifest.get("completion_timestamp") or utc_now()) if complete else None,
                             last_checkpoint_timestamp=utc_now())
        self.checkpoint()
        counts = Counter(job["status"] for job in self.jobs.values())
        http_requests, elapsed = self._journal_metrics()
        unresolved = [{"search_id": job["search_id"], "status": job["status"], "error": job.get("error")}
                      for job in self.jobs.values() if job["status"] not in SUCCESS | {"split"}]
        summary = {"run_id": self.manifest["run_id"], "mode": self.manifest["mode"], "completion_status": status,
                   "start_timestamp": self.manifest["start_timestamp"],
                   "completion_timestamp": self.manifest["completion_timestamp"], "grid_activated": self.manifest["grid_activated"],
                   "planned_searches": len(self.jobs), "unique_geographic_searches_attempted": sum(
                        bool(job["attempt_count"] and job["parameters"]["latitude"]) for job in self.jobs.values()),
                   "geographic_attempts_including_retries": sum(job["attempt_count"] for job in self.jobs.values()
                                                                if job["parameters"]["latitude"]),
                   "status_counts": dict(counts), "overflow_searches": sum(
                        any(a["status"] == "overflow" for a in job["attempts"]) for job in self.jobs.values()),
                   "subdivision_searches_planned": sum(job["kind"] == "subdivision" for job in self.jobs.values()),
                   "reconciled_exports": counts["populated"] + counts["header_only"] + counts["bom_only"],
                   "downloaded_ncll_rows_before_deduplication": sum(job.get("csv_rows") or 0 for job in self.jobs.values()
                                                                    if job["status"] in SUCCESS),
                   "http_requests": http_requests, "elapsed_seconds": elapsed, "unresolved": unresolved,
                   "stop_reason": self.manifest.get("stop_reason"), "defer_until": self.manifest.get("defer_until"),
                   "eligible_for_consolidation": complete and self.manifest["mode"] == "full"}
        atomic_json(self.path / "run_summary.json", summary)
        return summary
