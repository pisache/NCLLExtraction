"""Sequential client for the public 3900 MHz ISED search and its session-scoped results."""

import csv
import codecs
import io
import json
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

import requests

from ncll_tracker.ised import BASE_URL, EXPECTED_HEADER, EXPORT_QUERY, FORM_DATA, ExportLinkParser


SEARCH_TYPE = EXPORT_QUERY["searchType"][0]
SEARCH_LIMIT = 1000
PAGE_SIZE = 100
RETRYABLE = {"network_error", "session_expired", "invalid_csv", "reconciliation_failure", "unexpected_response", "rate_limited"}
SUCCESS = {"populated", "empty", "header_only", "bom_only"}


class SearchError(Exception):
    def __init__(self, status, detail, *, retry_after=None, reported=None, csv_rows=None, ncll_rows=None):
        super().__init__(detail)
        self.status = status
        self.retry_after = retry_after
        self.reported = reported
        self.csv_rows = csv_rows
        self.ncll_rows = ncll_rows


@dataclass(frozen=True)
class Result:
    status: str
    reported: int
    csv_bytes: bytes | None = None
    csv_rows: int | None = None
    ncll_rows: int | None = None
    assigned_rows: int | None = None


def search_form(latitude="", longitude="", radius="", authorization=""):
    return FORM_DATA | {"latitude": latitude, "longitude": longitude, "searchRadius": radius,
                        "authorizationNumber": authorization}


class SearchPage(ExportLinkParser):
    def __init__(self):
        super().__init__()
        self.alert_depth = 0
        self.alert_parts = []
        self.danger = False
        self.has_table = False
        self.has_export_control = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "div" and (self.alert_depth or "alert-messages" in classes):
            self.alert_depth += 1
            self.danger |= "alert-danger" in classes
        if tag == "my-sp-table" and "getTableSearchResult?" in (attrs.get("source") or ""):
            self.has_table = True
        if tag == "a" and "downloadSearchResultCSV" in (attrs.get("href") or ""):
            self.has_export_control = True

    def handle_endtag(self, tag):
        if tag == "div" and self.alert_depth:
            self.alert_depth -= 1

    def handle_data(self, data):
        if self.alert_depth:
            self.alert_parts.append(data)


def interpret_search(html):
    page = SearchPage()
    page.feed(html)
    page.close()
    banner = " ".join(" ".join(page.alert_parts).split())
    overflow = re.search(r"Too many search results to display\s+([\d,]+) search results were found\.", banner)
    if overflow:
        count = int(overflow[1].replace(",", ""))
        if count > SEARCH_LIMIT:
            return Result("overflow", count), None
    if banner == "No results No results were found." and not (page.has_table or page.has_export_control):
        return Result("empty", 0, ncll_rows=0, assigned_rows=0), None
    if page.danger or page.search_failed:
        if re.search(r"\b(must be|required|invalid|please (?:enter|select|provide)|not valid)\b", banner, re.I):
            raise SearchError("validation_error", banner[:500])
        raise SearchError("unexpected_response", f"Unrecognized search alert: {banner[:300]}")
    matches = re.fullmatch(r"([\d,]+) search results were found\.?", banner)
    if matches:
        count = int(matches[1].replace(",", ""))
        if 0 < count <= SEARCH_LIMIT and page.export_url and page.has_table:
            return Result("populated", count), page.export_url
        raise SearchError("unexpected_response", "Populated search lacked a verified export and table or had an invalid count.",
                          reported=count)
    raise SearchError("unexpected_response", f"Unrecognized search state: {banner[:300]}")


def record_key(authorization, account, frequency, bandwidth):
    if any(not isinstance(value, str) or not value.strip() for value in (authorization, account, frequency, bandwidth)):
        raise ValueError("Missing or non-string reconciliation field.")
    frequency, bandwidth = Decimal(frequency), Decimal(bandwidth)
    if not frequency.is_finite() or not bandwidth.is_finite() or bandwidth <= 0 or not 3900 <= frequency <= 3980:
        raise ValueError("Invalid 3900 MHz frequency or bandwidth.")
    return authorization, account, frequency, bandwidth


