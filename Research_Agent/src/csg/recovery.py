"""Keep what the provider found, and confirm it on the page it cites.

Grounded research accepts a claim only when Google's grounding metadata ties it
to a source. About half of the replies in the "Final Test" run came back with no
such metadata, and every value in them was discarded, although each value cited
a source page and quoted it.

This module keeps those values and gives them a second, independent way to be
confirmed:

1. ``capture_candidates`` records every rejected value on its field as a
   ``candidate``: the value, the page it cites, the quoted text, and why it was
   rejected. A candidate is never a fact. It does not reach the company's typed
   fields, scoring, qualification or the Outreach hand-off, and the field keeps
   its ``found_but_rejected`` status.

2. ``recover_candidates`` fetches the cited page itself and runs the same page
   matchers, authority and freshness rules the page-confirmation step uses
   (``page_confirmation._check``). Only a claim the page states, about this
   company, from a source of sufficient authority and recency, goes on. It is
   then applied through the ordinary acceptance code with the page's own
   sentence as the supporting text, so every other rule (financial concept,
   conflicts, hiring-fit quality, website host) still applies. The result is
   labelled ``page_verified``; it is never presented as grounded.

No model call and no paid provider is involved.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

from . import claim_matching as cm
from . import claim_quality, freshness, page_confirmation, reground, research_fields, titles
from .aliases import stored_aliases
from .diagnostics import log_event
from .discovery import research

PAGE_VERIFIED = "page_verified"
# A value the model reported with a source URL that grounding could not tie to
# that source. Accepted on the first answer, low confidence, never "verified".
MODEL_REPORTED = "model_reported"
# On unless switched off (RESEARCH_MODEL_REPORTED=false), which restores the earlier
# behaviour: a rejected value stays a candidate and is confirmed on its page, re-asked
# (RESEARCH_REGROUND) or left for review.
MODEL_REPORTED_ENABLED = os.environ.get("RESEARCH_MODEL_REPORTED", "true").lower() not in {"0", "false", "no"}
REGISTRY = "_candidates"
_HINT = "discovery_hint_unverified"

MAX_PAGES = 14
TIME_BUDGET_SECONDS = 45.0
_MAX_VALUE_CHARS = 700
_MAX_LIST_ITEMS = 20

# A rejection for one of these reasons says the claim could not be tied to a
# source, not that the claim is wrong. Any other reason (a financial concept
# mismatch, two conflicting claims, corrupted text, a call to action, a host
# that is not the company's) is a judgement about the claim, and a page cannot
# overturn it.
RECOVERABLE_CODES = frozenset({
    "grounding_unavailable", "url_not_in_grounding", "segment_does_not_state_claim",
    "claim_not_in_excerpt", "validation_failed", "rejected",
})

_PEOPLE = ("leadership",)          # people carried as a list with one source each
# Fields that page_confirmation._match settles with a dedicated matcher.
_DEDICATED = frozenset({
    "leadership", "founders", "official_website", "legal_name", "headquarters", "parent_company",
    "funding", "total_funding", "funding_rounds", "revenue", "arr", "employee_range",
    "open_roles", "technology_stack",
})
# Recovered only through their own matchers; a free-text classification claim
# has no page-level rule that can establish it.
_NOT_RECOVERED = frozenset({"company_classification"})
_SHORT = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- capture ----------------------------------------------------------------------

def _clip(value: Any) -> Any:
    if isinstance(value, str):
        # A link is never cut: shortened, it opens nothing.
        if value.startswith(("http://", "https://")) and " " not in value:
            return value
        return value[:_MAX_VALUE_CHARS]
    if isinstance(value, list):
        return [_clip(v) for v in value[:_MAX_LIST_ITEMS]]
    if isinstance(value, dict):
        return {str(k): _clip(v) for k, v in list(value.items())[:_MAX_LIST_ITEMS]}
    return value


def _present(value: Any) -> bool:
    return value not in (None, "", [], {})


def _response_key(field: str, data: dict[str, Any]) -> Optional[str]:
    if field == "company_classification":
        return "company_type" if _present(data.get("company_type")) else None
    if field == "employee_range":
        for key in ("employee_range", "employee_count"):
            if _present(data.get(key)):
                return key
        return None
    return field if _present(data.get(field)) else None


def _people(raw: Any) -> list[dict[str, Any]]:
    people = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            people.append({k: _clip(item.get(k)) for k in ("name", "title", "source_url", "excerpt")
                           if item.get(k)})
    return people


def _resolve(url: Any, redirects: dict[str, str]) -> Optional[str]:
    """The real page behind a cited URL, when the provider's redirect was resolved."""
    if not isinstance(url, str) or not url.strip():
        return None
    canonical = research._normalize_grounding_url(url)
    return str(redirects.get(canonical or "") or url).strip()


