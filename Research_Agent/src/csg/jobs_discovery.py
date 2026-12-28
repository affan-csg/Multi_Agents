"""Multi-source first-party job discovery.

An ATS board is ONE way to find a company's open jobs, never a requirement for
scoring them. Before this module worked as it does now, ``pipeline`` did

    ats.detect() -> found? fetch reqs : stop, company has zero job signal

and an ATS the detector did not know (UKG), a board research had cited but the
company's own site did not link (Workday, with the site blocking us), or a
careers page whose job link had no conventional address collapsed into "zero
reqs" while research held the company's actual openings.

``discover_jobs`` runs complementary sources in order of authority, each one
bounded, none able to abort the rest, and stops when it has enough verified
coverage or has used every reasonable source:

 1. ATS board -- one detected from the company's site, or one whose address
    research or a search cited and that proves it is the company's. Highest
    precision, exact structured data.
 2. The company's own careers pages -- JSON-LD ``JobPosting`` (however nested),
    links to individual jobs by address OR by what the link says, jobs listed
    under an "open positions" heading, and job boards the careers page links on
    another host (read only because the company's own page links them). Each
    linked job's page is read; one that links an ATS board of the same company
    switches to that board's structured listing.
 3. Parent company's board, for a company that was bought.
 4. What research already reported (``research_jobs``) -- a role is confirmed
    only when an employer page read now shows it; anything else is kept as an
    UNVERIFIED posting with its provenance, stored but never counted.
 5. Grounded search (``job_search``), one Gemini call at most, only when the
    sources above left nothing verified (or too little) and no first-party source
    showed the company has no openings. Every lead is checked against the
    employer's own pages or board; a result nothing confirms is unverified.

Outcomes are never collapsed into one another (``outcome`` on the result, kept
in ``research_outcomes["_job_discovery"]`` and in the notes):

    verified_ats / verified_careers_page / verified_grounded_search
    no_open_jobs_found          -- sources were read and show no opening
    incomplete_sources_inaccessible -- a source could not be read or understood
    failed_technical_error      -- a stage failed with an error

``hiring_signal`` keeps its three values: "confirmed" (a verified opening),
"none" (a first-party source was read and has none) and "unknown" (everything
else: the true count could be zero OR nonzero, and scoring treats it as missing
data, never as zero -- see scoring.py).

A stage's failure is caught, classified (usage_tracker.classify_error) and
recorded; the next stage still runs. Progress is checkpointed after the
expensive stage so an interrupted job resumes without repeating its Gemini call.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from itertools import combinations
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional
from .urls import safe_urlparse as urlparse

from . import ats, job_search, js_render, parent_board, recency, research_jobs
from .aliases import bare_host, official_aliases, stored_aliases
from .ats._common import Listing, parse_dt, parse_listed_date, strip_html
from .http import Fetcher, observed_fetches
from .job_links import (
    Anchor, SectionEntry, anchors, board_scope, has_apply_control, is_external_board_host, is_job_link, is_listing_link, jsonld_jobs,
    PageJob, page_jobs, read_detail_page, section_entries, title_from,
)
from .models import Company, JobPosting
from .posting_validation import (
    GUESSED_BOARD, LINKED_BOARD, NAMED_BOARD, identity_key, is_current_validated_posting, is_standing_entry,
    merge_listing_entries, same_opening,
)
from .usage_tracker import classify_error

MAX_DETAIL_PAGES = 60      # job pages read per company to confirm openings
MAX_LISTING_PAGES = 3      # "open roles" pages followed from a careers page
MAX_EXTERNAL_BOARDS = 3    # hosted job boards a careers page links, read per company
MAX_CLAIM_PAGES = 3        # pages read to confirm what research reported
MAX_DETECTED_PAGES = 3     # careers pages ATS detection already read, tried again for their jobs
MAX_OWNED_BOARDS = 2       # careers addresses a search named, read per company
_BOARD_CHECK_PAGES = 2     # job pages scanned for an ATS board link
# Whether a job is still offered must come from a reading at most this old.
LISTING_MAX_AGE_SECONDS = 6 * 3600
# A board with fewer verified openings than research reported is "small": more
# sources are tried. A board this large is trusted over a shorter research list.
SMALL_BOARD = 5
# A grounded search answer already paid for is reused for this long.
GROUNDED_REUSE_DAYS = 7
# An answer that named nothing goes stale sooner: a company can post a job tomorrow.
EMPTY_REUSE_DAYS = 2
LEDGER_KEY = "_job_discovery"
LEDGER_VERSION = 1

OUTCOME_ATS = "verified_ats"
OUTCOME_CAREERS = "verified_careers_page"
OUTCOME_GROUNDED = "verified_grounded_search"
OUTCOME_NONE = "no_open_jobs_found"
OUTCOME_INCOMPLETE = "incomplete_sources_inaccessible"
OUTCOME_FAILED = "failed_technical_error"
OUTCOMES = (OUTCOME_ATS, OUTCOME_CAREERS, OUTCOME_GROUNDED, OUTCOME_NONE, OUTCOME_INCOMPLETE, OUTCOME_FAILED)

# Where a verified posting came from (``_csg_validation.discovered_via``).
VIA_ATS = "ats"
VIA_CAREERS = "careers_page"
VIA_RESEARCH = research_jobs.DISCOVERED_VIA
VIA_GROUNDED = "grounded_search"

_VALIDATION_KEY = "_csg_validation"
_JSONLD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
_LEGAL_SUFFIX = re.compile(r"\b(inc|llc|ltd|plc|corp|corporation|co|company|group|holdings|gmbh|limited)\b")

Checkpoint = Callable[[dict[str, Any], list["JobPosting"]], None]
# How a board was found when nothing of the company's own links it.
_UNLINKED = ("token_probe", ats.CITED_BY)

# What reading a detected board showed, kept on the ledger's ATS stage as ``verification``. A detected board is never
# by itself an open position: each step below is a separate fact, and only openings read from a board shown to be the
# company's are ever counted (the hiring signal is decided from the postings, not from this record).
BOARD_OPENINGS_FOUND = "open_positions_found"         # read, the company's, lists openings
BOARD_NO_OPENINGS = "no_open_positions"               # read, linked from the company's own site, lists none
BOARD_OWNERSHIP_UNCONFIRMED = "ownership_unconfirmed"  # read, but nothing shows it is the company's
BOARD_INACCESSIBLE = "board_inaccessible"             # refused, throttled or down: not read
BOARD_EXTRACTION_FAILED = "extraction_failed"         # answered, but nothing could be extracted (or reading raised)
BOARD_NOT_DETECTED = "not_detected"
BOARD_STATES = (BOARD_OPENINGS_FOUND, BOARD_NO_OPENINGS, BOARD_OWNERSHIP_UNCONFIRMED, BOARD_INACCESSIBLE,
                BOARD_EXTRACTION_FAILED, BOARD_NOT_DETECTED)


def board_verification(state: str, detected_by: Optional[str] = None, listed: Optional[int] = None) -> dict:
    """The separate facts behind one board's ``state``: was an ATS detected, is it shown to be the company's, was
    it read, and how many openings it listed (None: not known, because it was not read or nothing was counted)."""
    linked = detected_by == "careers_page"
    owned = {BOARD_OPENINGS_FOUND: True, BOARD_NO_OPENINGS: True, BOARD_OWNERSHIP_UNCONFIRMED: False,
             BOARD_INACCESSIBLE: True if linked else None, BOARD_EXTRACTION_FAILED: True if linked else None,
             BOARD_NOT_DETECTED: None}[state]
    accessed = {BOARD_INACCESSIBLE: False, BOARD_EXTRACTION_FAILED: False, BOARD_NOT_DETECTED: None}.get(state, True)
    return {"state": state, "ats_detected": state != BOARD_NOT_DETECTED, "ownership_confirmed": owned,
            "board_accessed": accessed,
            "openings": listed if state in (BOARD_OPENINGS_FOUND, BOARD_OWNERSHIP_UNCONFIRMED) else
            0 if state == BOARD_NO_OPENINGS else None,
            **({"detected_by": detected_by} if detected_by else {})}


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
    outcome: str = OUTCOME_INCOMPLETE
    verified_by: dict[str, int] = field(default_factory=dict)   # discovered_via -> counted openings
    unverified: int = 0              # stored postings that were not confirmed (never counted)
    ledger: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _normalized_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _company_name_matches(candidate: str | None, company: Company, aliases: tuple[str, ...] = ()) -> bool:
    candidate_name = _normalized_name(candidate)
    owners = {_normalized_name(company.name)}
    owners |= {_normalized_name(d.split(".")[0]) for d in (company.domain, *aliases)}
    return bool(candidate_name and candidate_name in owners)


def _employer_matches(candidate: str | None, company: Company, aliases: tuple[str, ...] = ()) -> bool:
    """The named employer is this company: its name or domain, ignoring a legal suffix."""
    def squash(value: str | None) -> str:
        return _normalized_name(_LEGAL_SUFFIX.sub(" ", (value or "").lower()))

    shown = squash(candidate)
    if not shown:
        return True      # a reply that names no employer is judged by its address alone
    owners = {squash(company.name), *(squash(d.split(".")[0]) for d in (company.domain, *aliases))}
    return any(o and (shown == o or (len(o) >= 4 and (o in shown or shown in o) and len(shown) >= 4))
               for o in owners)


def _same_company_host(url: str | None, domain: str, aliases: tuple[str, ...] = ()) -> bool:
    host = (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    for owned in (domain, *aliases):
        owned = owned.lower().removeprefix("www.")
        if host and (host == owned or host.endswith(f".{owned}")):
            return True
    return False


@dataclass
class _Owner:
    """Whose pages are the company's: its own host and rebrand aliases, plus the
    hosted job boards its own careers page links (the company saying where its jobs are).

    A linked board is the company's *tenant* on a hosted system (``board_scope``), not
    the whole host: ``jobs.lever.co/globex`` is not the company's because its page links
    ``jobs.lever.co/acme``."""
    domain: str
    aliases: tuple[str, ...] = ()
    linked: set[str] = field(default_factory=set)

    def owns(self, url: str | None) -> bool:
        if _same_company_host(url, self.domain, self.aliases):
            return True
        scope = board_scope(url or "")
        return scope is not None and scope in self.linked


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
    """One posting per opening (``posting_validation.identity_key``, the rule the stored view uses)."""
    unique: dict[tuple[str, str], JobPosting] = {}
    for posting in postings:
        unique.setdefault(identity_key(posting), posting)
    return list(unique.values())


def _extract_jsonld_jobs(body: str) -> list[dict]:
    """Job postings from schema.org JobPosting JSON-LD (see job_links.jsonld_jobs)."""
    return jsonld_jobs(body)


def _organization_name(item: dict) -> Optional[str]:
    organization = item.get("hiringOrganization")
    value = organization.get("name") if isinstance(organization, dict) else None
    return str(value) if value else None


_COUNTRY_CODES = {"US": "United States", "USA": "United States", "U.S.": "United States",
                  "U.S.A.": "United States", "UK": "United Kingdom", "GB": "United Kingdom"}


def _country_name(value: Any) -> Optional[str]:
    """schema.org gives a country as text, a code or a {"name": ...} object."""
    if isinstance(value, dict):
        value = value.get("name")
    text = str(value).strip() if value else ""
    return _COUNTRY_CODES.get(text.upper(), text) or None


def _place_text(node: Any) -> Optional[str]:
    """One schema.org place as text: locality, region and country as the page states them."""
    if isinstance(node, str):
        return node.strip() or None
    if not isinstance(node, dict):
        return None
    address = node.get("address")
    if isinstance(address, str):
        return address.strip() or None
    if isinstance(address, dict):
        # The country is part of where the job is: regional hiring is read from it.
        return ", ".join(str(v) for v in (address.get("addressLocality"), address.get("addressRegion"),
                                          _country_name(address.get("addressCountry"))) if v) or None
    return None


def _jsonld_location(item: dict) -> Optional[str]:
    """Where a structured job says it is, never more than it says.

    Every place it lists is kept (a job offered in two cities is not located in the first). A job
    declared remote (``TELECOMMUTE``) is located by the countries it names for applicants, or is
    plainly "Remote": the address a remote job lists is the employer's, not where the work is done."""
    remote = str(item.get("jobLocationType") or "").upper() == "TELECOMMUTE"
    if remote:
        required = item.get("applicantLocationRequirements")
        required = required if isinstance(required, list) else [required] if required else []
        countries = [c for c in (_country_name(r.get("name") if isinstance(r, dict) else r) for r in required) if c]
        return f"Remote - {', '.join(dict.fromkeys(countries))}" if countries else "Remote"
    places = item.get("jobLocation")
    places = places if isinstance(places, list) else [places] if places else []
    found = list(dict.fromkeys(p for p in (_place_text(node) for node in places) if p))
    return "; ".join(found[:6]) or None


