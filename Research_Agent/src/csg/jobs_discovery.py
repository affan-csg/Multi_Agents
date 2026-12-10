"""Multi-level first-party job discovery.

ATS detection is one *method* of finding a company's open jobs, not a
requirement for scoring one. Before this module existed, `pipeline.py` did:

    ats.detect() -> found? fetch reqs : stop, company has zero job signal

An unsupported/undetectable ATS (an enterprise platform with no public API,
a JS-rendered careers page, a wrong/stale domain) collapsed straight into
"zero reqs", which four of scoring.py's six dimensions read as "no hiring
need" -- capping an otherwise strong company near D-tier for a data-source
gap, not a real quality signal (see ats/__init__.py's "Why this matters for
scoring" note). `discover_jobs()` is the fix: a bounded chain that keeps
trying cheaper, more reliable methods before falling through to a paid
external search, and represents total failure as UNKNOWN rather than a
silent zero.

    ATS  ->  careers-page job scrape  ->  UNKNOWN

1. ATS (`ats.detect` + `ats.fetch_postings`, unchanged) -- highest
   precision, zero incremental cost (same HTTP fetches detection already
   made), exact structured data.
2. Careers-page scrape (`_scrape_careers_page_jobs`) -- when no ATS is
   found (or the board found is empty), read the careers pages, and one level
   of "open roles" pages, for JSON-LD `JobPosting` blocks and links that
   identify one job (see job_links.py). Each linked job's own page is read:
   only a posting that page confirms is current. A job page that links an ATS
   board of the same company switches to that board's structured listing.
   A rebrand alias proven by the company's own redirect (aliases.py) counts
   as the company's site. Free (no paid API).
3. UNKNOWN -- every method above failed or found nothing. The company is
   NOT scored as having zero hiring need; `hiring_signal="unknown"` is
   recorded on the company row and scoring's existing missing-data handling
   (marks the dimension unavailable, rescales over what IS available -- see
   scoring.py's module docstring) takes it from there. This is exactly the
   same treatment a genuinely-empty ATS board already got; UNKNOWN just
   makes sure "we never looked" is never confused with "we looked and it
   was empty" in the stored provenance, even though both currently score
   the same way.

One failed method never aborts the chain -- an exception in any stage is
caught, classified via usage_tracker.classify_error, and logged as that
stage's failure reason before moving to the next one (see discover_jobs()).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from . import ats, parent_board, recency
from .aliases import official_aliases, stored_aliases
from .ats._common import parse_dt, strip_html
from .http import Fetcher, observed_fetches
from .job_links import Anchor, anchors, is_job_link, is_listing_link, read_detail_page, title_from
from .models import Company, JobPosting
from .posting_validation import (
    GUESSED_BOARD, LINKED_BOARD, NAMED_BOARD, is_current_validated_posting,
)
from .usage_tracker import classify_error

MAX_DETAIL_PAGES = 60      # job pages read per company to confirm openings
MAX_LISTING_PAGES = 3      # "open roles" pages followed from a careers page
_BOARD_CHECK_PAGES = 2     # job pages scanned for an ATS board link
# Whether a job is still offered must come from a reading at most this old.
LISTING_MAX_AGE_SECONDS = 6 * 3600
_ACCEPTED_RESEARCH = {"accepted_and_mapped", "carried_forward"}


@dataclass
class JobDiscoveryResult:
    postings: list[JobPosting] = field(default_factory=list)
    method: str = "unknown"          # 'ats' | 'careers_page' | 'web_search' | 'unknown'
    source: Optional[str] = None     # ats_provider name, "careers page scrape"
    hiring_signal: str = "unknown"   # 'confirmed' | 'none' | 'unknown'
    notes: Optional[str] = None      # populated when hiring_signal == 'unknown', or to record a
                                      # skipped/failed stage even on eventual success
    ats_provider: Optional[str] = None
    ats_token: Optional[str] = None
    ats_detected_by: Optional[str] = None
    careers_url: Optional[str] = None


# --------------------------------------------------------------------------
# stage 2: careers-page job scrape (no ATS found)
# --------------------------------------------------------------------------

_JSONLD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
_VALIDATION_KEY = "_csg_validation"


def _normalized_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _company_name_matches(candidate: str | None, company: Company, aliases: tuple[str, ...] = ()) -> bool:
    candidate_name = _normalized_name(candidate)
    owners = {_normalized_name(company.name)}
    owners |= {_normalized_name(d.split(".")[0]) for d in (company.domain, *aliases)}
    return bool(candidate_name and candidate_name in owners)


def _same_company_host(url: str | None, domain: str, aliases: tuple[str, ...] = ()) -> bool:
    host = (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    for owned in (domain, *aliases):
        owned = owned.lower().removeprefix("www.")
        if host and (host == owned or host.endswith(f".{owned}")):
            return True
    return False


def _mark_validation(
    posting: JobPosting, *, ownership: str, current: str, source_url: str | None, reason: str,
    active_source: str | None = None, evidence: dict | None = None,
) -> JobPosting:
    posting.raw = {
        **posting.raw,
        _VALIDATION_KEY: {
            "ownership": ownership,
            "current": current,
            "source_url": source_url,
            "active_source": active_source,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            **(evidence or {}),
        },
    }
    return posting


def is_scoring_eligible(posting: JobPosting) -> bool:
    return is_current_validated_posting(posting)


def _deduplicate_postings(postings: list[JobPosting]) -> list[JobPosting]:
    unique: dict[tuple[str, str], JobPosting] = {}
    for posting in postings:
        parts = urlparse(posting.url or "")
        # The query is dropped only when the path already identifies the job;
        # "/careers?gh_jid=1" and "?gh_jid=2" are different openings.
        ids = [v for v in re.findall(r"(?:^|&)(?:gh_jid|jobid|job_id|jid|ashby_jid|lever_id)=([^&]+)",
                                     parts.query, re.I)]
        canonical = f"{parts.netloc}{parts.path}".rstrip("/").lower() + ("?" + ids[0] if ids else "")
        key = ("url", canonical) if posting.url else (posting.source, posting.external_id)
        unique.setdefault(key, posting)
    return list(unique.values())


def _extract_jsonld_jobs(body: str) -> list[dict]:
    """Job postings from schema.org JobPosting JSON-LD -- a common SEO
    pattern (Google for Jobs) many career sites embed even without a
    third-party ATS. Best-effort: any block that isn't valid/relevant JSON
    is silently skipped, never raised."""
    jobs: list[dict] = []
    for m in _JSONLD_RE.finditer(body):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if isinstance(item, dict) and item.get("@type") in ("JobPosting", ["JobPosting"]):
                jobs.append(item)
    return jobs


def _organization_name(item: dict) -> Optional[str]:
    organization = item.get("hiringOrganization")
    value = organization.get("name") if isinstance(organization, dict) else None
    return str(value) if value else None


def _jsonld_to_posting(company: Company, item: dict, url: str,
                       aliases: tuple[str, ...] = ()) -> Optional[JobPosting]:
    title = item.get("title")
    if not title:
        return None
    organization_name = _organization_name(item)
    if organization_name and not _company_name_matches(organization_name, company, aliases):
        return None
    loc = None
    jl = item.get("jobLocation")
    first = jl[0] if isinstance(jl, list) and jl else jl
    if isinstance(first, dict):
        addr = first.get("address")
        if isinstance(addr, dict):
            loc = ", ".join(str(v) for v in (addr.get("addressLocality"), addr.get("addressRegion")) if v)

    external_id = item.get("identifier")
    if isinstance(external_id, dict):
        external_id = external_id.get("value")
    if not external_id:
        digest = hashlib.sha256(f"{title}|{item.get('url') or url}".encode("utf-8")).hexdigest()[:16]
        external_id = f"jsonld:{digest}"

    closes = item.get("validThrough")
    return JobPosting(
        domain=company.domain, ats_provider=None, source="careers_page",
        external_id=str(external_id), title=str(title),
        # The employer's name is not a department and must not classify the job.
        location=loc or None,
        employment_type=item.get("employmentType") if isinstance(item.get("employmentType"), str) else None,
        url=item.get("url") or url,
        posted_at=parse_dt(item.get("datePosted")),
        description=strip_html(item.get("description")),
        raw={"validThrough": closes} if isinstance(closes, str) else {},
    )


def _link_to_posting(domain: str, anchor: Anchor, title: str) -> JobPosting:
    digest = hashlib.sha256(anchor.url.encode("utf-8")).hexdigest()[:16]
    return JobPosting(
        domain=domain, ats_provider=None, source="careers_page",
        external_id=f"link:{digest}", title=title, url=anchor.url, description="",
    )


async def _page(fetcher: Fetcher, url: str) -> tuple[int, str, str]:
    get_page = getattr(fetcher, "get_page", None)
    if get_page is not None:
        return await get_page(url)
    status, body = await fetcher.get(url)
    return status, body, url


@dataclass
class _Scrape:
    postings: list[JobPosting] = field(default_factory=list)
    error: Optional[str] = None
    listing_url: Optional[str] = None
    board: Optional[tuple] = None      # an ATS board linked from the job pages
    notes: list[str] = field(default_factory=list)


async def _read_listing(
    fetcher: Fetcher, company: Company, url: str, aliases: tuple[str, ...],
) -> tuple[bool, list[JobPosting], list[Anchor], list[Anchor]]:
    """(fetched, JSON-LD postings, job links, listing links) of one page."""
    status, body, final_url = await _page(fetcher, url)
    if status != 200 or not body or not _same_company_host(final_url, company.domain, aliases):
        return False, [], [], []
    structured = []
    for item in _extract_jsonld_jobs(body):
        posting = _jsonld_to_posting(company, item, final_url, aliases)
        if posting is None or not (_same_company_host(posting.url, company.domain, aliases)
                                   or _company_name_matches(_organization_name(item), company, aliases)):
            continue
        _mark_validation(posting, ownership="verified", current="verified", source_url=final_url,
                         reason="listed by the company careers page with a matching employer",
                         active_source="live_careers_listing")
        structured.append(posting)
    own = [a for a in anchors(final_url, body) if _same_company_host(a.url, company.domain, aliases)]
    return (True, structured, [a for a in own if is_job_link(a)],
            [a for a in own if is_listing_link(a) and a.url != final_url])


async def _confirm_link(
    fetcher: Fetcher, company: Company, anchor: Anchor, listing_url: str,
    aliases: tuple[str, ...],
) -> tuple[Optional[JobPosting], str]:
    """Read one job's own page. Returns (posting or None if closed, body)."""
    listed = title_from(anchor)
    status, body, final_url = await _page(fetcher, anchor.url)
    if status in (404, 410):
        return None, ""
    ok = status == 200 and body and _same_company_host(final_url, company.domain, aliases)
    if ok:
        for item in _extract_jsonld_jobs(body):
            posting = _jsonld_to_posting(company, item, final_url, aliases)
            if posting is not None:
                posting.url = anchor.url
                posting.external_id = _link_to_posting(company.domain, anchor, "x").external_id
                _mark_validation(posting, ownership="verified", current="verified", source_url=final_url,
                                 reason="job page structured data with a matching employer",
                                 active_source="live_careers_listing")
                return posting, body
        page = read_detail_page(body, listed)
        if page.state == "closed":
            return None, body
        if page.state == "open":
            posting = _link_to_posting(company.domain, anchor, listed or page.title)
            posting.description = page.description
            _mark_validation(posting, ownership="verified", current="verified", source_url=final_url,
                             reason="job page read: matching heading and an application control",
                             active_source="live_careers_listing")
            return posting, body
    if not listed:
        return None, body if ok else ""
    posting = _link_to_posting(company.domain, anchor, listed)
    _mark_validation(posting, ownership="verified", current="unverified", source_url=listing_url,
                     reason="job link on the careers page; its own page did not confirm an open job")
    return posting, body if ok else ""