def _candidate_for(field: str, data: dict[str, Any], redirects: dict[str, str]) -> Optional[dict[str, Any]]:
    if field in _PEOPLE:
        people = _people(data.get(field))
        if not people:
            return None
        for person in people:
            person["source_url"] = _resolve(person.get("source_url"), redirects)
        urls = [p["source_url"] for p in people if p.get("source_url")]
        return {"value": [{k: v for k, v in p.items() if k in ("name", "title")} for p in people],
                "people": people, "source_url": urls[0] if urls else None, "excerpt": None}
    key = _response_key(field, data)
    if key is None:
        return None
    raw = data[key]
    spec = next((s for s in research_fields.DEPTH_FIELD_SPECS if s.name == field), None)
    candidate: dict[str, Any] = {}
    value = raw
    if spec is not None:
        normalized, _error = research_fields.normalize_value(spec, raw)
        if normalized is None:
            candidate["shape_valid"] = False       # not a usable value: kept for the record only
        else:
            value = normalized
    source_key = f"{key}_source_url"
    url = data.get(source_key) or (data.get("employee_range_source_url") if key == "employee_count" else None)
    excerpt = data.get(f"{key}_excerpt")
    source_url = _resolve(url, redirects)
    if isinstance(value, list) and (field in claim_quality.DESCRIBES_THE_BUSINESS
                                    or field == "technology_stack"):
        kept = claim_quality.usable_items(field, value, source_url or "")
        # technology_stack: an all-tags list is not a real stack -- keep nothing
        # and mark it not-found, so a website-instrumentation list never stands
        # in as the engineering stack. Other fields keep the raw value when the
        # filter would empty it (better a flagged value than none).
        if field == "technology_stack":
            value, unusable = kept, not kept
        else:
            value = kept or value
            unusable = not kept
    else:
        unusable = bool(claim_quality.offering_problem(field, str(value), source_url or ""))
    if field in ("funding", "total_funding"):
        unusable = unusable or bool(claim_quality.acquisition_not_funding(str(value)))
    if unusable:
        candidate["shape_valid"] = False       # contract wording or a purchase: not a value of this field
    candidate.update(value=_clip(value), source_url=source_url,
                     excerpt=_clip(excerpt) if isinstance(excerpt, str) else None)
    return candidate


def registry(company: Any) -> dict[str, dict[str, Any]]:
    """The candidates still unresolved, by field.

    A working index only: each candidate is also stored on its own field, which
    is where it is kept. When a run resumes, the index is rebuilt from there.
    """
    found = company.research_outcomes.get(REGISTRY)
    if not isinstance(found, dict):
        found = {}
        for field, outcome in company.research_outcomes.items():
            if not field.startswith("_") and isinstance(outcome, dict) and isinstance(outcome.get("candidate"), dict):
                found[field] = outcome["candidate"]
        company.research_outcomes[REGISTRY] = found
    return found


def release(company: Any) -> None:
    """Drop the working index once the company's research is done; the candidates stay on their fields."""
    attach(company)
    company.research_outcomes.pop(REGISTRY, None)


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("http://", "https://"))


def _has_source(candidate: dict[str, Any]) -> bool:
    if _is_url(candidate.get("source_url")):
        return True
    return any(_is_url(p.get("source_url")) for p in candidate.get("people") or [] if isinstance(p, dict))


def _cited_urls(data: dict[str, Any]) -> set[str]:
    """Every URL the response cites, as written, so the ordinary acceptance code can find them."""
    urls: set[str] = set()

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for item in node:
                walk(item, key)
        elif isinstance(node, str) and key.endswith("source_url") and _is_url(node):
            urls.add(node.strip())

    walk(data)
    return urls


# Page check first (RESEARCH_OPT_PAGE_FIRST): while this holds a list, a value is not taken on
# the model's word until the cited page and the company's own pages have been read for it.
_held: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("research_held_words", default=None)


def hold_model_reported(on: bool) -> None:
    """Start (or clear) holding for one company's research."""
    _held.set([] if on else None)


def holding() -> bool:
    return _held.get() is not None


def release_model_reported(company: Any) -> list[str]:
    """After the page check: what no page confirmed is kept on the model's word, as
    before. Each answer is judged with the value it gave: only a value a page
    contradicts stays a candidate, never an earlier answer's different value."""
    held = _held.get()
    if not held:
        return []
    accepted: list[str] = []
    token = _held.set(None)
    try:
        for data, fields, redirects, given in held:
            pool = registry(company)
            restored: dict[str, tuple[Any, Any]] = {}
            for field, candidate in given.items():
                if (company.research_outcomes.get(field) or {}).get("status") in (research_fields.ACCEPTED,
                                                                                  "accepted_and_mapped"):
                    continue    # a page or an earlier answer already settled it
                latest = pool.get(field) if isinstance(pool.get(field), dict) else {}
                check = latest.get("verification")
                if (isinstance(check, dict) and check.get("result") == cm.CONTRADICTED
                        and latest.get("value") == candidate.get("value")):
                    continue
                pool[field] = copy.deepcopy(candidate)
                restored[field] = (latest, check)
            attach(company)
            accepted += accept_model_reported(company, data, fields, redirects)
            pool = registry(company)
            for field, (latest, check) in restored.items():
                entry = pool.get(field)
                if not isinstance(entry, dict):
                    continue
                if latest.get("value") != entry.get("value") and field not in accepted:
                    pool[field] = latest        # the newer candidate is the one still open
                elif isinstance(check, dict) and latest.get("value") == entry.get("value"):
                    entry["verification"] = check       # already checked: not read again
            attach(company)
        if keep_every_leader():
            for data, fields, redirects, _given in held:
                accept_unsupported_people(company, data, fields, redirects)
    finally:
        _held.reset(token)
    held.clear()
    return accepted


def keep_every_leader() -> bool:
    """Whether a list of leaders a page confirmed only in part keeps the rest for their own check.

    Such a list is set aside whole, and once another answer settles the field nobody in it is looked at
    again: people named with their office on the company's own team page vanished. Kept, each is held as
    ``unconfirmed_people`` and becomes a leader only by ``confirm_held_people``'s rules. Part of the
    hybrid search; ``RESEARCH_KEEP_EVERY_LEADER=true`` turns it on for Google's searches too."""
    from . import search_provider

    wanted = os.environ.get("RESEARCH_KEEP_EVERY_LEADER", "").strip().lower()
    if wanted:
        return wanted in {"1", "true", "yes"}
    return search_provider.choice()[0] == search_provider.HYBRID