def _jsonld_to_posting(company: Company, item: dict, url: str,
                       aliases: tuple[str, ...] = ()) -> Optional[JobPosting]:
    title = item.get("title")
    if not title:
        return None
    organization_name = _organization_name(item)
    if organization_name and not _company_name_matches(organization_name, company, aliases):
        return None
    loc = _jsonld_location(item)

    external_id = item.get("identifier")
    if isinstance(external_id, dict):
        external_id = external_id.get("value")
    source_job_id = str(external_id) if external_id else None
    if not external_id:
        digest = hashlib.sha256(f"{title}|{item.get('url') or url}".encode("utf-8")).hexdigest()[:16]
        external_id = f"jsonld:{digest}"

    closes = item.get("validThrough")
    raw: dict[str, Any] = {"validThrough": closes} if isinstance(closes, str) else {}
    if source_job_id:
        raw["source_job_id"] = source_job_id      # the employer's own number for the job; kept when the id is re-keyed
    listed = item.get("datePosted")
    if isinstance(listed, str) and parse_dt(listed) is None and parse_listed_date(listed) is not None:
        raw["date_posted_text"] = listed.strip()  # the page's own wording ("Posting Date: 11/19/2026")
    return JobPosting(
        domain=company.domain, ats_provider=None, source="careers_page",
        external_id=str(external_id), title=str(title),
        # The employer's name is not a department and must not classify the job.
        location=loc or None,
        employment_type=item.get("employmentType") if isinstance(item.get("employmentType"), str) else None,
        url=item.get("url") or url,
        posted_at=parse_listed_date(item.get("datePosted")),
        description=strip_html(item.get("description")),
        raw=raw,
    )


def _link_to_posting(domain: str, anchor: Anchor, title: str) -> JobPosting:
    digest = hashlib.sha256(anchor.key.encode("utf-8")).hexdigest()[:16]
    return JobPosting(
        domain=domain, ats_provider=None, source="careers_page",
        external_id=f"link:{digest}", title=title, url=anchor.key, description="",
    )


def _entry_posting(domain: str, title: str, page_url: str) -> JobPosting:
    digest = hashlib.sha256(f"{page_url}|{research_jobs.title_key(title)}".encode("utf-8")).hexdigest()[:16]
    return JobPosting(
        domain=domain, ats_provider=None, source="careers_page",
        external_id=f"entry:{digest}", title=title, url=page_url, description="",
    )


async def _page(fetcher: Fetcher, url: str) -> tuple[int, str, str]:
    get_page = getattr(fetcher, "get_page", None)
    if get_page is not None:
        return await get_page(url)
    status, body = await fetcher.get(url)
    return status, body, url


def _inaccessible(status: int) -> bool:
    """A refusal or an outage: the page may well exist, we were not let read it."""
    return status in (0, 401, 403, 429) or status >= 500


# --------------------------------------------------------------------------
# stage 2: the company's own careers pages
# --------------------------------------------------------------------------

@dataclass
class _PageRead:
    status: int = 0
    fetched: bool = False
    final_url: str = ""
    body: str = ""
    structured: list[JobPosting] = field(default_factory=list)
    jobs: list[Anchor] = field(default_factory=list)
    listings: list[Anchor] = field(default_factory=list)
    entries: list[SectionEntry] = field(default_factory=list)
    external: list[Anchor] = field(default_factory=list)
    states_none: bool = False
    rendered: bool = False          # the page draws its content with script and was read in a browser
    moved_to: Optional[str] = None  # another domain the company's careers address led to, or links to


@dataclass
class _Scrape:
    postings: list[JobPosting] = field(default_factory=list)
    error: Optional[str] = None
    listing_url: Optional[str] = None
    board: Optional[tuple] = None      # an ATS board linked from the job pages
    notes: list[str] = field(default_factory=list)
    pages: dict[str, str] = field(default_factory=dict)      # own pages read now: address -> body
    inaccessible: list[str] = field(default_factory=list)    # addresses that refused or failed
    states_none: bool = False          # a page said, in so many words, that nothing is open
    readable: bool = False             # at least one careers page was read
    dedicated: bool = False            # one of them is a page of its own, not the home page or a repeat of it
    generic: list[str] = field(default_factory=list)   # addresses that answered with a page already read
    no_careers_page: bool = False      # pages answered, but none is a careers page
    moved_to: Optional[str] = None     # another domain holding the careers pages; nothing there is counted


