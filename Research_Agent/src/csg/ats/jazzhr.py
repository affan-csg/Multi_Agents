"""JazzHR public XML job feed. No auth.

GET https://app.jazz.co/feeds/export/jobs/{subdomain}  ->
    <jobs><company/><job><id/><status/><title/><department/><url/><city/><state/><country/>
          <description/><type/>...</job>...</jobs>

Documented by JazzHR ("Integrate JazzHR with Your Career Page/Website - Advanced Methods", help.jazzhr.com): the
feed holds every Open job whose Careers Website exposure is on, for the account whose hosted careers page is
``{subdomain}.applytojob.com``. JazzHR says the feed is built once a day, cached for 24 hours and heavily rate
limited, so a job opened today may not be in it yet, and a 429 is a board that was not read (never an empty one).
Checked on 2026-12-15: a subdomain with no account answers 404, and an account whose career page is inactive
answers 410 -- neither is read as a board. No feed with openings could be read from a public account without
requesting a company's own board, so the fixture is the sample JazzHR documents.

The subdomain is read only from the company's own pages (a ``*.applytojob.com`` link, JazzHR's documented buttons
widget, or the feed address itself), never guessed: JazzHR is not in ``PROBEABLE_PROVIDERS``.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Optional

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, strip_html

FEED = "https://app.jazz.co/feeds/export/jobs"
BOARD_HOST = "applytojob.com"
LINK_PATTERNS = [
    re.compile(r"(?<![a-z0-9.-])([a-z0-9][a-z0-9-]*)\.applytojob\.com", re.I),
    re.compile(r"app\.jazz\.co/widgets/buttons/create/([a-z0-9][a-z0-9-]*)", re.I),
    re.compile(r"app\.jazz\.co/feeds/export/jobs/([a-z0-9][a-z0-9-]*)", re.I),
]
# JazzHR's own hosts under applytojob.com, never a customer's board.
NOT_A_BOARD = {"www", "app", "api", "help", "static", "assets", "cdn"}
_MAX_BYTES = 5_000_000


def _url(token: str) -> str:
    return f"{FEED}/{token.lower()}"


def board_url(token: str) -> str:
    return f"https://{token.lower()}.{BOARD_HOST}/apply"


def parse(body: str) -> Optional[ET.Element]:
    """The feed's ``<jobs>`` element, or None for anything that is not that feed. A document that declares a DTD
    or entities is refused before parsing: the feed never needs one, and expanding one is how XML is abused."""
    if not body or len(body) > _MAX_BYTES or re.search(r"<!(?:DOCTYPE|ENTITY)", body, re.I):
        return None
    try:
        root = ET.fromstring(body.lstrip("﻿").strip())
    except ET.ParseError:
        return None
    return root if root.tag == "jobs" else None


async def verify(fetcher: Fetcher, token: str) -> bool:
    if token.lower() in NOT_A_BOARD:
        return False
    status, body = await fetcher.get(_url(token))
    return status == 200 and parse(body) is not None


def _text(job: ET.Element, tag: str) -> str:
    value = job.findtext(tag)
    return value.strip() if isinstance(value, str) else ""


def _location(job: ET.Element) -> Optional[str]:
    parts = [_text(job, "city"), _text(job, "state"), _text(job, "country")]
    return ", ".join(p for p in parts if p) or None


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    status, body = await fetcher.get(_url(token))
    if status != 200:
        return Listing([], url=board_url(token))
    root = parse(body)
    if root is None:
        # A 200 that is not the documented feed (an HTML page, broken or refused XML): not an empty board.
        return Listing([], url=board_url(token), malformed=True)
    jobs = root.findall("job")
    out: list[JobPosting] = []
    for job in jobs:
        ext_id, title = _text(job, "id"), _text(job, "title")
        state = _text(job, "status")
        if not ext_id or not title or (state and state.lower() != "open"):
            continue
        url = _text(job, "url")
        out.append(JobPosting(
            domain=domain,
            ats_provider="jazzhr",
            external_id=ext_id,
            title=title,
            location=_location(job),
            department=_text(job, "department") or None,
            employment_type=_text(job, "type") or None,
            url=url if url.startswith(("http://", "https://")) else None,
            posted_at=None,
            description=strip_html(_text(job, "description")),
            raw={"id": ext_id, "internalcode": _text(job, "internalcode") or None,
                 "experience": _text(job, "experience") or None},
        ))
    open_jobs = [j for j in jobs if not _text(j, "status") or _text(j, "status").lower() == "open"]
    return Listing(out, reported_total=len(open_jobs), listed=len(out), url=board_url(token))