def accept_model_reported(
    company: Any, data: Optional[dict[str, Any]], fields: Any, redirects: Optional[dict[str, str]] = None,
) -> list[str]:
    """Keep a value the model reported with a source URL, labelled ``model_reported``.

    A value that failed only because the provider's grounding metadata did not tie
    it to its source (no metadata, a URL outside the grounded sources, a segment
    that does not state the claim, an excerpt that does not match) is accepted on
    the first answer instead of being asked about again. It is stored with low
    confidence, its source URL and excerpt, and the original grounding reason on
    the field. It is never ``page_verified`` and never counted as verified.

    The value still goes through the ordinary acceptance code, so every judgement
    rule applies: corrupted text, a financial concept mismatch, conflicting claims,
    a host that is not the company's, a call to action. A value rejected by one of
    those stays a candidate. A value with no source URL at all stays a candidate.
    No model call and no page fetch is made.
    """
    if not isinstance(data, dict) or not MODEL_REPORTED_ENABLED:
        return []
    if (held := _held.get()) is not None:
        seen = registry(company)
        held.append((data, tuple(fields), redirects,
                     {f: copy.deepcopy(seen[f]) for f in fields if isinstance(seen.get(f), dict)}))
        return []
    pool = registry(company)
    promote = {
        field for field in fields
        if isinstance(pool.get(field), dict) and pool[field].get("verification") is None
        and pool[field].get("shape_valid", True) and pool[field].get("reason_code") in RECOVERABLE_CODES
        and _has_source(pool[field])
        # Promoting would replace the discovery value that scoring reads, on the
        # model's word alone: the answer stays a candidate, which is displayed.
        and (company.research_outcomes.get(field) or {}).get("status") != _HINT
    }
    if not promote:
        return []
    keys_before = {item.get("evidence_key") for item in company.research_evidence if isinstance(item, dict)}
    research._apply_firmographics(
        company, data, source=MODEL_REPORTED, allowed_source_urls=_cited_urls(data),
        searched_fields=set(promote), grounding_redirects=redirects or {}, grounding_available=True,
    )
    now = _now()
    accepted: list[str] = []
    grounding = company.research_outcomes.get("_grounding")
    for field in sorted(promote):
        outcome = company.research_outcomes.get(field)
        candidate = pool[field]
        if not isinstance(outcome, dict) or outcome.get("status") not in (research_fields.ACCEPTED,
                                                                          "accepted_and_mapped"):
            if isinstance(outcome, dict) and outcome.get("reason"):
                # A judgement rule now refuses it: the new reason is the real one.
                candidate["reason"] = outcome["reason"]
                candidate["reason_code"] = outcome.get("reason_code") or research._rejection_code(outcome["reason"])
            continue
        outcome["verification"] = MODEL_REPORTED
        outcome["confidence"] = "low"
        outcome["model_reported"] = {
            "grounding_reason": candidate.get("reason"), "grounding_reason_code": candidate.get("reason_code"),
            "source_url": candidate.get("source_url"), "stage": candidate.get("stage"), "accepted_at": now,
        }
        if outcome.get("family") is not None:     # a depth field names its own acceptance reason
            outcome["reason"] = "reported by the model with a source URL; not tied to its source by grounding"
        attribute = research._PROVENANCE_OUTCOME_FIELDS.get(field)
        stored = getattr(company, attribute, None) if attribute else None
        if stored is not None and getattr(stored, "source", None) == MODEL_REPORTED:
            stored.confidence = "low"
        for item in company.research_evidence:
            if (isinstance(item, dict) and item.get("field") == field
                    and item.get("evidence_key") not in keys_before):
                item["confidence"] = "low"
                item["model_reported"] = True
        if isinstance(grounding, dict) and isinstance(grounding.get("rejected_fields"), dict):
            grounding["rejected_fields"].pop(field, None)
        accepted.append(field)
    attach(company)
    return accepted


def accept_unsupported_people(
    company: Any, data: Optional[dict[str, Any]], fields: Any, redirects: Optional[dict[str, str]] = None,
) -> list[str]:
    """Judge each leader grounding did not cover on their own; return the names held.

    When grounding states some people of a list and not others, the field is
    accepted for the ones it states and the rest used to vanish without a trace.
    Each of the rest that cites a page passes the same judgement rules as
    ``accept_model_reported`` and is held on the field as
    ``unconfirmed_people``: kept with its source, not shown as a leader. These
    names are often people who have left, so only the company's own current
    page listing them makes them one (``drop_confirmed_unconfirmed``).
    """
    if not isinstance(data, dict) or not MODEL_REPORTED_ENABLED or "leadership" not in fields:
        return []
    outcome = company.research_outcomes.get("leadership")
    if not isinstance(outcome, dict) or outcome.get("status") != "accepted_and_mapped":
        return []   # a field rejected as a whole is accept_model_reported's job
    redirects = redirects or {}
    held = _leader_names(company)
    held |= {_claim_name(item.get("claim")) for item in outcome.get("unconfirmed_people") or []}
    missing = []
    for person in research._normalize_leadership(data.get("leadership")):
        page = _resolve(person.get("source_url"), redirects)
        if person["name"].casefold() in held or not _is_url(page) or research._is_grounding_redirect(page):
            continue
        missing.append(person)
        held.add(person["name"].casefold())
    if not missing:
        return []
    before = dict(outcome)
    keys_before = {item.get("evidence_key") for item in company.research_evidence if isinstance(item, dict)}
    research._apply_firmographics(
        company, {"leadership": missing}, source=MODEL_REPORTED,
        allowed_source_urls={p["source_url"] for p in missing},
        searched_fields={"leadership"}, grounding_redirects=redirects, grounding_available=True,
    )
    added = [
        item for item in company.research_evidence
        if isinstance(item, dict) and item.get("field") == "leadership"
        and item.get("evidence_key") not in keys_before
    ]
    for item in added:
        item["confidence"] = "low"
        item["model_reported"] = True
        company.research_evidence.remove(item)
    names = [str(item["claim"].get("name")) for item in added]
    company.research_outcomes["leadership"] = {
        **before,
        **({"unconfirmed_people": [*(before.get("unconfirmed_people") or []), *added]} if added else {}),
    }
    grounding = company.research_outcomes.get("_grounding")
    if names and isinstance(grounding, dict) and isinstance(grounding.get("rejected_fields"), dict):
        grounding["rejected_fields"].pop("leadership", None)
    return names


