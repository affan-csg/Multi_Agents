"""One independent, targeted re-ask for a stage whose answer came back ungrounded.

When a stage's reply carries no grounding metadata, every value in it is kept as a
candidate (``csg/recovery.py``) and checked against the page it cites and the company's own
site. What neither can confirm used to stay a candidate for good. This module gives each such
stage one more chance, and only one:

* **Eligible**: a stage (identity, financials, profile, market) whose reply was ungrounded and
  that still has unresolved, recoverable candidates after the page checks. A field that is
  accepted, reported not found, not applicable, already re-asked, or rejected on its merits is
  never asked again.
* **Independent**: the request names the fields and the question for each, and tells the model
  to search afresh and answer only from a page it opens. The earlier values are not shown to
  it, so they cannot anchor or "confirm" the new answer. A candidate is never evidence.
* **Bounded**: one request per eligible stage, at most ``RESEARCH_REGROUND_MAX_CALLS`` per
  company (default 2, the stages with the most unresolved core fields first), never repeated:
  the attempt is recorded before the call and survives a restart.
* **Separate**: the second reply is journalled under its own stage name
  (``reground_<stage>``) and applied through the ordinary acceptance code, so a value counts
  only if this reply is grounded and passes every rule a grounded value passes. If it is
  accepted, the field keeps the first candidate beside it (``regrounded``). If not, the field
  is restored exactly as it was, with the second answer attached beside the first
  (``reground`` and the candidate's ``second_attempts``). Nothing is overwritten.

No other provider, key or paid service is involved.
"""

from __future__ import annotations

import copy
import os
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from . import research_fields

STAGE_PREFIX = "reground_"
RECORD = "_reground"            # research_outcomes key: one record per stage, written before the call
# Off by default: a value the model reported with a source URL is accepted on the first
# answer as ``model_reported`` (csg/recovery.accept_model_reported), so nothing is asked
# again to confirm it. The implementation stays for an explicit rollback:
# RESEARCH_REGROUND=true RESEARCH_REGROUND_MAX_CALLS=2
MAX_CALLS = int(os.environ.get("RESEARCH_REGROUND_MAX_CALLS", "0") or 0)
ENABLED = os.environ.get("RESEARCH_REGROUND", "false").lower() in {"1", "true", "yes"}
FIELD_LIMIT = 10                # a long answer is the one that loses its grounding

# A record in one of these states means the request was sent and answered (or failed after
# being sent); the stage is never asked again. "in_flight" means it was never sent or never
# answered, which a resumed run may repeat.
_SPENT = frozenset({"completed", "failed"})
_SETTLED = frozenset({research_fields.ACCEPTED, "accepted_and_mapped", "carried_forward",
                      research_fields.NOT_APPLICABLE, "searched_but_not_found"})


def stage_name(stage: str) -> str:
    return STAGE_PREFIX + stage


def is_reground_stage(stage: Any) -> bool:
    return isinstance(stage, str) and stage.startswith(STAGE_PREFIX)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _records(company: Any) -> dict[str, dict[str, Any]]:
    found = company.research_outcomes.get(RECORD)
    return found if isinstance(found, dict) else {}


def unresolved(company: Any, stage: str, stage_fields: Iterable[str]) -> list[str]:
    """The fields of ``stage`` still worth one independent question, in stage order."""
    from . import recovery

    out = []
    for field in stage_fields:
        outcome = company.research_outcomes.get(field)
        if not isinstance(outcome, dict) or outcome.get("status") != "found_but_rejected":
            continue
        if outcome.get("reground"):
            continue                                 # already asked once, whatever came back
        candidate = outcome.get("candidate")
        if not isinstance(candidate, dict) or candidate.get("stage") != stage:
            continue
        if candidate.get("reason_code") not in recovery.RECOVERABLE_CODES or not candidate.get("shape_valid", True):
            continue                                 # a judgement about the claim is not a lost answer
        out.append(field)
    return out


def plan(
    company: Any, stage_fields: Mapping[str, tuple[str, ...]], order: Iterable[str],
    *, core_fields: Iterable[str] = (), max_calls: Optional[int] = None,
) -> list[tuple[str, tuple[str, ...]]]:
    """(stage, fields) for each stage that is eligible, most valuable first, within the ceiling."""
    limit = MAX_CALLS if max_calls is None else max_calls
    if not ENABLED or limit <= 0:
        return []
    grounding = company.research_outcomes.get("_grounding") or {}
    ungrounded = set(grounding.get("unavailable_stages") or [])
    spent = {stage for stage, rec in _records(company).items()
             if isinstance(rec, dict) and rec.get("status") in _SPENT}
    core = set(core_fields)
    ranked: list[tuple[int, int, int, str, tuple[str, ...]]] = []
    for position, stage in enumerate(order):
        if stage not in ungrounded or stage in spent:
            continue
        fields = unresolved(company, stage, stage_fields.get(stage, ()))
        if not fields:
            continue
        fields.sort(key=lambda f: (f not in core, ))             # core fields first, stage order kept
        picked = tuple(fields[:FIELD_LIMIT])
        ranked.append((-sum(f in core for f in picked), -len(picked), position, stage, picked))
    ranked.sort()
    return [(stage, picked) for _a, _b, _c, stage, picked in ranked[:limit]]