async def _read_listing(
    fetcher: Fetcher, company: Company, url: str, owner: _Owner,
) -> _PageRead:
    """One careers page: the structured jobs, job links and listing links it holds."""
    # The host has refused us this run (detection or an earlier page): its status is the answer, and the
    # request is not repeated. The address stays in the record's list of pages for a person to review.
    blocked = ats.diagnostics.host_blocked(url)
    if blocked is not None:
        return _PageRead(status=blocked, final_url=url)
    status, body, final_url = await _page(fetcher, url)
    ats.diagnostics.note_host_status(url, status)
    read = _PageRead(status=status, final_url=final_url, body=body or "")
    if status == 200 and owner.owns(url) and not owner.owns(final_url):
        read.moved_to = _other_employer_domain(final_url)
    if status != 200 or not body or not owner.owns(final_url):
        return read
    read.fetched = True
    # A careers page that is nearly all script says nothing to this reader. Opened once in a browser (when one
    # can be: ``csg.js_render``), what the browser ends up with is read below exactly like any page, and only
    # if the browser stayed on the company's own site. The page's address does not change.
    if ats.diagnostics.script_drawn(status, body):
        drawn = await js_render.render(fetcher, url, why="script_drawn")
        if drawn.ok and owner.owns(drawn.final_url or final_url):
            body = drawn.augmented()
            read.body, read.rendered = body, True
    _read_body(read, company, final_url, body, owner)
    # A careers page whose text the reader sees but whose job list a script fetches after the page loads (a site's
    # own jobs API) shows no job at all to this reader. When research reported open roles and the page, read as
    # served, lists none, it is opened once in a browser and read again exactly like any page.
    if (not read.rendered and not (read.structured or read.jobs or read.entries or read.listings) and not read.states_none
            and ats._careers_path(final_url) and _research_reports_open_roles(company)):
        drawn = await js_render.render(fetcher, url, why="no_jobs_found")
        if drawn.ok and owner.owns(drawn.final_url or final_url):
            read.body, read.rendered = drawn.augmented(), True
            read.structured, read.jobs, read.listings, read.external = [], [], [], []
            _read_body(read, company, final_url, read.body, owner)
    return read


def _read_body(read: _PageRead, company: Company, final_url: str, body: str, owner: _Owner) -> None:
    """What one careers page's HTML (as served, or as a browser drew it) holds: structured jobs, job links,
    listing links and the section of the page that lists openings."""
    for item in jsonld_jobs(body):
        posting = _jsonld_to_posting(company, item, final_url, owner.aliases)
        if posting is None or not (owner.owns(posting.url)
                                   or _company_name_matches(_organization_name(item), company, owner.aliases)):
            continue
        _mark_validation(posting, ownership="verified", current="verified", source_url=final_url,
                         reason="listed by the company careers page with a matching employer",
                         active_source="live_careers_listing",
                         evidence={"discovered_via": VIA_CAREERS, **({"rendered": True} if read.rendered else {})})
        read.structured.append(posting)
    every = anchors(final_url, body)
    own = [a for a in every if owner.owns(a.url)]
    read.jobs = [a for a in own if is_job_link(a)]
    read.listings = [a for a in own if is_listing_link(a) and a.url != final_url]
    read.external = [a for a in every if not owner.owns(a.url) and is_external_board_host(a.url)]
    read.entries, read.states_none = section_entries(final_url, body)
    if ats._careers_path(final_url) and not (read.jobs or read.entries or read.structured or read.external):
        # "See our openings" leading to another company's careers page, as after an acquisition.
        read.moved_to = next((domain for a in every if not owner.owns(a.url)
                              and urlparse(a.url).path.rstrip("/").lower() in ("/careers", "/career", "/jobs")
                              and (domain := _other_employer_domain(a.url))), None)


# Sites that list many employers' jobs: a link there says nothing about where a company's careers moved.
_JOB_MARKETS = ("linkedin.com", "indeed.com", "glassdoor.com", "wellfound.com", "angel.co", "ziprecruiter.com",
                "builtin.com", "monster.com", "google.com", "facebook.com")


def _other_employer_domain(url: str) -> Optional[str]:
    """The host of another organisation's site, or None for a job system or a job market."""
    host = bare_host(url)
    if not host or is_external_board_host(url) or any(host == m or host.endswith("." + m) for m in _JOB_MARKETS):
        return None
    return host


async def _confirm_link(
    fetcher: Fetcher, company: Company, anchor: Anchor, listing_url: str, owner: _Owner,
) -> tuple[Optional[JobPosting], str]:
    """Read one job's own page. Returns (posting or None if closed, body)."""
    listed = title_from(anchor)
    status, body, final_url = await _page(fetcher, anchor.url)
    if status in (404, 410):
        return None, ""
    ok = status == 200 and body and owner.owns(final_url)
    if ok:
        for item in jsonld_jobs(body):
            posting = _jsonld_to_posting(company, item, final_url, owner.aliases)
            if posting is not None:
                # Several jobs may share one page: keep the one this link names.
                if listed and not research_jobs.same_title(posting.title, listed) and len(jsonld_jobs(body)) > 1:
                    continue
                posting.url = anchor.key
                posting.external_id = _link_to_posting(company.domain, anchor, "x").external_id
                _mark_validation(posting, ownership="verified", current="verified", source_url=final_url,
                                 reason="job page structured data with a matching employer",
                                 active_source="live_careers_listing", evidence={"discovered_via": VIA_CAREERS})
                return posting, body
        page = read_detail_page(body, listed)
        if page.state == "closed":
            return None, body
        if page.state == "open":
            posting = _link_to_posting(company.domain, anchor, listed or page.title)
            posting.description = page.description
            posting.location = page.location
            _mark_validation(posting, ownership="verified", current="verified", source_url=final_url,
                             reason="job page read: matching heading and an application control",
                             active_source="live_careers_listing", evidence={"discovered_via": VIA_CAREERS})
            return posting, body
    if not listed:
        return None, body if ok else ""
    posting = _link_to_posting(company.domain, anchor, listed)
    _mark_validation(posting, ownership="verified", current="unverified", source_url=listing_url,
                     reason="job link on the careers page; its own page did not confirm an open job",
                     evidence={"discovered_via": VIA_CAREERS})
    return posting, body if ok else ""


def _listed_posting(posting: JobPosting, page_url: str) -> JobPosting:
    """A job the company's careers page lists under an open-positions heading,
    read now. The listing is the company stating what is open; its own page
    (when it has one) did not contradict it."""
    _mark_validation(posting, ownership="verified", current="verified", source_url=page_url,
                     reason="listed under an open-positions heading on the company's careers page, read now",
                     active_source="live_careers_listing",
                     evidence={"discovered_via": VIA_CAREERS, "listing_section": True})
    return posting


