"""Paylocity Recruiting public job board. No auth.

A tenant's board lives at
``https://recruiting.paylocity.com/recruiting/jobs/All/{company_id}`` (an
optional ``/<SLUG>`` tail is ignored by Paylocity -- the GUID alone resolves).
The board is a single-page app, but it server-renders the full opening list into
the page as a JSON blob, confirmed live 2026-12-24 against a real tenant
(``4478a9ea-089f-407e-9279-3cfa84c7b853`` / Itential):

    <script> window.pageData = { ..., "Jobs": [ {"JobId", "JobTitle",
    "LocationName", "PublishedDate", "HiringDepartment", "JobLocation":
    {"City","State","Zip","Country",...}}, ... ] } </script>

So ``fetch`` reads the board page and parses ``window.pageData.Jobs`` -- no JS,
no per-job request, no auth. There is no documented public JSON API endpoint (the
``/v2/api/...`` paths return the app shell), so the embedded blob is the source.

The token is the company GUID, read off a board link a company's own careers page
carries -- never guessed (not in ``PROBEABLE_PROVIDERS``), like SmartRecruiters.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, parse_dt, strip_html

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_PAGEDATA = re.compile(r"window\.pageData\s*=\s*\{")


def board_url(token: str) -> str:
    # token is the company GUID; the optional slug tail is not needed.
    return f"https://recruiting.paylocity.com/recruiting/jobs/All/{token}"


def _page_data(body: str) -> Optional[dict[str, Any]]:
    """The ``window.pageData`` object the board page server-renders, or None."""
    if not body:
        return None
    m = _PAGEDATA.search(body)
    if not m:
        return None
    brace = body.find("{", m.start())
    try:
        obj, _ = json.JSONDecoder().raw_decode(body[brace:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


async def verify(fetcher: Fetcher, token: str) -> bool:
    # Only a real GUID can be a board; a bad GUID would 302 to a generic page.
    if not _GUID.match(token or ""):
        return False
    status, body, _ = await fetcher.get_page(board_url(token))
    if status != 200 or not body:
        return False
    data = _page_data(body)
    # The board exists when the page renders a Jobs list (possibly empty -- an
    # existing board with nothing open is still a valid, confirmed match).
    return isinstance(data, dict) and isinstance(data.get("Jobs"), list)


def _location(job: dict[str, Any]) -> Optional[str]:
    loc = job.get("JobLocation")
    if isinstance(loc, dict):
        parts = [loc.get("City"), loc.get("State"), loc.get("Country")]
        joined = ", ".join(str(p).strip() for p in parts if p)
        if joined:
            return joined
    name = job.get("LocationName")
    return str(name).strip() if name else None


async def fetch(fetcher: Fetcher, domain: str, token: str) -> Listing:
    status, body, _ = await fetcher.get_page(board_url(token))
    if status != 200 or not body:
        return Listing((), unreadable=True, url=board_url(token))
    data = _page_data(body)
    if not isinstance(data, dict) or not isinstance(data.get("Jobs"), list):
        # The page answered but not in the shape it documents -- nothing could be read.
        return Listing((), malformed=True, url=board_url(token))
    out: list[JobPosting] = []
    for job in data["Jobs"]:
        if not isinstance(job, dict):
            continue
        job_id = job.get("JobId")
        title = str(job.get("JobTitle") or "").strip()
        if job_id is None or not title:
            continue
        out.append(JobPosting(
            domain=domain, ats_provider="paylocity", external_id=str(job_id),
            title=title, location=_location(job),
            department=job.get("HiringDepartment"),
            employment_type=job.get("EmploymentType") or job.get("JobType"),
            url=f"{board_url(token)}/{job_id}",
            posted_at=parse_dt(job.get("PublishedDate")),
            description=strip_html(job.get("Description")),
            raw={"JobId": job_id},
        ))
    return Listing(out, reported_total=len(out), url=board_url(token))
