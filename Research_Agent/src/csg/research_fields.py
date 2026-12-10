"""Depth field registry: the company-intelligence fields beyond the core set.

The core fields in ``research._FIELD_CRITERIA`` are the ones a reviewer needs to
trust a company row at all, and they keep their existing writers, criteria and
demoting behaviour. This module owns everything *additional*: what the field
means, which staged call researches it, how a value is shaped, whether the field
applies to a given company at all, and the focused question a gap call asks.

Keeping the specs here -- instead of adding another writer block per field to
``research.py`` -- is what lets the registry grow without the research module
growing with it. The applier lives next to the grounding machinery it must not
weaken (``research._apply_depth_fields``), and only ever writes:
  * ``company.research_outcomes[field]`` -- status, value, source, tier, reason
  * one ``company.research_evidence`` item -- claim, source, excerpt, tier
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

# --- Families and stages ------------------------------------------------------
# Families are how a reviewer reads the research; stages are how it is bought.
# A family can span one or more stage names (identity/financials/profile).
FAMILY_IDENTITY = "identity"
FAMILY_BUSINESS = "business"
FAMILY_FINANCIAL = "financial"
FAMILY_LEADERSHIP = "leadership"
FAMILY_HIRING = "hiring"
FAMILY_MARKET = "market"

STAGE_BY_FIELD: dict[str, str] = {}

# Financial kinds are compared against the value's own wording, so a valuation
# can never be stored as funding and ARR never as total revenue.
KIND_FUNDING = "funding"
KIND_ARR = "arr"
KIND_VALUATION = "valuation"
KIND_MARKET_CAP = "market_cap"


@dataclass(frozen=True)
class DepthField:
    """One researched field: meaning, shape and where it is asked for."""

    name: str
    label: str
    family: str
    stage: str
    value_type: str = "text"
    criterion: str = ""
    financial_kind: str = ""
    max_items: int = 12
    # Applicability is decided from already-verified facts, never guessed from
    # the company name (see `applicability`).
    applicable_when: str = "always"
    kind: str = "depth"

    def __post_init__(self) -> None:
        if not self.criterion:
            object.__setattr__(
                self, "criterion", f"company_{re.sub(r'[^a-z0-9]+', '_', self.name)}",
            )


DEPTH_FIELD_SPECS: tuple[DepthField, ...] = (
    # --- Company identity ---
    DepthField(
        "legal_name", "registered legal name", FAMILY_IDENTITY, "identity",
        applicable_when="always",
    ),
    DepthField(
        "trading_name", "trading or brand name when it differs from the legal name",
        FAMILY_IDENTITY, "identity",
    ),
    DepthField(
        "founded_year", "year the company was founded", FAMILY_IDENTITY, "identity",
        value_type="year",
    ),
    DepthField(
        "parent_company", "parent company that owns or controls this company",
        FAMILY_IDENTITY, "identity",
    ),
    DepthField(
        "subsidiaries", "named subsidiaries, divisions or acquired brands",
        FAMILY_IDENTITY, "identity", value_type="list_text", max_items=12,
    ),
    DepthField(
        "operating_locations", "cities and countries where the company operates",
        FAMILY_IDENTITY, "identity", value_type="list_text", max_items=15,
    ),
    # --- Business and operations ---
    DepthField(
        "business_model", "how the company makes money (subscription, services, marketplace, ...)",
        FAMILY_BUSINESS, "profile",
    ),
    DepthField(
        "target_customers", "customer segments the company sells to",
        FAMILY_BUSINESS, "profile",
    ),
    DepthField(
        "target_industries", "industries the company sells into",
        FAMILY_BUSINESS, "profile", value_type="list_text", max_items=10,
    ),
    DepthField(
        "geographic_presence", "regions or countries the company sells and delivers in",
        FAMILY_BUSINESS, "profile",
    ),
    DepthField(
        "technology_stack", "named technologies or platforms the company builds on",
        FAMILY_BUSINESS, "profile", value_type="list_text", max_items=15,
    ),
    # --- Financial intelligence ---
    DepthField(
        "revenue_currency", "currency of the reported revenue",
        FAMILY_FINANCIAL, "financials",
    ),
    DepthField(
        "revenue_period", "reporting period of the reported revenue (for example FY2023)",
        FAMILY_FINANCIAL, "financials",
    ),
    DepthField(
        "arr", "annual recurring revenue, only when the source states it",
        FAMILY_FINANCIAL, "financials", value_type="money",
        financial_kind=KIND_ARR, applicable_when="recurring_revenue",
    ),
    DepthField(
        "total_funding", "total capital raised to date",
        FAMILY_FINANCIAL, "financials", value_type="money",
        financial_kind=KIND_FUNDING, applicable_when="private_capital",
    ),
    DepthField(
        "funding_rounds", "named funding rounds with round, amount and date",
        FAMILY_FINANCIAL, "financials", value_type="list_text", max_items=12,
        applicable_when="private_capital",
    ),
    DepthField(
        "investors", "named investors or backers",
        FAMILY_FINANCIAL, "financials", value_type="list_text", max_items=15,
        applicable_when="private_capital",
    ),
    DepthField(
        "valuation", "company valuation, only when the source states it",
        FAMILY_FINANCIAL, "financials", value_type="money",
        financial_kind=KIND_VALUATION, applicable_when="private_capital",
    ),
    DepthField(
        "market_cap", "market capitalization of a public company",
        FAMILY_FINANCIAL, "financials", value_type="money",
        financial_kind=KIND_MARKET_CAP, applicable_when="public_company",
    ),
    DepthField(
        "growth_signals", "documented growth signals (new markets, headcount, expansions)",
        FAMILY_FINANCIAL, "financials", value_type="list_text", max_items=10,
    ),
    # --- Leadership ---
    DepthField(
        "founders", "named founders with their titles",
        FAMILY_LEADERSHIP, "profile", value_type="people", max_items=8,
    ),
    # --- Market and relationships (the "market" stage) ---
    DepthField(
        "products", "named products or platform modules the company sells",
        FAMILY_MARKET, "market", value_type="list_text", max_items=12,
    ),
    DepthField(
        "customers", "organisations a source names as customers in a case study or press release",
        FAMILY_MARKET, "market", value_type="list_text", max_items=12,
    ),
    DepthField(
        "partnerships", "named partners and the kind of relationship",
        FAMILY_MARKET, "market", value_type="list_text", max_items=12,
    ),
    DepthField(
        "recent_news", "announcements from the last 12 months each with its date",
        FAMILY_MARKET, "market", value_type="list_text", max_items=8,
    ),
    DepthField(
        "initiatives", "strategic initiatives the company states publicly",
        FAMILY_MARKET, "market", value_type="list_text", max_items=10,
    ),
    DepthField(
        "stated_challenges", "business or operational challenges the company itself describes",
        FAMILY_MARKET, "market", value_type="list_text", max_items=8,
    ),
    # --- Hiring and workforce ---
    DepthField(
        "open_roles", "documented open roles or role families",
        FAMILY_HIRING, "profile", value_type="list_text", max_items=15,
    ),
    DepthField(
        "hiring_trends", "documented hiring trends, such as growth areas or headcount change",
        FAMILY_HIRING, "profile",
    ),
)

DEPTH_FIELD_NAMES: tuple[str, ...] = tuple(spec.name for spec in DEPTH_FIELD_SPECS)
DEPTH_FIELDS_BY_NAME: dict[str, DepthField] = {spec.name: spec for spec in DEPTH_FIELD_SPECS}
DEPTH_CRITERIA: dict[str, str] = {
    spec.name: spec.criterion for spec in DEPTH_FIELD_SPECS
}
STAGE_BY_FIELD.update({spec.name: spec.stage for spec in DEPTH_FIELD_SPECS})


def fields_for_stage(stage: str) -> tuple[str, ...]:
    """Depth fields one staged call researches, in registry order."""
    return tuple(spec.name for spec in DEPTH_FIELD_SPECS if spec.stage == stage)


def spec_for(name: str) -> Optional[DepthField]:
    return DEPTH_FIELDS_BY_NAME.get(name)


def is_depth_field(name: str) -> bool:
    return name in DEPTH_FIELDS_BY_NAME


def prompt_label(name: str) -> str:
    spec = spec_for(name)
    return f"{name} ({spec.label})" if spec else name


def schema_lines(fields: tuple[str, ...] | None) -> str:
    """JSON schema lines for the depth fields in one request's scope.

    The research prompt's skeleton enumerates the core fields. Without their
    own lines the model answered a depth field with prose and no source key,
    which the grounded applier correctly refused. Generating the shape from the
    registry means a new field cannot be requested without its value, source
    and excerpt keys being specified.
    """
    if not fields:
        return ""
    examples = {
        "year": '"<4-digit year or null>"',
        "money": '"<amount with currency as stated by the source, or null>"',
        "list_text": '["item as stated by the source", ...] or null',
        "people": '[{"name": "...", "title": "...", "bio": "...", '
                  '"profile_url": "..."}] or null',
    }
    blocks: list[str] = []
    for field in fields:
        spec = spec_for(field)
        if spec is None:
            continue
        example = examples.get(
            spec.value_type,
            '"<short factual value as stated by the source, or null>"',
        )
        blocks.append(
            ",\n    \"" + spec.name + "\": " + example
            + ",\n    \"" + spec.name + '_source_url": "exact supporting URL or null"'
            + ",\n    \"" + spec.name + '_excerpt": "exact supporting excerpt containing the value, or null"'
        )
    return "".join(blocks)


def question_for(name: str) -> str:
    """The focused question a targeted gap call asks about one field."""
    if name == "leadership":
        return (
            "Who are the current CEO, CTO or CIO, CHRO or Chief People Officer, VP or Head of"
            " Engineering and Head of Talent Acquisition? Name only people a source states in"
            " that role, each with its URL and an exact excerpt."
        )
    core = {
        "description": "What does the company do, in one sentence a source states?",
        "services": "What products or services does the company itself say it offers?",
        "hiring_service_fit": (
            "Which functions is the company hiring for, or does it use contractors or"
            " staffing partners? Answer only from a source that says so."),
    }
    if name in core:
        return core[name] + " Give its URL and an exact excerpt."
    spec = spec_for(name)
    if spec is None:
        return f"Is there a documented value for {name}?"
    return (
        f"Is there a documented {spec.label} for this company? Answer only from a"
        f" source that states {name}, with its URL and an exact excerpt."
    )


# --- Normalization -----------------------------------------------------------
_NULLISH = {"", "null", "none", "n/a", "na", "unknown", "not available", "not disclosed"}
_MALFORMED = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS = re.compile(r"\s+")
_DIGIT = re.compile(r"\d")
_YEAR = re.compile(r"^(1[89]\d\d|20\d\d|21\d\d)$")


def _clean(text: str) -> str:
    return _WS.sub(" ", str(text)).strip(" \t,;|")


def _is_bad_text(text: str) -> bool:
    return bool(_MALFORMED.search(text))


def _clean_text(value: Any, max_chars: int = 300) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = _clean(value)
    if not text or text.casefold() in _NULLISH or _is_bad_text(text):
        return None
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0].strip()
    return text or None


def _clean_year(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    elif isinstance(value, str):
        text = _clean(value)
        match = re.search(r"\b(1[89]\d\d|20\d\d|21\d\d)\b", text)
        if not match:
            return None
        year = int(match.group(1))
    else:
        return None
    if not 1800 <= year <= 2100:
        return None
    return year


def _clean_money(value: Any) -> Optional[str]:
    """A money claim keeps the source's wording but must state a number."""
    text = _clean_text(value, 120)
    if text is None or not _DIGIT.search(text):
        return None
    return text


