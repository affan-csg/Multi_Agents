"""UKG Pro Recruiting (formerly UltiPro Recruiting) public job board.

A company's board is addressed by three parts that cannot be derived from its
domain, so this adapter's "token" is one encoded string, ``host/CODE/board-id``
(the way Workday's is):

    https://netspi.rec.pro.ukg.net/NET1500NSPI/JobBoard/944d4e9c-.../

The page is rendered by script, but it reads its openings from a public JSON
search the browser itself calls, which needs no login:

    POST https://{host}/{CODE}/JobBoard/{board}/JobBoardView/LoadSearchResults

The response shape was confirmed against a live public board
(``opportunities[]`` with ``Id``, ``Title``, ``RequisitionNumber``,
``JobCategoryName``, ``Locations[]``, ``PostedDate``, ``FullTime``,
``BriefDescription``, and ``totalCount``).
"""

from __future__ import annotations

import re
from typing import Any, Optional

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, first_of, parse_dt, strip_html

PAGE_LIMIT = 50
MAX_PAGES = 20           # 20 * 50 = 1000 openings, the most read for one company

# A UKG recruiting board address as it appears in a page: the customer's own
# sub-domain (or the shared ultipro host), a tenant code, and the board's GUID.
LINK_RE = re.compile(
    r"https?://([\w.-]+\.(?:ukg\.net|ultipro\.com|ultipro\.ca))/([A-Za-z0-9]+)/JobBoard/"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", re.I)
TOKEN_RE = re.compile(r"^([\w.-]+)/([A-Za-z0-9]+)/([0-9a-fA-F-]{36})$")


def encode_token(host: str, code: str, board: str) -> str:
    return f"{host.lower()}/{code}/{board.lower()}"


def decode_token(token: str) -> Optional[tuple[str, str, str]]:
    m = TOKEN_RE.match(token or "")
    return (m.group(1), m.group(2), m.group(3)) if m else None


def links(text: str) -> list[str]:
    """Every UKG board token a page links."""
    found: list[str] = []
    for host, code, board in LINK_RE.findall(text or ""):
        token = encode_token(host, code, board)
        if token not in found:
            found.append(token)
    return found


def owner_labels(token: str) -> list[str]:
    """The parts of a token a company may have chosen: its sub-domain and tenant code."""
    parts = decode_token(token)
    if not parts:
        return []
    host, code, _ = parts
    label = host.split(".")[0]
    # The shared ultipro host names no one; only the tenant code can.
    return [code] if label in ("recruiting", "recruiting2") else [label, code]


def board_url(token: str) -> str:
    parts = decode_token(token)
    return f"https://{parts[0]}/{parts[1]}/JobBoard/{parts[2]}/" if parts else ""


def _search_url(host: str, code: str, board: str) -> str:
    return f"https://{host}/{code}/JobBoard/{board}/JobBoardView/LoadSearchResults"


def _body(skip: int, top: int) -> dict[str, Any]:
    return {
        "opportunitySearch": {
            "Top": top, "Skip": skip, "QueryString": "",
            "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
            "Filters": [{"t": "TermsSearchFilterDto", "fieldName": n, "extra": None, "values": []}
                        for n in (4, 5, 6)],
        },
        "matchCriteria": {"PreferredJobs": [], "Criteria": [], "SearchSources": [],
                          "UserIds": [], "AnonymousUserId": None, "SearchPreference": None},
    }


async def verify(fetcher: Fetcher, token: str) -> bool:
    parts = decode_token(token)
    if not parts:
        return False
    status, data = await fetcher.post_json(_search_url(*parts), _body(0, 1))
    return status == 200 and isinstance(data, dict) and isinstance(data.get("opportunities"), list)


def _location(job: dict[str, Any]) -> Optional[str]:
    for place in job.get("Locations") or []:
        if not isinstance(place, dict):
            continue
        address = place.get("Address") if isinstance(place.get("Address"), dict) else {}
        state = address.get("State") if isinstance(address.get("State"), dict) else {}
        country = address.get("Country") if isinstance(address.get("Country"), dict) else {}
        parts = [address.get("City"), state.get("Code") or state.get("Name"), country.get("Name")]
        joined = ", ".join(str(p) for p in parts if p)
        name = place.get("LocalizedName")
        if name and joined:
            return f"{name} ({joined})"
        if name or joined:
            return str(name or joined)
    return None


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    parts = decode_token(token)
    if not parts:
        return []
    host, code, board = parts
    jobs: list[dict[str, Any]] = []
    total = 0
    for page in range(MAX_PAGES):
        status, data = await fetcher.post_json(_search_url(host, code, board), _body(page * PAGE_LIMIT, PAGE_LIMIT))
        if status != 200 or not isinstance(data, dict):
            break
        if isinstance(data.get("totalCount"), int):
            total = max(total, data["totalCount"])
        batch = [j for j in data.get("opportunities") or [] if isinstance(j, dict) and j.get("Id")]
        jobs.extend(batch)
        raw_count = len(data.get("opportunities") or [])
        if raw_count < PAGE_LIMIT or (total and len(jobs) >= total):
            break

    out: list[JobPosting] = []
    for job in jobs:
        ident = str(job["Id"])
        out.append(JobPosting(
            domain=domain, ats_provider="ukg", external_id=ident,
            title=str(job.get("Title") or ""),
            location=_location(job),
            department=job.get("JobCategoryName"),
            employment_type=("Full time" if job.get("FullTime") is True
                             else "Part time" if job.get("FullTime") is False else None),
            url=f"https://{host}/{code}/JobBoard/{board}/OpportunityDetail?opportunityId={ident}",
            posted_at=parse_dt(first_of(job, "PostedDate", "OpenDate")),
            description=strip_html(job.get("BriefDescription")),
            raw={k: v for k, v in job.items() if k not in ("BriefDescription", "Locations")}
                | {"RequisitionNumber": job.get("RequisitionNumber")},
        ))
    return Listing(out, reported_total=total or None, url=board_url(token))
