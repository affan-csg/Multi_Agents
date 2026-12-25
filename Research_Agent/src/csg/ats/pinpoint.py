"""Pinpoint public job board API. No auth.

    GET https://{token}.pinpointhq.com/postings.json

The token is the board sub-domain (``eptura`` in ``eptura.pinpointhq.com``),
read off a board link the company's own careers page carries -- never guessed
(a random sub-domain's "not found" behaviour was not validated, so Pinpoint is
link-only, like SmartRecruiters, not in PROBEABLE_PROVIDERS).

Confirmed live 2026-12-24 against a real tenant with open postings
(``eptura``): the feed returns ``{"data": [ {id, title, url, location,
employment_type, workplace_type, deadline_at, description, ...}, ... ]}``, one
object per *currently listed* opening (a closed posting drops out of the feed),
so the feed's length is the board's own count of open roles. Each posting
carries a full ``url`` on the tenant's own ``*.pinpointhq.com`` host and an HTML
``description``; there is no separate per-job detail endpoint to fetch, so the
description comes straight from the feed.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, first_of, parse_dt, strip_html


def board_url(token: str) -> str:
    return f"https://{token}.pinpointhq.com/postings.json"


async def verify(fetcher: Fetcher, token: str) -> bool:
    status, data = await fetcher.get_json(board_url(token))
    return status == 200 and isinstance(data, dict) and isinstance(data.get("data"), list)


def _location(job: dict[str, Any]) -> Optional[str]:
    """Pinpoint's ``location`` is sometimes a string, sometimes an object with a ``name``/``city``."""
    loc = job.get("location")
    if isinstance(loc, str):
        return loc.strip() or None
    if isinstance(loc, dict):
        parts = [loc.get("name"), loc.get("city"), loc.get("region"), loc.get("country")]
        joined = ", ".join(str(p).strip() for p in parts if p)
        return joined or None
    return None


async def fetch(fetcher: Fetcher, domain: str, token: str) -> Listing:
    status, data = await fetcher.get_json(board_url(token))
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("data"), list):
        # A refusal/outage (or a shape that is not the feed) -- an empty read that says nothing
        # about whether the board has openings.
        return Listing((), unreadable=True, url=board_url(token))

    out: list[JobPosting] = []
    for job in data.get("data") or []:
        if not isinstance(job, dict):
            continue
        ext_id = str(first_of(job, "id", "key") or "")
        title = str(job.get("title") or "").strip()
        if not ext_id or not title:
            continue
        workplace = job.get("workplace_type_text") or job.get("workplace_type")
        location = _location(job)
        if not location and workplace and str(workplace).strip().lower() in ("remote", "fully remote"):
            location = "Remote"
        out.append(
            JobPosting(
                domain=domain,
                ats_provider="pinpoint",
                external_id=ext_id,
                title=title,
                location=location,
                department=job.get("department"),
                employment_type=job.get("employment_type_text") or job.get("employment_type"),
                url=first_of(job, "url", "path"),
                posted_at=parse_dt(first_of(job, "published_at", "created_at")),
                description=strip_html(job.get("description")),
                raw=job,
            )
        )
    # The feed lists exactly the open postings, so its length is the board's own count.
    return Listing(out, reported_total=len(out), url=board_url(token))
