"""Oracle Recruiting (the "Candidate Experience" careers site of Oracle Cloud HCM).

A careers site lives at

    https://{host}/hcmUI/CandidateExperience/{language}/sites/{site}

and is read, without signing in, from the same host under
``/hcmRestApi/resources/latest/``:

* ``recruitingCESites`` -- the sites on this host: each one's code ("CX_1"), the
  name some use in their web address ("WarbyParkerCareers") and its title;
* ``recruitingCEJobRequisitions?...finder=findReqs;siteNumber={code}`` -- the
  openings of one site, a page at a time, with the total;
* ``recruitingCEJobRequisitionDetails?finder=ById;...`` -- one opening in full.

The search only filters by the site *code*. Given anything else it answers with
the openings of every site on the host, so the site in a web address is always
translated to its code first, and a site the host does not have is refused.

The host is usually a code Oracle assigns ("abcd.fa.us2.oraclecloud.com"). It
cannot be guessed from a company's name and does not say whose it is, so a board
is used only when the company's own pages link it or, for an address found among
research sources, when the board's own content names the company. The stored
token is "host/site", with the site as the address wrote it.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Iterable, Optional
from urllib.parse import quote

from ..http import Fetcher
from ..models import JobPosting
from ._common import Listing, parse_dt, strip_html

PAGE_LIMIT = 200      # the most a server sends in one answer
MAX_PAGES = 100       # 20,000 openings; past this the listing is reported as incomplete
_SITES_PAGE = 100
_MAX_SITE_PAGES = 10
# Each full description is one more request, about a second apiece. Technical
# openings are read first; the rest keep their title, location and date.
DETAIL_LIMIT = int(os.environ.get("RESEARCH_ORACLE_DETAIL_LIMIT", "500"))
_DETAIL_CONCURRENCY = 8
_GIVE_UP_AFTER = 15   # detail requests failing in a row
ORACLE_HOST = ".oraclecloud.com"

TOKEN_RE = re.compile(r"^([a-z0-9-]+(?:\.[a-z0-9-]+)+)/([A-Za-z0-9_-]+)$")
LINK_RE = re.compile(
    r"https?://([A-Za-z0-9.-]+)(?::443)?/hcmUI/CandidateExperience/"
    r"(?:[A-Za-z]{2,3}(?:-[A-Za-z]{2,4})?/)?sites/([A-Za-z0-9_-]+)")
# A careers site served under the company's own address names its Oracle host and
# site in the page's settings instead of in a link.
_CONFIG_HOST = re.compile(r"apiBaseUrl\s*:\s*['\"]https://([A-Za-z0-9.-]+\.oraclecloud\.com)(?::443)?/?['\"]")
_CONFIG_SITE = re.compile(r"siteNumber\s*:\s*['\"]([A-Za-z0-9_-]+)['\"]")
_TECHNICAL_TITLE = re.compile(
    r"\b(?:engineer\w*|developer|software|data|cloud|devops|security|cyber\w*|architect|machine learning|ai|ml"
    r"|analy\w+|systems?|network|platform|infrastructure|qa|sre|it|technology|technical|programmer|database"
    r"|product)\b", re.I)


def encode_token(host: str, site: str) -> str:
    return f"{host.lower()}/{site}"


def decode_token(token: str) -> Optional[tuple[str, str]]:
    match = TOKEN_RE.match(token or "")
    return (match.group(1), match.group(2)) if match else None


def links(body: str) -> list[tuple[str, str]]:
    """Every (host, site) a page names."""
    found = [(m.group(1).lower(), m.group(2)) for m in LINK_RE.finditer(body or "")]
    host, site = _CONFIG_HOST.search(body or ""), _CONFIG_SITE.search(body or "")
    if host and site:
        found.append((host.group(1).lower(), site.group(1)))
    return list(dict.fromkeys(found))


def board_url(token: str) -> str:
    """The careers site's public address."""
    host, site = decode_token(token)
    return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}"


def allowed_host(host: str, owned: Iterable[str]) -> bool:
    """Oracle's own domain, or one of the company's."""
    host = host.lower().removeprefix("www.")
    return host.endswith(ORACLE_HOST) or any(host == d or host.endswith(f".{d}") for d in owned)


def _api(host: str) -> str:
    return f"https://{host}/hcmRestApi/resources/latest"


_NEWEST_FIRST, _OLDEST_FIRST = "POSTING_DATES_DESC", "POSTING_DATES_ASC"


def _list_url(host: str, site: str, limit: int, offset: int, sort: str = _NEWEST_FIRST) -> str:
    return (f"{_api(host)}/recruitingCEJobRequisitions"
            f"?onlyData=true&expand=requisitionList.secondaryLocations"
            f"&finder=findReqs;siteNumber={site},limit={limit},offset={offset},sortBy={sort}")