async def _scrape_careers_page_jobs(
    fetcher: Fetcher, company: Company, careers_url: Optional[str],
    aliases: tuple[str, ...] = (), extra_pages: tuple[str, ...] = (),
) -> _Scrape:
    """Job postings found on the company's own careers pages. `error` is set
    only on an actual fetch problem, never for "page had no jobs"."""
    owner = _Owner(company.domain, aliases)
    site = (company.research_outcomes or {}).get("_site_profile") or {}
    # Pages the research crawl already found are the likeliest careers pages.
    known = [u for u in (site.get("careers_pages") or []) if isinstance(u, str)][:MAX_LISTING_PAGES]
    urls = [careers_url] if careers_url else []
    urls += list(extra_pages) + known
    urls += [f"https://{d}{p}" for d in (company.domain, *aliases) for p in ats.CAREERS_PATHS[:4]]
    # Careers sites hosted off the apex (careers.acme.com) and the careers pages ATS detection already
    # read. Tried last, so a company whose usual pages answer is read exactly as before; every address
    # is still checked as the company's own before anything on it is used (`_read_listing`).
    owned_domains = (company.domain, *aliases)
    detected = [u for u in ats.diagnostics.read_pages(company.research_outcomes)
                if owner.owns(u) and u not in urls][:MAX_DETECTED_PAGES]
    guessed = [f"https://{sub}.{d}" for d in owned_domains for sub in ats.CAREERS_SUBDOMAINS
               if not d.startswith(f"{sub}.")]
    urls += detected + guessed
    # A guessed host that does not answer says nothing: no such host and a refusal look alike, so it is
    # never counted as a source that could not be read. A page detection saw answer is.
    guesses = {u for u in guessed if u not in detected}
    result = _Scrape()
    links: dict[str, Anchor] = {}
    section: dict[str, SectionEntry] = {}
    fetched_any, followed, boards_read = False, set(), 0
    home_hosts = {d.lower().removeprefix("www.") for d in (company.domain, *aliases)}
    read_bodies: dict[str, str] = {}      # a page's fingerprint -> the first address that served it

    def is_home(address: str) -> bool:
        parsed = urlparse(address or "")
        return ((parsed.hostname or "").lower().removeprefix("www.") in home_hosts
                and (parsed.path or "/") == "/" and not parsed.query)

    def take(read: _PageRead, listing_url: str) -> None:
        if read.rendered:
            note = f"careers page {read.final_url} draws its content with script; read in a browser"
            if note not in result.notes:
                result.notes.append(note)
        result.postings.extend(read.structured)
        for anchor in read.jobs:
            links.setdefault(anchor.key, anchor)
        for entry in read.entries:
            if entry.anchor is not None:
                links.setdefault(entry.anchor.key, entry.anchor)
                section[entry.anchor.key] = entry
            else:
                result.postings.append(_listed_posting(_entry_posting(company.domain, entry.title, listing_url),
                                                       listing_url))
        result.states_none = result.states_none or read.states_none

    for url in dict.fromkeys(urls):
        try:
            read = await _read_listing(fetcher, company, url, owner)
            result.moved_to = result.moved_to or read.moved_to
            if _inaccessible(read.status) and url not in result.inaccessible and url not in guesses:
                result.inaccessible.append(url)
            if not read.fetched:
                continue
            fingerprint = hashlib.sha1(read.body.encode("utf-8", "ignore")).hexdigest()
            if fingerprint in read_bodies:
                # The same page under another address (a catch-all, or a path that lands on the home
                # page): read once, never counted as a second careers page.
                result.generic.append(url)
                continue
            read_bodies[fingerprint] = url
            fetched_any = result.readable = True
            result.dedicated = result.dedicated or not (is_home(url) or is_home(read.final_url))
            result.pages[read.final_url] = read.body
            take(read, read.final_url)
            # Hosted boards the company's own page links are the company's boards.
            for hosted in read.external:
                if boards_read >= MAX_EXTERNAL_BOARDS:
                    break
                scope = board_scope(hosted.url)
                if scope is None or scope in owner.linked:
                    continue
                boards_read += 1
                owner.linked.add(scope)
                more = await _read_listing(fetcher, company, hosted.url, owner)
                if _inaccessible(more.status):
                    result.inaccessible.append(hosted.url)
                if more.fetched:
                    result.dedicated = True      # a job board the company's own page links
                    result.pages[more.final_url] = more.body
                    take(more, more.final_url)
                    if more.jobs or more.structured or more.entries:
                        result.listing_url = result.listing_url or hosted.url
            for listing in read.listings:
                if listing.url in followed or len(followed) >= MAX_LISTING_PAGES:
                    continue
                followed.add(listing.url)
                more = await _read_listing(fetcher, company, listing.url, owner)
                if _inaccessible(more.status):
                    result.inaccessible.append(listing.url)
                if more.fetched:
                    result.dedicated = True      # a listing page the careers page itself links
                    result.pages[more.final_url] = more.body
                    take(more, more.final_url)
                if more.jobs or more.structured or more.entries:
                    result.listing_url = listing.url
        except Exception as exc:
            result.error = f"careers page fetch error ({classify_error(exc)}): {exc}"
            break
        if result.postings or links:
            result.listing_url = result.listing_url or url
            break

    structured_urls = {p.url for p in result.postings}
    pending = [a for a in links.values() if a.key not in structured_urls]
    for index, anchor in enumerate(pending):
        if index >= MAX_DETAIL_PAGES:
            title = title_from(anchor)
            if title:
                posting = _link_to_posting(company.domain, anchor, title)
                _mark_validation(posting, ownership="verified", current="unverified",
                                 source_url=result.listing_url, reason="job page not read (per-company limit)",
                                 evidence={"discovered_via": VIA_CAREERS})
                result.postings.append(posting)
            continue
        try:
            posting, body = await _confirm_link(fetcher, company, anchor, result.listing_url or anchor.url, owner)
            if body and index < _BOARD_CHECK_PAGES:
                for domain in (company.domain, *aliases):
                    result.board = await ats._scan_body_for_board(fetcher, anchor.url, body, domain, company.name)
                    if result.board:
                        return result
        except Exception as exc:
            result.notes.append(f"job page error ({classify_error(exc)})")
            continue
        if posting is None:
            continue
        validation = posting.raw.get(_VALIDATION_KEY, {})
        if (validation.get("current") != "verified" and anchor.key in section
                and (is_job_link(anchor) or has_apply_control(body))):
            # The company's own heading says it is open, and the link is a job's address or its
            # page offers a way to apply; only its page closing it would say otherwise. A link
            # under such a heading to a page that is no job ("Become a Partner") is not counted.
            posting = _listed_posting(posting, result.listing_url or anchor.url)
        result.postings.append(posting)
    if len(pending) > MAX_DETAIL_PAGES:
        result.notes.append(f"{len(pending) - MAX_DETAIL_PAGES} job links beyond the {MAX_DETAIL_PAGES}-page limit were not confirmed")

    if not fetched_any and not result.error:
        result.error = "no careers page reachable (all candidate paths 404/unreachable)"
    elif fetched_any and not result.dedicated and not result.postings and not links and not result.error:
        # Something answered, but only the home page and pages that repeat it: there is no careers page
        # to say anything, so "reachable but no jobs found" would be a claim about a page that is not there.
        result.no_careers_page = True
        result.error = ("no careers page found: only the company's home page"
                        + (", or a page that answers every address," if result.generic else "")
                        + " answered")
    return result


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------

def _research_reports_open_roles(company: Company) -> bool:
    outcome = (company.research_outcomes or {}).get("open_roles")
    return isinstance(outcome, dict) and outcome.get("status") in research_jobs.ACCEPTED and bool(outcome.get("value"))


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
    via: str = VIA_ATS,
) -> list[JobPosting]:
    """The board's openings. They are the company's only when its site links the
    board or the board shows it is theirs (``ats.ownership``)."""
    with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen:
        postings = await ats.fetch_postings(fetcher, company.domain, provider, token)
    proof = None
    owned = (company.domain, *stored_aliases(company))
    if detected_by == "careers_page":
        identity = LINKED_BOARD
    elif (detected_by == ats.CITED_BY and provider in ats.TENANT_ASSIGNED
          and ats.board_is_named_by_token(provider, token, owned, company.name)):
        # Its address was read from a source, and the tenant the vendor provisioned for
        # this customer is called by this company's name.
        identity, proof = NAMED_BOARD, ats.ownership.CITED
    else:
        if postings:
            proof = await ats.ownership.proof(
                fetcher, provider, token, owned,
                [company.name, *recency.company_names(company)], postings)
        identity = NAMED_BOARD if proof else GUESSED_BOARD
    evidence = {**_reading(min(seen.values()) if seen else None),
                "listing_url": getattr(postings, "url", None) or next(iter(seen), None),
                "board_identity": identity, "board": f"{provider}:{token}", "discovered_via": via,
                **({"ownership_proof": proof} if proof else {}), **_listing_evidence(postings)}
    shown = identity != GUESSED_BOARD
    reason = (f"listed on the {provider} board ({identity.replace('_', ' ')})" if shown
              else f"on a guessed {provider} board that nothing shows is this company's")
    for p in postings:
        p.source = "ats"
        _mark_validation(p, ownership="verified" if shown else "unverified",
                         current="verified" if shown else "unverified", source_url=p.url,
                         reason=reason, active_source="live_ats_board", evidence=evidence)
    return Listing(_deduplicate_postings(postings), unreadable=bool(getattr(postings, "unreadable", False)),
                   malformed=bool(getattr(postings, "malformed", False)))


async def _empty_board_proof(fetcher: Fetcher, company: Company, provider: str, token: str) -> Optional[str]:
    """What shows an empty board nothing of the company's own links is the company's (``ats.ownership.proof``,
    with no openings to give an address), or None. Never raises: a proof that cannot be read is no proof."""
    owned = (company.domain, *stored_aliases(company))
    try:
        if provider in ats.TENANT_ASSIGNED and ats.board_is_named_by_token(provider, token, owned, company.name):
            return ats.ownership.CITED
        return await ats.ownership.proof(fetcher, provider, token, owned,
                                         [company.name, *recency.company_names(company)], [])
    except Exception:
        return None


def _unreadable(postings: object) -> bool:
    """The board was asked and nothing came back because it refused, throttled or was down
    (``ats.diagnostics.checked_fetch``): an empty listing that says nothing about its openings."""
    return not postings and bool(getattr(postings, "unreadable", False))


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


def _unverified_claim(company: Company, claim: research_jobs.Claim, reason: str,
                      via: str = VIA_RESEARCH) -> JobPosting:
    """A role research reported that no employer page confirmed. Stored with where
    research found it; it is not an opening anyone may count."""
    posting = JobPosting(
        domain=company.domain, ats_provider=None, source="web_search",
        external_id=research_jobs.external_id(company.domain, claim.title), title=claim.title,
        url=claim.source_url, description="",
    )
    return _mark_validation(
        posting, ownership="unverified", current="unverified", source_url=claim.source_url, reason=reason,
        evidence={"discovered_via": via, "research_confidence": claim.confidence,
                  "research_verification": claim.verification})


