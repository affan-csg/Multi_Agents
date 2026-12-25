"""Shared current-posting eligibility rules for Research reads and scoring.

A posting counts as a verified current opening only while there is a recent,
recorded reading of the employer's own source that still offered it. When that
cannot be shown the posting is ``uncertain``: it stays stored, and it is not
counted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import JobPosting
from .research_jobs import same_title

MAX_CURRENT_POSTING_AGE_DAYS = 45
# How recently the source must have been read for the posting to count at all.
LIVE_BOARD_CONFIRMATION_DAYS = 14
# A listing open longer than this is more likely standing or forgotten than a
# live vacancy.
MAX_LISTED_AGE_DAYS = 365
# Records made before the fetch time was kept may have been served from the
# HTTP cache, which held a response for up to this long.
LEGACY_CACHE_BOUND_DAYS = 7

LINKED_BOARD = "linked_from_company_site"
NAMED_BOARD = "board_name_matches_company"
GUESSED_BOARD = "guessed_token"

ACTIVE = "verified_active"
UNCERTAIN = "uncertain"
CLOSED = "closed"

_LIVE_SOURCES = {"live_ats_board", "live_careers_listing"}
_CLOSED_STATES = {"closed", "expired", "filled", "inactive", "archived", "removed"}
_STATUS_FIELDS = ("status", "state", "jobStatus", "postingStatus", "employmentStatus")
_FALSE_FIELDS = ("isActive", "active", "is_open", "isOpen")
_EXPIRY_FIELDS = ("validThrough", "expiresAt", "expirationDate", "closedAt", "closed_at",
                  "application_deadline", "applicationDeadline")
# Entries that invite applications without there being a particular vacancy.
_STANDING = re.compile(
    r"\b(?:general (?:application|interest|submission)s?|(?:open|speculative|spontaneous|unsolicited) "
    r"application|talent (?:pool|community|network|pipeline|bank)|future (?:opportunit(?:y|ies)|openings?"
    r"|roles?|positions?)|expressions? of interest|join (?:our|the) talent"
    r"|do(?:n'?t| not) see (?:a|the|your) (?:role|position|job|fit)|evergreen)\b", re.I)


def is_standing_entry(title: Any) -> bool:
    """The entry invites applications without a particular vacancy ("General Application", "Talent Community")."""
    return bool(_STANDING.search(str(title or "")))


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:       # "0001-01-01T00:00:00+05:00": a placeholder that cannot be shifted
        return parsed.replace(tzinfo=timezone.utc)


def _normalized_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# An expiry before this is a placeholder (the Unix epoch, 0001-01-01, 1900-01-01), not a
# date anyone closed a job on: no job board existed to close it. It says nothing, so it
# neither keeps a job open nor closes it. A real past date still closes the job.
EARLIEST_REAL_EXPIRY = datetime(2000, 1, 1, tzinfo=timezone.utc)


def _explicitly_closed(raw: dict[str, Any], now: datetime) -> bool:
    for field in _STATUS_FIELDS:
        value = raw.get(field)
        if isinstance(value, str) and value.strip().lower().replace(" ", "_") in _CLOSED_STATES:
            return True
    if any(raw.get(field) is False for field in _FALSE_FIELDS):
        return True
    for field in _EXPIRY_FIELDS:
        value = _parse_datetime(raw.get(field))
        if value is not None and EARLIEST_REAL_EXPIRY <= value <= now:
            return True
    return False


@dataclass(frozen=True)
class Activity:
    status: str                 # ACTIVE, UNCERTAIN or CLOSED
    reason: str
    evidence: dict[str, Any]    # what the status rests on
    needs_rescan: bool = False  # only a fresh reading of the source can settle it


def activity(posting: JobPosting, now: datetime | None = None) -> Activity:
    """Whether the posting can be counted as open now, and on what evidence."""
    validation = posting.raw.get("_csg_validation") or {}
    current_time = _normalized_datetime(now or datetime.now(timezone.utc))
    source = validation.get("active_source")
    evidence: dict[str, Any] = {
        "source": source, "listing_url": validation.get("listing_url") or validation.get("source_url"),
        "board_identity": validation.get("board_identity"),
    }

    def result(status: str, reason: str, needs_rescan: bool = False) -> Activity:
        return Activity(status, reason, evidence, needs_rescan)

    if validation.get("current") == "delisted":
        return result(CLOSED, "no longer listed on the employer's job board")
    if _explicitly_closed(posting.raw, current_time):
        return result(CLOSED, "the source marks it closed or past its deadline")
    if (validation.get("ownership") != "verified" or validation.get("current") != "verified"
            or source not in _LIVE_SOURCES):
        return result(UNCERTAIN, "never confirmed open on the employer's own source")
    if is_standing_entry(posting.title):
        return result(UNCERTAIN, "a standing talent-pool or general-application entry, not a vacancy")

    observed = _parse_datetime(validation.get("listing_fetched_at"))
    recorded = observed is not None
    if observed is None and (stamped := _parse_datetime(validation.get("retrieved_at"))):
        observed = stamped - timedelta(days=LEGACY_CACHE_BOUND_DAYS)
    if observed is None:
        return result(UNCERTAIN, "no record of when the source was read", True)
    unseen = (current_time - observed).total_seconds() / 86400
    evidence.update(
        observed_at=observed.isoformat(), days_since_observed=round(max(0.0, unseen), 1),
        observation_basis="recorded fetch time" if recorded else
        f"recording time less {LEGACY_CACHE_BOUND_DAYS} days of possible caching")
    if unseen < -1:
        return result(UNCERTAIN, "the recorded reading is dated in the future")
    if unseen > LIVE_BOARD_CONFIRMATION_DAYS:
        return result(UNCERTAIN, f"not read on its source within {LIVE_BOARD_CONFIRMATION_DAYS} days; "
                                 "a rescan is needed", True)

    posted_at = posting.posted_at or posting.first_seen
    if posted_at is None:
        return result(ACTIVE, "offered by the employer's source when last read; posting date unknown")
    age = (current_time - _normalized_datetime(posted_at)).total_seconds() / 86400
    evidence.update(age_days=round(age, 1),
                    age_basis="posting date" if posting.posted_at else "first seen by this system")
    if age < -1:
        return result(UNCERTAIN, "the posting date is in the future")
    if age <= MAX_CURRENT_POSTING_AGE_DAYS:
        return result(ACTIVE, "recently posted and offered by the employer's source when last read")
    # Older than 45 days: only a direct reading of a board that is
    # demonstrably the employer's can vouch for it.
    if source != "live_ats_board":
        return result(UNCERTAIN, f"older than {MAX_CURRENT_POSTING_AGE_DAYS} days and not on an "
                                 "applicant-tracking board")
    if age > MAX_LISTED_AGE_DAYS:
        return result(UNCERTAIN, "listed for over a year: a standing or forgotten listing is likely")
    if validation.get("board_identity") not in (LINKED_BOARD, NAMED_BOARD):
        return result(UNCERTAIN, f"older than {MAX_CURRENT_POSTING_AGE_DAYS} days and nothing recorded "
                                 "shows the board is the employer's own")
    if not recorded:
        return result(UNCERTAIN, f"older than {MAX_CURRENT_POSTING_AGE_DAYS} days with no recorded "
                                 "direct reading of the board")
    return result(ACTIVE, "still listed on the employer's own board when it was last read")


def is_current_validated_posting(
    posting: JobPosting, now: datetime | None = None,
) -> bool:
    """True only for a posting verified active (see ``activity``)."""
    return activity(posting, now).status == ACTIVE


# A title shown without a job page of its own, or one a research claim or a search named:
# identified by what it is, never by the page it was found on (several share one page).
_IDENTITY_IDS = ("entry:", "research:", "search:")
_JOB_ID_QUERY = re.compile(r"(?:^|&)(?:gh_jid|jobid|job_id|jid|ashby_jid|lever_id)=([^&]+)", re.I)


# --- one opening, seen as a listing entry and as its own page -----------------------------
#
# A careers page often lists its openings as text ("Sales Lead Account Executive Remote
# Japan | Tokyo") and also links each one to its own page ("Lead Account Executive"). The
# listing entry says an opening exists; the job's own page also gives its address, location
# and identifier. They are one opening, and the richer record is the one that is kept.
# The pipeline counts and the stored view (API, rescore, Hiring Models) both use this.

_WORDS = re.compile(r"[a-z0-9]+")
# Words that, added before or after a title, make it a different job: a level of seniority, another
# role ("Account Executive Manager", "Backend Engineer Intern"), or a specialisation ("Enterprise
# Account Executive", "Technical Product Manager"). A department ("Sales", "Professional Services"),
# a work mode and a place are not: they are how a careers page prints the same job.
_DIFFERENT_JOB = frozenset({
    # seniority
    "senior", "sr", "staff", "principal", "lead", "junior", "jr", "associate", "chief", "head", "vp",
    "director", "manager", "intern", "assistant", "executive", "deputy", "founding", "president",
    # another role
    "internship", "specialist", "analyst", "engineer", "developer", "architect", "consultant",
    "representative", "coordinator", "administrator", "officer", "scientist", "designer", "recruiter",
    "trainee", "apprentice", "contractor", "contract", "temp", "temporary", "technician", "researcher",
    "advisor", "writer", "programmer",
    # a specialisation of the role
    "enterprise", "strategic", "technical", "key", "group", "application", "applications", "field",
    "inside", "outside", "named", "regional", "global", "commercial", "corporate", "midmarket", "mid",
    "smb", "public", "federal", "government", "customer", "solutions",
})
_LEVEL_WORD = re.compile(r"^(?:i{1,3}|iv|v|vi|[1-9])$")
MAX_PREFIX_WORDS, MAX_SUFFIX_WORDS = 3, 8      # a department; a work mode and a place


def _title_words(title: str) -> list[str]:
    return _WORDS.findall((title or "").lower().replace("&", " and "))


def _contained(inner: str, outer: str) -> bool:
    """``inner`` is the job's title and ``outer`` is that title with a department before it and a
    work mode and place after it. A one-word title only ever matches itself. What ``outer`` adds
    must be a department, a work mode or a place (see ``_DIFFERENT_JOB``), short, and not a
    qualifier of the title itself ("Software Engineer, Infrastructure")."""
    a = _title_words(inner)
    text = (outer or "").lower().replace("&", " and ")
    spans = [(m.group(), m.end()) for m in _WORDS.finditer(text)]
    b = [word for word, _ in spans]
    if len(a) < 2 or len(a) >= len(b):
        return False
    for start in range(len(b) - len(a) + 1):
        if b[start:start + len(a)] != a:
            continue
        before, after = b[:start], b[start + len(a):]
        if len(before) > MAX_PREFIX_WORDS or len(after) > MAX_SUFFIX_WORDS:
            continue
        if any(word in _DIFFERENT_JOB for word in before + after):
            continue
        if after and _LEVEL_WORD.match(after[0]):
            continue
        if text[spans[start + len(a) - 1][1]:].lstrip()[:1] in (",", ":", ";"):
            continue
        return True
    return False


def same_opening(a: str, b: str) -> bool:
    return same_title(a, b) or _contained(a, b) or _contained(b, a)


def _richness(posting: JobPosting) -> int:
    """0 a job's own page (or its board's record), 1 an entry in the company's listing, 2 an entry
    only a research claim named, 3 a lead no employer page confirmed. A richer record absorbs a
    poorer one that names the same opening."""
    external_id = posting.external_id or ""
    if external_id.startswith(("research:", "search:")):
        return 3
    if external_id.startswith("entry:"):
        via = (posting.raw.get("_csg_validation") or {}).get("discovered_via")
        return 1 if via in (None, "careers_page") else 2
    return 0


def merge_listing_entries(postings: list[JobPosting]) -> list[JobPosting]:
    """The postings with each opening once, the richest record kept (see above).

    Only openings counted as current take part, and never a board's own records (``ats``): a board
    is one source and is compared with the others by title elsewhere. A record absorbs at most one
    record of each poorer kind (one listing entry, one research claim), so two openings with one
    title (two cities) stay two. The closest wording pairs first, so "Enterprise Account Executive
    Remote" goes to the page titled "Enterprise Account Executive", never to "Account Executive".
    A record that is itself absorbed still accounts for the poorer record that names the same
    opening: a page, its listing entry and a research claim are one."""
    pool = [p for p in postings if p.source != "ats" and activity(p).status == ACTIVE]
    words = [len(_title_words(p.title)) for p in pool]
    pairs = sorted(
        (abs(words[i] - words[j]), i, j)
        for i in range(len(pool)) for j in range(len(pool))
        if _richness(pool[i]) < _richness(pool[j]) and same_opening(pool[i].title, pool[j].title))
    taken: set[tuple[int, int]] = set()        # (keeper, kind of record it has absorbed)
    absorbed: set[int] = set()
    for _, keeper, other in pairs:
        kind = _richness(pool[other])
        if (keeper, kind) in taken or other in absorbed:
            continue
        taken.add((keeper, kind))
        absorbed.add(other)
    gone = {id(pool[i]) for i in absorbed}
    return [p for p in postings if id(p) not in gone]


def identity_key(posting: JobPosting) -> tuple[str, str]:
    """What makes two postings one opening.

    The pipeline counts openings and the stored view (API, rescore, exports) reads
    them back: both use this one rule, so the same openings are the same number in
    both. A board's own identifier is the opening's identity (an address may carry
    it in a query no rule here knows: UKG's ``?opportunityId=``); a title with no
    page of its own is identified by itself; only a plain job link is identified by
    its address, with its ``#fragment`` and job-id query kept."""
    if posting.source == "ats" and posting.external_id:
        return (f"ats:{posting.ats_provider}", posting.external_id)
    external_id = posting.external_id or ""
    if posting.url and (not external_id or external_id.startswith("link:")):
        from .http import safe_urlparse

        parts = safe_urlparse(posting.url)
        ids = _JOB_ID_QUERY.findall(parts.query)
        canonical = f"{parts.netloc}{parts.path}".rstrip("/").lower() + ("?" + ids[0] if ids else "")
        if parts.fragment:
            canonical += "#" + parts.fragment.lower()
        return ("url", canonical)
    return (posting.source, external_id)