def _claim_name(claim: Any) -> str:
    if isinstance(claim, dict) and isinstance(claim.get("leadership"), dict):
        claim = claim["leadership"]
    return " ".join(str((claim or {}).get("name") or "").split()).casefold() if isinstance(claim, dict) else ""


def _leader_names(company: Any) -> set[str]:
    return {
        _claim_name(item.get("claim")) for item in company.research_evidence
        if isinstance(item, dict) and item.get("field") == "leadership"
    } - {""}


def drop_confirmed_unconfirmed(company: Any) -> None:
    """A held-back name the company's page now lists is settled by that page."""
    outcome = company.research_outcomes.get("leadership")
    if not isinstance(outcome, dict) or not outcome.get("unconfirmed_people"):
        return
    shown = _leader_names(company)
    waiting = [i for i in outcome["unconfirmed_people"] if _claim_name(i.get("claim")) not in shown]
    confirmed = [str((i.get("claim") or {}).get("name")) for i in outcome["unconfirmed_people"]
                 if _claim_name(i.get("claim")) in shown]
    if confirmed:
        outcome["confirmed_by_site"] = sorted({*(outcome.get("confirmed_by_site") or []), *confirmed})
    if waiting:
        outcome["unconfirmed_people"] = waiting
    else:
        outcome.pop("unconfirmed_people")


# Reading the page a held-back name cites costs no model request, so it is on by
# default. RESEARCH_CONFIRM_PEOPLE=false leaves such names held.
CONFIRM_PEOPLE = os.environ.get("RESEARCH_CONFIRM_PEOPLE", "true").lower() not in {"0", "false", "no"}
MAX_PEOPLE_PAGES = 10
_SECOND_LEVEL = frozenset({"co", "com", "org", "net", "ac", "gov", "edu"})


def _publisher(url: Any) -> str:
    """The registrable domain of a link: two pages of one site are one source."""
    host = research._url_host(url) if isinstance(url, str) else None
    labels = (host or "").split(".")
    if len(labels) > 2 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _other_publishers(company: Any, item: dict[str, Any], waiting: list[dict[str, Any]]) -> list[str]:
    """Links from other publishers that name this person in this office.

    Two publishers corroborate a name only when one of them is authoritative for
    it: the company itself, a regulator or a press-release wire.
    """
    from . import recency

    claim = recency._claim_of(item)
    person, offices = titles.person_key(claim.get("name")), set(recency.offices_of(claim.get("title")))
    title = set(titles.parts(claim.get("title")))

    def same_office(other: Any) -> bool:
        return bool(offices & set(recency.offices_of(other))) or bool(title & set(titles.parts(other)))

    links = [c.get("source_url") for c in recency.changes(company)
             if c.get("type") == "executive" and titles.person_key(c.get("person")) == person
             and same_office(c.get("role"))]
    for other in waiting:
        found = recency._claim_of(other)
        if other is not item and titles.person_key(found.get("name")) == person and same_office(found.get("title")):
            links.append(other.get("source_url"))
    own = item.get("source_url")
    others = [u for u in dict.fromkeys(links) if _is_url(u) and _publisher(u) != _publisher(own)]
    aliases = set(stored_aliases(company))
    authoritative = any(
        research._source_quality_tier(u, company.domain, aliases) <= research.SOURCE_TIER_FIRST_PARTY
        for u in [own, *others] if _is_url(u))
    return others if others and authoritative else []


# A page of the company's own naming this many of its leaders is its leadership
# page; an executive appointment older than this that the page does not reflect
# may well have ended.
_TEAM_PAGE_PEOPLE = 5
_FRESH_APPOINTMENT_DAYS = 183


def _leadership_page(company: Any, documents: Any) -> Optional[str]:
    """The text of the company's own leadership page, if one was read."""
    from . import recency

    known = {titles.person_key(recency._claim_of(i).get("name")) for i in recency.leaders(company)}
    for document in documents or []:
        text = titles.person_key(" ".join(getattr(document, "blocks", None) or []))
        if sum(1 for name in known if len(name) > 5 and name in text) >= _TEAM_PAGE_PEOPLE:
            return text
    return None


def _left_off_the_leadership_page(company: Any, item: dict[str, Any], page: Optional[str], now: datetime) -> bool:
    """An executive the company's current page omits, with no recent appointment to explain it."""
    from . import recency

    claim = recency._claim_of(item)
    person = titles.person_key(claim.get("name"))
    if page is None or person in page or not recency.offices_of(claim.get("title")):
        return False
    dates = [item.get("appointed")] + [
        c.get("date") for c in recency.changes(company)
        if c.get("type") == "executive" and titles.person_key(c.get("person")) == person]
    newest = max((d for d in (recency.date_in(x, now.date()) for x in dates) if d), default=None)
    return newest is None or (now.date() - newest).days > _FRESH_APPOINTMENT_DAYS