@dataclass
class _Run:
    """What one company's discovery has gathered so far."""
    company: Company
    run_id: Optional[str]
    claims: list[research_jobs.Claim]
    aliases: tuple[str, ...] = ()
    ats: list[JobPosting] = field(default_factory=list)
    careers: list[JobPosting] = field(default_factory=list)
    research: list[JobPosting] = field(default_factory=list)
    grounded: list[JobPosting] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    board: Optional[tuple] = None
    url: Optional[str] = None
    empty_board: bool = False          # a board lists nothing
    moved_to: Optional[str] = None     # the company's pages lead to this other domain
    probed: bool = False               # the board was only guessed, so its emptiness proves nothing
    first_party_empty: bool = False    # a first-party source was read and has no openings
    inaccessible: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    search_ran: bool = False
    search_status: Optional[str] = None
    pages: dict[str, str] = field(default_factory=dict)

    def stage(self, name: str, status: str, **detail: Any) -> None:
        self.stages[name] = {"status": status, "at": datetime.now(timezone.utc).isoformat(), **detail}

    def drop(self, why: str) -> None:
        self.dropped[why] = self.dropped.get(why, 0) + 1

    @property
    def quiet(self) -> bool:
        """A source the company itself provides (a board its site links, its careers
        page) was read and has no opening."""
        return self.first_party_empty or (self.empty_board and not self.probed)

    def nothing_left(self) -> bool:
        """No role is waiting on a check: research reported none and no source holds an
        opening it could not confirm. Only then does a quiet source mean "no openings"."""
        return not self.claims and not any((self.ats, self.careers, self.research, self.grounded))

    def counted(self) -> list[JobPosting]:
        return [p for p in (*self.ats, *self.careers, *self.research, *self.grounded)
                if is_current_validated_posting(p)]

    def unmatched(self) -> list[research_jobs.Claim]:
        shown = [p.title for p in self.counted()]
        left: list[research_jobs.Claim] = []
        for claim in self.claims:
            # A verified opening accounts for one claim, not for every claim that resembles it.
            twin = next((i for i, title in enumerate(shown) if research_jobs.same_title(claim.title, title)), None)
            if twin is None:
                left.append(claim)
            else:
                shown.pop(twin)
        return left

    def needs_more(self) -> bool:
        """Research reported roles nothing verified yet, and what is verified is small."""
        return bool(self.unmatched()) and len(self.counted()) < SMALL_BOARD


def _merge(run: _Run) -> list[JobPosting]:
    """Every posting once, most authoritative source first. An opening found by
    two sources is one opening: a lower source's posting is dropped when a higher
    one already holds a posting with the same title (one for one, so two real
    openings with one title stay two). A confirmed opening is never displaced by
    an unconfirmed one."""
    groups = [_deduplicate_postings(g) for g in (run.ats, run.careers, run.research, run.grounded)]
    # A careers page's listing text and the job's own page (or a research claim the listing confirmed)
    # are one opening: the richest record is kept, so the stored view counts what this counted.
    own_sources = [p for g in groups[1:] for p in g]
    kept = {id(p) for p in merge_listing_entries(own_sources)}
    for index in range(1, len(groups)):
        before = len(groups[index])
        groups[index] = [p for p in groups[index] if id(p) in kept]
        for _ in range(before - len(groups[index])):
            run.drop("listing_entry_merged")
    merged: list[JobPosting] = []
    held: list[str] = []
    for confirmed in (True, False):
        for group in groups:
            earlier = list(held)       # what higher sources already hold; each absorbs one posting
            for posting in group:
                if is_current_validated_posting(posting) != confirmed:
                    continue
                # The same matcher research claims are checked with: a location or team added to
                # one source's title ("Backend Engineer - Remote") does not make a second opening.
                twin = next((i for i, title in enumerate(earlier)
                             if research_jobs.same_title(posting.title, title)), None)
                if twin is not None:
                    earlier.pop(twin)
                    run.drop("duplicate_across_sources")
                    continue
                merged.append(posting)
                held.append(posting.title)
    return merged


def _causes(run: _Run, outcome: str, merged: list[JobPosting]) -> list[str]:
    """Why no role was confirmed, from what each stage recorded. Empty when one was, or when a source
    the company controls was read and says it has none. These say what happened; they never change
    the outcome, the hiring signal or a count."""
    if outcome in (OUTCOME_ATS, OUTCOME_CAREERS, OUTCOME_GROUNDED) or (outcome == OUTCOME_NONE and run.quiet):
        return []
    stages = run.stages
    causes: list[str] = []
    if run.moved_to:
        causes.append("careers_moved")
    if run.failures:
        causes.append("technical_error")
    if run.inaccessible:
        causes.append("source_unreadable")
    careers = (stages.get("careers_page") or {}).get("status")
    if careers == "no_careers_page":
        causes.append("no_careers_page")
    elif careers == "unreachable":
        causes.append("careers_pages_unreachable")
    if (stages.get("ats") or {}).get("status") == "unproven":
        causes.append("board_unproven")
    if (stages.get("ats") or {}).get("status") == "not_detected":
        causes.append("ats_not_detected")
    if run.unmatched() or any(not is_current_validated_posting(p) for p in merged):
        causes.append("roles_unconfirmed")
    if (stages.get("grounded") or {}).get("status") == "not_run":
        causes.append("web_search_not_run")
    return causes


def _ledger(run: _Run, outcome: str, signal: str, merged: list[JobPosting]) -> dict[str, Any]:
    return {
        "version": LEDGER_VERSION, "run_id": run.run_id, "updated_at": datetime.now(timezone.utc).isoformat(),
        "outcome": outcome, "hiring_signal": signal, "stages": run.stages,
        "counted": len([p for p in merged if is_current_validated_posting(p)]),
        "unverified": len([p for p in merged if not is_current_validated_posting(p)]),
        "dropped": run.dropped, "research_claims": len(run.claims),
        "inaccessible": len(dict.fromkeys(run.inaccessible)),
        **({"moved_to": run.moved_to} if run.moved_to and "careers_moved" in _causes(run, outcome, merged) else {}),
    }


def _stored_search(company: Company) -> Optional[dict[str, Any]]:
    """A grounded search answer already paid for, if it is recent enough to reuse."""
    stage = ((company.research_outcomes or {}).get(LEDGER_KEY) or {}).get("stages", {}).get("grounded")
    if not isinstance(stage, dict) or stage.get("status") not in (job_search.STATUS_DONE, job_search.STATUS_EMPTY):
        return None
    # Only an answer to this same question about this same company: a stage saved without
    # a key (or with another company's, or an older prompt's) is paid for again, never guessed at.
    if stage.get("key") != job_search.search_key(company):
        return None
    when = parse_dt(stage.get("at"))
    days = EMPTY_REUSE_DAYS if stage.get("status") == job_search.STATUS_EMPTY else GROUNDED_REUSE_DAYS
    if when is None or datetime.now(timezone.utc).replace(tzinfo=None) - when > timedelta(days=days):
        return None
    return stage


def _own_job_link(job: PageJob, page_url: str, owner: _Owner) -> Optional[Anchor]:
    """The opening's own address, when the page gave one: a link that identifies one job (or the structured
    record's own address, held to the same test), on a host the company owns, and not the listing page itself."""
    page = page_url.partition("#")[0].rstrip("/")
    candidate = job.anchor
    if candidate is None and job.structured is not None and isinstance(job.structured.get("url"), str):
        base, _, fragment = job.structured["url"].strip().partition("#")
        # No link text: the job's own title would make a department or location page ("/careers/engineering")
        # read as a job, so only the shape of the address decides.
        candidate = Anchor(base, (), fragment)
        if not is_job_link(candidate):          # a careers, department or listing address names no one job
            return None
    if candidate is None or urlparse(candidate.url).scheme not in ("http", "https"):
        return None
    if candidate.url.rstrip("/") == page or not owner.owns(candidate.url):
        return None
    return candidate


def _shared_addresses(company: Company, shown: list[tuple[str, str, PageJob]], owner: _Owner) -> set[tuple[str, str]]:
    """Addresses (by the rule that makes two postings one opening) that the pages give to different jobs:
    none of them names a job, so no posting takes one. One job shown twice under wordings that name the
    same opening ("Backend Engineer", "Backend Engineer (Remote)") keeps its address."""
    titles: dict[tuple[str, str], list[str]] = {}
    for title, page_url, job in shown:
        link = _own_job_link(job, page_url, owner)
        if link is not None:
            titles.setdefault(identity_key(_link_to_posting(company.domain, link, title)), []).append(title)
    return {key for key, names in titles.items()
            if any(not same_opening(a, b) for a, b in combinations(names, 2))}


def _confirmed_claim_posting(
    company: Company, claim: research_jobs.Claim, title: str, page_url: str, job: PageJob, owner: _Owner,
    shared: frozenset[tuple[str, str]] | set[tuple[str, str]] = frozenset(),
) -> JobPosting:
    """A role research reported that the company's own page shows. It keeps the opening's own address
    when the page links one; otherwise it is the listing entry it always was, found on that page."""
    posting = None
    if job.structured is not None:
        posting = _jsonld_to_posting(company, job.structured, page_url, owner.aliases)
        if posting is None:                      # another employer's record: it lends no address
            job = PageJob(job.title, job.anchor)
    link = _own_job_link(job, page_url, owner)
    if link is not None and identity_key(_link_to_posting(company.domain, link, title)) in shared:
        link = None                              # one address for several jobs: it names none of them
    if posting is None:
        posting = JobPosting(domain=company.domain, ats_provider=None, source="careers_page",
                             external_id="", title=title, url=page_url, description="")
    if link is not None:
        posting.url = link.key
        posting.external_id = _link_to_posting(company.domain, link, title).external_id
    else:
        posting.url = page_url
        posting.external_id = _entry_posting(company.domain, claim.title, page_url).external_id
    posting.title = title
    _mark_validation(
        posting, ownership="verified", current="verified", source_url=page_url,
        reason=("research reported this role; the company's own page shows it, with its own link, read now"
                if link is not None else "research reported this role; the company's own page shows it, read now"),
        active_source="live_careers_listing",
        evidence={**_reading(None), "discovered_via": VIA_RESEARCH, "research_source_url": claim.source_url,
                  "research_confidence": claim.confidence,
                  **({"listing_url": page_url} if link is not None else {})})
    return posting


