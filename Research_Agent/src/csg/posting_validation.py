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


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalized_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _explicitly_closed(raw: dict[str, Any], now: datetime) -> bool:
    for field in _STATUS_FIELDS:
        value = raw.get(field)
        if isinstance(value, str) and value.strip().lower().replace(" ", "_") in _CLOSED_STATES:
            return True
    if any(raw.get(field) is False for field in _FALSE_FIELDS):
        return True
    for field in _EXPIRY_FIELDS:
        value = _parse_datetime(raw.get(field))
        if value is not None and value <= now:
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
    if _STANDING.search(posting.title or ""):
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
        from urllib.parse import urlparse

        parts = urlparse(posting.url)
        ids = _JOB_ID_QUERY.findall(parts.query)
        canonical = f"{parts.netloc}{parts.path}".rstrip("/").lower() + ("?" + ids[0] if ids else "")
        if parts.fragment:
            canonical += "#" + parts.fragment.lower()
        return ("url", canonical)
    return (posting.source, external_id)
