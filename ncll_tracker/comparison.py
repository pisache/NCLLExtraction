"""Validate consolidated monthly snapshots and compare public 3900 MHz NCLL records offline."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime

from shapely import from_wkt
from shapely.errors import GEOSException

from ncll_tracker.client import EXPECTED_HEADER, SearchError, csv_record_key, read_csv_rows
from ncll_tracker.consolidation import MASTER_NAME, analyze, csv_bytes, load_completed_run, row_id
from ncll_tracker.run import atomic_json, atomic_write, digest, extraction_lock


EXTRA_COLUMNS = ("Change types", "Changed fields", "Previous values", "Current values", "Previous snapshot month",
                 "Current snapshot month", "Match confidence", "Review notes", "Match candidates")
CHANGE_CLASSES = ("NEW_LICENSEE", "NEW_ACCOUNT", "NEW_AUTHORIZATION", "STATUS_CHANGED", "SPECTRUM_CHANGED",
                  "CONTOUR_CHANGED", "OTHER_MODIFIED", "NO_LONGER_LISTED", "AMBIGUOUS_MATCH")


def month_date(month):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError(f"Expected a month in YYYY-MM format, got {month}.")
    return date.fromisoformat(month + "-01")


def month_sequence(previous, current):
    if previous is None:
        return []
    first, last = month_date(previous), month_date(current)
    return [f"{index // 12:04}-{index % 12 + 1:02}"
            for index in range(first.year * 12 + first.month, last.year * 12 + last.month - 1)]


@dataclass(frozen=True)
class Record:
    number: int
    row: tuple
    station: str | None = None
    fingerprint: str = field(init=False)
    spectrum: tuple = field(init=False)
    geometry: object = field(init=False, repr=False, compare=False)
    geometry_issue: str | None = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "fingerprint", row_id(self.row))
        object.__setattr__(self, "spectrum", csv_record_key(self.row)[2:])
        contour = self.row[7]
        geometry, issue = None, None
        if not contour.strip():
            issue = "missing contour"
        else:
            try:
                parsed = from_wkt(contour)
                if parsed.geom_type not in {"Polygon", "MultiPolygon"} or parsed.is_empty or not parsed.is_valid:
                    issue = "empty, invalid, or nonpolygonal contour"
                else:
                    geometry = parsed
            except (GEOSException, ValueError):
                issue = "unparseable contour WKT"
        object.__setattr__(self, "geometry", geometry)
        object.__setattr__(self, "geometry_issue", issue)

    @property
    def authorization(self):
        return self.row[2]

    @property
    def account(self):
        return self.row[0]

    @property
    def licensee(self):
        return self.row[1]


@dataclass(frozen=True)
class Snapshot:
    month: str
    records: tuple[Record, ...]
    run_id: str
    checksum: str
    scope: tuple[str, str]
    extraction_start: str | None = None


def load_snapshot(data, month):
    month_date(month)
    directory = data / "archive" / month
    metadata = json.loads((directory / "snapshot.json").read_bytes())
    raw = (directory / MASTER_NAME).read_bytes()
    checksum = digest(raw)
    if checksum != metadata["csv_sha256"]:
        raise ValueError(f"Snapshot CSV checksum mismatch for {month}.")
    rows = read_csv_rows(raw)
    run_id = metadata["run_id"]
    run, run_month, occurrences = load_completed_run(data, run_id)
    manifest = run.manifest
    if (run_month != month or metadata["extraction_start"] != manifest["start_timestamp"]
            or metadata["manifest_sha256"] != digest((run.path / "manifest.json").read_bytes())):
        raise ValueError(f"Archive metadata disagrees with the completed run for {month}.")
    expected_rows, provenance, _, _, _ = analyze(occurrences)
    if rows != expected_rows:
        raise ValueError(f"Archived master rows disagree with the consolidated run for {month}.")
    provenance_file = data / "audit" / run_id / "record_provenance.json"
    if provenance_file.exists() and json.loads(provenance_file.read_bytes()) != provenance:
        raise ValueError(f"Saved provenance disagrees with archived search evidence for {month}.")
    stations = {index: group["station_id"] for group in provenance for index in group["output_record_numbers"]}
    records = tuple(Record(number, row, stations[number]) for number, row in enumerate(rows, 1))
    return Snapshot(month, records, run_id, checksum, (manifest["band"], manifest["grid_sha256"]))


def earlier_snapshot(data, current, explicit=None):
    if explicit is not None and month_date(explicit) >= month_date(current.month):
        raise ValueError("The previous month must be earlier than the comparison month.")
    available = []
    for path in (data / "archive").iterdir():
        if not path.is_dir():
            continue
        try:
            candidate = month_date(path.name)
        except ValueError:
            continue
        if candidate < month_date(current.month):
            available.append(path.name)
    available.sort(reverse=True)
    skipped, previous = [], None
    for month in [explicit] if explicit else available:
        try:
            candidate = load_snapshot(data, month)
            if candidate.scope != current.scope:
                raise ValueError("The archived extraction scope differs from the current snapshot.")
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, SearchError) as error:
            if explicit:
                raise ValueError(f"Previous snapshot {month} failed validation: {error}") from error
            skipped.append({"month": month, "reason": str(error)})
            continue
        previous = candidate
        break
    if explicit:
        skipped.extend({"month": month, "reason": "Explicit previous month selected."}
                       for month in available if explicit < month)
    oldest = previous.month if previous else min(available, default=None)
    missing = [month for month in month_sequence(oldest, current.month) if month not in available]
    return previous, skipped, missing


def same_contour(old, new):
    if old.geometry is None or new.geometry is None:
        return None
    try:
        return old.geometry.equals(new.geometry)
    except GEOSException:
        return None


def area_relationship(old, new):
    if old.geometry is None or new.geometry is None:
        return False, False
    try:
        overlaps = old.geometry.relate_pattern(new.geometry, "2********")
        nested = overlaps and not old.geometry.equals(new.geometry) and (
            old.geometry.covers(new.geometry) or new.geometry.covers(old.geometry))
        return overlaps, nested
    except GEOSException:
        return False, False


def record_groups(records, attr):
    groups = defaultdict(list)
    for record in records:
        groups[getattr(record, attr)].append(record)
    return groups


def evidence(old, new):
    return [name for name, agrees in (("stationId", old.station is not None and old.station == new.station),
                                     ("spectrum", old.spectrum == new.spectrum),
                                     ("contour", same_contour(old, new))) if agrees]


def mutually_unique(edges):
    counts_old = Counter(old for old, _ in edges)
    counts_new = Counter(new for _, new in edges)
    return [(old, new) for old, new in edges if counts_old[old] == counts_new[new] == 1]


def strongest_edges(candidates):
    best_old, best_new = defaultdict(int), defaultdict(int)
    for (old, new), signals in candidates.items():
        best_old[old] = max(best_old[old], len(signals))
        best_new[new] = max(best_new[new], len(signals))
    # Count each endpoint's top choices independently. A competing tie stays unresolved.
    counts_old = Counter(old for (old, _), signals in candidates.items() if len(signals) == best_old[old])
    counts_new = Counter(new for (_, new), signals in candidates.items() if len(signals) == best_new[new])
    return [(old, new) for (old, new), signals in candidates.items()
            if counts_old[old] == counts_new[new] == 1 and len(signals) == best_old[old] == best_new[new]]


def match_candidates(previous, current):
    old_by, new_by = (record_groups(snapshot.records, "authorization") for snapshot in (previous, current))
    pairs = []
    for auth in sorted(old_by.keys() & new_by.keys()):
        old, new = old_by[auth], new_by[auth]
        exact = {(left, right): "exact row" for left in old for right in new
                 if left.fingerprint == right.fingerprint and left.row == right.row}
        confirmed = mutually_unique(exact)
        for left, right in confirmed:
            pairs.append((left, right, exact[left, right]))
        used_old, used_new = ({pair[index] for pair in confirmed} for index in (0, 1))
        threshold = 1 if len(old) == len(new) == 1 else 2
        candidates = {}
        for left in old:
            for right in new:
                if left in used_old or right in used_new or left.account != right.account:
                    continue
                signals = evidence(left, right)
                if (signals == ["spectrum"] and left.geometry is not None and right.geometry is not None
                        and not area_relationship(left, right)[0]):
                    continue
                if len(signals) >= threshold:
                    candidates[left, right] = signals
        for left, right in strongest_edges(candidates):
            pairs.append((left, right, "authorization + account + " + " + ".join(candidates[left, right])))

    used_old, used_new = ({pair[index] for pair in pairs} for index in (0, 1))
    review = defaultdict(dict)
    new_by_station = record_groups(current.records, "station")
    new_by_spectrum = defaultdict(list)
    for right in current.records:
        new_by_spectrum[right.account, right.spectrum].append(right)
    for left in previous.records:
        same_id = new_by.get(left.authorization, [])
        related = set(same_id) | set(new_by_spectrum[left.account, left.spectrum])
        if left.station is not None:
            related.update(new_by_station[left.station])
        for right in related:
            if left in used_old and right in used_new:
                continue
            reason = None
            if left.authorization == right.authorization:
                reason = ("possible authorization reuse or transfer across accounts" if left.account != right.account
                          else "shared authorization with unresolved identity or multiplicity")
            elif left.station is not None and left.station == right.station:
                reason = "stationId repeated across different authorizations"
            elif left.account == right.account and left.spectrum == right.spectrum:
                overlaps, nested = area_relationship(left, right)
                if overlaps and (nested or (left not in used_old and right not in used_new)):
                    reason = "same account and spectrum with overlapping contours across authorizations"
            if reason:
                review[("previous", left)][("current", right)] = reason
                review[("current", right)][("previous", left)] = reason
    return pairs, used_old, used_new, review


def review_groups(review):
    pending = set(review)
    groups = []
    ordering = lambda node: (node[0], node[1].number)
    while pending:
        frontier = [min(pending, key=ordering)]
        members, reasons = set(), set()
        while frontier:
            node = frontier.pop()
            if node in members:
                continue
            members.add(node)
            reasons.update(review[node].values())
            frontier.extend(review[node])
        pending.difference_update(members)
        before = sorted(record.number for side, record in members if side == "previous")
        after = sorted(record.number for side, record in members if side == "current")
        shapes = (["potential split"] if len(after) > 1 else []) + (["potential merge"] if len(before) > 1 else [])
        groups.append({"previous_record_numbers": before, "current_record_numbers": after,
                       "reasons": sorted(reasons), "patterns": shapes})
    return groups


def field_changes(old, new):
    changed = {index for index, (left, right) in enumerate(zip(old.row, new.row)) if left != right}
    for offset, index in enumerate((9, 10)):
        if old.spectrum[offset] == new.spectrum[offset]:
            changed.discard(index)
    notes = []
    if 7 in changed:
        equivalent = same_contour(old, new)
        if equivalent is not False:
            changed.discard(7)
        if equivalent is None:
            notes.append("Contour text differs and a semantic geometry comparison could not be established.")
    return sorted(changed), notes


def make_entry(old, new, types, confidence, fields=(), notes=(), candidates=()):
    return {"previous": old, "current": new, "types": types, "fields": tuple(EXPECTED_HEADER[index] for index in fields),
            "notes": list(notes), "confidence": confidence, "candidates": list(candidates)}


def name_changes(old, new):
    old_names, new_names = (defaultdict(set), defaultdict(set))
    for record in old:
        if record.licensee.strip():
            old_names[record.account].add(record.licensee)
    for record in new:
        if record.licensee.strip():
            new_names[record.account].add(record.licensee)
    return [{"account": account, "previous_names_no_longer_seen_for_account": sorted(old_names[account] - new_names[account]),
             "new_names_for_account": sorted(new_names[account] - old_names[account])}
            for account in sorted(old_names.keys() & new_names.keys())
            if old_names[account] - new_names[account] and new_names[account] - old_names[account]]


def snapshot_metadata(snapshot):
    records = snapshot.records
    auth = Counter(record.authorization for record in records)
    stations = Counter(record.station for record in records if record.station is not None)
    return {"month": snapshot.month, "run_id": snapshot.run_id, "csv_sha256": snapshot.checksum, "records": len(records),
            "unique_authorizations": len(auth), "duplicate_authorizations": {key: n for key, n in sorted(auth.items()) if n > 1},
            "unique_accounts": len({record.account for record in records}),
            "unique_licensee_names": len({record.licensee for record in records if record.licensee.strip()}),
            "unique_known_station_ids": len(stations), "missing_station_ids": len(records) - stations.total(),
            "duplicate_station_ids": {key: n for key, n in sorted(stations.items()) if n > 1},
            "authorization_status_counts": dict(sorted(Counter(record.row[12] for record in records).items()))}


def compare_snapshots(previous, current):
    if previous:
        if previous.extraction_start and current.extraction_start:
            earlier = (datetime.fromisoformat(previous.extraction_start), previous.run_id) < (
                datetime.fromisoformat(current.extraction_start), current.run_id)
        else:
            earlier = month_date(previous.month) < month_date(current.month)
        if previous.scope != current.scope or not earlier:
            raise ValueError("The comparison requires an earlier snapshot with the same extraction scope.")
    summary = {"comparison_validation_status": "validated", "mode": "comparison" if previous else "baseline",
               "band": current.scope[0], "grid_sha256": current.scope[1], "current_snapshot": snapshot_metadata(current),
               "previous_snapshot": snapshot_metadata(previous) if previous else None,
               "previous_record_count": len(previous.records) if previous else None,
               "current_record_count": len(current.records),
               "net_record_count_change": len(current.records) - len(previous.records) if previous else None,
               "newly_observed_licensee_names": [], "newly_observed_accounts": [], "new_authorizations": [],
               "modified_authorizations": [], "authorization_status_transitions": [], "spectrum_changes": 0,
               "contour_changes": 0, "records_no_longer_listed": 0, "ambiguous_matches": 0,
               "ambiguous_previous_records": 0, "ambiguous_current_records": 0, "ambiguity_groups": [],
               "unchanged_records": 0, "unchanged_exact_records": 0, "geometry_review_only_records": 0,
               "contour_comparison_reviews": [], "matched_with_changed_known_station_id": 0,
               "matched_with_missing_station_id": 0,
               "modified_records": 0, "newly_listed_records": 0, "possible_licensee_name_changes": [], "sales_leads": []}
    snapshots = (previous, current) if previous else (current,)
    summary["geometry_issues"] = [{"month": snap.month, "record_number": record.number,
                                   "authorization": record.authorization, "issue": record.geometry_issue}
                                  for snap in snapshots for record in snap.records if record.geometry_issue]
    if previous is None:
        summary["change_counts"] = dict.fromkeys(CHANGE_CLASSES, 0)
        summary["emitted_rows"] = 0
        return summary, []

    pairs, used_old, used_new, review = match_candidates(previous, current)
    old_names = {record.licensee for record in previous.records}
    old_accounts = {record.account for record in previous.records}
    summary["newly_observed_licensee_names"] = sorted({record.licensee for record in current.records
                                                       if record.licensee.strip() and record.licensee not in old_names})
    summary["newly_observed_accounts"] = sorted({record.account for record in current.records} - old_accounts)
    summary["possible_licensee_name_changes"] = name_changes(previous.records, current.records)
    rename_accounts = {row["account"] for row in summary["possible_licensee_name_changes"]}
    entries = []
    old_auths = {record.authorization for record in previous.records}
    transitions = Counter()
    modified_auth, added_auth = set(), set()
    for left, right, confidence in pairs:
        fields, notes = field_changes(left, right)
        if left.station is None or right.station is None:
            summary["matched_with_missing_station_id"] += 1
        elif left.station != right.station:
            summary["matched_with_changed_known_station_id"] += 1
        if notes:
            summary["contour_comparison_reviews"].append({"authorization": left.authorization,
                                                          "previous_record_number": left.number,
                                                          "current_record_number": right.number,
                                                          "reason": notes[0]})
        types = set()
        if 12 in fields:
            types.add("STATUS_CHANGED")
            transitions[left.row[12], right.row[12]] += 1
        if {9, 10}.intersection(fields):
            types.add("SPECTRUM_CHANGED")
        if 7 in fields:
            types.add("CONTOUR_CHANGED")
        if set(fields) - {7, 9, 10, 12}:
            types.add("OTHER_MODIFIED")
        if fields:
            modified_auth.add(right.authorization)
            summary["modified_records"] += 1
        elif notes:
            summary["geometry_review_only_records"] += 1
        else:
            summary["unchanged_records"] += 1
            summary["unchanged_exact_records"] += left.row == right.row
        if fields or notes:
            entries.append(make_entry(left, right, types, confidence, fields, notes))
    for side, records, used in (("previous", previous.records, used_old), ("current", current.records, used_new)):
        for record in records:
            if record in used:
                continue
            is_current = side == "current"
            related = review.get((side, record), {})
            if related:
                types = {"AMBIGUOUS_MATCH"}
                notes = sorted(set(related.values()))
                possible = [{"side": direction, "record_number": other.number, "authorization": other.authorization,
                             "account": other.account, "station_id": other.station, "reason": reason}
                            for (direction, other), reason in sorted(related.items(), key=lambda item: item[0][1].number)]
                summary[f"ambiguous_{side}_records"] += 1
                confidence = "manual review"
            else:
                types = {"NEW_AUTHORIZATION" if is_current else "NO_LONGER_LISTED"}
                notes, possible = [], []
                confidence = "no related candidate"
                if is_current:
                    added_auth.add(record.authorization)
                    summary["newly_listed_records"] += 1
                else:
                    summary["records_no_longer_listed"] += 1
            entries.append(make_entry(None if is_current else record, record if is_current else None,
                                      types, confidence, notes=notes, candidates=possible))

    leads = defaultdict(set)
    for entry in entries:
        record = entry["current"]
        if record is None:
            continue
        if record.licensee.strip() and record.licensee not in old_names:
            entry["types"].add("NEW_LICENSEE")
            leads.setdefault(record.licensee, set())
        if record.account not in old_accounts:
            entry["types"].add("NEW_ACCOUNT")
        if "NEW_AUTHORIZATION" in entry["types"] and record.licensee.strip():
            leads[record.licensee].add(record.authorization)
        if record.account in rename_accounts and (entry["previous"] is None or entry["previous"].licensee != record.licensee):
            entry["notes"].append("Possible name change on an existing account.")

    counts = Counter(tag for entry in entries for tag in entry["types"])
    summary.update(new_authorizations=sorted(added_auth - old_auths), modified_authorizations=sorted(modified_auth),
                   authorization_status_transitions=[{"previous": left, "current": right, "records": count}
                                                     for (left, right), count in sorted(transitions.items())],
                   spectrum_changes=counts["SPECTRUM_CHANGED"], contour_changes=counts["CONTOUR_CHANGED"],
                   ambiguity_groups=review_groups(review), ambiguous_matches=counts["AMBIGUOUS_MATCH"],
                   change_counts={tag: counts[tag] for tag in CHANGE_CLASSES}, emitted_rows=len(entries),
                   sales_leads=[{"licensee_name": name, "newly_observed_name": name not in old_names,
                                 "new_authorizations": sorted(auths)} for name, auths in sorted(leads.items())])
    matched = summary["modified_records"] + summary["unchanged_records"] + summary["geometry_review_only_records"]
    if (matched + summary["records_no_longer_listed"] + summary["ambiguous_previous_records"] != len(previous.records)
            or matched + summary["newly_listed_records"] + summary["ambiguous_current_records"] != len(current.records)):
        raise ValueError("Monthly comparison record accounting failed.")
    return summary, entries


def render_changes(entries, previous_month, current_month, snapshot_ids=None):
    def values(record):
        return dict(zip(EXPECTED_HEADER, record.row)) if record else None

    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def sort_key(entry):
        record = entry["current"] or entry["previous"]
        return record.authorization, entry["current"] is None, record.number

    rows = []
    for entry in sorted(entries, key=sort_key):
        old, new = entry["previous"], entry["current"]
        rows.append((*(new or old).row, ", ".join(tag for tag in CHANGE_CLASSES if tag in entry["types"]),
                     encode(entry["fields"]), encode(values(old)), encode(values(new)), previous_month or "", current_month,
                     entry["confidence"], " ".join(entry["notes"]), encode(entry["candidates"]), *(snapshot_ids or ())))
    identifiers = ("Previous snapshot ID", "Current snapshot ID") if snapshot_ids else ()
    return csv_bytes([*EXPECTED_HEADER, *EXTRA_COLUMNS, *identifiers], rows)


def render_summary(summary):
    current, previous = summary["current_snapshot"], summary["previous_snapshot"]
    lines = [f"# NCLL monthly summary for {current['month']}", "",
             f"The validated 3900 MHz snapshot contains **{current['records']:,} records** from `{current['run_id']}`.", ""]
    if previous:
        delta = summary["net_record_count_change"]
        lines.extend([f"Compared with **{previous['month']}** ({previous['records']:,} records). Net change **{delta:+,}**.", ""])
    else:
        lines.extend(["No earlier successful comparison snapshot was available. This is a baseline, so no changes or sales leads were inferred.", ""])
    lines.extend(["| Measure | Count |", "| --- | ---: |"])
    for name, count in (("Unique authorization numbers", current["unique_authorizations"]),
                        ("Unique accounts", current["unique_accounts"]), ("Unique licensee names", current["unique_licensee_names"]),
                        ("Unique known station IDs", current["unique_known_station_ids"]),
                        ("Newly observed licensee names", len(summary["newly_observed_licensee_names"])),
                        ("Newly observed accounts", len(summary["newly_observed_accounts"])),
                        ("Newly listed authorizations", len(summary["new_authorizations"])),
                        ("Modified authorizations", len(summary["modified_authorizations"])),
                        ("Status transitions", sum(item["records"] for item in summary["authorization_status_transitions"])),
                        ("Spectrum changes", summary["spectrum_changes"]), ("Contour changes", summary["contour_changes"]),
                        ("Records no longer listed", summary["records_no_longer_listed"]),
                        ("Ambiguous record occurrences", summary["ambiguous_matches"]),
                        ("Unchanged matched records", summary["unchanged_records"]),
                        ("Geometry issues", len(summary["geometry_issues"])),
                        ("Indeterminate contour comparisons", len(summary["contour_comparison_reviews"]))):
        lines.append(f"| {name} | {count:,} |")
    lines.extend(["", "## Current authorization statuses", ""])
    lines.extend(f"- {status or '(blank)'} — {count:,}" for status, count in current["authorization_status_counts"].items())
    lines.extend(["", "## Historical months", "",
                  "Missing months — " + (", ".join(summary["missing_months"]) or "none detected") + "."])
    if summary["skipped_months"]:
        lines.append("")
    for skipped in summary["skipped_months"]:
        lines.append(f"- {skipped['month']} — {skipped['reason']}")
    if summary["sales_leads"]:
        lines.extend(["", "## Potential sales leads", "",
                      "Newly observed names can include name changes on existing accounts.", ""])
        for item in summary["sales_leads"]:
            detail = []
            if item["newly_observed_name"]:
                detail.append("newly observed name")
            if item["new_authorizations"]:
                detail.append("newly listed authorizations " + ", ".join(item["new_authorizations"]))
            name = " ".join(item["licensee_name"].splitlines())
            lines.append(f"- {name} — {', '.join(detail)}")
    lines.extend(["", "The JSON summary includes entity lists, status transitions, potential name changes and review groups. "
                  "A missing listing alone does not establish revocation. Public records labelled In progress do not establish the full population of pending applications.", ""])
    return "\n".join(lines).encode("utf-8")


def compare_month(data, month, previous_month=None):
    with extraction_lock(data / "runs"):
        current = load_snapshot(data, month)
        previous, skipped, missing = earlier_snapshot(data, current, previous_month)
        summary, entries = compare_snapshots(previous, current)
        summary.update(skipped_months=skipped, missing_months=missing)
        changes = render_changes(entries, previous.month if previous else None, current.month)
        report = render_summary(summary)
        directory = data / "archive" / month
        atomic_write(directory / "monthly_changes.csv", changes)
        atomic_write(directory / "monthly_summary.md", report)
        atomic_json(directory / "monthly_summary.json", summary)
        return summary