async def _claims_stage(run: _Run, fetcher: Fetcher, owner: _Owner) -> None:
    """Check what research reported against pages of the employer's own, read now."""
    company = run.company
    pending = run.unmatched()
    if not pending:
        return
    pages = dict(run.pages)
    # The page research cited, when it is the company's own and not yet read.
    read = 0
    for source in dict.fromkeys(c.source_url for c in pending if c.source_url):
        if source in pages or not owner.owns(source) or read >= MAX_CLAIM_PAGES:
            continue
        read += 1
        with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen:
            status, body, final = await _page(fetcher, source)
        if _inaccessible(status):
            run.inaccessible.append(source)
        if status == 200 and body and owner.owns(final):
            pages[final] = body
            run.pages[final] = body
    shown: list[tuple[str, str, PageJob]] = []
    for page_url, body in pages.items():
        for job in page_jobs(page_url, body):
            key = research_jobs.title_key(job.title)
            same = [i for i, (title, _, _) in enumerate(shown) if research_jobs.title_key(title) == key]
            if job.anchor is None:
                if not same:                    # one title on two pages is one job
                    shown.append((job.title, page_url, job))
                continue
            if any(shown[i][2].anchor is not None and shown[i][2].anchor.key == job.anchor.key for i in same):
                continue
            bare = next((i for i in same if shown[i][2].anchor is None), None)
            if bare is not None:                # the same title, seen again with its own link: keep the link
                shown[bare] = (shown[bare][0], page_url, PageJob(job.title, job.anchor, shown[bare][2].structured))
            else:
                shown.append((job.title, page_url, job))
    shared = _shared_addresses(company, shown, owner)
    confirmed = 0
    for claim in pending:
        # A title the page shows once confirms one claim: two claims never share one listing.
        matches = [entry for entry in shown if research_jobs.same_title(claim.title, entry[0])]
        hit = next((m for m in matches if m[2].anchor is not None), matches[0] if matches else None)
        if hit is not None:
            shown.remove(hit)
            title, page_url, job = hit
            posting = _confirmed_claim_posting(company, claim, title, page_url, job, owner, shared)
            run.research.append(posting)
            confirmed += 1
            continue
        if claim.source_url and owner.owns(claim.source_url) and claim.source_url in pages:
            why = "research reported this role; the company's own page it cites does not show it"
        elif claim.source_url and not owner.owns(claim.source_url):
            why = (f"research reported this role from {urlparse(claim.source_url).hostname or 'another site'}; "
                   "no page of the company's own was readable to confirm it")
        else:
            why = "research reported this role; no page of the company's own was read that shows it"
        run.research.append(_unverified_claim(company, claim, why))
    run.stage("research_claims", "done", claims=len(run.claims), confirmed=confirmed,
              unverified=len(pending) - confirmed)
    if len(pending) - confirmed:
        run.notes.append(f"{len(pending) - confirmed} of {len(run.claims)} roles research reported "
                         f"could not be confirmed on an employer page (kept unverified, not counted)")


async def _validate_leads(
    run: _Run, fetcher: Fetcher, owner: _Owner, leads: list[job_search.Lead], boards: list[str],
    grounded_boards: list[str],
) -> None:
    """Check each lead a search named against the employer's own pages or board.

    A lead, and a third-party board address, count only when the search's grounding returned
    that address: one the model wrote but search never reached is not evidence of anything,
    whatever a fetch of it shows. The company's own careers pages a search named are read as
    stage 2 reads any of its pages (direct inspection), grounded or not."""
    company = run.company
    owned = (company.domain, *run.aliases)
    candidates: list[tuple[str, str, str]] = []
    for url in [*grounded_boards, *(lead.url for lead in leads if lead.grounded)]:
        for provider, token in ats.board_links(url):
            if (provider, token, url) not in candidates:
                candidates.append((provider, token, url))
    claimed_urls = set()
    if candidates:
        try:
            found = await ats._cited_board(fetcher, company.domain, company.name, owned, tuple(candidates))
        except Exception as exc:
            found = None
            run.notes.append(f"a board the search named could not be read ({classify_error(exc)})")
        if found:
            provider, token, how, url = found
            postings = await _ats_postings(fetcher, company, provider, token, how, via=VIA_GROUNDED)
            if postings and not _unproven(postings):
                run.grounded.extend(postings)
                run.board = run.board or found
                run.notes.append(f"{provider} board '{token}' named by a grounded search and shown to be the company's")
                run.notes.extend(_coverage_notes(postings, provider))
                claimed_urls.update(c[2] for c in candidates)
    # Careers addresses of the company's own that the search named.
    own_boards = [u for u in boards if owner.owns(u) and u not in run.pages and u not in claimed_urls][:MAX_OWNED_BOARDS]
    for url in own_boards:
        scraped = await _scrape_careers_page_jobs(fetcher, company, url, run.aliases)
        found_by_search = url in grounded_boards
        for posting in scraped.postings:
            posting.raw[_VALIDATION_KEY].update(
                discovered_via=VIA_GROUNDED if found_by_search else VIA_CAREERS, search_address=url,
                search_grounded=found_by_search)
            run.grounded.append(posting)
        run.pages.update(scraped.pages)
    for lead in leads:
        if lead.url in claimed_urls:
            continue
        if not lead.grounded:
            run.drop("not_among_the_search_sources")
            continue
        if not _employer_matches(lead.employer, company, run.aliases):
            run.drop("other_employer")
            continue
        if owner.owns(lead.url):
            anchor = Anchor(lead.url.split("#")[0], (lead.title,), lead.url.partition("#")[2])
            posting, _ = await _confirm_link(fetcher, company, anchor, lead.url, owner)
            if posting is None:
                run.drop("closed_or_missing")
                continue
            posting.location = posting.location or lead.location
            validation = posting.raw[_VALIDATION_KEY]
            validation.update(discovered_via=VIA_GROUNDED, grounded=lead.grounded, search_address=lead.url)
            run.grounded.append(posting)
        else:
            claim = research_jobs.Claim(lead.title, lead.url)
            posting = _unverified_claim(
                company, claim, f"found by a grounded search on {urlparse(lead.url).hostname}; "
                                "the company's own source was not read to confirm it", via=VIA_GROUNDED)
            posting.location = lead.location
            posting.external_id = "search:" + research_jobs.external_id(company.domain, lead.title).split(":", 1)[1]
            posting.raw[_VALIDATION_KEY].update(grounded=True)
            run.grounded.append(posting)


def _found_via(posting: JobPosting) -> str:
    via = posting.raw.get(_VALIDATION_KEY, {}).get("discovered_via")
    if via:
        return via
    return VIA_ATS if posting.source == "ats" else VIA_CAREERS if posting.source == "careers_page" else VIA_GROUNDED


def _outcome(run: _Run, merged: list[JobPosting]) -> tuple[str, str]:
    """(outcome, hiring_signal) for what was gathered."""
    counted = [p for p in merged if is_current_validated_posting(p)]
    if counted:
        # How the opening was found decides the label, not where it is stored: a board
        # a search named is a grounded find, however it is read afterwards.
        via = {_found_via(p) for p in counted}
        if VIA_ATS in via:
            return OUTCOME_ATS, "confirmed"
        if via & {VIA_CAREERS, VIA_RESEARCH}:
            return OUTCOME_CAREERS, "confirmed"
        return OUTCOME_GROUNDED, "confirmed"
    if run.quiet and run.nothing_left() and not merged:
        return OUTCOME_NONE, "none"
    if run.failures and not run.inaccessible and not merged:
        return OUTCOME_FAILED, "unknown"
    # Every source answered, a search found nothing either, and nothing is left unconfirmed:
    # no opening was found. Whether there are none is not known, so the signal stays unknown.
    if (run.search_ran and run.search_status in (job_search.STATUS_DONE, job_search.STATUS_EMPTY)
            and not run.inaccessible and not run.claims and not merged):
        return OUTCOME_NONE, "unknown"
    return OUTCOME_INCOMPLETE, "unknown"


_METHOD = {OUTCOME_ATS: "ats", OUTCOME_CAREERS: "careers_page", OUTCOME_GROUNDED: "web_search"}