async def confirm_held_people(
    company: Any, *, run_id: Optional[str] = None, documents: Any = None, reader: Any = None,
    time_budget: float = TIME_BUDGET_SECONDS, now: Optional[datetime] = None,
) -> list[str]:
    """Show a held-back leader once something besides the model's list states it.

    A name is held when others in the same answer were grounded and it was not,
    or when only the follow-up named it. It becomes a leader when the page it
    cites (or the company's own site) states the name with that office, or when
    two publishers, one of them authoritative, name it. A reported departure
    keeps it held, and so does the company's own leadership page leaving out an
    executive who was not appointed recently. Returns the names shown.
    """
    from . import recency

    outcome = company.research_outcomes.get("leadership")
    waiting = list(outcome.get("unconfirmed_people") or []) if isinstance(outcome, dict) else []
    if not CONFIRM_PEOPLE or not waiting:
        return []
    now = now or datetime.now(timezone.utc)
    own_reader = reader is None
    reader = reader or page_confirmation.PageReader()
    site = _site_pages(documents)
    shown: list[str] = []
    try:
        urls = list(dict.fromkeys(i.get("source_url") for i in waiting if _is_url(i.get("source_url"))))
        tasks = {url: reader.read(url) for url in urls[:MAX_PEOPLE_PAGES]}
        if tasks:
            await asyncio.wait(tasks.values(), timeout=time_budget)
        pages: dict[str, Any] = {}
        for url, task in tasks.items():
            if task.done() and not task.cancelled():
                pages[url] = task.result()
            else:
                task.cancel()
        subject_for = page_confirmation._subject_for(company, stored_aliases(company))
        departed = {titles.person_key(c.get("person")) for c in recency.changes(company)
                    if c.get("type") == "departure"}
        listed = {titles.person_key(recency._claim_of(i).get("name")) for i in recency.leaders(company)}
        team = _leadership_page(company, documents)
        still: list[dict[str, Any]] = []
        for item in waiting:
            claim = recency._claim_of(item)
            person = titles.person_key(claim.get("name"))
            if person in listed:
                continue
            if person in departed or _left_off_the_leadership_page(company, item, team, now):
                still.append(item)
                continue
            cited = pages.get(item.get("source_url"))
            hits, _miss = _confirm("leadership", [claim], [p for p in (*site, cited) if p], subject_for, now)
            if hits:
                _unit, passage, url, _page = hits[0]
                promoted = {**item, "source_url": url, "excerpt": passage, "confidence": "medium",
                            "verification_method": PAGE_VERIFIED, "verification_path": PAGE_VERIFIED,
                            "source_tier": research._source_quality_tier(
                                url, company.domain, set(stored_aliases(company)))}
                promoted.pop("model_reported", None)
            elif others := _other_publishers(company, item, waiting):
                promoted = {**item, "confidence": "low", "model_reported": True,
                            "verification_method": MODEL_REPORTED, "corroborated_by": others}
            else:
                still.append(item)
                continue
            promoted["evidence_key"] = research._evidence_key(
                "leadership", "company_leadership", claim, promoted.get("source_url"), promoted.get("excerpt"))
            company.research_evidence.append(promoted)
            outcome["evidence_keys"] = [*(outcome.get("evidence_keys") or []), promoted["evidence_key"]]
            listed.add(person)
            shown.append(str(claim.get("name")))
        if shown:
            outcome["confirmed_people"] = sorted({*(outcome.get("confirmed_people") or []), *shown})
            if outcome.get("status") not in (research_fields.ACCEPTED, "accepted_and_mapped"):
                outcome["status"] = "accepted_and_mapped"
        if still:
            outcome["unconfirmed_people"] = still
        else:
            outcome.pop("unconfirmed_people", None)
    finally:
        if own_reader:
            await reader.__aexit__(None, None, None)
    if shown:
        log_event("research_people_confirmed", domain=company.domain, run_id=run_id, people=len(shown))
    return shown


def attach(company: Any) -> None:
    """Show each unresolved candidate on its field; drop the ones now settled."""
    pool = registry(company)
    for field in list(pool):
        outcome = company.research_outcomes.get(field)
        status = (outcome or {}).get("status")
        if status in (research_fields.ACCEPTED, "accepted_and_mapped", "carried_forward"):
            pool.pop(field, None)
            if isinstance(outcome, dict):
                outcome.pop("candidate", None)
        elif isinstance(outcome, dict):
            outcome["candidate"] = pool[field]
    if not pool:
        company.research_outcomes.pop(REGISTRY, None)


def capture_candidates(
    company: Any, data: Optional[dict[str, Any]], fields: Any, redirects: Optional[dict[str, str]] = None,
    *, stage: str = "",
) -> int:
    """Record the value of every rejected field of a response; returns how many."""
    if not isinstance(data, dict):
        return 0
    redirects = redirects or {}
    pool = registry(company)
    captured = 0
    for field in fields:
        outcome = company.research_outcomes.get(field)
        # A field holding a discovery guess reports that instead of "rejected",
        # but the researched answer is still worth keeping.
        if not isinstance(outcome, dict) or outcome.get("status") not in ("found_but_rejected", _HINT):
            continue
        candidate = _candidate_for(field, data, redirects)
        if candidate is None:
            continue
        why = outcome.get("reason")
        code = outcome.get("reason_code") or research._rejection_code(why)
        candidate.update(reason=why, reason_code=code, stage=stage,
                         captured_at=_now(), verification=None)
        held = pool.get(field)
        if reground.is_reground_stage(stage) and isinstance(held, dict):
            # The second answer is kept beside the first, never in its place.
            held.setdefault("second_attempts", []).append(
                {k: candidate.get(k) for k in ("value", "source_url", "excerpt", "reason", "reason_code",
                                               "stage", "captured_at")})
            captured += 1
            continue
        pool[field] = candidate
        captured += 1
    attach(company)
    return captured


# --- verification -----------------------------------------------------------------

def _units(field: str, candidate: dict[str, Any]) -> list[Any]:
    value = candidate.get("value")
    if field in _PEOPLE:
        return list(candidate.get("people") or [])
    return list(value) if isinstance(value, list) else [value]


def _short_verdict(document: cm.Document, subject: cm.Subject, value: str) -> cm.Verdict:
    """A short value ("Cybersecurity") is stated only by a sentence that names the company.

    On the company's own site any block counts as being about the company, which
    is too loose for a single common word: a heading such as "What is AI
    governance software?" would confirm "Software". The company must be named
    in the same block as the value.
    """
    for block in document.blocks:
        if len(block) <= 500 and cm._phrase(value, block) and subject.named_in(block):
            return cm._confirmed(block)
    return cm._absent(document, subject, [value], "the page does not state this")


