"""ApplicantPro public job board. No auth.

A tenant's board lives at ``https://{token}.applicantpro.com/jobs/``. That
listing page is a client-side (Vue) app -- the plain fetcher sees an empty
shell -- so the openings are read from two server-rendered sources instead,
confirmed live 2026-12-24 against a real tenant (``carnow``):

    1. ``https://{token}.applicantpro.com/sitemap.xml`` lists every open job as
       a ``https://{token}.applicantpro.com/jobs/<id>`` URL (one per opening).
    2. Each ``/jobs/<id>`` page is server-rendered and carries a schema.org
       ``JobPosting`` in JSON-LD (title, jobLocation/PostalAddress, datePosted,
       employmentType) -- the gold-standard, no JS required.

So ``fetch`` reads the sitemap, then each job page's JSON-LD. A job is dropped
only if its page has no JobPosting (a stale sitemap entry). The token is read
off a board link a company's own careers page carries -- never guessed (not in
``PROBEABLE_PROVIDERS``), like SmartRecruiters.

The per-job page reads are bounded by ``MAX_JOBS`` so one board cannot balloon a
run; when the sitemap lists more, the listing is marked incomplete (the board's
own count stays the sitemap length).
"""

from __future__ import annotations

import re
from typing import Optional

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, parse_dt, strip_html

MAX_JOBS = 60

_SITEMAP_JOB = re.compile(r"https?://[a-z0-9-]+\.applicantpro\.com/jobs/(\d+)", re.I)


def sitemap_url(token: str) -> str:
    return f"https://{token}.applicantpro.com/sitemap.xml"


def board_url(token: str) -> str:
    return f"https://{token}.applicantpro.com/jobs/"


def job_url(token: str, job_id: str) -> str:
    return f"https://{token}.applicantpro.com/jobs/{job_id}"


def _job_ids(sitemap: str, token: str) -> list[str]:
    """The job ids the sitemap lists for THIS tenant, de-duplicated, in order."""
    host = f"{token.lower()}.applicantpro.com"
    ids: list[str] = []
    for m in _SITEMAP_JOB.finditer(sitemap or ""):
        # Only this tenant's jobs -- a sitemap should only hold its own, but be strict.
        if host in m.group(0).lower() and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


async def verify(fetcher: Fetcher, token: str) -> bool:
    """A real tenant answers its sitemap (200) and that sitemap lists job URLs.

    An empty board still has a sitemap but may list no jobs; the board existing
    is the signal, so a 200 sitemap for the tenant is accepted even with zero
    job URLs (the fetch then reads zero -- a real, confirmed 'none')."""
    status, body, _ = await fetcher.get_page(sitemap_url(token))
    if status != 200 or not body:
        return False
    # Guard against a catch-all/parked sitemap: it must be XML that mentions this host.
    return f"{token.lower()}.applicantpro.com" in body.lower()


async def fetch(fetcher: Fetcher, domain: str, token: str) -> Listing:
    from ..job_links import jsonld_jobs

    status, sitemap, _ = await fetcher.get_page(sitemap_url(token))
    if status != 200 or not sitemap:
        return Listing((), unreadable=True, url=board_url(token))
    ids = _job_ids(sitemap, token)
    reported = len(ids)
    out: list[JobPosting] = []
    for job_id in ids[:MAX_JOBS]:
        url = job_url(token, job_id)
        st, body, final = await fetcher.get_page(url)
        if st != 200 or not body:
            continue
        records = jsonld_jobs(body)
        if not records:
            continue
        job = records[0]
        title = str(job.get("title") or "").strip()
        if not title:
            continue
        out.append(JobPosting(
            domain=domain, ats_provider="applicantpro", external_id=job_id,
            title=title, location=_jsonld_location(job),
            department=_hiring_department(job),
            employment_type=_employment_type(job.get("employmentType")),
            url=url, posted_at=parse_dt(job.get("datePosted")),
            description=strip_html(job.get("description")),
            raw={"job_id": job_id},
        ))
    if ids and not out:
        # The sitemap lists openings but no job page could be read: not an empty board.
        return Listing((), reported_total=reported, unreadable=True, url=board_url(token))
    # The sitemap is the board's own count of open jobs; if it listed more than we
    # read, the listing is incomplete (Listing.complete reports it).
    return Listing(out, reported_total=reported, listed=len(out), url=board_url(token))


def _jsonld_location(job: dict) -> Optional[str]:
    loc = job.get("jobLocation")
    entries = loc if isinstance(loc, list) else [loc]
    parts: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        addr = entry.get("address")
        if isinstance(addr, dict):
            city = addr.get("addressLocality")
            region = addr.get("addressRegion")
            country = addr.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            piece = ", ".join(str(p).strip() for p in (city, region, country) if p)
            if piece:
                parts.append(piece)
        elif isinstance(addr, str) and addr.strip():
            parts.append(addr.strip())
    # De-duplicate while keeping order; join several places as the pipeline expects.
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return "; ".join(seen) or None


def _hiring_department(job: dict) -> Optional[str]:
    org = job.get("hiringOrganization")
    if isinstance(job.get("occupationalCategory"), str):
        return job["occupationalCategory"]
    if isinstance(org, dict) and isinstance(org.get("department"), str):
        return org["department"]
    return None


def _employment_type(value: object) -> Optional[str]:
    """schema.org employmentType is a code (FULL_TIME) or a list of them."""
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value if v)
    if not value:
        return None
    return str(value).replace("_", " ").title()