def _detail_url(host: str, site: str, job_id: str) -> str:
    return (f"{_api(host)}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
            f"&finder=ById;Id=%22{quote(job_id, safe='')}%22,siteNumber={site}")


async def _sites(fetcher: Fetcher, host: str) -> Optional[list[dict[str, Any]]]:
    """Every site on a host, or None when the host does not list them."""
    found: list[dict[str, Any]] = []
    for _page in range(_MAX_SITE_PAGES):
        status, data = await fetcher.get_json(
            f"{_api(host)}/recruitingCESites?onlyData=true&limit={_SITES_PAGE}&offset={len(found)}")
        items = data.get("items") if status == 200 and isinstance(data, dict) else None
        if not isinstance(items, list):
            return found or None
        found.extend(i for i in items if isinstance(i, dict))
        if not items or not data.get("hasMore"):
            break
    return found


async def site_record(fetcher: Fetcher, token: str) -> Optional[dict[str, Any]]:
    """The one site a token names, by its code or by the name in its web address."""
    parts = decode_token(token)
    if not parts:
        return None
    host, site = parts
    wanted = site.lower()
    listed = await _sites(fetcher, host)
    if listed is None:
        # No list: a site code can still be asked for by itself.
        status, data = await fetcher.get_json(f"{_api(host)}/recruitingCESites/{site}")
        if status == 200 and isinstance(data, dict) and str(data.get("SiteNumber") or "").lower() == wanted:
            return data
        return None
    for key in ("SiteNumber", "SiteURLName"):
        for record in listed:
            if str(record.get(key) or "").lower() == wanted and record.get("SiteNumber"):
                return record
    return None


async def _search(
    fetcher: Fetcher, host: str, site: str, limit: int, offset: int, sort: str = _NEWEST_FIRST,
) -> Optional[tuple[int, list[Any]]]:
    """(total openings, this page of requisitions), or None when this is not a job search answer."""
    status, data = await fetcher.get_json(_list_url(host, site, limit, offset, sort))
    items = data.get("items") if status == 200 and isinstance(data, dict) else None
    search = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
    if search is None or not ("requisitionList" in search or "TotalJobsCount" in search):
        return None
    listed = search.get("requisitionList")
    total = search.get("TotalJobsCount")
    return (total if isinstance(total, int) else 0), listed if isinstance(listed, list) else []


async def verify(fetcher: Fetcher, token: str) -> bool:
    record = await site_record(fetcher, token)
    if record is None:
        return False
    host = decode_token(token)[0]
    return await _search(fetcher, host, record["SiteNumber"], 1, 0) is not None


async def _details(fetcher: Fetcher, host: str, site: str, ids: list[str]) -> dict[str, dict[str, Any]]:
    """Full records for as many of these openings as can be read."""
    found: dict[str, dict[str, Any]] = {}
    failures = 0
    for start in range(0, len(ids), _DETAIL_CONCURRENCY):
        batch = ids[start:start + _DETAIL_CONCURRENCY]
        answers = await asyncio.gather(*(fetcher.get_json(_detail_url(host, site, i)) for i in batch))
        for job_id, (status, data) in zip(batch, answers):
            items = data.get("items") if status == 200 and isinstance(data, dict) else None
            if isinstance(items, list) and items and isinstance(items[0], dict):
                found[job_id] = items[0]
                failures = 0
            else:
                failures += 1
        if failures >= _GIVE_UP_AFTER:
            break   # the host has stopped answering; the listing itself still stands
    return found


async def _walk(
    fetcher: Fetcher, host: str, site: str, sort: str, items: dict[str, dict[str, Any]],
) -> int:
    """Read the pages in one order, adding to ``items``; return the total the site reports."""
    total = offset = 0
    for _page in range(MAX_PAGES):
        answer = await _search(fetcher, host, site, PAGE_LIMIT, offset, sort)
        if answer is None or not answer[1]:
            break
        total = answer[0]
        for item in answer[1]:
            if isinstance(item, dict) and item.get("Id") and item.get("Title"):
                items.setdefault(str(item["Id"]), item)
        # Advance by what was sent: a server may send fewer than were asked for.
        offset += len(answer[1])
        if offset >= total:
            break
    return total