def _verdict(field: str, unit: Any, document: cm.Document, subject: cm.Subject) -> cm.Verdict:
    if field not in _DEDICATED and isinstance(unit, str) and len(" ".join(unit.split())) < _SHORT:
        verdict = _short_verdict(document, subject, " ".join(unit.split()))
        if verdict.result == cm.CONFIRMED and subject.tier > 3:
            return cm.Verdict(cm.LOW_AUTHORITY, "the page states it, but the publisher is not authoritative",
                              verdict.excerpt, verdict.passage)
        return verdict
    return page_confirmation._match(field, unit, document, subject)


# --- what a page must show before a descriptive claim is accepted --------------------
#
# The live audit found four accepted claims that the page did not really support: a business
# model ("Subscription") confirmed by a warranty footnote, one industry out of three confirmed
# by a customer-count sentence, a product list read from a filing two years old, and a company
# tagline with a corrupted character. Matching words is not enough. For the descriptive fields
# below the page must also state the value as that field, about this company, and recently
# enough to describe the company today. Anything weaker stays a candidate.

# How old the evidence for a present-tense descriptive claim may be, in days. Fields that already
# have a window in ``freshness.WINDOW_DAYS`` keep it. Facts that are events (founding year,
# investors, subsidiaries, former names) are historical by nature and are not listed.
_STATE_WINDOWS: dict[str, int] = {
    "description": 365, "services": 365, "products": 365, "business_model": 365,
    "business_category": 365, "industry": 365, "target_customers": 365, "target_industries": 365,
    "geographic_presence": 365, "operating_locations": 365, "growth_signals": 365,
    "customers": 730, "partnerships": 730,
}
# Fields whose value is a generic category ("Subscription", "Insurers"): a common word that
# appears on almost any page, so it counts only inside a sentence that frames it as this field.
_CATEGORICAL = frozenset({
    "business_model", "target_industries", "industry", "business_category", "target_customers",
})
_CATEGORY_CUES: dict[str, re.Pattern[str]] = {
    "business_model": re.compile(
        r"\b(?:business model|subscription[- ]based|software[- ]as[- ]a[- ]service|saas|"
        r"sold (?:as|through|via|on)|(?:annual|monthly|recurring|usage[- ]based|per[- ]seat)"
        r" (?:subscription|licen[cs]e|pricing|fees?)|pricing model|licen[cs]ed (?:as|on|per)|"
        r"managed service|marketplace|we (?:sell|charge|licen[cs]e))\b", re.I),
    "target_industries": re.compile(
        r"\b(?:industr(?:y|ies)|sectors?|verticals?|segments?|customers?|clients?|serv(?:e|es|ing)|"
        r"trusted by|used by|built for|designed for|purpose-built for|including|such as|across|"
        r"protect(?:s|ing)|secur(?:es|ing))\b", re.I),
    "target_customers": re.compile(
        r"\b(?:customers?|clients?|serv(?:e|es|ing)|trusted by|used by|built for|designed for|"
        r"purpose-built for|buyers?|teams?)\b", re.I),
    "industry": re.compile(
        r"\b(?:industr(?:y|ies)|sectors?|verticals?|market|company|provider|leader|vendor|"
        r"platform)\b", re.I),
    "business_category": re.compile(
        r"\b(?:is|are|as) (?:an?|the)\b[^.]{0,120}|\b(?:company|provider|vendor|leader|platform)\b",
        re.I),
}
_FIRST_PERSON = re.compile(r"\b(?:we|our|us)\b", re.I)
# A footnote, legal notice or cookie banner states nothing about what the company is.
_BOILERPLATE = re.compile(
    r"terms (?:and conditions )?apply|conditions apply|all rights reserved|disclaimer|"
    r"forward[- ]looking statements?|subject to (?:change|availability)|warranty|\u00a9|"
    r"we use cookies|cookie (?:policy|settings)", re.I)
_FOOTNOTE_MARKS = ("*", "\u2020", "\u2021", "\u00a7", "\u00b9", "\u00b2", "\u00b3")
_CORRUPT = "\ufffd"


def _unit_text(unit: Any) -> str:
    if isinstance(unit, str):
        return unit
    if isinstance(unit, dict):
        return " ".join(str(v) for v in unit.values() if v)
    return str(unit)


def _is_boilerplate(passage: str) -> bool:
    text = " ".join(passage.split())
    return text.startswith(_FOOTNOTE_MARKS) or bool(_BOILERPLATE.search(text))


def _sentence_with(value: str, passage: str) -> str:
    for sentence in cm._SENTENCE.split(passage):
        if sentence and cm._phrase(value, sentence):
            return sentence
    return ""


def _strict_gate(
    field: str, unit: Any, passage: str, page: Any, subject: cm.Subject, now: datetime,
) -> Optional[tuple[str, str]]:
    """None when the page's statement may stand; otherwise the verdict that keeps it a candidate."""
    value = _unit_text(unit)
    if _CORRUPT in value:
        return cm.INCONCLUSIVE, "the value contains corrupted characters, so it cannot be said to be stated"
    if _is_boilerplate(passage):
        return cm.INCONCLUSIVE, "the sentence is a footnote or legal notice, not a statement about the company"
    if field in _CATEGORICAL and isinstance(unit, str) and len(" ".join(unit.split())) < _SHORT:
        sentence = _sentence_with(" ".join(unit.split()), passage)
        if not sentence:
            return cm.INCONCLUSIVE, "no sentence on the page states this value"
        if not (subject.named_in(sentence) or (subject.controlled and _FIRST_PERSON.search(sentence))):
            return cm.INCONCLUSIVE, "the sentence does not tie the category to this company"
        if not _CATEGORY_CUES[field].search(sentence):
            return cm.INCONCLUSIVE, f"the sentence contains the word but does not state it as the company's {field}"
    window = _STATE_WINDOWS.get(field) or freshness.WINDOW_DAYS.get(field)
    document = getattr(page, "document", None)
    if window and document is not None:
        dates = freshness.page_dates(page.final_url, document.blocks, document.meta, document.structured,
                                     document.heading)
        currency = freshness.assess(
            field, value, now=now, url=page.final_url, dates=dates, passage=passage,
            company_controlled=subject.controlled, window_days=window)
        if currency.currency == freshness.HISTORICAL:
            when = currency.dated.isoformat() if currency.dated else "an earlier date"
            return cm.STATED_HISTORICAL, (
                f"stated only as of {when} ({currency.basis}); too old to describe the company today")
        if currency.currency == freshness.UNKNOWN:
            return cm.STATED_UNDATED, "the page states it but gives no date, and is not the company's own page"
    return None


