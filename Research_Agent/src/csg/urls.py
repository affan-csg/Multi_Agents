"""URL parsing that never raises on a malformed address.

Addresses come from scraped pages and from model replies, and ``urlparse`` / ``urljoin`` raise ``ValueError``
on some of them (``https://a.com...](https://b.com``: "Invalid IPv6 URL"), which ended a whole company's
research. Every module in this package takes the two from here (``tests/test_url_safety.py`` keeps it so).
An address that cannot be parsed reads as empty: no scheme, no host, no path.
"""

from __future__ import annotations

from urllib import parse


def safe_urlparse(url: str) -> parse.ParseResult:
    try:
        return parse.urlparse(url)
    except ValueError:
        return parse.urlparse("")


def safe_urljoin(base: str, url: str) -> str:
    """``urljoin``, or "" when either address cannot be parsed."""
    try:
        return parse.urljoin(base, url)
    except ValueError:
        return ""