async def _scrape_careers_page_jobs(
    fetcher: Fetcher, company: Company, careers_url: Optional[str],
    aliases: tuple[str, ...] = (),
) -> _Scrape:
    """Job postings found on the company's own careers pages. `error` is set
    only on an actual fetch problem, never for "page had no jobs"."""
    urls = [careers_url] if careers_url else []
    urls += [f"https://{d}{p}" for d in (company.domain, *aliases) for p in ats.CAREERS_PATHS[:4]]
    result = _Scrape()
    links: dict[str, Anchor] = {}
    fetched_any, followed = False, set()

    for url in dict.fromkeys(urls):
        try:
            fetched, structured, jobs, listings = await _read_listing(fetcher, company, url, aliases)
            if not fetched:
                continue
            fetched_any = True
            for anchor in jobs:
                links.setdefault(anchor.url, anchor)
            result.postings.extend(structured)
            for listing in listings:
                if listing.url in followed or len(followed) >= MAX_LISTING_PAGES:
                    continue
                followed.add(listing.url)
                _, more_structured, more_jobs, _ = await _read_listing(fetcher, company, listing.url, aliases)
                result.postings.extend(more_structured)
                for anchor in more_jobs:
                    links.setdefault(anchor.url, anchor)
                if more_jobs or more_structured:
                    result.listing_url = listing.url
        except Exception as exc:
            result.error = f"careers page fetch error ({classify_error(exc)}): {exc}"
            break
        if result.postings or links:
            result.listing_url = result.listing_url or url
            break

    structured_urls = {p.url for p in result.postings}
    pending = [a for a in links.values() if a.url not in structured_urls]
    for index, anchor in enumerate(pending):
        if index >= MAX_DETAIL_PAGES:
            title = title_from(anchor)
            if title:
                posting = _link_to_posting(company.domain, anchor, title)
                _mark_validation(posting, ownership="verified", current="unverified",
                                 source_url=result.listing_url, reason="job page not read (per-company limit)")
                result.postings.append(posting)
            continue
        try:
            posting, body = await _confirm_link(fetcher, company, anchor, result.listing_url or anchor.url, aliases)
            if body and index < _BOARD_CHECK_PAGES:
                for domain in (company.domain, *aliases):
                    result.board = await ats._scan_body_for_board(fetcher, anchor.url, body, domain, company.name)
                    if result.board:
                        return result
        except Exception as exc:
            result.notes.append(f"job page error ({classify_error(exc)})")
            continue
        if posting is not None:
            result.postings.append(posting)
    if len(pending) > MAX_DETAIL_PAGES:
        result.notes.append(f"{len(pending) - MAX_DETAIL_PAGES} job links beyond the {MAX_DETAIL_PAGES}-page limit were not confirmed")

    if not fetched_any and not result.error:
        result.error = "no careers page reachable (all candidate paths 404/unreachable)"
    return result


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------