def _unit_claim(field: str, unit: Any) -> Any:
    if field == "leadership" and isinstance(unit, dict):
        return {k: unit[k] for k in ("name", "title") if unit.get(k)}
    return {field: unit}


def _check_unit(field: str, unit: Any, page: Any, subject_for: Any, now: datetime) -> tuple[str, str, str]:
    """(result, reason, passage) for one value on the page that was read."""
    url = page.final_url
    if page.document is None:
        return cm.UNAVAILABLE, page.failure or "page could not be read", ""
    subject = subject_for(url)
    verdict = _verdict(field, unit, page.document, subject)
    if field in _DEDICATED or not (isinstance(unit, str) and len(" ".join(unit.split())) < _SHORT):
        item = {"field": field, "claim": _unit_claim(field, unit), "source_url": url}
        check = page_confirmation._check(field, item, page, "", subject_for, [], now)
        rows = check.get("values") or []
        if rows:
            result, reason = rows[0]["result"], rows[0].get("reason") or check.get("reason") or ""
        else:
            result, reason = check["result"], check.get("reason") or ""
    else:
        result, reason = verdict.result, verdict.reason
    if result == cm.CONFIRMED and field not in _DEDICATED:
        refused = _strict_gate(field, unit, verdict.passage, page, subject, now)
        if refused:
            return refused[0], refused[1], verdict.passage
    return result, reason, verdict.passage


def _narrow(field: str, unit: Any, passage: str) -> Any:
    """Keep only the parts of a structured claim that the page's own sentence states.

    A headquarters the model gave as city, state and country is confirmed by a
    sentence that names the city and state; the country it added is dropped
    rather than carried unverified.
    """
    if field != "headquarters" or not isinstance(unit, dict):
        return unit
    kept = {k: v for k, v in unit.items()
            if isinstance(v, str) and v.strip() and research._text_supports_value(v, passage)}
    return kept if kept.get("city") else unit


def _synthetic(
    field: str, kept: list[Any], urls: list[str], passages: list[str], was_list: bool,
) -> dict[str, Any]:
    """One field of a response, as a grounded response would have carried it."""
    excerpt = " ... ".join(dict.fromkeys(p for p in passages if p))
    if field == "leadership":
        return {field: [{**p, "source_url": url, "excerpt": passage}
                        for p, url, passage in zip(kept, urls, passages)]}
    key = "company_type" if field == "company_classification" else field
    value: Any = kept if was_list else kept[0]
    return {key: value, f"{key}_source_url": urls[0], f"{key}_excerpt": excerpt}


def _site_pages(documents: Any) -> list[Any]:
    return [page_confirmation.PageRead(final_url=d.url, status=200, document=d)
            for d in documents or [] if getattr(d, "url", None)]


# When nothing confirms a claim, the page that said the most about it explains why.
_MISS_RANK = {
    cm.CONTRADICTED: 6, cm.LOW_AUTHORITY: 5, cm.STATED_HISTORICAL: 5, cm.STATED_UNDATED: 5,
    cm.NOT_STATED: 4, cm.INCONCLUSIVE: 3, cm.IRRELEVANT: 2, cm.UNAVAILABLE: 1, cm.NOT_ATTEMPTED: 0,
}


def _confirm(
    field: str, units: list[Any], pages: list[Any], subject_for: Any, now: datetime,
) -> tuple[list[tuple[Any, str, str, Any]], tuple[str, str]]:
    """The units one of ``pages`` states, as (unit, passage, url, page), and the best miss.

    For a list the page that states the most items is used, so the stored
    claim has one source; ties go to the earlier page.
    """
    best: list[tuple[Any, str, str, Any]] = []
    miss = (cm.NOT_ATTEMPTED, "no page was read")
    for page in pages:
        hits: list[tuple[Any, str, str, Any]] = []
        for unit in units:
            result, reason, passage = _check_unit(field, unit, page, subject_for, now)
            if result == cm.CONFIRMED and passage:
                hits.append((_narrow(field, unit, passage), passage, page.final_url, page))
            elif _MISS_RANK.get(result, 0) > _MISS_RANK.get(miss[0], 0):
                miss = (result, reason)
        if len(hits) > len(best):
            best = hits
    if field in _CATEGORICAL and len(units) > 1 and best and len(best) * 2 < len(units):
        # A page that states fewer than half of a list of generic categories does not say
        # what the claim says; the one word it does contain is not a finding.
        return [], (cm.INCONCLUSIVE, f"the page states {len(best)} of {len(units)} proposed values")
    return best, miss


def _states_all(units: list[Any], hits: list[tuple[Any, str, str, Any]]) -> bool:
    """Every proposed item, and every part of a structured one, was stated."""
    if len(hits) < len(units):
        return False
    for unit, hit in zip(units, hits):
        if isinstance(unit, dict) and isinstance(hit[0], dict):
            if {k for k, v in unit.items() if v} - set(hit[0]):
                return False
    return True


