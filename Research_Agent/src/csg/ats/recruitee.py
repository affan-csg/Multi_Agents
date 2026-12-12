"""Recruitee public offers API. No auth.

GET https://{token}.recruitee.com/api/offers/  ->  {"offers": [{id, title, status,
location, city, country, department, careers_url, created_at, description, ...}]}
"""

from __future__ import annotations

from typing import Any

from ..http import Fetcher
from ..models import JobPosting
from ._common import first_of, parse_dt, strip_html


def _url(token: str) -> str:
    return f"https://{token}.recruitee.com/api/offers/"


async def verify(fetcher: Fetcher, token: str) -> bool:
    status, data = await fetcher.get_json(_url(token))
    return status == 200 and isinstance(data, dict) and isinstance(data.get("offers"), list)


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    status, data = await fetcher.get_json(_url(token))
    if status != 200 or not isinstance(data, dict):
        return []
    out: list[JobPosting] = []
    for job in data.get("offers") or []:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        if str(job.get("status") or "published").lower() not in ("published", "open"):
            continue
        place = ", ".join(str(p) for p in (job.get("city"), job.get("country")) if p) or job.get("location")
        out.append(JobPosting(
            domain=domain, ats_provider="recruitee", external_id=str(job["id"]),
            title=str(job.get("title") or ""), location=str(place) if place else None,
            department=job.get("department"),
            employment_type=job.get("employment_type_code"),
            url=first_of(job, "careers_url", "url"),
            posted_at=parse_dt(first_of(job, "published_at", "created_at")),
            description=strip_html(job.get("description")),
            raw={k: v for k, v in job.items() if k not in ("description", "requirements")},
        ))
    return out
