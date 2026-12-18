import csv
import codecs
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import requests

from ncll_tracker.ised import EXPECTED_HEADER
from ncll_tracker.grid_geometry import GRID_PATH, Location
from ncll_tracker.client import Client, HttpConfig, Result, SearchError, interpret_search, retry_after_seconds, search_form
from ncll_tracker.run import Run, extraction_lock, geographic_form, new_job
from ncll_tracker.subdivision import subdivide, uncovered


LINK = ("/NCLLBrowserSLB/downloadSearchResultCSV?stationType=NCLL_STATION&"
        "searchType=NCLL_BROWSER_FREQUENCY_ASSIGNED_SEARCH_RESULT&band=3900")
EMPTY = "<div class='alert-messages'><div class='alert'><b>No results</b><br>No results were found.</div></div>"
OVERFLOW = ("<div class='alert-messages'><div class='alert alert-danger'>Too many search results to display"
            "<br>2,002 search results were found. A maximum of 1,000 results can be displayed.</div></div>")
ROW = ["0000123", "Example", "00123-001", "", "NCLL", "3900 MHz", "Low power", "", "Outdoor", "3910.00",
       "20.0", "2025-01-01", "Granted"]
TABLE_ROW = {"authorizationNumber": '<a href="/NCLLBrowserSLB/showResultDetails?recordId=21">00123-001</a>',
             "accountNumber": "0000123", "stationId": "21", "stationType": "NCLL_STATION",
             "centreFrequencyFormatted": "3910.0000", "bandwidthFormatted": "20.000"}


def populated(count, link=LINK):
    return (f"<div class='alert-messages'><div class='alert alert-success'><b>{count} search results were found"
            f"</b></div></div><a href='{link.replace('&', '&amp;')}'>Download</a>"
            "<my-sp-table source='/NCLLBrowserSLB/getTableSearchResult?searchType=example'></my-sp-table>")


def csv_content(*rows, header=EXPECTED_HEADER):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def page(rows, total=None, offset=0):
    return json.dumps({"success": True, "offset": offset, "max": 100, "totalAmount": len(rows) if total is None else total,
                       "result": json.dumps(rows), "tableColumns": "[]"}).encode()


def response(body=b"", media="text/html", status=200, **headers):
    content = body.encode() if isinstance(body, str) else body
    return SimpleNamespace(status_code=status, headers={"Content-Type": media, **headers}, content=content,
                           text=content.decode("utf-8", errors="replace"))


class HttpQueue:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.sessions = []

    def __call__(self):
        session = SimpleNamespace()
        requests_seen = []
        self.sessions.append(requests_seen)

        class Session:
            def __enter__(self):
                return session

            def __exit__(self, *_):
                return None

        def request(method, url, **kwargs):
            requests_seen.append((method, url, kwargs))
            answer = self.responses.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        session.request = request
        return Session()