async def discover_jobs(
    fetcher: Fetcher, company: Company, ats_result: Optional[tuple], *,
    searcher: Optional[job_search.Searcher] = None, run_id: Optional[str] = None,
    checkpoint: Optional[Checkpoint] = None,
) -> JobDiscoveryResult:
    """Run the multi-source chain (see the module docstring) for one company.

    `ats_result` is whatever `ats.detect()` has freshly verified for this company -- this function does not
    re-run detection, it decides what to do once detection has already
    succeeded or come up empty, and fetches ATS postings itself when a
    provider was resolved. ``searcher`` is the grounded-search source (None: not
    used); ``checkpoint`` is called with the ledger and postings after the
    stage that is expensive to repeat.

    An empty result is only reported as 'none' (no openings) when the board
    was linked from the company's own site (or a page of the company's own says
    nothing is open) and nothing else suggests it is hiring. A guessed board
    that is empty confirms nothing.
    """
    domain = company.domain
    run = _Run(company, run_id, research_jobs.claims(company))
    probed = unproven = False
    careers_url = company.careers_url
    # The board stored from an earlier run, then the one found now.
    ats.remember_oracle_board(company, (company.ats_provider, company.ats_token, company.ats_detected_by))
    ats.remember_oracle_board(company, ats_result)

    # --- 1. ATS ---
    if ats_result:
        provider, token, detected_by, board_url = ats_result
        careers_url = board_url or careers_url
        # A board nothing of the company's own links proves nothing by being empty: it was
        # guessed from the name, or its address was only cited by a source about the company.
        probed = run.probed = detected_by in _UNLINKED
        try:
            postings = await _ats_postings(fetcher, company, provider, token, detected_by)
        except Exception as exc:
            run.failures.append("ats")
            run.stage("ats", "failed", error=classify_error(exc), provider=provider, token=token,
                      verification=board_verification(BOARD_EXTRACTION_FAILED, detected_by))
            run.notes.append(f"ATS fetch failed ({classify_error(exc)}): {exc}; continuing to careers-page fallback")
        else:
            if postings and _unproven(postings):
                unproven = True
                run.stage("ats", "unproven", provider=provider, listed=len(postings),
                          verification=board_verification(BOARD_OWNERSHIP_UNCONFIRMED, detected_by, len(postings)))
                run.notes.append(f"a guessed {provider} board '{token}' lists {len(postings)} openings, but nothing "
                                 f"shows it is this company's: none were counted")
            elif postings:
                run.ats = postings
                run.board = ats_result
                run.url = _main_careers_page(board_url, company)
                # A board whose every entry is a standing "General Application" or talent-pool entry lists no
                # vacancy: it was read and shows no opening, not "N openings" none of which is counted. The entries
                # are kept as they are (never counted: ``posting_validation``), and the hiring signal is decided as
                # before, from the postings.
                standing = sum(1 for p in postings if is_standing_entry(p.title))
                if standing == len(postings):
                    verification = board_verification(BOARD_NO_OPENINGS, detected_by, 0)
                    verification["standing_entries"] = standing
                    run.notes.append(f"the {provider} board '{token}' lists only {standing} general-application or "
                                     "talent-pool entr" + ("y" if standing == 1 else "ies") + ", not a vacancy")
                else:
                    verification = board_verification(BOARD_OPENINGS_FOUND, detected_by, len(postings) - standing)
                    if standing:
                        verification["standing_entries"] = standing
                run.stage("ats", "done", provider=provider, token=token, found=len(postings),
                          verification=verification)
                run.notes.extend(_coverage_notes(postings, provider))
            elif _unreadable(postings):
                # Refused, throttled or down: the board was not read, so it is not known to be empty. It
                # is a source that could not be read, and it never shows the company has no openings.
                run.inaccessible.append(f"{provider} board '{token}'")
                malformed = bool(getattr(postings, "malformed", False))
                run.stage("ats", "unreachable", provider=provider, token=token,
                          verification=board_verification(BOARD_EXTRACTION_FAILED if malformed else BOARD_INACCESSIBLE,
                                                          detected_by))
                run.notes.append(f"the {provider} board '{token}' could not be read (refused, rate-limited or "
                                 "unavailable), which is not the same as a board with no openings")
            else:
                run.empty_board = True
                # An empty board can still show whose it is (its declared website, its own page linking the
                # company): then it is the company's board with no openings, not a board of unknown owner. It stays
                # unlinked, so it still says nothing about hiring (``probed`` is unchanged).
                owner_proof = await _empty_board_proof(fetcher, company, provider, token) if probed else None
                verification = board_verification(BOARD_NO_OPENINGS if owner_proof or not probed
                                                  else BOARD_OWNERSHIP_UNCONFIRMED, detected_by, 0)
                if owner_proof:
                    verification["ownership_proof"] = owner_proof
                run.stage("ats", "empty", provider=provider, token=token, verification=verification)
                kind = ("guessed" if detected_by == "token_probe" else "cited" if detected_by == ats.CITED_BY
                        else "linked")
                run.notes.append(f"{kind} {provider} board '{token}' lists no open postings"
                                 + (f"; the board shows it is the company's ({owner_proof}), but nothing of the "
                                    "company's own links it, so that shows nothing about hiring" if owner_proof
                                    else "; nothing of the company's own links it, so that shows nothing" if probed
                                    else ""))
    else:
        run.stage("ats", "not_detected", verification=board_verification(BOARD_NOT_DETECTED))
        run.notes.append("ATS not detected")

    # A board that already gave a sufficient answer ends discovery here.
    if run.ats and not run.needs_more():
        return _finish(run, company, ats_result, probed, careers_url, checkpoint)
    if run.ats:
        run.notes.append("the board lists fewer openings than research reported; other sources were read too")

    # --- 2. the company's own careers pages ---
    aliases = tuple(dict.fromkeys(
        [*await official_aliases(fetcher, domain, company.name), *stored_aliases(company)]))
    run.aliases = aliases
    owner = _Owner(domain, aliases)
    if aliases:
        run.notes.append(f"company site redirects to {', '.join(aliases)}")
    with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen:
        try:
            scraped = await _scrape_careers_page_jobs(fetcher, company, careers_url, aliases)
        except Exception as exc:
            run.failures.append("careers_page")
            scraped = _Scrape(error=f"careers page scrape crashed ({classify_error(exc)}): {exc}")
    for posting in scraped.postings:
        validation = posting.raw.get(_VALIDATION_KEY)
        if validation:
            validation.update(_reading(seen.get(posting.url, min(seen.values()) if seen else None)))
    run.notes.extend(scraped.notes)
    run.pages.update(scraped.pages)
    run.inaccessible.extend(u for u in scraped.inaccessible if u not in run.inaccessible)
    run.first_party_empty = run.first_party_empty or (scraped.states_none and not scraped.postings)
    identity = (company.research_outcomes or {}).get("_identity") or {}
    # A home page that leads elsewhere without proof of a rename, or careers pages on another domain.
    run.moved_to = scraped.moved_to or (identity.get("redirects_to") if not aliases else None)

    # A guess that proved nothing is worth reading again if the company's own pages link it.
    if scraped.board and (unproven or tuple(scraped.board[:2]) != tuple((ats_result or (None, None))[:2])):
        provider, token, detected_by, _ = scraped.board
        try:
            postings = await _ats_postings(fetcher, company, provider, token, detected_by)
        except Exception as exc:
            postings = []
            run.notes.append(f"linked ATS fetch failed ({classify_error(exc)})")
        if _unreadable(postings):
            run.inaccessible.append(f"{provider} board '{token}'")
            run.notes.append(f"the {provider} board '{token}' linked from the job pages could not be read")
        if postings and not _unproven(postings):
            run.notes.append(f"{provider} board '{token}' linked from the company's job pages")
            run.notes.extend(_coverage_notes(postings, provider))
            run.ats = [*run.ats, *postings]
            run.board = scraped.board
            run.url = scraped.listing_url
            run.stage("ats_linked", "done", provider=provider, found=len(postings),
                      verification=board_verification(BOARD_OPENINGS_FOUND, detected_by, len(postings)))
            ats_result = ats_result or scraped.board
            if not run.needs_more():
                return _finish(run, company, ats_result, probed, careers_url, checkpoint)

    # A board that was only guessed, or could not be read, is not recorded.
    careers_postings = _deduplicate_postings(scraped.postings)
    run.url = run.url or scraped.listing_url or careers_url
    if careers_postings:
        confirmed = sum(1 for p in careers_postings if is_current_validated_posting(p))
        if run.empty_board:
            run.notes.append(f"conflict: the board is empty but the careers pages list {len(careers_postings)} jobs")
        if not confirmed:
            run.notes.append(f"{len(careers_postings)} job links found, none confirmed open by their own page")
        run.careers = careers_postings
        run.stage("careers_page", "done", found=len(careers_postings), confirmed=confirmed)
    elif scraped.error:
        run.notes.append(scraped.error)
        run.stage("careers_page",
                  "failed" if run.failures and "careers_page" in run.failures
                  else "no_careers_page" if scraped.no_careers_page else "unreachable",
                  error=scraped.error[:200])
    else:
        run.notes.append("careers page reachable but no jobs found")
        run.stage("careers_page", "empty", states_none=scraped.states_none)
    if scraped.states_none and not careers_postings:
        run.notes.append("the company's careers page states that no positions are open")

    # A company that was bought may send applicants to its owner's board.
    if not run.counted() and (not ats_result or probed):
        try:
            shared = await parent_board.find(fetcher, company, aliases)
        except Exception as exc:
            shared = None
            run.notes.append(f"parent board check failed ({classify_error(exc)})")
        if shared:
            board = (shared.provider, shared.token, parent_board.DETECTED_BY, shared.via)
            with observed_fetches(LISTING_MAX_AGE_SECONDS) as seen_board:
                listed = await ats.fetch_postings(fetcher, domain, shared.provider, shared.token)
            own = [p for p in listed if shared.names_company(p)]
            run.notes.append(
                f"careers page sends applicants to the {shared.owner} {shared.provider} board: "
                f"{len(own)} of {len(listed)} openings name this company and are counted")
            evidence = {**_reading(min(seen_board.values()) if seen_board else None),
                        "listing_url": next(iter(seen_board), None), "board_identity": LINKED_BOARD,
                        "board": f"{shared.provider}:{shared.token}", "parent_board_of": shared.owner,
                        "discovered_via": VIA_ATS, **_listing_evidence(listed)}
            for p in own:
                p.source = "ats"
                _mark_validation(p, ownership="verified", current="verified", source_url=p.url,
                                 reason=f"names this company on the {shared.owner} board its careers page links",
                                 active_source="live_ats_board", evidence=evidence)
            run.url = shared.via
            if own:
                run.board = board
                run.ats = _deduplicate_postings(own)
            return _finish(run, company, None, True, careers_url, checkpoint)

    # --- 3. what research already reported, checked against the company's own pages ---
    if run.claims:
        try:
            await _claims_stage(run, fetcher, owner)
        except Exception as exc:
            run.failures.append("research_claims")
            run.stage("research_claims", "failed", error=classify_error(exc))
            run.notes.append(f"checking what research reported failed ({classify_error(exc)})")
    if run.empty_board and not probed and not run.counted() and run.claims:
        run.notes.append("conflict: research reports open roles but the board is empty")

    # --- 4. grounded search: only when the sources above left nothing, or too little ---
    wanted = (not run.counted() and not (run.quiet and run.nothing_left())) or (
        run.needs_more() and bool(run.inaccessible))
    if wanted and searcher is not None:
        await _search_stage(run, fetcher, company, owner, searcher, checkpoint)
    elif wanted:
        run.stage("grounded", "not_run", reason="grounded search is not available for this run")

    return _finish(run, company, ats_result, probed, careers_url, checkpoint)