def _research_reports_open_roles(company: Company) -> bool:
    outcome = (company.research_outcomes or {}).get("open_roles")
    return isinstance(outcome, dict) and outcome.get("status") in _ACCEPTED_RESEARCH and bool(outcome.get("value"))


def _reading(fetched_at: float | None) -> dict:
    """When the source was actually read; a response without a recorded time
    came straight from the fetcher just now."""
    moment = (datetime.fromtimestamp(fetched_at, tz=timezone.utc) if fetched_at is not None
              else datetime.now(timezone.utc)).isoformat()
    return {"retrieved_at": moment, "listing_fetched_at": moment}


def _listing_evidence(listing: list) -> dict:
    """What the board says it holds, kept on each posting when not all of it was read."""
    if getattr(listing, "complete", True):
        return {}
    return {"board_total": listing.reported_total, "board_read": listing.listed}


async def _ats_postings(
    fetcher: Fetcher, company: Company, provider: str, token: str, detected_by: str | None,
) -> list[JobPosting]:
    """The board's openings. They are the company's only when its site links the
    board or the board shows it is theirs (``ats.ownership``)."""
    with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen:
        postings = await ats.fetch_postings(fetcher, company.domain, provider, token)
    proof = None
    if detected_by == "careers_page":
        identity = LINKED_BOARD
    else:
        if postings:
            proof = await ats.ownership.proof(
                fetcher, provider, token, (company.domain, *stored_aliases(company)),
                [company.name, *recency.company_names(company)], postings)
        identity = NAMED_BOARD if proof else GUESSED_BOARD
    evidence = {**_reading(min(seen.values()) if seen else None),
                "listing_url": getattr(postings, "url", None) or next(iter(seen), None),
                "board_identity": identity, "board": f"{provider}:{token}",
                **({"ownership_proof": proof} if proof else {}), **_listing_evidence(postings)}
    shown = identity != GUESSED_BOARD
    reason = (f"listed on the {provider} board ({identity.replace('_', ' ')})" if shown
              else f"on a guessed {provider} board that nothing shows is this company's")
    for p in postings:
        p.source = "ats"
        _mark_validation(p, ownership="verified" if shown else "unverified",
                         current="verified" if shown else "unverified", source_url=p.url,
                         reason=reason, active_source="live_ats_board", evidence=evidence)
    return _deduplicate_postings(postings)


