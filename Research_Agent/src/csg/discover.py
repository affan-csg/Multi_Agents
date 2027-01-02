"""Autonomous discovery orchestration: region in, drafted campaign out.

This is the product's main entrypoint, shared by `csg discover` and the
`POST /discover` API route so the two can never drift apart. The caller
supplies only a geographic region -- every other criterion (size, financials,
practice areas, priority) comes from the embedded ICP in icp.yaml.

    region -> discover -> resolve/dedupe -> enrich -> persist
           -> ATS + jobs -> score -> tier -> export
           -> qualify + Hunter.io contacts for Tier A/B (capped, see below)
           -> hand off to the Outreach Agent: import as prospects,
              draft a personalized campaign (never auto-sent)

Contact discovery and LLM qualification cost real quota (Hunter's free tier is
25 searches/month; qualify spends LLM tokens), so every Tier A/B company is
covered but capped -- see `auto_pipeline`/`auto_qualify_top` on run_discovery
and icp.yaml's `outreach.auto_qualify_top_n`. The API route (what the
Dashboard's "Start research" uses) runs this automatically, no flag needed;
the CLI keeps an explicit `--auto-qualify-top` opt-in with a cost
confirmation, since a person running raw commands may want that conscious
gate before spending real money. The Outreach hand-off itself only fires if
`OUTREACH_API_BASE` is configured, and only sends anything as far as drafting
a campaign -- sending an email is always a separate, later, human action.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import uuid
from types import SimpleNamespace
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from . import contacts as contacts_mod, db, export, geo_scope, job_search, jobs_first_monitor, leadership_check, pipeline, qualify as qualify_mod, snapshots, handoff, run_budget, site_screen, research_gate, fit_screen, hq_lookup, hq_screen, refresh
from .discovery import pipeline_v2
from .dedupe import Match, normalize_domain
from .config import Config, load_config
from .db import SupabaseConn
from .discovery import (DiscoveryError, WebSearchProvider, deduplicate_and_resolve,
                        enrich_company_firmographics)
from .discovery import serper_search
from .discovery import exclusion, identity, reply_journal, site_profile
from .discovery.research import (
    ENRICH_REQUEST_VERSION, completed_enrichment_stages, enrichment_completeness,
    is_field_level_enrichment_reason, operational_stage_failures,
    present_discover_result, present_stored_enrichment_summary,
    stored_enrichment_is_terminal,
)
from .discovery.base import CompanyCandidate
from .http import Fetcher
from .models import Company
from .diagnostics import log_event, worker_version
from .gemini_queue import (
    LATE_RESPONSE_GRACE_SECONDS, GeminiQuotaBlocked, GeminiRetryLater,
)
from .usage_tracker import classify_error

# Enrichment is one LLM round trip per company; run a bounded number at once so
# a 100-company region does not take 100 sequential calls. Kept modest to stay
# well inside provider rate limits.
# Each company is ~4 sequential calls of 110-170 s, so at 2 the day's arithmetic
# is about 10 hours per 100 companies. Raising it is
# a capacity decision that needs a live check on whether grounding holds under
# more simultaneous searches; the default is therefore unchanged.
ENRICH_CONCURRENCY = max(1, int(os.environ.get("RESEARCH_ENRICH_CONCURRENCY", "2") or 2))

ProgressFn = Callable[[str, int, int, str], None]
# One grounded request with search and thinking often takes two to three
# minutes; a shorter limit throws away an answer that was about to arrive.
ENRICH_TIMEOUT_SECONDS = float(os.environ.get("RESEARCH_ENRICH_TIMEOUT_SECONDS", "300"))
# Bump when zero-evidence recovery semantics change. A versioned checkpoint
# may be retried once by a newer worker even if an older worker already
# recorded an empty needs_review result.
ENRICHMENT_RECOVERY_VERSION = "2026-11-zero-evidence-v1"
# The official-site pass makes several small public requests (robots, home,
# about/team/contact/careers) with per-request timeouts of its own. This outer
# bound only stops a pathological site from holding an enrichment slot.
SITE_PROFILE_TIMEOUT_SECONDS = 150.0
"""stage, done, total, detail"""


def _call_with_compatible_kwargs(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Pass only the keyword arguments a caller actually accepts.

    The discovery pipeline adds checkpoint/lease hooks over time. Older mocks,
    wrappers, and compatibility shims still call the legacy entrypoints without
    these newer kwargs, so we drop the unsupported names instead of crashing.
    """
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return func(*args, **kwargs)

    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered = {
        key: value
        for key, value in kwargs.items()
        if accepts_var_kw or key in params
    }
    return func(*args, **filtered)


def _enrichment_failure_metadata(
    reason: str, run_id: str | None, exc: Exception | None = None,
) -> dict[str, Any]:
    root_exc = exc
    while root_exc is not None and getattr(root_exc, "__cause__", None) is not None:
        root_exc = root_exc.__cause__
    response = getattr(root_exc, "response", None) if root_exc is not None else None
    details = getattr(root_exc, "details", None) if root_exc is not None else None
    headers = getattr(response, "headers", None) or {}
    retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
    return {
        "provider": "gemini",
        "error_kind": getattr(exc, "classification", None) or reason,
        "status_code": (
            getattr(response, "status_code", None)
            or getattr(root_exc, "status_code", None)
            or getattr(root_exc, "code", None)
            or getattr(exc, "status_code", None)
            or getattr(exc, "code", None)
        ) if exc is not None else None,
        "error_details": ({
            "type": type(root_exc).__name__,
            "message": str(root_exc)[:2000],
            "response": details if details is not None else getattr(response, "text", None),
            "retry_after": retry_after or getattr(exc, "retry_after", None),
        } if exc is not None else None),
        "quota_type": getattr(exc, "classification", None),
        "run_id": run_id,
        "worker_version": worker_version(),
    }


def _enrichment_summaries(companies: list[Company]) -> dict[str, dict[str, Any]]:
    return {
        company.domain: company.research_outcomes.get("_summary")
        or enrichment_completeness(company)
        for company in companies
    }


def _is_field_level_enrichment_outcome(reason: Optional[str]) -> bool:
    return is_field_level_enrichment_reason(reason)


def _stage_progress(company: Optional[Company]) -> dict[str, Any]:
    """Which stages ran, which finished, and any an earlier attempt supplied.

    Read from the per-stage metrics the research stage writes after every call,
    so a failure at (or after) one stage does not hide the stages before it.
    """
    if company is None:
        return {}
    metrics = company.research_outcomes.get("_metrics") or {}
    stage_metrics = [
        item for item in (metrics.get("stage_metrics") or [])
        if isinstance(item, dict) and item.get("stage")
    ]
    progress: dict[str, Any] = {}
    if stage_metrics:
        progress["research_stages"] = [item["stage"] for item in stage_metrics]
        failures = {
            item["stage"]: item.get("reason")
            for item in stage_metrics if item.get("reason")
        }
        if failures:
            progress["stage_failures"] = failures
    if metrics.get("resumed_stages"):
        progress["resumed_stages"] = list(metrics["resumed_stages"])
    return progress


def _operational_enrichment_summary(
    reason: str, company: Optional[Company] = None,
) -> dict[str, Any]:
    """Provider failure only. Field-validation text stays on the field outcomes."""
    return {
        "status": "failed",
        "failure_reason": reason,
        "missing_fields": {},
        "blocking_fields": {},
        "review_fields": {},
        **_stage_progress(company),
    }


def _resumable_enrichment_stages(company: Company) -> list[str]:
    """Stages a resumed attempt may skip without another provider call.

    Only a resumed attempt qualifies. A fresh re-run of a stored company is
    meant to attack its recorded gaps -- including fields whose stage already
    completed -- and nothing is skipped when the earlier attempt accepted no
    fact at all: an empty result is a provider outage, not finished work (see
    ``_zero_evidence_review``).
    """
    if not _has_accepted_research(company.research_outcomes):
        return []
    return completed_enrichment_stages(company)


_OPERATOR_FACT_FIELDS = (
    "website", "headquarters", "company_type", "business_category",
    "employee_count", "revenue", "funding",
)


def _carry_operator_facts(restored: Company, current: Optional[Company]) -> None:
    """Keep operator-entered facts the restored checkpoint snapshot predates.

    A checkpoint payload replaces the whole company, which bypasses the guard
    ``_apply_firmographics``/``save_fact`` apply to a value with no checkable
    source URL: an operator-entered value must never be replaced by a provider
    claim. Copy those fields back from the live row so a retry cannot overwrite
    an edit made after the checkpoint was written.
    """
    if current is None:
        return
    for field in _OPERATOR_FACT_FIELDS:
        value = getattr(current, field)
        if value is None:
            continue
        url = getattr(value, "url", None)
        if isinstance(url, str) and url:
            continue
        setattr(restored, field, value)


def _restore_checkpoint_company(checkpoint: dict[str, Any], fallback: Company) -> Company:
    saved = checkpoint.get("payload") or {}
    company = Company.model_validate(saved.get("company") or fallback.model_dump(mode="json"))
    _carry_operator_facts(company, fallback)
    company.research_outcomes = present_stored_enrichment_summary(company.research_outcomes)
    return company


def _has_accepted_research(outcomes: Any) -> bool:
    """True when the stored field outcomes contain at least one usable fact."""
    if not isinstance(outcomes, dict):
        return False
    return any(
        isinstance(value, dict)
        and value.get("status") in {"accepted_and_mapped", "carried_forward"}
        for key, value in outcomes.items()
        if key != "_summary"
    )


def _has_verified_research(outcomes: Any) -> bool:
    """True when this run verified at least one field with fresh evidence.

    Unlike ``_has_accepted_research``, ``carried_forward`` fields from a prior
    run do not count — they prove the company *had* data, not that *this run*
    produced any.
    """
    if not isinstance(outcomes, dict):
        return False
    return any(
        isinstance(value, dict)
        and value.get("status") == "accepted_and_mapped"
        for key, value in outcomes.items()
        if key != "_summary"
    )


def _zero_evidence_review(summary: Any, outcomes: Any) -> bool:
    """A completed review with no usable grounded field is recoverable.

    ``needs_review`` normally means a human should inspect conflicting or
    unverifiable claims. When *nothing* was verified in this run, however, it
    is usually a provider-grounding outage, not a research conclusion; it must
    not be treated as permanently complete. Carried-forward fields from prior
    runs do not count as fresh evidence.
    """
    if not isinstance(summary, dict):
        return False
    return (
        summary.get("status") in {"needs_review", "partial", "research_incomplete"}
        and not _has_verified_research(outcomes)
    )


def _checkpoint_recovery_marker(payload: dict[str, Any]) -> tuple[str | None, bool]:
    return (
        payload.get("review_recovery_version"),
        bool(payload.get("review_recovery_attempted")),
    )


def _enrichment_checkpoint_is_reusable(checkpoint: Optional[dict[str, Any]]) -> bool:
    """Finished field research, including older checkpoints mislabeled as failed."""
    if not checkpoint or checkpoint.get("status") not in {"done", "failed"}:
        return False
    payload = checkpoint.get("payload") or {}
    reason = payload.get("reason")
    outcomes = (payload.get("company") or {}).get("research_outcomes") or {}
    summary = outcomes.get("_summary") or payload.get("completeness") or {}
    if operational_stage_failures(outcomes):
        return False  # a stage never got its answer, whatever the record says
    if isinstance(summary, dict) and summary.get("status") == "research_incomplete":
        return False
    if _zero_evidence_review(summary, outcomes):
        # Applies to a done checkpoint and to an older ``failed`` field-level
        # record: an empty review is a grounding outage, not finished research.
        # One retry per recovery version, then keep the result for a human.
        version, attempted = _checkpoint_recovery_marker(payload)
        # Legacy zero-evidence checkpoints may predate recovery markers.
        # Allow one recovery attempt under the current worker version.
        if not attempted:
            return False
        return version == ENRICHMENT_RECOVERY_VERSION
    if checkpoint.get("status") == "done" and not reason:
        return True
    if is_field_level_enrichment_reason(reason):
        # Older rows recorded "ungrounded_response" as a failure even when
        # nothing usable came back. That is not finished research: reuse it
        # only when the stored record actually holds a verified fact (or a
        # classified terminal summary), so a resume retries an empty result
        # instead of skipping it forever.
        status = summary.get("status") if isinstance(summary, dict) else None
        if status in {"complete", "complete_with_gaps", "partial", "needs_review"}:
            return True
        return _has_accepted_research(outcomes)
    summary = ((payload.get("company") or {}).get("research_outcomes") or {}).get("_summary")
    return stored_enrichment_is_terminal(summary) and not reason


def _checkpoint_is_limited(checkpoint: Optional[dict[str, Any]]) -> bool:
    company = ((checkpoint or {}).get("payload") or {}).get("company") or {}
    return research_gate.is_limited(company.get("research_outcomes"))


def _site_checkpoint_company(payload: dict[str, Any]) -> Optional[Company]:
    saved = payload.get("company")
    if not isinstance(saved, dict):
        return None
    try:
        return Company.model_validate(saved)
    except Exception:
        return None


