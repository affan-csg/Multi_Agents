"""Who published a source, and what kinds of claim that publisher can settle.

Two separate questions are answered here and must not be merged:

* **Tier** (1-4) is how far a publisher is trusted at all. It decides whether
  evidence can corroborate or be page-confirmed, and it caps confidence.
* **Kind** says what the publisher is (the company itself, a press wire, a
  regulator, a newsroom that reports and corrects, a database that copies, ...)
  and therefore which *claims* a single source of that kind can establish.

A reputable newsroom is an authority on a funding round and a poor one on what
a company's product does; a company's own product page is the opposite. One
source of the right kind for the claim is enough. A database or review site
never is, whatever its tier, because it republishes rather than reports.
"""

from __future__ import annotations

from typing import Optional
from .urls import safe_urlparse as urlparse

TIER_OFFICIAL = 1
TIER_FIRST_PARTY = 2
TIER_ESTABLISHED = 3
TIER_UNCLASSIFIED = 4

OFFICIAL = "official"
WIRE = "wire"
FILING = "filing"
EDITORIAL = "editorial"
DATABASE = "database"
OTHER = "other"

WIRE_HOSTS = (
    "prnewswire.com", "businesswire.com", "globenewswire.com", "accesswire.com",
    "newsfilecorp.com", "einpresswire.com",
)
FILING_HOSTS = ("sec.gov", "sedar.com")
FIRST_PARTY_HOSTS = WIRE_HOSTS + FILING_HOSTS

# Publishers with an editorial staff that reports, edits and corrects.
EDITORIAL_HOSTS = (
    "bloomberg.com", "reuters.com", "ft.com", "wsj.com", "cnbc.com", "forbes.com",
    "businessinsider.com", "techcrunch.com", "axios.com",
    "fortune.com", "nytimes.com", "washingtonpost.com", "apnews.com", "bbc.com",
    "bbc.co.uk", "economist.com", "theinformation.com",
    # Trade press that reports funding and personnel in its own sector.
    "securityweek.com", "siliconangle.com", "venturebeat.com", "theregister.com",
    "darkreading.com", "geekwire.com", "zdnet.com", "crn.com", "infoworld.com",
    "computerworld.com", "sifted.eu",
)
# Trusted enough to corroborate, but they copy or aggregate rather than report.
DATABASE_HOSTS = (
    "linkedin.com", "crunchbase.com", "pitchbook.com", "cbinsights.com", "g2.com",
    "capterra.com", "gartner.com", "wikipedia.org", "owler.com", "zoominfo.com",
    "glassdoor.com", "builtin.com",
)
ESTABLISHED_HOSTS = EDITORIAL_HOSTS + DATABASE_HOSTS

# Paths that are paid or opinion placements even on an editorial host.
NOT_REPORTING_SEGMENTS = frozenset({
    "sponsored", "sponsor-content", "paid-program", "paidpost", "paid-content", "partner-content",
    "brandvoice", "brandstudio", "councils", "advertorial", "commentary", "opinion",
})

# What a reporting publisher can establish on its own. Everything else a
# newsroom writes about a company (what it sells, where it is based, what
# stack it runs) is the company's own to state.
EDITORIAL_CLAIMS = frozenset({
    "funding", "total_funding", "funding_rounds", "valuation", "investors", "revenue", "arr",
    "market_cap", "employee_range", "parent_company", "subsidiaries", "founded_year",
    "founders", "leadership", "growth_signals", "hiring_trends",
})


def _host(url: object) -> str:
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""
    return host.removeprefix("www.")


def _on(host: str, names: tuple[str, ...]) -> bool:
    return any(host == n or host.endswith(f".{n}") for n in names)


def _paid_placement(url: object) -> bool:
    try:
        segments = {s.lower() for s in urlparse(str(url or "")).path.split("/") if s}
    except ValueError:
        return False
    return bool(segments & NOT_REPORTING_SEGMENTS)


def kind_of(url: object, *, own_hosts: tuple[str, ...] = ()) -> str:
    """What kind of publisher this URL belongs to."""
    host = _host(url)
    if not host:
        return OTHER
    if own_hosts and _on(host, own_hosts):
        return OFFICIAL
    if _on(host, WIRE_HOSTS):
        return WIRE
    if _on(host, FILING_HOSTS):
        return FILING
    if _on(host, EDITORIAL_HOSTS):
        return OTHER if _paid_placement(url) else EDITORIAL
    if _on(host, DATABASE_HOSTS):
        return DATABASE
    return OTHER


def tier_of(url: object, *, own_hosts: tuple[str, ...] = ()) -> int:
    kind = kind_of(url, own_hosts=own_hosts)
    if kind == OFFICIAL:
        return TIER_OFFICIAL
    if kind in (WIRE, FILING):
        return TIER_FIRST_PARTY
    if kind in (EDITORIAL, DATABASE):
        return TIER_ESTABLISHED
    return TIER_UNCLASSIFIED


def settles_alone(kind: str, field: str) -> bool:
    """One source of this kind is enough for this claim."""
    if kind in (OFFICIAL, WIRE, FILING):
        return True
    return kind == EDITORIAL and field in EDITORIAL_CLAIMS


def label(kind: str) -> str:
    return {
        OFFICIAL: "the company's own site", WIRE: "press release wire", FILING: "regulatory filing",
        EDITORIAL: "news publisher", DATABASE: "company database", OTHER: "unclassified source",
    }.get(kind, kind)


def host_of(url: object) -> Optional[str]:
    return _host(url) or None