def _unproven(postings: list[JobPosting]) -> bool:
    return all(p.raw.get(_VALIDATION_KEY, {}).get("board_identity") == GUESSED_BOARD for p in postings)


def _coverage_notes(postings: list[JobPosting], provider: str) -> list[str]:
    """What of the board is missing from what was read."""
    found: list[str] = []
    held = postings[0].raw.get(_VALIDATION_KEY, {})
    if held.get("board_total"):
        found.append(f"incomplete: the {provider} board lists {held['board_total']} openings and "
                     f"{held['board_read']} were read")
    described = sum(1 for p in postings if p.description)
    if provider == "oracle" and described < len(postings):
        found.append(f"descriptions read for {described} of {len(postings)} openings")
    return found


def _main_careers_page(found: Optional[str], company: Company) -> Optional[str]:
    """Where the board link was read, unless that was a side site (a research
    lab, a blog) and the company's main careers page is already known."""
    if not found or not company.careers_url:
        return found
    host = (urlparse(found).hostname or "").lower().removeprefix("www.")
    main = any(host in (d, f"careers.{d}", f"jobs.{d}")
               for d in (company.domain, *stored_aliases(company)))
    return found if main else company.careers_url


async def discover_jobs(
    fetcher: Fetcher, company: Company, ats_result: Optional[tuple],
) -> JobDiscoveryResult:
    """Run the ATS -> careers pages -> UNKNOWN chain.

    `ats_result` is whatever `ats.detect()` has freshly verified for this company -- this function does not
    re-run detection, it decides what to do once detection has already
    succeeded or come up empty, and fetches ATS postings itself when a
    provider was resolved.

    An empty result is only reported as 'none' (no openings) when the board
    was linked from the company's own site and nothing else suggests it is
    hiring. A guessed board that is empty confirms nothing.
    """
    domain = company.domain
    notes: list[str] = []
    empty_board = False
    probed = False
    unproven = False
    careers_url = company.careers_url
    # The board stored from an earlier run, then the one found now.
    ats.remember_oracle_board(company, (company.ats_provider, company.ats_token, company.ats_detected_by))
    ats.remember_oracle_board(company, ats_result)

    def done(postings: list[JobPosting], method: str, source: Optional[str], signal: str,
             board: Optional[tuple], url: Optional[str]) -> JobDiscoveryResult:
        ats.remember_oracle_board(company, board)
        print(f"[jobs_discovery] {domain}: {method} -> {len(postings)} postings, hiring_signal={signal}"
              f"{' (' + '; '.join(notes) + ')' if notes else ''}")
        return JobDiscoveryResult(
            postings=postings, method=method, source=source, hiring_signal=signal,
            ats_provider=board[0] if board else None, ats_token=board[1] if board else None,
            # A careers page already known stays known: a board found by its
            # name has no page of its own to replace it with.
            ats_detected_by=board[2] if board else None, careers_url=url or company.careers_url,
            notes="; ".join(notes) or None,
        )

    # --- 1. ATS ---
    if ats_result:
        provider, token, detected_by, board_url = ats_result
        careers_url = board_url or careers_url
        probed = detected_by == "token_probe"
        try:
            postings = await _ats_postings(fetcher, company, provider, token, detected_by)
        except Exception as exc:
            notes.append(f"ATS fetch failed ({classify_error(exc)}): {exc}; continuing to careers-page fallback")
        else:
            if postings and _unproven(postings):
                unproven = True
                notes.append(f"a guessed {provider} board '{token}' lists {len(postings)} openings, but nothing "
                             f"shows it is this company's: none were counted")
            elif postings:
                notes.extend(_coverage_notes(postings, provider))
                return done(postings, "ats", provider, "confirmed", ats_result,
                            _main_careers_page(board_url, company))
            else:
                empty_board = True
                notes.append(f"{'guessed' if probed else 'linked'} {provider} board '{token}' lists no open postings")
    else:
        notes.append("ATS not detected")

    # --- 2. the company's own careers pages ---
    aliases = tuple(dict.fromkeys(
        [*await official_aliases(fetcher, domain, company.name), *stored_aliases(company)]))
    if aliases:
        notes.append(f"company site redirects to {', '.join(aliases)}")
    with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen:
        try:
            scraped = await _scrape_careers_page_jobs(fetcher, company, careers_url, aliases)
        except Exception as exc:
            scraped = _Scrape(error=f"careers page scrape crashed ({classify_error(exc)}): {exc}")
    for posting in scraped.postings:
        validation = posting.raw.get(_VALIDATION_KEY)
        if validation:
            validation.update(_reading(seen.get(posting.url, min(seen.values()) if seen else None)))
    notes.extend(scraped.notes)

    # A guess that proved nothing is worth reading again if the company's own pages link it.
    if scraped.board and (unproven or tuple(scraped.board[:2]) != tuple((ats_result or (None, None))[:2])):
        provider, token, detected_by, _ = scraped.board
        try:
            postings = await _ats_postings(fetcher, company, provider, token, detected_by)
        except Exception as exc:
            postings = []
            notes.append(f"linked ATS fetch failed ({classify_error(exc)})")
        if postings and not _unproven(postings):
            notes.append(f"{provider} board '{token}' linked from the company's job pages")
            notes.extend(_coverage_notes(postings, provider))
            return done(postings, "ats", provider, "confirmed", scraped.board, scraped.listing_url)

    # A board that was only guessed, or could not be read, is not recorded.
    kept_board = ats_result if ats_result and not probed else None
    postings = _deduplicate_postings(scraped.postings)
    url = scraped.listing_url or careers_url
    if postings:
        confirmed = sum(1 for p in postings if is_current_validated_posting(p))
        if empty_board:
            notes.append(f"conflict: the board is empty but the careers pages list {len(postings)} jobs")
        if not confirmed:
            notes.append(f"{len(postings)} job links found, none confirmed open by their own page")
        return done(postings, "careers_page", "careers page scrape",
                    "confirmed" if confirmed else "unknown", kept_board, url)

    if scraped.error:
        notes.append(scraped.error)
    else:
        notes.append("careers page reachable but no jobs found")

    # A company that was bought may send applicants to its owner's board.
    if not ats_result or probed:
        try:
            shared = await parent_board.find(fetcher, company, aliases)
        except Exception as exc:
            shared = None
            notes.append(f"parent board check failed ({classify_error(exc)})")
        if shared:
            board = (shared.provider, shared.token, parent_board.DETECTED_BY, shared.via)
            with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen_board:
                listed = await ats.fetch_postings(fetcher, domain, shared.provider, shared.token)
            own = [p for p in listed if shared.names_company(p)]
            notes.append(
                f"careers page sends applicants to the {shared.owner} {shared.provider} board: "
                f"{len(own)} of {len(listed)} openings name this company and are counted")
            evidence = {**_reading(min(seen_board.values()) if seen_board else None),
                        "listing_url": next(iter(seen_board), None), "board_identity": LINKED_BOARD,
                        "board": f"{shared.provider}:{shared.token}", "parent_board_of": shared.owner,
                        **_listing_evidence(listed)}
            for p in own:
                p.source = "ats"
                _mark_validation(p, ownership="verified", current="verified", source_url=p.url,
                                 reason=f"names this company on the {shared.owner} board its careers page links",
                                 active_source="live_ats_board", evidence=evidence)
            if own:
                return done(_deduplicate_postings(own), "ats", shared.provider, "confirmed", board, shared.via)
            return done([], "unknown", None, "unknown", None, shared.via)

    if empty_board and not probed:
        if not _research_reports_open_roles(company):
            return done([], "ats", ats_result[0], "none", ats_result, careers_url)
        notes.append("conflict: research reports open roles but the board is empty")

    # --- 3. every first-party method exhausted -- UNKNOWN, not zero ---
    return done([], "unknown", None, "unknown", kept_board, url)


async def _search_jobs_external(domain: str, name: Optional[str]) -> tuple[list[JobPosting], Optional[str]]:
    """External web-search hiring fallback (disabled).

    A company whose ATS and careers page are both exhausted is reported as
    ``hiring_signal='unknown'`` rather than silently reported as having no
    jobs. A future Gemini-grounded alternative could reuse the shared queue
    and grounded-search infrastructure that firmographic research already
    uses, but is not yet implemented.
    """
    raise RuntimeError(
        "external hiring web search is disabled (known limitation; see docstring)"
    )
