"""Extract or consolidate public ISED 3900 MHz NCLL records."""

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from ncll_client import HttpConfig, SearchError
from ncll_comparison import compare_month
from ncll_consolidation import load_completed_run
from ncll_run import Run, atomic_write, extraction_lock
from ncll_snapshots import catalog, comparison_files
from ncll_workflow import initialize, refresh


PROJECT = Path(__file__).resolve().parent
RUNS = PROJECT / "data" / "runs"
GRID = PROJECT / "config" / "search_grid_3900.csv"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--test", action="store_true", help="Run the three verified live acceptance searches.")
    modes.add_argument("--full", action="store_true", help="Start a fresh nationwide extraction.")
    modes.add_argument("--resume", action="store_true", help="Continue an existing run with its saved configuration.")
    modes.add_argument("--consolidate", action="store_true", help="Build a master CSV from a completed run offline.")
    modes.add_argument("--compare", action="store_true", help="Compare validated monthly snapshots offline.")
    modes.add_argument("--refresh", action="store_true", help="Run the complete manually initiated workflow.")
    modes.add_argument("--migrate", action="store_true", help="Register verified legacy archives offline.")
    parser.add_argument("--run-id")
    parser.add_argument("--month", help="Current archive month in YYYY-MM format.")
    parser.add_argument("--previous-month", help="Explicit earlier archive month in YYYY-MM format.")
    parser.add_argument("--delay", type=float, help="Seconds between requests (default 3).")
    parser.add_argument("--connect-timeout", type=float)
    parser.add_argument("--read-timeout", type=float)
    parser.add_argument("--attempts", type=int)
    parser.add_argument("--backoff", type=float)
    parser.add_argument("--max-retry-wait", type=float)
    parser.add_argument("--max-depth", type=int, help="Maximum geographic subdivision depth (default 3).")
    parser.add_argument("--stagnation-limit", type=int, help="Consecutive nondecreasing overflow levels (default 2).")
    args = parser.parse_args(argv)
    if ((args.resume or args.consolidate) and not args.run_id) or (args.run_id and not (args.resume or args.consolidate or args.refresh)):
        parser.error("--run-id is required for --resume and --consolidate, and optional for --refresh.")
    if args.compare != (args.month is not None) or (args.previous_month is not None and not args.compare):
        parser.error("--compare requires --month and accepts an optional --previous-month.")
    overrides = {name: getattr(args, name) for name in HttpConfig.__dataclass_fields__ if getattr(args, name) is not None}
    if (args.resume or args.consolidate or args.compare or args.refresh or args.migrate) and (overrides or args.max_depth is not None or args.stagnation_limit is not None):
        parser.error("Extraction settings are only accepted when starting a new run.")
    if args.refresh or args.consolidate or args.migrate:
        try:
            if args.migrate:
                state = initialize(PROJECT)
                if state["warnings"]:
                    print("\n".join(state["warnings"]), file=sys.stderr)
                    return 1
                print(f"Validated {len(state['history'])} archived snapshots.")
            else:
                result = refresh(PROJECT, run_id=args.run_id, offline_only=args.consolidate,
                                 emit=lambda event: print(event["message"], flush=True) if event.get("message") else None)
                print(f"Snapshot {result['run_id']} · {result['records']} records.")
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, SearchError) as error:
            print(f"Workflow failed: {error}", file=sys.stderr)
            return 1
    if args.compare:
        try:
            with extraction_lock(RUNS):
                history, invalid = catalog(RUNS.parent)
                if invalid:
                    raise ValueError("\n".join(invalid))
                current = next((item for item in reversed(history) if item.snapshot.month == args.month), None)
                if current and args.previous_month:
                    previous = next((item for item in reversed(history) if item.snapshot.month == args.previous_month
                                     and args.previous_month < args.month), None)
                    if not previous:
                        raise ValueError("No validated snapshot exists for the selected earlier month.")
                    summary, files = comparison_files(previous.snapshot, current.snapshot)
                    target = RUNS.parent / "audit" / current.snapshot.run_id / "comparisons" / previous.snapshot.run_id
                    target.mkdir(parents=True, exist_ok=True)
                    for name, body in files.items():
                        atomic_write(target / name, body)
                    print(target)
                elif current:
                    summary = current.summary
                    print(current.path)
            if not current:
                summary = compare_month(RUNS.parent, args.month, args.previous_month)
            print(f"Validated {summary['mode']} for {args.month} ({summary['emitted_rows']} change or review rows).")
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, SearchError) as error:
            print(f"Comparison failed: {error}", file=sys.stderr)
            return 1
    config = HttpConfig(**overrides)
    if (not all(math.isfinite(value) and value > 0 for value in (config.delay, config.connect_timeout,
            config.read_timeout, config.backoff, config.max_retry_wait)) or not 1 <= config.attempts <= 8):
        parser.error("HTTP timings must be positive and finite and attempts must be between 1 and 8.")
    depth = 3 if args.max_depth is None else args.max_depth
    stagnation = 2 if args.stagnation_limit is None else args.stagnation_limit
    if depth < 0 or stagnation < 1:
        parser.error("Maximum depth must be nonnegative and the stagnation limit must be positive.")
    try:
        with extraction_lock(RUNS):
            run = Run.open(RUNS, args.run_id) if args.resume else None
            if run and run.manifest["mode"] == "full" and run.manifest["completion_status"] == "complete":
                try:
                    load_completed_run(RUNS.parent, args.run_id)
                except (OSError, ValueError, KeyError, TypeError, ArithmeticError, SearchError):
                    month = datetime.fromisoformat(run.manifest["start_timestamp"]).astimezone(timezone.utc).strftime("%Y-%m")
                    archive = RUNS.parent / "archive" / month
                    legacy = archive / "snapshot.json"
                    if (archive / args.run_id).exists() or (legacy.exists()
                            and json.loads(legacy.read_bytes())["run_id"] == args.run_id):
                        raise
                else:
                    print(f"Run {args.run_id} is complete and its saved results validated.")
                    return 0
            deferred = RUNS / ".ised-defer.json"
            if deferred.exists():
                cooldown = json.loads(deferred.read_bytes())
                if datetime.now(timezone.utc) < datetime.fromisoformat(cooldown["until"]):
                    print(f"ISED requests are deferred until {cooldown['until']} ({cooldown['reason']}).", file=sys.stderr)
                    return 1
            if run is None:
                run = Run.create(RUNS, "test" if args.test else "full", GRID, config, depth, stagnation)
            print(f"Run {run.manifest['run_id']} in {run.path}", flush=True)
            complete = run.execute()
            if not complete:
                print(f"Run incomplete. {run.manifest.get('stop_reason') or 'See run_summary.json for unresolved searches.'}",
                      file=sys.stderr, flush=True)
            return 0 if complete else 1
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, SearchError) as error:
        print(f"Extraction could not proceed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