def read_csv_rows(content):
    records = []
    try:
        decoded = content.decode("utf-8-sig", errors="strict")
        if "\x00" in decoded:
            raise ValueError("CSV contains NUL bytes.")
        reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
        if next(reader, None) != EXPECTED_HEADER:
            raise ValueError("ISED CSV header differs from the verified schema.")
        for row in reader:
            if len(row) != len(EXPECTED_HEADER) or row[4:6] != ["NCLL", "3900 MHz"]:
                raise ValueError(f"Invalid NCLL row structure at line {reader.line_num}.")
            csv_record_key(row)
            records.append(tuple(row))
    except (ValueError, InvalidOperation, csv.Error) as error:
        raise SearchError("invalid_csv", str(error)) from error
    return records


def csv_record_key(row):
    return record_key(row[2], row[0], row[9], row[10])


def csv_records(content):
    return Counter(map(csv_record_key, read_csv_rows(content)))


class AuthorizationText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def table_record_key(row):
    text = AuthorizationText()
    text.feed(row["authorizationNumber"])
    text.close()
    return record_key("".join(text.parts).strip(), row["accountNumber"],
                      row["centreFrequencyFormatted"], row["bandwidthFormatted"])


def read_table_page(content, offset, previous_total, reported):
    try:
        payload = json.loads(content)
        total = payload["totalAmount"]
        if (payload["success"] is not True or type(total) is not int or not 0 <= total <= reported
                or type(payload["offset"]) is not int or payload["offset"] != offset
                or type(payload["max"]) is not int or payload["max"] != PAGE_SIZE
                or (previous_total is not None and previous_total != total)):
            raise ValueError("Inconsistent table paging metadata.")
        rows = json.loads(payload["result"])
        if not isinstance(rows, list) or len(rows) != min(PAGE_SIZE, total - offset):
            raise ValueError("Table page row count does not match paging metadata.")
        for row in rows:
            station_type = row["stationType"]
            if not isinstance(station_type, str) or not station_type:
                raise ValueError("Missing station type in the table.")
        return total, rows
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise SearchError("reconciliation_failure", f"Table offset {offset}: {error}") from error


def table_page(content, offset, previous_total, reported):
    total, rows = read_table_page(content, offset, previous_total, reported)
    try:
        ncll = Counter(table_record_key(row) for row in rows if row["stationType"] == "NCLL_STATION")
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise SearchError("reconciliation_failure", f"Table offset {offset}: {error}") from error
    return total, len(rows), ncll


