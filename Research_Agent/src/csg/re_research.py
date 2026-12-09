"""Phase 7: safe bulk re-research planning and execution.

The tool answers one question before it spends anything: *which companies would
actually benefit from another research run, and why?* Everything it reports comes
from stored research state, so the plan is auditable before a single provider
call is made.

Safety rules, all enforced here rather than in the CLI:

* dry run unless the caller passes ``execute=True`` **and** confirms;
* only companies with a concrete reason (outdated request model, incomplete or
  failed research, a retryable operational failure, applicable unresolved gaps);
* a field already asked in a completed targeted call is *not* counted as a gap,
  so the same question is never paid for twice;
* a total call budget (``max_calls``) trims the plan instead of being exceeded;
* companies re-researched inside ``min_age_hours`` are skipped unless forced;
* each company is saved on its own, so one failure never loses the others.

No provider, queue or model setting is touched: execution calls the existing
``enrich_company_firmographics``, which uses the shared Gemini queue.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from . import research_fields
from .discovery import research
from .models import Company

# One staged call per family plus the targeted gap call and, at most, one more for fields whose answer was lost.
STAGE_CALLS = len(research._STAGE_ORDER)
GAP_CALLS = research.RESEARCH_GAP_CALL_BUDGET + research.RESEARCH_GAP_RECOVERY_CALLS
DEFAULT_MAX_CALLS = 40
DEFAULT_MIN_AGE_HOURS = 6.0

REASON_OUTDATED = "outdated_request_version"
REASON_INCOMPLETE = "incomplete_research"
REASON_FAILED = "retryable_operational_failure"
REASON_GAPS = "unresolved_applicable_gaps"
REASON_NO_RESEARCH = "never_researched"

REASON_LABELS = {
    REASON_OUTDATED: "researched under an older request model",
    REASON_INCOMPLETE: "previous research is incomplete",
    REASON_FAILED: "previous run failed with a retryable reason",
    REASON_GAPS: "applicable fields still have no verified value",
    REASON_NO_RESEARCH: "no research has been recorded yet",
}


@dataclass(frozen=True)
class Candidate:
    domain: str
    reasons: tuple[str, ...]
    estimated_calls: int
    summary_status: Optional[str]
    request_version: Optional[str]
    last_researched_at: Optional[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "reasons": list(self.reasons),
            "reason_labels": [REASON_LABELS.get(reason, reason) for reason in self.reasons],
            "estimated_calls": self.estimated_calls,
            "summary_status": self.summary_status,
            "request_version": self.request_version,
            "last_researched_at": self.last_researched_at,
        }


@dataclass
class Plan:
    candidates: list[Candidate] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    estimated_calls: int = 0
    max_calls: int = DEFAULT_MAX_CALLS
    request_version: str = research.ENRICH_REQUEST_VERSION
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_version": self.request_version,
            "max_calls": self.max_calls,
            "estimated_calls": self.estimated_calls,
            "eligible": len(self.candidates),
            "truncated": self.truncated,
            "candidates": [candidate.as_dict() for candidate in self.candidates],
            "skipped": list(self.skipped),
        }


@dataclass(frozen=True)
class Result:
    domain: str
    outcome: str
    failure_reason: Optional[str] = None
    summary_status: Optional[str] = None
    calls: Optional[int] = None
    rescore: Optional[dict[str, Any]] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "outcome": self.outcome,
            "failure_reason": self.failure_reason,
            "summary_status": self.summary_status,
            "calls": self.calls,
            "rescore": self.rescore,
        }


def _timestamp(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _last_researched_at(company: Company) -> Optional[str]:
    candidates = [
        (company.research_outcomes.get("_metrics") or {}).get("finished_at"),
        (company.research_outcomes.get("_summary") or {}).get("checked_at"),
    ]
    for item in company.research_evidence:
        if isinstance(item, dict) and item.get("retrieved_at"):
            candidates.append(str(item["retrieved_at"]))
    stamps = [(value, _timestamp(value)) for value in candidates if value]
    stamps = [(value, seconds) for value, seconds in stamps if seconds is not None]
    if not stamps:
        return None
    return max(stamps, key=lambda item: item[1])[0]


def _gap_fields(company: Company) -> list[str]:
    """Applicable fields with no verified value and no spent targeted attempt.

    Uses the same selection the pipeline uses, so a field that was already the
    subject of a completed gap question is not counted (and not paid for twice).
    """
    gaps = list(research._gap_fill_fields(company))
    settled = {"accepted_and_mapped", "carried_forward", research_fields.NOT_APPLICABLE}
    out: list[str] = []
    attempts = company.research_outcomes.get("_gap_attempts")
    attempts = attempts if isinstance(attempts, dict) else {}
    for field_name in gaps:
        outcome = company.research_outcomes.get(field_name)
        status = outcome.get("status") if isinstance(outcome, dict) else None
        if status in settled:
            continue
        # A field already asked in a completed targeted call must never be
        # paid for twice, even if it is still missing afterwards.
        attempt = attempts.get(field_name)
        if (
            isinstance(attempt, dict)
            and int(attempt.get("attempts") or 0) >= 1
            and attempt.get("last_result_at")
        ):
            continue
        out.append(field_name)
    return out


def eligibility(company: Company, *, now: Optional[datetime] = None) -> tuple[str, ...]:
    """Why this company needs research -- empty when it does not."""
    now = now or datetime.now(timezone.utc)
    summary = company.research_outcomes.get("_summary")
    summary = summary if isinstance(summary, dict) else {}
    reasons: list[str] = []
    status = summary.get("status")
    version = summary.get("request_version")

    if not summary:
        reasons.append(REASON_NO_RESEARCH)
    else:
        if status == "failed":
            reason = str(summary.get("failure_reason") or "")
            if reason in research._OPERATIONAL_ENRICHMENT_REASONS:
                reasons.append(REASON_FAILED)
        if version and version != research.ENRICH_REQUEST_VERSION:
            reasons.append(REASON_OUTDATED)
        if status in {"research_incomplete", "partial", "needs_review"}:
            reasons.append(REASON_INCOMPLETE)
        if status == "failed" and not reasons:
            reasons.append(REASON_FAILED)

    if _gap_fields(company):
        reasons.append(REASON_GAPS)

    # A company researched under the current model that is still `complete`
    # needs nothing, even if optional depth fields are empty.
    if status == "complete" and version == research.ENRICH_REQUEST_VERSION:
        reasons = [
            reason for reason in reasons
            if reason not in (REASON_INCOMPLETE, REASON_GAPS)
        ]
    return tuple(dict.fromkeys(reasons))


def estimate_calls(company: Company) -> int:
    """Provider calls a re-run would cost for this company."""
    return STAGE_CALLS + (GAP_CALLS if _gap_fields(company) else 0)


def plan(
    companies: Iterable[Company],
    *,
    limit: Optional[int] = None,
    max_calls: int = DEFAULT_MAX_CALLS,
    min_age_hours: float = DEFAULT_MIN_AGE_HOURS,
    force: bool = False,
    now: Optional[datetime] = None,
) -> Plan:
    """Build the auditable re-research plan (no provider calls)."""
    now = now or datetime.now(timezone.utc)
    result = Plan(max_calls=max_calls)
    eligible: list[Candidate] = []
    for company in companies:
        reasons = eligibility(company, now=now)
        if not reasons:
            continue
        last = _last_researched_at(company)
        seconds = _timestamp(last)
        if (
            not force and seconds is not None
            and (now.timestamp() - seconds) < min_age_hours * 3600
        ):
            result.skipped.append({
                "domain": company.domain,
                "reason": f"researched less than {min_age_hours:g}h ago",
                "last_researched_at": last,
            })
            continue
        eligible.append(Candidate(
            domain=company.domain,
            reasons=reasons,
            estimated_calls=estimate_calls(company),
            summary_status=(company.research_outcomes.get("_summary") or {}).get("status"),
            request_version=(company.research_outcomes.get("_summary") or {}).get("request_version"),
            last_researched_at=last,
        ))

    eligible.sort(key=lambda candidate: (-len(candidate.reasons), candidate.domain))
    if limit is not None:
        for candidate in eligible[limit:]:
            result.skipped.append({
                "domain": candidate.domain,
                "reason": f"outside --limit {limit}",
                "last_researched_at": candidate.last_researched_at,
            })
        eligible = eligible[:limit]

    selected: list[Candidate] = []
    spent = 0
    for candidate in eligible:
        if spent + candidate.estimated_calls > max_calls:
            result.truncated = True
            result.skipped.append({
                "domain": candidate.domain,
                "reason": f"would exceed the {max_calls}-call budget",
                "last_researched_at": candidate.last_researched_at,
            })
            continue
        selected.append(candidate)
        spent += candidate.estimated_calls
    result.candidates = selected
    result.estimated_calls = spent
    return result


def confirmation_text(built: Plan) -> str:
    """What the operator is asked to approve, before anything is spent."""
    lines = [
        f"Re-research plan for {len(built.candidates)} company(ies) "
        f"({built.estimated_calls} Gemini calls, budget {built.max_calls}).",
    ]
    for candidate in built.candidates:
        lines.append(
            f"  {candidate.domain}: {candidate.estimated_calls} call(s) — "
            + "; ".join(REASON_LABELS.get(reason, reason) for reason in candidate.reasons)
        )
    if built.skipped:
        lines.append(f"  {len(built.skipped)} company(ies) skipped (see --json for details).")
    return "\n".join(lines)


def execute(
    built: Plan,
    *,
    execute: bool = False,
    confirm: Callable[[str], bool] | None = None,
    save: Optional[Callable[[Company], None]] = None,
    enrich: Optional[Callable[[Company], Any]] = None,
    load: Optional[Callable[[str], Optional[Company]]] = None,
    rescore: Optional[Callable[[Company], dict[str, Any]]] = None,
    snapshot: Optional[Callable[[Company, str], Any]] = None,
    timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """Run the plan, or explain why it did not run.

    ``execute`` defaults to False and ``confirm`` must return True; otherwise the
    plan is returned untouched. Callers supply ``load``/``save`` so this module
    stays free of database details.

    ``rescore``, when given, is called once per company immediately after a
    successful ``save`` (never before -- the freshly saved research must
    exist first) and its return dict is attached to that company's `Result`
    as `rescore`. A ``rescore`` failure is caught here and recorded as
    ``rescore_failed`` on the result without discarding the research outcome
    already saved: the enrich/save outcome for that company stays
    "enriched"/"enriched_with_failure" either way, so a rescoring problem
    never reads as a research problem.

    ``snapshot(company, reason)``, when given, records lineage: before research
    (``pre_overwrite``; if it raises, no provider call is made and nothing is
    overwritten) and after ``save`` (``research``; if it raises, the outcome is
    ``enriched_lineage_missing`` and no rescore runs).
    """
    report: dict[str, Any] = {
        "plan": built.as_dict(),
        "executed": False,
        "results": [],
    }
    if not execute:
        report["stopped"] = "dry_run"
        return report
    if not built.candidates:
        report["stopped"] = "nothing_eligible"
        return report
    if confirm is not None and not confirm(confirmation_text(built)):
        report["stopped"] = "not_confirmed"
        return report
    if load is None or enrich is None:
        report["stopped"] = "no_runner"
        return report

    report["executed"] = True
    results: list[Result] = []
    for candidate in built.candidates:
        company = load(candidate.domain)
        if company is None:
            results.append(Result(candidate.domain, "missing_company"))
            continue
        if snapshot is not None:
            try:
                snapshot(company, "pre_overwrite")
            except Exception as exc:
                results.append(Result(
                    candidate.domain, "lineage_unavailable",
                    failure_reason=f"{type(exc).__name__}: {exc}"[:300],
                ))
                continue
        try:
            failure = enrich(company)
        except Exception as exc:  # one company never aborts the batch
            results.append(Result(
                candidate.domain, "error",
                failure_reason=f"{type(exc).__name__}: {exc}"[:300],
            ))
            continue
        calls = (company.research_outcomes.get("_metrics") or {}).get("provider_calls")
        status = (company.research_outcomes.get("_summary") or {}).get("status")
        if save is not None:
            try:
                save(company)
            except Exception as exc:
                results.append(Result(
                    candidate.domain, "save_failed",
                    failure_reason=f"{type(exc).__name__}: {exc}"[:300],
                    summary_status=status, calls=calls,
                ))
                continue

        rescore_report: Optional[dict[str, Any]] = None
        lineage_error: Optional[str] = None
        if snapshot is not None and save is not None:
            try:
                snapshot(load(candidate.domain) or company, "research")
            except Exception as exc:
                lineage_error = f"{type(exc).__name__}: {exc}"[:300]
        if lineage_error is not None:
            if rescore is not None:
                rescore_report = {"outcome": "skipped_lineage_unavailable"}
        elif rescore is not None:
            try:
                rescore_report = rescore(company)
            except Exception as exc:  # research is already saved -- never lost over this
                rescore_report = {
                    "outcome": "rescore_failed",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }

        outcome = "enriched" if failure is None else "enriched_with_failure"
        if lineage_error is not None:
            outcome, failure = "enriched_lineage_missing", lineage_error
        results.append(Result(
            candidate.domain, outcome,
            failure_reason=failure, summary_status=status, calls=calls,
            rescore=rescore_report,
        ))
    report["results"] = [result.as_dict() for result in results]
    report["totals"] = {
        "companies": len(results),
        "enriched": sum(1 for r in results if r.outcome.startswith("enriched")),
        "failed": sum(1 for r in results if not r.outcome.startswith("enriched")),
        "calls": sum(r.calls or 0 for r in results),
        "rescored": sum(1 for r in results if (r.rescore or {}).get("outcome") == "scored"),
        "rescore_skipped": sum(
            1 for r in results
            if r.rescore is not None and r.rescore.get("outcome") not in {"scored", None}
        ),
    }
    return report