async def fetch(fetcher: Fetcher, domain: str, token: str) -> Listing:
    record = await site_record(fetcher, token)
    if record is None:
        return Listing()
    host, site = decode_token(token)
    code = record["SiteNumber"]
    items: dict[str, dict[str, Any]] = {}
    total = await _walk(fetcher, host, code, _NEWEST_FIRST, items)
    if len(items) < total:
        # A page boundary can drop an opening; reading from the other end finds it.
        total = max(total, await _walk(fetcher, host, code, _OLDEST_FIRST, items))
    # Newest first as listed, with technical openings ahead of the others.
    wanted = sorted(items, key=lambda i: not _TECHNICAL_TITLE.search(str(items[i]["Title"])))[:DETAIL_LIMIT]
    details = await _details(fetcher, host, code, wanted)
    return Listing(
        (_to_job_posting(domain, host, site, item, details.get(job_id)) for job_id, item in items.items()),
        reported_total=total, listed=len(items), url=_list_url(host, code, PAGE_LIMIT, 0))


def _first(*values: Any) -> Any:
    return next((v for v in values if v not in (None, "", [], {})), None)


_TEXT_FIELDS = ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
_KEPT_FIELDS = (
    "Id", "PostedDate", "PrimaryLocationCountry", "WorkplaceType", "Category", "RequisitionType", "JobFamily",
    "JobFunction", "BusinessUnit", "Organization", "LegalEmployer", "ContractType", "ManagerLevel", "StudyLevel",
    "JobSchedule", "JobShift", "WorkerType",
)


def _to_job_posting(
    domain: str, host: str, site: str, item: dict[str, Any], detail: Optional[dict[str, Any]] = None,
) -> JobPosting:
    ext_id = str(item["Id"])
    full = detail or {}
    merged = {key: _first(full.get(key), item.get(key)) for key in (*_KEPT_FIELDS, "Department")}
    sections = [full.get(k) for k in _TEXT_FIELDS if full.get(k)] or [
        item.get(k) for k in ("ShortDescriptionStr", *_TEXT_FIELDS[1:]) if item.get(k)]
    others = _first(item.get("secondaryLocations"), full.get("secondaryLocations")) or []
    extra = {
        f.get("Prompt"): f.get("Value") for f in full.get("requisitionFlexFields") or []
        if isinstance(f, dict) and f.get("Prompt") and f.get("Value")
    }
    raw = {key: merged[key] for key in _KEPT_FIELDS if merged[key] is not None}
    if names := [o.get("Name") for o in others if isinstance(o, dict) and o.get("Name")]:
        raw["other_locations"] = names
    if extra:
        raw["employer_fields"] = extra     # pay range and the like, as the employer labels them
    # A closing date the employer set; the shared activity rules read this key.
    if closes := _first(full.get("ExternalPostedEndDate"), item.get("PostingEndDate")):
        raw["applicationDeadline"] = closes
    return JobPosting(
        domain=domain,
        ats_provider="oracle",
        external_id=ext_id,
        title=str(item["Title"]),
        location=str(item["PrimaryLocation"]) if item.get("PrimaryLocation") else None,
        department=_first(merged["Department"], merged["Category"], merged["JobFamily"], merged["JobFunction"]),
        employment_type=_first(merged["JobSchedule"], merged["WorkerType"], merged["ContractType"]),
        url=f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{ext_id}",
        posted_at=parse_dt(_first(item.get("PostedDate"), full.get("ExternalPostedStartDate"))),
        description=strip_html(" ".join(str(s) for s in sections)),
        raw=raw,
    )


def _squash(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


async def names_company(fetcher: Fetcher, token: str, names: Iterable[str]) -> bool:
    """The board itself says it is this employer's: the site's title does, or most of its openings do."""
    wanted = [n.strip() for n in names if n and len(_squash(n)) >= 4]
    record = await site_record(fetcher, token) if wanted else None
    if record is None:
        return False
    titles = [record.get("SiteName"), record.get("SeoOrganizationName")]
    if any(_squash(n) in _squash(t) for t in titles if t for n in wanted):
        return True
    host = decode_token(token)[0]
    answer = await _search(fetcher, host, record["SiteNumber"], 5, 0)
    jobs = [i for i in (answer[1] if answer else []) if isinstance(i, dict) and i.get("Id")]
    if len(jobs) < 3:
        return False
    details = await _details(fetcher, host, record["SiteNumber"], [str(i["Id"]) for i in jobs])
    mention = re.compile(
        r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(n) for n in wanted) + r")(?![A-Za-z0-9])", re.I)
    keys = ("Title", "ShortDescriptionStr", "LegalEmployer", "Organization", "CorporateDescriptionStr",
            "ExternalDescriptionStr")
    naming = sum(1 for item in jobs if mention.search(" ".join(
        str(source.get(k) or "") for source in (item, details.get(str(item["Id"]), {})) for k in keys)))
    return naming * 2 > len(jobs)
