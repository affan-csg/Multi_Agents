"""Breezy HR public job feed. No auth.

GET https://{token}.breezy.hr/json  ->  [{id, friendly_id, name, url, published_date,
type: {name}, location: {name, city, state, country}, department, ...}]
"""

from __future__ import annotations

from typing import Any

from ..http import Fetcher
from ..models import JobPosting
from ._common import first_of, parse_dt, strip_html


def _url(token: str) -> str:
    return f"https://{token}.breezy.hr/json"


async def verify(fetcher: Fetcher, token: str) -> bool:
    status, data = await fetcher.get_json(_url(token))
    return status == 200 and isinstance(data, list)


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    status, data = await fetcher.get_json(_url(token))
    if status != 200 or not isinstance(data, list):
        return []
    out: list[JobPosting] = []
    for job in data:
        if not isinstance(job, dict):
            continue
        ident = first_of(job, "id", "friendly_id")
        if not ident:
            continue
        place = job.get("location") if isinstance(job.get("location"), dict) else {}
        kind = job.get("type") if isinstance(job.get("type"), dict) else {}
        where = place.get("name") or ", ".join(str(p) for p in (place.get("city"), place.get("country")) if p)
        out.append(JobPosting(
            domain=domain, ats_provider="breezy", external_id=str(ident),
            title=str(job.get("name") or ""), location=str(where) if where else None,
            department=job.get("department"), employment_type=kind.get("name"),
            url=job.get("url"), posted_at=parse_dt(job.get("published_date")),
            description=strip_html(job.get("description")),
            raw={k: v for k, v in job.items() if k != "description"},
        ))
    return out
