"""ADP Workforce Now recruitment (``workforcenow.adp.com``) public career-center board.

A company's board is addressed by one ``cid`` (a GUID ADP assigns), read off the link on the
company's own careers page:

    https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=<cid>

The page is a script application, but it reads its openings from public JSON the browser itself
calls, which needs no login. Confirmed against a live public board (a company's own careers page
linked it; 6 openings; an unknown ``cid`` answers 404):

    GET .../mascsr/default/careercenter/public/events/staffing/v1/job-requisitions
        ?cid=<cid>&lang=en_US&locale=en_US&$top=<n>&$skip=<n>
      -> {"jobRequisitions": [{"itemID", "clientRequisitionID", "requisitionTitle", "postDate",
                               "requisitionLocations": [{"address": {"cityName",
                               "countrySubdivisionLevel1": {"codeValue"}}, "nameCode": {"shortName"}}],
                               "workLevelCode": {"shortName"},
                               "customFieldGroup": {"stringFields": [{"nameCode": {"codeValue":
                               "ExternalJobID"}, "stringValue"}]}}],
          "meta": {"startSequence", "totalNumber", "links"}}
    GET .../job-requisitions/<itemID>?cid=<cid>&lang=en_US&locale=en_US
      -> the same record plus ``requisitionDescription`` (HTML)

Not confirmed, so not used: the address of one opening's own page (the page is a script application
and its deep-link parameter could not be verified), a ``ccId`` career-center selector, and the
``workforcenow.cloud.adp.com`` and ``myjobs.adp.com`` hosts (still only named as "not supported").
Every opening therefore carries the board's own address, which is a listing page, never a job link.

A ``cid`` names no company, so a board counts only when the company's own careers page links it
(the same rule as an Oracle site): it is never guessed, never taken from a research source and
never accepted from a page that links more than one board.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Optional

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, parse_dt, strip_html

HOST = "workforcenow.adp.com"
BASE = f"https://{HOST}/mascsr/default"
PAGE_LIMIT = 50
MAX_PAGES = 20            # 20 * 50 = 1000 openings, the most read for one company
MAX_DETAIL_FETCHES = 20   # one request per opening for its description; the rest keep list fields only
DETAIL_CONCURRENCY = 3

_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
TOKEN_RE = re.compile(rf"^{_GUID}$")
# The board link as a page writes it: the recruitment page of the Workforce Now host with a cid.
LINK_RE = re.compile(
    rf"https?://{re.escape(HOST)}/mascsr/default/mdf/recruitment/recruitment\.html\?"
    rf"(?:[^\"'<>\s#]*?&(?:amp;)?)?cid=({_GUID})", re.I)


def valid_token(token: str) -> bool:
    return bool(TOKEN_RE.match(token or ""))


def links(text: str) -> list[str]:
    """Every distinct board a page links, as lower-case cids, in page order."""
    found: list[str] = []
    for cid in LINK_RE.findall((text or "").replace("&#38;", "&")):
        cid = cid.lower()
        if cid not in found:
            found.append(cid)
    return found


def board_url(token: str) -> str:
    return f"{BASE}/mdf/recruitment/recruitment.html?cid={token}"


def _list_url(token: str) -> str:
    return f"{BASE}/careercenter/public/events/staffing/v1/job-requisitions"


def _params(token: str, **extra: Any) -> str:
    query = {"cid": token, "lang": "en_US", "locale": "en_US", **extra}
    return "&".join(f"{k}={v}" for k, v in query.items())


async def verify(fetcher: Fetcher, token: str) -> bool:
    if not valid_token(token):
        return False
    status, data = await fetcher.get_json(f"{_list_url(token)}?{_params(token, **{'$top': 1, '$skip': 0})}")
    return status == 200 and isinstance(data, dict) and isinstance(data.get("jobRequisitions"), list)


def _external_id(job: dict[str, Any]) -> Optional[str]:
    group = job.get("customFieldGroup") or {}
    for field in group.get("stringFields") or []:
        if isinstance(field, dict) and (field.get("nameCode") or {}).get("codeValue") == "ExternalJobID":
            value = field.get("stringValue")
            if value:
                return str(value)
    return None


def _location(job: dict[str, Any]) -> Optional[str]:
    places: list[str] = []
    for place in job.get("requisitionLocations") or []:
        if not isinstance(place, dict):
            continue
        address = place.get("address") or {}
        state = (address.get("countrySubdivisionLevel1") or {}).get("codeValue")
        name = (place.get("nameCode") or {}).get("shortName")
        # The board's own display text ("Remote, Atlanta, GA, US") says more than city and state do.
        text = str(name or "").strip() or ", ".join(str(p).strip() for p in (address.get("cityName"), state) if p)
        if text and text not in places:
            places.append(text)
    return "; ".join(places) or None


def _to_job_posting(domain: str, token: str, job: dict[str, Any], detail: Optional[dict[str, Any]]) -> Optional[JobPosting]:
    item_id = job.get("itemID")
    title = str(job.get("requisitionTitle") or "").strip()
    if not item_id or not title:
        return None
    level = (job.get("workLevelCode") or {}).get("shortName")
    raw = {k: v for k, v in job.items() if k in (
        "itemID", "clientRequisitionID", "postDate", "requisitionLocations", "workLevelCode")}
    external = _external_id(job)
    if external:
        raw["ExternalJobID"] = external
    return JobPosting(
        domain=domain, ats_provider="adp", external_id=str(item_id), title=title,
        location=_location(job), department=None,
        employment_type=str(level) if level else None,
        url=board_url(token), posted_at=parse_dt(job.get("postDate")),
        description=strip_html((detail or {}).get("requisitionDescription")),
        raw=raw,
    )


async def fetch(fetcher: Fetcher, domain: str, token: str) -> list[JobPosting]:
    if not valid_token(token):
        return []
    jobs: list[dict[str, Any]] = []
    total = 0
    for page in range(MAX_PAGES):
        status, data = await fetcher.get_json(
            f"{_list_url(token)}?{_params(token, **{'$top': PAGE_LIMIT, '$skip': page * PAGE_LIMIT})}")
        if status != 200 or not isinstance(data, dict):
            break
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        if isinstance(meta.get("totalNumber"), int):
            total = max(total, meta["totalNumber"])
        batch = [j for j in data.get("jobRequisitions") or [] if isinstance(j, dict)]
        jobs.extend(batch)
        if len(batch) < PAGE_LIMIT or (total and len(jobs) >= total):
            break

    sem = asyncio.Semaphore(DETAIL_CONCURRENCY)

    async def detail(job: dict[str, Any]) -> Optional[dict[str, Any]]:
        async with sem:
            status, data = await fetcher.get_json(
                f"{_list_url(token)}/{job['itemID']}?{_params(token)}")
        return data if status == 200 and isinstance(data, dict) else None

    wanted = [j for j in jobs if j.get("itemID")][:MAX_DETAIL_FETCHES]
    details = dict(zip((j["itemID"] for j in wanted), await asyncio.gather(*(detail(j) for j in wanted))))
    out = [p for p in (_to_job_posting(domain, token, j, details.get(j.get("itemID"))) for j in jobs) if p]
    return Listing(out, reported_total=total or None, listed=len(out), url=board_url(token))
