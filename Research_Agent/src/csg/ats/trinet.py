"""TriNet Hire public careers board. No auth, no documented API.

GET https://app.trinethire.com/companies/{company_id}-{slug}/jobs  ->  server-rendered HTML:
    <table class="... job-list"> ... <tr class="job" id="position_N">
        <td><a href="https://app.trinethire.com/companies/{token}/jobs/{job_id}-{slug}">Title</a></td>
        <td class="type">Full-time</td> <td class="location">City, ST</td> </tr> ...

TriNet publishes no API or feed for this board. The shape above is the one TriNet's own public board
(``1-trinet-cloud``) served on 2026-12-15; a company id that does not exist answered 404. The page shows no
department, so none is reported, and nothing is inferred from a row that lacks the job's own link. The board
sits behind Cloudflare: a refusal (403/429) or a challenge page is a board that was not read, never an empty one.

The token is ``{company_id}-{slug}`` exactly as a link on the company's own pages carries it: TriNet Hire is not
in ``PROBEABLE_PROVIDERS`` (the numeric id cannot be guessed). The slug is the part compared with the company.
"""

from __future__ import annotations

import html
import re
from typing import Optional
from ..urls import safe_urljoin as urljoin, safe_urlparse as urlparse

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, strip_html

HOST = "app.trinethire.com"
BASE = f"https://{HOST}/companies"
# The board (or one of its jobs) under the company's id and slug.
LINK_PATTERNS = [re.compile(r"app\.trinethire\.com/companies/(\d{1,12}-[a-z0-9][a-z0-9-]*)(?=/jobs\b|[\"'\s<>?#]|$)", re.I)]
TOKEN_RE = re.compile(r"^(\d{1,12})-([a-z0-9][a-z0-9-]*)$", re.I)
# The board TriNet served showed every opening on one page. A "next" link the page itself carries is followed
# (never a guessed page number), up to this many pages.
MAX_PAGES = 10

_TABLE = re.compile(r"<table\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bjob-list\b", re.I)
_ROW = re.compile(r"<tr\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bjob\b[^\"']*[\"'][^>]*>(.*?)</tr>", re.I | re.S)
_ANCHOR = re.compile(r"<a\b[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_CELL = re.compile(r"<td\b[^>]*\bclass\s*=\s*[\"'][^\"']*\b{name}\b[^\"']*[\"'][^>]*>(.*?)</td>", re.I | re.S)
_NEXT = re.compile(r"<a\b(?=[^>]*\brel\s*=\s*[\"']next[\"'])[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"']", re.I)


def slug(token: str) -> str:
    """The part of the token a company chose to name itself (``trinet-cloud`` in ``1-trinet-cloud``)."""
    match = TOKEN_RE.match(token or "")
    return match.group(2) if match else ""


def board_url(token: str) -> str:
    return f"{BASE}/{token.lower()}/jobs"


def is_board_page(body: str) -> bool:
    return bool(_TABLE.search(body or ""))


def _cell(row: str, name: str) -> Optional[str]:
    match = re.search(_CELL.pattern.replace("{name}", re.escape(name)), row, re.I | re.S)
    text = strip_html(match.group(1)) if match else ""
    return text or None


def parse(body: str, token: str) -> list[dict[str, Optional[str]]]:
    """The rows of one board page, each with the job's own link; a row without one is not a job we can show."""
    job_path = re.compile(rf"^https://{re.escape(HOST)}/companies/{re.escape(token)}/jobs/(\d+)(?:-[^/?#]*)?/?$", re.I)
    rows: list[dict[str, Optional[str]]] = []
    for row in _ROW.findall(body or ""):
        for href, inner in _ANCHOR.findall(row):
            url = urljoin(board_url(token) + "/", html.unescape(href.strip()))
            match = job_path.match(url)
            if not match:
                continue
            title = strip_html(inner)
            if title:
                rows.append({"id": match.group(1), "title": title, "url": url,
                             "type": _cell(row, "type"), "location": _cell(row, "location")})
            break
    return rows


def _next_page(body: str, token: str, current: str) -> Optional[str]:
    match = _NEXT.search(body or "")
    if not match:
        return None
    url = urljoin(current, html.unescape(match.group(1)))
    parsed = urlparse(url)
    same_board = parsed.scheme == "https" and parsed.hostname == HOST and \
        parsed.path.rstrip("/").lower() == urlparse(board_url(token)).path.lower()
    return url if same_board and url != current else None


async def verify(fetcher: Fetcher, token: str) -> bool:
    if not TOKEN_RE.match(token or ""):
        return False
    status, body = await fetcher.get(board_url(token))
    return status == 200 and is_board_page(body)


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    if not TOKEN_RE.match(token or ""):
        return Listing([], url=board_url(token))
    url: Optional[str] = board_url(token)
    seen_pages: set[str] = set()
    seen_jobs: set[str] = set()
    out: list[JobPosting] = []
    read_any = False
    not_the_board = False
    while url and url not in seen_pages and len(seen_pages) < MAX_PAGES:
        seen_pages.add(url)
        status, body = await fetcher.get(url)
        if status != 200 or not is_board_page(body):
            not_the_board = status == 200
            break
        read_any = True
        for row in parse(body, token):
            if row["id"] in seen_jobs:
                continue
            seen_jobs.add(row["id"] or "")
            out.append(JobPosting(
                domain=domain, ats_provider="trinet", external_id=str(row["id"]), title=str(row["title"]),
                location=row["location"], department=None, employment_type=row["type"], url=row["url"],
                posted_at=None, description="", raw={"board": board_url(token)},
            ))
        url = _next_page(body, token, url)
    if not read_any:
        # A refusal is marked unreadable by the caller from its status; a 200 that is not the board (a challenge
        # page, a changed layout) is marked here, because its status alone would read as an empty board.
        return Listing([], url=board_url(token), malformed=not_the_board)
    # A later page that failed leaves what the earlier pages listed: the page gives no total, so this cannot say
    # how many were missed (TriNet's own board showed every opening on one page).
    return Listing(out, url=board_url(token))
