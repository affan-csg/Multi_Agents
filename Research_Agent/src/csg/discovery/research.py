"""Real company enrichment using Gemini AI for firmographic research.

Uses Google's Gemini API with grounded search to look up real company
data: employee count, revenue, funding, industry, and description.
All data is returned with strict provenance tracking.

Gemini is the sole external AI/research provider.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import hashlib
import os
import re
import threading
import time as _time
import unicodedata
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Optional

import httpx

from .gemini_keys import (
    GeminiKeyPool, is_connection_error, is_daily_quota_exhausted,
    make_ipv4_async_httpx_client,
)
from ..gemini_queue import (
    LATE_RESPONSE_GRACE_SECONDS, GeminiQuotaBlocked, GeminiRetryLater,
    generate_content_async,
)
from ..models import Company, ProvenanceValue
from ..normalization import normalize_company_type
from ..diagnostics import log_event
from ..usage_tracker import gemini_token_details, operation, repeating, retry_in_place, track
from .. import headcount, source_authority
from ..aliases import resolve_identity, stored_aliases
from . import grounding_trace, pipeline_v2, rendered_pages, reply_journal
from .. import claim_quality, evidence_strength, reconciliation
from .. import refresh, research_fields
from .. import cost_controls
from .. import consistency, coverage, recency, source_links, titles
from .. import model_guard

# The one model this system calls. Derived from the central guard so it can never
# drift from the other agents' constant (see csg/model_guard.py).
_GEMINI_MODEL = model_guard.GEMINI_MODEL

# ``source`` of a value the model reported with a source URL that the provider's
# grounding could not tie to it. See ``csg.recovery.accept_model_reported``.
MODEL_REPORTED_SOURCE = "model_reported"

# A rejection for one of these reasons is a judgement that the value is wrong or
# unusable (corrupted text, a different financial concept, conflicting claims, a
# host that is not the company's, a call to action). Every other rejection only
# says the value could not be tied to its source. Only the first kind makes a
# company ``needs_review``; the second is a gap, never a verdict.
_HARD_REJECTION_CODES = frozenset({
    "malformed_text", "financial_concept_mismatch", "conflicting_claims",
    "website_host_mismatch", "criterion_mismatch", "call_to_action",
    "not_meaningful_hiring_fit",
})

# --- Rejection-reason diagnostics (Fix #4) ------------------------------------
# Lightweight in-process counters keyed by (stage, field, rejection_code).
# Incremented at every ``rejection_reasons[field] = reason`` site and queryable
# via ``rejection_diagnostics()`` / ``reset_rejection_diagnostics()``.
# No locking: every caller runs on the single asyncio event-loop thread, and
# ``record_rejection`` contains no ``await``, so it always runs to completion
# between one task's await points -- no other task can interleave a read and
# write of the same counter. This module does use a ThreadPoolExecutor
# elsewhere (grounding-redirect resolution), but that pool's worker functions
# never call ``record_rejection`` themselves; only the event loop does, after
# collecting the pool's results. If that ever changes, these counters would
# need a lock.
_rejection_counts: dict[tuple[str, str, str], int] = {}


def record_rejection(stage: str, field: str, reason: str) -> None:
    """Increment the rejection counter for one field in one stage."""
    code = _rejection_code(reason)
    key = (stage, field, code)
    _rejection_counts[key] = _rejection_counts.get(key, 0) + 1


def rejection_diagnostics() -> dict[tuple[str, str, str], int]:
    """Snapshot of (stage, field, rejection_code) → count."""
    return dict(_rejection_counts)


def reset_rejection_diagnostics() -> None:
    """Clear the counters (call between benchmark runs)."""
    _rejection_counts.clear()

# A connection error (dropped TLS handshake, connect timeout, ...) can be a
# one-off blip even with IPv4 pinning -- worth one quick retry on the same
# key before surfacing the error.
_CONNECTION_ERROR_RETRIES = 1
_CONNECTION_ERROR_RETRY_DELAY = 2.0
_GEMINI_RATE_LIMIT_RETRIES = 1
_GEMINI_RATE_LIMIT_RETRY_DELAY = 2.0
_ENRICH_RETRY_DELAY_CAP_SECONDS = 30.0
# Google's Search grounding backend occasionally returns web_search_queries
# with no grounding_chunks/grounding_supports at all -- the model ran a
# search, but the provider sent back no evidence to verify any claim against.
# That is a provider-side hiccup on this one call, not a property of the
# enterprise client surface or this stage's prompt: the same company's other
# stages in the same run routinely do get grounding. One retry on the same
# key is worth it before the stage is demoted to needs_review. The retry is used
# only if it brings grounding, and whatever only the first answer said is still
# kept, as model_reported (_keep_first_answer).
_EMPTY_GROUNDING_RETRIES = int(os.environ.get("RESEARCH_EMPTY_GROUNDING_RETRIES", "1") or 0)
# Read the company's own pages before the model is asked: they aim its searches
# and are the first place a rejected claim is confirmed (csg/recovery.py).
SITE_FIRST = os.environ.get("RESEARCH_SITE_FIRST", "true").lower() not in {"0", "false", "no"}
# Confirm rejected values on the pages they cite. On unless switched off.
PAGE_RECOVERY = os.environ.get("RESEARCH_PAGE_RECOVERY", "true").lower() not in {"0", "false", "no"}
_EMPTY_GROUNDING_RETRY_DELAY = 2.0

_FIELD_LEVEL_ENRICHMENT_REASONS = frozenset({
    "complete_with_gaps", "incomplete_result", "ungrounded_response",
    "empty_response", "partial", "needs_review",
})
_OPERATIONAL_ENRICHMENT_REASONS = frozenset({
    "no_api_key", "quota_exhausted", "rate_limited", "connection_error",
    "timeout", "parse_error", "request_error", "interrupted",
})
_TERMINAL_ENRICHMENT_STATUSES = frozenset({
    "complete", "complete_with_gaps", "partial", "needs_review",
})
_VALIDATION_REASON_MARKERS = (
    "supporting url", "conflicting claims", "grounding",
    "could not be verified", "not present in provider", "excerpt",
)
# Legacy runs stored field-level outcomes as failure reasons and kept no
# per-company summary at all. Those reasons are research status, not provider
# outages, so they are folded into the neutral count the Dashboard shows
# instead of being repeated as raw codes in a run summary.
_PRESENTED_FAILURE_COUNT_FIELD = {
    "incomplete_result": "enrich_partial",
    "partial": "enrich_partial",
    "needs_review": "enrich_needs_review",
    "ungrounded_response": "enrich_needs_review",
    "complete_with_gaps": "enrich_complete_with_gaps",
    "empty_response": "enrich_research_incomplete",
}

_FIELD_CRITERIA = {
    "official_website": "automatic_website",
    "headquarters": "automatic_headquarters",
    "employee_range": "automatic_company_size",
    "company_classification": "automatic_company_type",
    # What the company actually does (Cybersecurity, SaaS, AI/ML, ...). Kept
    # separate from company_classification, which is ownership/maturity.
    "business_category": "automatic_business_category",
    "leadership": "company_leadership",
    "services": "company_services",
    "hiring_service_fit": "company_hiring_fit",
    "revenue": "company_revenue",
    "funding": "company_funding",
    "industry": "company_industry",
    "description": "company_description",
}
# Outcome field -> the Company attribute holding its provenance envelope. Used
# to report the source tier of the value that was actually stored, not only of
# evidence items.
_PROVENANCE_OUTCOME_FIELDS = {
    "official_website": "website",
    "headquarters": "headquarters",
    "company_classification": "company_type",
    "business_category": "business_category",
    "employee_range": "employee_count",
    "revenue": "revenue",
    "funding": "funding",
}
# Every researched field can carry its own evidence item: the claim the model
# returned, the source it cited, the excerpt and the tier. One set keeps the
# synthesis and the validation loop in step -- a field cannot be stored
# without a chance to persist, and be checked against, its evidence.
_EVIDENCE_FIELDS = frozenset(_FIELD_CRITERIA)
# Fields whose competing claims are compared for contradiction. Multi-valued
# fields (leadership, services) legitimately carry several claims, and the
# value-shape fields (headquarters envelope, website URL) are not comparable
# claim-for-claim, so they are excluded exactly as before.
_EVIDENCE_CONFLICT_FIELDS = frozenset({
    "employee_range", "services", "hiring_service_fit", "industry",
    "description", "leadership",
})
# Fields whose value is stored only through validated evidence. Every other
# field is accepted by an authoritative value check (save_fact, industry,
# description), and evidence for it is provenance -- never a second route to
# acceptance.
_EVIDENCE_ONLY_FIELDS = frozenset({"services", "hiring_service_fit", "leadership"})
# Value fields validated after the evidence loop; their evidence is collected
# before the authoritative decision and kept in step by that block.
_DEFERRED_VALUE_EVIDENCE_FIELDS = frozenset({"industry", "description"})
# Fields whose excerpt may be returned under a sibling response key, matching
# the value/source fallbacks in field_sources below.
_EVIDENCE_EXCERPT_ALIASES = {
    "employee_range": ("employee_count",),
    "company_classification": ("company_type",),
}
_REQUIRED_RESPONSE_FIELDS = (
    "official_website", "headquarters", "company_type", "business_category",
    "employee_count", "revenue", "funding", "industry", "description",
    "employee_range", "services", "leadership", "hiring_service_fit",
    "classification_evidence", "research_evidence",
)
_REQUIRED_RESPONSE_KEYS = frozenset({
    *_REQUIRED_RESPONSE_FIELDS,
    "official_website_source_url", "official_website_excerpt",
    "headquarters_source_url", "headquarters_excerpt",
    "company_type_source_url", "company_type_excerpt",
    "business_category_source_url", "business_category_excerpt",
    "employee_count_source_url", "employee_count_excerpt",
    "revenue_source_url", "revenue_excerpt", "funding_source_url", "funding_excerpt",
    "industry_source_url", "industry_excerpt", "description_source_url", "description_excerpt",
    "employee_range_source_url", "employee_range_excerpt", "services_source_url", "services_excerpt",
    "hiring_service_fit_source_url", "hiring_service_fit_excerpt",
})
_FALLBACK_QUERIES = (
    ("official_website", "{name} {domain} official company website about"),
    ("headquarters", "{name} {domain} headquarters city country official"),
    ("employee_range", "{name} {domain} employee count company size range"),
    ("company_classification", "{name} {domain} company type public private startup systems integrator"),
    ("business_category", "{name} {domain} what the company does products industry category"),
    ("leadership", "{name} {domain} leadership CEO CTO talent acquisition executives"),
    ("services", "{name} {domain} services products what the company offers"),
    ("hiring_service_fit", "{name} {domain} careers open engineering data jobs contractors staffing services"),
    ("revenue", "{name} {domain} reported revenue annual revenue financial results"),
    ("funding", "{name} {domain} funding investment financing"),
    ("industry", "{name} {domain} industry products market"),
    ("description", "{name} {domain} company overview what the company does"),
)


# Bumped whenever the field-outcome model changes meaning. A stored summary
# carries this value so a later run can tell "researched under the current
# request model and still has gaps" apart from "finished under an older one".
ENRICH_REQUEST_VERSION = "2026-12-site-first-recovery-v6"

# A rejected claim on these fields is recorded on the field and still counts as
# a gap, but it does not demote the whole company to needs_review: a leadership
# or services claim that failed validation says nothing about whether the
# identity and financial facts are correct. Identity/financial fields stay
# demoting -- an unverified headquarters or revenue is what a reviewer is for.
_NON_BLOCKING_REVIEW_FIELDS = frozenset({
    "leadership", "services", "hiring_service_fit",
}) | frozenset(research_fields.DEPTH_FIELD_NAMES)

# Groupable codes for a rejected/blocking field, so repeated causes can be
# counted across a run instead of re-reading prose reasons.
_REJECTION_REASON_CODES = (
    ("grounding support was unavailable", "grounding_unavailable"),
    ("does not state the claim", "segment_does_not_state_claim"),
    ("not present in provider results", "url_not_in_grounding"),
    ("not among the grounded sources", "url_not_in_grounding"),
    ("supporting url is missing", "supporting_url_missing"),
    ("supporting url missing", "supporting_url_missing"),
    ("source url is missing", "supporting_url_missing"),
    ("not represented in its supporting excerpt", "claim_not_in_excerpt"),
    ("supporting excerpt not found", "claim_not_in_excerpt"),
    ("malformed or replacement characters", "malformed_text"),
    ("call to action", "call_to_action"),
    ("not a meaningful hiring fit", "not_meaningful_hiring_fit"),
    ("financial", "financial_concept_mismatch"),
    ("conflicting claims", "conflicting_claims"),
    ("criterion does not match", "criterion_mismatch"),
    ("website host does not match", "website_host_mismatch"),
    ("failed source, excerpt, or criterion validation", "validation_failed"),
)


def _rejection_code(reason: Any) -> str:
    """Stable, groupable code for a field-level rejection reason."""
    text = str(reason or "").lower()
    for marker, code in _REJECTION_REASON_CODES:
        if marker in text:
            return code
    return "rejected" if text else "unknown"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalized_source_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    # "&" and "and" are the same assertion, and sources mix them freely:
    # a claim of "Co-Founder & CEO" must not fail against "co-founder and CEO".
    normalized = re.sub(r"\s*&\s*", " and ", normalized)
    return " ".join(normalized.split()).casefold()


def _has_source_excerpt(source_url: str, excerpt: Any, source_content: dict[str, str]) -> bool:
    if not isinstance(excerpt, str) or not excerpt.strip():
        return False
    content = source_content.get(source_url, "")
    return bool(content) and _normalized_source_text(excerpt) in _normalized_source_text(content)


# --- Text encoding guard ------------------------------------------------------
# Provider/search output occasionally arrives with a byte sequence decoded as
# the wrong charset ("S\ufffdo Paulo", "S\u00c3\u00a3o Paulo"). Those are not
# facts about the company and must never be stored as verified data. Detection
# is read-only: a malformed value is rejected, never silently repaired, because
# a guessed repair can change the fact itself.
_REPLACEMENT_CHAR = "\ufffd"
_DISALLOWED_TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _text_is_malformed(value: str) -> bool:
    """True for replacement characters, control bytes, or Latin-1/UTF-8 mojibake."""
    if not isinstance(value, str) or not value:
        return False
    if _REPLACEMENT_CHAR in value or _DISALLOWED_TEXT_CONTROLS.search(value):
        return True
    try:
        repaired = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return False
    # A clean Latin-1/Unicode string is unchanged by the round trip. Only a
    # string whose bytes happen to form valid UTF-8 (the mojibake signature)
    # changes, so this does not reject accented text such as "S\u00e3o Paulo".
    return repaired != value


def _has_malformed_text(value: Any) -> bool:
    """True when any string inside a claim/envelope is malformed."""
    if isinstance(value, str):
        return _text_is_malformed(value)
    if isinstance(value, dict):
        return any(
            _has_malformed_text(key) or _has_malformed_text(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_has_malformed_text(item) for item in value)
    return False


# A grounding segment must be a real sentence, not a bare token, before it can
# support a claim.
_MIN_SUPPORT_TEXT_CHARS = 12
_NEGATION_CUE = re.compile(
    r"\b(?:not|no|never|neither|nor|without|isn't|aren't|wasn't|weren't|doesn't|don't)\b"
)
# Marks the end of the clause nearest a matched value, so the negation check
# below only looks inside that clause rather than a fixed span of raw
# characters. A sentence boundary (. ! ? ; ,) always starts a new clause in
# the shapes this guards against ("Unlike competitors that are not fully
# automated, Zapier is a workflow automation platform." -- the negation
# describes competitors, an earlier and separate clause, not Zapier). A
# negation that genuinely applies to the match always sits in the words
# immediately before it with nothing separating them ("is NOT a workflow
# automation platform, contrary to..." -- "NOT" directly precedes the match,
# no comma between them), so treating a comma as a boundary does not weaken
# that case; it only stops the lookback from crossing into an earlier,
# unrelated clause.
_CLAUSE_BOUNDARY = re.compile(
    r"[.!?;,]|\b(?:but|however|yet|although|though|unlike|whereas|while|in fact)\b"
)
_THOUSANDS_SEPARATOR = re.compile(r"(?<=\d),(?=\d)")
_UNIT_WORDS = {"k": "thousand", "m": "million", "b": "billion"}
_CLAIM_ALIASES = {
    "public company": ("public company", "publicly traded company"),
    "private company": ("private company", "privately held company"),
    "smb": ("smb", "small business", "small-to-medium business"),
    "system integrator": (
        "system integrator", "systems integrator", "systems integration provider",
    ),
    "ai/ml": ("ai/ml", "artificial intelligence", "machine learning"),
    # Leadership titles: sources spell out roles the response abbreviates.
    "ceo": ("ceo", "chief executive officer"),
    "cto": ("cto", "chief technology officer"),
    "cfo": ("cfo", "chief financial officer"),
    "coo": ("coo", "chief operating officer"),
    "cmo": ("cmo", "chief marketing officer"),
    "cio": ("cio", "chief information officer"),
    "cro": ("cro", "chief revenue officer"),
    "cpo": ("cpo", "chief product officer"),
    "chro": ("chro", "chief people officer", "chief human resources officer"),
    "vp": ("vp", "vice president"),
    "svp": ("svp", "senior vice president"),
    "evp": ("evp", "executive vice president"),
    "co-founder": ("co-founder", "cofounder", "co founder"),
    "co founder": ("co founder", "co-founder", "cofounder"),
}

# _CLAIM_ALIASES above is keyed by each entry's own abbreviated form, so a
# claim spelled "CEO" finds its alternatives ("chief executive officer") but
# a claim spelled "Chief Executive Officer" does not find "ceo" -- the
# lookup only ever checks the claim's own text as the key. Real sources are
# not consistent about which form they use (a company's own bio page may
# spell titles out while the news coverage cited alongside it abbreviates
# them, or the reverse), so a claim built from the spelled-out form was
# wrongly rejected against an excerpt using the abbreviation. This index
# maps every alternative string back to its whole tuple, derived once from
# the table above rather than hand-duplicated, so the two can never drift
# out of sync.
_CLAIM_ALIAS_REVERSE_INDEX: dict[str, tuple[str, ...]] = {
    alternative: alternatives
    for alternatives in _CLAIM_ALIASES.values()
    for alternative in alternatives
}


def _support_text(value: str) -> str:
    """Normalize text for claim comparison without changing its wording."""
    return _THOUSANDS_SEPARATOR.sub("", _normalized_source_text(value))


_TRAILING_SENTENCE_PUNCTUATION = re.compile(r"[.!?,;:]+$")


def _value_variants(value: str) -> list[str]:
    """Wordings that express the same claim (number, currency and unit forms).

    The prompt tells Gemini to write a full FINDINGS sentence and copy it
    (minus the trailing source URL) into the matching JSON value, so a claim
    commonly arrives as a complete sentence with its own terminal punctuation
    -- "Zapier is a workflow automation platform." -- while the excerpt that
    states the same fact may be a mid-paragraph clause with none ("...Zapier
    is a workflow automation platform that connects..."). Without a
    punctuation-stripped variant the literal "." in the claim never matches
    the clause boundary in the excerpt, and a claim Gemini copied correctly
    is rejected as unsupported. Stripping only *trailing* punctuation (never
    internal punctuation, which can be part of the stated fact itself, as in
    "$50M, Series C") keeps this additive: every match the exact-text variant
    already found still matches.
    """
    base = _support_text(value)
    variants = {base}
    trimmed = _TRAILING_SENTENCE_PUNCTUATION.sub("", base)
    if trimmed:
        variants.add(trimmed)
    match = re.fullmatch(r"\$?\s*(\d+(?:\.\d+)?)\s*([kmb])\b", trimmed or base)
    if match:
        number, unit = match.groups()
        word = _UNIT_WORDS[unit]
        variants.update({
            f"{number} {word}", f"${number} {word}", f"{number}{unit}",
            f"${number}{unit}",
        })
    return [variant for variant in variants if variant]


def _text_supports_value(value: str, text: str) -> bool:
    """True only when `text` states this exact value as a whole, non-negated phrase.

    Substring containment is deliberately not enough: a value that happens to
    appear inside a different word, or in a negated sentence ("is not a
    cybersecurity company"), does not support the claim.
    """
    haystack = _support_text(text)
    if len(haystack) < _MIN_SUPPORT_TEXT_CHARS:
        return False
    for variant in _value_variants(value):
        pattern = rf"(?<![a-z0-9]){re.escape(variant)}(?![a-z0-9])"
        for match in re.finditer(pattern, haystack):
            window = haystack[max(0, match.start() - 48):match.start()]
            # Only search back as far as the nearest clause boundary inside
            # the window: a negation word belonging to an earlier, separate
            # clause must not suppress a match it was never about, while a
            # negation word in the *same* clause as the match -- no boundary
            # between them -- still must. rfinditer has no reverse form, so
            # collect the boundaries and take the last (rightmost, i.e.
            # nearest-to-the-match) one.
            boundaries = list(_CLAUSE_BOUNDARY.finditer(window))
            clause = window[boundaries[-1].end():] if boundaries else window
            if not _NEGATION_CUE.search(clause):
                return True
    return False


def _url_host(url: str) -> Optional[str]:
    try:
        host = (httpx.URL(url).host or "").lower()
    except Exception:
        return None
    return host.removeprefix("www.") or None


# --- Source quality ----------------------------------------------------------
# Mirrors the source priority the prompt gives the model. Tier 1 is the company
# itself, tier 2 is first-party disclosure (press wires, investor relations,
# regulators), tier 3 is established business press and company databases, and
# tier 4 is everything else (blogs, forums, social posts, aggregator scrapes).
# Tiers never upgrade a model's stated confidence; they only cap it.
#
# A publication is tier 3 when it has an editorial staff that reports and edits
# what it prints and answers for it with corrections. Sites whose company pages
# are generated, scraped, self-submitted or estimated do not meet that test.
# (Some company databases and review sites listed below predate it; their rank
# is unchanged and still to be decided.) On an established publisher's site,
# paid, partner, contributor-council and opinion sections are not its reporting
# and stay tier 4.
SOURCE_TIER_OFFICIAL = 1
SOURCE_TIER_FIRST_PARTY = 2
SOURCE_TIER_ESTABLISHED = 3
SOURCE_TIER_UNCLASSIFIED = 4

_FIRST_PARTY_SOURCE_HOSTS = source_authority.FIRST_PARTY_HOSTS
_ESTABLISHED_SOURCE_HOSTS = source_authority.ESTABLISHED_HOSTS
_NOT_REPORTING_SEGMENTS = source_authority.NOT_REPORTING_SEGMENTS
_CONFIDENCE_ORDER = ("low", "medium", "high")
_SOURCE_TIER_CONFIDENCE_CAP = {
    SOURCE_TIER_OFFICIAL: "high",
    SOURCE_TIER_FIRST_PARTY: "high",
    SOURCE_TIER_ESTABLISHED: "medium",
    SOURCE_TIER_UNCLASSIFIED: "low",
}


def _host_within_domain(host: Optional[str], domain: Optional[str]) -> bool:
    """True when `host` is the domain itself or a subdomain of it."""
    normalized_host = (host or "").strip().lower().removeprefix("www.")
    normalized_domain = (domain or "").strip().lower().removeprefix("www.")
    return bool(
        normalized_host and normalized_domain
        and (
            normalized_host == normalized_domain
            or normalized_host.endswith(f".{normalized_domain}")
        )
    )


def _source_quality_tier(
    url: Any,
    company_domain: Optional[str] = None,
    official_hosts: Optional[set[str]] = None,
) -> int:
    """Deterministic source tier for a cited URL (see the constants above).

    `official_hosts` carries domains proven to belong to the company by a
    verified relationship (see `_verified_official_alias_hosts`), so a
    legitimate alias is tier 1 without a hardcoded company/domain list.
    """
    host = _url_host(url) if isinstance(url, str) else None
    if host is None:
        return SOURCE_TIER_UNCLASSIFIED
    if _host_within_domain(host, company_domain):
        return SOURCE_TIER_OFFICIAL
    if any(_host_within_domain(host, alias) for alias in (official_hosts or set())):
        return SOURCE_TIER_OFFICIAL
    if any(host == name or host.endswith(f".{name}") for name in _FIRST_PARTY_SOURCE_HOSTS):
        return SOURCE_TIER_FIRST_PARTY
    if any(host == name or host.endswith(f".{name}") for name in _ESTABLISHED_SOURCE_HOSTS):
        segments = {s.lower() for s in httpx.URL(url).path.split("/") if s}
        return SOURCE_TIER_UNCLASSIFIED if segments & _NOT_REPORTING_SEGMENTS else SOURCE_TIER_ESTABLISHED
    return SOURCE_TIER_UNCLASSIFIED


def _evidence_key(
    field: str,
    criterion: str,
    claim: Any,
    source_url: Any,
    excerpt: Any,
) -> str:
    """Stable identity for one evidence claim.

    One definition keeps synthesis and validation agreeing on what counts as
    the same evidence, so a value's own provenance item is added when the model
    cited a different source for the same field, and never duplicated.
    """
    key_material = json.dumps(
        [field, criterion, claim, source_url, excerpt], sort_keys=True,
    )
    return hashlib.sha256(key_material.encode("utf-8")).hexdigest()


def _evidence_identity(item: dict[str, Any]) -> tuple:
    """What makes two evidence items the same assertion.

    Two grounding chunks can resolve to the same article, so the stored page --
    not the cited redirect -- identifies the source here.
    """
    return (
        item.get("field"),
        json.dumps(item.get("claim"), sort_keys=True),
        item.get("source_url"),
        item.get("excerpt"),
    )


def _claim_is_call_to_action(text: str) -> bool:
    """A promo line is not a description of the company.

    Live responses offered "Check out posthog.com/careers if you want to be part
    of this journey" as hiring-fit evidence; such copy invites the reader to do
    something instead of asserting a fact.
    """
    normalized = " ".join(str(text or "").lower().split())
    if not normalized or len(normalized.split()) > 18:
        return False
    starters = (
        "check out", "visit ", "learn more", "read more", "find out", "sign up",
        "apply now", "apply today", "join us", "join our", "contact us",
        "get started", "get in touch", "book a demo", "request a demo",
        "subscribe", "follow us", "see how", "discover how", "explore our",
    )
    return normalized.startswith(starters)


def _tier_capped_confidence(confidence: Any, tier: int) -> str:
    """Keep the model's confidence when it is already at or below the tier cap."""
    stated = str(confidence or "medium").strip().lower()
    if stated not in _CONFIDENCE_ORDER:
        stated = "medium"
    cap = _SOURCE_TIER_CONFIDENCE_CAP.get(tier, "low")
    if _CONFIDENCE_ORDER.index(stated) <= _CONFIDENCE_ORDER.index(cap):
        return stated
    return cap


def _grounding_candidate_chunks(
    source_url: Any,
    allowed_source_urls: set[str],
    resolved_source_urls: dict[str, str],
) -> list[str]:
    """Grounding chunks that may back a cited URL.

    Exact chunk URL first, then the real URL it resolves to. If the model cites
    a page on the same site as a resolved chunk (a deep link rather than the
    chunk's landing page), those chunks are candidates too -- but the claim
    still has to appear in one of their support segments, so the fact remains
    tied to the chunk Google actually used.
    """
    canonical = _normalize_grounding_url(source_url)
    if canonical is None:
        return []
    if canonical in allowed_source_urls:
        return [canonical]
    exact = resolved_source_urls.get(canonical)
    if exact:
        return [exact]
    host = _url_host(canonical)
    if host is None:
        return []
    return [
        chunk for final, chunk in resolved_source_urls.items()
        if _url_host(final) == host
    ]


_HEADCOUNT_CLAIMS = frozenset({"employee_count", "employee_range"})
_PEOPLE_WORD = re.compile(r"employ|staff|headcount|people|person|team|workforce|workers|members|\bsize\b")
_MONEY_BEFORE = re.compile(r"(?:[$€£¥]|\busd)\s*$")
_NOT_PEOPLE_AFTER = re.compile(
    r"\+?\s*(?:%|percent\b|(?:million|billion|thousand|bn|mn|m|b)\b"
    r"|(?:customers|users|clients|companies|organi[sz]ations|stores|countries|dollars)\b)")


def _states_headcount(value: Any, text: str) -> bool:
    """True when the text gives this number as a number of people.

    "$300 million in ARR" contains 300 and says nothing about 300 employees.
    """
    haystack = _support_text(text)
    if not _PEOPLE_WORD.search(haystack):
        return False
    for number in re.findall(r"\d+", _support_text(str(value))):
        uses = list(re.finditer(rf"(?<![\d.]){number}(?!\d|\.\d)", haystack))
        if uses and all(_MONEY_BEFORE.search(haystack[:m.start()]) or _NOT_PEOPLE_AFTER.match(haystack, m.end())
                        for m in uses):
            return False
    return True


def _claim_matches_excerpt(claim: dict[str, Any], excerpt: str) -> bool:
    """Every value in `claim` must be stated by the same supporting text."""
    if claim and set(claim) <= _HEADCOUNT_CLAIMS and not all(
            _states_headcount(value, excerpt) for value in claim.values()):
        return False
    values: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for nested in value.values():
                collect(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                collect(nested)
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
            values.append(str(value).strip())

    collect(claim)

    def supported(value: str) -> bool:
        normalized = _normalized_source_text(value)
        alternatives = (
            _CLAIM_ALIASES.get(normalized)
            or _CLAIM_ALIAS_REVERSE_INDEX.get(normalized)
            or (value,)
        )
        if any(_text_supports_value(alternative, excerpt) for alternative in alternatives):
            return True
        # The same words spelled differently: "Co-CEO" for "Co-Chief Executive
        # Officer", a nickname inside a name, two offices in the other order.
        text = titles.canonical(titles.without_nicknames(excerpt))
        return all(_text_supports_value(part, text)
                   for part in titles.parts(titles.without_nicknames(value)))

    return bool(values) and all(supported(value) for value in values)


# Diagnostic-only truncation for _log_segment_mismatch: enough to see why a
# claim and an excerpt did not match, never a full response or source page.
_SEGMENT_LOG_MAX_CHARS = 240
_SEGMENT_LOG_MAX_SEGMENTS = 3


def _log_segment_mismatch(
    company: Company, *, field: str, claim: dict[str, Any],
    candidate_segments: list[str],
) -> None:
    """Diagnostic only: record a claim Google's grounding text did not state.

    Never changes the rejection itself (the caller has already decided it);
    this only explains it. Logs the claim and up to a few truncated candidate
    segments -- the ones tied to the model's own cited source -- not the full
    response or any secret.
    """
    log_event(
        "gemini_segment_mismatch", domain=company.domain, field=field,
        claim={
            key: str(value)[:_SEGMENT_LOG_MAX_CHARS]
            for key, value in claim.items()
        },
        candidate_segments=[
            str(segment)[:_SEGMENT_LOG_MAX_CHARS]
            for segment in candidate_segments[:_SEGMENT_LOG_MAX_SEGMENTS]
            if isinstance(segment, str)
        ],
        candidate_segment_count=len(candidate_segments),
    )


def _is_manually_approved(value: ProvenanceValue | None) -> bool:
    if value is None:
        return False
    source = re.sub(r"[^a-z0-9]+", "_", str(value.source).lower()).strip("_")
    return any(marker in source for marker in (
        "manual", "operator", "human_verified", "human_approved", "operator_approved",
    ))


def _field_criterion(field: str) -> str:
    """Criterion for a core field, a depth field, or a site-only field.

    The core mapping stays the source of truth for the fields it owns; the
    registry owns the rest, so a staged response can name a depth field in the
    same loop without indexing the core dict with a key it never had.
    """
    return (
        _FIELD_CRITERIA.get(field)
        or research_fields.DEPTH_CRITERIA.get(field)
        or f"company_{re.sub(r'[^a-z0-9]+', '_', field)}"
    )


def _mark_research_not_searched(company: Company, reason: str) -> None:
    now = _utc_now_iso()
    for field, criterion in _FIELD_CRITERIA.items():
        company.research_outcomes.setdefault(field, {
            "status": "not_searched", "criterion": criterion,
            "checked_at": now, "reason": reason,
        })


def enrichment_completeness(company: Company) -> dict[str, Any]:
    """Summarize terminal field outcomes without treating unavailable facts as successes.

    Verified research, values carried forward from an earlier run, discovery
    hints and genuinely unavailable facts are counted separately so a
    discovery label is never presented as a verified finding.
    """
    missing: dict[str, str] = {}
    blocking: dict[str, str] = {}
    review: dict[str, str] = {}
    review_nonblocking: dict[str, str] = {}
    verified: dict[str, str] = {}
    # Accepted on the model's word with a source URL, not tied to it by grounding.
    # Counted apart from ``verified`` everywhere it is reported.
    model_reported: dict[str, str] = {}
    carried: dict[str, str] = {}
    hints: dict[str, str] = {}
    response_missing_data = company.research_outcomes.get("_missing_response_fields") or {}
    if isinstance(response_missing_data, dict):
        response_missing = response_missing_data.get("missing") or []
    elif isinstance(response_missing_data, list):
        response_missing = response_missing_data
    else:
        response_missing = []
    if response_missing:
        reason = "Gemini omitted required response keys: " + ", ".join(response_missing)
        blocking["response_schema"] = reason
        missing["response_schema"] = reason
    for field in _FIELD_CRITERIA:
        outcome = company.research_outcomes.get(field)
        if not isinstance(outcome, dict):
            blocking[field] = "No research outcome was recorded"
            continue
        status = outcome.get("status")
        reason = outcome.get("reason")
        if status == "accepted_and_mapped":
            target = model_reported if outcome.get("verification") == MODEL_REPORTED_SOURCE else verified
            target[field] = outcome.get("criterion") or _FIELD_CRITERIA[field]
            continue
        if status == "carried_forward":
            carried[field] = reason or "Previously stored value retained; not re-verified in this run"
            continue
        if status == "discovery_hint_unverified":
            hint = outcome.get("discovery_hint")
            hints[field] = (
                f"Discovery hint retained but not verified: {hint}" if hint
                else "Discovery hint retained but not verified"
            )
            missing[field] = hints[field]
            continue
        if status == "searched_but_not_found":
            missing[field] = reason or "No reliable information was returned"
            continue
        if status == "found_but_rejected":
            reason = reason or "The returned claim could not be verified"
            missing[field] = reason
            if field in _NON_BLOCKING_REVIEW_FIELDS or (
                _rejection_code(reason) not in _HARD_REJECTION_CODES
            ):
                # Recorded, still a gap, but it must not demote the company:
                # the rest of the research is not in doubt because one
                # qualitative claim failed validation, or because a value could
                # not be tied to a source. Only a judgement that the value is
                # wrong (corrupted, wrong concept, conflicting, wrong host)
                # sends a company to review.
                review_nonblocking[field] = reason
            else:
                review[field] = reason
                blocking[field] = reason
            continue
        blocking[field] = reason or {
            "not_returned": "The provider omitted this required field",
            "found_but_rejected": "The returned claim failed validation",
            "not_searched": "The field was not searched",
        }.get(status, f"Research outcome is incomplete ({status or 'missing status'})")
        missing[field] = blocking[field]
    # Depth fields are reported separately: they deepen a row, and a missing
    # one must never demote a company whose core identity/financial facts are
    # verified. ``not_applicable`` is a finding, not a gap.
    depth_verified: dict[str, str] = {}
    depth_model_reported: dict[str, str] = {}
    depth_missing: dict[str, str] = {}
    depth_not_applicable: dict[str, str] = {}
    for depth_spec in research_fields.DEPTH_FIELD_SPECS:
        depth_outcome = company.research_outcomes.get(depth_spec.name)
        depth_outcome = depth_outcome if isinstance(depth_outcome, dict) else {}
        depth_status = depth_outcome.get("status")
        if depth_status == "accepted_and_mapped":
            if depth_outcome.get("verification") == MODEL_REPORTED_SOURCE:
                depth_model_reported[depth_spec.name] = depth_spec.criterion
            else:
                depth_verified[depth_spec.name] = depth_spec.criterion
        elif depth_status == research_fields.NOT_APPLICABLE:
            depth_not_applicable[depth_spec.name] = (
                depth_outcome.get("reason") or "not applicable"
            )
        else:
            depth_missing[depth_spec.name] = (
                depth_outcome.get("reason") or "not researched"
            )
    # "Verified" covers very different evidence. Say which fields rest on
    # authoritative or confirmed sources and which on weak ones.
    company_data = company.model_dump(mode="json")
    strength = {field: evidence_strength.accepted_field_strength(company_data, field)
                for field in (*verified, *model_reported, *carried)}
    strong = sorted(f for f, s in strength.items() if s in evidence_strength.SUPPORTED_CLASSES)
    parent = company.research_outcomes.get("parent_company")
    ownership_flag = None
    if isinstance(parent, dict) and parent.get("status") in ("accepted_and_mapped", "carried_forward"):
        parent_strength = strength.get("parent_company", "weak")
        verified_parent = parent_strength in evidence_strength.SUPPORTED_CLASSES
        ownership_flag = {
            "parent_company": evidence_strength.parent_values(company_data),
            "evidence_class": parent_strength,
            "verified": verified_parent,
            "review_reason": (
                "the company has a parent or acquirer; confirm it is still the right outreach target"
                if verified_parent else
                "a parent or acquirer is reported on weak evidence; check it before relying on it "
                "or contacting the company"),
        }
    accepted = bool(verified) or bool(carried) or bool(model_reported)
    if review:
        status = "needs_review"
    elif accepted and blocking:
        status = "partial"
    elif accepted and missing:
        status = "complete_with_gaps"
    elif accepted:
        status = "complete"
    elif blocking or missing:
        status = "research_incomplete"
    else:
        status = "complete"
    return {
        "status": status,
        "missing_fields": missing,
        "blocking_fields": blocking,
        "review_fields": review,
        # Completeness breakdown: newly verified vs carried forward vs
        # unverified discovery hints. ``missing_fields`` still lists every
        # field without a verified value, so a hint is a gap, never a success.
        "verified_fields": verified,
        "model_reported_fields": model_reported,
        "carried_fields": carried,
        "hint_fields": hints,
        "evidence_strength": strength,
        "strong_fields": strong,
        "weak_fields": sorted(set(strength) - set(strong)),
        "ownership_flag": ownership_flag,
        "counts": {
            "verified": len(verified),
            "model_reported": len(model_reported),
            "carried_forward": len(carried),
            "strong_evidence": len(strong),
            "weak_evidence": len(strength) - len(strong),
            "discovery_hints": len(hints),
            "searched_but_not_found": (
                len(missing) - len(hints) - len(review) - len(review_nonblocking)
            ),
            "found_but_rejected": len(review),
            "blocking": len(blocking),
            "found_but_rejected_nonblocking": len(review_nonblocking),
        },
        # Non-demoting rejections: shown to the reviewer, not counted as
        # reasons the company itself is unverified.
        "review_fields_nonblocking": review_nonblocking,
        "depth_fields": {
            "verified": depth_verified,
            "model_reported": depth_model_reported,
            "missing": depth_missing,
            "not_applicable": depth_not_applicable,
        },
        "depth_counts": {
            "verified": len(depth_verified),
            "model_reported": len(depth_model_reported),
            "missing": len(depth_missing),
            "not_applicable": len(depth_not_applicable),
        },
        "request_version": ENRICH_REQUEST_VERSION,
    }


def operational_stage_failures(outcomes: Any) -> dict[str, str]:
    """Stages that did not get an answer: the request failed or was never sent."""
    metrics = (outcomes or {}).get("_metrics") if isinstance(outcomes, dict) else None
    return {
        item["stage"]: item["reason"]
        for item in (metrics or {}).get("stage_metrics") or []
        if isinstance(item, dict) and item.get("stage") and item.get("reason") in _OPERATIONAL_ENRICHMENT_REASONS
    }


def is_field_level_enrichment_reason(reason: Any) -> bool:
    """True when a saved reason describes field evidence, not a provider outage."""
    return reason in _FIELD_LEVEL_ENRICHMENT_REASONS


def stored_enrichment_is_terminal(
    summary: Any, *, request_version: Optional[str] = None,
) -> bool:
    """Persisted research that should not be run again.

    Older runs stored useful partial research as ``failed`` with a field-level
    reason such as ``incomplete_result``. That is finished research. Quota,
    timeout, parse, and transport failures stay non-terminal.

    ``complete`` is always terminal: nothing better can come of another call.
    Every other terminal status describes a *result* of one request model, so
    when the caller passes the version it is running under, a summary written
    by that same model and still holding blocked/review fields is re-openable.
    A summary written under any other version stays terminal.
    Fields the provider searched for and reported absent (``missing_fields``)
    are a finished answer and never re-open it. A summary with no recorded
    version keeps its historical meaning, so old rows are not re-researched in
    bulk.
    """
    if not isinstance(summary, dict):
        return False
    status = summary.get("status")
    if status == "complete":
        return True
    if status in _TERMINAL_ENRICHMENT_STATUSES:
        if request_version is None:
            return True
        if summary.get("request_version") != request_version:
            return True
        # ``missing_fields`` alone never re-opens research: a field the provider
        # searched for and reported absent (``searched_but_not_found``) is a
        # finished answer for this request version. Only a deliberate refresh
        # (csg/re_research.py) researches it again. A new ENRICH_REQUEST_VERSION
        # does not: it would re-buy every stored company on the next discovery.
        return not any(
            summary.get(key) for key in ("blocking_fields", "review_fields")
        )
    return status == "failed" and is_field_level_enrichment_reason(summary.get("failure_reason"))


def present_stored_enrichment_summary(outcomes: Any) -> dict[str, Any]:
    """Copy stored outcomes so a field-level result is not labeled as a failure.

    The input is not mutated. Operational failures keep ``status=failed`` and
    their ``failure_reason``.
    """
    if not isinstance(outcomes, dict):
        return {}
    summary = outcomes.get("_summary")
    if not isinstance(summary, dict):
        return outcomes
    status = summary.get("status")
    reason = summary.get("failure_reason")
    if status == "research_incomplete":
        return outcomes
    if status in _TERMINAL_ENRICHMENT_STATUSES:
        if not is_field_level_enrichment_reason(reason) or "failure_reason" not in summary:
            return outcomes
        cleaned = {key: value for key, value in summary.items() if key != "failure_reason"}
        return {**outcomes, "_summary": cleaned}
    if status == "failed" and reason == "empty_response":
        field_rows = [name for name in _FIELD_CRITERIA if isinstance(outcomes.get(name), dict)]
        if field_rows:
            company = Company(
                domain="stored.example",
                research_outcomes={key: value for key, value in outcomes.items() if key != "_summary"},
            )
            return {**outcomes, "_summary": enrichment_completeness(company)}
        cleaned = {key: value for key, value in summary.items() if key != "failure_reason"}
        cleaned["status"] = "research_incomplete"
        return {**outcomes, "_summary": cleaned}
    if status != "failed" or not is_field_level_enrichment_reason(reason):
        return outcomes
    field_rows = [name for name in _FIELD_CRITERIA if isinstance(outcomes.get(name), dict)]
    if not field_rows:
        mapped = {
            "incomplete_result": "partial",
            "ungrounded_response": "research_incomplete",
            "complete_with_gaps": "complete_with_gaps",
            "partial": "partial",
            "needs_review": "needs_review",
        }[reason]
        cleaned = {key: value for key, value in summary.items() if key != "failure_reason"}
        cleaned["status"] = mapped
        return {**outcomes, "_summary": cleaned}
    company = Company(
        domain="stored.example",
        research_outcomes={key: value for key, value in outcomes.items() if key != "_summary"},
    )
    return {**outcomes, "_summary": enrichment_completeness(company)}


def _summary_reason_text(summary: dict[str, Any]) -> str:
    chunks: list[str] = []
    for key in ("missing_fields", "review_fields", "blocking_fields"):
        value = summary.get(key) or {}
        if isinstance(value, dict):
            chunks.extend(str(item) for item in value.values())
    return " ".join(chunks).lower()


def present_enrichment_summary_entry(summary: Any) -> dict[str, Any]:
    """Copy one run-summary entry into a user-facing research status.

    Field-validation text stays out of this copy. Operational failures keep
    ``status=failed`` and their reason code. The input is not mutated.
    """
    if not isinstance(summary, dict):
        return {}
    item = dict(summary)
    status = item.get("status")
    reason = item.get("failure_reason")
    if status == "failed" and reason in _OPERATIONAL_ENRICHMENT_REASONS:
        item["missing_fields"] = {}
        item["blocking_fields"] = {}
        item["review_fields"] = {}
        return item
    if status in _TERMINAL_ENRICHMENT_STATUSES or status == "research_incomplete":
        item.pop("failure_reason", None)
        item["missing_fields"] = {}
        item["blocking_fields"] = {}
        item["review_fields"] = {}
        return item
    text = _summary_reason_text(item)
    validation = any(marker in text for marker in _VALIDATION_REASON_MARKERS)
    no_usable = "has not returned usable" in text or reason in {
        "empty_response", "ungrounded_response", "research_incomplete",
    }
    if validation:
        presented = "needs_review"
    elif reason == "incomplete_result":
        presented = "partial"
    elif no_usable or status == "failed":
        presented = "research_incomplete"
    else:
        return item
    item["status"] = presented
    item.pop("failure_reason", None)
    item["missing_fields"] = {}
    item["blocking_fields"] = {}
    item["review_fields"] = {}
    return item


def present_discover_result(result: Any) -> dict[str, Any]:
    """Copy a stored discover result so validation outcomes are not failures.

    Historical job rows are left unchanged. Counts are derived again from the
    presented per-company summaries.
    """
    if not isinstance(result, dict):
        return {}
    presented = dict(result)
    summary = result.get("enrichment_summary")
    if isinstance(summary, dict):
        entries = {
            str(domain): present_enrichment_summary_entry(item)
            for domain, item in summary.items()
        }
        presented["enrichment_summary"] = entries
        values = list(entries.values())
        presented["enrich_partial"] = sum(item.get("status") == "partial" for item in values)
        presented["enrich_needs_review"] = sum(item.get("status") == "needs_review" for item in values)
        presented["enrich_complete_with_gaps"] = sum(
            item.get("status") == "complete_with_gaps" for item in values
        )
        presented["enrich_research_incomplete"] = sum(
            item.get("status") == "research_incomplete" for item in values
        )
    failures = result.get("enrich_failures")
    if isinstance(failures, dict):
        presented["enrich_failures"] = {
            str(reason): count
            for reason, count in failures.items()
            if count and reason in _OPERATIONAL_ENRICHMENT_REASONS
        }
        if not summary:
            # No per-company detail survives (older job rows): keep the
            # aggregate counts, but only under neutral statuses. Raw
            # validation reasons never reach the Dashboard summary.
            neutral: dict[str, int] = {}
            for reason, count in failures.items():
                if not count or reason in _OPERATIONAL_ENRICHMENT_REASONS:
                    continue
                field = _PRESENTED_FAILURE_COUNT_FIELD.get(
                    str(reason), "enrich_research_incomplete",
                )
                neutral[field] = neutral.get(field, 0) + int(count)
            for field, count in neutral.items():
                presented[field] = max(int(presented.get(field) or 0), count)
    return presented


def _is_gemini_transient_rate_limit(exc: Exception) -> bool:
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    status = status or getattr(response, "status_code", None)
    return status == 429 and not is_daily_quota_exhausted(exc)


_parse_number = headcount.parse_number
_employee_range_bounds = headcount.range_bounds


def _parse_revenue(text: str) -> Optional[str]:
    """Normalize revenue text like '$100M', '$1.2 billion', etc."""
    if not text or text.lower() in ("unknown", "n/a", "not available", "private", "not publicly available"):
        return None
    return text.strip()


# --- Financial semantics ------------------------------------------------------
# A figure only means what its label says. These kinds are the concepts the
# prompt tells the model to keep apart, so a valuation is never stored as
# funding and a funding round never as revenue.
_FINANCIAL_METRIC_PATTERNS = (
    ("valuation", re.compile(r"\b(?:valuation|valued at|post[- ]money|pre[- ]money|enterprise value)\b")),
    ("market_cap", re.compile(r"\bmarket cap(?:italization)?\b")),
    ("funding", re.compile(r"\b(?:raised|raising|funding round|series [a-e]\b|seed round|pre-seed|financing round|investment round|closed a)\b")),
    ("arr", re.compile(r"\b(?:arr|annual recurring revenue)\b")),
    ("revenue", re.compile(r"\b(?:revenue|revenues|net sales|sales|turnover|fiscal year|full[- ]year)\b")),
)
# Metric kinds that make a claim wrong for that field. Explicitly labelled ARR
# is handled separately: it may be stored as revenue only when the value itself
# carries the ARR label, so nothing is relabelled behind the reader's back.
_FINANCIAL_FIELD_CONFLICTS = {
    "revenue": frozenset({"valuation", "market_cap", "funding"}),
    "funding": frozenset({"valuation", "market_cap", "arr", "revenue"}),
    # Phase 4 money fields: each kind is its own concept, so a claim that
    # names another one is rejected instead of being relabelled.
    "total_funding": frozenset({"valuation", "market_cap", "arr", "revenue"}),
    "arr": frozenset({"revenue", "valuation", "market_cap", "funding"}),
    "valuation": frozenset({"revenue", "funding", "arr", "market_cap"}),
    "market_cap": frozenset({"revenue", "funding", "arr", "valuation"}),
}
_FINANCIAL_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _financial_metric_named_in(text: str) -> Optional[str]:
    """The metric kind a value names for itself ('$100M Series C', '$200M ARR')."""
    lowered = _support_text(text)
    for kind, pattern in _FINANCIAL_METRIC_PATTERNS:
        if pattern.search(lowered):
            return kind
    return None


# Between an amount and the label that follows it: "$4.15 billion valuation",
# "$200M in ARR", "$150 million Series D".
_AFTER_AMOUNT = re.compile(
    r"\+?[\s-]*(?:(?:billion|million|trillion|thousand|bn|mn|m|b|k)(?![a-z0-9])\+?)?[\s-]*"
    r"(?:(?:us dollars?|usd|dollars?)\s+)?(?:(?:in|of)\s+)?(?:annual\s+(?=revenue|sales|turnover))?"
)
# A label that introduces the amount: "valued at $4B", "ARR of $200M", "raised $50M".
# Checked in this order so "annual recurring revenue of" is ARR, not revenue.
_BEFORE_AMOUNT_TAIL = (
    r"\s*(?:(?:over|about|approximately|around|nearly|more than|just under|just over|"
    r"almost|roughly|some|an estimated|a total of|an?|the)\s+)*(?:us)?\s*\$?\s*$"
)
_LABEL_BEFORE_AMOUNT = tuple(
    (kind, re.compile(rf"\b(?:{words}){_BEFORE_AMOUNT_TAIL}"))
    for kind, words in (
        ("valuation", r"valuation of|valuation:|valued at"),
        ("market_cap", r"market cap(?:italization)? of|market cap(?:italization)?:"),
        ("arr", r"(?:annual recurring revenue|arr)(?: of| reached| is|:)"),
        ("revenue", r"(?:revenues?|net sales|sales|turnover)(?: of| reached| was| is|:)"),
        ("funding", r"raised|raising|raises|funding of|round of|investment of"),
    )
)


def _financial_metric_bound_to(haystack: str, start: int, end: int) -> Optional[str]:
    """The metric grammatically attached to the amount at ``haystack[start:end]``."""
    after = _AFTER_AMOUNT.match(haystack, end)
    position = after.end() if after else end
    for kind, pattern in _FINANCIAL_METRIC_PATTERNS:
        if pattern.match(haystack, position):
            return kind
    before = haystack[max(0, start - 60):start]
    for kind, pattern in _LABEL_BEFORE_AMOUNT:
        if pattern.search(before):
            return kind
    return None


def _financial_metric_in_context(value: str, context: str) -> Optional[str]:
    """The metric word a supporting sentence ties to this value's number.

    "raised $50M at a $4.85B valuation" labels $50M as funding and $4.85B as
    valuation, in the same sentence. A label attached to the amount (right after
    it, or introducing it) decides. Only when nothing is attached does the
    nearest metric word count.
    """
    if not context:
        return None
    haystack = _support_text(context)
    numbers = _FINANCIAL_NUMBER.findall(_support_text(value))
    for number in numbers:
        for match in re.finditer(rf"(?<![\d.]){re.escape(number)}(?![\d])", haystack):
            bound = _financial_metric_bound_to(haystack, match.start(), match.end())
            if bound:
                return bound
    markers: list[tuple[int, int, str]] = []
    for kind, pattern in _FINANCIAL_METRIC_PATTERNS:
        markers.extend((match.start(), match.end(), kind) for match in pattern.finditer(haystack))
    if not markers:
        return None
    best: Optional[tuple[float, str]] = None
    for number in numbers:
        pattern = rf"(?<![\d.]){re.escape(number)}(?![\d])"
        for match in re.finditer(pattern, haystack):
            for start, end, kind in markers:
                distance = 0.0 if start <= match.start() < end else min(
                    abs(match.start() - end), abs(start - match.end()),
                )
                if best is None or distance < best[0]:
                    best = (distance, kind)
    return best[1] if best else None


def _financial_value_is_valid(
    field: str, value: Any, context: str = "",
) -> tuple[bool, str]:
    """Reject a financial claim that states a different financial concept."""
    conflicting = _FINANCIAL_FIELD_CONFLICTS.get(field)
    if not conflicting or value in (None, ""):
        return True, ""
    text = str(value)
    if field in ("funding", "total_funding") and (problem := claim_quality.acquisition_not_funding(text)):
        return False, problem
    named = _financial_metric_named_in(text)
    kind = named or _financial_metric_in_context(text, context)
    if kind is None:
        return True, ""
    if kind == "arr" and field == "revenue" and named != "arr":
        # The sentence says ARR but the stored value would read as total
        # revenue. Rejecting keeps ARR from being presented as revenue, and an
        # explicitly labelled ARR value is still accepted (named == "arr").
        return False, "financial metric mismatch: the source states annual recurring revenue, not total revenue"
    if kind in conflicting:
        label = kind.replace("_", " ")
        return False, f"financial metric mismatch: the source states {label}, not {field}"
    return True, ""


# --- Leadership ---------------------------------------------------------------
# The prompt asks for one schema (name + title, with source and excerpt), but
# models drift between objects, alternative key names, and "Name - Title"
# strings. Everything downstream therefore reads one normalized shape, so a
# half-populated entry can never become an evidence claim of its own.
_LEADERSHIP_TITLE_HINT = re.compile(
    r"\b(?:ceo|cto|coo|cfo|cmo|cio|ciso|chro|cpo|vp|svp|evp|vice president|"
    r"president|founder|co-founder|owner|chair(?:man|woman|person)?|partner|"
    r"chief|head of|director|manager|lead|principal|general counsel)\b",
    re.IGNORECASE,
)
_PERSON_NAME = re.compile(r"^[^\W\d_][\w.'’-]*(?:\s+[^\W\d_][\w.'’-]*){1,3}$")
_LEADERSHIP_KEY_ALIASES = {
    "name": ("name", "full_name", "person", "executive"),
    "title": ("title", "role", "position", "job_title"),
}


def _leadership_string_parts(text: str) -> Optional[tuple[str, str]]:
    """Split 'Jane Doe - CEO' style strings, but only when a title is explicit."""
    parts = [
        part.strip() for part in re.split(r"\s+[–—]\s+|\s*[-|]\s*|\s*,\s*|\s*\(\s*", text.strip(), maxsplit=1)
        if part.strip()
    ]
    if len(parts) != 2:
        return None
    left, right = (part.rstrip(")").strip() for part in parts)
    left_title = bool(_LEADERSHIP_TITLE_HINT.search(left))
    right_title = bool(_LEADERSHIP_TITLE_HINT.search(right))
    if left_title == right_title:
        # Both or neither side names a role: the mapping is ambiguous, so it is
        # not used instead of guessing which token is the person.
        return None
    name, title = (right, left) if left_title else (left, right)
    if not _PERSON_NAME.match(name) or not title:
        return None
    return name, title


def _normalize_leadership_person(person: Any) -> Optional[dict[str, str]]:
    """One leadership item in the canonical shape, or None if it is incomplete."""
    if isinstance(person, str):
        parts = _leadership_string_parts(person)
        if parts is None:
            return None
        return {"name": parts[0], "title": parts[1]}
    if not isinstance(person, dict):
        return None
    name = ""
    title = ""
    for field, aliases in _LEADERSHIP_KEY_ALIASES.items():
        for alias in aliases:
            candidate = person.get(alias)
            if isinstance(candidate, str) and candidate.strip():
                if field == "name":
                    name = name or candidate.strip()
                else:
                    title = title or candidate.strip()
                break
    if not name and not title:
        return None
    if not name or not title:
        # A name without a title (or the reverse) cannot be attributed to a
        # person and is dropped rather than stored as a partial claim.
        return None
    if _text_is_malformed(name) or _text_is_malformed(title):
        # Corrupt names/titles are not a partial claim; they are unusable text.
        return None
    normalized = {"name": name, "title": title}
    for extra in ("source_url", "source_name", "excerpt"):
        value = person.get(extra)
        if isinstance(value, str) and value.strip():
            normalized[extra] = value.strip()
    return normalized


def _leadership_drop_reason(person: Any) -> str:
    """Diagnostic-only: why `_normalize_leadership_person` would drop this entry.

    Mirrors that function's own checks without changing them -- this never
    decides whether a person is kept, it only explains a drop already made.
    """
    if isinstance(person, str):
        return "unstructured text did not split into an explicit name and title"
    if not isinstance(person, dict):
        return "entry was not a string or an object"
    name = ""
    title = ""
    for field, aliases in _LEADERSHIP_KEY_ALIASES.items():
        for alias in aliases:
            candidate = person.get(alias)
            if isinstance(candidate, str) and candidate.strip():
                if field == "name":
                    name = name or candidate.strip()
                else:
                    title = title or candidate.strip()
                break
    if not name and not title:
        return "entry had neither a name nor a title"
    if not name:
        return "entry had a title but no name"
    if not title:
        return "entry had a name but no title"
    if _text_is_malformed(name) or _text_is_malformed(title):
        return "name or title contained malformed or replacement characters"
    return "dropped for an unrecognized reason"


def _normalize_leadership(
    raw: Any, *, dropped_sink: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Canonical leadership list: name + title only, deduplicated, order kept.

    ``dropped_sink``, when given, collects one diagnostic entry per incomplete
    person this call drops -- it never changes which people are kept.
    """
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    people: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for person in raw:
        normalized = _normalize_leadership_person(person)
        if normalized is None:
            if dropped_sink is not None:
                dropped_sink.append({
                    "reason": _leadership_drop_reason(person),
                    "raw_type": type(person).__name__,
                })
            continue
        key = (normalized["name"].casefold(), normalized["title"].casefold())
        if key in seen:
            continue
        seen.add(key)
        people.append(normalized)
    return people


# The core fields of the response skeleton, one entry per researched field, so a stage's prompt
# lists only the keys that stage owns. Taken whole when a call is not scoped.
_CORE_SCHEMA: dict[str, str] = {
    'official_website': (
        '    "official_website": "https://company.example or null",\n        "official_website_source_url": "URL supporting the official website or null",\n        "official_website_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'headquarters': (
        '    "headquarters": {"city": "...", "state": "...", "country": "..."} or null,\n        "headquarters_source_url": "URL supporting headquarters or null",\n        "headquarters_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'company_classification': (
        '    "company_type": "ownership/maturity only: Startup, SMB, System Integrator, Public Company, Private Company, or another explicit type | null",\n        "company_type_source_url": "URL supporting company_type or null",\n        "company_type_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'business_category': (
        '    "business_category": "what the company does: Cybersecurity, SaaS, AI/ML, IT Services, Healthcare Technology, or another category explicitly supported by the source | null",\n        "business_category_source_url": "URL supporting business_category or null",\n        "business_category_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'employee_range': (
        '  "employee_count": <number or null>,\n    "employee_count_source_url": "URL supporting employee_count or null",\n        "employee_count_excerpt": "exact supporting excerpt from that source or null",\n    "employee_range": "exact source wording or null",\n    "employee_range_source_url": "exact supporting URL or null",\n    "employee_range_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'revenue': (
        '  "revenue": "<string like \'$50M\' or \'$1.2B\' or null>",\n    "revenue_source_url": "URL supporting revenue or null",\n        "revenue_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'funding': (
        '  "funding": "<string like \'$100M Series C\' or null>",\n    "funding_source_url": "URL supporting funding or null",\n        "funding_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'industry': (
        '  "industry": "<one primary industry phrase, 1-3 words, e.g. \'Cybersecurity\' or \'Marketing Automation\', or null>",\n        "industry_source_url": "URL supporting industry or null",\n        "industry_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'description': (
        '  "description": "<1-2 sentence description of what the company does>",\n        "description_source_url": "URL supporting description or null",\n        "description_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'services': (
        '    "services": "short factual summary or null",\n    "services_source_url": "exact supporting URL or null",\n    "services_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'leadership': (
        '    "leadership": [{"name": "...", "title": "...", "source_url": "...", "excerpt": "..."}]'
    ),
    'hiring_service_fit': (
        '    "hiring_service_fit": "documented hiring or staffing/service-fit fact, or null",\n    "hiring_service_fit_source_url": "exact supporting URL or null",\n    "hiring_service_fit_excerpt": "exact supporting excerpt from that source or null"'
    ),
    'research_evidence': (
        '    "research_evidence": [\n        {"field": "leadership|services|hiring_service_fit|employee_range|industry|description|business_category", "criterion": "company_leadership|company_services|company_hiring_fit|automatic_company_size|company_industry|company_description|automatic_business_category", "claim": {}, "source_name": "source title", "source_url": "exact URL", "excerpt": "exact supporting excerpt", "confidence": "high|medium|low", "evidence_type": "direct|inferred"}\n    ]'
    ),
    'classification_evidence': (
        '    "classification_evidence": [\n        {"category": "startup|smb|system_integrator", "supports": true, "fact": "short exact fact", "why": "why this supports or contradicts the category", "source_name": "source title", "source_url": "exact supporting URL", "excerpt": "exact supporting excerpt", "confidence": "high|medium|low", "evidence_type": "direct|inferred"}\n    ]'
    ),
}
_EVIDENCE_FIELDS_IN_SCHEMA = ("leadership", "services", "hiring_service_fit", "employee_range", "industry", "description", "business_category")


_PROMPT_TEMPLATE = """You are a business research analyst. Research the company with domain "{domain}" (name: {name}) using grounded web search.

THIS REQUEST'S SCOPE
{stage_scope}
{known_facts}

STEP 1 - FINDINGS (prose, first)
Start your answer with a "FINDINGS" section written in plain prose, before any JSON. Write one short sentence per fact: one for each single-value field, and for a list a separate sentence for EACH item (each leader, product, customer, partner, news item, initiative or challenge), with the source URL that states that item. Each sentence must:
- be written so it can be copied verbatim (minus the trailing source URL) into the matching JSON value, including names, places, numbers, dates and category labels (for example, if the JSON says "Austin, TX", write "Austin, TX" in the sentence, not "Austin, Texas");
- end with the source URL in parentheses;
- exist only when a search result supports it. When nothing supports a field, write "No verified information found for <field>." instead of guessing.

Example shape (not real data):
FINDINGS
Industry: Acme operates in the cybersecurity industry, selling cloud security software (https://acme.com/about).
Business category: Acme is a cybersecurity company (https://acme.com/about).
Headquarters: Acme is headquartered in Austin, TX, United States (https://acme.com/contact).
Employee count: Acme has approximately 500 employees (https://acme.com/about).
Revenue: Acme reports annual revenue of $50M (https://acme.com/investors).
Funding: Acme raised a $10M Series A round (https://acme.com/news).
Official website: Acme's official website is https://acme.com (https://acme.com).
Company type: Acme is a privately held company (https://acme.com/about).
Services: Acme provides software implementation services (https://acme.com/services).
Leadership: A. Example is the CEO of Acme (https://acme.com/team).
Leadership: B. Sample is the Chief Technology Officer of Acme (https://acme.com/team).
Recent news: Opened Denver office (March 2026) (https://acme.com/news/denver).
Recent news: Launched Acme Insights (January 2026) (https://acme.com/news/insights).
Hiring and service fit: Acme lists engineering roles on its careers page (https://acme.com/careers).
Description: Acme provides workflow software for operations teams (https://acme.com/about).

STEP 2 - JSON (last)
After the findings, return one JSON object with exactly these fields (include ONLY the keys in THIS REQUEST'S SCOPE and omit every other key entirely, instead of returning it as null):
{{
{core_schema}{depth_schema}
}}

Important rules:
- Write the FINDINGS prose first. The JSON object comes last, after the findings. Never answer with JSON alone.
- Copy each findings sentence, without its trailing source URL, into the matching JSON value. This applies in particular to description, services, hiring_service_fit and industry: use exactly the findings wording, do not paraphrase or lengthen it in the JSON.
- For every non-null field, its *_excerpt must contain the same wording as the JSON value; for official_website the excerpt must include the URL itself.
- Use null for any field you cannot determine with reasonable confidence. Never guess, and never fill a field from general knowledge about the company name.
- Source URLs must be exact URLs from the provided search results, including any Google redirect URLs exactly as they appear; use null when no result supports a field. Never rewrite, shorten, or canonicalize a redirect URL.
- Source quality priority: (1) official company website and leadership/team pages, (2) official press releases, investor relations, regulatory filings, and company announcements, (3) reputable third-party business/industry sources, (4) other sources only when sufficiently corroborated. Prefer the highest-priority source that genuinely supports the claim.
- Every research_evidence item must quote a concise supporting excerpt and use a URL present in grounding results. Do not create evidence for unsupported fields.
- Every non-null fact must include its matching source URL and exact supporting excerpt. The excerpt must be copied verbatim from the supplied source content; do not paraphrase it.
- Keep every excerpt to at most 25 words: the sentence or phrase that states the fact, never a paragraph or a block of page text.
- If your initial search for a field returns no results, try at least one alternate query -- a different phrasing, the company's legal or trading name, or a parent/subsidiary entity -- before concluding the information is unavailable. Write "No verified information found for <field>." only after the alternate search also fails.
{field_rules}
"""


_FIELD_RULES: dict[str, str] = {
    "revenue": (
        "- For revenue, if the company is private and revenue is not public, return null."
    ),
    "employee_range": (
        "- Employee count should be the approximate current number."
    ),
    "company_classification": (
        "- company_type is ownership/maturity only (Startup, SMB, System Integrator, Public Company, Private Company). Do not use it to describe what the company does.\n"
        "- Do not call a company a startup merely because it raised funding, and do not classify it from estimated employee count alone. Use explicit company identity language from a reliable source when available.\n"
        "- company_type is ownership/maturity only. business_category is what the company does. Never merge these concepts and never use one as evidence for the other.\n"
        "- Run targeted research for each category: founding date/funding stage and explicit startup language for startup; reliable employee-count/company-size facts for SMB; and explicit evidence that the company provides systems integration, technology implementation, IT consulting, or integration services to clients for system integrator.\n"
        "- Return classification_evidence only when the extracted fact supports or reasonably contradicts that category. Never use a generic company URL as evidence and never infer SMB from an unsupported estimate."
    ),
    "business_category": (
        "- business_category is what the company actually does (Cybersecurity, SaaS, AI/ML, IT Services, Healthcare Technology, or another category the source explicitly supports). Use an explicit category word from the source, not a guess, and do not reuse company_type wording."
    ),
    "industry": (
        "- industry must be one short primary-industry phrase (1-3 words). Be specific rather than generic (\"Software / DevOps\" is acceptable, \"Technology\" alone is not)."
    ),
    "headquarters": (
        "- Identify headquarters from the company's official About/Contact page, LinkedIn, Crunchbase, or another reputable company profile. Never infer headquarters from job-posting locations."
    ),
    "leadership": (
        "- Leadership must use one consistent schema: each item is an object with exactly name and title (plus source_url and excerpt). Every leadership item needs both a name and a title; omit items missing either.\n"
        "- Look specifically for the people who buy or approve technology staffing: CEO, CTO, CIO, CISO, CHRO or Chief People Officer, VP or Head of Engineering, and Head of Talent Acquisition or Recruiting. Also name the CFO, COO, Chief Product Officer and Chief Revenue Officer when a source does. Read the company's leadership, team or about page first, then search each role still missing by company name and role. Include a role only when a source names the person in that role now; omit it otherwise.\n"
        "- For leadership, include only names and titles explicitly present in a source. Do not claim a person is a validated decision-maker; that requires the existing contact validation flow."
    ),
    "parent_company": (
        "- Check for ownership changes: search the company name with \"acquired by\", \"parent company\" and \"formerly known as\". Report a parent or former name only when a source states it."
    ),
    "technology_stack": (
        "- technology_stack means what the company builds on: use its engineering blog, documentation and job descriptions. Analytics tags, tag managers and website builders are not a technology stack."
    ),
    "hiring_trends": (
        "- For hiring trends, prefer the company's own careers and news pages and reliable reporting from the last 12 months, and keep the stated date."
    ),
    "customers": (
        "- customers: name only organisations a source states are this company's customers (a case study, customer story, press release or the customer's own announcement). Never list investors, partners, the company itself, or logos from a page that does not say they are customers. Names only, no descriptions."
    ),
    "products": (
        "- products: the names of the products or platform modules the company sells, as its own site or press releases name them. Names only."
    ),
    "partnerships": (
        "- partnerships: a partner counts only when a source states the relationship (partnership, alliance, integration, reseller, technology partner); write each as 'Partner (kind of relationship)'."
    ),
    "recent_news": (
        "- recent_news: only announcements dated within the last 12 months (product launches, funding, acquisitions, leadership changes, expansions, customer wins); write each as a short headline with its date, for example 'Opened Austin office (March 2026)'. Omit anything older or undated."
    ),
    "initiatives": (
        "- initiatives: only initiatives the company or its leaders state publicly, each naming its area (engineering, AI, security, modernization, expansion). Never infer an initiative from a job posting."
    ),
    "stated_challenges": (
        "- stated_challenges: only challenges the company itself states in its announcements, blog, filings or interviews (for example scaling, compliance, talent, integration). Never infer a pain point and never invent one."
    ),
    "services": (
        "- Keep company services separate from hiring/service-fit. Do not claim staffing openness or CSG service fit from a general services description."
    ),
    "hiring_service_fit": (
        "- Keep company services separate from hiring/service-fit. Do not claim staffing openness or CSG service fit from a general services description."
    ),
}
# Financial semantics rule applies to any financial-family field.
_FINANCIAL_RULE = (
    "- Financial semantics: revenue means total revenue for a stated period; ARR means annual recurring revenue; funding raised means capital raised in a round; valuation means company value. Never report valuation as funding, ARR as revenue, or estimated revenue as reported revenue. Preserve the source's original wording, reporting period, currency, and metric type. If the metric type is ambiguous, return null."
)
_FINANCIAL_FIELDS = frozenset({
    "revenue", "funding", "employee_range",
}) | frozenset(
    spec.name for spec in research_fields.DEPTH_FIELD_SPECS
    if spec.family == research_fields.FAMILY_FINANCIAL
)
# A call whose fields span more than one staged family (identity, financials,
# profile) is a cross-family call -- today that is only the gap-fill call,
# which can mix a demoting core field like "official_website" with a depth
# field like "founders" in the same request. Each field there must still be
# researched on its own evidence: being asked alongside unrelated fields is
# not license to infer one from another. A single-stage call never spans
# more than one family, so this rule is silent there, where it would be
# redundant with the stage's own narrow scope.
_CROSS_FAMILY_RULE = (
    "- This request spans multiple field families. Research and answer each"
    " field independently, from its own source evidence -- do not infer one"
    " field's value from another field's answer, and do not let one field's"
    " unavailability stop you from researching the rest."
)


_GROUNDING_UNAVAILABLE_REASON = (
    "provider grounding support was unavailable, so the claim could not be verified"
)


_FIELD_RESPONSE_KEYS: dict[str, tuple[str, ...]] = {
    "official_website": ("official_website",),
    "headquarters": ("headquarters",),
    "employee_range": ("employee_range", "employee_count"),
    "company_classification": ("company_type", "classification_evidence"),
    "business_category": ("business_category",),
    "leadership": ("leadership",),
    "services": ("services",),
    "hiring_service_fit": ("hiring_service_fit",),
    "revenue": ("revenue",),
    "funding": ("funding",),
    "industry": ("industry",),
    "description": ("description",),
}
# Depth fields are requested under their own name, so their value, source and
# excerpt survive the staged scope filter exactly like a core field's do.
for _depth_spec in research_fields.DEPTH_FIELD_SPECS:
    _FIELD_RESPONSE_KEYS.setdefault(_depth_spec.name, (_depth_spec.name,))

# Fields with no typed Company attribute: the accepted value lives in the
# field outcome, which is what reconciliation may rewrite (with evidence).
_SITE_ONLY_FIELDS = frozenset({
    "locations", "products", "customers", "linkedin_url", "github_url",
    "pricing_url",
}) | frozenset(research_fields.DEPTH_FIELD_NAMES)


def _scope_response_data(
    data: dict[str, Any], searched_fields: set[str],
) -> dict[str, Any]:
    """Keep only the response keys belonging to the fields this call owns.

    The prompt schema lists every field the research can produce, so a staged
    response may come back with out-of-scope fields anyway. Their writer blocks
    would store the value without an outcome for it -- leaving a later stage to
    report it as merely carried forward -- so out-of-scope claims are dropped
    before any of this response is applied.
    """
    allowed: set[str] = set()
    for field in searched_fields:
        for key in _FIELD_RESPONSE_KEYS.get(field, (field,)):
            allowed.update({key, f"{key}_source_url", f"{key}_excerpt"})
    scoped = {key: value for key, value in data.items() if key in allowed}
    evidence = data.get("research_evidence")
    if isinstance(evidence, list):
        scoped["research_evidence"] = [
            item for item in evidence
            if not isinstance(item, dict)
            or str(item.get("field") or "").strip() in searched_fields
        ]
    return scoped


def _apply_firmographics(
    company: Company, data: dict[str, Any], source: str, allowed_source_urls: set[str] | None = None,
    searched_fields: set[str] | None = None, source_content: dict[str, str] | None = None,
    strict_response: bool = False, grounding_supports: dict[str, list[str]] | None = None,
    grounding_redirects: dict[str, str] | None = None,
    grounding_available: bool | None = None,
    stage: str = "",
) -> None:
    """Apply supported facts and retain a field-level account of each result.

    ``searched_fields`` scopes the whole application, not just the outcome
    bookkeeping: a staged caller's response cannot store a field that stage was
    not responsible for.
    """
    if searched_fields is not None:
        data = _scope_response_data(data, set(searched_fields))
    now = _utc_now_iso()
    if grounding_available is None:
        # For Gemini, no provider support metadata means no claim can be verified from this response. The model's
        # own prose and excerpts are not evidence and must never stand in for the provider's association.
        grounding_available = (
            bool(grounding_supports) if source == "gemini_grounded_search" else True
        )
    allowed_source_urls = {
        canonical
        for url in (allowed_source_urls or set())
        if (canonical := _normalize_grounding_url(url)) is not None
    }
    source_content = source_content or {}
    # Resolved grounding redirects: real source URL -> the chunk that grounded
    # it. A model-cited real URL is accepted only through that chunk.
    redirect_map = {
        canonical: str(final).strip()
        for chunk, final in (grounding_redirects or {}).items()
        if (canonical := _normalize_grounding_url(chunk)) is not None
    }
    resolved_source_urls: dict[str, str] = {}
    for chunk, value in redirect_map.items():
        canonical_final = _normalize_grounding_url(value)
        if canonical_final is not None:
            resolved_source_urls[canonical_final] = chunk

    def stored_source(url: Any) -> Any:
        """Store the real page URL, never Google's opaque redirect."""
        if not isinstance(url, str):
            return url
        return redirect_map.get(_normalize_grounding_url(url) or "", url)

    def candidate_chunks(url: Any) -> list[str]:
        return _grounding_candidate_chunks(url, allowed_source_urls, resolved_source_urls)

    def is_provider_source(url: Any) -> bool:
        return bool(candidate_chunks(url))

    # Domains proven to belong to the company by a verified relationship (not
    # guessed from the name). Every resolved tier for this response consults it.
    official_aliases: set[str] = set()
    # Accepted value -> the provider segment that established it. Evidence for
    # the value is written from this, never from a model-paraphrased excerpt.
    accepted_support: dict[str, tuple[str, str]] = {}

    def tier_for(url: Any) -> int:
        # Tier the page a reviewer would open, not Google's opaque redirect:
        # an official site reached through a redirect would otherwise be
        # graded as an unclassified aggregator.
        return _source_quality_tier(stored_source(url), company.domain, official_aliases)

    def tiered_confidence(url: Any, stated: Any) -> str:
        """A weak source can never be presented as high confidence."""
        return _tier_capped_confidence(stated, tier_for(url))

    def grounded_supports_for(claim: dict[str, Any]) -> list[tuple[int, int, str, str]]:
        """Provider support segments that state the whole claim, best source first.

        Segments come from Google's grounding metadata, not from the model's
        prose or its excerpt fields, so a model paraphrase cannot manufacture
        its own support. Only clean (un-corrupted) segments qualify.
        """
        supported: list[tuple[int, int, str, str]] = []
        for order, (chunk, segments) in enumerate((grounding_supports or {}).items()):
            for segment in segments:
                if not isinstance(segment, str) or _text_is_malformed(segment):
                    continue
                if _claim_matches_excerpt(claim, segment):
                    supported.append((tier_for(chunk), order, chunk, segment))
        supported.sort(key=lambda item: (item[0], item[1]))
        return supported

    def best_grounded_support(claim: dict[str, Any]) -> Optional[tuple[int, int, str, str]]:
        supports = grounded_supports_for(claim)
        return supports[0] if supports else None

    def itemwise_support(
        field: str, items: list[Any], url: Any,
    ) -> Optional[tuple[int, int, str, str]]:
        """Support for a list whose items sit in different provider segments.

        Every item must be stated, on its own, by a segment of the source this
        field cites. One unstated item means no support for the list.
        """
        chunks = candidate_chunks(url)
        used: list[str] = []
        first_chunk = ""
        for entry in items:
            found = next((
                (chunk, segment)
                for chunk in chunks
                for segment in (grounding_supports or {}).get(chunk, [])
                if isinstance(segment, str) and not _text_is_malformed(segment)
                and _claim_matches_excerpt({field: entry}, segment)
            ), None)
            if found is None:
                return None
            first_chunk = first_chunk or found[0]
            if found[1] not in used:
                used.append(found[1])
        if not first_chunk:
            return None
        return (tier_for(first_chunk), 0, first_chunk, " ... ".join(used))

    def grounding_supports_claim(url: Any, claim: dict[str, Any]) -> bool:
        for chunk in candidate_chunks(url):
            segments = (grounding_supports or {}).get(chunk, [])
            if any(_claim_matches_excerpt(claim, segment) for segment in segments):
                return True
        return False

    def verified_official_alias_hosts() -> set[str]:
        """Domains the company demonstrably owns, proven by a grounded disclosure.

        The response may name an official site on a different domain (a global
        brand, a post-rebrand domain). It is accepted only when the cited page
        is the company's own domain or a first-party disclosure (press wire,
        regulator) and the provider support segment for that page states the
        alias URL. A directory, the alias page itself, or the model's excerpt
        cannot establish the relationship.
        """
        website = data.get("official_website")
        if not isinstance(website, str) or not website.strip():
            return set()
        try:
            parsed = httpx.URL(website)
        except Exception:
            return set()
        if parsed.scheme not in {"http", "https"}:
            return set()
        alias_host = (parsed.host or "").lower().removeprefix("www.")
        if not alias_host or _host_within_domain(alias_host, company.domain):
            return set()
        disclosure = data.get("official_website_source_url")
        if not isinstance(disclosure, str) or not is_provider_source(disclosure):
            return set()
        disclosure_page = stored_source(disclosure)
        if _source_quality_tier(disclosure_page, company.domain) > SOURCE_TIER_FIRST_PARTY:
            return set()
        if not grounding_supports_claim(disclosure, {"official_website": website}):
            return set()
        return {alias_host}

    official_aliases.update(verified_official_alias_hosts())
    # A rebrand proven by the company's own redirect (aliases.resolve_identity).
    official_aliases.update(stored_aliases(company))
    searched_fields = set(_FIELD_CRITERIA) if searched_fields is None else searched_fields
    initial_employee_count = company.employee_count

    def _seed_outcome(field: str, criterion: str) -> dict[str, Any]:
        """Start from this field's existing outcome, not a blank default.

        A staged caller applies one field family per response and this function
        writes back an outcome for every field. Seeding all of them with
        ``not_searched`` erased the results an earlier stage had already
        recorded for the fields this response did not cover.
        """
        existing = company.research_outcomes.get(field)
        if isinstance(existing, dict) and existing.get("status") != "not_searched":
            return existing
        return {"status": "not_searched", "criterion": criterion, "checked_at": now}

    outcomes = {
        field: _seed_outcome(field, criterion)
        for field, criterion in _FIELD_CRITERIA.items()
    }
    # A field can be (a) newly verified in this response, (b) carried forward
    # from a value we already stored, or (c) a discovery hint we have never
    # verified. Only (a) is new research; (b) and (c) must never be presented
    # as if this run proved them.
    accepted_fields: set[str] = set()
    carried_fields: set[str] = set()
    hint_fields: set[str] = set()
    hint_values: dict[str, str] = {}
    rejection_reasons: dict[str, str] = {}
    # Caveats about an accepted value. Item-level failures are not notes: the
    # field they belong to was dropped, not the accepted value.
    outcome_notes: dict[str, str] = {}

    for outcome_field, company_field in (
        ("official_website", "website"),
        ("headquarters", "headquarters"),
        ("company_classification", "company_type"),
        ("business_category", "business_category"),
        ("employee_range", "employee_count"),
        ("revenue", "revenue"),
        ("funding", "funding"),
    ):
        prior = getattr(company, company_field)
        if prior is not None and _normalize_grounding_url(getattr(prior, "url", None)):
            carried_fields.add(outcome_field)
    for item in company.research_evidence:
        if isinstance(item, dict) and item.get("field") in _FIELD_CRITERIA:
            carried_fields.add(str(item["field"]))
    if company.industry:
        if "industry" not in carried_fields:
            # Discovery writes a bare industry string with no provenance. Keep
            # it, but label it as an unverified hint until grounded research
            # confirms it.
            hint_fields.add("industry")
            hint_values["industry"] = company.industry
    if company.description:
        carried_fields.add("description")

    def fact_source_url(field: str) -> str | None:
        candidate = data.get(f"{field}_source_url")
        if field == "employee_count" and candidate is None:
            candidate = data.get("employee_range_source_url")
        if not isinstance(candidate, str):
            return None
        canonical_candidate = _normalize_grounding_url(candidate)
        if canonical_candidate is None or not is_provider_source(candidate):
            return None
        try:
            parsed_url = httpx.URL(candidate)
            return candidate if parsed_url.scheme in {"http", "https"} and parsed_url.host else None
        except Exception:
            return None

    def fact_claim(field: str) -> dict[str, Any]:
        claim = data.get(field)
        if field == "employee_count" and claim is None:
            claim = data.get("employee_range")
        return {field: claim}

    def fact_source_is_valid(field: str, source_url: str) -> bool:
        if source != "gemini_grounded_search":
            return True
        claim = fact_claim(field)
        return grounding_available and best_grounded_support(claim) is not None

    def fact_source_rejection_reason(field: str, source_url: str) -> str:
        claim = fact_claim(field)
        if not grounding_available:
            return _GROUNDING_UNAVAILABLE_REASON
        if not is_provider_source(source_url):
            return "cited URL is not among the grounded sources for this response"
        if best_grounded_support(claim) is None:
            return "provider grounding text does not state the claim"
        return "supporting evidence failed validation"

    def support_text_for(url: Any) -> str:
        parts: list[str] = []
        for chunk in candidate_chunks(url):
            parts.extend((grounding_supports or {}).get(chunk, []))
        return " ".join(parts)

    def financial_context(field: str) -> str:
        """Excerpt plus the best provider support sentence for the claim."""
        support = best_grounded_support(fact_claim(field))
        return " ".join(filter(None, (
            str(data.get(f"{field}_excerpt") or ""),
            support[3] if support else "",
            support_text_for(fact_source_url(field)),
        )))

    def save_fact(field: str, value: Any, source_field: str, outcome_field: str, *, method: str = "reported",
                  confidence: str = "high") -> bool:
        source_url = fact_source_url(source_field)
        if value is None:
            return False
        if _has_malformed_text(value):
            # Never store corrupted text as a verified fact (for example a
            # replacement-character city name such as "S\ufffdo Paulo").
            rejection_reasons[outcome_field] = (
                "value contains malformed or replacement characters"
            )
            return False
        if source == "gemini_grounded_search" and not grounding_available:
            rejection_reasons[outcome_field] = _GROUNDING_UNAVAILABLE_REASON
            return False
        if problem := claim_quality.offering_problem(
                outcome_field, str(value), str(data.get(f"{source_field}_source_url") or "")):
            rejection_reasons[outcome_field] = problem
            return False
        if field in _FINANCIAL_FIELD_CONFLICTS:
            # Revenue and funding must not be stored from a claim that names a
            # different financial concept (valuation, market cap, the other
            # metric), however well the source is grounded.
            valid, mismatch = _financial_value_is_valid(
                field, value, financial_context(source_field),
            )
            if not valid:
                rejection_reasons[outcome_field] = mismatch
                return False
        if not source_url:
            candidate = data.get(f"{source_field}_source_url")
            candidate_canonical = _normalize_grounding_url(candidate)
            if candidate_canonical is not None and candidate_canonical in allowed_source_urls:
                try:
                    parsed_url = httpx.URL(candidate)
                    valid_url = parsed_url.scheme in {"http", "https"} and bool(parsed_url.host)
                except Exception:
                    valid_url = False
                if not valid_url:
                    rejection_reasons[outcome_field] = "supporting URL is not a valid HTTP(S) URL"
                    return False
            rejection_reasons[outcome_field] = "supporting URL missing or not present in provider results"
            return False
        if not fact_source_is_valid(source_field, source_url):
            rejection_reasons[outcome_field] = fact_source_rejection_reason(source_field, source_url)
            return False
        # Store the source that actually states the claim. When more than one
        # grounded source does, the best tier wins instead of whatever page
        # the model happened to cite (official page over an aggregator).
        support = (
            best_grounded_support(fact_claim(source_field))
            if source == "gemini_grounded_search" else None
        )
        stored_url = support[2] if support else source_url
        existing = getattr(company, field)
        if existing is not None:
            # A stored value must not shadow better evidence forever. When
            # this claim is backed by a strictly stronger source tier than
            # the stored value, it supersedes it; equal or weaker tiers keep
            # the stored value (the carry-forward case). The replaced value
            # is retained as ``superseded:<field>`` evidence so a reviewer
            # can see what changed and why.
            existing_url = getattr(existing, "url", None)
            existing_tier = (
                tier_for(existing_url)
                if isinstance(existing_url, str) and existing_url
                else SOURCE_TIER_UNCLASSIFIED
            )
            new_tier = tier_for(stored_url)
            same_value = json.dumps(
                getattr(existing, "value", None), sort_keys=True, default=str,
            ) == json.dumps(value, sort_keys=True, default=str)
            # Only a stored value that carries a checkable URL is research;
            # an operator-entered value with no source must never be replaced
            # by a provider claim, however well grounded.
            if (
                same_value
                or not (isinstance(existing_url, str) and existing_url)
                or new_tier >= existing_tier
            ):
                carried_fields.add(outcome_field)
                return True
            superseded_claim = {field: getattr(existing, "value", None)}
            company.research_evidence.append({
                "evidence_key": _evidence_key(
                    f"superseded:{outcome_field}", "superseded",
                    superseded_claim, existing_url, "",
                ),
                "field": f"superseded:{outcome_field}",
                "criterion": "superseded",
                "claim": superseded_claim,
                "source_name": str(existing_url or ""),
                "source_url": stored_source(existing_url),
                "excerpt": "",
                "evidence_type": "direct",
                "confidence": tiered_confidence(existing_url, "medium"),
                "source_tier": existing_tier,
                "superseded_by": stored_source(stored_url),
                "superseded_at": now,
                "informational": True,
            })
            outcome_notes[outcome_field] = (
                "replaced a previously stored value that came from a "
                "weaker source tier"
            )
        if support:
            accepted_support[outcome_field] = (support[2], support[3])
        setattr(company, field, ProvenanceValue(
            value=value, source=source, url=stored_source(stored_url),
            fetched_at=now, method=method,
            # Source quality caps the stored confidence too: an unclassified
            # aggregator must not leave a value labelled "high".
            confidence=tiered_confidence(stored_url, confidence),
        ))
        accepted_fields.add(outcome_field)
        return True

    official_website = data.get("official_website")
    if isinstance(official_website, str) and official_website.startswith(("http://", "https://")):
        try:
            host = (httpx.URL(official_website).host or "").lower().removeprefix("www.")
        except httpx.InvalidURL:
            host = ""   # a malformed address matches no domain, so it is rejected below
        domain = company.domain.lower().removeprefix("www.")
        if _host_within_domain(host, domain) or any(
            _host_within_domain(host, alias) for alias in official_aliases
        ):
            save_fact("website", official_website, "official_website", "official_website")
        else:
            rejection_reasons["official_website"] = "website host does not match the company domain"
    elif data.get("official_website"):
        rejection_reasons["official_website"] = "website is not an absolute HTTP(S) URL"

    headquarters = data.get("headquarters")
    if isinstance(headquarters, dict) and any(headquarters.get(key) for key in ("city", "state", "country")):
        save_fact("headquarters", {
            key: str(headquarters[key]).strip()
            for key in ("city", "state", "country") if headquarters.get(key)
        }, "headquarters", "headquarters")

    company_type = data.get("company_type")
    if isinstance(company_type, str) and company_type.strip():
        # Same ownership type, many wordings. Store the canonical value so
        # the ICP classifier and the dashboard see one vocabulary; an
        # unknown wording is slugged rather than dropped.
        canonical_type = normalize_company_type(company_type)
        if canonical_type is not None:
            saved = save_fact(
                "company_type", canonical_type,
                "company_type", "company_classification",
            )
            if saved and "company_classification" in accepted_fields:
                legacy_form = "_".join(company_type.strip().lower().split())
                if canonical_type != legacy_form:
                    outcome_notes["company_classification"] = (
                        f"normalized from source wording {company_type.strip()!r}"
                    )

    # --- Business category (what the company does, not its ownership type) ---
    business_category = data.get("business_category")
    if isinstance(business_category, str) and business_category.strip():
        save_fact(
            "business_category", business_category.strip(),
            "business_category", "business_category",
        )

    classification_evidence = data.get("classification_evidence")
    if isinstance(classification_evidence, list):
        validated: list[dict[str, Any]] = []
        support_values: dict[str, set[bool]] = {}
        for item in classification_evidence:
            if isinstance(item, dict) and isinstance(item.get("supports"), bool):
                category = str(item.get("category") or "").strip().lower()
                support_values.setdefault(category, set()).add(item["supports"])
        conflicting_categories = {
            category for category, values in support_values.items() if len(values) > 1
        }
        for item in classification_evidence:
            if not isinstance(item, dict):
                continue
            category = str(item.get("category") or "").strip().lower()
            if category in conflicting_categories:
                rejection_reasons["company_classification"] = "conflicting classification evidence supplied for the same category"
                continue
            source_url = item.get("source_url")
            fact = str(item.get("fact") or "").strip()
            why = str(item.get("why") or "").strip()
            if category not in {"startup", "smb", "system_integrator"}:
                continue
            if source == "gemini_grounded_search" and not grounding_available:
                rejection_reasons["company_classification"] = _GROUNDING_UNAVAILABLE_REASON
                continue
            if not isinstance(source_url, str) or not source_url.strip():
                rejection_reasons["company_classification"] = "classification evidence source URL is missing"
                continue
            if not fact or not why:
                rejection_reasons["company_classification"] = "classification evidence URL missing or not present in provider results"
                continue
            if _has_malformed_text(fact) or _has_malformed_text(why):
                rejection_reasons["company_classification"] = (
                    "classification evidence contains malformed or replacement characters"
                )
                continue
            try:
                parsed_url = httpx.URL(source_url)
                if parsed_url.scheme not in {"http", "https"} or not parsed_url.host:
                    raise ValueError("invalid source URL")
            except Exception:
                rejection_reasons["company_classification"] = "classification evidence URL is not a valid HTTP(S) URL"
                continue
            if not is_provider_source(source_url):
                rejection_reasons["company_classification"] = "classification evidence URL not present in provider results"
                continue
            excerpt = item.get("excerpt")
            evidence_source = source_url
            if source == "gemini_grounded_search":
                support = best_grounded_support({"fact": fact})
                if support is None:
                    rejection_reasons["company_classification"] = (
                        _GROUNDING_UNAVAILABLE_REASON if not grounding_available
                        else "provider grounding text does not state the classification claim"
                    )
                    continue
                evidence_source, excerpt = support[2], support[3]
            elif source != MODEL_REPORTED_SOURCE:
                if not _claim_matches_excerpt({"fact": fact}, str(excerpt or "")):
                    rejection_reasons["company_classification"] = "classification claim is not represented in its supporting excerpt"
                    continue
            if _text_is_malformed(str(excerpt or "")):
                rejection_reasons["company_classification"] = (
                    "classification evidence contains malformed or replacement characters"
                )
                continue
            if not isinstance(item.get("supports"), bool):
                continue
            evidence_type = str(item.get("evidence_type") or "").lower()
            if evidence_type not in {"direct", "inferred"}:
                continue
            confidence = str(item.get("confidence") or "medium").lower()
            if confidence not in {"high", "medium", "low"}:
                confidence = "medium"
            validated.append({
                "category": category, "supports": item["supports"], "fact": fact,
                "why": why, "source_name": str(item.get("source_name") or evidence_source),
                "source_url": stored_source(evidence_source), "excerpt": str(excerpt or ""),
                "confidence": (
                    "low" if source == MODEL_REPORTED_SOURCE
                    else tiered_confidence(evidence_source, confidence)
                ),
                "source_tier": tier_for(evidence_source),
                "evidence_type": evidence_type, "retrieved_at": now,
                **({"model_reported": True} if source == MODEL_REPORTED_SOURCE else {}),
            })
        existing_keys = {
            (item.get("category"), item.get("supports"), item.get("fact"), item.get("source_url"))
            for item in company.classification_evidence
        }
        for item in validated:
            key = (item["category"], item["supports"], item["fact"], item["source_url"])
            if key not in existing_keys:
                company.classification_evidence.append(item)
                existing_keys.add(key)
        if validated:
            accepted_fields.add("company_classification")
        elif isinstance(classification_evidence, list) and classification_evidence:
            rejection_reasons.setdefault(
                "company_classification", "classification evidence failed source or claim validation",
            )

    # --- Employee Count ---
    # Gemini may answer with a numeric employee_count, a worded employee_range
    # ("51-200 employees"), or both. Only employee_count was ever fed to
    # save_fact, so a response with employee_range alone (a shape the prompt
    # schema explicitly allows) left this field with no value-acceptance path
    # at all: the loop below would still see its research_evidence item, find
    # it was never in accepted_fields, and mislabel it "evidence failed
    # source, excerpt, or criterion validation" even when fully grounded. The
    # bounds parser already used for range-vs-count conflict detection gives a
    # number from either shape, so employee_range gets the same save_fact
    # path -- same grounding/source checks, just keyed to its own source_url
    # and excerpt instead of employee_count's.
    emp = data.get("employee_count")
    parsed_emp = _parse_number(str(emp)) if emp is not None else None
    if parsed_emp and parsed_emp > 0:
        save_fact("employee_count", parsed_emp, "employee_count", "employee_range",
                  method="estimated", confidence="medium")
    elif data.get("employee_range") is not None:
        range_bounds = _employee_range_bounds(data.get("employee_range"))
        if range_bounds is not None:
            lower, _upper = range_bounds
            # Company.employees requires a plain int (models.py), so the
            # conservative lower bound must be truncated here -- storing the
            # raw float would pass every grounding/source check below yet
            # still read back as None everywhere scoring and qualification
            # actually consume employee count.
            range_estimate = int(lower)
            if range_estimate > 0:
                save_fact("employee_count", range_estimate, "employee_range", "employee_range",
                          method="estimated", confidence="medium")

    # Keep the stated band beside the single number scoring reads: the stored
    # integer is the band's lower bound, not a counted headcount.
    stated_band = headcount.range_record(data.get("employee_range"))
    stored_size = company.employee_count
    if (stated_band and "employee_range" in accepted_fields and stored_size is not None
            and stored_size.value == stated_band["min"]):
        stored_size.range = stated_band

    # --- Revenue ---
    rev = _parse_revenue(data.get("revenue") or "")
    if rev:
        # One supersession rule for every fact: a stored value from a weaker
        # source must not shadow a better-backed claim, and an equal or
        # stronger one is carried forward (save_fact decides).
        save_fact(
            "revenue", rev, "revenue", "revenue", method="estimated",
            confidence="medium" if "$" in rev else "low",
        )

    # --- Funding ---
    funding = data.get("funding")
    if funding and str(funding).lower() not in ("null", "none", "n/a", "unknown"):
        save_fact("funding", str(funding), "funding", "funding", method="estimated")

    accepted_research: list[dict[str, Any]] = []
    research_evidence = list(data.get("research_evidence") or []) if isinstance(data.get("research_evidence"), list) else []
    field_sources = {
        "official_website": (data.get("official_website"), data.get("official_website_source_url")),
        "headquarters": (data.get("headquarters"), data.get("headquarters_source_url")),
        "company_classification": (data.get("company_type"), data.get("company_type_source_url")),
        "business_category": (data.get("business_category"), data.get("business_category_source_url")),
        "employee_range": (data.get("employee_range") or data.get("employee_count"),
                           data.get("employee_range_source_url") or data.get("employee_count_source_url")),
        "revenue": (data.get("revenue"), data.get("revenue_source_url")),
        "funding": (data.get("funding"), data.get("funding_source_url")),
        "services": (data.get("services"), data.get("services_source_url")),
        "hiring_service_fit": (data.get("hiring_service_fit"), data.get("hiring_service_fit_source_url")),
        "industry": (data.get("industry"), data.get("industry_source_url")),
        "description": (data.get("description"), data.get("description_source_url")),
    }
    def field_excerpt(field: str) -> Any:
        for key in (field, *_EVIDENCE_EXCERPT_ALIASES.get(field, ())):
            excerpt_value = data.get(f"{key}_excerpt")
            if excerpt_value not in (None, ""):
                return excerpt_value
        return ""

    def value_evidence_exists(field: str, claim: Any, source_url: Any, excerpt: Any) -> bool:
        key = _evidence_key(field, _FIELD_CRITERIA[field], claim, source_url, excerpt)
        return any(
            isinstance(item, dict) and item.get("evidence_key") == key
            for item in list(research_evidence) + list(company.research_evidence)
        )

    for field, (value, source_url) in field_sources.items():
        if value in (None, "", [], {}):
            continue
        supplied = [
            item for item in research_evidence
            if isinstance(item, dict) and item.get("field") == field
        ] if field in _EVIDENCE_ONLY_FIELDS else []
        if supplied and not (
            field == "hiring_service_fit"
            # The evidence list only reworded the value into fragments that say
            # nothing on their own; the full statement is judged by every rule.
            and claim_quality.hiring_fit_problem(str(value)) is None
            and all(
                claim_quality.hiring_fit_problem(
                    " ".join(str(v) for v in (item.get("claim") or {}).values())
                    if isinstance(item.get("claim"), dict) else ""
                )
                for item in supplied
            )
        ):
            # These fields are accepted claim-by-claim from research_evidence;
            # when the model supplied those claims, a bare top-level string is
            # not an additional verified claim.
            continue
        if not isinstance(source_url, str) or not source_url.strip():
            # Evidence without a citable source is not evidence; the field's
            # own outcome already records the missing-URL rejection.
            continue
        claim = {field: value}
        # Prefer the provider segment that actually established the value; the
        # model's *_excerpt is only a fallback for non-Gemini sources or for a
        # field this response did not accept.
        support = accepted_support.get(field)
        evidence_source, excerpt = support if support else (source_url, field_excerpt(field))
        # Dedupe by evidence identity, not by field: a model-supplied evidence
        # item for the same field may cite a different source and claim, and
        # the stored value still needs its own auditable provenance.
        if value_evidence_exists(field, claim, evidence_source, excerpt):
            continue
        research_evidence.append({
            "field": field, "criterion": _FIELD_CRITERIA[field],
            "claim": claim, "source_name": str(evidence_source or ""),
            "source_url": stored_source(evidence_source), "excerpt": excerpt,
            "evidence_type": "inferred", "confidence": tiered_confidence(evidence_source, "medium"),
            "source_tier": tier_for(evidence_source),
            **({"grounded_statement": True} if support else {}),
        })
    raw_leadership = data.get("leadership")
    _leadership_dropped: list[dict[str, Any]] = []
    leadership = _normalize_leadership(raw_leadership, dropped_sink=_leadership_dropped)
    if _leadership_dropped:
        # Diagnostic only: explains why fewer people came out than went in.
        # Never changes which people are kept (see _normalize_leadership).
        log_event(
            "leadership_entry_dropped", domain=company.domain,
            dropped_count=len(_leadership_dropped),
            reasons=[item["reason"] for item in _leadership_dropped],
        )
    if raw_leadership and not leadership and _has_malformed_text(raw_leadership):
        rejection_reasons["leadership"] = (
            "leadership contains malformed or replacement characters"
        )
    # One evidence item per person: the structured list carries each person's
    # own excerpt, which is the only text that can ground that person.
    for person in leadership:
        claim = {key: person[key] for key in ("name", "title") if person.get(key)}
        person_url = person.get("source_url")
        person_excerpt = str(person.get("excerpt") or "").strip()
        if any(
            isinstance(item, dict) and item.get("field") == "leadership"
            and item.get("claim") == claim
            and _normalize_grounding_url(item.get("source_url"))
            == _normalize_grounding_url(stored_source(person_url))
            and str(item.get("excerpt") or "").strip() == person_excerpt
            for item in research_evidence
        ):
            continue
        research_evidence.append({
            "field": "leadership", "criterion": _FIELD_CRITERIA["leadership"],
            "claim": claim, "source_name": str(person.get("source_name") or person.get("source_url") or ""),
            "source_url": stored_source(person_url),
            "excerpt": person_excerpt,
            "evidence_type": "direct",
            "confidence": tiered_confidence(person_url, "high"),
            "source_tier": tier_for(person_url),
        })
    claims_by_field: dict[str, set[str]] = {}
    # Which page each claim cites, to tell a rewording from a disagreement.
    claim_sources: dict[tuple[str, str], str] = {}

    def note_claim(field: str, claim: Any, url: Any) -> None:
        key = json.dumps(claim, sort_keys=True, default=str)
        claims_by_field.setdefault(field, set()).add(key)
        page = _normalize_grounding_url(stored_source(url))
        if page:
            claim_sources.setdefault((field, key), page)

    for field, (value, source_url) in field_sources.items():
        if field not in _EVIDENCE_CONFLICT_FIELDS:
            continue
        if value not in (None, "", [], {}):
            note_claim(field, {field: value}, source_url)
    for item in research_evidence:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field") or "").strip()
        claim = item.get("claim")
        if field in _EVIDENCE_CONFLICT_FIELDS and isinstance(claim, dict):
            note_claim(field, claim, item.get("source_url"))
    for person in leadership:
        claim = {key: person[key] for key in ("name", "title") if person.get(key)}
        if claim:
            claims_by_field.setdefault("leadership", set()).add(json.dumps(claim, sort_keys=True, default=str))
    conflicting_fields: set[str] = set()
    multi_value_fields = {"leadership", "services"}
    for field, claims in claims_by_field.items():
        if len(claims) < 2 or field in multi_value_fields:
            continue
        # A company can be hiring in two functions at once: separate statements
        # disagree only when one says it is hiring and another that it is not.
        if field == "hiring_service_fit" and not claim_quality.hiring_contradiction(claims):
            continue
        if field == "employee_range":
            bounds = [
                _employee_range_bounds(json.loads(claim))
                for claim in claims
            ]
            comparable = [item for item in bounds if item is not None]
            if any(
                left[1] < right[0] or right[1] < left[0]
                for index, left in enumerate(comparable)
                for right in comparable[index + 1:]
            ):
                conflicting_fields.add(field)
            continue
        if field in claim_quality.FREE_TEXT_FIELDS and claim_quality.all_same_statement(
            [(json.loads(claim), claim_sources.get((field, claim))) for claim in sorted(claims)],
            ignore=(company.name or "", company.domain.split(".")[0]),
        ):
            continue
        conflicting_fields.add(field)
    if "employee_range" in conflicting_fields:
        company.employee_count = initial_employee_count
    for field in conflicting_fields:
        rejection_reasons[field] = "conflicting claims supplied for the same field"

    # Every stored value must be locatable in the evidence that backs it. The
    # model can return both a range string and a count; whichever one is stored
    # gets its own item from the excerpt that actually supports it.
    for outcome_field, attribute in _PROVENANCE_OUTCOME_FIELDS.items():
        stored = getattr(company, attribute, None)
        if stored is None:
            continue
        stored_url = getattr(stored, "url", None)
        if not isinstance(stored_url, str) or not stored_url:
            continue
        claim = {outcome_field: stored.value}
        if outcome_field == "employee_range" and getattr(stored, "range", None) and any(
            isinstance(item, dict) and item.get("field") == outcome_field
            and _normalize_grounding_url(item.get("source_url")) == _normalize_grounding_url(stored_url)
            and isinstance(bounds := _employee_range_bounds(
                (item.get("claim") or {}).get(outcome_field)), tuple)
            and bounds[0] <= stored.value <= bounds[1]
            for item in research_evidence
        ):
            # The band is already the claim; the number is only its lower bound.
            continue
        if any(
            isinstance(item, dict) and item.get("field") == outcome_field
            and item.get("claim") == claim
            and _normalize_grounding_url(item.get("source_url"))
            == _normalize_grounding_url(stored_url)
            for item in research_evidence
        ):
            continue
        support = accepted_support.get(outcome_field)
        if support:
            evidence_source, excerpt = support
        else:
            excerpt = ""
            for excerpt_key in (outcome_field, *_EVIDENCE_EXCERPT_ALIASES.get(outcome_field, ())):
                candidate = data.get(f"{excerpt_key}_excerpt")
                if isinstance(candidate, str) and candidate.strip() and _claim_matches_excerpt(
                    claim, candidate,
                ):
                    excerpt = candidate.strip()
                    break
            if not excerpt:
                continue
            evidence_source = stored_url
        research_evidence.append({
            "field": outcome_field, "criterion": _FIELD_CRITERIA[outcome_field],
            "claim": claim, "source_name": stored_source(evidence_source),
            "source_url": stored_source(evidence_source),
            "excerpt": excerpt, "evidence_type": "inferred",
            "confidence": tiered_confidence(evidence_source, "medium"),
            "source_tier": tier_for(evidence_source),
            **({"grounded_statement": True} if support else {}),
        })

    # A count that no returned size band can contain is worth flagging to the
    # reviewer, but the value passed its own source check, so it is kept.
    if company.employee_count is not None and "employee_range" not in conflicting_fields:
        bands = [
            _employee_range_bounds(json.loads(claim))
            for claim in claims_by_field.get("employee_range", ())
        ]
        bands = [band for band in bands if band is not None]
        stored = company.employee_count
        stored_value = getattr(stored, "value", stored)
        if bands and isinstance(stored_value, (int, float)) and not any(
            low <= stored_value <= high for low, high in bands
        ):
            outcome_notes.setdefault(
                "employee_range",
                f"stored count {stored_value} is outside the size range the same response reported",
            )

    if isinstance(research_evidence, list):
        for item in research_evidence:
            if not isinstance(item, dict):
                continue
            field = str(item.get("field") or "").strip()
            criterion = _FIELD_CRITERIA.get(field)
            item_criterion = str(item.get("criterion") or "").strip()
            claim = item.get("claim")
            source_url = item.get("source_url")
            excerpt = str(item.get("excerpt") or "").strip()
            if field not in _EVIDENCE_FIELDS:
                continue
            if field in conflicting_fields:
                continue
            if (
                field not in _EVIDENCE_ONLY_FIELDS
                and field not in _DEFERRED_VALUE_EVIDENCE_FIELDS
                and field not in accepted_fields
            ):
                # The authoritative value check rejected (or carried) this
                # field, so no evidence item may outlive the value it claims.
                continue
            if item_criterion != criterion:
                rejection_reasons[field] = "evidence criterion does not match the field mapping"
                continue
            if source == "gemini_grounded_search" and not grounding_available:
                rejection_reasons[field] = _GROUNDING_UNAVAILABLE_REASON
                continue
            if not isinstance(source_url, str):
                rejection_reasons[field] = "source URL is missing"
                continue
            try:
                parsed_url = httpx.URL(source_url)
                if parsed_url.scheme not in {"http", "https"} or not parsed_url.host:
                    raise ValueError("invalid source URL")
            except Exception:
                rejection_reasons[field] = "source URL is not a valid HTTP(S) URL"
                continue
            if not is_provider_source(source_url):
                rejection_reasons[field] = "source URL not present in provider results"
                continue
            if not isinstance(claim, dict) or not claim:
                rejection_reasons[field] = "claim is missing"
                continue
            if _has_malformed_text(claim):
                rejection_reasons[field] = (
                    "claim contains malformed or replacement characters"
                )
                continue
            if field == "leadership" and isinstance(claim.get("leadership"), list):
                # One item bundling several people cannot be grounded in a
                # single person's excerpt; the structured list is validated
                # person by person instead of rejecting the whole team.
                continue
            if source == "gemini_grounded_search":
                support = best_grounded_support(claim)
                if support is None:
                    if grounding_available:
                        _log_segment_mismatch(
                            company, field=field, claim=claim,
                            candidate_segments=[
                                segment
                                for chunk in candidate_chunks(source_url)
                                for segment in (grounding_supports or {}).get(chunk, ())
                            ],
                        )
                    rejection_reasons[field] = (
                        _GROUNDING_UNAVAILABLE_REASON if not grounding_available
                        else "provider grounding text does not state the claim"
                    )
                    continue
                source_url, excerpt = support[2], support[3]
            elif source != MODEL_REPORTED_SOURCE:
                # A model-reported claim (csg/recovery.accept_model_reported) is kept
                # on the model's word with whatever excerpt it gave; every other
                # rule below still applies.
                if not excerpt:
                    rejection_reasons[field] = "claim or supporting excerpt is missing"
                    continue
                if not _claim_matches_excerpt(claim, excerpt):
                    rejection_reasons[field] = "claim is not represented in its supporting excerpt"
                    continue
            if _text_is_malformed(excerpt):
                rejection_reasons[field] = (
                    "supporting text contains malformed or replacement characters"
                )
                continue
            if any(_claim_is_call_to_action(str(value)) for value in claim.values()):
                rejection_reasons[field] = "claim is a call to action, not a description of the company"
                continue
            if problem := claim_quality.offering_problem(
                    field, " ".join(str(v) for v in claim.values()), stored_source(source_url)):
                rejection_reasons[field] = problem
                continue
            if field == "hiring_service_fit":
                problem = claim_quality.hiring_fit_problem(" ".join(str(v) for v in claim.values()))
                if problem:
                    rejection_reasons[field] = f"not a meaningful hiring fit: {problem}"
                    continue
            evidence_type = str(item.get("evidence_type") or "inferred").lower()
            if evidence_type not in {"direct", "inferred"}:
                evidence_type = "inferred"
            confidence = str(item.get("confidence") or "medium").lower()
            if confidence not in {"high", "medium", "low"}:
                confidence = "medium"
            evidence_key = _evidence_key(field, item_criterion, claim, source_url, excerpt)
            accepted_research.append({
                "evidence_key": evidence_key, "field": field, "criterion": criterion,
                "claim": claim, "source_name": str(item.get("source_name") or source_url),
                "source_url": stored_source(source_url), "excerpt": excerpt,
                "evidence_type": evidence_type,
                "confidence": tiered_confidence(source_url, confidence),
                "source_tier": tier_for(source_url), "retrieved_at": now,
                # The excerpt is the provider's grounding segment for this
                # source, not a quotation from the page.
                **({"grounded_statement": True} if source == "gemini_grounded_search" else {}),
            })
            if field in _EVIDENCE_ONLY_FIELDS:
                accepted_fields.add(field)
        for item in research_evidence:
            if isinstance(item, dict) and item.get("field") in _FIELD_CRITERIA:
                field = str(item["field"])
                if field not in accepted_fields:
                    rejection_reasons.setdefault(field, "evidence failed source, excerpt, or criterion validation")

    previous_evidence: dict[str, dict[str, Any]] = {}
    preserved_informational: list[dict[str, Any]] = []
    seen_identities: set[tuple] = set()
    for item in company.research_evidence:
        if isinstance(item, dict) and item.get("informational") and not item.get("evidence_key"):
            # Older profiler versions wrote informational careers/technology
            # evidence without a key. Keep it across a Gemini retry rather than
            # relying on a key the profiler can no longer re-create.
            preserved_informational.append(item)
            continue
        if not isinstance(item, dict) or not item.get("evidence_key"):
            continue
        identity = _evidence_identity(item)
        if identity in seen_identities:
            # Two grounding chunks for one page produced duplicate copies.
            continue
        seen_identities.add(identity)
        previous_evidence.setdefault(item["evidence_key"], item)
    for item in accepted_research:
        identity = _evidence_identity(item)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        previous_evidence.setdefault(item["evidence_key"], item)
    company.research_evidence = list(previous_evidence.values()) + preserved_informational
    for field in conflicting_fields:
        accepted_fields.discard(field)

    # --- Industry ---
    industry = data.get("industry")
    industry_url = fact_source_url("industry")
    if industry and source == "gemini_grounded_search" and not grounding_available:
        rejection_reasons["industry"] = _GROUNDING_UNAVAILABLE_REASON
    elif industry and _has_malformed_text(str(industry)):
        rejection_reasons["industry"] = "value contains malformed or replacement characters"
    elif industry and str(industry).lower() not in ("null", "none", "n/a") and not industry_url:
        rejection_reasons["industry"] = "supporting URL missing or not present in provider results"
    elif industry and industry_url and not fact_source_is_valid("industry", industry_url):
        rejection_reasons["industry"] = fact_source_rejection_reason("industry", industry_url)
    elif industry and industry_url:
        if "industry" in hint_fields:
            # Verified research replaces the unverified discovery hint; the
            # hint itself is preserved on the field outcome below.
            company.industry = str(industry)
            hint_fields.discard("industry")
            accepted_fields.add("industry")
        elif not company.industry:
            company.industry = str(industry)
            accepted_fields.add("industry")
        else:
            carried_fields.add("industry")

    # --- Description ---
    desc = data.get("description")
    description_url = fact_source_url("description")
    if desc and source == "gemini_grounded_search" and not grounding_available:
        rejection_reasons["description"] = _GROUNDING_UNAVAILABLE_REASON
    elif desc and _has_malformed_text(str(desc)):
        rejection_reasons["description"] = "value contains malformed or replacement characters"
    elif desc and str(desc).lower() not in ("null", "none") and not description_url:
        rejection_reasons["description"] = "supporting URL missing or not present in provider results"
    elif desc and description_url and not fact_source_is_valid("description", description_url):
        rejection_reasons["description"] = fact_source_rejection_reason("description", description_url)
    elif desc and description_url:
        if not company.description:
            company.description = str(desc)
            accepted_fields.add("description")
        else:
            carried_fields.add("description")

    # Keep the legacy display field populated from the researched HQ envelope.
    if company.headquarters:
        hq = company.headquarters.get("value") if isinstance(company.headquarters, dict) else company.headquarters.value
        if isinstance(hq, dict) and hq.get("state"):
            company.hq_state = str(hq["state"])

    # A validated top-level claim can coexist with a rejected model-supplied
    # evidence item for the same field (different excerpt or claim shape).
    # Every accepted field still needs a persisted source URL and excerpt, so
    # synthesise one from the claim that already passed validation.
    value_fields = {
        "official_website": data.get("official_website"),
        "headquarters": data.get("headquarters"),
        "employee_range": data.get("employee_range") or data.get("employee_count"),
        "company_classification": data.get("company_type") or data.get("classification_evidence"),
        "business_category": data.get("business_category"),
        "leadership": leadership,
        "services": data.get("services"),
        "hiring_service_fit": data.get("hiring_service_fit"),
        "revenue": data.get("revenue"),
        "funding": data.get("funding"),
        "industry": data.get("industry"),
        "description": data.get("description"),
    }
    if source == "gemini_grounded_search" and not grounding_available:
        for field, value in value_fields.items():
            if field in searched_fields and value not in (None, "", [], {}):
                rejection_reasons.setdefault(field, _GROUNDING_UNAVAILABLE_REASON)
    response_fields = {
        "official_website": "official_website",
        "headquarters": "headquarters",
        "employee_range": "employee_range",
        "company_classification": "company_type",
        "business_category": "business_category",
        "leadership": "leadership",
        "services": "services",
        "hiring_service_fit": "hiring_service_fit",
        "revenue": "revenue",
        "funding": "funding",
        "industry": "industry",
        "description": "description",
    }
    for field in _FIELD_CRITERIA:
        if field not in searched_fields:
            continue
        response_key = response_fields[field]
        if strict_response and response_key not in data and not (
            field == "employee_range" and "employee_count" in data
        ):
            outcomes[field] = {
                "status": "not_returned", "criterion": _FIELD_CRITERIA[field],
                "checked_at": _utc_now_iso(), "reason": "Gemini omitted required response field",
            }
            continue
        present = value_fields[field] not in (None, "", [], {})
        if field in accepted_fields:
            status = "accepted_and_mapped"
        elif field in carried_fields:
            status = "carried_forward"
        elif field in hint_fields:
            status = "discovery_hint_unverified"
        elif present or field in rejection_reasons:
            status = "found_but_rejected"
        else:
            status = "searched_but_not_found"
        outcome = {"status": status, "criterion": _FIELD_CRITERIA[field], "checked_at": now}
        if field in rejection_reasons and status == "carried_forward":
            # The stored value is still good; the note explains why this
            # response's claim for the same field was not used.
            outcome["note"] = rejection_reasons[field]
            if stage:
                record_rejection(stage, field, rejection_reasons[field])
        elif field in rejection_reasons and status != "accepted_and_mapped":
            outcome["reason"] = rejection_reasons[field]
            if stage:
                record_rejection(stage, field, rejection_reasons[field])
        elif status == "carried_forward":
            outcome["reason"] = (
                "previously stored value retained; no newly verified claim in this response"
            )
        elif status == "discovery_hint_unverified":
            outcome["reason"] = (
                "discovery hint retained; grounded research did not verify this field"
            )
        elif status == "searched_but_not_found":
            outcome["reason"] = {
                "employee_range": "Gemini returned no supported employee count or employee-range claim",
                "revenue": "Gemini returned no supported revenue claim",
            }.get(field, "Gemini explicitly returned no reliable information for this field")
        if field in outcome_notes:
            outcome["note"] = outcome_notes[field]
        if field in hint_values:
            outcome["discovery_hint"] = hint_values[field]
        evidence_ids = [
            item["evidence_key"] for item in company.research_evidence
            if isinstance(item, dict) and item.get("field") == field and item.get("evidence_key")
        ]
        if evidence_ids:
            outcome["evidence_keys"] = evidence_ids
        # Best (lowest) source tier backing this field: what a reviewer should
        # weigh when reading an accepted value.
        tiers = [
            item.get("source_tier") for item in company.research_evidence
            if isinstance(item, dict) and item.get("field") == field
            and isinstance(item.get("source_tier"), int)
        ]
        provenance_attribute = _PROVENANCE_OUTCOME_FIELDS.get(field)
        if provenance_attribute:
            stored = getattr(company, provenance_attribute, None)
            stored_url = getattr(stored, "url", None)
            if isinstance(stored_url, str) and stored_url:
                tiers.append(tier_for(stored_url))
        if tiers:
            outcome["source_tier"] = min(tiers)
        if "reason" in outcome:
            outcome["reason_code"] = _rejection_code(outcome["reason"])
        outcomes[field] = outcome
    company.research_outcomes.update(outcomes)
    size = company.employee_count
    size_outcome = company.research_outcomes.get("employee_range")
    if (size is not None and size.range and isinstance(size_outcome, dict)
            and size_outcome.get("status") == "accepted_and_mapped"):
        size_outcome["bounds"] = {"min": size.range["min"], "max": size.range["max"]}
    # Phase 4: every additional researched field rides along with the same
    # grounding machinery, so a depth claim can never be weaker than a core one.
    _apply_depth_fields(
        company, data, searched_fields=searched_fields, source=source,
        hooks={
            "now": now,
            "fact_source_url": fact_source_url,
            "fact_source_is_valid": fact_source_is_valid,
            "fact_source_rejection_reason": fact_source_rejection_reason,
            "best_grounded_support": best_grounded_support,
            "itemwise_support": itemwise_support,
            "stored_source": stored_source,
            "tier_for": tier_for,
            "tiered_confidence": tiered_confidence,
            "grounding_available": grounding_available,
            "financial_context": financial_context,
            "financial_valid": _financial_value_is_valid,
            "evidence_key": _evidence_key,
        },
    )


def _depth_reject(
    company: Company, spec: Any, reason: str, hooks: dict[str, Any],
) -> None:
    """Record a refused depth claim without touching the stored value."""
    record_rejection(spec.stage, spec.name, reason)
    company.research_outcomes[spec.name] = {
        "status": research_fields.REJECTED,
        "criterion": spec.criterion,
        "checked_at": hooks["now"],
        "reason": reason,
        "reason_code": _rejection_code(reason),
        "family": spec.family,
    }


_GROWTH_SIGNAL_INDICATOR_WORDS = (
    "growth", "growing", "grew", "expand", "expansion", "expanding", "expanded",
    "hiring", "hire", "hired", "hires", "headcount", "demand", "new market",
    "new markets", "new office", "new offices", "new headquarters", "series a",
    "series b", "series c", "series d", "series e", "raised", "funding round",
    "funding rounds", "scaled", "scaling", "accelerat", "surge", "boom",
    "launched", "opened",
)


# Growth stated as a change in something that measures the company ("grown its
# customer base from 7,500 to 14,000", "headcount rose 20%"), or as buying
# another business. "Increases visibility" says nothing about the company.
_MEASURE = (r"(?:employees?|headcount|staff|workforce|team|customers?|clients|users|revenue|arr|sales|bookings"
            r"|stores|locations|offices|clinics|plants|sites|job postings|open roles|valuation|members|patients)")
_CHANGE = (r"(?:grew|grown|grows|increas(?:e|ed|es|ing)|rose|risen|rising|climb(?:s|ed|ing)?|doubl(?:e|ed|es|ing)"
           r"|tripl(?:e|ed|es|ing)|surpass(?:es|ed|ing)?|reach(?:es|ed|ing)|crossed|added)")
_GROWTH_PHRASE = re.compile(
    rf"\b{_CHANGE}\b[^.]{{0,60}}\b{_MEASURE}\b|\b{_MEASURE}\b[^.]{{0,60}}\b{_CHANGE}\b"
    r"|\b(?:to acquire|acquires|has acquired|acquisition of)\b", re.I)


def _growth_signal_has_explicit_indicator(text) -> bool:
    """A growth signal must state growth, not merely describe the company."""
    if not isinstance(text, str) or not text.strip():
        return False
    lowered = text.lower()
    return any(word in lowered for word in _GROWTH_SIGNAL_INDICATOR_WORDS) or bool(_GROWTH_PHRASE.search(text))


def _apply_depth_fields(
    company: Company,
    data: dict[str, Any],
    *,
    searched_fields: set[str],
    source: str,
    hooks: dict[str, Any],
) -> None:
    """Apply every depth field in scope through the caller's grounding rules.

    A depth field earns no shortcut: the value must be shaped, supported by a
    usable source URL, backed by the provider's grounding segment (for Gemini)
    or by its exact excerpt (for other callers), and -- for money -- must state
    the financial concept the field means. A field that genuinely does not apply
    is recorded as ``not_applicable`` instead of looking permanently missing.
    """
    applicable = research_fields.applicability(company)
    for spec in research_fields.DEPTH_FIELD_SPECS:
        if spec.name not in searched_fields:
            continue
        existing = company.research_outcomes.get(spec.name)
        existing = existing if isinstance(existing, dict) else {}
        settled = existing.get("status") in {
            research_fields.ACCEPTED, "carried_forward",
            research_fields.NOT_APPLICABLE,
        }
        if settled and existing.get("value") not in (None, "", [], {}):
            # Already resolved for this company; a later stage may not rewrite it.
            continue
        if applicable.get(spec.name) is False:
            company.research_outcomes[spec.name] = {
                "status": research_fields.NOT_APPLICABLE,
                "criterion": spec.criterion,
                "checked_at": hooks["now"],
                "reason": research_fields.not_applicable_reason(spec, company),
                "family": spec.family,
            }
            continue
        raw = data.get(spec.name)
        if raw in (None, "", [], {}):
            if settled:
                continue
            company.research_outcomes[spec.name] = {
                "status": research_fields.NOT_FOUND,
                "criterion": spec.criterion,
                "checked_at": hooks["now"],
                "reason": "no supported claim was returned for this field",
                "family": spec.family,
            }
            continue
        value, shape_error = research_fields.normalize_value(spec, raw)
        if value is None:
            _depth_reject(company, spec, shape_error, hooks)
            continue
        if spec.name == "customers" and isinstance(value, list):
            names = [v for v in value if not claim_quality.customer_name_problem(str(v), company.name or "")]
            if not names:
                _depth_reject(company, spec, "no item is shaped like a named customer organisation", hooks)
                continue
            value = names
        cited = str(data.get(f"{spec.name}_source_url") or "")
        if spec.name in claim_quality.DESCRIBES_THE_BUSINESS:
            if isinstance(value, list):
                kept = claim_quality.usable_items(spec.name, value, cited)
                problem = None if kept else claim_quality.offering_problem(spec.name, str(value[0]), cited)
                value = kept
            else:
                problem = claim_quality.offering_problem(spec.name, str(value), cited)
            if problem:
                _depth_reject(company, spec, problem, hooks)
                continue
        if spec.name == "funding_rounds" and isinstance(value, list):
            rounds = [v for v in value if not claim_quality.acquisition_not_funding(str(v))]
            if not rounds:
                _depth_reject(company, spec, claim_quality.acquisition_not_funding(str(value[0])), hooks)
                continue
            value = rounds
        if spec.name == "growth_signals":
            excerpt_text = str(data.get("growth_signals_excerpt") or "")
            if isinstance(value, (list, tuple)):
                value_text = " ".join(str(item) for item in value)
            else:
                value_text = str(value)
            if not _growth_signal_has_explicit_indicator(value_text + " " + excerpt_text):
                _depth_reject(
                    company, spec,
                    "no explicit growth indicator (growth, expansion, hiring, demand, funding, etc.) "
                    "in the claim or its supporting excerpt",
                    hooks,
                )
                continue
        if source == "gemini_grounded_search" and not hooks["grounding_available"]:
            # Checked before the citation keys: when the provider returned no
            # grounding metadata there is no acceptable source at all, and the
            # missing-URL reason would misdescribe why the claim was dropped.
            _depth_reject(company, spec, _GROUNDING_UNAVAILABLE_REASON, hooks)
            continue
        source_url = hooks["fact_source_url"](spec.name)
        if not source_url:
            _depth_reject(
                company, spec,
                "supporting URL missing or not present in provider results", hooks,
            )
            continue
        claim = {spec.name: value}
        if spec.financial_kind:
            valid, mismatch = hooks["financial_valid"](
                spec.financial_kind, value, hooks["financial_context"](spec.name),
            )
            if not valid:
                _depth_reject(company, spec, mismatch, hooks)
                continue
        support = None
        if source == "gemini_grounded_search":
            if not hooks["grounding_available"]:
                _depth_reject(company, spec, _GROUNDING_UNAVAILABLE_REASON, hooks)
                continue
            support = hooks["best_grounded_support"](claim)
            if support is None and isinstance(value, list) and len(value) > 1:
                support = hooks["itemwise_support"](spec.name, value, source_url)
            if support is None:
                _depth_reject(
                    company, spec,
                    "provider grounding text does not state the claim", hooks,
                )
                continue
        if support is not None:
            stored_url = hooks["stored_source"](support[2])
            excerpt = support[3]
        else:
            if not hooks["fact_source_is_valid"](spec.name, source_url):
                _depth_reject(
                    company, spec,
                    hooks["fact_source_rejection_reason"](spec.name, source_url), hooks,
                )
                continue
            stored_url = hooks["stored_source"](source_url)
            excerpt = str(data.get(f"{spec.name}_excerpt") or "").strip()
        tier = hooks["tier_for"](stored_url)
        confidence = hooks["tiered_confidence"](stored_url, "medium")
        evidence_key = hooks["evidence_key"](
            spec.name, spec.criterion, claim, stored_url, excerpt,
        )
        if not any(
            isinstance(item, dict) and item.get("evidence_key") == evidence_key
            for item in company.research_evidence
        ):
            company.research_evidence.append({
                "evidence_key": evidence_key,
                "field": spec.name,
                "criterion": spec.criterion,
                "claim": claim,
                "source_name": stored_url,
                "source_url": stored_url,
                "excerpt": excerpt,
                "evidence_type": "direct",
                "confidence": confidence,
                "source_tier": tier,
                "retrieved_at": hooks["now"],
                **({"grounded_statement": True} if support is not None else {}),
            })
        company.research_outcomes[spec.name] = {
            "status": research_fields.ACCEPTED,
            "criterion": spec.criterion,
            "checked_at": hooks["now"],
            "reason": "stated by a grounded source, with a source URL and excerpt",
            "family": spec.family,
            "value": value,
            "source_url": stored_url,
            "source_tier": tier,
            "confidence": confidence,
            "verification": (
                "gemini_grounded_search" if source == "gemini_grounded_search"
                else source
            ),
            "evidence_keys": [evidence_key],
        }


def _normalize_grounding_url(value: Any) -> Optional[str]:
    """Canonicalize a grounding URL without inventing or weakening provenance."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    try:
        parsed = httpx.URL(value)
        if parsed.scheme not in {"http", "https"} or not parsed.host:
            return None
        host = parsed.host.lower().removeprefix("www.")
        port = parsed.port
        if (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443):
            port = None
        netloc = host if port is None else f"{host}:{port}"
        path = parsed.path or ""
        if path != "/":
            path = path.rstrip("/")
        else:
            path = ""
        canonical = f"{parsed.scheme}://{netloc}{path}"
        if parsed.query:
            canonical += f"?{parsed.query}"
        return canonical
    except Exception:
        return None


def _grounding_value(container: Any, *names: str) -> Any:
    if isinstance(container, dict):
        for name in names:
            if name in container:
                return container[name]
        return None
    for name in names:
        value = getattr(container, name, None)
        if value is not None:
            return value
    return None


def _extract_gemini_grounding_urls(response: Any) -> dict[str, str]:
    """Extract actual HTTP(S) grounding URIs from object or dictionary SDK shapes."""
    actual_urls: dict[str, str] = {}

    def add_uri(value: Any) -> None:
        canonical = _normalize_grounding_url(value)
        if canonical:
            actual_urls.setdefault(canonical, str(value).strip())

    candidates = _grounding_value(response, "candidates") or []
    if isinstance(candidates, dict):
        candidates = [candidates]
    if not isinstance(candidates, (list, tuple)):
        candidates = []

    containers: list[Any] = [response]
    containers.extend(candidates)
    for container in containers:
        metadata = _grounding_value(container, "grounding_metadata", "groundingMetadata")
        if metadata is None:
            continue
        chunks = _grounding_value(metadata, "grounding_chunks", "groundingChunks") or []
        if isinstance(chunks, dict):
            chunks = [chunks]
        if not isinstance(chunks, (list, tuple)):
            continue
        for chunk in chunks:
            web = _grounding_value(chunk, "web")
            if web is None:
                continue
            add_uri(_grounding_value(web, "uri", "url"))
    return actual_urls


def _extract_gemini_grounding_supports(response: Any) -> dict[str, list[str]]:
    """Map grounded source URLs to answer segments Google associates with them."""
    supports_by_url: dict[str, list[str]] = {}
    response_text = getattr(response, "text", "") or ""
    if not isinstance(response_text, str):
        response_text = ""
    candidates = _grounding_value(response, "candidates") or []
    if isinstance(candidates, dict):
        candidates = [candidates]
    if not isinstance(candidates, (list, tuple)):
        candidates = []
    for container in [response, *candidates]:
        metadata = _grounding_value(container, "grounding_metadata", "groundingMetadata")
        if metadata is None:
            continue
        chunks = _grounding_value(metadata, "grounding_chunks", "groundingChunks") or []
        if isinstance(chunks, dict):
            chunks = [chunks]
        if not isinstance(chunks, (list, tuple)):
            continue
        urls_by_index: dict[int, str] = {}
        for index, chunk in enumerate(chunks):
            web = _grounding_value(chunk, "web")
            uri = _grounding_value(web, "uri", "url") if web is not None else None
            canonical = _normalize_grounding_url(uri)
            if canonical:
                urls_by_index[index] = canonical
        supports = _grounding_value(metadata, "grounding_supports", "groundingSupports") or []
        if isinstance(supports, dict):
            supports = [supports]
        if not isinstance(supports, (list, tuple)):
            continue
        for support in supports:
            segment = _grounding_value(support, "segment")
            segment_text = _grounding_value(segment, "text") if segment is not None else None
            if (not isinstance(segment_text, str) or not segment_text.strip()) and response_text:
                # Some provider/SDK shapes carry only the segment's character
                # offsets. Recover the exact text from the response instead of
                # treating a valid support as absent; no claim comparison is
                # weakened because the recovered slice must still state it.
                start = _grounding_value(segment, "start_index", "startIndex")
                end = _grounding_value(segment, "end_index", "endIndex")
                if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(response_text):
                    segment_text = response_text[start:end]
            if not isinstance(segment_text, str) or not segment_text.strip():
                continue
            chunk_indices = _grounding_value(
                support, "grounding_chunk_indices", "groundingChunkIndices",
            ) or []
            if not isinstance(chunk_indices, (list, tuple)):
                continue
            for index in chunk_indices:
                try:
                    numeric_index = int(index)
                except (TypeError, ValueError):
                    continue
                if numeric_index in urls_by_index:
                    supports_by_url.setdefault(urls_by_index[numeric_index], []).append(segment_text.strip())
    return supports_by_url


# Gemini's grounding chunks carry opaque redirect URLs, not the page URL.
# Resolving them gives provenance a human-checkable source and lets a claim
# that cites the real URL be tied back to the chunk that actually grounded it.
_GROUNDING_REDIRECT_HOSTS = ("vertexaisearch.cloud.google.com",)
_GROUNDING_RESOLVE_TIMEOUT_SECONDS = 6.0
# An ungrounded reply can cite dozens of redirect links in its JSON; a limit of
# 12 left the rest stored as links that stop working.
_GROUNDING_RESOLVE_MAX_URLS = 48
# These are plain HEAD requests to Google's redirector, not provider calls: the
# shared Gemini queue is untouched. A small bounded pool and a per-process cache
# only shorten how long one enrichment waits here, which the outer enrichment
# timeout would otherwise bill to an already-completed Gemini response.
_GROUNDING_RESOLVE_MAX_WORKERS = 4
_GROUNDING_RESOLVE_BUDGET_SECONDS = 30.0
_GROUNDING_REDIRECT_CACHE_MAX = 512
_GROUNDING_REDIRECT_CACHE: dict[str, str] = {}
_GROUNDING_REDIRECT_CACHE_LOCK = threading.Lock()


def _is_grounding_redirect(url: str) -> bool:
    try:
        host = (httpx.URL(url).host or "").lower()
    except Exception:
        return False
    return any(host == name or host.endswith(f".{name}") for name in _GROUNDING_REDIRECT_HOSTS)


def _cached_grounding_redirect(canonical: str) -> Optional[str]:
    with _GROUNDING_REDIRECT_CACHE_LOCK:
        return _GROUNDING_REDIRECT_CACHE.get(canonical)


def _cache_grounding_redirect(canonical: str, final: str) -> None:
    with _GROUNDING_REDIRECT_CACHE_LOCK:
        if len(_GROUNDING_REDIRECT_CACHE) >= _GROUNDING_REDIRECT_CACHE_MAX:
            # Bound the process-lifetime cache; successful resolutions are
            # still cheaper to redo than to grow memory without limit.
            _GROUNDING_REDIRECT_CACHE.clear()
        _GROUNDING_REDIRECT_CACHE[canonical] = final


# Redirect links Google's redirector answered "not found" for: the reply wrote
# them wrongly or cut them off. Temporary failures are never recorded here.
_DEAD_REDIRECTS: set[str] = set()
# A cut-off link is matched to a whole one only when this much of it agrees --
# the redirector's own prefix is about 65 characters.
_MIN_SHARED_LINK_CHARS = 130


def _remember_dead_redirect(url: str) -> None:
    with _GROUNDING_REDIRECT_CACHE_LOCK:
        if len(_DEAD_REDIRECTS) >= _GROUNDING_REDIRECT_CACHE_MAX:
            _DEAD_REDIRECTS.clear()
        _DEAD_REDIRECTS.add(_normalize_grounding_url(url) or url)


def _repair_cited_links(data: Any, redirects: dict[str, str]) -> Any:
    """Make every cited link openable, or remove it.

    The model copies long redirect links into its answer by hand and sometimes
    cuts one short. A cut-off link that matches exactly one resolved link is
    mapped to that page; one the redirector says does not exist is removed, so
    the value is treated like any other value without a source. A link that only
    failed to resolve for now is left as it is.
    """
    def repaired(url: str) -> Optional[str]:
        canonical = _normalize_grounding_url(url)
        if canonical is None or not _is_grounding_redirect(url) or canonical in redirects:
            return url
        pages = {
            final for key, final in redirects.items()
            if _is_grounding_redirect(key) and min(len(key), len(canonical)) >= _MIN_SHARED_LINK_CHARS
            and (key.startswith(canonical) or canonical.startswith(key))
        }
        if len(pages) == 1:
            redirects[canonical] = next(iter(pages))
            return url
        return None if canonical in _DEAD_REDIRECTS else url

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                if isinstance(value, str) and (key == "source_url" or str(key).endswith("_source_url")):
                    out[key] = repaired(value)
                else:
                    out[key] = walk(value)
            return out
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(data)


def _resolve_grounding_redirect(client: httpx.Client, url: str) -> Optional[str]:
    """One redirect hop to the real page URL, or None when it cannot be read."""
    try:
        response = client.head(url)
        if response.status_code >= 400:
            response = client.get(url)
        location = response.headers.get("location")
        if not isinstance(location, str) or not location.strip():
            if response.status_code in (404, 410):
                _remember_dead_redirect(url)
            return None
        # A relative Location is resolved against the redirector URL rather
        # than stored as an unusable path fragment.
        target = str(httpx.URL(url).join(location.strip())).strip()
        final = _normalize_grounding_url(target)
        canonical = _normalize_grounding_url(url)
        if not final or not canonical or final == canonical:
            return None
        return target
    except Exception:
        return None


def _cited_source_urls(data: Any) -> set[str]:
    """Every source URL a response cites, however deeply it is nested."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if (
                    isinstance(item, str) and item.startswith(("http://", "https://"))
                    and (key == "source_url" or str(key).endswith("_source_url"))
                ):
                    found.add(item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return found


def _resolve_cited_redirects(
    data: Any, redirects: dict[str, str] | None,
) -> dict[str, str]:
    """Resolve cited redirects the chunk pass could not reach.

    The chunk list can be longer than the resolution budget, and a chunk left
    opaque is what the response ends up citing; persisted provenance must still
    be a page a human can open.
    """
    resolved = dict(redirects or {})
    unresolved = {
        url for url in _cited_source_urls(data)
        if _is_grounding_redirect(url)
        and (_normalize_grounding_url(url) or url) not in resolved
    }
    if unresolved:
        resolved.update(_resolve_grounding_urls(unresolved))
    return resolved


def _resolve_grounding_urls(
    chunk_urls: set[str],
    timeout: float = _GROUNDING_RESOLVE_TIMEOUT_SECONDS,
    max_urls: int = _GROUNDING_RESOLVE_MAX_URLS,
    budget: Optional[float] = None,
) -> dict[str, str]:
    """Resolve Google grounding redirects to their real source URLs.

    Best effort and read-only: a chunk that cannot be resolved keeps its
    redirect URL, which still resolves for a human. Returns
    ``{canonical chunk URL: final URL}``. Duplicate chunks are resolved once
    and successful resolutions are reused for the life of the process.
    """
    resolved: dict[str, str] = {}
    pending: list[tuple[str, str]] = []
    seen: set[str] = set()
    for url in sorted(chunk_urls):
        if len(seen) >= max_urls:
            break
        if not _is_grounding_redirect(url):
            continue
        canonical = _normalize_grounding_url(url)
        if canonical is None or canonical in seen:
            continue
        seen.add(canonical)
        cached = _cached_grounding_redirect(canonical)
        if cached:
            resolved[canonical] = cached
        else:
            pending.append((canonical, url))
    if not pending:
        return resolved

    deadline = _time.monotonic() + (budget if budget is not None else _GROUNDING_RESOLVE_BUDGET_SECONDS)
    client = httpx.Client(follow_redirects=False, timeout=timeout)
    executor = ThreadPoolExecutor(
        max_workers=max(1, min(_GROUNDING_RESOLVE_MAX_WORKERS, len(pending))),
    )
    futures = {
        executor.submit(_resolve_grounding_redirect, client, url): canonical
        for canonical, url in pending
    }
    try:
        while futures:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                break
            done, _ = wait(list(futures), timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                canonical = futures.pop(future)
                try:
                    final = future.result()
                except Exception:
                    final = None
                if final:
                    resolved[canonical] = final
                    _cache_grounding_redirect(canonical, final)
    finally:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False)
        client.close()
    return resolved


def _gemini_grounding_shape(response: Any) -> dict[str, Any]:
    """Return non-sensitive response-shape counts to diagnose SDK/provider changes."""
    candidates = _grounding_value(response, "candidates") or []
    if isinstance(candidates, dict):
        candidates = [candidates]
    if not isinstance(candidates, (list, tuple)):
        candidates = []
    containers = [response, *candidates]
    metadata_values = [
        _grounding_value(container, "grounding_metadata", "groundingMetadata")
        for container in containers
    ]
    metadata_values = [metadata for metadata in metadata_values if metadata is not None]
    chunk_count = 0
    support_count = 0
    support_segment_count = 0
    query_count = 0
    metadata_keys: set[str] = set()
    for metadata in metadata_values:
        chunks = _grounding_value(metadata, "grounding_chunks", "groundingChunks") or []
        supports = _grounding_value(metadata, "grounding_supports", "groundingSupports") or []
        queries = _grounding_value(metadata, "web_search_queries", "webSearchQueries") or []
        chunk_count += len(chunks) if isinstance(chunks, (list, tuple, dict)) else 0
        support_count += len(supports) if isinstance(supports, (list, tuple, dict)) else 0
        if isinstance(supports, dict):
            supports = [supports]
        if isinstance(supports, (list, tuple)):
            for support in supports:
                segment = _grounding_value(support, "segment")
                text = _grounding_value(segment, "text") if segment is not None else None
                if isinstance(text, str) and text.strip():
                    support_segment_count += 1
        query_count += len(queries) if isinstance(queries, (list, tuple)) else 0
        if isinstance(metadata, dict):
            metadata_keys.update(str(key) for key in metadata)
        else:
            # The SDK returns pydantic models. Dumping only set fields shows
            # which signals the provider actually emitted (only
            # web_search_queries, say), which separates "provider ran a search
            # but sent no chunks" from "provider omitted metadata".
            dump = getattr(metadata, "model_dump", None)
            if callable(dump):
                try:
                    metadata_keys.update(
                        str(key) for key in dump(exclude_none=True)
                    )
                except TypeError:
                    pass
            else:
                metadata_keys.update(str(key) for key in vars(metadata))
    return {
        "response_type": type(response).__name__,
        "candidate_count": len(candidates),
        "grounding_metadata_count": len(metadata_values),
        "grounding_metadata_present": bool(metadata_values),
        # Present-but-empty is the deployed signature we are diagnosing: the
        # object arrives, but carries no chunks and no supports.
        "grounding_metadata_empty": bool(metadata_values) and chunk_count == 0 and support_count == 0,
        "grounding_metadata_types": sorted({type(value).__name__ for value in metadata_values}),
        "grounding_metadata_keys": sorted(metadata_keys),
        "grounding_chunk_count": chunk_count,
        "grounding_support_count": support_count,
        "grounding_support_segment_count": support_segment_count,
        "grounding_supported_url_count": len(_extract_gemini_grounding_supports(response)),
        "web_search_query_count": query_count,
    }


def _grounding_metadata_present_but_empty(response: Any) -> bool:
    """True when the provider ran a search but sent no chunks or supports.

    This is the retryable shape: metadata arrived (so the call itself
    succeeded) but carries no evidence at all, as opposed to a response that
    never had grounding metadata to begin with (nothing to retry into) or one
    that has chunks/supports but a mapping problem (a parsing concern, not a
    transient provider gap).
    """
    shape = _gemini_grounding_shape(response)
    return bool(shape.get("grounding_metadata_present")) and bool(shape.get("grounding_metadata_empty"))


def _grounding_retryable(response: Any) -> bool:
    """True when the response's grounding is retryable: either empty or broken.

    Two retryable shapes exist:
    1. Metadata present but totally empty (no chunks, no supports) — the
       provider ran a search but sent back nothing.
    2. Supports present but no usable chunk→URL mapping — the provider sent
       evidence that the code's own resolution could not map to any URL.
       This is a transient parsing/SDK shape issue, not a permanent property
       of the company or prompt, and the same call routinely succeeds on retry.

    Both shapes are worth one retry before the stage is permanently demoted.
    Shape 2 was previously silently absorbed as "no evidence at all" with zero
    retries, causing unnecessary grounding_unavailable rejections.
    """
    shape = _gemini_grounding_shape(response)
    if not shape.get("grounding_metadata_present"):
        return False
    if shape.get("grounding_metadata_empty"):
        return True
    if (
        shape.get("grounding_support_count", 0) > 0
        and shape.get("grounding_supported_url_count", 0) == 0
    ):
        return True
    return False


def _gemini_grounding_unavailable_reason(shape: dict[str, Any]) -> str:
    """Name the exact shape failure so absent and empty metadata are not conflated."""
    if not shape.get("grounding_metadata_present"):
        return "grounding metadata absent from response"
    if shape.get("grounding_metadata_empty"):
        return (
            "grounding metadata present but empty "
            f"(chunks={shape.get('grounding_chunk_count', 0)}, "
            f"supports={shape.get('grounding_support_count', 0)}, "
            f"queries={shape.get('web_search_query_count', 0)})"
        )
    if shape.get("grounding_support_count", 0) and not shape.get("grounding_supported_url_count", 0):
        return (
            "grounding supports present but no usable segment/chunk mapping "
            f"(supports={shape.get('grounding_support_count', 0)}, "
            f"segments={shape.get('grounding_support_segment_count', 0)}, "
            f"chunks={shape.get('grounding_chunk_count', 0)})"
        )
    return "grounding metadata present without support segments"


def _gemini_response_diagnostics(response: Any) -> dict[str, Any]:
    candidates = _grounding_value(response, "candidates") or []
    if isinstance(candidates, dict):
        candidates = [candidates]
    if not isinstance(candidates, (list, tuple)):
        candidates = []

    finish_reasons = []
    for candidate in candidates:
        reason = _grounding_value(candidate, "finish_reason", "finishReason")
        if reason is not None:
            finish_reasons.append(getattr(reason, "name", str(reason)))
    prompt_feedback = _grounding_value(response, "prompt_feedback", "promptFeedback")
    block_reason = _grounding_value(prompt_feedback, "block_reason", "blockReason")
    return {
        **_gemini_grounding_shape(response),
        "finish_reasons": finish_reasons,
        "prompt_block_reason": (
            getattr(block_reason, "name", str(block_reason)) if block_reason is not None else None
        ),
        "text_length": len(getattr(response, "text", "") or ""),
    }


def _grounding_actual_url(url: Any, grounding_urls: dict[str, str]) -> Optional[str]:
    canonical = _normalize_grounding_url(url)
    return grounding_urls.get(canonical) if canonical else None


def _balanced_json_objects(text: str):
    """Yield top-level balanced {...} substrings, ignoring braces in strings."""
    start: int | None = None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            if depth:
                in_string = True
            continue
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                yield text[start:index + 1]
                start = None


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract the JSON object from a response that may start with prose findings.

    The prompt asks Gemini for grounded prose followed by JSON, so the object is
    normally the last balanced braces group. A fenced ```json block is preferred
    when the model supplies one.
    """
    raw_text = raw_text.strip()
    fenced = re.search(r'```(?:json)?\s*\n?(.*?)\n?```', raw_text, re.DOTALL)
    candidates = [fenced.group(1).strip()] if fenced else []
    candidates.extend(reversed(list(_balanced_json_objects(raw_text))))
    greedy = re.search(r'\{.*\}', raw_text, re.DOTALL)
    if greedy:
        candidates.append(greedy.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    raise json.JSONDecodeError("no JSON object found in provider response", raw_text[:200], 0)


def _grounding_rejections(
    data: dict[str, Any] | None,
    grounding_urls: set[str],
    grounding_supports: dict[str, list[str]] | None = None,
    grounding_redirects: dict[str, str] | None = None,
    grounding_available: bool | None = None,
) -> dict[str, str]:
    """Per-field reasons a non-null claim cannot be trusted by grounding.

    An empty mapping means every claim is grounded. The verdict is
    field-scoped on purpose: one unverifiable leadership entry must not
    condemn the headquarters that *was* grounded. The caller decides which
    fields that demote the company (see ``_NON_BLOCKING_REVIEW_FIELDS``).
    The pseudo-field ``_grounding`` reports a response-level failure.
    """
    problems: dict[str, str] = {}
    if not isinstance(data, dict) or not data:
        return {"_response": "response contained no JSON object"}
    if grounding_available is None:
        grounding_available = bool(grounding_supports)
    if not grounding_available:
        # Without provider grounding metadata no claim can be verified. The
        # model's own excerpt/text is never substituted for it.
        return {"_grounding": "provider grounding support was unavailable"}

    resolved_finals: dict[str, str] = {}
    for chunk, final in (grounding_redirects or {}).items():
        canonical_final = _normalize_grounding_url(final)
        if canonical_final is not None:
            resolved_finals[canonical_final] = chunk

    def cited_url_is_grounded(value: Any) -> bool:
        return bool(_grounding_candidate_chunks(value, grounding_urls, resolved_finals))

    def claim_is_supported(claim: dict[str, Any]) -> bool:
        # Any provider segment that states the claim counts; the best-tier one
        # is what gets stored, so the model's cited page need not be the best.
        return any(
            _claim_matches_excerpt(claim, segment)
            for segments in (grounding_supports or {}).values()
            for segment in segments
            if isinstance(segment, str) and not _text_is_malformed(segment)
        )

    scalar_claims = (
        ("official_website", "official_website_source_url", "official_website_excerpt"),
        ("headquarters", "headquarters_source_url", "headquarters_excerpt"),
        ("company_type", "company_type_source_url", "company_type_excerpt"),
        ("business_category", "business_category_source_url", "business_category_excerpt"),
        ("employee_count", "employee_count_source_url", "employee_count_excerpt"),
        ("revenue", "revenue_source_url", "revenue_excerpt"),
        ("funding", "funding_source_url", "funding_excerpt"),
        ("industry", "industry_source_url", "industry_excerpt"),
        ("description", "description_source_url", "description_excerpt"),
        ("employee_range", "employee_range_source_url", "employee_range_excerpt"),
        ("services", "services_source_url", "services_excerpt"),
        ("hiring_service_fit", "hiring_service_fit_source_url", "hiring_service_fit_excerpt"),
    )
    for field, url_key, _excerpt_key in scalar_claims:
        claim = data.get(field)
        source_url = data.get(url_key)
        if field == "employee_range" and claim is None:
            claim = data.get("employee_count")
        if field == "employee_range" and not source_url:
            source_url = data.get("employee_count_source_url")
        if claim in (None, "", [], {}, "null", "N/A", "n/a", "unknown"):
            continue
        if not cited_url_is_grounded(source_url):
            problems[field] = (
                "cited URL is not among the grounded sources for this response"
            )
        elif _has_malformed_text(claim):
            problems[field] = "value contains malformed or replacement characters"
        elif not claim_is_supported({field: claim}):
            problems[field] = "provider grounding text does not state the claim"

    for item in data.get("classification_evidence") or []:
        if not isinstance(item, dict):
            continue
        if item.get("supports") is not True and item.get("supports") is not False:
            problems.setdefault(
                "company_classification",
                "classification evidence does not state whether it supports the type",
            )
        elif not cited_url_is_grounded(item.get("source_url")):
            problems.setdefault(
                "company_classification",
                "cited URL is not among the grounded sources for this response",
            )
        elif _has_malformed_text(item.get("fact")) or _has_malformed_text(item.get("why")):
            problems.setdefault(
                "company_classification",
                "classification evidence contains malformed characters",
            )
        elif not claim_is_supported({"fact": item.get("fact")}):
            problems.setdefault(
                "company_classification",
                "provider grounding text does not state the claim",
            )

    for item in data.get("research_evidence") or []:
        if not isinstance(item, dict):
            continue
        claim = item.get("claim") or {}
        evidence_field = str(item.get("field") or "research_evidence").strip()
        if not isinstance(claim, dict):
            # "claim": 74 is a claim about the item's own field, and is held to that field's rules.
            claim = {evidence_field: claim}
        if not cited_url_is_grounded(item.get("source_url")):
            problems.setdefault(
                evidence_field,
                "cited URL is not among the grounded sources for this response",
            )
        elif _has_malformed_text(claim):
            problems.setdefault(
                evidence_field, "value contains malformed or replacement characters",
            )
        elif not claim_is_supported(claim):
            problems.setdefault(
                evidence_field,
                "provider grounding text does not state the claim",
            )

    # Only complete, normalized people are used downstream, so only those can
    # make the response ungrounded. A half-populated entry is dropped, not
    # treated as an unverified claim about the company.
    for person in _normalize_leadership(data.get("leadership")):
        claim = {key: person[key] for key in ("name", "title") if person.get(key)}
        if not cited_url_is_grounded(person.get("source_url")):
            problems.setdefault(
                "leadership",
                "cited URL is not among the grounded sources for this response",
            )
        elif _has_malformed_text(claim):
            problems.setdefault(
                "leadership", "value contains malformed or replacement characters",
            )
        elif not claim_is_supported(claim):
            problems.setdefault(
                "leadership", "provider grounding text does not state the claim",
            )
    return problems


def _gemini_fallback_required(
    data: dict[str, Any] | None,
    grounding_urls: set[str],
    grounding_supports: dict[str, list[str]] | None = None,
    grounding_redirects: dict[str, str] | None = None,
    grounding_available: bool | None = None,

) -> bool:
    """Compatibility boolean: any claim at all failed grounding."""
    return bool(_grounding_rejections(
        data, grounding_urls, grounding_supports, grounding_redirects,
        grounding_available=grounding_available,
    ))


# How pipeline_v2 shapes one request. Empty (the default) is today's request.
_call_policy: "contextvars.ContextVar[dict[str, Any]]" = contextvars.ContextVar(
    "research_call_policy", default={})


FLEX_SWITCH = "RESEARCH_GEMINI_FLEX"
FLEX_TIMEOUT = "RESEARCH_GEMINI_FLEX_TIMEOUT_SECONDS"
FLEX_TIMEOUT_DEFAULT = 900.0
FLEX_TIMEOUT_MAX = 1800.0       # the longest request Flex PayGo serves


def flex_enabled() -> bool:
    return os.environ.get(FLEX_SWITCH, "").strip().lower() in {"1", "true", "yes"}


def flex_timeout_seconds() -> float:
    """How long a Flex request is waited for. Flex answers can take many minutes; giving up
    early would pay for the request, then pay again for the retry."""
    try:
        value = float(os.environ.get(FLEX_TIMEOUT, "") or FLEX_TIMEOUT_DEFAULT)
    except ValueError:
        return FLEX_TIMEOUT_DEFAULT
    return min(value, FLEX_TIMEOUT_MAX) if value > 0 else FLEX_TIMEOUT_DEFAULT


def flex_deadline(seconds: float) -> float:
    """The queue's deadline for a request: under Flex, never less than the Flex wait."""
    return max(seconds, flex_timeout_seconds()) if flex_enabled() else seconds


def _request_config() -> dict[str, Any]:
    """The one request shape every research call uses.

    Two experiments exist for a future, approved, request-capped live test and
    are OFF unless their variable is set; neither is a fix, because neither can
    be shown to help without live calls:

    * ``RESEARCH_GEMINI_THINKING_LEVEL`` (low|medium|high): the reply spends
      11-20k thinking tokens before answering, which is most of a call's 150 s.
    * ``RESEARCH_COMPACT_ANSWERS``: see ``_render_prompt``.
    """
    policy = _call_policy.get()
    config: dict[str, Any] = {"temperature": 0.1, "tools": [{"google_search": {}}]}
    if not policy.get("search", True):
        del config["tools"]
    if policy.get("json"):
        config["response_mime_type"] = "application/json"
    if flex_enabled():
        # Half-price tokens, slower (searches are billed as before). The client and server limit
        # is set past the queue's own deadline, so the queue is what ends a request.
        try:
            stage_seconds = float(os.environ.get("RESEARCH_ENRICH_TIMEOUT_SECONDS", "") or 0)
        except ValueError:
            stage_seconds = 0.0
        config["http_options"] = {
            "headers": {"X-Vertex-AI-LLM-Request-Type": "shared",
                        "X-Vertex-AI-LLM-Shared-Request-Type": "flex"},
            "timeout": int((flex_deadline(stage_seconds) + LATE_RESPONSE_GRACE_SECONDS) * 1000),
        }
    level = os.environ.get("RESEARCH_GEMINI_THINKING_LEVEL", "").strip().lower()
    level = level or policy.get("thinking", "")
    if not level and cost_controls.enabled(cost_controls.LOW_THINKING):
        level = "low"
    if cap := cost_controls.max_output_tokens():
        config["max_output_tokens"] = cap
    if policy.get("max_output_tokens"):
        config["max_output_tokens"] = policy["max_output_tokens"]
    if level in {"low", "medium", "high"}:
        config["thinking_config"] = {"thinking_level": level.upper()}
    return config


async def _interpret_response(
    company: Company,
    stage: str,
    response: Any,
    *,
    run_id: Optional[str],
    replies: list[dict[str, Any]],
    retry_error: Optional[str],
    attempts_used: int,
) -> dict[str, Any]:
    """The half of a stage that starts once a reply is in hand.

    Parses the answer, reads the grounding metadata and resolves the sources'
    redirects. It is shared by the live call and by offline replay of a saved
    reply, so a replay exercises exactly the code a live run does.
    """
    from .gemini_keys import gemini_client_profile

    raw_text = (getattr(response, "text", "") or "").strip()
    if not raw_text:
        diagnostics = _gemini_response_diagnostics(response)
        reason = "Gemini returned no text content"
        log_event(
            "gemini_empty_response", domain=company.domain, run_id=run_id,
            stage=stage, reason=reason, **diagnostics,
        )
        print(
            f"  [WARN] Gemini returned no usable {stage} research "
            f"for {company.domain}"
        )
        return {
            "failed": True,
            "replies": replies,
            "result": _stage_result("empty_response", attempts_used, set()),
            "empty_response_reason": reason,
        }

    data = _extract_json_object(raw_text)
    grounding_started = _time.monotonic()
    grounding_map = _extract_gemini_grounding_urls(response)
    grounding_urls = set(grounding_map)
    grounding_supports = _extract_gemini_grounding_supports(response)
    # Google's grounding metadata is the only accepted evidence. The
    # model's prose (a FINDINGS line containing a redirect URL) is
    # generated text and cannot establish which source supports which
    # claim; when the metadata is absent, nothing in this response can be
    # verified and every non-null claim is recorded as needing review.
    grounding_shape = _gemini_grounding_shape(response)
    grounding_available = bool(grounding_supports)
    grounding_source = "grounding_metadata" if grounding_available else "unavailable"
    grounding_unavailable_reason = (
        None if grounding_available else _gemini_grounding_unavailable_reason(grounding_shape)
    )
    if not grounding_available:
        log_event(
            "gemini_grounding_unavailable", domain=company.domain, run_id=run_id,
            grounding_url_count=len(grounding_urls),
            reason=grounding_unavailable_reason,
            **grounding_shape,
            **gemini_client_profile(),
        )
    # Google's chunk URLs are opaque redirects; resolve them so a claim that
    # cites the real page URL can be tied to the chunk that grounded it and
    # so stored provenance is a human-checkable URL.
    # Off the event loop: redirect resolution is blocking I/O and must not
    # stall other companies' enrichment or the job's progress reporting.
    grounding_redirects = await asyncio.to_thread(
        _resolve_grounding_urls, grounding_urls,
    )
    grounding_redirects = await asyncio.to_thread(
        _resolve_cited_redirects, data, grounding_redirects,
    )
    data = _repair_cited_links(data, grounding_redirects)
    log_event(
        "gemini_response_processing",
        domain=company.domain,
        run_id=run_id,
        grounding_url_count=len(grounding_urls),
        grounding_resolved_count=len(grounding_redirects),
        grounding_source=grounding_source,
        grounding_available=grounding_available,
        grounding_unavailable_reason=grounding_unavailable_reason,
        **grounding_shape,
        **gemini_client_profile(),
        processing_ms=int((_time.monotonic() - grounding_started) * 1000),
    )

    return {
        "failed": False,
        "replies": replies,
        **({"retry_error": retry_error} if retry_error else {}),
        "attempts_used": attempts_used,
        "data": data,
        "trace": grounding_trace.build(
            response, raw_text, grounding_redirects, _normalize_grounding_url,
        ),
        "grounding_urls": grounding_urls,
        "grounding_supports": grounding_supports,
        "grounding_redirects": grounding_redirects,
        "grounding_available": grounding_available,
        "grounding_shape": grounding_shape,
        "grounding_unavailable_reason": grounding_unavailable_reason,
    }


async def _fetch_stage(
    company: Company,
    stage: str,
    stage_fields: tuple[str, ...],
    prompt: str,
    *,
    pool: Any,
    run_id: Optional[str] = None,
    timeout_seconds: float = 180.0,
    late_grace_seconds: float | None = None,
) -> dict[str, Any]:
    """The network half of one stage: call Gemini and resolve grounding.

    Touches only ``company.domain`` (for logging) -- never mutates the
    company's stored fields, outcomes or evidence. That makes it the only
    part of a stage safe to run concurrently with another stage's own fetch:
    the parallel-stages path (see ``enrich_company_firmographics``) awaits
    several of these at once and then applies each result in fixed order on
    the single-threaded event loop, so the actual field writes in
    ``_apply_stage`` never interleave.

    Returns either ``{"failed": True, "result": <_stage_result(...)>}`` when
    the call itself did not produce a usable response, or ``{"failed":
    False, ...}`` carrying everything ``_apply_stage`` needs: the parsed
    ``data``, grounding URLs/supports/redirects, and the attempt count.
    """
    attempts_used = 0
    replies: list[dict[str, Any]] = []
    retry_error: Optional[str] = None
    journal = reply_journal.current()
    timeout_seconds = flex_deadline(timeout_seconds)

    try:
        from .gemini_keys import gemini_client_profile, make_gemini_client

        async def _close_client(client: Any) -> None:
            """Close both SDK transports without masking the provider result."""
            async_client = getattr(client, "aio", None)
            if async_client is not None and hasattr(async_client, "aclose"):
                try:
                    await async_client.aclose()
                except Exception:
                    pass
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

        async def _generate(client: Any):
            response = await _send(client)
            if journal:
                # Before the queue, the parser or anything else can fail.
                journal.keep(stage, prompt, response)
            return response

        async def _send(client: Any):
            model_guard.enforce(_GEMINI_MODEL, where="research.enrich")
            async_models = getattr(getattr(client, "aio", None), "models", None)
            if async_models is not None and hasattr(async_models, "generate_content"):
                return await async_models.generate_content(
                    model=_GEMINI_MODEL,
                    contents=prompt,
                    config=_request_config(),
                )
            # Compatibility for test doubles and older SDK shims that only
            # expose the synchronous surface. Production always takes the
            # cancellable async branch above.
            return await asyncio.to_thread(
                client.models.generate_content,
                model=_GEMINI_MODEL,
                contents=prompt,
                config=_request_config(),
            )

        async def _call_with_connection_retry(key: str):
            saved = journal.take(stage, prompt) if journal else None
            if saved is not None:
                log_event("gemini_saved_reply_reused", domain=company.domain, run_id=run_id, stage=stage)
                replies.append(_reply_summary(saved, replayed=True))
                return saved
            with track("gemini", "enrich_firmographics", run_id=run_id, domain=company.domain,
                       model=_GEMINI_MODEL, stage=f"enrich_{stage}" if stage else "enrich_firmographics",
                       prompt=prompt if isinstance(prompt, str) else None) as u:
                connection_retries = 0
                while True:
                    client = None
                    try:
                        client = make_gemini_client(key)
                        response = await generate_content_async(
                            lambda: _generate(client),
                            call_kind="enrich_firmographics",
                            run_id=run_id,
                            domain=company.domain,
                            timeout_seconds=timeout_seconds,
                            late_grace_seconds=(
                                late_grace_seconds
                                if late_grace_seconds is not None
                                else LATE_RESPONSE_GRACE_SECONDS
                            ),
                        )
                        u.record_response_meta(response)
                        replies.append(_reply_summary(response, replayed=False))
                        return response
                    except Exception as exc:
                        if is_connection_error(exc) and connection_retries < _CONNECTION_ERROR_RETRIES:
                            retry_in_place(exc, "connection_error")
                            print(f"  [WARN] transient connection error reaching Gemini for "
                                  f"{company.domain} ({type(exc).__name__}), retrying once")
                            connection_retries += 1
                            await asyncio.sleep(_CONNECTION_ERROR_RETRY_DELAY)
                            continue
                        raise
                    finally:
                        if client is not None:
                            await _close_client(client)

        response = None
        first_response = None   # the ungrounded answer a grounded retry improved on
        own_site_fields: tuple[str, ...] = ()   # set when a re-ask was not needed
        last_exc: Exception | None = None
        for attempt in pool.attempts():
            attempts_used += 1
            try:
                response = await _call_with_connection_retry(attempt.key)
            except Exception as exc:
                last_exc = exc
                if isinstance(exc, (GeminiRetryLater, GeminiQuotaBlocked)):
                    raise
                break
            empty_grounding_retries = 0
            if (_grounding_retryable(response) and _EMPTY_GROUNDING_RETRIES > 0
                    and PAGE_RECOVERY and cost_controls.enabled(cost_controls.SKIP_REASK)):
                own_site_fields = await _stated_by_own_site(
                    company, stage, stage_fields, response, run_id=run_id)
            while (
                not own_site_fields
                and _call_policy.get().get("reask", True)
                and cost_controls.reask_allowed(stage)
                and _grounding_retryable(response)
                and empty_grounding_retries < _EMPTY_GROUNDING_RETRIES
            ):
                empty_grounding_retries += 1
                log_event(
                    "gemini_empty_grounding_retry", domain=company.domain, run_id=run_id,
                    stage=stage, attempt=empty_grounding_retries,
                    **_gemini_grounding_shape(response),
                )
                await asyncio.sleep(_EMPTY_GROUNDING_RETRY_DELAY)
                attempts_used += 1
                repeating("empty_grounding")
                # The pre-retry response already succeeded (it has text and a
                # candidate; it just lacks grounding evidence) -- a retry
                # request that itself errors is not treated as this stage's
                # own failure. The original response is kept and falls
                # through to the existing needs_review/ungrounded handling,
                # exactly as if no retry had been attempted.
                try:
                    retried_response = await _call_with_connection_retry(attempt.key)
                except Exception as exc:
                    if isinstance(exc, (GeminiRetryLater, GeminiQuotaBlocked)):
                        raise
                    from ..usage_tracker import classify_error
                    retry_error = classify_error(exc)
                    if retry_error not in _OPERATIONAL_ENRICHMENT_REASONS:
                        retry_error = "request_error"
                    break
                if _extract_gemini_grounding_supports(retried_response):
                    first_response, response = response, retried_response
            break
        if response is None:
            if isinstance(last_exc, (GeminiQuotaBlocked, GeminiRetryLater)):
                raise last_exc
            from ..usage_tracker import classify_error, is_deadline_exceeded
            classified = classify_error(last_exc) if last_exc is not None else "other"
            reason = {
                "quota_exhausted": "all Gemini keys exhausted",
                "connection_error": "Gemini unreachable (connection/TLS error, not a quota or request issue)",
                "timeout": "Gemini request timed out",
                "rate_limited": "Gemini rate limit retries exhausted",
            }.get(classified, "Gemini request failed")
            print(f"  [WARN] {reason} for {company.domain}: {last_exc}")
            return {
                "failed": True,
                "replies": replies,
                "result": {
                    **_stage_result(
                        classified if classified in {
                            "quota_exhausted", "connection_error", "timeout", "rate_limited",
                        } else "request_error",
                        attempts_used, set(),
                    ),
                    # Google ended the request: ``ask_with_retry`` asks once more.
                    **({"deadline_exceeded": True} if is_deadline_exceeded(last_exc) else {}),
                },
            }

        async def _interpret(reply: Any) -> dict[str, Any]:
            return await _interpret_response(
                company, stage, reply, run_id=run_id, replies=replies,
                retry_error=retry_error, attempts_used=attempts_used,
            )

        if first_response is None:
            interpreted = await _interpret(response)
            if own_site_fields and not interpreted["failed"]:
                interpreted["confirm_on_own_site"] = own_site_fields
            return interpreted
        try:
            retried = await _interpret(response)
        except json.JSONDecodeError:
            retried = None
        if retried is None or retried["failed"]:
            return await _interpret(first_response)   # an unreadable retry costs nothing
        try:
            first = await _interpret(first_response)
        except json.JSONDecodeError:
            return retried
        return retried if first["failed"] else {**retried, "first_answer": first}

    except json.JSONDecodeError as e:
        print(
            f"  [WARN] Could not parse Gemini {stage} response for "
            f"{company.domain}: {e}"
        )
        return {"failed": True, "replies": replies,
                "result": _stage_result("parse_error", attempts_used, set())}
    except (GeminiQuotaBlocked, GeminiRetryLater):
        raise
    except Exception as e:
        # Reachable only for a failure outside the key-attempt loop itself
        # (e.g. _extract_json_object raising on a response Gemini did
        # return) -- the Gemini call path's own failures are all handled
        # above and never reach here.
        from ..usage_tracker import classify_error
        reason = classify_error(e)
        print(
            f"  [WARN] {stage} research failed for {company.domain} "
            f"({reason}): {type(e).__name__}: {e}"
        )
        return {
            "failed": True,
            "result": _stage_result(
                reason if reason in (
                    "connection_error", "timeout", "rate_limited", "quota_exhausted",
                ) else "request_error",
                attempts_used, set(),
            ),
        }


async def _stated_by_own_site(
    company: Company, stage: str, stage_fields: tuple[str, ...], response: Any, *,
    run_id: Optional[str],
) -> tuple[str, ...]:
    """See ``cost_controls.own_site_states_answer``. Any doubt or fault means "ask again"."""
    try:
        data = _extract_json_object((getattr(response, "text", "") or "").strip())
        fields = await asyncio.to_thread(
            cost_controls.own_site_states_answer, company, stage, stage_fields, data, {},
            _site_pages_read.get())
    except Exception as exc:
        log_event("gemini_reask_check_failed", domain=company.domain, run_id=run_id, stage=stage,
                  error=type(exc).__name__)
        return ()
    if fields:
        log_event("gemini_reask_skipped", domain=company.domain, run_id=run_id, stage=stage,
                  fields=list(fields))
    return fields


def _reply_summary(response: Any, *, replayed: bool) -> dict[str, Any]:
    """What one reply carried, in counts only: enough to tell a search that
    returned no sources from an empty answer or a mapping fault."""
    found = _gemini_response_diagnostics(response)
    return {
        "grounded": bool(_extract_gemini_grounding_supports(response)),
        "metadata_present": found["grounding_metadata_present"],
        "chunks": found["grounding_chunk_count"],
        "supports": found["grounding_support_count"],
        "queries": found["web_search_query_count"],
        "finish_reasons": found["finish_reasons"],
        "text_length": found["text_length"],
        **_reply_cost(response),
        **({"replayed": True} if replayed else {}),
    }


def _reply_cost(response: Any) -> dict[str, Any]:
    """Tokens spent and search-query quality, counts only: enough to compare a
    reply that grounded with one that did not."""
    meta = _grounding_value(response, "usage_metadata", "usageMetadata")
    out: dict[str, Any] = {}
    for key, names in (("thinking_tokens", ("thoughts_token_count", "thoughtsTokenCount")),
                       ("answer_tokens", ("candidates_token_count", "candidatesTokenCount")),
                       ("prompt_tokens", ("prompt_token_count", "promptTokenCount"))):
        value = _grounding_value(meta, *names) if meta is not None else None
        if isinstance(value, int):
            out[key] = value
    candidates = _grounding_value(response, "candidates") or []
    queries: list[str] = []
    for candidate in candidates if isinstance(candidates, (list, tuple)) else []:
        metadata = _grounding_value(candidate, "grounding_metadata", "groundingMetadata")
        found = _grounding_value(metadata, "web_search_queries", "webSearchQueries") if metadata is not None else None
        queries += [q for q in (found or []) if isinstance(q, str)]
    if queries:
        # A query with no searchable term left ("OR OR", a bare "OR") searched nothing.
        out["empty_queries"] = sum(
            1 for q in queries if len(re.sub(r"\b(?:or|and)\b|[^A-Za-z0-9]", "", q, flags=re.I)) < 3)
    return out


def _apply_stage(
    company: Company,
    stage: str,
    stage_fields: tuple[str, ...],
    fetched: dict[str, Any],
    *,
    run_id: Optional[str] = None,
) -> dict[str, Any]:
    """Apply one fetched stage and carry what its replies looked like."""
    result = _apply_fetched(company, stage, stage_fields, fetched, run_id=run_id)
    return {**result, **{k: fetched[k] for k in ("replies", "retry_error") if fetched.get(k)}}


def _apply_fetched(
    company: Company,
    stage: str,
    stage_fields: tuple[str, ...],
    fetched: dict[str, Any],
    *,
    run_id: Optional[str] = None,
) -> dict[str, Any]:
    """The mutation half of one stage: write a successful fetch onto `company`.

    Never awaits anything, so callers that apply several stages' fetched
    results back-to-back (the parallel-stages path) never interleave their
    writes to the shared ``company`` object -- each call here runs to
    completion, synchronously, before the next one starts.

    A failure raised from this function (e.g. a bug in evidence validation)
    degrades to a stage failure for *this stage only*, exactly like a failed
    fetch, instead of propagating and losing the other stages' results.
    """
    try:
        if fetched["failed"]:
            if "empty_response_reason" in fetched:
                now = _utc_now_iso()
                for field in stage_fields:
                    company.research_outcomes[field] = {
                        "status": "not_returned", "criterion": _field_criterion(field),
                        "checked_at": now, "reason": fetched["empty_response_reason"],
                    }
            return fetched["result"]

        data = fetched["data"]
        changes = None
        if stage in (*_FOLLOW_UP_STAGES, *pipeline_v2.STAGES) and coverage.ENABLED and isinstance(data, dict):
            changes = data.get("recent_changes")
            data = _without_settled_fields(
                company, {k: v for k, v in data.items() if k != "recent_changes"}, stage_fields)
        grounding_urls = fetched["grounding_urls"]
        grounding_supports = fetched["grounding_supports"]
        grounding_redirects = fetched["grounding_redirects"]
        grounding_available = fetched["grounding_available"]
        grounding_shape = fetched["grounding_shape"]
        grounding_unavailable_reason = fetched["grounding_unavailable_reason"]
        attempts_used = fetched["attempts_used"]

        # Persist the non-sensitive shape with the company record. A later
        # reviewer can then tell "provider sent no chunks" apart from a parser
        # regression without replaying a live provider call.
        previous_grounding = dict(company.research_outcomes.get("_grounding") or {})
        historical_available = bool(
            previous_grounding.get("historical_available", previous_grounding.get("available"))
        )
        company.research_outcomes["_grounding"] = {
            **previous_grounding,
            "available": grounding_available,
            "historical_available": historical_available,
            "current_available": grounding_available,
            "source": "grounding_metadata" if grounding_available else "unavailable",
            "reason": None if grounding_available else grounding_unavailable_reason,
            "stages": sorted({*(previous_grounding.get("stages") or []), stage}),
            "url_count": len(grounding_urls),
            **grounding_shape,
        }
        if grounding_available and previous_grounding.get("unavailable_stages"):
            # Researched again and grounded this time: a later resume must not
            # buy it a third time.
            company.research_outcomes["_grounding"]["unavailable_stages"] = [
                s for s in previous_grounding["unavailable_stages"] if s != stage]

        grounding_rejections = _grounding_rejections(
            data, grounding_urls, grounding_supports, grounding_redirects,
            grounding_available=grounding_available,
        )
        grounding_invalid = bool(grounding_rejections)
        # ``_grounding`` is a response-level verdict from _grounding_rejections,
        # not a field. Keeping it inside rejected_fields made it look like a
        # rejected company field in metrics and summaries.
        response_grounding_reason = grounding_rejections.pop("_grounding", "")
        if grounding_invalid:
            if grounding_rejections:
                print(
                    f"  [WARN] Gemini response for {company.domain} had "
                    f"{len(grounding_rejections)} field(s) that failed grounding: "
                    + ", ".join(sorted(grounding_rejections))
                )
            existing_rejections = (
                company.research_outcomes.get("_grounding", {}).get("rejected_fields") or {}
            )
            company.research_outcomes["_grounding"] = {
                **company.research_outcomes.get("_grounding", {}),
                "rejected_fields": {**existing_rejections, **grounding_rejections},
            }
        if response_grounding_reason:
            grounding_state = dict(company.research_outcomes.get("_grounding") or {})
            grounding_state["unavailable_reason"] = response_grounding_reason
            stages = list(grounding_state.get("unavailable_stages") or [])
            if stage not in stages:
                stages.append(stage)
            grounding_state["unavailable_stages"] = stages
            company.research_outcomes["_grounding"] = grounding_state
        if fetched.get("trace"):
            company.research_outcomes[grounding_trace.KEY] = {
                **(company.research_outcomes.get(grounding_trace.KEY) or {}),
                stage: fetched["trace"],
            }
        _apply_firmographics(
            company, data, source="gemini_grounded_search", allowed_source_urls=grounding_urls,
            strict_response=True, grounding_supports=grounding_supports,
            grounding_redirects=grounding_redirects,
            grounding_available=grounding_available,
            searched_fields=set(stage_fields),
            stage=stage,
        )
        _merge_missing_response_keys(company, data, stage_fields)
        _record_stage_outcome(
            company, stage=stage, run_id=run_id,
            grounding_rejections=grounding_rejections,
            grounding_available=grounding_available,
            grounding_url_count=len(grounding_urls),
            grounding_shape=grounding_shape,
            stage_fields=stage_fields,
        )
        # What the provider found but could not be tied to a source is kept as
        # a labelled candidate, never as a fact (see csg/recovery.py).
        from .. import recovery
        recovery.capture_candidates(
            company, data, stage_fields, grounding_redirects, stage=stage,
        )
        # A value the model reported with a source URL is kept on the first
        # answer, labelled model_reported, instead of being asked about again.
        # Fields the company's own pages state (a skipped re-ask) stay candidates here,
        # so page recovery accepts them as page_verified rather than on the model's word.
        on_own_site = set(fetched.get("confirm_on_own_site") or ())
        recovery.accept_model_reported(
            company, data, tuple(f for f in stage_fields if f not in on_own_site), grounding_redirects)
        # The same rule one level down: a person grounding did not cover is kept
        # on the model's word when others in the same list were grounded.
        recovery.accept_unsupported_people(company, data, stage_fields, grounding_redirects)
        if changes:
            recency.apply_changes(
                company, changes, supports=grounding_supports, redirects=grounding_redirects)
        if fetched.get("first_answer"):
            _keep_first_answer(company, stage, stage_fields, data, changes, fetched["first_answer"])
        if response_grounding_reason and not recovery.MODEL_REPORTED_ENABLED:
            return _stage_result("ungrounded_response", attempts_used, set(grounding_rejections))
        if response_grounding_reason:
            # The answer arrived, only without provider grounding. It is finished
            # work: nothing in it is re-bought, re-asked or sent to review for that
            # alone. What it carried is accepted as model_reported or kept as a
            # candidate; the reason stays on the company's grounding record.
            grounding_state = dict(company.research_outcomes.get("_grounding") or {})
            grounding_state["unavailable_stages"] = [
                s for s in grounding_state.get("unavailable_stages") or [] if s != stage]
            answered = list(grounding_state.get("model_reported_stages") or [])
            if stage not in answered:
                answered.append(stage)
            grounding_state["model_reported_stages"] = answered
            company.research_outcomes["_grounding"] = grounding_state
        return _stage_result(None, attempts_used, set(grounding_rejections))

    except Exception as e:
        # Mirrors _fetch_stage's own outer handler: a bug in the apply path
        # (evidence validation, reconciliation of this stage's claims, ...)
        # must not cost the company what other stages already produced.
        from ..usage_tracker import classify_error
        reason = classify_error(e)
        print(
            f"  [WARN] {stage} research failed for {company.domain} "
            f"({reason}): {type(e).__name__}: {e}"
        )
        return _stage_result(
            reason if reason in (
                "connection_error", "timeout", "rate_limited", "quota_exhausted",
            ) else "request_error",
            fetched.get("attempts_used", 0), set(),
        )


def _keep_first_answer(
    company: Company, stage: str, stage_fields: tuple[str, ...], data: dict[str, Any],
    changes: Any, first: dict[str, Any],
) -> None:
    """Keep what only the first, ungrounded answer said, after its grounded retry.

    A field the retry did not get accepted (blank, or refused) is taken from the
    first answer by the ordinary ungrounded route (model_reported or candidate,
    never grounded), under the same judgement rules. A leader only the first
    answer named is held with their source. Where the retry's value is accepted
    and the first differs, the first is stored beside it.
    """
    from .. import recovery

    def is_accepted(outcome: Any) -> bool:
        return isinstance(outcome, dict) and outcome.get("status") in _STAGE_ACCEPTED_STATUSES

    original, redirects = first["data"], first["grounding_redirects"]
    first_changes: Any = None
    if stage in _FOLLOW_UP_STAGES and coverage.ENABLED:
        first_changes = original.get("recent_changes")
        original = _without_settled_fields(
            company, {k: v for k, v in original.items() if k != "recent_changes"}, stage_fields)

    # Fields to take from the first answer, each with the retry's refused answer if it gave one.
    open_fields: dict[str, Any] = {}
    for field in stage_fields:
        theirs = recovery._candidate_for(field, original, redirects)
        if theirs is None:
            continue
        ours = recovery._candidate_for(field, data, redirects)
        outcome = company.research_outcomes.get(field)
        if not is_accepted(outcome):
            open_fields[field] = dict(outcome) if ours is not None and isinstance(outcome, dict) else None
        elif ours is None or ours["value"] != theirs["value"]:
            outcome["first_answer"] = {
                **{k: theirs.get(k) for k in ("value", "source_url", "excerpt")},
                "verification": recovery.MODEL_REPORTED, "stage": stage,
            }

    if open_fields:
        _apply_firmographics(
            company, original, source="gemini_grounded_search", allowed_source_urls=set(),
            strict_response=True, grounding_supports={}, grounding_redirects=redirects,
            grounding_available=False, searched_fields=set(open_fields), stage=stage,
        )
        recovery.capture_candidates(company, original, tuple(open_fields), redirects, stage=stage)
        recovery.accept_model_reported(company, original, tuple(open_fields), redirects)
        for field, retried in open_fields.items():
            if retried is None or is_accepted(company.research_outcomes.get(field)):
                continue
            if recovery.holding():
                # Not decided yet: the first answer's value goes to the page check, and the
                # retry's refused one is stored beside it.
                held = recovery.registry(company).get(field)
                if isinstance(held, dict) and isinstance(retried.get("candidate"), dict):
                    held.setdefault("second_attempts", []).append(retried["candidate"])
                continue
            # The first answer fared no better: the retry's own answer stays on record.
            company.research_outcomes[field] = retried
            if isinstance(retried.get("candidate"), dict):
                recovery.registry(company)[field] = retried["candidate"]
    recovery.accept_unsupported_people(company, original, stage_fields, redirects)

    def subject(change: dict[str, Any]) -> tuple[Any, Any]:
        return change.get("type"), change.get("person") or change.get("statement")

    reported = {subject(c) for c in changes or [] if isinstance(c, dict)}
    if isinstance(first_changes, list):
        recency.apply_changes(company, [
            c for c in first_changes if isinstance(c, dict) and subject(c) not in reported
        ], redirects=redirects)


async def _enrich_stage(
    company: Company,
    stage: str,
    stage_fields: tuple[str, ...],
    prompt: str,
    *,
    pool: Any,
    run_id: Optional[str] = None,
    timeout_seconds: float = 180.0,
    late_grace_seconds: float | None = None,
) -> dict[str, Any]:
    """One grounded research call covering one field family: fetch then apply.

    Writes only this stage's field outcomes, so a later stage failing cannot
    cost the company what an earlier one already verified. Returns the call
    count, the failure reason (None on success) and the fields this response
    failed to ground. Used by the sequential pipeline; the parallel-stages
    path calls ``_fetch_stage``/``_apply_stage`` directly so several fetches
    can be in flight before any of them applies to ``company``.
    """
    fetched = await _fetch_stage(
        company, stage, stage_fields, prompt,
        pool=pool, run_id=run_id, timeout_seconds=timeout_seconds,
        late_grace_seconds=late_grace_seconds,
    )
    return _apply_stage(company, stage, stage_fields, fetched, run_id=run_id)

# --- staged research -------------------------------------------------------
# One mega-prompt meant a single provider hiccup cost the company all of its
# research for the run. Each stage is its own grounded call over one field
# family, so a later failure cannot undo what an earlier stage verified.
_STAGE_FIELDS: dict[str, tuple[str, ...]] = {
    "identity": (
        "official_website", "headquarters",
        "company_classification", "business_category",
    ) + research_fields.fields_for_stage("identity"),
    "financials": (
        "employee_range", "revenue", "funding", "industry",
    ) + research_fields.fields_for_stage("financials"),
    "profile": (
        "description", "services", "leadership", "hiring_service_fit",
    ) + research_fields.fields_for_stage("profile"),
    # Products, named customers, partners, news, initiatives and the challenges
    # the company states: what a staffing conversation is opened with.
    "market": research_fields.fields_for_stage("market"),
}
_STAGE_ORDER: tuple[str, ...] = ("identity", "financials", "profile", "market")
GAP_FILL_STAGE = "gap_fill"
# The follow-up about people, asked on its own so its searches are not shared
# with ownership, funding and the missing fields (csg/coverage.py).
PEOPLE_STAGE = "gap_people"
_FOLLOW_UP_STAGES = (PEOPLE_STAGE, GAP_FILL_STAGE)

# Inverted lookup: which staged family a field belongs to, so a call's field
# list can be checked for spanning more than one family (see
# ``_CROSS_FAMILY_RULE``). A depth field keeps the family of the stage it is
# registered under in ``_STAGE_FIELDS``.
_FIELD_FAMILY: dict[str, str] = {
    field: stage for stage, fields in _STAGE_FIELDS.items() for field in fields
}

# Feature flag: run identity/financials/profile's Gemini calls concurrently
# instead of one after another. Off by default -- the sequential pipeline is
# the proven path, and this is only to be enabled once a live benchmark (see
# the Phase 3 harness) shows no information-quality regression. Even enabled,
# only the network fetch overlaps; every stage's result is still applied to
# the company in fixed _STAGE_ORDER on the event loop thread (see
# enrich_company_firmographics), so a stage's writes never interleave with
# another's and financials/profile's depth-field applicability still sees
# identity's company_type/business_category exactly as it does sequentially.
PARALLEL_STAGES = os.environ.get("RESEARCH_PARALLEL_STAGES", "false").lower() not in {
    "0", "false", "no",
}

# Feature flag: the Phase 3.1 safer parallel prototype. Identity's fetch is
# always completed and applied before financials/profile are even launched
# (unlike PARALLEL_STAGES above, which lets all three race from the start),
# and financials/profile's prompts are rendered from a known-facts snapshot
# taken *after* identity has applied -- so Gemini's own prompt context is
# never stale, not just the local depth-field applicability check. Off by
# default and independent of PARALLEL_STAGES; the two flags are mutually
# exclusive paths, never combined.
SAFE_PARALLEL_STAGES = os.environ.get("RESEARCH_SAFE_PARALLEL_STAGES", "false").lower() not in {
    "0", "false", "no",
}

# Delay between launching financials' and profile's Gemini fetches once
# identity has applied, when SAFE_PARALLEL_STAGES is on. A conservative
# non-zero default spreads the two requests apart instead of firing them in
# the same instant, while still overlapping most of each call's latency.
# Configurable because the right value depends on the shared scheduler's
# live RPM headroom, which this code has no visibility into; it is not
# assumed to be optimal. This never bypasses gemini_queue's own reservation
# -- it only changes when _fetch_stage's prompt-rendering call -- and
# therefore its eventual gemini_queue._reserve() call -- is made.
SAFE_PARALLEL_STAGE_STAGGER_SECONDS = float(
    os.environ.get("RESEARCH_SAFE_PARALLEL_STAGE_STAGGER_SECONDS", "1.5"),
)


# A stage whose answer was lost in passing is asked again before the next one
# starts, so later stages can build on it. Rate and quota limits are the queue's
# to handle, and a request that was refused outright would be refused again.
STAGE_RETRIES = int(os.environ.get("RESEARCH_STAGE_RETRIES", "1"))
_RETRYABLE_STAGE_REASONS = frozenset({"timeout", "connection_error", "parse_error", "empty_response"})


def _stage_outcomes_intact(company: Company, stage: str) -> bool:
    """Whether the stage's own results are still on the company.

    A completed stage wrote an outcome for each of its fields. If those rows
    were reset to ``not_searched`` (the state every enrichment call stamps on
    fields it has not touched), the stage's output is gone and replaying its
    facts would only hide the loss; research it again instead.
    """
    outcomes = company.research_outcomes
    if stage == PEOPLE_STAGE:
        return bool(outcomes.get(coverage.PEOPLE_KEY))
    if stage == GAP_FILL_STAGE:
        # A follow-up that asked only about recent changes records no field
        # attempt; its own record shows it was asked.
        return bool(_gap_attempts(company) or outcomes.get(coverage.KEY))
    fields = _STAGE_FIELDS.get(stage, ())
    return bool(fields) and all(
        isinstance(outcomes.get(field), dict)
        and outcomes[field].get("status") not in (None, "not_searched")
        for field in fields
    )


def completed_enrichment_stages(company: Company) -> list[str]:
    """Stages an earlier attempt already paid for, in pipeline order.

    ``_write_enrichment_state`` records one ``stage_metrics`` entry per call,
    with a ``reason`` when the stage failed. Only a stage without a reason
    completed. A stage whose response arrived without provider grounding also
    completed, but nothing in it could be verified, so it is deliberately left
    out and researched again.

    "Completed" alone is not enough to reuse a stage. The metrics must have
    been written by the current ``ENRICH_REQUEST_VERSION`` (a new prompt,
    schema or field family makes the earlier answer stale) and the stage's
    own field outcomes must still be present on the company.
    """
    metrics = company.research_outcomes.get("_metrics") or {}
    if metrics.get("request_version") != ENRICH_REQUEST_VERSION:
        return []
    grounding = company.research_outcomes.get("_grounding") or {}
    ungrounded = set(grounding.get("unavailable_stages") or [])
    done = {
        item.get("stage")
        for item in (metrics.get("stage_metrics") or [])
        if isinstance(item, dict) and not item.get("reason")
    }
    return [
        stage for stage in (*_STAGE_ORDER, *_FOLLOW_UP_STAGES)
        if stage in done and stage not in ungrounded
        and _stage_outcomes_intact(company, stage)
    ]


# Only demoting fields earn the extra targeted call: a qualitative claim that
# failed validation is already recorded for a reviewer, and chasing it again
# spends a request without changing whether the company is trustworthy.
_GAP_FILL_FIELDS: tuple[str, ...] = (
    "official_website", "headquarters", "company_classification",
    "business_category", "employee_range", "revenue", "funding", "industry",
)
# The JSON key a field is requested under, when it is not the field name.
_STAGE_PROMPT_KEYS: dict[str, str] = {
    "company_classification": "company_type",
    "employee_range": "employee_count or employee_range",
}
_STAGE_ACCEPTED_STATUSES = frozenset({"accepted_and_mapped", "carried_forward"})


def _stage_scope_text(fields: tuple[str, ...]) -> str:
    """The exact field list for this request, stated in the prompt."""
    keys = [
        research_fields.prompt_label(field)
        if field in research_fields.DEPTH_FIELDS_BY_NAME
        else _STAGE_PROMPT_KEYS.get(field, field)
        for field in fields
    ]
    scope = (
        "Research and return ONLY these fields: " + ", ".join(keys) + "."
        " Omit every other key from the JSON object entirely -- do not send null"
        " placeholders for fields outside this list."
        " Every returned field needs its own <field>_source_url and a verbatim"
        " <field>_excerpt; a value without them is discarded."
    )
    if any(field in research_fields.DEPTH_FIELDS_BY_NAME for field in fields):
        scope += (
            " For the depth fields: return a short value, or a list for a list"
            " field, and never an estimate. Keep reported"
            " revenue, ARR, total funding, valuation and market capitalization"
            " as separate fields with the source's own currency and period"
            " wording. Omit a depth field that does not apply to this company."
        )
    lists = [
        field for field in fields
        if field == "leadership" or (
            (spec := research_fields.spec_for(field)) and spec.value_type in ("list_text", "people"))
    ]
    if lists:
        scope += (
            f" These are lists: {', '.join(lists)}. Return every item your sources support, each as its own"
            " entry, searching further when you have only one. Never add an item no source states."
        )
    return scope


# What the company's own site just stated, set by the enrichment that read it.
_site_context: contextvars.ContextVar[str] = contextvars.ContextVar("research_site_context", default="")
# Whether that read worked: a blocked site changes where the model should look.
_site_status: contextvars.ContextVar[str] = contextvars.ContextVar("research_site_status", default="")
# The pages themselves, for deciding whether a reply needs buying again (csg/cost_controls.py).
_site_pages_read: contextvars.ContextVar[tuple] = contextvars.ContextVar("research_site_pages", default=())
# Earlier findings a later stage can build its searches on.
_CARRIED_FACTS = ("trading_name", "parent_company", "founded_year", "founders", "total_funding", "funding_rounds",
                  "valuation", "products")


def _carried_findings(company: Company) -> list[str]:
    lines: list[str] = []
    for field in _CARRIED_FACTS:
        outcome = company.research_outcomes.get(field)
        if not isinstance(outcome, dict) or outcome.get("status") not in _STAGE_ACCEPTED_STATUSES:
            continue
        value = outcome.get("value")
        if value in (None, "", [], {}):
            continue
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        lines.append(f"- {field}: {text[:200]}")
    people = [recency._claim_of(item) for item in recency.leaders(company)][:12]
    if people:
        lines.append("- leaders found so far: "
                     + "; ".join(f"{p.get('name')} ({p.get('title')})" for p in people))
    return lines


def _stage_context(company: Company, stage: str, known: Optional[str] = None) -> str:
    """This stage's search instructions, then what is already known."""
    known = _known_facts_text(company) if known is None else known
    rules = (coverage.search_rules(company, stage, site_status=_site_status.get())
             if coverage.ENABLED else "")
    budget = cost_controls.search_budget_rule(stage)
    return "\n".join(part for part in (rules, budget, known) if part)


def _known_facts_text(company: Company) -> str:
    """Values an earlier stage verified, so this call does not re-earn them."""
    lines: list[str] = []
    for field, attribute in _PROVENANCE_OUTCOME_FIELDS.items():
        stored = getattr(company, attribute, None)
        value = getattr(stored, "value", None)
        if value in (None, "", [], {}):
            continue
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        lines.append(f"- {field}: {text[:160]}")
    for field in ("industry", "description"):
        value = getattr(company, field, None)
        if isinstance(value, str) and value.strip():
            lines.append(f"- {field}: {value.strip()[:160]}")
    if coverage.ENABLED:
        lines.extend(_carried_findings(company))
    verified = (
        "ALREADY VERIFIED IN THIS RUN (context only -- do not re-research or cite"
        " these; return only the fields in scope):\n" + "\n".join(lines)
    ) if lines else ""
    site = _site_context.get()
    return "\n".join(part for part in (verified, site) if part)


def _field_rules_text(fields: tuple[str, ...] | None) -> str:
    """Rules relevant to the fields in this call, deduplicated."""
    if not fields:
        # Un-scoped call: include every rule. A full, un-staged request
        # inherently spans every family, so the cross-family rule applies too.
        all_rules = list(dict.fromkeys(_FIELD_RULES.values()))
        all_rules.append(_FINANCIAL_RULE)
        all_rules.append(_CROSS_FAMILY_RULE)
        return "\n".join(all_rules)
    seen: set[str] = set()
    lines: list[str] = []
    has_financial = False
    families: set[str] = set()
    for field in fields:
        rule = _FIELD_RULES.get(field)
        if rule and rule not in seen:
            seen.add(rule)
            lines.append(rule)
        if field in _FINANCIAL_FIELDS:
            has_financial = True
        families.add(_FIELD_FAMILY.get(field, field))
    if has_financial and _FINANCIAL_RULE not in seen:
        lines.append(_FINANCIAL_RULE)
    if len(families) > 1:
        lines.append(_CROSS_FAMILY_RULE)
    return "\n".join(lines)


_EVIDENCE_CRITERIA = {
    "leadership": "company_leadership", "services": "company_services",
    "hiring_service_fit": "company_hiring_fit", "employee_range": "automatic_company_size",
    "industry": "company_industry", "description": "company_description",
    "business_category": "automatic_business_category",
}


def _core_schema(fields: tuple[str, ...] | None) -> str:
    """The response skeleton for the core fields this call owns, and no others."""
    if not fields:
        return ",\n".join(_CORE_SCHEMA.values())
    in_scope = set(fields)
    evidence = [f for f in _EVIDENCE_FIELDS_IN_SCHEMA if f in in_scope]
    names = [
        name for name in _CORE_SCHEMA
        if name in in_scope
        or (name == "research_evidence" and evidence)
        or (name == "classification_evidence" and "company_classification" in in_scope)
    ]
    text = ",\n".join(_CORE_SCHEMA[name] for name in names)
    if evidence:
        text = text.replace(
            "|".join(_EVIDENCE_FIELDS_IN_SCHEMA), "|".join(evidence),
        ).replace(
            "|".join(_EVIDENCE_CRITERIA[f] for f in _EVIDENCE_FIELDS_IN_SCHEMA),
            "|".join(_EVIDENCE_CRITERIA[f] for f in evidence),
        )
    return text


def _render_prompt(
    domain: str,
    name: str,
    fields: tuple[str, ...] | None = None,
    known_facts: str = "",
) -> str:
    """The research prompt limited to one field family."""
    scope = _stage_scope_text(fields) if fields else (
        "Research and return every field in the JSON object below."
    )
    core = _core_schema(fields)
    depth = research_fields.schema_lines(fields)
    if not core:
        depth = depth.lstrip(",\n")
    prompt = _PROMPT_TEMPLATE.format(
        domain=domain, name=name, stage_scope=scope, known_facts=known_facts,
        core_schema=core, depth_schema=depth,
        field_rules=_field_rules_text(fields),
    ).replace("exact supporting excerpt", "exact supporting excerpt (at most 25 words)")
    prompt = _apply_retry_rule(prompt)
    if os.environ.get("RESEARCH_COMPACT_ANSWERS", "").lower() in {"1", "true", "yes"}:
        # Grounded claims are validated against the provider's own support
        # segments and the model's *_excerpt copies are discarded, so asking
        # for them roughly doubles the answer (the two ungrounded Abnormal
        # profile replies were the two longest, 14-15k characters).
        prompt += (
            "\n- Compact answer (this OVERRIDES every earlier instruction to supply excerpts or"
            " evidence arrays; follow it where they disagree): do NOT include any key ending in"
            " _excerpt, and return research_evidence and classification_evidence as empty arrays"
            " (or omit them). Still give every field's *_source_url and its value. The FINDINGS"
            " sentence and its URL are the evidence. Keep each JSON value to the findings wording.\n"
        )
    return prompt


def _apply_retry_rule(prompt: str) -> str:
    line = next((text for text in _PROMPT_TEMPLATE.splitlines()
                 if text.startswith("- If your initial search for a field returns no results")), None)
    if line is None:
        return prompt
    # The template is formatted, so the line reads in the prompt as it does here.
    return prompt.replace(line, cost_controls.retry_rule(line))


def _render_gap_prompt(domain: str, name: str, fields: tuple[str, ...], context: str) -> str:
    """The follow-up prompt: the missing fields, plus dated recent changes."""
    scope = _stage_scope_text(fields) if fields else ""
    scope += " The recent_changes array is also in scope: every item needs its own source_url."
    body = ",\n".join(part for part in (
        _core_schema(fields) if fields else "",
        research_fields.schema_lines(fields).lstrip(",\n"),
        coverage.changes_schema(),
    ) if part)
    return _apply_retry_rule(_PROMPT_TEMPLATE.format(
        domain=domain, name=name, stage_scope=scope.strip(), known_facts=context,
        core_schema=body, depth_schema="", field_rules=_field_rules_text(fields) if fields else "",
    ).replace("exact supporting excerpt", "exact supporting excerpt (at most 25 words)"))


def _without_settled_fields(company: Company, data: dict[str, Any], asked: tuple[str, ...]) -> dict[str, Any]:
    """Drop anything the follow-up volunteered about a field already settled.

    Only a question it was asked may change a field: an unprompted second
    answer about an accepted one could otherwise replace or reject it.
    """
    settled = {
        field for field, outcome in company.research_outcomes.items()
        if not field.startswith("_") and field not in asked and isinstance(outcome, dict)
        and outcome.get("status") in _STAGE_ACCEPTED_STATUSES
    }
    keys: set[str] = set()
    for field in settled:
        names = {field, *_EVIDENCE_EXCERPT_ALIASES.get(field, ())}
        keys |= {f"{n}{suffix}" for n in names for suffix in ("", "_source_url", "_excerpt")}
    kept = {key: value for key, value in data.items() if key not in keys}
    for container in ("research_evidence", "classification_evidence"):
        if isinstance(kept.get(container), list):
            kept[container] = [
                item for item in kept[container]
                if not (isinstance(item, dict) and item.get("field") in settled)]
    return kept


def _merge_missing_response_keys(
    company: Company, data: dict[str, Any], stage_fields: tuple[str, ...],
) -> None:
    """Accumulate the keys *this stage* asked for and did not return.

    Only the stage's own keys may be counted: a staged response is not expected to carry
    the other stages' fields. The evidence containers are optional, and a size
    band may arrive as either employee_count or employee_range.
    """
    previous = set(
        (company.research_outcomes.get("_missing_response_fields") or {}).get("missing") or []
    )
    company.research_outcomes["_missing_response_fields"] = {
        "missing": sorted(previous | set(_stage_missing_keys(data, stage_fields))),
    }


def _stage_missing_keys(data: dict[str, Any], fields: tuple[str, ...]) -> list[str]:
    """Response keys this stage was asked for and did not return.

    Only the stage's own keys count: a staged response is not expected to carry
    the other stages' fields. The evidence containers are optional, and a size
    band may arrive as either employee_count or employee_range.
    """
    missing: set[str] = set()
    for field in fields:
        if field == "employee_range":
            if "employee_range" not in data and "employee_count" not in data:
                missing.add("employee_range")
            continue
        base = _STAGE_PROMPT_KEYS.get(field, field).split(" ")[0]
        for key in (base, f"{base}_source_url", f"{base}_excerpt"):
            if key in _REQUIRED_RESPONSE_KEYS and key not in data:
                missing.add(key)
    return sorted(missing)


def _stage_result(
    reason: Optional[str], calls: int, rejected: set[str],
) -> dict[str, Any]:
    return {"reason": reason, "calls": calls, "rejected": set(rejected)}


# Targeted gap investigation is a bounded, persisted extra step: at most one
# provider call per company (the approved fourth call), asking about at most
# this many fields, and never re-asking a field that was already attempted.
RESEARCH_GAP_CALL_BUDGET = 1
# No second question. A field the provider searched for and reported absent is
# ``searched_but_not_found`` and final; the one gap call above asks only about
# fields the provider never answered.
RESEARCH_GAP_RECOVERY_CALLS = 0
RESEARCH_GAP_FIELD_LIMIT = 8
RESEARCH_GAP_MAX_ATTEMPTS = 1


def _gap_attempts(company: Company) -> dict[str, dict[str, Any]]:
    """Persisted record of targeted questions already spent on each field."""
    attempts = company.research_outcomes.get("_gap_attempts")
    return attempts if isinstance(attempts, dict) else {}


def _gap_questions_text(fields: tuple[str, ...]) -> str:
    """Focused, one-per-field questions for the targeted call."""
    if not fields:
        return ""
    lines = [f"- {research_fields.question_for(field)}" for field in fields]
    return (
        "TARGETED GAP INVESTIGATION -- these fields are still unverified. Ask"
        " one focused question each and answer only from a source that states"
        " it, with the URL and an exact excerpt:\n" + "\n".join(lines) + "\n\n"
    )


# Ordered by what a staffing pitch needs first: who to contact, who owns the
# company, and what it is hiring for. Other depth fields use leftover slots.
_PRIORITY_DEPTH_FIELDS: tuple[str, ...] = (
    "leadership", "parent_company", "hiring_trends", "technology_stack",
)


#  Half the budget is reserved for the priority fields so an
# all-8-core-unresolved company still gets them considered -- otherwise the
# uncapped core-field pass below would alone exhaust the 8-field limit before
# any depth field is ever tried. Reserving, not reordering, keeps core fields
# from being permanently starved in turn: whatever the priority reservation
# does not use still falls to core fields first, in their existing order.
# Core profile facts the profile stage was asked for. When that whole stage came
# back without search grounding they are unanswered, not rejected, and they count
# toward core coverage, so the one gap call asks for them before it spends slots
# on optional depth fields.
_LOST_PROFILE_FIELDS: tuple[str, ...] = ("description", "services", "hiring_service_fit")

_GAP_FILL_PRIORITY_RESERVED_SLOTS = min(
    len(_PRIORITY_DEPTH_FIELDS), RESEARCH_GAP_FIELD_LIMIT // 2,
)


# Statuses that mean an answer was owed and never arrived (the key was omitted, or
# the stage did not run): the only fields the gap call asks about. A field with no
# recorded outcome is in the same position. "searched_but_not_found" is a finished
# answer, and a rejected value is kept as a candidate or a model_reported value:
# neither is asked about again.
_LOST_STATUSES = frozenset({"not_returned", "not_searched"})


def _gap_fill_fields(company: Company, *, lost_only: bool = False) -> tuple[str, ...]:
    """Demoting fields and priority depth fields share the call budget.

    Up to ``_GAP_FILL_PRIORITY_RESERVED_SLOTS`` slots are reserved for the
    four high-value intelligence fields (founders, technology_stack,
    growth_signals, hiring_trends) before core fields are considered, so they
    are never crowded out even when every core field is simultaneously
    unresolved. Unresolved core demoting fields still fill the rest of the
    budget, in their existing order -- they decide whether a reviewer can
    trust the row, so they are never dropped entirely, only capped alongside
    the reservation. Any slots neither group needs go to the other group
    (core first, then registry-order depth fields), so the budget is never
    wasted. A field that was already the subject of a targeted question is
    not asked again -- that is what makes an interrupted run resumable
    instead of repetitive.
    """
    attempts = _gap_attempts(company)
    settled = {*_STAGE_ACCEPTED_STATUSES, research_fields.NOT_APPLICABLE}

    def _eligible(name: str) -> bool:
        outcome = company.research_outcomes.get(name)
        outcome = outcome if isinstance(outcome, dict) else {}
        if outcome.get("status") in settled:
            return False
        if outcome.get("status") is not None and outcome.get("status") not in _LOST_STATUSES:
            return False   # answered: found, not found, rejected, or a discovery hint
        if outcome.get("reground"):
            return False   # already asked again, independently (csg/reground.py)
        spent = attempts.get(name) or {}
        return int(spent.get("attempts") or 0) < RESEARCH_GAP_MAX_ATTEMPTS

    unanswered_stages = set((company.research_outcomes.get("_grounding") or {}).get("unavailable_stages") or [])
    lost_profile = [
        field for field in _LOST_PROFILE_FIELDS
        if "profile" in unanswered_stages and _eligible(field)
    ]
    eligible_core = [field for field in _GAP_FILL_FIELDS if _eligible(field)]
    eligible_priority = [field for field in _PRIORITY_DEPTH_FIELDS if _eligible(field)]

    gaps: list[str] = []
    seen: set[str] = set()

    def _take(names: Iterable[str]) -> None:
        for name in names:
            if len(gaps) >= RESEARCH_GAP_FIELD_LIMIT:
                return
            if name in seen:
                continue
            gaps.append(name)
            seen.add(name)

    # Reserve slots for priority depth fields first, bounded by the
    # reservation so core fields still get at least the remaining half.
    reserved = min(_GAP_FILL_PRIORITY_RESERVED_SLOTS, len(eligible_priority))
    _take(eligible_priority[:reserved])
    _take(lost_profile)
    # Core fields take the rest of the budget, in their existing order.
    _take(eligible_core)
    # Backfill any still-unused slots: remaining priority fields first, then
    # registry-order depth fields, so nothing is left on the table.
    _take(eligible_priority)
    _take(spec.name for spec in research_fields.DEPTH_FIELD_SPECS if _eligible(spec.name))

    return tuple(gaps[:RESEARCH_GAP_FIELD_LIMIT])


def _record_gap_attempt(company: Company, fields: tuple[str, ...]) -> None:
    """Persist the attempt before the call, so a crash cannot repeat it."""
    if not fields:
        return
    attempts = dict(_gap_attempts(company))
    now = _utc_now_iso()
    for field in fields:
        spent = dict(attempts.get(field) or {})
        spent["attempts"] = int(spent.get("attempts") or 0) + 1
        spent["last_attempt_at"] = now
        spent["last_status"] = "in_flight"
        attempts[field] = spent
    company.research_outcomes["_gap_attempts"] = attempts


def _record_gap_results(
    company: Company, fields: tuple[str, ...], *, completed: bool = True,
) -> None:
    """Record what the targeted call actually decided for each field.

    A call that never completed (transport failure, quota, timeout) did no
    work, so its attempt is released: the field stays eligible on the next run
    instead of being permanently skipped for a question nobody answered.
    """
    attempts = dict(_gap_attempts(company))
    for field in fields:
        outcome = company.research_outcomes.get(field)
        status = outcome.get("status") if isinstance(outcome, dict) else "unknown"
        spent = dict(attempts.get(field) or {})
        if completed:
            if status in _LOST_STATUSES and isinstance(outcome, dict):
                # Asked once and still no answer: that is the finding. It is final,
                # not a gap to ask about again on the next run.
                outcome["status"] = "searched_but_not_found"
                outcome["reason"] = "Gemini returned no reliable information after one targeted question"
                outcome["reason_code"] = _rejection_code(outcome["reason"])
                status = outcome["status"]
            spent["last_status"] = status
            spent["last_result_at"] = _utc_now_iso()
        else:
            spent["attempts"] = 0
            spent["last_status"] = "not_completed"
            spent["last_result_at"] = _utc_now_iso()
        attempts[field] = spent
    if attempts:
        company.research_outcomes["_gap_attempts"] = attempts


def _apply_grounding_demotion(company: Company, summary: dict[str, Any]) -> dict[str, Any]:
    """Carry a rejected demoting claim into the summary's review verdict."""
    rejected = (company.research_outcomes.get("_grounding") or {}).get("rejected_fields") or {}
    review = summary.setdefault("review_fields", {})
    demoting = sorted(
        field for field in rejected
        if field not in _NON_BLOCKING_REVIEW_FIELDS and field in review
    )
    if demoting:
        summary["status"] = "needs_review"
    if rejected:
        summary["grounding_rejected_fields"] = dict(rejected)
    return summary


def _depth_field_diagnostics(
    company: Company, fields: tuple[str, ...] | Iterable[str],
) -> dict[str, list[str]]:
    """Accepted/rejected/missing depth fields this call was in scope for.

    Diagnostic only: depth fields already write their own
    ``company.research_outcomes[field]`` status (see ``research_fields``'s
    module docstring); this only reads that status back out, the same way
    core fields are already summarized, so a depth field stops being invisible
    in ``gemini_stage_outcomes``/``gemini_enrichment_outcomes``.
    """
    depth_fields = [f for f in fields if f in research_fields.DEPTH_FIELDS_BY_NAME]
    accepted: list[str] = []
    rejected: list[str] = []
    missing: list[str] = []
    not_applicable: list[str] = []
    for field in sorted(depth_fields):
        status = (company.research_outcomes.get(field) or {}).get("status")
        if status == research_fields.ACCEPTED:
            accepted.append(field)
        elif status == research_fields.REJECTED:
            rejected.append(field)
        elif status == research_fields.NOT_APPLICABLE:
            not_applicable.append(field)
        else:
            missing.append(field)
    return {
        "depth_accepted_fields": accepted,
        "depth_rejected_fields": rejected,
        "depth_missing_fields": missing,
        "depth_not_applicable_fields": not_applicable,
    }


def _record_stage_outcome(
    company: Company,
    *,
    stage: str,
    run_id: Optional[str],
    grounding_rejections: dict[str, str],
    grounding_available: bool,
    grounding_url_count: int,
    grounding_shape: dict[str, Any],
    stage_fields: tuple[str, ...] = (),
) -> None:
    """Persist what one stage decided, with its own reason codes."""
    accepted = sorted(
        field for field in _FIELD_CRITERIA
        if company.research_outcomes.get(field, {}).get("status") == "accepted_and_mapped"
    )
    rejected = sorted(
        field for field in _FIELD_CRITERIA
        if company.research_outcomes.get(field, {}).get("status") == "found_but_rejected"
    )
    missing = sorted(
        field for field in _FIELD_CRITERIA
        if company.research_outcomes.get(field, {}).get("status") in {
            "not_returned", "searched_but_not_found", "not_searched",
        }
    )
    log_event(
        "gemini_stage_outcomes", domain=company.domain, run_id=run_id,
        stage=stage, accepted_fields=accepted, rejected_fields=rejected,
        missing_fields=missing,
        rejected_reason_codes={
            field: company.research_outcomes.get(field, {}).get("reason_code")
            for field in rejected
        },
        grounding_url_count=grounding_url_count,
        grounding_available=grounding_available,
        stage_grounding_rejections=sorted(grounding_rejections),
        **_depth_field_diagnostics(company, stage_fields),
        **grounding_shape,
    )


def _log_enrichment_outcomes(
    company: Company,
    *,
    run_id: Optional[str],
    stages: list[str],
    calls: int,
) -> None:
    """One aggregate outcome event per company, alongside the per-stage ones."""
    grounding = company.research_outcomes.get("_grounding") or {}
    summary = company.research_outcomes.get("_summary") or {}
    accepted = sorted(
        field for field in _FIELD_CRITERIA
        if company.research_outcomes.get(field, {}).get("status") == "accepted_and_mapped"
    )
    rejected = sorted(
        field for field in _FIELD_CRITERIA
        if company.research_outcomes.get(field, {}).get("status") == "found_but_rejected"
    )
    missing = sorted(
        field for field in _FIELD_CRITERIA
        if company.research_outcomes.get(field, {}).get("status") in {
            "not_returned", "searched_but_not_found", "not_searched",
        }
    )
    field_diagnostics = {
        field: {
            "status": (
                "accepted" if outcome.get("status") == "accepted_and_mapped" else
                "rejected" if outcome.get("status") == "found_but_rejected" else "missing"
            ),
            "reason": outcome.get("reason"),
            "reason_code": outcome.get("reason_code"),
        }
        for field in _FIELD_CRITERIA
        if isinstance((outcome := company.research_outcomes.get(field)), dict)
    }
    # Depth fields get their own entries in the same field_outcomes map (not
    # applicable fields excluded -- they are not a research gap), and their
    # own summary lists, mirroring the core-field ones above.
    for field in research_fields.DEPTH_FIELD_NAMES:
        outcome = company.research_outcomes.get(field)
        if not isinstance(outcome, dict):
            continue
        status = outcome.get("status")
        if status == research_fields.NOT_APPLICABLE:
            continue
        field_diagnostics[field] = {
            "status": (
                "accepted" if status == research_fields.ACCEPTED else
                "rejected" if status == research_fields.REJECTED else "missing"
            ),
            "reason": outcome.get("reason"),
            "reason_code": outcome.get("reason_code"),
        }
    depth_summary = _depth_field_diagnostics(company, research_fields.DEPTH_FIELD_NAMES)
    log_event(
        "gemini_enrichment_outcomes", domain=company.domain, run_id=run_id,
        status=summary.get("status"),
        grounding_rejected=bool(grounding.get("rejected_fields")),
        accepted_fields=accepted, rejected_fields=rejected, missing_fields=missing,
        field_outcomes=field_diagnostics,
        **depth_summary,
        grounding_url_count=grounding.get("url_count", 0),
        grounding_available=bool(grounding.get("available")),
        research_stages=list(stages), provider_calls=calls,
        provider={"name": _GEMINI_MODEL},
    )


def _write_enrichment_state(
    company: Company,
    *,
    stages: list[str],
    calls: int,
    elapsed_ms: int,
    failures: dict[str, str],
    stage_metrics: Optional[list[dict[str, Any]]] = None,
    gap_attempts: Optional[dict[str, Any]] = None,
    resumed_stages: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Persist the company's summary after every stage.

    Written per stage rather than once at the end: if the next stage hits the
    provider and raises, what already succeeded is still on the record.
    """
    summary = _apply_grounding_demotion(company, enrichment_completeness(company))
    summary["research_stages"] = list(stages)
    if failures:
        summary["stage_failures"] = dict(failures)
    if resumed_stages:
        summary["resumed_stages"] = list(resumed_stages)
    rejected = summary.get("grounding_rejected_fields") or {}
    metrics: dict[str, Any] = {
        "provider": "gemini",
        "model": _GEMINI_MODEL,
        "provider_calls": calls,
        "stages": len(stages),
        "elapsed_ms": elapsed_ms,
        "grounding_rejected_fields": sorted(rejected),
        "request_version": ENRICH_REQUEST_VERSION,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    if stage_metrics is not None:
        metrics["stage_metrics"] = list(stage_metrics)
    if resumed_stages:
        metrics["resumed_stages"] = list(resumed_stages)
    if gap_attempts is not None:
        metrics["gap_attempts"] = dict(gap_attempts)
    company.research_outcomes["_metrics"] = metrics
    company.research_outcomes["_summary"] = summary
    return summary


async def _read_own_site(company: Company) -> list[Any]:
    """Crawl the company's own site before any model call.

    The pages are kept for confirming rejected claims, a summary of what they
    state goes into the prompts as aiming context, and the crawl is handed to
    the profiling pass that follows so the site is fetched once.
    """
    try:
        from . import site_profile
        from .. import claim_matching
        read = await site_profile.read_site(company)
        if read is None:
            return []
        _site_status.set(str(read.metadata.get("status") or ""))
        if pipeline_v2.enabled():
            try:
                report = await rendered_pages.complete(read)
            except Exception as exc:  # a browser fault never costs the pages already read
                print(f"  [WARN] pages of {company.domain} could not be drawn: {type(exc).__name__}: {exc}")
            else:
                company.research_outcomes["_site_render"] = report
        site_profile.stash_read(company.domain, read)
        context = site_profile.prompt_context(company, read)
        if context:
            _site_context.set(context)
        return [claim_matching.read_document(page.url, page.body, truncated=page.truncated)
                for page in read.pages if page.body]
    except Exception as exc:  # an unreadable site never costs the research
        print(f"  [WARN] official site could not be read for {company.domain}: {type(exc).__name__}: {exc}")
        return []


async def enrich_company_firmographics(
    company: Company,
    run_id: Optional[str] = None,
    timeout_seconds: float = 180.0,
    late_grace_seconds: float | None = None,
    resume_stages: Optional[Iterable[str]] = None,
    stage_callback: Optional[Callable[[str, Optional[str]], None]] = None,
) -> Optional[str]:
    """Enrich a company with real firmographic data via staged Gemini calls.

    Gemini is the sole external AI/research provider. Its adaptive queue and
    retry/backoff handling classify failures by RPM, TPM, daily quota, monthly
    quota, or temporary capacity. Quota-blocked jobs remain persistent and can
    be resumed manually.

    Research runs as ordered field families (identity -> financials -> profile)
    plus one targeted gap-fill call only when a demoting field is still
    unverified. A stage that fails keeps every earlier stage's facts, and the
    summary is written after each stage, so a partial failure is resumable
    instead of costing the whole company.

    ``resume_stages`` names stages an earlier attempt completed (see
    ``completed_enrichment_stages``): they are not called again, their facts
    and metrics are kept, and only the stage that stopped the earlier attempt
    -- plus everything after it -- is researched. ``stage_callback`` is called
    after every stage with ``(stage, reason)`` so the caller can checkpoint
    progress mid-pipeline instead of only once the company finishes.

    Returns the first stage failure reason, or None when every stage completed.
    """
    _mark_research_not_searched(
        company, "provider call has not returned usable research results",
    )
    # Who the company is, before any source is graded: one read of its home page.
    await resolve_identity(company)
    _site_context.set("")
    _site_status.set("")
    site_documents: list[Any] = []
    if SITE_FIRST or pipeline_v2.enabled():
        site_documents = await _read_own_site(company)
    _site_pages_read.set(tuple(site_documents))
    from .. import recovery as _recovery
    _recovery.hold_model_reported(PAGE_RECOVERY and cost_controls.enabled(cost_controls.PAGE_FIRST))
    # Response-schema gaps are diagnostics of *this* run: a previous run's list
    # must not be inherited (it may predate stage-scoped key accounting).
    company.research_outcomes.pop("_missing_response_fields", None)
    started = _time.monotonic()
    pool = GeminiKeyPool.from_env()
    if not pool:
        return "no_api_key"

    calls = 0
    stages_run: list[str] = []
    stage_metrics: list[dict[str, Any]] = []
    failures: dict[str, str] = {}
    first_failure: Optional[str] = None
    name = company.name or company.domain.split(".")[0]
    v2 = pipeline_v2.enabled()
    order = (*_STAGE_ORDER, *_FOLLOW_UP_STAGES, *(pipeline_v2.STAGES if v2 else ()))
    resumed = {stage for stage in (resume_stages or ()) if stage in order}
    # A refresh of stored research asks only for what is out of date, stage by stage (csg/refresh.py).
    refreshing = set(refresh.pending(company))
    if refreshing:
        resumed |= {stage for stage in _STAGE_ORDER if not refreshing.intersection(_STAGE_FIELDS[stage])}
    if v2:
        resumed = set()   # this path keeps its own record of finished requests
    # Metrics of the attempt being resumed: a reused stage keeps the calls and
    # time it actually spent then, so the record still adds up.
    previous_stage_metrics = {
        item["stage"]: item
        for item in ((company.research_outcomes.get("_metrics") or {}).get("stage_metrics") or [])
        if isinstance(item, dict) and item.get("stage")
    }

    def _record_stage_result(stage: str, result: dict[str, Any], stage_started: float) -> bool:
        nonlocal calls, first_failure
        calls += result["calls"]
        stages_run.append(stage)
        stage_metrics.append({
            "stage": stage,
            "calls": result["calls"],
            "reason": result["reason"],
            "elapsed_ms": int((_time.monotonic() - stage_started) * 1000),
            **{k: result[k] for k in ("replies", "retry_error") if result.get(k)},
        })
        if result["reason"]:
            failures[stage] = result["reason"]
            first_failure = first_failure or result["reason"]
        summary = _write_enrichment_state(
            company, stages=stages_run, calls=calls,
            elapsed_ms=int((_time.monotonic() - started) * 1000),
            failures=failures,
            stage_metrics=stage_metrics,
            gap_attempts=_gap_attempts(company),
            resumed_stages=[stage for stage in order if stage in resumed],
        )
        if result["reason"]:
            print(
                f"  [WARN] {stage} research for {company.domain} stopped after "
                f"{result['reason']}; keeping {summary['counts']['verified']} "
                f"verified field(s) from earlier stages"
            )
        if stage_callback:
            stage_callback(stage, result["reason"])
        journal = reply_journal.current()
        if journal:
            journal.settle(stage)  # only after the stage itself is saved
        return result["reason"] is None

    async def recover(stage: str) -> None:
        """Confirm what the last reply found but could not ground, on its own pages."""
        if not PAGE_RECOVERY:
            return
        from .. import recovery
        try:
            from .. import recovery
            await recovery.recover_candidates(
                company, run_id=run_id, stage=stage, documents=site_documents)
        except Exception as exc:  # a page that cannot be read never costs the stage
            print(f"  [WARN] page verification for {company.domain} stopped: {type(exc).__name__}: {exc}")
        finally:
            recovery.release_model_reported(company)

    async def run_stage(stage: str, fields: tuple[str, ...]) -> bool:
        stage_started = _time.monotonic()
        context = _stage_context(company, stage)
        if stage == GAP_FILL_STAGE:
            context = _gap_questions_text(fields) + context
        prompt = _render_prompt(company.domain, name, fields, context)

        async def ask() -> dict[str, Any]:
            return await _enrich_stage(
                company, stage, fields, prompt,
                pool=pool, run_id=run_id,
                timeout_seconds=timeout_seconds,
                late_grace_seconds=late_grace_seconds,
            )

        result = await ask_with_retry(stage, ask)
        await recover(stage)
        return _record_stage_result(stage, result, stage_started)

    async def ask_with_retry(
        stage: str, ask: Callable[[], Awaitable[dict[str, Any]]], *, deadline_only: bool = False,
    ) -> dict[str, Any]:
        """Ask, and ask once more when the answer was lost in passing.

        A request Google ended at its own deadline is repeated once at most, however many
        retries are configured: each one can take ten minutes and may be billed.
        ``deadline_only`` is for a stage whose other failures are not worth a second request."""
        with operation():   # re-asks share one request id and count up
            result = await ask()
            deadline_retried = False
            for _retry in range(STAGE_RETRIES):
                deadline = bool(result.get("deadline_exceeded"))
                if (result["reason"] not in _RETRYABLE_STAGE_REASONS
                        or (deadline_only and not deadline) or (deadline and deadline_retried)):
                    break
                deadline_retried = deadline_retried or deadline
                journal = reply_journal.current()
                if journal:
                    journal.settle(stage)  # an unusable saved reply must not be read again
                log_event("research_stage_retry", domain=company.domain, run_id=run_id,
                          stage=stage, reason=result["reason"], deadline_exceeded=deadline)
                print(f"  [WARN] {stage} research for {company.domain} got {result['reason']}; asking once more")
                repeating("deadline_exceeded" if deadline else "stage_retry")
                again = await ask()
                result = {**again, "calls": result["calls"] + again["calls"]}
            return result

    async def _await_batch_cancelling_on_failure(tasks: list[asyncio.Task]) -> None:
        """Await a batch of concurrent stage fetches, but stop early once the
        whole batch is already known to be pointless to continue.

        A stage's own content failure (a bad response, a connection error)
        is deliberately isolated from its sibling -- financials failing
        must never stop profile from finishing and being applied, exactly
        as the sequential pipeline and the original ``PARALLEL_STAGES``
        path both guarantee (see ``test_safe_parallel_failure_isolation``).
        So an ordinary exception on one task is *not* a reason to cancel
        the other.

        ``GeminiQuotaBlocked``/``GeminiRetryLater`` are different: they are
        pool-level signals that the shared key pool itself is exhausted or
        must back off, not a per-stage content failure. Once one task hits
        either, every other stage is just as unable to proceed, so
        whichever sibling is still pending is cancelled and awaited here
        instead of being left making its own Gemini request in the
        background for an outcome that is already decided.
        """
        remaining = set(tasks)
        while remaining:
            done, remaining = await asyncio.wait(remaining, return_when=asyncio.FIRST_COMPLETED)
            pool_blocked = any(
                not task.cancelled()
                and isinstance(task.exception(), (GeminiQuotaBlocked, GeminiRetryLater))
                for task in done
            )
            if pool_blocked and remaining:
                for task in remaining:
                    task.cancel()
                await asyncio.wait(remaining)
                remaining = set()

    def _resolve_stage_tasks(
        tasks: dict[str, asyncio.Task],
        order: list[str],
        by_stage: dict[str, tuple[str, ...]],
        stage_started: float,
    ) -> BaseException | None:
        """Apply every task that actually succeeded, in deterministic order.

        Every task in ``tasks`` is assumed already settled (done or
        cancelled) by the time this runs -- callers await the batch with
        ``_await_batch_cancelling_on_failure`` first. A real (non-quota)
        failure on one stage must never discard another stage's
        already-successful result, so this walks ``order`` once, in
        ``_STAGE_ORDER``, applying every successful result and remembering
        only the *first* real exception to re-raise -- after every success
        has already been applied, never before. A cancelled task (the
        sibling of a hard failure, torn down above) is simply skipped, the
        same as it was before this fix.
        """
        first_real_exc: BaseException | None = None
        first_quota_exc: BaseException | None = None
        for stage in order:
            task = tasks[stage]
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                if isinstance(exc, (GeminiQuotaBlocked, GeminiRetryLater)):
                    first_quota_exc = first_quota_exc or exc
                elif first_real_exc is None:
                    first_real_exc = exc
                continue
            result = _apply_stage(company, stage, by_stage[stage], task.result(), run_id=run_id)
            _record_stage_result(stage, result, stage_started)
        return first_real_exc or first_quota_exc

    async def run_identity_financials_profile_in_parallel(
        stages: list[tuple[str, tuple[str, ...]]],
    ) -> None:
        """Fetch several stages' Gemini calls concurrently, apply in order.

        ``_known_facts_text`` is snapshotted once, before any fetch starts,
        so every concurrent stage prompts from the same known-facts text
        identity would have left behind had it already run -- exactly the
        facts on ``company`` at the moment this function is entered, no
        more. Each fetch is a pure network call (see ``_fetch_stage``): none
        of them touches ``company``. Only after every fetch has settled are
        the results applied, one at a time in ``_STAGE_ORDER``, which is
        what keeps financials/profile's depth-field applicability checks
        seeing identity's company_type/business_category exactly as they
        would if identity had run first and finished before financials
        started.

        ``GeminiQuotaBlocked``/``GeminiRetryLater`` are pool-level signals --
        the shared key pool itself is exhausted or must back off -- not a
        per-stage content failure, so they are never worth paying for twice.
        The first stage's fetch therefore runs alone and is awaited before
        any other stage's fetch is even started: if it hits one of these,
        the remaining stages' fetches are never made at all, exactly as the
        sequential pipeline would also never have called financials/profile
        after identity hit this same exception. Only once the first stage's
        fetch has cleared this check do the rest proceed concurrently.
        """
        context = _known_facts_text(company)
        prompts = {
            stage: _render_prompt(company.domain, name, fields, _stage_context(company, stage, context))
            for stage, fields in stages
        }
        stage_started = _time.monotonic()
        # The first stage's fetch is awaited to completion by itself first,
        # before any other stage's call is made. If the shared key pool is
        # already exhausted or must back off, this is where it shows up,
        # and this function stops right here -- the pool is asked exactly
        # once, matching what the sequential pipeline would have done (it
        # never calls financials/profile after identity hits this same
        # exception either). Only once the first stage's fetch has cleared
        # this check do the remaining stages' fetches start, concurrently
        # with each other.
        first_stage, first_fields = stages[0]
        rest = stages[1:]
        tasks: dict[str, asyncio.Task] = {}
        pending_raise: BaseException | None = None
        first_task = asyncio.ensure_future(
            _fetch_stage(
                company, first_stage, first_fields, prompts[first_stage],
                pool=pool, run_id=run_id,
                timeout_seconds=timeout_seconds,
                late_grace_seconds=late_grace_seconds,
            ),
        )
        tasks[first_stage] = first_task
        try:
            await first_task
        except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
            pending_raise = exc
        except Exception:
            pass
        if pending_raise is None:
            for stage, fields in rest:
                tasks[stage] = asyncio.ensure_future(
                    _fetch_stage(
                        company, stage, fields, prompts[stage],
                        pool=pool, run_id=run_id,
                        timeout_seconds=timeout_seconds,
                        late_grace_seconds=late_grace_seconds,
                    ),
                )
            if rest:
                await _await_batch_cancelling_on_failure([tasks[stage] for stage, _ in rest])
        # Identity itself is resolved and applied here, outside the shared
        # resolver below, since (unlike the "rest") it never runs alongside
        # a sibling -- it is either the only task in ``tasks`` (when
        # ``pending_raise`` short-circuited "rest" entirely) or already
        # ``done()`` by the time "rest" is awaited above, so there is never
        # anything to cancel for it.
        by_stage = dict(stages)
        if not tasks[first_stage].cancelled() and tasks[first_stage].exception() is None:
            result = _apply_stage(
                company, first_stage, first_fields, tasks[first_stage].result(), run_id=run_id,
            )
            _record_stage_result(first_stage, result, stage_started)
        # ``rest``'s tasks were never created (and never added to ``tasks``)
        # when identity's own quota/retry-later signal short-circuited the
        # block above -- resolving them would be a KeyError, not just a
        # no-op, so this must check the actual short-circuit flag, not just
        # whether ``rest`` is non-empty.
        if pending_raise is None:
            rest_order = [stage for stage, _ in rest]
            rest_exc = _resolve_stage_tasks(tasks, rest_order, by_stage, stage_started)
            pending_raise = rest_exc
        if pending_raise is not None:
            raise pending_raise

    async def run_safe_parallel_stages(
        stages: list[tuple[str, tuple[str, ...]]],
    ) -> None:
        """Phase 3.1: identity first, then financials/profile overlapped.

        Unlike ``run_identity_financials_profile_in_parallel``, identity's
        fetch is not just awaited alone first -- its result is *applied* to
        ``company`` before financials or profile's prompts are even
        rendered. That keeps two things true at once: financials/profile's
        depth-field applicability (already correct in the other parallel
        path, since it is judged at apply-time) *and* the actual prompt text
        each stage sends to Gemini both see identity's resolved
        company_type/business_category/headquarters -- exactly as the
        sequential pipeline's prompts do.

        If ``stages`` has no entry for "identity" (e.g. it was already
        resumed from an earlier attempt and is not in ``pending_stages``),
        this skips straight to the overlapped financials/profile fetch using
        whatever known facts are already on ``company``.

        financials and profile still overlap each other, not run fully
        sequentially, but their launches are spread apart by
        ``SAFE_PARALLEL_STAGE_STAGGER_SECONDS`` instead of firing in the
        same instant -- a live benchmark (Phase 3) measured a sharp rise in
        ungrounded Gemini responses when stages were launched as a true
        burst. The stagger only delays *when* ``_fetch_stage`` is called
        (and therefore when it makes its own ``gemini_queue._reserve()``
        call); it never reads ``gemini_queue`` state directly and never
        skips or shortcuts a reservation.

        ``GeminiQuotaBlocked``/``GeminiRetryLater`` during identity's own
        fetch stop this function immediately, exactly as the other parallel
        path and the sequential pipeline both do -- financials/profile are
        never even started in that case.
        """
        by_stage = dict(stages)
        order = [stage for stage in _STAGE_ORDER if stage in by_stage]

        if "identity" in by_stage:
            fields = by_stage["identity"]
            await run_stage("identity", fields)
            order = [stage for stage in order if stage != "identity"]

        if not order:
            return

        stage_started = _time.monotonic()
        tasks: dict[str, asyncio.Task] = {}
        for position, stage in enumerate(order):
            if position > 0 and SAFE_PARALLEL_STAGE_STAGGER_SECONDS > 0:
                await asyncio.sleep(SAFE_PARALLEL_STAGE_STAGGER_SECONDS)
            # Rendered fresh for each stage, right before its own fetch is
            # launched -- not snapshotted once up front -- so a stage
            # started after an earlier one in this same overlapped batch
            # already has that earlier stage's facts too (financials' own
            # fields are not in profile's known-facts text yet, since
            # financials has only been *fetched* here, never applied until
            # the final loop below -- but identity's facts, applied above,
            # are already present for both).
            fields = by_stage[stage]
            prompt = _render_prompt(company.domain, name, fields, _stage_context(company, stage))
            tasks[stage] = asyncio.ensure_future(
                _fetch_stage(
                    company, stage, fields, prompt,
                    pool=pool, run_id=run_id,
                    timeout_seconds=timeout_seconds,
                    late_grace_seconds=late_grace_seconds,
                ),
            )
        await _await_batch_cancelling_on_failure(list(tasks.values()))

        pending_raise = _resolve_stage_tasks(tasks, order, by_stage, stage_started)
        if pending_raise is not None:
            raise pending_raise

    async def run_coverage_gap(chosen: coverage.Plan, stage: str = GAP_FILL_STAGE) -> bool:
        stage_started = _time.monotonic()
        context = (coverage.question_block(company, chosen)
                   + _stage_context(company, stage))
        prompt = _render_gap_prompt(company.domain, name, chosen.fields, context)
        result = await ask_with_retry(stage, lambda: _enrich_stage(
            company, stage, chosen.fields, prompt, pool=pool, run_id=run_id,
            timeout_seconds=timeout_seconds, late_grace_seconds=late_grace_seconds,
        ))
        await recover(stage)
        return _record_stage_result(stage, result, stage_started)

    reground_metrics: list[dict[str, Any]] = []

    async def reground_ungrounded_stages() -> None:
        """One independent question for each stage whose answer arrived ungrounded.

        Only fields still unresolved after the page and own-site checks are asked, never with
        their earlier values, at most once per stage (csg/reground.py).
        """
        nonlocal calls
        from .. import reground
        for stage, fields in reground.plan(
            company, _STAGE_FIELDS, _STAGE_ORDER, core_fields=_GAP_FILL_FIELDS,
        ):
            label = reground.stage_name(stage)
            before = reground.begin(
                company, stage, fields, site_status="read" if site_documents else "not_read")
            stage_started = _time.monotonic()
            prompt = _render_prompt(
                company.domain, name, fields, reground.prompt_block(fields) + _known_facts_text(company))
            result = await _enrich_stage(
                company, label, fields, prompt, pool=pool, run_id=run_id,
                timeout_seconds=timeout_seconds, late_grace_seconds=late_grace_seconds,
            )
            calls += result["calls"]
            report = reground.settle(
                company, stage, fields, before, reason=result["reason"], calls=result["calls"])
            report["seconds"] = round(_time.monotonic() - stage_started, 1)
            reground_metrics.append({**report, **({"replies": result["replies"]} if result.get("replies") else {})})
            log_event(
                "research_reground", domain=company.domain, run_id=run_id, stage=stage,
                fields=list(fields), reason=result["reason"], results=report["results"],
                accepted=report["accepted"], seconds=report["seconds"],
            )
            journal = reply_journal.current()
            if journal:
                journal.settle(label)
            if stage_callback:
                stage_callback(label, None)

    pending_stages = [
        (stage, tuple(f for f in _STAGE_FIELDS[stage] if not refreshing or f in refreshing))
        for stage in _STAGE_ORDER if stage not in resumed
    ]
    # A finished follow-up is only worth repeating if a stage is being redone.
    gap_done = GAP_FILL_STAGE in resumed and not pending_stages
    people_done = PEOPLE_STAGE in resumed and not pending_stages
    finished = (*((PEOPLE_STAGE,) if people_done else ()), *((GAP_FILL_STAGE,) if gap_done else ()))
    for stage in (*_STAGE_ORDER, *finished):
        if stage in resumed:
            previous = previous_stage_metrics.get(stage) or {
                "stage": stage, "calls": 0, "elapsed_ms": 0,
            }
            stage_metrics.append({**previous, "reason": None, "reused": True})
            stages_run.append(stage)
    if v2:
        earlier = company.research_outcomes.get("_v2") or {}
        for stage in (earlier.get("done") or []) if earlier.get("in_progress") else []:
            stage_metrics.append({**(previous_stage_metrics.get(stage) or {"stage": stage, "calls": 0}),
                                  "reason": None, "reused": True})
            stages_run.append(stage)
        _recovery.hold_model_reported(True)
        await pipeline_v2.run(pipeline_v2.Context(
            company=company, name=name, documents=site_documents, pool=pool, run_id=run_id,
            timeout_seconds=timeout_seconds, late_grace_seconds=late_grace_seconds,
            record=_record_stage_result, ask_with_retry=ask_with_retry))
        pending_stages = []
    elif SAFE_PARALLEL_STAGES and len(pending_stages) > 1:
        await run_safe_parallel_stages(pending_stages)
    elif PARALLEL_STAGES and len(pending_stages) > 1:
        await run_identity_financials_profile_in_parallel(pending_stages)
    else:
        for stage, fields in pending_stages:
            await run_stage(stage, fields)

    # Stages fetched together are applied together; confirm their candidates
    # before deciding what is still worth asking.
    if not v2:
        await recover("stages")
        await reground_ungrounded_stages()
    gap_calls = 0 if gap_done or v2 or refreshing else RESEARCH_GAP_CALL_BUDGET + RESEARCH_GAP_RECOVERY_CALLS
    if coverage.ENABLED and not v2 and not refreshing:
        # Planned follow-ups for what is missing, old or contradictory: one about
        # people, one about the business. Not worth asking when no stage got an
        # answer at all.
        recency.reconcile(company)
        answered = len([s for s in failures if s in _STAGE_ORDER]) < len(_STAGE_ORDER)
        if coverage.SPLIT and not people_done and answered:
            people = coverage.plan(company, site_status=_site_status.get(), part="people")
            if people:
                coverage.record(company, people, completed=False, run_id=run_id, key=coverage.PEOPLE_KEY)
                completed = await run_coverage_gap(people, PEOPLE_STAGE)
                coverage.record(company, people, completed=completed, run_id=run_id, key=coverage.PEOPLE_KEY)
                recency.reconcile(company)
        chosen = coverage.plan(company, site_status=_site_status.get(),
                               part="business" if coverage.SPLIT else None)
        if gap_calls and chosen and answered:
            _record_gap_attempt(company, chosen.fields)
            # Recorded before the call, so the checkpoint saved with its reply
            # already shows it and a resume does not ask again.
            coverage.record(company, chosen, completed=False, run_id=run_id)
            completed = await run_coverage_gap(chosen)
            _record_gap_results(company, chosen.fields, completed=completed)
            coverage.record(company, chosen, completed=completed, run_id=run_id)
        gap_calls = 0
    for _gap_call in range(gap_calls):
        # Calls past the normal budget are for fields whose answer was lost,
        # never for fields the provider searched for and reported absent.
        gaps = _gap_fill_fields(company, lost_only=_gap_call >= RESEARCH_GAP_CALL_BUDGET)
        if not gaps:
            break
        _record_gap_attempt(company, gaps)
        completed = await run_stage(GAP_FILL_STAGE, gaps)
        _record_gap_results(company, gaps, completed=completed)
        if not completed:
            break

    from .. import recovery
    recovery.release_model_reported(company)
    recovery.hold_model_reported(False)
    if v2:
        from .. import search_provider

        search_provider.label_released(company)
    recovery.release(company)
    try:
        await recovery.confirm_held_people(company, run_id=run_id, documents=site_documents)
    except Exception as exc:  # a page that cannot be read never costs the research
        print(f"  [WARN] confirming leaders for {company.domain} stopped: {type(exc).__name__}: {exc}")
    try:
        await consistency.date_sources(company)
    except Exception as exc:
        print(f"  [WARN] dating sources for {company.domain} stopped: {type(exc).__name__}: {exc}")
    try:
        await source_links.check(company)
    except Exception as exc:
        print(f"  [WARN] checking source links for {company.domain} stopped: {type(exc).__name__}: {exc}")
    # Phase 5: reconcile every source that spoke about a field before the
    # summary is written, so the recorded values and the conflicts agree.
    report = reconciliation.reconcile_company(company)
    recency.reconcile(company)
    summary = _write_enrichment_state(
        company, stages=stages_run, calls=calls,
        elapsed_ms=int((_time.monotonic() - started) * 1000),
        failures=failures,
        stage_metrics=stage_metrics,
        gap_attempts=_gap_attempts(company),
        resumed_stages=[stage for stage in order if stage in resumed],
    )
    summary["reconciliation"] = reconciliation.reconciliation_summary(report)
    summary["conflict_fields"] = list(report["conflict_fields"])
    company.research_outcomes["_metrics"]["reconciliation"] = summary["reconciliation"]
    if reground_metrics:
        company.research_outcomes["_metrics"]["reground"] = reground_metrics
    log_event(
        "gemini_reconciliation", domain=company.domain, run_id=run_id,
        conflict_fields=report["conflict_fields"],
        upgraded_fields=report["upgraded_fields"],
        manual_protected_fields=report["manual_protected_fields"],
        insufficient_evidence_fields=report["insufficient_evidence_fields"],
        counts=report["counts"],
    )
    _log_enrichment_outcomes(
        company, run_id=run_id, stages=stages_run, calls=calls,
    )
    # A stage the provider never answered outranks an earlier ungrounded one:
    # the caller must not mistake this company for finished.
    unanswered = next(iter(operational_stage_failures(company.research_outcomes).values()), None)
    first_failure = unanswered or first_failure
    status = summary["status"]
    if status == "complete_with_gaps":
        print(f"  [OK] Enriched {company.domain} with documented gaps")
    elif status == "needs_review":
        print(f"  [OK] Researched {company.domain}; some fields need review")
    elif status == "partial":
        print(f"  [OK] Partially researched {company.domain}")
    elif status == "research_incomplete":
        print(f"  [WARN] Research for {company.domain} is incomplete")
    else:
        print(f"  [OK] Enriched {company.domain}")
    return first_failure