def prompt_block(fields: Iterable[str]) -> str:
    """The instruction placed before the field list. It names no earlier value."""
    lines = [f"- {research_fields.question_for(field)}" for field in fields]
    return (
        "INDEPENDENT RE-VERIFICATION -- an earlier answer to these questions could not be tied to a"
        " source and is set aside; you have not been shown it. Search again from scratch with new,"
        " specific queries (the company's legal name with the fact, its own pages, regulator and"
        " press sources). Answer a field only from a page you open that states the fact about this"
        " company, giving that page's URL and an exact excerpt. If no page states it, return null"
        " for that field: null is a correct answer.\n" + "\n".join(lines) + "\n\n"
    )


def begin(company: Any, stage: str, fields: tuple[str, ...], *, site_status: Optional[str] = None) -> dict[str, Any]:
    """Record the attempt before the request is sent, and keep what each field looks like now."""
    records = dict(_records(company))
    records[stage] = {"stage": stage_name(stage), "fields": list(fields), "status": "in_flight",
                      "requested_at": _now(), "site": site_status}
    company.research_outcomes[RECORD] = records
    return {field: copy.deepcopy(company.research_outcomes.get(field)) for field in fields}


def _accepted(outcome: Any) -> bool:
    return isinstance(outcome, dict) and outcome.get("status") in (
        research_fields.ACCEPTED, "accepted_and_mapped")


def settle(
    company: Any, stage: str, fields: tuple[str, ...], before: Mapping[str, Any],
    *, reason: Optional[str], calls: int,
) -> dict[str, Any]:
    """Keep what the grounded answer accepted; put everything else back as it was, plus the answer.

    ``reason`` is the stage result's failure reason: ``None`` for a usable answer,
    ``ungrounded_response`` for an answer without grounding, anything else for a request that
    failed. Returns the per-field outcome of this attempt.
    """
    from . import recovery

    pool = recovery.registry(company)
    label = stage_name(stage)
    answered = reason in (None, "ungrounded_response")
    results: dict[str, str] = {}
    for field in fields:
        after = company.research_outcomes.get(field)
        original = before.get(field)
        original = original if isinstance(original, dict) else {}
        second = None
        held = pool.get(field) or original.get("candidate")
        if isinstance(held, dict):
            attempts = held.get("second_attempts") or []
            second = attempts[-1] if attempts else None
        if answered and _accepted(after):
            results[field] = "accepted"
            after["regrounded"] = {
                "stage": label, "from_stage": stage, "at": _now(),
                "replaced_candidate": copy.deepcopy(original.get("candidate")),
            }
            after.pop("candidate", None)
            pool.pop(field, None)
            continue
        if not answered:
            result = "request_failed"
        elif reason == "ungrounded_response":
            result = "still_ungrounded"
        elif isinstance(after, dict) and after.get("status") == "searched_but_not_found":
            result = "not_found_on_second_search"
        else:
            result = "rejected"
        results[field] = result
        restored = copy.deepcopy(original) if original else {}
        if isinstance(held, dict):
            restored["candidate"] = held
        restored["reground"] = {
            "stage": label, "at": _now(), "result": result,
            **({"reason": after.get("reason")} if isinstance(after, dict) and after.get("reason") else {}),
            **({"second_candidate": {k: second.get(k) for k in ("value", "source_url", "excerpt",
                                                                "reason_code") if k in second}}
               if isinstance(second, dict) else {}),
        }
        company.research_outcomes[field] = restored
    records = dict(_records(company))
    record = dict(records.get(stage) or {})
    record.update(status="completed" if answered else "failed", settled_at=_now(), calls=calls,
                  grounded=reason is None, results=results)
    records[stage] = record
    company.research_outcomes[RECORD] = records
    recovery.attach(company)
    return {"stage": label, "from_stage": stage, "fields": list(fields), "calls": calls, "reason": reason,
            "results": results, "accepted": sum(v == "accepted" for v in results.values())}