def _restore_site_checkpoint(company: Company, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Merge only official-site facts that are still missing from ``company``.

    A site checkpoint can be older than the current Gemini result. It must
    never overwrite a stronger field or duplicate evidence, so this copies a
    field only when the live company has no value, and merges only evidence
    that the checkpoint itself marks as official-site retrieval.
    """
    profile = payload.get("profile")
    if not isinstance(profile, dict) or profile.get("status") != "ok":
        return None
    if profile.get("extractor") != site_profile.EXTRACTOR_VERSION:
        return None  # read by older rules: read the site again
    saved = _site_checkpoint_company(payload)
    if saved is None:
        return None
    site_fields = (
        "website", "headquarters", "company_type", "business_category",
        "employee_count", "revenue", "funding", "description", "industry",
        "hq_state",
    )
    for field in site_fields:
        if getattr(company, field) is None and getattr(saved, field) is not None:
            setattr(company, field, getattr(saved, field))
    if not company.careers_url and saved.careers_url:
        company.careers_url = saved.careers_url

    seen: set[tuple] = set()
    for item in company.research_evidence:
        if isinstance(item, dict):
            seen.add((item.get("evidence_key"), item.get("field"), item.get("source_url"), item.get("excerpt")))
    for item in saved.research_evidence:
        if not isinstance(item, dict):
            continue
        is_site = item.get("source_tier") == 1 or bool(item.get("informational"))
        if not is_site:
            continue
        identity = (item.get("evidence_key"), item.get("field"), item.get("source_url"), item.get("excerpt"))
        if identity in seen:
            continue
        seen.add(identity)
        company.research_evidence.append(item)

    for field, outcome in saved.research_outcomes.items():
        if field.startswith("_"):
            continue
        current = company.research_outcomes.get(field)
        if not isinstance(current, dict) or current.get("status") in {None, "not_searched"}:
            company.research_outcomes[field] = outcome
    company.research_outcomes["_site_profile"] = profile
    return profile


@dataclass
class DiscoveryStats:
    region: str = ""
    run_id: str = ""
    discovered: int = 0
    enriched: int = 0
    enrich_skipped: int = 0      # already had firmographics from a previous run
    pipeline: Optional[pipeline.Stats] = None
    exports: dict[str, str] = field(default_factory=dict)
    qualify: Optional[dict[str, Any]] = None
    contacts: Optional[dict[str, Any]] = None
    auto_qualify_top_n: int = 0
    auto_qualify_tiers: Optional[str] = None     # "A" / "AB" / "ABC" when the run selected by tier, None for a count
    auto_qualify_skipped_tier: int = 0
    # Tier A/B companies not auto-qualified, with the reasons.
    held_for_review: dict = field(default_factory=dict)
    # Tier A/B companies that advanced although a readiness check found
    # something (domain -> reasons). Informational; see handoff.advances.
    advanced_with_notes: dict = field(default_factory=dict)
    # The run's Top-N selection, in rank order: the only companies qualified,
    # looked up for contacts and handed to Outreach. None until the stage runs.
    advanced_domains: Optional[list] = None
    # Selected companies with no usable contact email: saved with their scores, not handed over.
    needs_contact: list = field(default_factory=list)
    # Tier A/B companies ranked below the cap: kept in the results, not advanced.
    not_advanced_beyond_cap: list = field(default_factory=list)
    # Whether the selection above was stored where every later stage reads it.
    # None before the stage runs; False (with the error) means it was not, and
    # the Outreach hand-off is skipped.
    advancement_recorded: Optional[bool] = None
    advancement_error: Optional[str] = None
    duplicates_existing: int = 0
    company_outcomes: list[dict[str, Any]] = field(default_factory=list)
    run_started_at: Optional[str] = None          # the run's own start, which dates its campaign
    selected_tier_counts: dict = field(default_factory=dict)
    discovery_target: int = 0
    """The number of eligible new companies this run was asked to find."""
    eligible_found: int = 0
    """Eligible companies that entered this run's research (found, not yet
    scored): the figure to read against `discovery_target`."""
    discovery_rounds: int = 0
    discovery_stop_reason: Optional[str] = None
    """Why the search stopped: target_reached, exhausted (stall rounds in a row
    found nothing new), round_limit, provider_error, no_results or single_pass."""
    discovery_exhausted: bool = False
    discovery_search: Optional[dict[str, Any]] = None
    """How plain Serper searches found the companies (serper_search.report): names read, left out and why, websites,
    and why Google was asked as well. None, and left out of the result, when Google alone is asked."""
    discovery_error: Optional[str] = None
    moved_domains: list[dict[str, str]] = field(default_factory=list)
    """Companies left out before research because their domain now leads to another
    organisation and nothing states a change of name (site_screen)."""
    discovery_surplus: list[dict[str, Any]] = field(default_factory=list)
    """Eligible companies a search returned beyond the request (V2), reused by a later run."""
    left_out_by_location: list[dict[str, Any]] = field(default_factory=list)
    """Companies left out before research because they are headquartered outside the run, or nothing could
    confirm that they are in it (`basis: unconfirmed`): why, and the page (or stored research) that says so. The
    counts are `out_of_region` and `headquarters_unconfirmed` in `excluded_before_discovery`."""
    left_out_by_fit: list[dict[str, Any]] = field(default_factory=list)
    """Companies left out before research because CSG could not sell to them (`fit_screen`): not a technology company and
    no opening that could make it a prospect, or an IT services firm. Counted as `unsuitable`; nothing is stored."""
    outside_after_research: list[dict[str, Any]] = field(default_factory=list)
    """Companies only research itself placed outside the run: stored with their research for their own region, never
    counted toward the target, and replaced while the search still finds others."""
    discovery_state: Optional[dict[str, Any]] = None
    """Where the search stopped, so it can go on for replacements (`_discovery_state`). Not part of the result."""
    excluded_before_discovery: dict[str, int] = field(default_factory=dict)
    """Candidates left out before research, by reason: researched_in_state,
    same_search_unlocated (an unlocated company this region's search already
    surfaced; not a claim about its state) and settled."""
    unlocated_matches: int = 0
    """Eligible candidates that matched a stored company with no known state."""
    same_company_in_batch: int = 0
    """Records dropped because the batch already held the same company (a shared
    domain, a proven alias or the same name): researched at most once, never scored twice."""
    reeligible: int = 0
    """Previously discovered companies that were never qualified (or hand-off
    eligible) and so re-entered scoring/qualification in this run."""
    existing_matches: list[dict[str, str]] = field(default_factory=list)
    """Companies this run found that ALREADY exist in the database (by
    normalized domain, else normalized name): [{"domain", "matched_by"}]. They
    are reused as-is -- not re-inserted, re-scored, re-enriched, or handed to
    Outreach -- and are listed on the run's Companies tab as existing matches
    (see db.save_run_matches)."""
    enrich_failures: dict[str, int] = field(default_factory=dict)
    enrich_partial: int = 0
    enrich_needs_review: int = 0
    enrich_complete_with_gaps: int = 0
    enrichment_summary: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Count of enrichment failures by reason (see enrich_company_firmographics
    and usage_tracker.classify_error): "no_api_key", "quota_exhausted",
    "rate_limited", "connection_error", "timeout", "parse_error", or the
    catch-all "request_error" -- a systemic problem (e.g. quota exhaustion
    across every key) shows up here as a large count under its real cause
    instead of N silent per-company server-log lines all reading the same
    generic "request failed"."""
    jobs_first_monitor: Optional[dict[str, Any]] = None
    """What jobs-first rules would have saved and missed (jobs_first_monitor.report); None when that
    monitoring is off, and then left out of the result."""
    outreach: Optional[dict[str, Any]] = None
    """Result of handing qualified Tier A/B prospects to the Outreach Agent
    (see _handoff_to_outreach): {"imported": N, "campaign_id": ..., "item_count": N}
    on success, {"error": ...} on failure, or None if the hand-off was never
    attempted (no Tier A/B companies qualified, or OUTREACH_API_BASE unset)."""

    @property
    def discovery_shortfall(self) -> int:
        """How many fewer eligible companies were found than were requested."""
        return max(self.discovery_target - self.eligible_found, 0)

    def as_dict(self) -> dict[str, Any]:
        p = self.pipeline
        payload = {
            "region": self.region,
            "run_id": self.run_id,
            "discovered": self.discovered,
            "enriched": self.enriched,
            "enrich_skipped": self.enrich_skipped,
            "enrich_failures": self.enrich_failures,
            "enrich_partial": self.enrich_partial,
            "enrich_needs_review": self.enrich_needs_review,
            "enrich_complete_with_gaps": self.enrich_complete_with_gaps,
            "enrichment_summary": self.enrichment_summary,
            "duplicates_existing": self.duplicates_existing,
            "discovery_target": self.discovery_target,
            "eligible_found": self.eligible_found,
            "discovery_shortfall": self.discovery_shortfall,
            "discovery_rounds": self.discovery_rounds,
            "discovery_stop_reason": self.discovery_stop_reason,
            "discovery_exhausted": self.discovery_exhausted,
            "discovery_error": self.discovery_error,
            "excluded_before_discovery": self.excluded_before_discovery,
            "left_out_by_location": self.left_out_by_location,
            "left_out_by_fit": self.left_out_by_fit,
            "outside_after_research": self.outside_after_research,
            "unlocated_matches": self.unlocated_matches,
            "same_company_in_batch": self.same_company_in_batch,
            "company_outcomes": [
                *self.company_outcomes,
                *(self.pipeline.company_outcomes if self.pipeline else []),
            ],
            "scoring_failures": self.pipeline.failed if self.pipeline else 0,
            "lineage_missing": p.lineage_missing if p else 0,
            "reeligible": self.reeligible,
            "existing_matches": self.existing_matches,
            "companies": p.companies if p else 0,
            "suppressed": p.suppressed if p else 0,
            # None = unavailable: a restart skipped companies whose detection result was never
            # saved, so the count is not known (never estimated from the recorded provider).
            "no_ats": p.no_ats_reported if p else 0,
            "no_ats_unavailable": p.no_ats_unavailable if p else 0,
            "ats_found": p.ats_found if p else 0,
            "no_reqs": p.no_reqs if p else 0,
            "reqs_fetched": p.reqs_fetched if p else 0,
            "reqs_verified": p.reqs_verified if p else 0,
            "reqs_unverified": p.reqs_unverified if p else 0,
            "disqualified": p.disqualified if p else 0,
            "scored": p.scored if p else 0,
            "tiers": p.tiers if p else {},
            "dq_reasons": p.dq_reasons if p else {},
            "detected_by": p.detected_by if p else {},
            "providers": p.providers if p else {},
            # Job discovery fallback usage (see jobs_discovery.py's chain) --
            # counts by which method actually produced each company's job
            # signal, plus how many landed on "unknown" (every method
            # exhausted, NOT a confirmed zero -- see that module's
            # docstring). "no_ats"/"ats_found" above only ever meant "was an
            # ATS board found", never "was any job signal found" -- these two
            # fields are what actually answer that broader question now.
            "job_discovery_methods": p.job_discovery_methods if p else {},
            "hiring_signal_unknown": p.hiring_signal_unknown if p else 0,
            # How job discovery concluded for each company (jobs_discovery.OUTCOMES).
            "job_discovery_outcomes": p.job_discovery_outcomes if p else {},
            **({"leadership_checks": p.leadership_checks} if p and p.leadership_checks else {}),
            "exports": self.exports,
            "qualify": self.qualify,
            "contacts": self.contacts,
            "auto_qualify_top_n": self.auto_qualify_top_n,
            "auto_qualify_tiers": self.auto_qualify_tiers,
            "auto_qualify_skipped_tier": self.auto_qualify_skipped_tier,
            "held_for_review": self.held_for_review,
            "advanced_with_notes": self.advanced_with_notes,
            "advanced_domains": self.advanced_domains,
            "selected_tier_counts": self.selected_tier_counts,
            "needs_contact": self.needs_contact,
            "not_advanced_beyond_cap": self.not_advanced_beyond_cap,
            "advancement_recorded": self.advancement_recorded,
            "advancement_error": self.advancement_error,
            "outreach": self.outreach,
        }
        if self.discovery_search is not None:
            payload["discovery_search"] = self.discovery_search
        if self.jobs_first_monitor is not None:
            payload["jobs_first_monitor"] = self.jobs_first_monitor
        return present_discover_result(payload)


def _needs_enrichment(existing: Optional[Company]) -> bool:
    """Enrich unless persisted field outcomes prove the research is terminal."""
    if existing is None or research_gate.full_requested(existing):
        return True
    return not stored_enrichment_is_terminal(
        existing.research_outcomes.get("_summary"),
        request_version=ENRICH_REQUEST_VERSION,
    )


def _needs_identity_enrichment(existing: Optional[Company]) -> bool:
    """Use the same persisted terminal state for identity and firmographic work."""
    if existing is None:
        return True
    return not stored_enrichment_is_terminal(
        existing.research_outcomes.get("_summary"),
        request_version=ENRICH_REQUEST_VERSION,
    )


def _restore_discovery_manifest(
    checkpoint: Optional[dict[str, Any]],
) -> Optional[tuple[str, list[CompanyCandidate]]]:
    if not checkpoint or checkpoint.get("status") != "done":
        return None
    payload = checkpoint.get("payload") or {}
    provider_name = payload.get("provider_name")
    if not isinstance(provider_name, str) or not provider_name:
        return None
    return provider_name, [
        CompanyCandidate.model_validate(row) for row in payload.get("candidates", [])
    ]


