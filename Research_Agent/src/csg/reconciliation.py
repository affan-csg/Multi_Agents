"""Phase 5: cross-source verification and evidence reconciliation.

Four sources can claim the same company fact:

* the company's own pages (Phase 3, tier 1 by construction),
* Gemini's grounded research (tiered by the cited host),
* evidence stored by an earlier run (tiered when it was stored),
* a targeted gap-fill answer (tiered exactly like any other Gemini claim).

This module never invents a value and never edits a source. It collects the
candidates that already exist for a field, decides deterministically which one
should stand, and records the rest instead of deleting them:

1. source quality first (lower tier wins),
2. then recency (a newer claim of equal quality supersedes an older one),
3. then specificity (a longer list, or a narrower statement, beats a vaguer one),
4. then a stable tie-break, so the same inputs always give the same result.

Hard rules, all tested:
* a manual/operator value is never replaced, only annotated;
* an upgrade requires evidence (a source URL and an excerpt) for the winner;
* a weaker candidate never overwrites a stronger one, however recent;
* every credible conflicting candidate is preserved on the field;
* confidence is re-capped by the winner's source tier, never raised.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from . import geo_scope, headcount, research_fields

SOURCE_TIER_UNCLASSIFIED = 4
ACCEPTED_STATUSES = frozenset({"accepted_and_mapped", "carried_forward"})
_MANUAL_MARKERS = (
    "manual", "operator", "human_verified", "human_approved", "operator_approved",
)


@dataclass(frozen=True)
class Candidate:
    """One claim about one field, with the evidence that supports it."""

    field: str
    value: Any
    source_url: str
    source_tier: int
    retrieved_at: str = ""
    excerpt: str = ""
    origin: str = "evidence"

    @property
    def canonical(self) -> str:
        return research_fields.canonical_value(self.value)

    @property
    def specificity(self) -> int:
        if isinstance(self.value, (list, tuple)):
            return sum(len(str(item)) for item in self.value) + len(self.value)
        if isinstance(self.value, dict):
            return sum(len(str(item)) for item in self.value.values())
        return len(str(self.value))

    def as_record(self, *, reason: str = "") -> dict[str, Any]:
        record: dict[str, Any] = {
            "value": self.value,
            "source_url": self.source_url,
            "source_tier": self.source_tier,
            "retrieved_at": self.retrieved_at,
            "origin": self.origin,
        }
        if self.excerpt:
            record["excerpt"] = self.excerpt[:500]
        if reason:
            record["reason"] = reason
        return record


def _research():
    """Lazy import: research owns the tier/grounding helpers, and imports us."""
    from .discovery import research  # noqa: PLC0415 -- avoids a module-level cycle

    return research


def _timestamp(value: Any) -> float:
    if not isinstance(value, str) or not value.strip():
        return 0.0
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _tier(value: Any, url: str, domain: Optional[str]) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not url:
        return SOURCE_TIER_UNCLASSIFIED
    return _research()._source_quality_tier(url, domain)


def _claim_value(claim: Any, field: str) -> Any:
    """The value a stored evidence claim asserts for `field`."""
    if not isinstance(claim, dict):
        return claim
    if field in claim:
        return claim[field]
    values = [value for value in claim.values() if value not in (None, "", [], {})]
    if len(values) == 1:
        return values[0]
    return None


def collect_candidates(company: Any, field: str) -> list[Candidate]:
    """Every distinct claim stored for `field`, from every source."""
    domain = getattr(company, "domain", None)
    candidates: list[Candidate] = []
    seen: set[tuple[str, str]] = set()

    for item in getattr(company, "research_evidence", []) or []:
        if not isinstance(item, dict) or item.get("field") != field:
            continue
        value = _claim_value(item.get("claim"), field)
        if value in (None, "", [], {}):
            continue
        url = str(item.get("source_url") or "")
        key = (research_fields.canonical_value(value), url)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(Candidate(
            field=field,
            value=value,
            source_url=url,
            source_tier=_tier(item.get("source_tier"), url, domain),
            retrieved_at=str(item.get("retrieved_at") or ""),
            excerpt=str(item.get("excerpt") or ""),
            origin=str(item.get("origin") or "evidence"),
        ))

    outcomes = getattr(company, "research_outcomes", {}) or {}
    outcome = outcomes.get(field)
    if isinstance(outcome, dict):
        value = outcome.get("value")
        if value not in (None, "", [], {}):
            url = str(outcome.get("source_url") or "")
            key = (research_fields.canonical_value(value), url)
            if key not in seen:
                seen.add(key)
                candidates.append(Candidate(
                    field=field,
                    value=value,
                    source_url=url,
                    source_tier=_tier(outcome.get("source_tier"), url, domain),
                    retrieved_at=str(outcome.get("checked_at") or ""),
                    excerpt=str(outcome.get("excerpt") or ""),
                    origin="outcome",
                ))
    return candidates


def _rank(candidate: Candidate) -> tuple:
    """Deterministic best-first order: tier, then recency, specificity, URL."""
    return (
        candidate.source_tier,
        -_timestamp(candidate.retrieved_at),
        -candidate.specificity,
        candidate.source_url,
        candidate.canonical,
    )


def resolve(candidates: list[Candidate]) -> Optional[Candidate]:
    """The candidate that should stand, or None when there is nothing to weigh."""
    if not candidates:
        return None
    return min(candidates, key=_rank)


def _agrees(field: str, a: Candidate, b: Candidate) -> bool:
    """Different wordings of one headcount band, or a number inside a band, are
    not a disagreement. Only ranges that do not overlap are. Nor is one
    headquarters written in two ways."""
    if field == "headquarters":
        return geo_scope.same_place(a.value, b.value)
    if field != "employee_range":
        return False
    left, right = headcount.range_bounds(a.value), headcount.range_bounds(b.value)
    return left is not None and right is not None and not headcount.bounds_disagree(left, right)


def _conflicting(candidates: list[Candidate], winner: Candidate) -> list[Candidate]:
    """Distinct claims that disagree with the winner, strongest first."""
    groups: dict[str, Candidate] = {}
    for candidate in candidates:
        if candidate.canonical == winner.canonical or _agrees(winner.field, candidate, winner):
            continue
        current = groups.get(candidate.canonical)
        if current is None or _rank(candidate) < _rank(current):
            groups[candidate.canonical] = candidate
    return sorted(groups.values(), key=_rank)


def _manual_value(company: Any, field: str) -> bool:
    outcomes = getattr(company, "research_outcomes", {}) or {}
    outcome = outcomes.get(field)
    if isinstance(outcome, dict):
        for key in ("verification", "source", "entered_by"):
            text = str(outcome.get(key) or "").casefold()
            if any(marker in text for marker in _MANUAL_MARKERS):
                return True
    attribute = _research()._PROVENANCE_OUTCOME_FIELDS.get(field)
    if attribute:
        stored = getattr(company, attribute, None)
        return _research()._is_manually_approved(stored)
    return False


def _outcome_owns_value(field: str) -> bool:
    """True when the value lives in the field outcome, so we may rewrite it.

    Core fields are stored on typed Company attributes with their own
    provenance envelopes and writer rules; reconciliation records their
    conflicts but never rewrites those values here.
    """
    return (
        research_fields.is_depth_field(field)
        or field in getattr(_research(), "_SITE_ONLY_FIELDS", frozenset())
    )


def _upgrade(company: Any, field: str, winner: Candidate, previous: Any) -> None:
    outcomes = getattr(company, "research_outcomes", {}) or {}
    outcome = outcomes.get(field)
    if not isinstance(outcome, dict):
        return
    research = _research()
    outcome["value"] = winner.value
    outcome["source_url"] = winner.source_url
    outcome["source_tier"] = winner.source_tier
    outcome["status"] = research_fields.ACCEPTED
    outcome["checked_at"] = outcome.get("checked_at") or _now()
    outcome["reason"] = "reconciled: a stronger, evidence-backed claim supersedes the stored value"
    if previous not in (None, "", [], {}):
        superseded = outcome.setdefault("superseded", [])
        if isinstance(superseded, list) and not any(
            isinstance(item, dict) and research_fields.canonical_value(item.get("value"))
            == research_fields.canonical_value(previous)
            for item in superseded
        ):
            superseded.append({
                "value": previous,
                "source_url": outcome.get("previous_source_url") or "",
                "superseded_at": _now(),
            })
    stated = str(outcome.get("confidence") or "medium")
    outcome["confidence"] = research._tier_capped_confidence(stated, winner.source_tier)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def reconcile_field(company: Any, field: str) -> dict[str, Any]:
    """Decide what stands for one field, preserving every credible conflict."""
    candidates = collect_candidates(company, field)
    if not candidates:
        return {}
    winner = resolve(candidates)
    assert winner is not None  # collect_candidates returned a non-empty list
    conflicts = _conflicting(candidates, winner)
    outcomes = getattr(company, "research_outcomes", {}) or {}
    outcome = outcomes.get(field) if isinstance(outcomes.get(field), dict) else {}
    current = outcome.get("value")
    manual = _manual_value(company, field)

    owned = _outcome_owns_value(field)
    has_value = current not in (None, "", [], {})
    decision = "agreed"

    if manual:
        # An operator's value is the strongest evidence there is; annotate only.
        decision = "manual_protected"
    elif not winner.source_url and not winner.excerpt:
        # No citable evidence at all for the winner: never overwrite anything
        # with it, and say so rather than presenting it as confirmed.
        decision = "insufficient_evidence"
    elif has_value and research_fields.canonical_value(current) == winner.canonical:
        decision = "agreed"
    elif not owned:
        # The value belongs to a typed Company attribute with its own writer
        # rules; reconciliation records the conflict instead of rewriting it.
        decision = "agreed"
    elif not has_value:
        _upgrade(company, field, winner, None)
        decision = "adopted"
    elif _rank(winner) < _rank(Candidate(
        field=field,
        value=current,
        source_url=str(outcome.get("source_url") or ""),
        source_tier=_tier(outcome.get("source_tier"), str(outcome.get("source_url") or ""),
                          getattr(company, "domain", None)),
        retrieved_at=str(outcome.get("checked_at") or ""),
    )):
        _upgrade(company, field, winner, current)
        decision = "upgraded"
    else:
        decision = "kept"

    record: dict[str, Any] = {
        "decision": decision,
        "winner": winner.as_record(),
    }
    if conflicts:
        record["conflicts"] = [
            candidate.as_record(reason="disagrees with the standing value")
            for candidate in conflicts
        ]
    if isinstance(outcome, dict):
        # Only a real disagreement annotates the field itself; the decision for
        # every field (including "agreed") stays in the run-level report, so a
        # clean run leaves outcome shapes exactly as they were.
        if conflicts:
            outcome["conflicts"] = [
                candidate.as_record(reason="disagrees with the standing value")
                for candidate in conflicts
            ]
            outcome["conflict"] = True
        else:
            outcome.pop("conflicts", None)
            outcome.pop("conflict", None)
    return record


def reconcile_company(company: Any) -> dict[str, Any]:
    """Reconcile every evidence-backed field and record the outcome.

    Read-only on sources: values are only ever moved forward when a stronger,
    citable candidate exists. Nothing is deleted, and a field with no evidence
    is reported, not silently trusted.
    """
    research = _research()
    fields = list(research._FIELD_CRITERIA) + list(research_fields.DEPTH_FIELD_NAMES)
    report: dict[str, Any] = {
        "checked_at": _now(),
        "fields": {},
        "conflict_fields": [],
        "upgraded_fields": [],
        "manual_protected_fields": [],
        "insufficient_evidence_fields": [],
        "agreed_fields": [],
    }
    for field in fields:
        record = reconcile_field(company, field)
        if not record:
            continue
        report["fields"][field] = record
        decision = record["decision"]
        if record.get("conflicts"):
            report["conflict_fields"].append(field)
        if decision == "upgraded":
            report["upgraded_fields"].append(field)
        elif decision == "manual_protected":
            report["manual_protected_fields"].append(field)
        elif decision == "insufficient_evidence":
            report["insufficient_evidence_fields"].append(field)
        elif decision in {"agreed", "adopted", "kept"}:
            report["agreed_fields"].append(field)

    # A field claimed as accepted with no stored evidence at all is reported,
    # never silently trusted -- but nothing is deleted or downgraded here.
    for field in fields:
        outcome = (getattr(company, "research_outcomes", {}) or {}).get(field)
        if not isinstance(outcome, dict) or outcome.get("status") not in ACCEPTED_STATUSES:
            continue
        if field in report["fields"]:
            continue
        report["insufficient_evidence_fields"].append(field)

    report["counts"] = {
        "fields": len(report["fields"]),
        "conflicts": len(report["conflict_fields"]),
        "upgraded": len(report["upgraded_fields"]),
        "manual_protected": len(report["manual_protected_fields"]),
        "insufficient_evidence": len(report["insufficient_evidence_fields"]),
    }
    company.research_outcomes["_reconciliation"] = report
    return report


def reconciliation_summary(report: dict[str, Any]) -> dict[str, Any]:
    """The compact block a stored run summary carries."""
    return {
        "checked_at": report.get("checked_at"),
        "conflict_fields": list(report.get("conflict_fields") or []),
        "upgraded_fields": list(report.get("upgraded_fields") or []),
        "manual_protected_fields": list(report.get("manual_protected_fields") or []),
        "insufficient_evidence_fields": list(
            report.get("insufficient_evidence_fields") or []
        ),
        "counts": dict(report.get("counts") or {}),
    }
