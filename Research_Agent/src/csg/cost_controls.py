"""Optional Gemini cost controls. Every one is OFF unless its variable is set.

Each switch is independent and is read at call time, so one can be tried (or
withdrawn) without touching the others. With all of them off, every request and
every decision is exactly what it was before this module existed. None changes
the model, scoring, qualification or the rules that accept evidence.

``RESEARCH_OPT_SKIP_REASK``
    Do not repeat a grounded request whose reply arrived without grounding when
    the company's own pages already state everything it answered.
``RESEARCH_OPT_LOW_THINKING``
    Research calls ask for the low thinking level.
``RESEARCH_OPT_SEARCH_BUDGET``
    Research prompts state a search-query budget per stage. The API has no hard
    limit on queries, so this is an instruction the model may not follow.
``RESEARCH_OPT_DISCOVERY_ON_DEMAND``
    The first discovery query asks for enough companies on its own; the second
    runs only if it came back short.
``RESEARCH_OPT_OUTPUT_LIMIT``
    A ceiling on output tokens (thinking included) against runaway replies.
``RESEARCH_OPT_PAGE_FIRST``
    Read the cited page and the company's own pages before a value is kept on
    the model's word. Saves nothing; it upgrades evidence.
``RESEARCH_OPT_RETRY_KEY_FIELDS``
    The prompt asks for an alternate query only for scoring and hiring inputs, not for every
    field the first searches did not answer.
"""

from __future__ import annotations

import os
from typing import Any, Optional

from . import research_fields

SKIP_REASK = "RESEARCH_OPT_SKIP_REASK"
LOW_THINKING = "RESEARCH_OPT_LOW_THINKING"
SEARCH_BUDGET = "RESEARCH_OPT_SEARCH_BUDGET"
DISCOVERY_ON_DEMAND = "RESEARCH_OPT_DISCOVERY_ON_DEMAND"
OUTPUT_LIMIT = "RESEARCH_OPT_OUTPUT_LIMIT"
PAGE_FIRST = "RESEARCH_OPT_PAGE_FIRST"
RETRY_KEY_FIELDS = "RESEARCH_OPT_RETRY_KEY_FIELDS"
FLAGS = (SKIP_REASK, LOW_THINKING, SEARCH_BUDGET, DISCOVERY_ON_DEMAND, OUTPUT_LIMIT, PAGE_FIRST,
         RETRY_KEY_FIELDS)

# Still searched a second time when the first queries find nothing: what scoring, tiering,
# the hand-off and a draft read.
KEY_FIELDS = ("headquarters", "employee_count", "employee_range", "revenue", "funding", "total_funding",
              "industry", "description", "leadership", "hiring_service_fit", "hiring_trends")

# Queries per call. The baseline averaged 17 (identity), 13 (financials) and 24 (profile).
# Override with RESEARCH_SEARCH_BUDGETS="identity=10,profile=14".
DEFAULT_SEARCH_BUDGETS = {
    "identity": 10, "financials": 8, "profile": 14, "market": 10, "gap_people": 8, "gap_fill": 8, "discovery": 15,
}
# Above the largest reply measured (about 28,400 thinking + answer tokens).
DEFAULT_MAX_OUTPUT_TOKENS = 40_000
# The most one discovery query is asked for, so a large run is not one huge reply.
_DISCOVERY_QUERY_CEILING = 30

# Stages that may repeat an ungrounded request. Unset: every stage, as before.
REASK_STAGES = "RESEARCH_OPT_REASK_STAGES"


def reask_allowed(stage: str) -> bool:
    listed = {s.strip() for s in os.environ.get(REASK_STAGES, "").split(",") if s.strip()}
    return not listed or stage in listed


# What a stage must have covered before its reply need not be bought again.
CORE_STAGE_FIELDS = {
    "identity": ("official_website", "headquarters", "company_classification", "business_category"),
    "financials": ("employee_range", "revenue", "funding", "industry"),
    "profile": ("description", "services", "leadership", "hiring_service_fit"),
}


def enabled(flag: str) -> bool:
    return os.environ.get(flag, "").strip().lower() in {"1", "true", "yes", "on"}


