"""Reuse a stored company's research, and ask only for what is out of date or was never finished.

A run that takes in a company an earlier run researched keeps what was found. Each kind of fact has an age limit
(``pipeline_v2.FIELD_AGE_DAYS``: who and where the company is 365 days, news and hiring plans 90, the rest 180);
an accepted value past it is asked for again, and nothing else is. Openings are left out: job discovery reads the
current ones on every run. A field that was searched for and not found is a finished answer, not an old one.

A company an earlier run left out for its location also missed its last search (``pipeline_v2``: "recover",
skipped as ``outside_run_states``). The run that covers its headquarters buys that one search, and asks it only
for the required fields it was owed (``unfinished``). A field already answered, found or not, is not asked again.

While it is asked for again a field is treated as unknown, and what was stored for it is kept in the company's
``_refresh`` record, which travels with the job's checkpoints. A field the new research does not confirm gets its
stored value back, and so does every field when the request fails: a refresh never costs a company what it had.

``RESEARCH_REFRESH_OUTDATED=false`` reuses stored research as it is.
"""

from __future__ import annotations

import copy
import os
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from .models import Company

KEY = "_refresh"
SWITCH = "RESEARCH_REFRESH_OUTDATED"

# Where a field's value is stored beside its outcome.
_STORED_IN: dict[str, tuple[str, ...]] = {
    "official_website": ("website",),
    "headquarters": ("headquarters", "hq_state"),
    "employee_range": ("employee_count",),
    "company_classification": ("company_type", "classification_evidence"),
    "business_category": ("business_category",),
    "revenue": ("revenue",),
    "funding": ("funding",),
    "industry": ("industry",),
    "description": ("description",),
}
_READ_EVERY_RUN = frozenset({"open_roles"})
# Why a company's last search was not bought, or was started and not finished. Both leave it owed.
OWED = frozenset({"outside_run_states", "unfinished"})
_WHOLE = ("_summary", "_metrics", "_missing_response_fields", "_v2")


def enabled() -> bool:
    return os.environ.get(SWITCH, "true").strip().lower() not in ("0", "false", "no", "off")


def outdated(company: Company, now: Optional[datetime] = None) -> tuple[str, ...]:
    """Accepted values older than their age limit."""
    from .discovery import pipeline_v2 as v2

    return tuple(f for f in v2.all_fields()
                 if f not in _READ_EVERY_RUN and v2._status(company, f) in v2._ACCEPTED
                 and not v2.settled(company, f, now))


def unfinished(company: Company, home: bool = False) -> tuple[str, ...]:
    """The required fields still owed a search that an earlier run skipped because the company is headquartered
    outside it; empty unless this run covers that headquarters (``home``: its own site just said so).

    A required value that is absent or was refused; when that run's searches returned no source records, also a
    scoring or hiring input held only on the model's word; and a headquarters accepted on weak evidence, because
    it now decides that the company belongs to the run. "Searched and not found" stays final."""
    from .discovery import pipeline_v2 as v2, research
    from .recovery import MODEL_REPORTED

    outcomes = company.research_outcomes
    earlier = outcomes.get("_v2")
    if not v2.enabled() or not isinstance(earlier, dict) or not owed(earlier):
        return ()
    where = company.headquarters
    if not home and where is not None and v2.placed_outside(v2.RUN_STATES.get(), [where.value]):
        return ()
    absent, unproven = [], []
    for name in dict.fromkeys((*v2.VERIFY_FIELDS, *research._FIELD_CRITERIA)):
        status = v2._status(company, name)
        if name in _READ_EVERY_RUN or status in ("searched_but_not_found", research.research_fields.NOT_APPLICABLE):
            continue
        if status not in v2._ACCEPTED:
            absent.append(name)
        elif (earlier.get("ungrounded") and name in v2.VERIFY_FIELDS
              and outcomes[name].get("verification") == MODEL_REPORTED) or (
                name == "headquarters" and where is not None and where.confidence == "low"):
            unproven.append(name)
    return tuple((*absent, *unproven)[:int(v2.limits()["recovery_fields"])])


def owed(state: dict[str, Any]) -> bool:
    """Whether a pipeline record says the company's last search is still to be bought."""
    return any(isinstance(s, dict) and s.get("stage") == "recover" and s.get("why") in OWED
               for s in state.get("skipped") or [])


