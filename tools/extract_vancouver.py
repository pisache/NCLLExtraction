"""Download the public ISED NCLL CSV for the verified Vancouver test search."""

import argparse
import csv
import io
import tempfile
from pathlib import Path

import requests

from ncll_tracker.ised import BASE_URL, EXPECTED_HEADER, FORM_DATA, ExportLinkParser


VANCOUVER_FORM = FORM_DATA | {"latitude": "49.2827", "longitude": "-123.1207", "searchRadius": "100"}
TIMEOUT = (10, 60)


def download_csv():
    with requests.Session() as session:
        search = session.post(BASE_URL + "searchAction", data=VANCOUVER_FORM, timeout=TIMEOUT)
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
