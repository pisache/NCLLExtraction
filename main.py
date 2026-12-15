"""Extract or consolidate public ISED 3900 MHz NCLL records."""

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from ncll_client import HttpConfig, SearchError
from ncll_comparison import compare_month
from ncll_consolidation import consolidate
from ncll_run import Run, extraction_lock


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
    if (args.resume or args.consolidate) != bool(args.run_id):
        parser.error("--run-id is required for --resume and --consolidate.")
    if args.compare != (args.month is not None) or (args.previous_month is not None and not args.compare):
        parser.error("--compare requires --month and accepts an optional --previous-month.")
    overrides = {name: getattr(args, name) for name in HttpConfig.__dataclass_fields__ if getattr(args, name) is not None}
    if (args.resume or args.consolidate or args.compare) and (overrides or args.max_depth is not None or args.stagnation_limit is not None):
        parser.error("Extraction settings are only accepted when starting a new run.")
    if args.compare:
        try:
            summary = compare_month(RUNS.parent, args.month, args.previous_month)
            print(f"Validated {summary['mode']} for {args.month} ({summary['emitted_rows']} change or review rows).")
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, SearchError) as error:
            print(f"Comparison failed: {error}", file=sys.stderr)
            return 1
    if args.consolidate:
        try:
            summary = consolidate(RUNS.parent, args.run_id)
            print(f"Published {summary['master_records']} records from {args.run_id} to {summary['master_path']}")
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, SearchError) as error:
            print(f"Consolidation failed: {error}", file=sys.stderr)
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
            deferred = RUNS / ".ised-defer.json"
            if deferred.exists():
                cooldown = json.loads(deferred.read_bytes())
                if datetime.now(timezone.utc) < datetime.fromisoformat(cooldown["until"]):
                    print(f"ISED requests are deferred until {cooldown['until']} ({cooldown['reason']}).", file=sys.stderr)
                    return 1
            run = (Run.open(RUNS, args.run_id) if args.resume
                   else Run.create(RUNS, "test" if args.test else "full", GRID, config, depth, stagnation))
            print(f"Run {run.manifest['run_id']} in {run.path}", flush=True)
            complete = run.execute()
            if not complete:
                print(f"Run incomplete. {run.manifest.get('stop_reason') or 'See run_summary.json for unresolved searches.'}",
                      file=sys.stderr, flush=True)
            return 0 if complete else 1
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"Extraction could not proceed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