def _as_items(value: Any) -> list[Any]:
    if isinstance(value, str):
        parts = re.split(r"\s*[;\n]\s*", value)
        if len(parts) == 1:
            parts = [part.strip() for part in value.split(",")] if value.count(",") > 1 else parts
        return [part for part in parts if part and part.strip()]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _clean_list(value: Any, max_items: int) -> Optional[list[str]]:
    items: list[str] = []
    seen: set[str] = set()
    for raw in _as_items(value):
        text = _clean_text(raw, 400)   # a stated challenge is a sentence; cut short it changes meaning
        if text is None:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        items.append(text)
        if len(items) >= max_items:
            break
    return items or None


def _clean_people(value: Any, max_items: int) -> Optional[list[dict[str, str]]]:
    people: list[dict[str, str]] = []
    seen: set[str] = set()
    raw_items = value if isinstance(value, (list, tuple)) else [value]
    for raw in raw_items:
        person: Optional[dict[str, str]] = None
        if isinstance(raw, dict):
            name = _clean_text(raw.get("name") or raw.get("person"), 120)
            title = _clean_text(raw.get("title") or raw.get("role"), 120)
            if name:
                person = {"name": name}
                if title:
                    person["title"] = title
        elif isinstance(raw, str):
            text = _clean_text(raw, 200)
            if text:
                parts = [part.strip() for part in re.split(r"\s+[-–—]\s+|\s*,\s*", text, maxsplit=1)]
                person = {"name": parts[0]}
                if len(parts) > 1 and parts[1]:
                    person["title"] = parts[1]
        if not person:
            continue
        key = person["name"].casefold()
        if key in seen:
            continue
        seen.add(key)
        people.append(person)
        if len(people) >= max_items:
            break
    return people or None