async def _profile_official_site(
    company: Company,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]],
    run_id: Optional[str],
    ensure_owned: Optional[Callable[[], None]],
    failure_reason: Optional[str] = None,
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
) -> None:
    """Additive deterministic pass over the company's own public pages.

    Runs after Gemini enrichment, before the company's checkpoint is written,
    so the facts and their provenance travel with the same resumable payload.
    A stage checkpoint records retrieval status for diagnosis; the pass itself
    is idempotent (evidence is keyed, accepted fields are not overwritten) and
    never fails the enrichment -- a company whose site is down keeps exactly
    the model-derived result it had.
    """
    stage_key = f"site:{company.domain}"
    existing = company.research_outcomes.get("_site_profile")
    if isinstance(existing, dict) and existing.get("status") == "ok":
        if failure_reason:
            company.research_outcomes["_summary"] = {
                **enrichment_completeness(company),
                **_operational_enrichment_summary(failure_reason, company),
            }
        return
    if not site_profile.normalize_domain(company.domain or ""):
        return
    saved_stage = checkpoint_load(stage_key) if checkpoint_load else None
    if saved_stage and saved_stage.get("status") == "done":
        restored = _restore_site_checkpoint(company, saved_stage.get("payload") or {})
        if restored is not None:
            log_event(
                "site_profile_checkpoint_reused", domain=company.domain,
                run_id=run_id, extractor=restored.get("extractor"),
            )
            company.research_outcomes["_summary"] = (
                {
                    **enrichment_completeness(company),
                    **_operational_enrichment_summary(failure_reason, company),
                }
                if failure_reason else enrichment_completeness(company)
            )
            return
    if ensure_owned:
        ensure_owned()
    if checkpoint_save and not checkpoint_save(
        stage_key, "started", {"domain": company.domain, "run_id": run_id},
    ):
        raise asyncio.CancelledError()
    try:
        profile = await asyncio.wait_for(
            site_profile.profile_official_site(company),
            timeout=SITE_PROFILE_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        profile = {
            "status": "timeout", "extractor": site_profile.EXTRACTOR_VERSION,
            "error": f"official-site pass exceeded {SITE_PROFILE_TIMEOUT_SECONDS:.0f}s",
        }
    except Exception as exc:  # never let a site failure change enrichment
        profile = {
            "status": "error", "extractor": site_profile.EXTRACTOR_VERSION,
            "error": f"{type(exc).__name__}: {exc}"[:200],
        }
    if profile is None:
        return
    company.research_outcomes["_site_profile"] = profile
    if failure_reason:
        # Profiler facts are kept, but a provider failure remains the overall
        # result so the summary stays non-terminal and a later run retries.
        company.research_outcomes["_summary"] = {
            **enrichment_completeness(company),
            **_operational_enrichment_summary(failure_reason, company),
        }
    else:
        company.research_outcomes["_summary"] = enrichment_completeness(company)
    if checkpoint_save and not checkpoint_save(
        stage_key, "done", {
            "run_id": run_id,
            "profile": profile,
            # Persist the exact post-profile snapshot so a restart between
            # this stage and the enrichment checkpoint can reuse the facts
            # without re-fetching the site. The merge above only fills gaps.
            "company": company.model_dump(mode="json"),
            "request_version": ENRICH_REQUEST_VERSION,
        },
    ):
        raise asyncio.CancelledError()


async def _enrich_all(
    conn: SupabaseConn, candidates: list, region: str, on_progress: Optional[ProgressFn],
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]] = None,
    ensure_owned: Optional[Callable[[], None]] = None,
    run_id: Optional[str] = None,
) -> tuple[list[tuple[Any, Company]], int, dict[str, int]]:
    """Build Company rows, enriching only the ones we have not researched yet."""
    pairs: list[tuple[Any, Company]] = []
    todo: list[Company] = []
    resumed_gemini: set[str] = set()
    # Stages an interrupted/failed attempt already completed, so the resumed
    # attempt starts at the stage that stopped it instead of paying for the
    # whole pipeline again.
    resume_stages_by_domain: dict[str, list[str]] = {}
    skipped = 0
    failures: dict[str, int] = {}

    for c in candidates:
        existing = db.get_company(conn, c.domain)
        if existing is not None:
            # Everything below may overwrite the stored research. Record it
            # first; without that record this company is left untouched.
            try:
                snapshots.capture_stored(conn, existing, reason="pre_overwrite", run_id=run_id)
            except snapshots.LineageError as exc:
                print(f"  [WARN] not re-researching {c.domain}: {exc}")
                failures["lineage_unavailable"] = failures.get("lineage_unavailable", 0) + 1
                continue
        company = Company(
            domain=c.domain,
            name=c.name or (existing.name if existing else None),
            region=(existing.region if existing and existing.region else region),
            industry=c.industry or (existing.industry if existing else None),
            status="discovered",
        )
        if existing is not None:
            for field in (
                "website", "headquarters", "company_type", "business_category",
                "employee_count", "revenue", "funding", "classification_evidence",
                "research_evidence", "research_outcomes", "description", "industry",
                "hq_state",
                # Where its jobs were found before: a site that cannot be read
                # today must not erase that.
                "careers_url", "ats_provider", "ats_token", "ats_detected_by",
            ):
                setattr(company, field, getattr(existing, field))
        checkpoint = checkpoint_load(f"enrich:{c.domain}") if checkpoint_load else None
        if research_gate.full_requested(existing) and _checkpoint_is_limited(checkpoint):
            checkpoint = None   # an earlier job's limited research does not answer "research fully"
        if _enrichment_checkpoint_is_reusable(checkpoint):
            company = _restore_checkpoint_company(checkpoint or {}, company)
            skipped += 1
            pairs.append((c, company))
            continue
        checkpoint_payload = (checkpoint or {}).get("payload") or {}
        checkpoint_company = checkpoint_payload.get("company") or {}
        checkpoint_outcomes = checkpoint_company.get("research_outcomes") or {}
        checkpoint_summary = (
            checkpoint_outcomes.get("_summary")
            or checkpoint_payload.get("completeness")
            or {}
        )

        unanswered = operational_stage_failures(checkpoint_outcomes)
        if checkpoint and (
            checkpoint.get("status") in {"failed", "queued"}
            or (checkpoint.get("status") in {"done", "researched"} and unanswered)
            or (
                checkpoint.get("status") == "done"
                and (
                    checkpoint_payload.get("reason")
                    or _zero_evidence_review(checkpoint_summary, checkpoint_outcomes)
                )
            )
            or checkpoint.get("status") == "researched"
        ):
            saved = checkpoint.get("payload") or {}
            _current_company = company
            company = Company.model_validate(saved.get("company") or company.model_dump(mode="json"))
            _carry_operator_facts(company, _current_company)
            if checkpoint.get("status") == "researched" and not unanswered:
                resumed_gemini.add(company.domain)
            else:
                resume_stages_by_domain[company.domain] = _resumable_enrichment_stages(company)
            todo.append(company)
            pairs.append((c, company))
            continue
        if checkpoint and checkpoint.get("status") == "started":
            reason = "interrupted"
            saved = checkpoint.get("payload") or {}
            _current_company = company
            company = Company.model_validate(saved.get("company") or company.model_dump(mode="json"))
            _carry_operator_facts(company, _current_company)
            company.research_outcomes["_summary"] = {
                **enrichment_completeness(company), "status": "partial",
                "failure_reason": reason,
                **_stage_progress(company),
            }
            resume_stages_by_domain[company.domain] = _resumable_enrichment_stages(company)
            if checkpoint_save and not checkpoint_save(
                f"enrich:{c.domain}", "failed",
                {"company": company.model_dump(mode="json"), "reason": reason,
                 "provider_error": _enrichment_failure_metadata(reason, run_id)},
            ):
                raise asyncio.CancelledError()
            todo.append(company)
            pairs.append((c, company))
            continue
        if existing is not None and not (_needs_enrichment(existing) or _needs_identity_enrichment(existing)):
            # Carry forward what we already know instead of paying for it again.
            company.employee_count = existing.employee_count
            company.revenue = existing.revenue
            company.funding = existing.funding
            company.website = existing.website
            company.headquarters = existing.headquarters
            company.company_type = existing.company_type
            company.classification_evidence = existing.classification_evidence
            company.description = existing.description
            company.research_outcomes = dict(existing.research_outcomes)
            stale = refresh.begin(company, c.refresh_fields)
            if stale:
                missing = refresh.missing(company)
                log_event("research_refresh", domain=c.domain, run_id=run_id, fields=list(stale),
                          missing=list(missing))
                print(f"  {c.domain}: stored research reused; asking only for {', '.join(stale)}"
                      + (f" (never finished: {', '.join(missing)})" if missing else ""))
                todo.append(company)
            else:
                skipped += 1
        else:
            todo.append(company)
        pairs.append((c, company))

    sem = asyncio.Semaphore(ENRICH_CONCURRENCY)
    done = 0

    async def one(company: Company) -> None:
        nonlocal done
        async with sem:
            if ensure_owned:
                ensure_owned()
            if on_progress:
                on_progress("enrich", done, len(todo), f"researching {company.domain}")
            checkpoint_key = f"enrich:{company.domain}"
            resumed = company.domain in resumed_gemini
            resume_stages = [] if resumed else resume_stages_by_domain.get(company.domain, [])
            reason: Optional[str] = None

            def save_stage_progress(stage: str, stage_reason: Optional[str]) -> None:
                """Checkpoint every finished stage, not only the whole company.

                The company dump carries ``_metrics.stage_metrics``; that is
                what lets a restarted worker skip the stages already paid for
                and resume at the one that stopped this attempt.
                """
                if not checkpoint_save:
                    return
                if not checkpoint_save(checkpoint_key, "started", {
                    "company": company.model_dump(mode="json"),
                    "run_id": run_id,
                    "worker_version": worker_version(),
                    "request_version": ENRICH_REQUEST_VERSION,
                    "stage": stage,
                    "stage_reason": stage_reason,
                }):
                    raise asyncio.CancelledError()

            if not resumed and checkpoint_save and not checkpoint_save(checkpoint_key, "started", {
                "company": company.model_dump(mode="json"),
                "run_id": run_id,
                "worker_version": worker_version(),
                "request_version": ENRICH_REQUEST_VERSION,
            }):
                raise asyncio.CancelledError()
            try:
                if not resumed:
                    # Gemini is the sole enrichment provider.
                    enrichment = _call_with_compatible_kwargs(
                        enrich_company_firmographics, company, run_id=run_id,
                        timeout_seconds=ENRICH_TIMEOUT_SECONDS,
                        late_grace_seconds=LATE_RESPONSE_GRACE_SECONDS,
                        resume_stages=resume_stages,
                        stage_callback=save_stage_progress,
                    )
                    # Each stage owns its own execution budget (see
                    # enrich_company_firmographics). There is deliberately no
                    # outer cap here: a single 226s limit used to cancel the
                    # whole pipeline (identity + financials + profile) before
                    # later stages could run. The job lease and heartbeat keep
                    # the worker alive while those stages run, and the provider
                    # call's own timeout bounds each one.
                    journal = reply_journal.ReplyJournal(
                        company.domain, checkpoint_load, checkpoint_save, ENRICH_REQUEST_VERSION,
                    ) if checkpoint_load and checkpoint_save else None
                    with reply_journal.use(journal):
                        reason = await enrichment
                if ensure_owned:
                    ensure_owned()
                completeness = enrichment_completeness(company)
                if _is_field_level_enrichment_outcome(reason):
                    # An ``ungrounded_response`` no longer forces review: what the answer
                    # carried is accepted as model_reported or kept as a candidate (see
                    # csg/recovery.accept_model_reported). Only a hard judgement on a
                    # value (enrichment_completeness) sends a company to review.
                    if reason == "empty_response" and completeness["status"] != "needs_review":
                        completeness["status"] = "needs_review"
                        completeness.setdefault("review_fields", {})["empty_response"] = (
                            "Provider returned no text content for one or more stages"
                        )
                    reason = None
                if reason is None and not company.research_outcomes.get("_summary"):
                    company.research_outcomes["_summary"] = completeness
                if reason:
                    failures[reason] = failures.get(reason, 0) + 1
                    company.research_outcomes["_summary"] = _operational_enrichment_summary(reason, company)
                elif not resumed:
                    # Gemini has completed and its result is durable before the
                    # site pass starts. A restart can therefore resume at the
                    # profiler instead of paying for the same Gemini call again.
                    if checkpoint_save and not checkpoint_save(
                        checkpoint_key, "researched", {
                            "company": company.model_dump(mode="json"),
                            "run_id": run_id,
                            "reason": None,
                            "completeness": company.research_outcomes.get("_summary"),
                            "request_version": ENRICH_REQUEST_VERSION,
                        },
                    ):
                        raise asyncio.CancelledError()
            except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
                if checkpoint_save and not checkpoint_save(
                    checkpoint_key, "queued",
                    {"company": company.model_dump(mode="json"), "reason": str(exc),
                     "provider_error": _enrichment_failure_metadata(str(exc), run_id, exc),
                     "retry_after_seconds": getattr(exc, "retry_after", None)
                     or getattr(exc, "delay_seconds", None)},
                ):
                    raise asyncio.CancelledError()
                raise
            except (asyncio.TimeoutError, TimeoutError):
                reason = "timeout"
                company.research_outcomes["_summary"] = _operational_enrichment_summary(reason, company)
                print(f"  [WARN] enrichment timed out after {ENRICH_TIMEOUT_SECONDS:.0f}s "
                      f"(plus {LATE_RESPONSE_GRACE_SECONDS:.0f}s grace) for {company.domain}")
                log_event("enrichment_timeout", domain=company.domain, run_id=run_id,
                          timeout_seconds=ENRICH_TIMEOUT_SECONDS,
                          late_grace_seconds=LATE_RESPONSE_GRACE_SECONDS,
                          cancellation="async_task_cancelled_after_grace")
                failures[reason] = failures.get(reason, 0) + 1
            except Exception as exc:  # a failed lookup must not kill the run
                reason = classify_error(exc)
                company.research_outcomes["_summary"] = _operational_enrichment_summary(reason, company)
                print(f"  [WARN] enrichment failed for {company.domain} ({reason}): "
                      f"{type(exc).__name__}: {exc}")
                failures[reason] = failures.get(reason, 0) + 1

            if refresh.pending(company):
                # A refresh never costs a company what it had: whatever was not confirmed again is
                # put back, and a request that failed leaves its stored research standing.
                refresh.finish(company, failure=reason)
                if reason:
                    print(f"  [WARN] refreshing {company.domain} stopped ({reason}); its stored research is kept")
                    log_event("research_refresh_failed", domain=company.domain, run_id=run_id, reason=reason)
                    failures[reason] -= 1
                    if not failures[reason]:
                        del failures[reason]
                    reason = None

            # The official-site pass runs after every terminal Gemini outcome,
            # including provider failures. It can add verified facts and
            # provenance, but failure_reason keeps an operational failure
            # non-terminal and visible; the profiler can never turn it into a
            # successful enrichment.
            await _profile_official_site(
                company, checkpoint_save, run_id, ensure_owned,
                failure_reason=reason, checkpoint_load=checkpoint_load,
            )
            checkpoint_status = "failed" if reason else "done"
            payload: dict[str, Any] = {
                "company": company.model_dump(mode="json"),
                "reason": reason,
                "completeness": company.research_outcomes.get("_summary")
                or enrichment_completeness(company),
                "request_version": ENRICH_REQUEST_VERSION,
            }
            if reason:
                payload["provider_error"] = _enrichment_failure_metadata(reason, run_id)
            summary = company.research_outcomes.get("_summary")
            if _zero_evidence_review(summary, company.research_outcomes):
                payload["review_recovery_version"] = ENRICHMENT_RECOVERY_VERSION
                payload["review_recovery_attempted"] = True
            if checkpoint_save and not checkpoint_save(
                checkpoint_key, checkpoint_status, payload,
            ):
                raise asyncio.CancelledError()
            done += 1
            if on_progress:
                on_progress("enrich", done, len(todo), company.domain)

    if todo:
        await asyncio.gather(*(one(c) for c in todo))
    return pairs, skipped, failures