async def _search_stage(
    run: _Run, fetcher: Fetcher, company: Company, owner: _Owner, searcher: job_search.Searcher,
    checkpoint: Optional[Checkpoint],
) -> None:
    stored = _stored_search(company)
    leads: list[job_search.Lead]
    boards: list[str]
    grounded_boards: list[str]
    if stored is not None:
        leads = [job_search.Lead.from_dict(d) for d in stored.get("leads") or [] if isinstance(d, dict)]
        boards = [b for b in stored.get("boards") or [] if isinstance(b, str)]
        grounded_boards = [b for b in stored.get("grounded_boards") or [] if isinstance(b, str)]
        run.search_ran, run.search_status = True, stored.get("status")
        run.stages["grounded"] = {**stored, "reused": True}
        run.notes.append("a recent grounded search for this company was reused (no new Gemini call)")
    else:
        try:
            result = await searcher(
                company, known_titles=[c.title for c in run.claims],
                lead_urls=research_jobs.lead_urls(company)[:8])
        except Exception as exc:
            run.failures.append("grounded_search")
            run.stage("grounded", "failed", error=classify_error(exc))
            run.notes.append(f"grounded job search failed ({classify_error(exc)})")
            return
        run.search_ran, run.search_status = True, result.status
        leads, boards, grounded_boards = result.leads, result.boards, result.grounded_boards
        run.stage("grounded", result.status, key=job_search.search_key(company),
                  leads=[lead.as_dict() for lead in leads], boards=boards,
                  grounded_boards=grounded_boards, sources=result.sources, calls=result.calls,
                  **({"error": result.error} if result.error else {}))
        if result.status == job_search.STATUS_BLOCKED:
            run.inaccessible.append("grounded search (quota or rate limit)")
            run.notes.append(f"grounded job search did not complete (quota or rate limit): {result.error or ''}".strip())
        elif result.status == job_search.STATUS_ERROR:
            run.failures.append("grounded_search")
            run.notes.append(f"grounded job search did not complete (error): {result.error or ''}".strip())
        elif result.status == job_search.STATUS_OFF:
            run.search_ran = False
        else:
            run.notes.append(f"grounded job search named {len(leads)} openings"
                             + (f" and {len(boards)} job pages" if boards else ""))
        if checkpoint is not None:
            # The answer is paid for: keep it before it is validated.
            try:
                checkpoint(_ledger(run, OUTCOME_INCOMPLETE, "unknown", []), [])
            except Exception as exc:
                run.notes.append(f"checkpoint not saved ({classify_error(exc)})")
    try:
        await _validate_leads(run, fetcher, owner, leads, boards, grounded_boards)
    except Exception as exc:
        run.failures.append("grounded_validation")
        run.notes.append(f"checking the search's results failed ({classify_error(exc)})")
    if run.dropped:
        run.notes.append("search results set aside: " + ", ".join(f"{n} {why.replace('_', ' ')}" for why, n in run.dropped.items()))


def _finish(
    run: _Run, company: Company, ats_result: Optional[tuple], probed: bool, careers_url: Optional[str],
    checkpoint: Optional[Checkpoint],
) -> JobDiscoveryResult:
    """Merge the sources, name the outcome, and build the result."""
    domain = company.domain
    merged = _merge(run)
    outcome, signal = _outcome(run, merged)
    counted = [p for p in merged if is_current_validated_posting(p)]
    verified_by: dict[str, int] = {}
    for p in counted:
        via = _found_via(p)
        verified_by[via] = verified_by.get(via, 0) + 1
    unverified = len(merged) - len(counted)

    method = _METHOD.get(outcome, "unknown")
    if outcome == OUTCOME_GROUNDED and any(p.source == "ats" for p in counted):
        method = "ats"           # found by a search, read from an applicant-tracking board
    if outcome == OUTCOME_NONE and signal == "none" and run.empty_board and ats_result:
        method = "ats"           # a board the company's own site links was read and is empty
    # A board that was only guessed, or could not be read, is not recorded.
    board = run.board or (ats_result if ats_result and not probed else None)

    notes = list(run.notes)
    if not counted:
        if outcome == OUTCOME_NONE and signal == "none":
            notes.append("no open jobs: the company's own source was read and lists none")
        elif outcome == OUTCOME_NONE:
            notes.append("no open jobs found by any source checked (the signal stays unknown: no source "
                         "of the company's own states that it has none)")
        elif outcome == OUTCOME_FAILED:
            notes.append("job discovery hit a technical error before it could finish")
        elif run.inaccessible:
            notes.append("a source could not be read: " + ", ".join(dict.fromkeys(run.inaccessible))[:300])
    names = {VIA_ATS: board[0] if board else "ats", VIA_CAREERS: "careers page scrape",
             VIA_RESEARCH: "careers page scrape", VIA_GROUNDED: "grounded search"}
    source = " + ".join(dict.fromkeys(names.get(v, v) for v in verified_by)) or None
    if method == "ats" and not counted and board:
        source = board[0]

    # A search answer already paid for stays on record when this run never reached that stage.
    earlier = ((company.research_outcomes or {}).get(LEDGER_KEY) or {}).get("stages", {}).get("grounded")
    if ("grounded" not in run.stages and isinstance(earlier, dict)
            and earlier.get("status") in (job_search.STATUS_DONE, job_search.STATUS_EMPTY)):
        run.stages["grounded"] = earlier
    ledger = _ledger(run, outcome, signal, merged)
    ledger["verified_by"] = verified_by
    ledger["causes"] = _causes(run, outcome, merged)
    if "careers_moved" in ledger["causes"]:
        run.notes.append(f"the company's site or careers pages now lead to {run.moved_to}, another domain: "
                         "check there by hand; nothing on it was counted as this company's")
    company.research_outcomes = {**(company.research_outcomes or {}), LEDGER_KEY: ledger}
    ats.remember_oracle_board(company, board)
    print(f"[jobs_discovery] {domain}: {outcome} -> {len(counted)} counted, {unverified} unverified, "
          f"hiring_signal={signal}{' (' + '; '.join(notes) + ')' if notes else ''}")
    return JobDiscoveryResult(
        postings=merged, method=method, source=source, hiring_signal=signal,
        ats_provider=board[0] if board else None, ats_token=board[1] if board else None,
        # A careers page already known stays known: a board found by its
        # name has no page of its own to replace it with.
        ats_detected_by=board[2] if board else None,
        careers_url=run.url or careers_url or company.careers_url,
        notes="; ".join([f"outcome={outcome}", *notes]) if (notes or not counted) else None,
        outcome=outcome, verified_by=verified_by, unverified=unverified, ledger=ledger,
    )


async def _search_jobs_external(domain: str, name: Optional[str]) -> tuple[list[JobPosting], Optional[str]]:
    """External web-search hiring fallback (disabled).

    The grounded search that replaced it is ``job_search`` (one Gemini call, run
    through the shared queue, every result checked against the employer's own
    pages). Reading an arbitrary search provider's results is not used.
    """
    raise RuntimeError(
        "external hiring web search is disabled (use job_search, the grounded Gemini search)"
    )