def begin(company: Company, extra: Iterable[str] = (), now: Optional[datetime] = None) -> tuple[str, ...]:
    """Set the out-of-date fields, those owed a search and the ``extra`` accepted ones aside, so research asks for
    them and only them. Returns them; empty when the stored research is used as it is."""
    from .discovery import pipeline_v2 as v2

    if not enabled():
        return ()
    extra = tuple(extra)
    again = tuple(dict.fromkeys((
        *outdated(company, now), *(f for f in extra if v2._status(company, f) in v2._ACCEPTED))))
    missing = tuple(f for f in unfinished(company, home="headquarters" in extra) if f not in again)
    fields = (*again, *missing)
    if not fields:
        return ()
    outcomes = company.research_outcomes
    dumped = company.model_dump(mode="json")
    kept = {f: {"outcome": copy.deepcopy(outcomes.get(f)),
                "values": {a: dumped.get(a) for a in _STORED_IN.get(f, ())}} for f in fields}
    outcomes[KEY] = {"fields": list(fields), "missing": list(missing), "started_at": (now or datetime.now(timezone.utc)).isoformat(),
                     "kept": kept, "whole": {k: copy.deepcopy(outcomes[k]) for k in _WHOLE if k in outcomes}}
    for name in fields:
        outcomes.pop(name, None)
        for attribute in _STORED_IN.get(name, ()):
            _put(company, attribute, None)
    return fields


def pending(company: Company) -> tuple[str, ...]:
    """The fields a refresh that has begun still has to ask for; empty for ordinary research."""
    record = (company.research_outcomes or {}).get(KEY)
    return tuple(record.get("fields") or ()) if isinstance(record, dict) and "kept" in record else ()


def missing(company: Company) -> tuple[str, ...]:
    """The part of ``pending`` that is owed one search, not out of date."""
    return tuple(company.research_outcomes[KEY].get("missing") or ()) if pending(company) else ()


def earlier_ungrounded(company: Company) -> bool:
    """Whether the research being refreshed came from searches that returned no source records."""
    whole = (company.research_outcomes.get(KEY) or {}).get("whole") or {}
    return bool((whole.get("_v2") or {}).get("ungrounded"))


def finish(company: Company, failure: Optional[str] = None) -> None:
    """Put back whatever was not confirmed again, and record what was."""
    from .discovery import pipeline_v2 as v2
    from .discovery.research import enrichment_completeness
    from .recovery import MODEL_REPORTED

    fields = pending(company)
    if not fields:
        return
    outcomes = company.research_outcomes
    record = outcomes[KEY]
    renewed, owing = [], set(record.get("missing") or ())
    for name in fields:
        kept = record["kept"][name]
        # A second unproven answer is no better than the first: it does not replace a value that is held.
        no_better = (name in owing and (kept["outcome"] or {}).get("status") in v2._ACCEPTED
                     and (outcomes.get(name) or {}).get("verification") == MODEL_REPORTED)
        if v2._status(company, name) in ("accepted_and_mapped", "accepted") and not no_better:
            renewed.append(name)
            continue
        if kept["outcome"] is None:
            outcomes.pop(name, None)
        else:
            outcomes[name] = kept["outcome"]
        for attribute, value in kept["values"].items():
            _put(company, attribute, value)
    for key in _WHOLE:
        if key == "_v2" and not (outcomes.get(key) or {}).get("in_progress"):
            continue    # a request that ended wrote its own record; one that was cut off did not
        # The omissions and, after a failure, the state of a request that was not needed for what is stored.
        if key != "_missing_response_fields" and not failure:
            continue
        if key in record["whole"]:
            outcomes[key] = record["whole"][key]
        else:
            outcomes.pop(key, None)
    outcomes[KEY] = {"fields": list(fields), "missing": sorted(owing), "renewed": renewed,
                     "started_at": record["started_at"], "finished_at": datetime.now(timezone.utc).isoformat(), **({"failed": failure} if failure else {})}
    if not failure:
        outcomes["_summary"] = enrichment_completeness(company)


def _put(company: Company, attribute: str, value: Any) -> None:
    """Set a stored attribute from its JSON form, through the model's own validation."""
    blank = Company(domain=company.domain)
    if value is None:
        setattr(company, attribute, getattr(blank, attribute))
        return
    setattr(company, attribute, getattr(Company.model_validate({"domain": company.domain, attribute: value}), attribute))