def active() -> list[str]:
    return [flag for flag in FLAGS if enabled(flag)]


def retry_rule(rule: str) -> str:
    """The prompt's "search again" line: as written, or narrowed to the key fields."""
    if not enabled(RETRY_KEY_FIELDS):
        return rule
    return (
        f"- Only for {', '.join(KEY_FIELDS)}: if your first search returns no result, try one alternate"
        " query (a different phrasing, the legal or trading name, or a parent or subsidiary) before"
        ' writing "No verified information found for <field>.". For every other field your searches did'
        " not answer, write that sentence without searching again for it."
    )


def max_output_tokens() -> Optional[int]:
    if not enabled(OUTPUT_LIMIT):
        return None
    try:
        value = int(os.environ.get("RESEARCH_MAX_OUTPUT_TOKENS", "") or DEFAULT_MAX_OUTPUT_TOKENS)
    except ValueError:
        return DEFAULT_MAX_OUTPUT_TOKENS
    return value if value > 0 else DEFAULT_MAX_OUTPUT_TOKENS


def search_budget_rule(stage: str) -> str:
    """The prompt lines stating this stage's budget, or "" when off."""
    if not enabled(SEARCH_BUDGET):
        return ""
    budgets = dict(DEFAULT_SEARCH_BUDGETS)
    for part in os.environ.get("RESEARCH_SEARCH_BUDGETS", "").split(","):
        name, _, number = part.partition("=")
        if name.strip() and number.strip().isdigit() and int(number) > 0:
            budgets[name.strip()] = int(number)
    limit = budgets.get(stage)
    if not limit:
        return ""
    return (
        f"SEARCH BUDGET: run at most {limit} search queries for this request. Choose the most specific"
        " ones first, do not repeat a query in other words, and spend none re-checking a fact listed as"
        " already verified. The budget limits searching only: every value still needs a source that states"
        " it, and a field you could not support is left out, never guessed."
    )


def discovery_query_size(limit: int, standard: int) -> int:
    """How many companies one discovery query asks for."""
    if not enabled(DISCOVERY_ON_DEMAND):
        return standard
    return max(standard, min(limit + 5, _DISCOVERY_QUERY_CEILING))


def own_site_states_answer(
    company: Any, stage: str, stage_fields: tuple[str, ...], data: Any,
    redirects: dict[str, str], documents: Any,
) -> tuple[str, ...]:
    """The fields of an ungrounded reply that make repeating it unnecessary.

    Non-empty only when (a) every core field of the stage is either verified
    already or answered by this reply, and (b) every value the reply gave for the
    stage is stated, item for item, by the company's own pages under the ordinary
    page-confirmation rules. Anything short of that returns () and the request is
    repeated as usual. Reads only: nothing on ``company`` changes.
    """
    core = CORE_STAGE_FIELDS.get(stage)
    if not core or not documents or not isinstance(data, dict):
        return ()
    from datetime import datetime, timezone

    from . import page_confirmation, recovery
    from .aliases import stored_aliases

    def verified(field: str) -> bool:
        outcome = company.research_outcomes.get(field)
        return (isinstance(outcome, dict)
                and outcome.get("status") in (research_fields.ACCEPTED, "accepted_and_mapped", "carried_forward")
                and outcome.get("verification") != recovery.MODEL_REPORTED)

    pages = recovery._site_pages(documents)
    subject_for = page_confirmation._subject_for(company, stored_aliases(company))
    now = datetime.now(timezone.utc)
    stated: list[str] = []
    for field in dict.fromkeys((*core, *stage_fields)):
        candidate = recovery._candidate_for(field, data, redirects)
        value = candidate.get("value") if candidate else None
        if value in (None, "", [], {}):
            if field in core and not verified(field):
                return ()
            continue
        if verified(field):
            continue
        if field in recovery._NOT_RECOVERED or not candidate.get("shape_valid", True):
            return ()
        units = recovery._units(field, candidate)
        hits, _miss = recovery._confirm(field, units, pages, subject_for, now)
        if not units or len(hits) < len(units):
            return ()
        stated.append(field)
    return tuple(stated)