def normalize_value(spec: DepthField, value: Any) -> tuple[Optional[Any], str]:
    """Shape one claimed value, or explain why it cannot be a fact.

    This is shape only. Whether the source states the value is decided by the
    grounding checks in ``research`` -- validation here can never accept a
    claim on the model's word.
    """
    if spec.value_type == "year":
        year = _clean_year(value)
        if year is None:
            return None, "value is not a plausible founding year"
        return year, ""
    if spec.value_type == "money":
        money = _clean_money(value)
        if money is None:
            return None, "value does not state a monetary amount"
        return money, ""
    if spec.value_type == "list_text":
        items = _clean_list(value, spec.max_items)
        if not items:
            return None, "value does not contain any usable items"
        return items, ""
    if spec.value_type == "people":
        people = _clean_people(value, spec.max_items)
        if not people:
            return None, "value does not contain a complete person"
        return people, ""
    text = _clean_text(value)
    if text is None:
        return None, "value is empty, null-ish, or malformed"
    return text, ""


# --- Applicability -----------------------------------------------------------
_NON_RECURRING_CATEGORIES = frozenset({
    "it services", "consulting", "professional services", "staffing",
    "systems integration", "staffing and recruiting",
})


def _value_text(value: Any) -> str:
    if isinstance(value, dict):
        value = next((item for item in value.values() if isinstance(item, str)), "")
    return _clean(str(value or "")).casefold()


