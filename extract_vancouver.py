"""Download the public ISED NCLL CSV for the verified Vancouver test search."""

import argparse
import csv
import io
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests


BASE_URL = "https://smp-pgs.ic.gc.ca/NCLLBrowserSLB/"
FORM_DATA = {
    "band": "3900",
    "latitude": "49.2827",
    "longitude": "-123.1207",
    "searchRadius": "100",
    "authorizationNumber": "",
    "accountNumber": "",
    "licenseeName": "",
    "fromFrequencyGHz": "",
    "toFrequencyGHz": "",
    "searchAction": "",
}
EXPORT_QUERY = {
    "stationType": ["NCLL_STATION"],
    "searchType": ["NCLL_BROWSER_FREQUENCY_ASSIGNED_SEARCH_RESULT"],
    "band": ["3900"],
}
EXPECTED_HEADER = [
    "Account number",
    "Licensee name",
    "Authorization number",
    "Licensee reference",
    "Service",
    "Subservice",
    "Licence type",
    "Contour",
    "Antenna location",
    "Centre frequency (MHz)",
    "Bandwidth (MHz)",
    "Effective date",
    "Authorization status",
]
TIMEOUT = (10, 60)


class ExportLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.export_url = None
        self.search_failed = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if "alert" in classes and "alert-danger" in classes:
            self.search_failed = True
        if tag != "a" or self.export_url is not None:
            return
        href = attrs.get("href")
        if not href:
            return
        url = urljoin(BASE_URL, href)
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc == "smp-pgs.ic.gc.ca"
            and parsed.path == "/NCLLBrowserSLB/downloadSearchResultCSV"
            and parse_qs(parsed.query) == EXPORT_QUERY
        ):
            self.export_url = url


def download_csv():
    with requests.Session() as session:
        search = session.post(BASE_URL + "searchAction", data=FORM_DATA, timeout=TIMEOUT)
        search.raise_for_status()

        parser = ExportLinkParser()
        parser.feed(search.text)
        parser.close()
        if parser.search_failed:
            raise ValueError("ISED reported a search error in the results page.")
        if parser.export_url is None:
            raise ValueError("The search response did not offer the expected NCLL CSV link.")

        export = session.get(parser.export_url, timeout=TIMEOUT)
        export.raise_for_status()
        media_type = export.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if media_type != "text/csv":
            raise ValueError(f"ISED returned {media_type or 'an unspecified media type'} for the CSV.")

    reader = csv.reader(io.StringIO(export.content.decode("utf-8-sig"), newline=""), strict=True)
    if next(reader, None) != EXPECTED_HEADER:
        raise ValueError("The ISED CSV header differs from the verified Vancouver export.")
    row_count = 0
    for row in reader:
        if len(row) != len(EXPECTED_HEADER):
            raise ValueError(f"Unexpected field count at CSV line {reader.line_num}.")
        row_count += 1
    return export.content, row_count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("vancouver_ncll.csv"))
    args = parser.parse_args()

    temporary_path = None
    try:
        content, row_count = download_csv()
        with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False) as output:
            temporary_path = Path(output.name)
            output.write(content)
        temporary_path.replace(args.output)
    except (requests.RequestException, OSError, ValueError, csv.Error) as error:
        parser.exit(1, f"Vancouver export failed: {error}\n")
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    print(f"Saved {row_count} NCLL rows to {args.output}")


if __name__ == "__main__":
    main()