class ClientTests(unittest.TestCase):
    def verify(self, *replies):
        transport = HttpQueue(*replies)
        archives = []
        client = Client(HttpConfig(delay=0), lambda *_args, **_kwargs: None, session_factory=transport)
        result = client.search(search_form(), lambda *data: archives.append(data))
        self.assertEqual(transport.responses, [])
        return transport, result, archives

    def test_populated_csv_and_raw_table_with_same_session(self):
        download = csv_content(ROW)
        table = page([TABLE_ROW, {"stationType": "FIXED_SATELLITE"}])
        http, result, archive = self.verify(response(populated(4)), response(download, "text/csv"), response(table, "application/json"))
        self.assertEqual((result.status, result.reported, result.csv_rows, result.ncll_rows, result.assigned_rows),
                         ("populated", 4, 1, 1, 2))
        self.assertEqual(result.csv_bytes, download)
        self.assertEqual(archive, [(0, table)])
        self.assertEqual(len(http.sessions), 1)
        self.assertEqual([method for method, _, _ in http.sessions[0]], ["POST", "GET", "POST"])
        self.assertTrue(all(not args["allow_redirects"] for _, _, args in http.sessions[0]))

    def test_empty_and_overflow_skip_http_download(self):
        for content, result in ((EMPTY, ("empty", 0)), (OVERFLOW, ("overflow", 2002))):
            with self.subTest(status=result[0]):
                _, reply, archives = self.verify(response(content))
                self.assertEqual((reply.status, reply.reported), result)
                self.assertFalse(archives)

    def test_header_only_export_and_zero_assigned_rows(self):
        for entries in ([], [{"stationType": "FIXED_SATELLITE"}]):
            with self.subTest(entries=entries):
                _, result, _ = self.verify(response(populated(1)), response(csv_content(), "text/csv"),
                                            response(page(entries), "application/json"))
                self.assertEqual((result.status, result.csv_rows, result.ncll_rows), ("header_only", 0, 0))

    def test_bom_only_export_requires_zero_assigned_rows(self):
        export = response(codecs.BOM_UTF8, "text/csv")
        _, result, _ = self.verify(response(populated(5)), export, response(page([]), "application/json"))
        self.assertEqual((result.status, result.csv_bytes, result.csv_rows, result.ncll_rows),
                         ("bom_only", codecs.BOM_UTF8, 0, 0))
        with self.assertRaises(SearchError) as failure:
            self.verify(response(populated(5)), export, response(page([{"stationType": "FIXED_SATELLITE"}]), "application/json"))
        self.assertEqual(failure.exception.status, "invalid_csv")

    def test_validation_error_precedes_even_a_real_download_link(self):
        source = ("<div class='alert-messages'><div class='alert alert-danger'>Radius must be between 0 and 300 km."
                  f"</div></div><a href='{LINK}'>Download</a>")
        with self.assertRaises(SearchError) as failure:
            interpret_search(source)
        self.assertEqual(failure.exception.status, "validation_error")

    def test_missing_or_untrusted_export_links_are_rejected(self):
        for target in ("#", "https://example.com" + LINK, LINK.replace("band=3900", "band=bad"),
                       LINK.replace("NCLL_STATION", "Non-NCLL_STATION"), LINK.replace("FREQUENCY_ASSIGNED", "UPLOADED_STATIONS")):
            with self.subTest(target=target), self.assertRaises(SearchError) as failure:
                interpret_search(populated(1, target))
            self.assertEqual(failure.exception.status, "unexpected_response")

    def test_http_and_csv_failures_are_distinct(self):
        inputs = [([response("bad", "application/json", 400)], "session_expired"),
                  ([response("bad", "text/html", 403)], "access_denied"),
                  ([response("bad", "text/html", 429, **{"Retry-After": "120"})], "rate_limited"),
                  ([requests.Timeout("slow")], "network_error"),
                  ([response(csv_content(ROW, header=["changed"]), "text/csv")], "invalid_csv"),
                  ([response(b"\xff", "text/csv")], "invalid_csv"),
                  ([response(csv_content(ROW), "text/csv", **{"Content-Length": "100000"})], "invalid_csv")]
        for rest, expected in inputs:
            with self.subTest(status=expected), self.assertRaises(SearchError) as failure:
                self.verify(response(populated(1)), *rest)
            self.assertEqual(failure.exception.status, expected)
        self.assertEqual(retry_after_seconds("120"), 120)
        self.assertEqual(retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT"), 0)
        self.assertIsNone(retry_after_seconds("invalid"))

    def test_second_page_offsets_stable_totals_and_duplicate_multiplicity(self):
        one = response(page([TABLE_ROW] * 100, 101), "application/json")
        two = response(page([TABLE_ROW], 101, 100), "application/json")
        http, result, _ = self.verify(response(populated(101)), response(csv_content(*[ROW] * 101), "text/csv"), one, two)
        self.assertEqual(result.ncll_rows, 101)
        self.assertEqual(http.sessions[0][-1][2]["json"]["offset"], 100)
        for corrupt in (page([TABLE_ROW], 101, 10), page([TABLE_ROW], 102, 100), page([], 101, 100)):
            with self.subTest(page=corrupt[:90]), self.assertRaises(SearchError) as failure:
                self.verify(response(populated(120)), response(csv_content(), "text/csv"), one,
                            response(corrupt, "application/json"))
            self.assertEqual(failure.exception.status, "reconciliation_failure")

    def test_reconciliation_rejects_header_only_or_missing_duplicate(self):
        for rows in ([], [ROW]):
            with self.subTest(rows=len(rows)), self.assertRaises(SearchError) as failure:
                self.verify(response(populated(2)), response(csv_content(*rows), "text/csv"),
                            response(page([TABLE_ROW, TABLE_ROW]), "application/json"))
            self.assertEqual(failure.exception.status, "reconciliation_failure")
            self.assertEqual(failure.exception.ncll_rows, 2)


class RunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    @staticmethod
    def mock_client(http, waits):
        return lambda config, event: Client(config, event, session_factory=http, sleep=waits.append)

    def create(self, config=None, depth=3, stagnation=2):
        return Run.create(self.root, "full", GRID_PATH, config or HttpConfig(delay=0), depth, stagnation)

    def test_full_operation_retries_mismatch_and_expiry_then_resumes_without_repeating(self):
        valid_csv = csv_content(ROW)
        csv_reply = response(valid_csv, "text/csv")
        good_table = response(page([TABLE_ROW]), "application/json")
        http = HttpQueue(response(populated(1)), response("", status=400),
                         response(populated(1)), csv_reply, response(page([{"stationType": "FIXED_SATELLITE"}]), "application/json"),
                         response(populated(1)), csv_reply, good_table)
        waits = []
        run = self.create()
        self.assertTrue(run.execute(self.mock_client(http, waits)))
        job = run.jobs["3900-nationwide"]
        self.assertEqual([attempt["status"] for attempt in job["attempts"]],
                         ["session_expired", "reconciliation_failure", "populated"])
        self.assertEqual((run.path / job["csv_path"]).read_bytes(), valid_csv)
        self.assertEqual(len(http.sessions), 3)
        self.assertEqual(len(waits), 2)
        self.assertTrue(Run.open(self.root, run.manifest["run_id"]).execute(self.mock_client(HttpQueue(), [])))

    def test_recover_incomplete_checkpoint_and_detect_corrupt_csv(self):
        run = self.create()
        job = run.jobs["3900-nationwide"]
        job.update(status="running", attempt_count=1, attempts=[{"number": 1, "status": "running"}])
        run.checkpoint()
        completed = [response(populated(1)), response(csv_content(ROW), "text/csv"), response(page([TABLE_ROW]), "application/json")]
        resumed = Run.open(self.root, run.manifest["run_id"])
        self.assertTrue(resumed.execute(self.mock_client(HttpQueue(*completed), [])))
        job = resumed.jobs["3900-nationwide"]
        self.assertEqual(job["attempts"][0]["status"], "interrupted")
        damaged = resumed.path / job["csv_path"]
        damaged.write_bytes(b"partial")
        reopened = Run.open(self.root, run.manifest["run_id"])
        self.assertTrue(reopened.execute(self.mock_client(HttpQueue(*completed), [])))
        self.assertEqual(reopened.jobs["3900-nationwide"]["attempt_count"], 3)
        self.assertNotEqual(reopened.path / reopened.jobs["3900-nationwide"]["csv_path"], damaged)

    def test_nationwide_overflow_activates_frozen_grid(self):
        run = self.create()
        http = HttpQueue(response(OVERFLOW), *[response(EMPTY)] * 107)
        self.assertTrue(run.execute(self.mock_client(http, [])))
        self.assertEqual(len(run.jobs["3900-nationwide"]["children"]), 107)
        self.assertTrue(run.manifest["grid_activated"])
        self.assertEqual(json.loads((run.path / "run_summary.json").read_bytes())["http_requests"], 108)

    def test_rate_limits_honor_retry_after_and_stop(self):
        run = self.create(HttpConfig(delay=0, attempts=2, max_retry_wait=20))
        reply = response(status=429, **{"Retry-After": "10"})
        waits = []
        self.assertFalse(run.execute(self.mock_client(HttpQueue(reply, reply), waits)))
        self.assertEqual(waits, [10])
        self.assertTrue((self.root / ".ised-defer.json").exists())
        self.assertEqual(run.jobs["3900-nationwide"]["status"], "rate_limited")

    def test_long_retry_after_or_denial_defers_without_another_request(self):
        for reply in (response(status=429, **{"Retry-After": "120"}), response(status=403)):
            run = self.create()
            http = HttpQueue(reply)
            self.assertFalse(run.execute(self.mock_client(http, [])))
            self.assertEqual(len(http.sessions), 1)
            self.assertIsNotNone(run.manifest["stop_reason"])

    def test_coverage_proof_and_edge_failure(self):
        parent = Location(49.2, -123.1, 300)
        children, proof = subdivide(parent)
        self.assertTrue(proof["valid"])
        self.assertTrue(uncovered(parent, children).is_empty)
        self.assertFalse(uncovered(parent, children[:-1]).is_empty)
        edge = Location(44, -141, 300)
        children, proof = subdivide(edge)
        self.assertFalse(children)
        self.assertFalse(proof["valid"])
        self.assertGreater(proof["uncovered_km2"], 0)

    def test_geographic_stagnation_and_depth_limit_are_incomplete(self):
        for depth_limit, stagnation in ((0, 2), (5, 1)):
            run = self.create(depth=depth_limit, stagnation=stagnation)
            root = run.jobs["3900-nationwide"]
            root.update(status="split", reported_count=2002, children=["area"])
            run._add_jobs([new_job("area", "grid", geographic_form(Location(49.2, -123.1, 300)), parent_id=root["search_id"])])
            transport = HttpQueue(response(OVERFLOW), *[response(OVERFLOW)] * (4 if depth_limit else 0))
            self.assertFalse(run.execute(self.mock_client(transport, [])))
            summary = json.loads((run.path / "run_summary.json").read_bytes())
            self.assertFalse(summary["eligible_for_consolidation"])
            self.assertTrue(summary["unresolved"])
            self.assertTrue(all(job["status"] == "unresolvable" for job in summary["unresolved"]))

    def test_lock_blocks_a_second_run(self):
        with extraction_lock(self.root), self.assertRaises(RuntimeError), extraction_lock(self.root):
            self.fail("A second lock unexpectedly succeeded.")


if __name__ == "__main__":
    unittest.main()