def retry_after_seconds(header):
    if not header:
        return None
    if header.isascii() and header.isdecimal() and len(header) < 12:
        return int(header)
    try:
        when = parsedate_to_datetime(header)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, (when - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


@dataclass(frozen=True)
class HttpConfig:
    delay: float = 3
    connect_timeout: float = 12
    read_timeout: float = 75
    attempts: int = 3
    backoff: float = 3
    max_retry_wait: float = 60


class Client:
    def __init__(self, config, event, *, session_factory=requests.Session, sleep=time.sleep, clock=time.monotonic):
        self.config = config
        self.event = event
        self.session_factory = session_factory
        self.sleep = sleep
        self.clock = clock
        self.last_request_finished = None
        self.check_cancel = lambda: None

    def retry_delay(self, error, attempt):
        delay = min(self.config.max_retry_wait, self.config.backoff * 2 ** (attempt - 1))
        return max(error.retry_after or 0, delay * (0.5 + random.random() / 2))

    def _request(self, session, method, url, stage, *, received=None, **kwargs):
        self.check_cancel()
        if self.last_request_finished is not None:
            remaining = self.config.delay - (self.clock() - self.last_request_finished)
            if remaining > 0:
                self.sleep(remaining)
        self.check_cancel()
        self.event("http_request", method=method, endpoint=urlsplit(url).path, stage=stage)
        try:
            response = session.request(method, url, timeout=(self.config.connect_timeout, self.config.read_timeout),
                                       allow_redirects=False, **kwargs)
        except requests.RequestException as error:
            raise SearchError("network_error", f"{stage}: {type(error).__name__}: {error}") from error
        finally:
            self.last_request_finished = self.clock()
        code = response.status_code
        self.event("http_response", stage=stage, http_status=code)
        if received is not None:
            received(response.content)
        after = retry_after_seconds(response.headers.get("Retry-After"))
        if code in (403, 451) or (code == 401 and stage == "search"):
            raise SearchError("access_denied", f"{stage}: HTTP {code}")
        if code == 429 or (code == 503 and after is not None):
            raise SearchError("rate_limited", f"{stage}: HTTP {code}", retry_after=after)
        if code >= 500 or code == 408:
            raise SearchError("network_error", f"{stage}: HTTP {code}", retry_after=after)
        if stage != "search" and (code in (400, 401, 419, 440) or 300 <= code < 400):
            raise SearchError("session_expired", f"{stage}: session result unavailable (HTTP {code}).")
        if code != 200:
            raise SearchError("unexpected_response", f"{stage}: HTTP {code}")
        return response

    @staticmethod
    def _media(response):
        return response.headers.get("Content-Type", "").partition(";")[0].strip().lower()

    def search(self, form, archive_table):
        with self.session_factory() as session:
            search = self._request(session, "POST", BASE_URL + "searchAction", "search", data=form)
            if self._media(search) != "text/html":
                raise SearchError("unexpected_response", "Search did not return HTML.")
            prelim, export_url = interpret_search(search.text)
            if export_url is None:
                return prelim
            csv_keys = None
            try:
                export = self._request(session, "GET", export_url, "csv")
                if self._media(export) != "text/csv":
                    raise SearchError("invalid_csv", "NCLL export did not return a CSV media type.")
                size = export.headers.get("Content-Length")
                if size and not export.headers.get("Content-Encoding") and str(len(export.content)) != size:
                    raise SearchError("invalid_csv", "CSV byte count differs from Content-Length.")
                bom_only = export.content == codecs.BOM_UTF8
                csv_keys = Counter() if bom_only else csv_records(export.content)
                table_keys, total = self._table(session, prelim.reported, archive_table)
                csv_rows, ncll_rows = csv_keys.total(), table_keys.total()
                if bom_only and total != 0:
                    raise SearchError("invalid_csv", "BOM-only export for a nonempty frequency-assigned table.",
                                      csv_rows=csv_rows, ncll_rows=ncll_rows)
                if csv_keys != table_keys:
                    raise SearchError("reconciliation_failure", f"CSV-only rows {(csv_keys - table_keys).total()}; "
                                      f"table-only rows {(table_keys - csv_keys).total()}.",
                                      csv_rows=csv_rows, ncll_rows=ncll_rows)
                status = "bom_only" if bom_only else ("populated" if csv_rows else "header_only")
                return Result(status, prelim.reported,
                              export.content, csv_rows, ncll_rows, total)
            except SearchError as error:
                error.reported = prelim.reported
                if error.csv_rows is None and csv_keys is not None:
                    error.csv_rows = csv_keys.total()
                raise

    def _table(self, session, reported, archive):
        offset, total = 0, None
        all_keys = Counter()
        while total is None or offset < total:
            response = self._request(session, "POST", BASE_URL + "getTableSearchResult", f"table:{offset}",
                                     received=lambda content: archive(offset, content),
                                     params={"searchType": SEARCH_TYPE},
                                     json={"offset": offset, "max": PAGE_SIZE, "filter": {}, "sort": {"name": False}})
            if self._media(response) != "application/json":
                raise SearchError("reconciliation_failure", f"Table offset {offset} did not return JSON.")
            total, page_count, keys = table_page(response.content, offset, total, reported)
            offset += page_count
            all_keys.update(keys)
        return all_keys, total
