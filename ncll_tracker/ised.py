"""Verified ISED request fields, export-link rules, and CSV schema."""

from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit


BASE_URL = "https://smp-pgs.ic.gc.ca/NCLLBrowserSLB/"
FORM_DATA = {
    "band": "3900",
    "latitude": "",
    "longitude": "",
    "searchRadius": "",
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