# --- discovery top-up ----------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


# Most rounds of grounded search one run may buy, and how many rounds in a row
# may find nothing new before the region counts as exhausted.
DISCOVERY_MAX_ROUNDS = _env_int("RESEARCH_DISCOVERY_MAX_ROUNDS", 8)
DISCOVERY_STALL_ROUNDS = _env_int("RESEARCH_DISCOVERY_STALL_ROUNDS", 2)
# Largest request after round 0. Longer lists come back thinner, not fuller.
DISCOVERY_ASK_CAP = 50


def _restore_discovery_partial(checkpoint: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The rounds an interrupted discovery already paid for, if it saved any."""
    if not checkpoint or checkpoint.get("status") != "started":
        return None
    payload = checkpoint.get("payload") or {}
    if not payload.get("partial") or not payload.get("rounds"):
        return None
    return payload


def _discovery_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Where a finished discovery stopped, in the shape an interrupted one is resumed from, so that the same search
    can go on when companies leave the count during research. A manifest saved before this was kept is read from its
    figures: the rounds already used are never used again."""
    saved = payload.get("state")
    figures = payload.get("discovery_stats") or {}
    state = dict(saved) if isinstance(saved, dict) else {
        "rounds": figures.get("discovery_rounds") or 0,
        "stalled": DISCOVERY_STALL_ROUNDS if figures.get("discovery_exhausted") else 0,
        "counts": {**(figures.get("excluded_before_discovery") or {}),
                   "unlocated_matches": figures.get("unlocated_matches") or 0},
    }
    for name in ("candidates", "surplus"):
        state[name] = list(payload.get(name) or [])
    for name in ("left_out_by_location", "left_out_by_fit"):
        state[name] = list(figures.get(name) or [])
    state["seen"] = sorted({*(state.get("seen") or []), *(
        c["domain"] for name in ("candidates", "surplus", "left_out_by_location", "left_out_by_fit")
        for c in state[name])})
    return state


def _next_ask(limit: int, remaining: int, returned: int, added: int) -> int:
    """How many companies the next round asks for: enough that, at the share of
    answers that just proved useful, the remaining target is covered."""
    useful = max(added / returned, 0.25) if returned else 0.25
    return max(10, min(DISCOVERY_ASK_CAP, int(-(-remaining // useful))))


def _discovery_stats_snapshot(stats: DiscoveryStats) -> dict[str, Any]:
    """The search figures saved with a finished discovery, so a restart that reuses
    its candidates can still report how they were found."""
    return {
        "discovery_rounds": stats.discovery_rounds,
        "discovery_stop_reason": stats.discovery_stop_reason,
        "discovery_exhausted": stats.discovery_exhausted,
        "discovery_error": stats.discovery_error,
        "excluded_before_discovery": stats.excluded_before_discovery,
        "left_out_by_location": stats.left_out_by_location,
        "left_out_by_fit": stats.left_out_by_fit,
        "unlocated_matches": stats.unlocated_matches,
        "moved_domains": stats.moved_domains,
        **({"discovery_search": stats.discovery_search} if stats.discovery_search else {}),
    }


def _restore_discovery_stats(stats: DiscoveryStats, checkpoint: Optional[dict[str, Any]]) -> None:
    saved = ((checkpoint or {}).get("payload") or {}).get("discovery_stats") or {}
    for name in (*_discovery_stats_snapshot(stats), "discovery_search"):
        if name in saved:
            setattr(stats, name, saved[name])
    stats.discovery_surplus = list(((checkpoint or {}).get("payload") or {}).get("surplus") or [])


def _own_run_domains(
    conn: SupabaseConn, run_id: str, domains: list[str],
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]],
) -> tuple[set[str], set[str]]:
    """(the companies that belong to THIS run, those of them already scored under it).

    Belonging is what stops a restart taking the run's own companies for duplicates.

    A company is the run's own when it was scored under the run id, when the run recorded
    saving it (``db.run_claims``, written with the company when the run persists it), or when
    this run's job already researched it: an ``enrich:<domain>`` checkpoint exists in
    whatever state. The last two are what cover a worker that stopped after saving researched
    companies but before scoring them; scores alone cannot, and without them those companies
    look like another run's research and are dropped as duplicates after a restart. The
    record on the company needs no job, so it holds for a command-line run too; the
    checkpoints still cover a company saved before the record existed."""
    scored = {r["domain"] for r in db.select_all(
        conn, "scores", key="domain", select="domain", run_id=f"eq.{run_id}")}
    own = set(scored) | db.claimed_by_run(conn, run_id, domains)
    if checkpoint_load is not None:
        for domain in domains:
            if domain in own:
                continue
            try:
                saved = checkpoint_load(f"enrich:{domain}")
            except Exception:
                saved = None
            if saved:
                own.add(domain)
    return own, scored


def _same_company_in_pairs(
    pairs: list[tuple[CompanyCandidate, Company]], scored: set[str],
) -> tuple[list[tuple[CompanyCandidate, Company]], list[dict[str, Any]]]:
    """One company, one record, after research has said who each company is.

    Research records a company's proven aliases (a redirect its new site confirms) and its
    legal name, so two domains of one company can be told apart from two companies here even
    when discovery named them differently. The record already scored under this run is kept;
    otherwise the first. Returns the pairs to carry on with, and an outcome for each dropped."""
    registry = identity.IdentityRegistry()
    order = sorted(range(len(pairs)), key=lambda i: (pairs[i][1].domain not in scored, i))
    dropped_at: dict[int, identity.SameCompany] = {}
    for i in order:
        company = pairs[i][1]
        who = identity.researched_identity(company)
        same = registry.claim(company.domain, who["name"] or pairs[i][0].name, who["aliases"], who["legal_name"])
        if same is not None:
            dropped_at[i] = same
    kept = [pair for i, pair in enumerate(pairs) if i not in dropped_at]
    outcomes = [{
        "domain": pairs[i][1].domain, "outcome": "duplicate", "reason": exclusion.EXCLUDED_SAME_BATCH,
        "matched_by": same.via, "duplicate_of": same.domain,
    } for i, same in sorted(dropped_at.items())]
    return kept, outcomes


_SURPLUS_KEPT = 30
_SURPLUS_DAYS = 45


def _last_discovery(conn: Any, region: str) -> dict[str, Any]:
    """What the newest finished discovery of this region saved. Nothing when it cannot be read."""
    since = (datetime.now(timezone.utc) - timedelta(days=_SURPLUS_DAYS)).isoformat()
    try:
        rows = conn.select("agent_job_checkpoints", checkpoint_key="eq.discovery", status="eq.done",
                           updated_at=f"gte.{since}", select="payload", order="updated_at.desc", limit=10)
    except Exception:
        return {}
    return next((p for row in rows if (p := row.get("payload") or {}).get("region") == region), {})


def _surplus_of(discovery: dict[str, Any]) -> list[CompanyCandidate]:
    """What a saved discovery left over."""
    try:
        return [CompanyCandidate.model_validate(c) for c in discovery.get("surplus") or []]
    except Exception:
        return []


def _placed(
    candidate: CompanyCandidate, decision: exclusion.Decision, verdict: Optional[hq_screen.Verdict],
    scope: geo_scope.RunScope,
) -> tuple[int, Optional[hq_screen.Verdict]]:
    """(the order it is researched in, why it is left out for its location or None)."""
    if decision.verdict == exclusion.OWN_RUN or decision.at_home:
        return hq_screen.CONFIRMED, None
    if verdict is not None and verdict.place == hq_screen.OUTSIDE:
        return hq_screen.DOUBTFUL, verdict
    inside = verdict is not None and verdict.place == hq_screen.INSIDE
    if decision.outside:
        # Its stored headquarters is outside, but weakly sourced or old.
        if inside:
            candidate.refresh_fields = ["headquarters"]
        elif decision.hq_doubt == exclusion.DOUBT_OUTDATED:
            return hq_screen.DOUBTFUL, None      # looked up again before it is believed
        else:
            return hq_screen.DOUBTFUL, hq_screen.Verdict(
                hq_screen.OUTSIDE, decision.outside, basis="stored_research")
    return hq_screen.rank(candidate, verdict, scope), None


async def _discover_candidates(
    provider: Any, conn: SupabaseConn, cfg: Config, region: str, limit: int, run_id: str,
    stats: DiscoveryStats, on_progress: Optional[ProgressFn],
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]],
    ensure_owned: Optional[Callable[[], None]],
    partial: Optional[dict[str, Any]],
) -> list[CompanyCandidate]:
    """Find `limit` ELIGIBLE companies, not `limit` companies with the researched
    ones removed afterwards.

    Each round asks Gemini (grounded search, unchanged) for companies, drops the
    ones this run already saw, and judges the rest against everything stored with
    `exclusion.ResearchedIndex` -- before enrichment, claim or scoring, so an
    excluded company costs nothing but the search that returned it. Rounds repeat,
    each with a different focus and with the researched companies named in the
    prompt, until the target is reached, the region is exhausted (several rounds
    in a row add nothing), or the round budget is spent. A short result is a
    result, reported through `stats`, not an error.

    Where a company is headquartered is settled here too, before anything is paid for
    it: its own site is read first (`hq_screen`, free), and one that does not settle it
    is looked up for a fraction of a cent (`hq_lookup`). One placed outside the run, or
    that nothing places in it, is left out and does not use up the target; the rounds go
    on until other companies fill it. Only as many are looked up as the target needs.

    ``partial`` is a search to go on with: one that was interrupted, or this run's own finished one when companies
    left the count during research (``limit`` is then larger than what it holds). What it left over is judged first
    (free, no new search), and the rounds it already used count toward the limit.
    """
    limit = max(limit, int((partial or {}).get("limit") or 0))
    stats.discovery_target = limit
    stats.discovery_error = None
    scope = geo_scope.run_scope(cfg, region)
    checking = bool(scope.states) and hq_screen.enabled()

    async def look_up(some: list[CompanyCandidate], done: int) -> dict[str, hq_lookup.Looked]:
        if not checking or not some:
            return {}
        if on_progress:
            on_progress("discover", done, limit, "checking headquarters")
        return await hq_lookup.look_up(some, scope, run_id=run_id, ask_google=getattr(provider, "locate", None),
                                       said_before=getattr(provider, "said", None))

    async def unfit(some: list[CompanyCandidate], done: int) -> dict[str, fit_screen.Misfit]:
        """Free, and asked before the headquarters look-up, which is not."""
        if not some or not fit_screen.enabled(isinstance(provider, serper_search.SerperDiscovery)):
            return {}
        if on_progress:
            on_progress("discover", done, limit, "checking that the companies fit")
        found = await fit_screen.screen(some, cfg)
        stats.left_out_by_fit += [{"domain": c.domain, "name": c.name, **found[c.domain].as_dict()}
                                  for c in some if c.domain in found]
        return found

    def leave_out(candidate: CompanyCandidate, why: hq_screen.Verdict) -> None:
        stats.left_out_by_location.append(
            {"domain": candidate.domain, "name": candidate.name,
             **{k: v for k, v in why.as_dict().items() if k != "place"}})

    if not exclusion.enabled():
        stats.discovery_rounds, stats.discovery_stop_reason = 1, "single_pass"
        once = deduplicate_and_resolve(await provider.discover(region=region, limit=limit))
        misfits = await unfit(once, 0)
        once = [c for c in once if c.domain not in misfits]
        checked = await hq_screen.screen(once, scope)
        looked = await look_up(
            [c for c in once if checked.get(c.domain, hq_lookup.OPEN).place == hq_screen.UNKNOWN], 0)
        kept, tally = [], exclusion.ExclusionCounts(unsuitable=len(misfits))
        for candidate in once:
            why = hq_lookup.settle(candidate, checked.get(candidate.domain), looked.get(candidate.domain),
                                   scope) if checking else None
            if why is not None:
                tally.add_location(why.basis)
                leave_out(candidate, why)
            else:
                kept.append(candidate)
        if stats.left_out_by_location or misfits:
            stats.excluded_before_discovery = tally.location()
        return sorted(kept, key=lambda c: hq_screen.rank(c, checked.get(c.domain), scope))[:limit]

    # What this run already saved is its own, scored or not: a rerun that searches again (no
    # discovery manifest to reuse) must not drop those companies as researched by someone else
    # and research others in their place.
    own = {r["domain"] for r in db.select_all(
        conn, "scores", key="domain", select="domain", run_id=f"eq.{run_id}")}
    own |= db.run_saved_domains(conn, run_id)
    index = exclusion.ResearchedIndex.load(conn, scope, own)
    stored_hint = index.prompt_exclusions()

    counts = exclusion.ExclusionCounts()
    eligible: list[CompanyCandidate] = []
    seen: set[str] = set()
    rejected: list[tuple[str, str]] = []
    waiting: list[CompanyCandidate] = []        # what the search being continued left over
    rounds = stalled = 0
    if partial:
        eligible = [CompanyCandidate.model_validate(c) for c in partial.get("candidates", [])]
        seen = set(partial.get("seen", []))
        rejected = [tuple(r) for r in partial.get("rejected", [])]
        counts = exclusion.ExclusionCounts(**{
            k: int(v) for k, v in (partial.get("counts") or {}).items()
            if k in exclusion.ExclusionCounts.__dataclass_fields__})
        rounds, stalled = int(partial.get("rounds", 0)), int(partial.get("stalled", 0))
        # "held_back": kept by a version that researched them when a run ended short.
        waiting = [CompanyCandidate.model_validate(c)
                   for c in [*partial.get("held_back", []), *partial.get("surplus", [])]]
        stats.left_out_by_location = list(partial.get("left_out_by_location", []))
        stats.left_out_by_fit = list(partial.get("left_out_by_fit", []))
    eligible_keys = {normalize_domain(c.domain) for c in eligible}
    same_batch = identity.IdentityRegistry()
    for held in eligible:
        same_batch.hold(held.domain, held.name)
    # Discovery with plain searches (discovery/serper_search.py) goes on where this run, or the last run of this
    # region, stopped. It recognises stored companies by itself, before paying to look one up.
    plain = provider if isinstance(provider, serper_search.SerperDiscovery) else None
    last = _last_discovery(conn, region) if (plain or pipeline_v2.enabled()) and not partial else {}
    if plain:
        plain.resume((partial or last.get("state") or {}).get("search"), same_run=bool(partial))

    def known(domain: str, name: str) -> Optional[str]:
        match = index.match(domain, name)
        return match.stored.domain if match else None

    cap = exclusion.prompt_exclude_max()
    last_returned = last_added = 0
    stop: Optional[str] = None

    async def admit(batch: list[CompanyCandidate], moved: dict[str, site_screen.Move]) -> int:
        """Judge one batch and add what this run may research. Returns how many were added."""
        usable = []
        for candidate, decision in zip(batch, index.classify(conn, batch)):
            move = moved.get(candidate.domain)
            if move and decision.eligible:
                # A company that moved may already be stored, or held, under its new domain.
                known = index.match(move.target)
                if ((known and known.stored.domain != decision.domain)
                        or same_batch.check(move.target) is not None):
                    counts.same_company_in_batch += 1
                    rejected.append((candidate.name or candidate.domain, candidate.domain))
                    continue
                if not move.renamed:
                    stats.moved_domains.append({"domain": candidate.domain, "moved_to": move.target})
                    rejected.append((candidate.name or candidate.domain, candidate.domain))
                    continue
            counts.add(decision)
            if not decision.eligible:
                rejected.append((candidate.name or candidate.domain, candidate.domain))
                if decision.verdict == exclusion.EXCLUDED_OUTSIDE:
                    leave_out(candidate, hq_screen.Verdict(
                        hq_screen.OUTSIDE, decision.outside or "", basis="stored_research"))
            elif normalize_domain(decision.domain) not in eligible_keys:
                usable.append((candidate, decision, move))
        # Free, and before the target is filled: an out-of-state company takes nobody's place.
        checked = await hq_screen.screen(
            [c for c, d, _ in usable if d.verdict != exclusion.OWN_RUN and not d.at_home], scope)
        ranked = []
        for candidate, decision, move in usable:
            order, why_out = _placed(candidate, decision, checked.get(candidate.domain), scope)
            if why_out is not None:
                counts.add_location(why_out.basis)
                rejected.append((candidate.name or candidate.domain, candidate.domain))
                leave_out(candidate, why_out)
            else:
                ranked.append((order, candidate, decision, move))
        ranked.sort(key=lambda item: item[0])
        added = 0
        while ranked:
            room = limit - len(eligible)
            if room <= 0:
                if pipeline_v2.enabled():       # looked up only if a later run needs them
                    spare = _SURPLUS_KEPT - len(stats.discovery_surplus)
                    stats.discovery_surplus += [c.model_dump(mode="json") for order, c, d, _ in ranked
                                                if order != hq_screen.DOUBTFUL
                                                and normalize_domain(d.domain) not in eligible_keys][:max(spare, 0)]
                break
            # Only the next companies the target still needs are looked up, so nothing is paid for the rest.
            now, ranked = ranked[:room], ranked[room:]
            # A company already stored was judged by its research; only a new one is asked about.
            misfits = await unfit([c for _, c, d, _ in now if not d.matched_by and d.verdict != exclusion.OWN_RUN], len(eligible))
            counts.unsuitable += len(misfits)
            rejected.extend((c.name or c.domain, c.domain) for _, c, _, _ in now if c.domain in misfits)
            now = [item for item in now if item[1].domain not in misfits]
            looked = await look_up([c for order, c, _, _ in now if order != hq_screen.CONFIRMED], len(eligible))
            for order, candidate, decision, move in now:
                key = normalize_domain(decision.domain)
                if key in eligible_keys:
                    continue
                if checking and order != hq_screen.CONFIRMED:
                    found_at = looked.get(candidate.domain)
                    why_out = hq_lookup.settle(candidate, checked.get(candidate.domain), found_at, scope)
                    if decision.outside and why_out is None:
                        # Its stored headquarters is elsewhere and out of date: believed until a source moves it.
                        if found_at is not None and found_at.verdict.place == hq_screen.INSIDE:
                            candidate.refresh_fields = ["headquarters"]
                        else:
                            why_out = hq_screen.Verdict(hq_screen.OUTSIDE, decision.outside, basis="stored_research")
                    if why_out is not None:
                        counts.add_location(why_out.basis)
                        rejected.append((candidate.name or candidate.domain, candidate.domain))
                        leave_out(candidate, why_out)
                        continue
                # One company is researched once per batch, whichever of its domains or names came back.
                if ((move and same_batch.check(move.target) is not None)
                        or same_batch.claim(candidate.domain, candidate.name) is not None):
                    counts.same_company_in_batch += 1
                    rejected.append((candidate.name or candidate.domain, candidate.domain))
                    continue
                if move:
                    same_batch.hold(candidate.domain, aliases=[move.target])
                eligible_keys.add(key)
                eligible.append(candidate)
                added += 1
        return added

    if len(eligible) < limit:
        stats.discovery_surplus = []            # judged again below; what is still not needed is kept again
        if waiting:
            await admit(waiting, {})
    elif partial:
        stats.discovery_surplus = list(partial.get("surplus", []))

    # Companies an earlier search of this region returned and did not need: judged like
    # any other candidate, so anything researched since is left out, and free.
    reused = _surplus_of(last) if pipeline_v2.enabled() else []
    if reused:
        seen.update(c.domain for c in reused)
        await admit(reused, {})

    def _report() -> None:
        stats.discovery_rounds = rounds
        stats.excluded_before_discovery = counts.as_dict()
        stats.unlocated_matches = counts.unlocated_matches
        if plain:
            stats.discovery_search = plain.report()
        if on_progress:
            on_progress("discover", len(eligible), limit,
                        f"new companies found (search round {rounds})")

    def _state() -> dict[str, Any]:
        return {
            "partial": True, "rounds": rounds, "stalled": stalled, "seen": sorted(seen), "limit": limit,
            "candidates": [c.model_dump(mode="json") for c in eligible],
            "surplus": list(stats.discovery_surplus),
            "rejected": [list(r) for r in rejected],
            "left_out_by_location": stats.left_out_by_location, "left_out_by_fit": stats.left_out_by_fit,
            "counts": {k: getattr(counts, k) for k in exclusion.ExclusionCounts.__dataclass_fields__},
            **({"search": plain.state()} if plain else {}),
        }

    while stop is None:
        if len(eligible) >= limit:
            stop = "target_reached"
        elif rounds >= (plain.rounds_allowed(DISCOVERY_MAX_ROUNDS) if plain else DISCOVERY_MAX_ROUNDS):
            stop = "round_limit"
        elif stalled >= DISCOVERY_STALL_ROUNDS:
            stop = "exhausted"
        if stop in ("round_limit", "exhausted") and plain and plain.widen(rounds, stop):
            stop, stalled = None, 0         # companies are missing: Google is asked for the rest
        if stop:
            break
        if ensure_owned:
            ensure_owned()
        ask = limit if rounds == 0 else _next_ask(limit, limit - len(eligible), last_returned, last_added)
        hint: list[tuple[str, str]] = []
        for name, domain in [(c.name or c.domain, c.domain) for c in eligible] + rejected + stored_hint:
            if all(domain != d for _, d in hint):
                hint.append((name, domain))
        # Emit progress BEFORE the (long) grounded-search call so the job row,
        # and therefore the dashboard, shows the discovery stage is active
        # instead of sitting at done=0 for the whole round. `done` stays the
        # real count of eligible companies found so far (0 on the first round),
        # never a fabricated figure; only the stage detail advances. The
        # post-round `_report()` below still records the round's results.
        if on_progress:
            on_progress("discover", len(eligible), limit,
                        f"Searching (round {rounds + 1})...")
        try:
            found = await _call_with_compatible_kwargs(
                provider.discover, region=region, limit=ask, round_index=rounds, exclude=hint[:cap],
                **({"known": known} if plain else {}))
        except DiscoveryError as exc:
            if rounds == 0 and not partial:
                raise  # nothing was ever found: a broken provider, not an empty region
            stop, stats.discovery_error = "provider_error", str(exc)[:300]
            break
        returned = deduplicate_and_resolve(found)
        batch = [c for c in returned if c.domain not in seen]
        seen.update(c.domain for c in batch)
        moved = await site_screen.screen(batch) if pipeline_v2.enabled() else {}
        placed_before = len(stats.left_out_by_location) + len(stats.left_out_by_fit)
        added = await admit(batch, moved)
        rounds += 1
        last_returned, last_added = len(returned), added
        # New companies in the wrong place, or that do not fit, do not show that the region has run out.
        new_ones = len(stats.left_out_by_location) + len(stats.left_out_by_fit) > placed_before
        stalled = 0 if added or new_ones else stalled + 1
        if rounds == 1 and not returned and not (plain and plain.widen(rounds, "no_results")):
            stop = "no_results"  # an empty answer is an answer; same as before top-up existed
        rejected[:] = rejected[-cap:] if cap else []
        _report()
        if checkpoint_save and not checkpoint_save("discovery", "started", _state()):
            raise asyncio.CancelledError()

    stats.discovery_stop_reason = stop
    stats.discovery_exhausted = stop == "exhausted"
    _report()
    stats.discovery_state = _state()
    return eligible[:limit]



async def run_discovery(
    cfg: Config,
    region: Optional[str] = None,
    limit: int = 100,
    conn: Optional[SupabaseConn] = None,
    run_id: Optional[str] = None,
    label: Optional[str] = None,
    use_cache: bool = True,
    on_progress: Optional[ProgressFn] = None,
    auto_qualify_top: Optional[int] = None,
    auto_qualify_tiers: Optional[str] = None,
    auto_pipeline: bool = True,
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]] = None,
    ensure_owned: Optional[Callable[[], None]] = None,
) -> DiscoveryStats:
    """Discover, research, score, and export prospects for one region.

    `region` defaults to the active region in the ICP config, so a run needs no
    arguments at all. Raises DiscoveryError if discovery itself cannot run --
    an empty result and a broken provider must not look the same.

    `auto_pipeline` (default True -- this is what makes a normal run, e.g.
    from the Dashboard's "Start research", automatic with no flag): every
    Tier A/B company this run scores (undisqualified, ranked by score, capped
    at icp.yaml's outreach.auto_qualify_top_n) is automatically qualified
    (LLM pain summary), has contacts looked up (Hunter.io), and -- if
    OUTREACH_API_BASE is configured -- is handed off to the Outreach Agent to
    become a cached prospect + a drafted (never auto-sent) campaign. See
    _auto_qualify_and_contact and _handoff_to_outreach.

    `auto_qualify_top`, when given, OVERRIDES auto_pipeline's cap with an
    explicit N instead of the configured default -- this is what the CLI's
    `--auto-qualify-top` flag drives, after its own cost confirmation (see
    cli.py). `auto_qualify_tiers` ("A", "AB" or "ABC") is the other way to choose: every Tier A (or Tier A and B,
    or Tier A, B and C) company the run scores is selected, with no count. It excludes `auto_qualify_top`: a run is asked for a
    count or a tier, never both (`DiscoveryError`). Passing `auto_pipeline=False` with `auto_qualify_top=None` skips
    qualify/contacts/hand-off entirely (the CLI's default -- a person must
    explicitly opt in there, since it spends real quota with no automatic
    cap-based safety rail beyond what --auto-qualify-top itself asks for).
    """
    if auto_qualify_tiers is not None:
        # Before anything is spent: a count and a tier are two ways to choose, never both.
        if auto_qualify_tiers not in handoff.TIER_MODES:
            raise DiscoveryError(f"auto_qualify_tiers must be one of {sorted(handoff.TIER_MODES)}, not {auto_qualify_tiers!r}")
        if auto_qualify_top:          # 0 beside a tier means "remember the tiers, stop after scoring"
            raise DiscoveryError("choose either a Top N count or a tier selection (auto_qualify_tiers), not both")
    region = cfg.resolve_region(region)
    rid = run_id or datetime.now().strftime("disc-%Y%m%d-%H%M%S")
    stats = DiscoveryStats(region=region, run_id=rid)

    owns_conn = conn is None
    conn = conn or db.connect()
    # One spending limit for every Gemini request this run makes (run_budget).
    budget = run_budget.scope(conn, rid, limit)
    budget.__enter__()
    try:
        if ensure_owned:
            ensure_owned()
        h = cfg.http

        # --- 1. discover ---
        if on_progress:
            on_progress("discover", 0, 1, region)

        async def search(target: int, state: Optional[dict[str, Any]]) -> tuple[str, list[CompanyCandidate]]:
            left = max(target - limit, 0)        # companies found earlier that no longer count: not shown as progress

            def report(stage: str, done: int, total: int, detail: str) -> None:
                on_progress(stage, max(done - left, 0), total - left, detail)

            async with Fetcher(
                user_agent=h["user_agent"], per_host_delay=float(h["per_host_delay_seconds"]),
                timeout=float(h["timeout_seconds"]), cache_ttl_hours=float(h["cache_ttl_hours"]),
                max_concurrency=int(h["max_concurrency"]), use_cache=use_cache,
            ) as fetcher:
                plain, why_not = serper_search.choice()
                provider = (serper_search.SerperDiscovery if plain else WebSearchProvider)(
                    fetcher=fetcher, cfg=cfg, run_id=rid)
                if why_not:     # asked for, but not allowed or not set up: Google is used, and this says why
                    print(f"  [WARN] {serper_search.SWITCH} is set but not used: {why_not}")
                    stats.discovery_search = {"provider": provider.name, "serper_not_used": why_not}
                found = await _discover_candidates(
                    provider, conn, cfg, region, target, rid, stats, report if on_progress else None,
                    checkpoint_save, ensure_owned, state)
            stats.discovery_target = limit
            return provider.name, found

        def save_manifest() -> None:
            """Every company the search settled on, and where it stopped: a restart repeats none of it."""
            if ensure_owned:
                ensure_owned()
            state = {k: v for k, v in (stats.discovery_state or {}).items()
                     if k in ("rounds", "stalled", "seen", "rejected", "counts", "search")}
            if checkpoint_save and not checkpoint_save("discovery", "done", {
                "provider_name": provider_name,
                "candidates": [candidate.model_dump(mode="json") for candidate in candidates],
                "discovery_stats": _discovery_stats_snapshot(stats),
                "region": region, "surplus": stats.discovery_surplus,
                **({"state": state} if state else {}),
            }):
                raise asyncio.CancelledError()

        discovery_checkpoint = checkpoint_load("discovery") if checkpoint_load else None
        restored_manifest = _restore_discovery_manifest(discovery_checkpoint)
        stats.discovery_target = limit
        if restored_manifest is not None:
            provider_name, candidates = restored_manifest
            _restore_discovery_stats(stats, discovery_checkpoint)
            stats.discovery_state = _discovery_state(discovery_checkpoint["payload"])
        else:
            partial = _restore_discovery_partial(discovery_checkpoint)
            if not partial and checkpoint_save and not checkpoint_save("discovery", "started", {}):
                raise asyncio.CancelledError()
            provider_name, candidates = await search(limit, partial)
            save_manifest()
        stats.discovered = len(candidates)
        if on_progress:
            on_progress("discover", 1, 1, f"{len(candidates)} companies")

        if not candidates:
            return stats

        # Steps 1b to 3 run on one batch at a time: what the search found, and then, while companies leave the
        # count during research (headquartered outside the run after all, or one this database already holds), others
        # to take their place. Everything a batch found is saved before the next is looked for, and the same search
        # goes on: its leftovers first, then the rounds it has not used. It ends when the target is met or the search
        # has nothing more to give, so a run can still end short, and says so.
        scope = geo_scope.run_scope(cfg, region)
        matches: dict[str, Match] = {}
        match_reasons: dict[str, str] = {}
        reeligible: set[str] = set()
        pairs: list[tuple[CompanyCandidate, Company]] = []
        lineage_blocked: list[str] = []
        skipped = 0
        enrich_failures: dict[str, int] = {}

        def enrich_progress(stage: str, done: int, total: int, detail: str) -> None:
            on_progress(stage, len(pairs) + done, len(pairs) + total, detail)

        batch = candidates
        while batch:
            counted = stats.eligible_found
            # --- 1b. global dedup: the same classifier the top-up loop used ---
            # The loop already kept researched companies out of the target; this
            # re-reads the stored companies (another job may have saved one since)
            # and applies the same rules. A company found by an earlier run is
            # matched, never re-created. Domains this run already scored are its own
            # (a resumed/re-run run_id), not duplicates. See discovery/exclusion.py:
            # a company researched in this run's state, or settled anywhere
            # (qualified, suppressed, disqualified), is a duplicate; one found by this
            # run's own region is too, wherever its headquarters is; one stored under
            # another region, or with no known region or state, stays eligible and
            # re-enters. A company this run's job already researched is the run's own
            # (see _own_run_domains), never a duplicate of itself after a restart.
            own, scored_here = _own_run_domains(conn, rid, [c.domain for c in batch], checkpoint_load)
            index = exclusion.ResearchedIndex.load(conn, scope, own, legacy=not exclusion.enabled())
            fresh = []
            for c, decision in zip(batch, index.classify(conn, batch)):
                if decision.verdict in (exclusion.FRESH, exclusion.OWN_RUN):
                    fresh.append(c)
                elif decision.eligible:
                    # Resolve to the stored domain so a name-match updates the
                    # existing row instead of inserting a second company.
                    if decision.domain != c.domain:
                        c = c.model_copy(update={"domain": decision.domain})
                    if decision.domain not in reeligible:
                        reeligible.add(decision.domain)
                        fresh.append(c)
                else:
                    matches.setdefault(decision.domain, Match(decision.domain, decision.matched_by or "domain"))
                    match_reasons.setdefault(decision.domain, decision.verdict)
                    provider_rows = [{
                        "domain": decision.domain, "provider_name": c.source or provider_name, "url": c.source_url,
                        "discovered_at": c.discovered_at.isoformat() if c.discovered_at else None,
                    }]
                    try:
                        db.save_discovery_sources(conn, provider_rows)
                    except db.SupabaseError as exc:
                        print(f"  [WARN] discovery_sources save failed: {exc}")
            stats.eligible_found += len(fresh)

            # --- 2. enrich (skips companies already researched) ---
            covered = pipeline_v2.RUN_STATES.set(scope.states)
            try:
                with leadership_check.scored_next():
                    found, reused, failures = await _enrich_all(
                        conn, fresh, region, enrich_progress if on_progress else None,
                        checkpoint_load=checkpoint_load,
                        checkpoint_save=checkpoint_save,
                        ensure_owned=ensure_owned,
                        run_id=rid,
                    )
            finally:
                pipeline_v2.RUN_STATES.reset(covered)
            skipped += reused
            for reason, count in failures.items():
                enrich_failures[reason] = enrich_failures.get(reason, 0) + count
            researched = {candidate.domain for candidate, _ in found}
            blocked = sorted(c.domain for c in fresh if c.domain not in researched)
            lineage_blocked += blocked
            stats.company_outcomes.extend(
                {"domain": domain, "outcome": "failed", "reason": "lineage_unavailable"}
                for domain in blocked
            )
            # Research now says who each company is. A second record of one company (a shared
            # name, a proven alias, the same legal name) is never scored twice; a record whose
            # alias is a stored company this run excludes is that company, not a new one.
            # Judged against the companies this run already holds, which come first and so are the ones kept.
            held = {company.domain for _, company in pairs}
            found, same_company = _same_company_in_pairs([*pairs, *found], scored_here)
            found = [(candidate_, company_) for candidate_, company_ in found if company_.domain not in held]
            stats.company_outcomes.extend(same_company)
            stats.same_company_in_batch += len(same_company)
            stats.eligible_found = max(stats.eligible_found - len(same_company), 0)
            kept_pairs = []
            for candidate_, company_ in found:
                alias_hit = None
                if company_.domain not in own:
                    who = identity.researched_identity(company_)
                    probes = [SimpleNamespace(domain=a, name=None) for a in who["aliases"]]
                    for decision_ in index.classify(conn, probes) if probes else []:
                        if not decision_.eligible:
                            alias_hit = decision_
                            break
                if alias_hit is None:
                    kept_pairs.append((candidate_, company_))
                    continue
                matches.setdefault(alias_hit.domain, Match(alias_hit.domain, "alias"))
                match_reasons.setdefault(alias_hit.domain, alias_hit.verdict)
                stats.eligible_found = max(stats.eligible_found - 1, 0)
            if ensure_owned:
                ensure_owned()

            # --- 3. persist ---
            # claim_company is an atomic insert-if-absent: if a concurrent run
            # created this company between our check and now, we lose the claim
            # and treat it as an existing match instead of overwriting it.
            rows = []
            for candidate, company in kept_pairs:
                if ensure_owned:
                    ensure_owned()
                # Research may place a company outside the run. It is stored and scored as ever;
                # the mark keeps it out of this run's selection, qualification and contact search.
                outside = geo_scope.record(scope, company, rid)
                # The run's name goes on the company as it is saved, in the same write, so a stop
                # after this point still leaves a record of whose company it is (see db.RUN_CLAIMS_KEY).
                company.research_outcomes = db.with_run_claim(company.research_outcomes, rid)
                claimed_now = db.claim_company(conn, company)
                if (not claimed_now and company.domain not in own
                        and company.domain not in reeligible):
                    matches[company.domain] = Match(company.domain, "domain")
                    stats.eligible_found = max(stats.eligible_found - 1, 0)
                    continue
                if not claimed_now:
                    # An existing row this run goes on with (its own, or a re-eligible company):
                    # name the run on it now rather than at scoring, which a stop could precede.
                    db.record_run_claim(conn, company.domain, rid)
                if outside:
                    stats.eligible_found = max(stats.eligible_found - 1, 0)     # it never counts toward the target
                    stats.outside_after_research.append(
                        {"domain": company.domain, "name": company.name, "reason": outside})
                pairs.append((candidate, company))
                rows.append({
                    "domain": candidate.domain,
                    "provider_name": candidate.source or provider_name,
                    "url": candidate.source_url,
                    "discovered_at": (candidate.discovered_at.isoformat()
                                      if candidate.discovered_at else None),
                })
            try:
                db.save_discovery_sources(conn, rows)
            except db.SupabaseError as exc:
                print(f"  [WARN] discovery_sources save failed: {exc}")
            conn.commit()

            wanted = limit - stats.eligible_found
            if (wanted <= 0 or stats.eligible_found - counted >= len(batch)
                    or stats.discovery_state is None or stats.discovery_stop_reason == "single_pass"):
                break
            _, everything = await search(len(candidates) + wanted, {
                **stats.discovery_state, "limit": 0,
                "candidates": [c.model_dump(mode="json") for c in candidates]})
            known = {c.domain for c in candidates}
            batch = [c for c in everything if c.domain not in known]
            candidates = [*candidates, *batch]
            save_manifest()

        stats.enrichment_summary = _enrichment_summaries([company for _, company in pairs])
        stats.enriched = max(0, sum(
            summary.get("status") == "complete"
            for summary in stats.enrichment_summary.values()
        ) - skipped)
        stats.enrich_complete_with_gaps = sum(
            summary.get("status") == "complete_with_gaps"
            for summary in stats.enrichment_summary.values()
        )
        stats.enrich_skipped = skipped
        stats.enrich_failures = enrich_failures
        stats.enrich_partial = sum(
            summary.get("status") == "partial"
            for summary in stats.enrichment_summary.values()
        )
        stats.enrich_needs_review = sum(
            summary.get("status") == "needs_review"
            for summary in stats.enrichment_summary.values()
        )

        stats.existing_matches = [{"domain": m.domain, "matched_by": m.matched_by}
                                  for m in matches.values()]
        stats.duplicates_existing = len(stats.existing_matches)
        if matches:
            match_domains = sorted(matches)
            in_list = f"in.({','.join(match_domains)})"
            qualified_domains = {
                row["domain"] for row in conn.select(
                    "qualifications", domain=in_list, select="domain",
                )
            }
            statuses = {
                row["domain"]: row.get("status") for row in conn.select(
                    "companies", domain=in_list, select="domain,status",
                )
            }
            suppressed_domains = set(db.load_suppression(conn))
            for match in matches.values():
                if match.domain in qualified_domains:
                    reason = "qualified_in_prior_run"
                elif statuses.get(match.domain) == "disqualified":
                    reason = "already_disqualified"
                elif statuses.get(match.domain) == "suppressed" or match.domain in suppressed_domains:
                    reason = "suppressed"
                else:
                    reason = match_reasons.get(match.domain, "already_settled")
                    if reason == exclusion.EXCLUDED_SETTLED:
                        reason = "already_settled"
                stats.company_outcomes.append({
                    "domain": match.domain,
                    "outcome": "duplicate",
                    "reason": reason,
                    "matched_by": match.matched_by,
                })
        stats.reeligible = sum(1 for _, c in pairs if c.domain in reeligible)
        stats.discovered = len(pairs) + stats.duplicates_existing
        if matches:
            db.save_run_matches(conn, rid, stats.existing_matches)

        if not pairs:
            # Everything found already exists: still register the run (so its
            # matches have a run to live under) but score/hand off nothing.
            db.start_run(conn, rid, cfg.raw.get("profile", "default"), 0,
                         label=label or f"discover {region}")
            db.finish_run(conn, rid, notes=(
                f"not researched, lineage unavailable: {', '.join(lineage_blocked)}"
                if lineage_blocked else "all discovered companies already exist"))
            return stats

        # --- 4. ATS + jobs + scoring ---
        def pipeline_progress(done: int, total: int, domain: str) -> None:
            if on_progress:
                on_progress("pipeline", done, total, domain)

        stats.pipeline = await pipeline.run(
            cfg, [c for _, c in pairs], conn, rid,
            use_cache=use_cache, on_progress=pipeline_progress,
            label=label or f"discover {region}",
            skip_scored=checkpoint_save is not None,
            ensure_owned=ensure_owned,
            job_searcher=job_search.make_searcher(rid),
            leaders=True,
            checkpoint_load=checkpoint_load, checkpoint_save=checkpoint_save,
        )

        # --- 5. export ---
        stats.jobs_first_monitor = jobs_first_monitor.run_summary(conn, rid)
        stats.exports = _export_files(conn, rid)

        # --- 6. qualify + contacts + Outreach hand-off for Tier A/B ---
        # `auto_qualify_top=0` is an explicit "skip this" from the caller
        # (e.g. the Dashboard's "Top N" field set to 0) and must be honored
        # as zero, not treated the same as "not provided" (None) -- only
        # None falls through to auto_pipeline's configured default cap.
        top_n = auto_qualify_top if auto_qualify_top is not None else (cfg.auto_qualify_top_n if auto_pipeline else 0)
        stats.auto_qualify_tiers = auto_qualify_tiers
        # Kept for a later "continue this run" (csg.advance): the tiers asked for, or Tier A/B for a count.
        chosen_tiers = auto_qualify_tiers or ("AB" if auto_qualify_top else None)
        if chosen_tiers:
            handoff.record_run_tiers(conn, rid, chosen_tiers, checkpoint_save)
        if auto_qualify_top != 0 and (top_n or auto_qualify_tiers):
            await _call_with_compatible_kwargs(
                _auto_qualify_and_contact,
                conn, rid, top_n, stats, on_progress,
                **({"tiers": auto_qualify_tiers} if auto_qualify_tiers else {}),
                checkpoint_load=checkpoint_load,
                checkpoint_save=checkpoint_save,
                ensure_owned=ensure_owned,
            )
            if stats.qualify or stats.contacts:
                if ensure_owned:
                    ensure_owned()
                describe_run(conn, rid, stats)
                await _call_with_compatible_kwargs(
                    _handoff_to_outreach,
                    cfg, rid, stats, on_progress,
                    checkpoint_load=checkpoint_load,
                    checkpoint_save=checkpoint_save,
                    ensure_owned=ensure_owned,
                )

        return stats
    finally:
        leadership_check.forget(rid)
        budget.__exit__(None, None, None)
        if owns_conn:
            conn.close()


