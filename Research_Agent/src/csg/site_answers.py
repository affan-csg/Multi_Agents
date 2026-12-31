"""Products, customers and partners the company's own site already gave (``RESEARCH_V2_KEEP_SITE_ANSWERS``;
V2 only, off by default).

The page reading usually finds these, and the search is then paid to find them again: a search copy of the same
page counts as a source that states a value, while the page we read ourselves did not. In the live run of
2027-01-01 the second answer was often the poorer one (twelve products from the site, four from the search).

With the switch on, straight after the pages are read:

* ``products`` and ``customers`` are judged on our own copy of the pages by the very rule a search result is
  judged by (``search_provider.grounding``, then ``research._apply_stage``). What passes is accepted and is not
  searched for again. What does not pass is searched for exactly as before.
* ``partnerships`` the site gave with a sentence that is on the page are not asked for again. The value stays
  what it would have been, reported and not verified: a search never verified one in that run (0 of 16).

``services`` stay with the search, which does verify some. None of these fields is read by scoring.
"""

from __future__ import annotations

import copy
import os
import re
from typing import Any, Iterable, Optional

from . import evidence_strength, recovery, search_provider
from .diagnostics import log_event
from .models import Company

SWITCH = "RESEARCH_V2_KEEP_SITE_ANSWERS"
PROVED, REPORTED = ("products", "customers"), ("partnerships",)
_ACCEPTED = ("accepted_and_mapped", "accepted")
_KEPT = ("_grounding", "_missing_response_fields")      # these describe the page reading as a whole


def enabled() -> bool:
    return os.environ.get(SWITCH, "").strip().lower() in {"1", "true", "yes"}


def keep(company: Company, data: Any, documents: Iterable[Any], *, asked: Iterable[str],
         run_id: Optional[str] = None) -> tuple[str, ...]:
    """The fields the page reading answered well enough not to be searched for. Never raises: a field
    this cannot judge is searched for as before."""
    if not enabled() or not isinstance(data, dict):
        return ()
    kept: list[str] = []
    try:
        pages = search_provider.Found("company_site", results=[
            search_provider.Result(url=d.url, title=getattr(d, "heading", "") or "", text="\n".join(d.blocks),
                                   kind=search_provider.OPENED)
            for d in documents or [] if getattr(d, "url", None)])
        for field in (f for f in (*PROVED, *REPORTED) if f in set(asked)):
            outcome = company.research_outcomes.get(field)
            if not data.get(field) or (isinstance(outcome, dict) and outcome.get("status") in _ACCEPTED):
                continue
            if _proved(company, field, data, pages, run_id) if field in PROVED else _reported(company, field, data, pages):
                kept.append(field)
    except Exception as exc:
        print(f"  [WARN] site answers of {company.domain} were not judged: {type(exc).__name__}: {exc}")
    if kept:
        log_event("research_site_answers_kept", domain=company.domain, run_id=run_id, fields=kept)
    return tuple(kept)


def _proved(company: Company, field: str, data: dict[str, Any], pages: Any, run_id: Optional[str]) -> bool:
    from .discovery import research

    own = {k: data[k] for k in (field, f"{field}_source_url", f"{field}_excerpt") if data.get(k)}
    support = search_provider.grounding(company, own, pages)
    if not support["grounding_available"]:
        return False

    def judge(target: Company) -> bool:
        before = {k: copy.deepcopy(target.research_outcomes.get(k)) for k in _KEPT}
        research._apply_stage(target, "extract", (field,), {
            "failed": False, "data": copy.deepcopy(own), "trace": None, "attempts_used": 0, **support}, run_id=run_id)
        for key, value in before.items():
            target.research_outcomes.pop(key, None) if value is None else target.research_outcomes.__setitem__(key, value)
        outcome = target.research_outcomes.get(field) or {}
        return outcome.get("status") in _ACCEPTED and evidence_strength.accepted_field_strength(
            target.model_dump(mode="json"), field) in evidence_strength.SUPPORTED_CLASSES

    # On a copy first: a value the rule refuses leaves no trace, and is searched for.
    if not judge(company.model_copy(deep=True)):
        return False
    held = {id(item) for item in company.research_evidence}
    judge(company)
    for item in company.research_evidence:
        if id(item) not in held and isinstance(item, dict) and item.get("field") == field:
            item["source_text"] = search_provider.OPENED
    return True


def _reported(company: Company, field: str, data: dict[str, Any], pages: Any) -> bool:
    """A value that will be kept as reported by the site, with its sentence on the page it names."""
    candidate = recovery.registry(company).get(field)
    if not (isinstance(candidate, dict) and candidate.get("shape_valid", True) and recovery._has_source(candidate)
            and candidate.get("reason_code") in recovery.RECOVERABLE_CODES):
        return False
    flat = lambda text: re.sub(r"\W+", " ", str(text or "").casefold()).strip()
    quote, place = flat(data.get(f"{field}_excerpt")), search_provider._place(str(data.get(f"{field}_source_url") or ""))
    return bool(quote) and any(
        search_provider._place(page.url) == place and quote in flat(page.text) for page in pages.results)