async def recover_candidates(
    company: Any, *, run_id: Optional[str] = None, stage: str = "", reader: Any = None,
    documents: Any = None, max_pages: int = MAX_PAGES, time_budget: float = TIME_BUDGET_SECONDS,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Confirm candidates on the pages they cite, then on the company's own pages.

    ``documents`` are pages of the company's own site already read this run.
    A claim they state is stated by the company itself, which is the strongest
    source there is, so they are tried whether or not the cited page could be read.
    """
    pool = registry(company)
    pending = {
        field: cand for field, cand in pool.items()
        if cand.get("verification") is None and cand.get("shape_valid", True)
        and cand.get("reason_code") in RECOVERABLE_CODES and field not in _NOT_RECOVERED
    }
    report: dict[str, Any] = {"attempted": len(pending), "verified": 0, "fields": [], "pages": 0,
                              "own_site": 0}
    if not pending:
        return report
    now = now or datetime.now(timezone.utc)
    started = time.monotonic()
    own_reader = reader is None
    reader = reader or page_confirmation.PageReader()
    site = _site_pages(documents)
    try:
        urls: list[str] = []
        for cand in pending.values():
            for url in ([cand.get("source_url")] + [p.get("source_url") for p in cand.get("people") or []]):
                if isinstance(url, str) and url.startswith(("http://", "https://")) and url not in urls \
                        and url not in {sp.final_url for sp in site}:
                    urls.append(url)
        urls = urls[:max_pages]
        tasks = {url: reader.read(url) for url in urls}
        if tasks:
            await asyncio.wait(tasks.values(), timeout=max(0.0, time_budget - (time.monotonic() - started)))
        pages: dict[str, Any] = {sp.final_url: sp for sp in site}
        for url, task in tasks.items():
            if task.done() and not task.cancelled():
                pages[url] = task.result()
            else:
                task.cancel()
        report["pages"] = len([u for u in pages if u in tasks])

        subject_for = page_confirmation._subject_for(company, stored_aliases(company))
        confirmed: dict[str, list[tuple[Any, str, str, Any]]] = {}
        for field, cand in pending.items():
            units = _units(field, cand)
            if field in _PEOPLE:
                hits = []
                miss = (cm.NOT_ATTEMPTED, "no cited page")
                for unit in units:
                    cited = pages.get(unit.get("source_url")) if isinstance(unit, dict) else None
                    found, unit_miss = _confirm(field, [unit], [p for p in (*site, cited) if p],
                                                subject_for, now)
                    if found:
                        hits.extend(found[:1])
                    elif _MISS_RANK.get(unit_miss[0], 0) > _MISS_RANK.get(miss[0], 0):
                        miss = unit_miss
            else:
                cited = [pages[u] for u in dict.fromkeys(
                    [cand.get("source_url")] if cand.get("source_url") else []) if u in pages]
                hits, miss = _confirm(field, units, [*site, *cited], subject_for, now)
            # Checking first, a page must state the whole value: upgrading a part would
            # drop the rest, which the model-reported route would have kept.
            if hits and holding() and not _states_all(units, hits):
                hits, miss = [], (cm.NOT_STATED, f"the pages state only part of the value ({len(hits)} of {len(units)})")
            if hits:
                confirmed[field] = hits
            else:
                cand["verification"] = {"result": miss[0], "reason": miss[1], "checked_at": now.isoformat()}

        if confirmed:
            data: dict[str, Any] = {}
            supports: dict[str, list[str]] = {}
            for field, hits in confirmed.items():
                data.update(_synthetic(field, [h[0] for h in hits], [h[2] for h in hits],
                                       [h[1] for h in hits], isinstance(pending[field].get("value"), list)))
                for _unit, passage, url, _page in hits:
                    supports.setdefault(url, []).append(passage)
            research._apply_firmographics(
                company, data, source="gemini_grounded_search",
                allowed_source_urls=set(supports), searched_fields=set(confirmed),
                grounding_supports=supports, grounding_redirects={}, grounding_available=True,
                stage=stage,
            )
            by_url = {sp.final_url: sp for sp in site} | {u: p for u, p in pages.items()}
            for field, hits in confirmed.items():
                outcome = company.research_outcomes.get(field) or {}
                accepted = outcome.get("status") in (research_fields.ACCEPTED, "accepted_and_mapped")
                url = hits[0][2]
                if not accepted:
                    pool[field]["verification"] = {
                        "result": "rejected_by_acceptance_rules", "reason": outcome.get("reason"),
                        "checked_at": now.isoformat(), "confirmed_on": url}
                    continue
                own = bool(site) and any(hits[0][3] is sp for sp in site)
                report["verified"] += 1
                report["own_site"] += int(own)
                report["fields"].append(field)
                outcome["verification"] = PAGE_VERIFIED
                outcome["page_verified"] = {"url": url, "checked_at": now.isoformat(), "own_site": own,
                                            "values_confirmed": len(hits),
                                            "values_proposed": len(_units(field, pool[field]))}
                for item in company.research_evidence:
                    if not isinstance(item, dict) or item.get("field") != field:
                        continue
                    page = by_url.get((item.get("source_url") or "").rstrip("/")) or by_url.get(item.get("source_url"))
                    if page is None:
                        continue
                    item["verification_path"] = PAGE_VERIFIED
                    item["page_check"] = page_confirmation._check(field, item, page, "", subject_for, [], now)
        attach(company)
    finally:
        if own_reader:
            await reader.__aexit__(None, None, None)
    log_event("research_recovery", domain=company.domain, run_id=run_id, stage=stage,
              attempted=report["attempted"], verified=report["verified"], own_site=report["own_site"],
              fields=report["fields"], pages=report["pages"], seconds=round(time.monotonic() - started, 1))
    return report