async def resume_stalled(
    cfg: Config,
    run_id: str,
    domains: list[str],
    conn: Optional[SupabaseConn] = None,
    on_progress: Optional[ProgressFn] = None,
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]] = None,
    ensure_owned: Optional[Callable[[], None]] = None,
) -> DiscoveryStats:
    """Continue a run for companies stalled by Gemini processing.

    Unlike run_discovery, this does not re-run discovery. It re-enriches only
    these domains and re-runs the scoring pipeline under the same run_id.
    Gemini is the sole enrichment provider, so successful quota recovery is
    the only path that can complete stalled enrichment.
    """
    if not domains:
        raise ValueError("resume_stalled called with no domains -- nothing to resume")

    rid = run_id
    stats = DiscoveryStats(region="", run_id=rid)

    owns_conn = conn is None
    conn = conn or db.connect()
    try:
        if ensure_owned:
            ensure_owned()
        fetched = [(d, db.get_company(conn, d)) for d in domains]
        missing = [d for d, c in fetched if c is None]
        companies = [c for _, c in fetched if c is not None]
        if missing:
            print(f"  [WARN] resume_stalled: {len(missing)} domain(s) no longer exist, "
                  f"skipping: {', '.join(missing)}")
        if not companies:
            raise DiscoveryError(
                f"none of the {len(domains)} stalled compan{'y' if len(domains) == 1 else 'ies'} "
                f"for run {run_id!r} still exist -- they may have been deleted since this run "
                f"finished. Nothing to resume."
            )
        stats.region = companies[0].region or ""
        stats.discovered = len(companies)

        # --- re-enrich only the stalled ones through the same resumable path ---
        # resume_stalled must not maintain a second enrichment loop: that is
        # how the old to_thread/wait_for timeout survived here after the main
        # path moved to cancellable async calls. Reusing _enrich_all also
        # applies the researched-stage checkpoint, zero-evidence recovery, and
        # official-site profiler resume rules to a restarted worker.
        candidates = [
            CompanyCandidate(
                domain=company.domain,
                name=company.name,
                source="resume",
                source_url=(company.website.value if company.website and isinstance(company.website.value, str) else None),
                industry=company.industry,
                discovered_at=datetime.now(timezone.utc),
            )
            for company in companies
        ]
        with leadership_check.scored_next():
            pairs, skipped, failures = await _enrich_all(
                conn, candidates, companies[0].region or "", on_progress,
                checkpoint_load=checkpoint_load,
                checkpoint_save=checkpoint_save,
                ensure_owned=ensure_owned,
                run_id=rid,
            )
        companies = [company for _, company in pairs]
        if not companies:
            raise DiscoveryError(
                "nothing was resumed: the stored research of these companies could not be "
                "snapshotted first, so none of it was overwritten"
            )
        stats.enrichment_summary = _enrichment_summaries(companies)
        stats.enriched = max(0, sum(
            summary.get("status") == "complete"
            for summary in stats.enrichment_summary.values()
        ) - skipped)
        stats.enrich_complete_with_gaps = sum(
            summary.get("status") == "complete_with_gaps"
            for summary in stats.enrichment_summary.values()
        )
        stats.enrich_skipped = skipped
        stats.enrich_failures = failures
        stats.enrich_partial = sum(
            summary.get("status") == "partial"
            for summary in stats.enrichment_summary.values()
        )
        stats.enrich_needs_review = sum(
            summary.get("status") == "needs_review"
            for summary in stats.enrichment_summary.values()
        )

        # The same geography check a first pass makes: research that arrives on a resume may be the first
        # to say where the company is.
        run_states = geo_scope.run_scope(cfg, run_region(conn, rid) or stats.region)
        for c in companies:
            geo_scope.record(run_states, c, rid)
            db.upsert_company(conn, c)
        conn.commit()

        # --- re-run ATS + jobs + scoring for these domains only ---
        def pipeline_progress(done_: int, total: int, domain: str) -> None:
            if on_progress:
                on_progress("pipeline", done_, total, domain)

        stats.pipeline = await pipeline.run(
            cfg, companies, conn, rid,
            on_progress=pipeline_progress,
            ensure_owned=ensure_owned,
            job_searcher=job_search.make_searcher(rid),
            leaders=True,
            checkpoint_load=checkpoint_load, checkpoint_save=checkpoint_save,
        )

        stats.jobs_first_monitor = jobs_first_monitor.run_summary(conn, rid)
        stats.exports = _export_files(conn, rid)
        return stats
    finally:
        leadership_check.forget(rid)
        if owns_conn:
            conn.close()


