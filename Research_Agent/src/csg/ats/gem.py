"""Gem public job board API. No auth.

GET https://api.gem.com/job_board/v0/{vanity_url_path}/job_posts/  ->  [{id, title, absolute_url,
    location: {name}, departments: [{name}], offices: [{name, location: {name}}], employment_type,
    location_type, first_published_at, created_at, content, content_plain, ...}, ...]

Documented by Gem ("The Job Board API", help.gem.com): the board's vanity path is the custom path of its hosted
board ``jobs.gem.com/{vanity_url_path}``, and the endpoint returns every open, published job post in one list (no
pagination). Checked on 2026-12-15 against Gem's own board (``gem``): a JSON list of posts in that shape. A vanity
path with no board answers 404 with a JSON error, so a missing board is never read as an empty one.

The vanity path is a name the customer chose, so it is read only from a ``jobs.gem.com`` link on the company's own
pages (never guessed: Gem is not in ``PROBEABLE_PROVIDERS``) and still has to relate to the company like any
other linked board.
"""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import quote

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, first_of, parse_dt, strip_html

BASE = "https://api.gem.com/job_board/v0"
BOARD_HOST = "jobs.gem.com"
# A board's address on Gem's hosted page or its API. The path is one segment of letters, digits, "-" and "_".
# ``jobs.gem.com/gem/embed`` is Gem's embed script, which every embedding page loads next to the board it shows
# (``window.__gemJobBoardUrl = "https://jobs.gem.com/<board>"``; Ocient's careers page, 2026-12-15): it is not a
# link to Gem's own board.
LINK_PATTERNS = [
    re.compile(r"(?<![a-z0-9.-])jobs\.gem\.com/(?!gem/embed(?![a-zA-Z0-9_-]))([a-zA-Z0-9_-]+)", re.I),
    re.compile(r"api\.gem\.com/job_board/v0/([a-zA-Z0-9_-]+)/job_posts", re.I),
]
_EMPLOYMENT = {"full_time": "Full-time", "part_time": "Part-time", "contract": "Contract",
               "internship": "Internship", "temporary": "Temporary"}


def _url(token: str) -> str:
    return f"{BASE}/{quote(token, safe='')}/job_posts/"


def board_url(token: str) -> str:
    return f"https://{BOARD_HOST}/{quote(token, safe='')}"


async def verify(fetcher: Fetcher, token: str) -> bool:
    status, data = await fetcher.get_json(_url(token))
    return status == 200 and isinstance(data, list)


def _names(items: Any) -> list[str]:
    names: list[str] = []
    for item in items if isinstance(items, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names


def _location(job: dict[str, Any]) -> Optional[str]:
    location = job.get("location")
    name = location.get("name") if isinstance(location, dict) else None
    if isinstance(name, str) and name.strip():
        shown = name.strip()
    else:
        offices = [office.get("location") for office in job.get("offices") or [] if isinstance(office, dict)]
        shown = "; ".join(_names(offices)) or ""
    kind = job.get("location_type")
    if isinstance(kind, str) and kind.lower() == "remote" and "remote" not in shown.lower():
        shown = f"Remote{' - ' + shown if shown else ''}"
    return shown or None


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    status, data = await fetcher.get_json(_url(token))
    if status != 200:
        return Listing([], url=board_url(token))
    if not isinstance(data, list):
        # A 200 that is not the documented list of posts: nothing was extracted, so it is not an empty board.
        return Listing([], url=board_url(token), malformed=True)
    out: list[JobPosting] = []
    for job in data:
        if not isinstance(job, dict):
            continue
        ext_id = str(job.get("id") or "").strip()
        title = str(job.get("title") or "").strip()
        if not ext_id or not title:
            continue
        employment = job.get("employment_type")
        out.append(JobPosting(
            domain=domain,
            ats_provider="gem",
            external_id=ext_id,
            title=title,
            location=_location(job),
            department=", ".join(_names(job.get("departments"))) or None,
            employment_type=_EMPLOYMENT.get(employment, employment) if isinstance(employment, str) else None,
            url=job.get("absolute_url") if isinstance(job.get("absolute_url"), str) else None,
            posted_at=parse_dt(first_of(job, "first_published_at", "created_at")),
            description=strip_html(first_of(job, "content_plain", "content")),
            raw={key: job.get(key) for key in ("id", "requisition_id", "location_type", "updated_at")},
        ))
    return Listing(out, reported_total=len(data), listed=len(out), url=board_url(token))