def applicability(company: Any) -> dict[str, Optional[bool]]:
    """Whether each depth field can apply to this company.

    ``True`` -- research it. ``False`` -- mark it ``not_applicable`` instead of
    letting it look missing forever. ``None`` -- too little is known yet, so it
    stays researchable (an unverified applicability guess is never stored).
    Facts come from values already accepted for the company, never from its
    name.
    """
    company_type = _value_text(getattr(company, "company_type", None))
    category = _value_text(getattr(company, "business_category", None))
    public = "public" in company_type and "private" not in company_type
    private_known = bool(company_type) and not public
    non_recurring = (
        "system integrator" in company_type or category in _NON_RECURRING_CATEGORIES
    )
    recurring_known = bool(company_type or category)

    rules: dict[str, Optional[bool]] = {}
    for spec in DEPTH_FIELD_SPECS:
        rule = spec.applicable_when
        if rule == "public_company":
            rules[spec.name] = True if public else (False if company_type else None)
        elif rule == "private_capital":
            rules[spec.name] = False if public else (True if private_known else None)
        elif rule == "recurring_revenue":
            if non_recurring:
                rules[spec.name] = False
            else:
                rules[spec.name] = True if recurring_known else None
        else:
            rules[spec.name] = True
    return rules


def not_applicable_reason(spec: DepthField, company: Any) -> str:
    if spec.applicable_when == "public_company":
        return "not applicable: the company is not a public company"
    if spec.applicable_when == "private_capital":
        return "not applicable: a public company raises capital in the market, not in funding rounds"
    if spec.applicable_when == "recurring_revenue":
        return "not applicable: the company's verified business model is services-based, not recurring"
    return "not applicable to this company"


# --- Result shapes -----------------------------------------------------------
ACCEPTED = "accepted_and_mapped"
NOT_APPLICABLE = "not_applicable"
REJECTED = "found_but_rejected"
NOT_FOUND = "searched_but_not_found"


def canonical_value(value: Any) -> str:
    """Value identity for dedupe/conflict grouping."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).casefold()
    return _clean(str(value or "")).casefold()