def _export_files(conn: SupabaseConn, run_id: str) -> dict[str, str]:
    """The CSV and JSONL hand-off files. They carry contacts only for the run's recorded
    selection, so a selection that cannot be read stops them -- reported as an error entry,
    not written as if the run had none ("none recorded" still writes them as before)."""
    try:
        return {
            "csv": str(export.to_csv(conn, run_id)),
            "jsonl": str(export.to_jsonl(conn, run_id, tiers=["A", "B", "C"])),
        }
    except handoff.SelectionReadError as exc:
        return {"error": str(exc)}


async def _auto_qualify_and_contact(
    conn: SupabaseConn, run_id: str, top_n: int, stats: DiscoveryStats,
    on_progress: Optional[ProgressFn], ensure_owned: Optional[Callable[[], None]] = None,
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]] = None,
    tiers: Optional[str] = None,
    limit: Optional[int] = None,
) -> None:
    """Qualify + find contacts for the top `top_n` Tier A/B scored companies
    -- see run_discovery's docstring.

    `top_n` slices AFTER filtering to Tier A/B, not before: ranking the full
    (all-tier) list first and filtering to A/B afterward would let Tier C/D
    companies occupy slots in the top-N window, silently pushing genuinely
    eligible Tier A/B companies (ranked N+1, N+2, ... among A/B specifically)
    out of qualification even though every requirement (make sure every
    Tier A/B prospect gets qualified, up to the cost cap) says they should be
    covered. Tier is a monotonic function of score, so in practice this only
    differs from the old "slice-then-filter" behavior when there are MORE
    than top_n Tier A/B companies in the run -- exactly the case that must
    not be silently short-changed.

    Failures here are recorded on `stats`, not raised: the discovery/scoring
    run itself already succeeded and must not be reported as failed just
    because the optional qualify/contacts add-on hit a missing API key or
    quota limit.
    """
    # The Top-N cap decides advancement. Rank the run's Tier A/B companies by
    # score and take the first `top_n` (handoff.select_top_n); that one set is
    # qualified, looked up for contacts, recorded below, and is the only set the
    # Outreach hand-off imports. Thin evidence, outdated facts, incomplete
    # research or conflicting job data never remove a selected company -- they
    # are kept as notes on it. Companies beyond the cap stay in the research
    # results and do not advance.
    # Whether the run already has a selection must be known, not guessed: a read
    # error is never "none recorded". Then nothing is selected, recomputed or
    # replaced, nothing is spent, and nothing is handed to Outreach.
    try:
        recorded = (checkpoint_load(handoff.ADVANCEMENT_KEY) if checkpoint_load else None) \
            or handoff.recorded_checkpoint(conn, run_id, strict=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        stats.advancement_recorded = False
        stats.advancement_error = f"{type(exc).__name__}: {exc}"
        stats.auto_qualify_top_n = 0
        stats.auto_qualify_skipped_tier = 0
        return
    selection = handoff.select_run(conn, run_id, top_n, recorded=recorded, tiers=tiers, limit=limit)
    # Record it once, before anything is spent on it, and use what is recorded:
    # if another writer got there first, theirs stands (see handoff.record_or_adopt).
    # A selection that cannot be recorded is never handed to Outreach.
    try:
        selection, recorded_ok = handoff.record_or_adopt(conn, run_id, top_n, selection, checkpoint_save)
        if not recorded_ok:
            raise asyncio.CancelledError()
        stats.advancement_recorded = True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        stats.advancement_recorded = False
        stats.advancement_error = f"{type(exc).__name__}: {exc}"
    # The company list is the selection's own (for a recorded one, exactly as recorded): a
    # company whose score row is gone or changed stays in it and is reported, never dropped.
    domains = selection.domains
    stats.held_for_review.update(selection.missing)
    for row in selection.selected:
        notes = handoff.hold_reasons(conn, db.get_company(conn, row["domain"]), row, run_id)
        if notes:
            stats.advanced_with_notes[row["domain"]] = notes
    stats.advanced_domains = domains
    stats.not_advanced_beyond_cap = [r["domain"] for r in selection.beyond]
    stats.auto_qualify_top_n = len(domains)
    stats.selected_tier_counts = dict(Counter(r.get("tier") for r in selection.selected))
    stats.auto_qualify_skipped_tier = 0
    if not domains:
        return
    if ensure_owned:
        ensure_owned()

    def qual_progress(done: int, total: int, domain: str) -> None:
        if on_progress:
            on_progress("qualify", done, total, domain)

    if selection.tiers:            # a recorded tier selection decides what Outreach is asked to admit
        stats.auto_qualify_tiers = selection.tiers
    # qualify_run keeps to Tier A/B unless told otherwise; a selected Tier C company ("ABC") must be let through.
    # Only when the selection holds one, so every other selection calls it exactly as before.
    wider = {"tiers": list(handoff.SELECTABLE_TIERS)} if any(r.get("tier") == "C" for r in selection.selected) else {}
    try:
        stats.qualify = await _call_with_compatible_kwargs(
            qualify_mod.qualify_run,
            conn, run_id, domains=domains, on_progress=qual_progress, ensure_owned=ensure_owned,
            **wider,
        )
    except qualify_mod.QualificationError as exc:
        stats.qualify = {"error": str(exc)}

    def contact_progress(done: int, total: int, domain: str) -> None:
        if on_progress:
            on_progress("contacts", done, total, domain)

    try:
        stats.contacts = await _call_with_compatible_kwargs(
            contacts_mod.discover_run,
            conn, domains, on_progress=contact_progress,
            checkpoint_load=(lambda key: checkpoint_load(f"auto:{key}")) if checkpoint_load else None,
            checkpoint_save=(
                lambda key, status, payload: checkpoint_save(f"auto:{key}", status, payload)
            ) if checkpoint_save else None,
            ensure_owned=ensure_owned,
            quota=contacts_mod.account_quota(),
        )
    except contacts_mod.ContactDiscoveryError as exc:
        stats.contacts = {"error": str(exc)}
    try:
        stats.needs_contact = [d for d in domains if not db.has_contacts(conn, d)]
    except Exception as exc:  # a report only; the hand-off checks each company again
        print(f"  [WARN] could not list companies still needing a contact: {type(exc).__name__}: {exc}")

    # Re-export so the CSV/JSONL handoff includes the qualification + contact
    # fields just written -- otherwise Outreach's import would only see the
    # pre-qualify snapshot from step 5.
    stats.exports = _export_files(conn, run_id)


def run_region(conn: Any, run_id: str) -> Optional[str]:
    """The region the run's discovery job was asked for; None for a run with no such job (a command-line run)."""
    jobs_ = conn.select("agent_jobs", run_id=f"eq.{run_id}", kind="eq.discover", select="request_payload", limit=1)
    return (jobs_[0].get("request_payload") or {}).get("region") if jobs_ else None


def describe_run(conn: Any, run_id: str, stats: DiscoveryStats) -> None:
    """Fill in the run's start and (when the caller does not know it) its region, for naming its campaign.

    A run row holds no region: it is the one the run's discovery job was asked for, else the region most of the
    companies it scored carry (a command-line run has no job). Reads only and never raises: a name is not worth
    failing a hand-off over."""
    try:
        rows = conn.select("runs", run_id=f"eq.{run_id}", select="started_at", limit=1)
        stats.run_started_at = rows[0].get("started_at") if rows else None
        if stats.region:
            return
        region = run_region(conn, run_id)
        if region:
            stats.region = load_config().resolve_region(region) or region
            return
        regions = Counter(r.get("region") for r in db.get_scores(conn, run_id) if r.get("region"))
        if regions:
            stats.region = regions.most_common(1)[0][0]
    except Exception as exc:
        print(f"  [WARN] could not read the run's region and date: {type(exc).__name__}: {exc}")


def _campaign_name(run_id: str, stats: DiscoveryStats, imported_count: int) -> str:
    """Build a human-readable campaign name from what this run hands over,
    instead of exposing the internal run_id (e.g. 'disc-20260918-034949') as
    the name -- a person scanning the campaign list needs to recognize a
    campaign by region/date/size at a glance, not decode a job id.

    The counts are the tiers of the companies selected (``imported_count`` of them), never of
    everything the run scored: a scored company may be outside the run's region or beyond its
    Top N. When the tiers do not add up to the selection (a missing score row), only the number
    is given."""
    tiers = stats.selected_tier_counts
    tier_bits = [f"{tiers[t]} Tier {t}" for t in handoff.SELECTABLE_TIERS if tiers.get(t)]
    if tier_bits and sum(tiers.values()) == imported_count:
        tier_summary = " + ".join(tier_bits)
    else:
        tier_summary = f"{imported_count} prospect{'' if imported_count == 1 else 's'}"

    when = None
    if stats.run_started_at:
        try:
            when = datetime.fromisoformat(str(stats.run_started_at).replace("Z", "+00:00"))
        except ValueError:
            pass
    if when is None:
        try:
            when = datetime.strptime(run_id, "disc-%Y%m%d-%H%M%S")
        except ValueError:
            when = datetime.now()

    region = stats.region or "Research run"
    return f"{region} — {tier_summary} ({when.strftime('%b')} {when.day}, {when.year})"


# How many times one hand-off pass re-asks Outreach to import+card the companies
# the campaign is still missing before it gives up for this pass and reports the
# hand-off incomplete (a resumed job, or the next discovery run, picks it up from
# the "started" checkpoint -- the import and carding are idempotent). Bounded so a
# genuinely unreachable Research never turns into a retry storm. Overridable for
# ops, clamped to a sane range.
def _handoff_import_attempts() -> int:
    try:
        n = int(os.environ.get("RESEARCH_HANDOFF_IMPORT_ATTEMPTS", "") or 3)
    except ValueError:
        n = 3
    return max(1, min(10, n))


HANDOFF_IMPORT_ATTEMPTS = _handoff_import_attempts()


def _handoff_retryable_missing(imported: dict[str, Any]) -> bool:
    """Whether another import pass could bring in anything the campaign still lacks.

    Two kinds of company keep a hand-off from completing: ``missing`` (selected,
    not carded, and not a fetch failure -- simply not imported yet) and a
    ``fetch_failed`` company (its Research detail could not be read this pass).
    A ``missing`` company is always worth another pass. A fetch failure is worth
    re-asking only if it was transient (a timeout, a 5xx, a throttle); a permanent
    one (a 404) would fail the same way, so there is no point looping on it.
    Returns True when at least one still-absent company could be recovered."""
    recon = imported.get("reconciliation") or {}
    missing = list(recon.get("missing") or [])
    fetch_failed = imported.get("fetch_failed") or []
    # A plain "not imported yet" company is always retryable.
    if missing:
        return True
    # Otherwise, retry only if a fetch failure was transient.
    return any((f.get("retryable") if isinstance(f, dict) else False) for f in fetch_failed)


def _handoff_campaign_id(run_id: str) -> str:
    """The campaign a run's hand-off creates. Deterministic, so a hand-off asked twice (a timeout
    that did not stop Outreach from finishing, a resumed job) reaches the same campaign."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"csg-research-run:{run_id}"))


def _handoff_failure(
    exc: Exception, *, retryable: bool, stage: str, run_id: str, imported: Optional[int],
    excluded: list[dict[str, Any]],
) -> dict[str, Any]:
    """What a failed hand-off says about itself on ``stats.outreach``: where it stopped and what
    is known to have happened. Research is finished work either way; this is only the report.

    A failure while asking for the campaign is "unconfirmed", not "failed": ``POST /campaigns``
    is synchronous on Outreach's side, which keeps drafting after the caller stops waiting
    (a timeout, a dropped connection), so the campaign may well exist."""
    failure: dict[str, Any] = {
        "error": str(exc), "retryable": retryable, "stage": stage, "status": "incomplete",
    }
    if imported is not None:
        failure["imported"] = imported
    if stage == "campaign":
        failure["campaign_id"] = _handoff_campaign_id(run_id)
        failure["campaign_status"] = "unconfirmed" if retryable else "failed"
    if excluded:
        failure["excluded_no_contact"] = excluded
    return failure


async def _handoff_to_outreach(
    cfg: Config, run_id: str, stats: DiscoveryStats, on_progress: Optional[ProgressFn],
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]] = None,
    ensure_owned: Optional[Callable[[], None]] = None,
    attempt_id: Optional[str] = None,
) -> None:
    """Pull this run's freshly-qualified Tier A/B prospects into the Outreach
    Agent and draft a campaign for them -- the automatic Research -> Outreach
    hand-off (see run_discovery's docstring). Never sends anything; a
    campaign's items all land in `needs_review` (Manual Review) and only a
    person's approval moves one to `pending` (see Outreach's
    ingest.create_campaign_from_prospects); a person still clicks send. Skipped
    entirely, not failed, if OUTREACH_API_BASE isn't configured -- this is an
    optional integration, not a requirement to run Research standalone.
    Failures are recorded on stats.outreach, never raised -- including a
    retryable one (a timeout, a 5xx, a throttle): the research run (already
    scored, qualified, and contacted) must not be reported as failed just
    because the downstream Outreach Agent is slow or unreachable. A retryable
    failure leaves the hand-off checkpoint at "started", so a resumed job asks
    again (the import and the campaign id are idempotent); a permanent one is
    recorded as done, because asking again would fail the same way.
    """
    base = cfg.outreach_api_base
    if not base:
        return
    if stats.advanced_domains is not None and not stats.advanced_domains:
        return  # nothing was selected, so nothing advances
    if stats.advancement_recorded is False:
        return  # the selection is not on record, so Outreach would refuse it

    handoff_key = "outreach_handoff"
    existing = checkpoint_load(handoff_key) if checkpoint_load else None
    if existing and existing.get("status") == "done":
        stats.outreach = (existing.get("payload") or {}).get("result")
        return
    if ensure_owned:
        ensure_owned()
    if checkpoint_save and not checkpoint_save(handoff_key, "started", {"run_id": run_id}):
        raise asyncio.CancelledError()

    if on_progress:
        on_progress("outreach", 0, 1, "importing prospects")

    from .outreach_client import OutreachClient, OutreachClientError

    client = OutreachClient(base)
    # Outreach admits a prospect only if its tier is asked for; the "ABC" selection includes Tier C companies.
    handoff_tiers = list(handoff.TIER_MODES["ABC"] if stats.auto_qualify_tiers == "ABC" else handoff.ADVANCING_TIERS)
    selected = list(stats.advanced_domains or [])
    try:
        result = run_handoff_import(
            client, run_id=run_id, selected=selected, tiers=handoff_tiers,
            campaign_name=_campaign_name(run_id, stats, len(selected)),
            on_progress=on_progress, ensure_owned=ensure_owned, attempt_id=attempt_id,
        )
        stats.outreach = result
        if result.get("status") == "complete":
            # Only a complete hand-off is recorded "done". An incomplete one keeps
            # its "started" checkpoint, so a resumed job (and the next discovery
            # pass) finishes it; the import and the carding are both idempotent, so
            # re-running only brings in what is still missing.
            if checkpoint_save and not checkpoint_save(
                handoff_key, "done", {"run_id": run_id, "result": stats.outreach},
            ):
                raise asyncio.CancelledError()
            if on_progress:
                on_progress("outreach", 2, 2, "done")
        elif on_progress:
            on_progress("outreach", 2, 2, f"incomplete: {len(result.get('missing') or [])} prospect(s) still missing")
    except OutreachClientError as exc:
        stats.outreach = _handoff_failure(
            exc, retryable=exc.retryable, stage=getattr(exc, "stage", "import"), run_id=run_id,
            imported=None, excluded=[],
        )
        # A retryable failure keeps its "started" checkpoint, so a resumed job asks again; a
        # permanent one is final.
        if not exc.retryable and checkpoint_save and not checkpoint_save(
            handoff_key, "done", {"run_id": run_id, "result": stats.outreach},
        ):
            raise asyncio.CancelledError()
    finally:
        client.close()


def run_handoff_import(
    client: Any, *, run_id: str, selected: list[str], tiers: list[str], campaign_name: str,
    on_progress: Optional[ProgressFn] = None, ensure_owned: Optional[Callable[[], None]] = None,
    attempt_id: Optional[str] = None,
) -> dict[str, Any]:
    """Import this run's selected companies into their one deterministic hand-off
    campaign and reconcile it, with bounded retries. Returns the ``stats.outreach``
    report dict (``status`` is "complete" or "incomplete", plus ``selected`` /
    ``carded`` / ``missing`` / ``fetch_failed`` / ``imported`` / ``item_count`` /
    ``campaign_id``). This is the single place the import+card+reconcile loop
    lives, shared by the automatic hand-off and ``csg complete-handoff``: it never
    sends and never approves, every call is idempotent, and it is never reported
    complete while an eligible company is still missing from the campaign.

    Raises ``OutreachClientError`` only on an unrecoverable transport error; a
    partial result (some companies in, some missing) is returned, not raised, with
    ``status: "incomplete"``.
    """
    # Resolve the ONE campaign this run hands off to. If the run already has a
    # campaign (the automatic hand-off's own, or a manual "New campaign" made for
    # the run -- which uses a different, name-based id), reconcile THAT one, so
    # recovery never mints a second campaign under the deterministic id and splits
    # the run's cards across two. Only a run with no campaign yet (the ordinary
    # first hand-off) falls back to the deterministic id. The lookup is
    # best-effort: an older Outreach (no route) or a run with no campaign both
    # answer "none", and only then is the deterministic id used.
    campaign_id = _handoff_campaign_id(run_id)
    run_campaign_id = getattr(client, "run_campaign_id", None)
    if callable(run_campaign_id):
        try:
            existing_campaign = run_campaign_id(run_id)
        except Exception as exc:  # a transport failure must not silently split the run's cards
            setattr(exc, "stage", "campaign")
            raise
        if existing_campaign:
            campaign_id = existing_campaign
    if on_progress:
        on_progress("outreach", 0, 1, "importing prospects")

    # 1. Create (or reuse) THIS run's one campaign first, so the import below can
    #    card companies straight into it. Idempotent: a second call for the same
    #    (run, id) returns the same campaign and adds no cards here (the import
    #    does that). A zero-item campaign is fine at this point.
    try:
        created = _call_with_compatible_kwargs(
            client.create_campaign, name=campaign_name, research_run_id=run_id, tiers=tiers,
            campaign_id=campaign_id, domains=selected,
        )
    except Exception as exc:  # tag the stage so the hand-off reports where it stopped
        setattr(exc, "stage", "campaign")
        raise
    if ensure_owned:
        ensure_owned()
    excluded = list(created.get("excluded_no_contact", []) or [])

    # 2. Import every selected company AND card it into this campaign, in one
    #    idempotent Outreach job, in a BOUNDED RETRY LOOP: each pass re-asks for
    #    what is still missing until the campaign holds every selected company or
    #    the attempts run out. A company whose detail fetch fails is surfaced,
    #    never silently dropped; a company already cached/carded is left alone.
    recon: dict[str, Any] = {}
    imported: dict[str, Any] = {}
    imported_count = 0
    for attempt in range(HANDOFF_IMPORT_ATTEMPTS):
        if on_progress:
            on_progress("outreach", 1, 2, "importing prospects" if attempt == 0 else "retrying missing prospects")
        try:
            imported = _call_with_compatible_kwargs(
                client.import_prospects, run_id, tiers=tiers,
                idempotency_key=f"research-handoff-import:{run_id}:{attempt}"
                                + (f":{attempt_id}" if attempt_id else ""),
                domains=selected, campaign_id=campaign_id,
            )
        except Exception as exc:
            # A wait that gave up (or a passing outage) is asked again: Outreach answers a repeat of an import
            # that is still running with that same job, so this resumes the wait instead of starting a second one.
            if getattr(exc, "retryable", False) and attempt + 1 < HANDOFF_IMPORT_ATTEMPTS:
                continue
            setattr(exc, "stage", "import")
            raise
        if ensure_owned:
            ensure_owned()
        imported_count = max(imported_count, imported.get("imported", 0) or 0)
        recon = imported.get("reconciliation") or {}
        for e in imported.get("excluded_no_contact", []) or []:
            if e["domain"] not in {x["domain"] for x in excluded}:
                excluded.append(e)
        if recon.get("complete") or not _handoff_retryable_missing(imported):
            break

    if on_progress:
        on_progress("outreach", 2, 2, "reconciling campaign")

    carded = recon.get("carded") or []
    missing = recon.get("missing") or []
    result = {
        "imported": imported_count,
        "campaign_id": campaign_id,
        "item_count": len(carded),
        "excluded_no_contact": excluded,
        "selected": recon.get("selected") or list(selected),
        "carded": carded,
        "missing": missing,
        "fetch_failed": imported.get("fetch_failed", []) or [],
        "status": "complete" if recon.get("complete") else "incomplete",
    }
    # Carded companies with no recipient yet (held in Manual Review as "Contact
    # needed"): read from the reconciliation (the items themselves), so it reflects
    # every carded company, not only the ones a single pass's add-step reported.
    awaiting = recon.get("awaiting_contact")
    if awaiting:
        result["awaiting_contact"] = [{"domain": d} for d in awaiting]
    return result
