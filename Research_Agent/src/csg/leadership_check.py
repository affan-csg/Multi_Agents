"""The hybrid's second reading for leaders, bought once the tier is known (off by default).

With ``RESEARCH_SEARCH_PROVIDER=hybrid`` a company is read for its leaders twice: in the main answer,
then by up to three targeted searches and a second short request (``decision_makers``,
``search_provider.people_prompt``). The second reading costs as much for a company that ends in Tier D,
which nobody will write to, as for one that is selected. ``RESEARCH_LEADERSHIP_AFTER_TIER=true`` holds
it back until job discovery is done and the tier can be worked out, and then

* runs it, in full and under the same evidence rules, for every company that is not Tier D, and for a
  Tier D one that a second published headcount would lift, whose research has nothing verified, or whose
  job discovery ended in a technical error (``owed``);
* leaves it out for the others. What the main answer found stays; ``_v2.leadership_check`` says what was
  left out and why, and a later run that scores the company higher does it then.

``RESEARCH_SECOND_LEADER_SEARCH_AFTER_TIER=true`` (with the switch above) holds back one search more: Exa's second one
for people ("CFO COO president ..."), which returns further leaders and hardly anything else. It is then made first
thing in the second reading, so a company left out of that reading is not searched for them either. It is made at once,
as without the switch, when nothing found so far states how many people the company employs (size is scored), or when
there is no second reading to wait for.

Who leads a company is not a scoring input, so holding this back cannot change a score or a tier.
What the first reading returned waits in memory (it is a provider's content and is not stored). After a
restart the searches for people are made again, for the companies that need them.
"""

from __future__ import annotations

import dataclasses
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from . import claim_matching as cm
from . import decision_makers, recency, recovery, search_provider, titles
from .diagnostics import log_event
from .models import Company
from .usage_tracker import operation, spend_meter

SWITCH = "RESEARCH_LEADERSHIP_AFTER_TIER"
SECOND_SEARCH = "RESEARCH_SECOND_LEADER_SEARCH_AFTER_TIER"
KEY = "leadership_check"            # on the company's _v2 record
PENDING, DONE, SKIPPED, FAILED = "pending", "done", "skipped", "failed"
# About half a megabyte each. Past this many the second reading is done at once, as without the switch.
MAX_HELD = 100
_ACCEPTED = ("accepted_and_mapped", "accepted", "carried_forward")


@dataclass
class Reading:
    """What one stage's first reading was given, for the second one."""
    stage: str
    name: str
    asked: tuple[str, ...]
    found: search_provider.Found
    queries: list[str]
    made: list[str]
    data: dict[str, Any] = field(default_factory=dict)     # the main answer, for _prove
    waiting: list[str] = field(default_factory=list)       # searches not made yet (can_wait)


@dataclass
class Held:
    documents: Any = ()
    timeout_seconds: float = 300.0
    late_grace_seconds: Optional[float] = None
    readings: list[Reading] = field(default_factory=list)


_HELD: dict[tuple[str, str], Held] = {}
_SCORED_NEXT: "ContextVar[bool]" = ContextVar("leadership_scored_next", default=False)


def enabled() -> bool:
    return os.environ.get(SWITCH, "").strip().lower() in {"1", "true", "yes"}


@contextmanager
def scored_next() -> Iterator[None]:
    """Research inside this block is followed by scoring in the same process (``discover.run_discovery``).
    Anywhere else nobody would come back for the second reading, so it is never held back."""
    token = _SCORED_NEXT.set(True)
    try:
        yield
    finally:
        _SCORED_NEXT.reset(token)


def holding(ctx: Any) -> bool:
    """Whether the second reading of this company would be kept for later."""
    key = (str(ctx.run_id or ""), ctx.company.domain)
    return enabled() and _SCORED_NEXT.get() and (key in _HELD or len(_HELD) < MAX_HELD)


def search_later(ctx: Any) -> bool:
    """Whether the searches that only add leaders wait as well."""
    return os.environ.get(SECOND_SEARCH, "").strip().lower() in {"1", "true", "yes"} and holding(ctx)


def hold(ctx: Any, reading: Reading, state: dict[str, Any]) -> bool:
    """Keep a stage's results for later; False when the second reading is to be done now."""
    if not holding(ctx):
        return False
    key = (str(ctx.run_id or ""), ctx.company.domain)
    held = _HELD.setdefault(key, Held(ctx.documents, ctx.timeout_seconds, ctx.late_grace_seconds))
    held.readings = [r for r in held.readings if r.stage != reading.stage] + [reading]
    # When the company's own pages already settled its leaders, the reading is only asked who joined or left.
    state[KEY] = {"status": PENDING, **({} if "leadership" in reading.asked else {"changes_only": True}),
                  **({"searches_waiting": len(reading.waiting)} if reading.waiting else {})}
    return True


def answered(ctx: Any, stage: str, data: dict[str, Any]) -> None:
    """Keep the main answer beside the results held for it: the second reading's pages may prove more of it."""
    held = _HELD.get((str(ctx.run_id or ""), ctx.company.domain))
    for reading in held.readings if held else ():
        if reading.stage == stage:
            reading.data = data


def forget(run_id: Optional[str]) -> None:
    for key in [k for k in _HELD if k[0] == str(run_id or "")]:
        _HELD.pop(key, None)


def record(company: Company) -> dict[str, Any]:
    kept = ((company.research_outcomes or {}).get("_v2") or {}).get(KEY)
    return kept if isinstance(kept, dict) else {}


def owed(tier: str, *, better_tier: bool = False, unverified: bool = False, job_outcome: Optional[str] = None,
         signal: str = "") -> tuple[bool, str]:
    """(whether the second reading is to be bought, why or why not) for a company of this tier."""
    if tier != "D":
        return True, f"tier_{tier.lower()}"
    if better_tier:
        return True, "tier_d_headcount_disputed"
    if unverified:
        return True, "tier_d_research_incomplete"
    if job_outcome == "failed_technical_error":
        return True, "tier_d_job_discovery_failed"
    return False, "tier_d_openings_unconfirmed" if signal == "unknown" else "tier_d"


async def settle(company: Company, run_id: Optional[str], wanted: bool, why: str) -> Optional[str]:
    """Do, or leave out, the reading this company is still owed. Returns done, skipped or failed; None when
    nothing was held back. Never raises: without it the company keeps the leaders it has."""
    held = _HELD.pop((str(run_id or ""), company.domain), None)
    if record(company).get("status") not in (PENDING, SKIPPED, FAILED):
        return None
    if wanted and search_provider.choice()[0] != search_provider.HYBRID:
        return None         # still owed; Google never makes this reading
    changes_only, waiting = bool(record(company).get("changes_only")), record(company).get("searches_waiting")
    details: dict[str, Any] = {"changes_only": True} if changes_only else {}
    if not wanted:
        status = SKIPPED
        if waiting:
            details["searches_not_made"] = waiting
    else:
        before = {titles.person_key(n) for n, _t, _u in decision_makers.held(company)}
        try:
            status = await _read(company, run_id, held, details)
        except Exception as exc:
            status, details["problem"] = FAILED, type(exc).__name__
            print(f"  [WARN] second reading for leaders of {company.domain} stopped: {type(exc).__name__}: {exc}")
        finally:
            recovery.hold_model_reported(False)
        details["added"] = len({titles.person_key(n) for n, _t, _u in decision_makers.held(company)} - before)
    company.research_outcomes["_v2"][KEY] = {
        "status": status, "why": why, "at": datetime.now(timezone.utc).isoformat(), **details}
    log_event("research_leadership_check", domain=company.domain, run_id=run_id, status=status, why=why, **details)
    return status


async def _again(company: Company, run_id: Optional[str], reader: Any, spent: search_provider.Found) -> list[Reading]:
    """After a restart: the searches for people, made again."""
    name = company.name or company.domain
    texts = [q for q in search_provider.queries_for(company, name, search_provider.HYBRID, "search", ("leadership",))
             if getattr(q, "people", False)]
    if not texts:
        return []
    found = await search_provider.find(company, search_provider.HYBRID, texts, run_id=run_id)
    spent.count(found)
    spent.targeted = 0
    if not found.answered:
        return []
    await search_provider.open_pages(company, found, reader)
    asked = () if record(company).get("changes_only") else ("leadership",)
    return [Reading("search", name, asked, found, list(texts), list(texts))]


async def _read(company: Company, run_id: Optional[str], held: Optional[Held], details: dict[str, Any]) -> str:
    from .discovery import pipeline_v2, research

    state, cap = company.research_outcomes["_v2"], pipeline_v2.limits()
    pool = research.GeminiKeyPool.from_env()
    if not pool:
        return FAILED
    spent = search_provider.Found(search_provider.HYBRID)
    kept = held or Held()
    search_provider.start_company()
    recovery.hold_model_reported(True)
    status, opened = DONE, 0
    with spend_meter() as spend:
        async with search_provider.Reader() as reader:
            readings = kept.readings
            if not readings:
                details["searched_again"] = True
                readings = await _again(company, run_id, reader, spent)
                status = DONE if readings else FAILED
            for reading in readings:
                if (int(state.get("requests") or 0) >= cap["requests"]
                        or float(state.get("spent_usd") or 0) + spend.usd >= cap["usd"]):
                    details["problem"], status = "company_limit", FAILED
                    break
                if reading.waiting:
                    later = await search_provider.find(
                        company, search_provider.HYBRID, reading.waiting, run_id=run_id)
                    spent.count(later)
                    spent.targeted -= len(later.queries)
                    details["searches_made"] = len(later.queries)
                    reading.found.results = search_provider.merged(reading.found.results, later.results)
                everything = list(reading.found.results)
                reader.offer(reading.found)
                needed = decision_makers.needs(
                    [*decision_makers.held(company), *_waiting(company)], search_provider.published(everything))
                first: list[Any] = []
                more = search_provider.targeted(company, reading.name, needed, done=reading.made)
                if more:
                    extra = await search_provider.find(company, search_provider.HYBRID, more, run_id=run_id)
                    opened += await search_provider.open_pages(company, extra, reader, limit=4)
                    spent.count(extra)
                    first = search_provider.join(everything, extra.results)
                source = dataclasses.replace(reading.found, results=everything)
                prompt, given = search_provider.people_prompt(
                    company, reading.name, reading.asked, source, reading.queries, needed, first)
                if prompt is None:
                    continue
                state["requests"] = int(state.get("requests") or 0) + 1
                reply = await _ask(company, reading, prompt, given, pool, run_id, kept)
                if reply["failed"]:
                    if (reply.get("result") or {}).get("reason") == "timeout":
                        state["unpriced_requests"] = int(state.get("unpriced_requests") or 0) + 1
                    details["problem"], status = str((reply.get("result") or {}).get("reason")), FAILED
                    continue
                source = dataclasses.replace(source, queries=[], results=[
                    *everything, *(r for r in given if not any(r is x for x in everything))])
                _apply(company, reply, source, run_id, listed="leadership" in reading.asked)
                if proved := _prove(company, reading, source):
                    details["proved"] = [*details.get("proved", []), *proved]
                spent.dropped_values += source.dropped_values
                spent.left_out += source.left_out
                before = list(company.research_evidence)
                await recovery.recover_candidates(
                    company, run_id=run_id, stage=reading.stage, documents=kept.documents, reader=reader)
                search_provider.label(company, source, before, reader.copies)
        await _finish(company, run_id, kept.documents)
        if "search_provider" in state:
            search_provider.note(state, KEY, spent, opened)
        state.update(spent_usd=round(float(state.get("spent_usd") or 0) + spend.usd, 6),
                     search_queries=int(state.get("search_queries") or 0) + spend.queries)
        details["usd"] = round(spend.usd, 6)        # the meter counts the searches too
    return status


async def _ask(company: Company, reading: Reading, prompt: str, given: list[search_provider.Result], pool: Any,
               run_id: Optional[str], kept: Held) -> dict[str, Any]:
    """The same request, under the same name in the usage log, as when it is made during research."""
    from .discovery import research

    token = research._call_policy.set({
        "search": False, "reask": False, "thinking": "low", "json": True,
        "max_output_tokens": search_provider.PEOPLE_OUTPUT_TOKENS,
        "sources": search_provider.numbered(given)})
    try:
        with operation(separate=True):
            return await research._fetch_stage(
                company, f"{reading.stage}_people", ("leadership",), prompt, pool=pool, run_id=run_id,
                timeout_seconds=kept.timeout_seconds, late_grace_seconds=kept.late_grace_seconds)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        return {"failed": True, "result": {"reason": type(exc).__name__}}
    finally:
        research._call_policy.reset(token)


def _waiting(company: Company) -> list[tuple[str, str, str]]:
    """People named with an office who are held until something confirms them: not to be searched for as missing."""
    outcome = company.research_outcomes.get("leadership")
    items = (outcome.get("unconfirmed_people") or []) if isinstance(outcome, dict) else []
    return [(str(c.get("name")), str(c.get("title") or ""), str(i.get("source_url") or ""))
            for i in items if isinstance(i, dict) for c in (recency._claim_of(i),) if c.get("name")]


def _confirmed_by(company: Company, found: search_provider.Found, name: str, title: str) -> Optional[dict[str, Any]]:
    """The person as a returned result states them in that office at this company, or None."""
    subject = search_provider.subject_for(company)
    for result in found.results:
        verdict = cm.match_person(search_provider.document(result), subject(result.url), name, title)
        if verdict.result == cm.CONFIRMED:
            return {"name": name, "title": title, "source_url": result.url, "excerpt": verdict.excerpt}
    return None


def _apply(company: Company, reply: dict[str, Any], found: search_provider.Found, run_id: Optional[str],
           listed: bool = True) -> None:
    """Judge the people by the rules every leader passes, and add them to those already held. Without
    ``listed`` nobody is added: leaders were not asked for, and only who joined or left counts."""
    from .discovery import research

    said = search_provider.only_cited(reply.get("data"), found, company)
    held = decision_makers.held(company)
    waiting = [w for w in _waiting(company) if not any(titles.same_person(w[0], w[1], n, t) for n, t, _u in held)]
    known = [*held, *_waiting(company)]
    new = [p for p in (said.get("leadership") or [] if listed else []) if isinstance(p, dict) and p.get("name") and p.get("title")
           and not any(titles.same_person(p["name"], p["title"], n, t) for n, t, _u in known)]
    # Somebody the main answer named without proof is judged again when one of the results now states it.
    new += [p for p in (_confirmed_by(company, found, n, t) for n, t, _u in waiting if listed) if p]
    # Someone a search result calls the former holder of an office goes when another holder is confirmed,
    # whichever of the two readings named them. People the company's own pages name are judged by recency.
    searched = [i for i in recency.leaders(company) if i.get("search_provider")
                and i.get("verification_method") != recency._SITE]
    claims = [recency._claim_of(i) for i in searched]
    both = {"leadership": [*new, *({"name": c.get("name"), "title": c.get("title"), "held": n}
                                   for n, c in enumerate(claims))],
            **({"recent_changes": said["recent_changes"]} if said.get("recent_changes") else {})}
    both = search_provider.leave_out_former(company, both, found)
    left = {p["held"] for p in both["leadership"] if "held" in p}
    for n, item in enumerate(searched):
        if n not in left:
            recency._retire(company, item, "a search result calls them the former holder of the office")
    data = {"leadership": [p for p in both["leadership"] if "held" not in p]}
    search_provider.note_headcounts(company, found)
    support = search_provider.grounding(company, {**data, "recent_changes": both.get("recent_changes") or []}, found)

    outcomes = company.research_outcomes
    evidence = list(company.research_evidence)
    if data["leadership"]:
        before = {k: outcomes.get(k) for k in ("leadership", "_grounding", "_missing_response_fields")}
        research._apply_stage(company, KEY, ("leadership",), {**reply, "data": data, "trace": None, **support},
                              run_id=run_id)
        for key in ("_grounding", "_missing_response_fields"):      # these describe the main answer
            outcomes.pop(key, None) if before[key] is None else outcomes.__setitem__(key, before[key])
        _join_outcome(company, before["leadership"])
    if both.get("recent_changes"):
        recency.apply_changes(company, both["recent_changes"], supports=support["grounding_supports"],
                              redirects=support["grounding_redirects"])
    search_provider.label(company, found, evidence)


def _prove(company: Company, reading: Reading, found: search_provider.Found) -> list[str]:
    """Judge the main answer's other facts again now that the pages opened for people are here.

    Made during research, this reading's pages count as sources for the whole answer. Made later, a fact only
    they prove would stay on the model's word. Only such a fact is judged again, by the same rules, and only
    its proof can change: one that would come out different is left as it is."""
    from . import evidence_strength
    from .discovery import research

    open_ = [f for f in reading.asked if f not in ("leadership", "recent_changes")
             and isinstance(company.research_outcomes.get(f), dict)
             and company.research_outcomes[f].get("status") in _ACCEPTED
             and company.research_outcomes[f].get("verification") == recovery.MODEL_REPORTED]
    if not open_ or not reading.data:
        return []
    support = search_provider.grounding(company, reading.data, found)
    if not support["grounding_available"]:
        return []

    def judge(target: Company, name: str) -> None:
        # A value already accepted is never replaced, so the unproved one makes room first.
        target.research_outcomes.pop(name, None)
        attribute = research._PROVENANCE_OUTCOME_FIELDS.get(name)
        if attribute and getattr(getattr(target, attribute, None), "source", None) == recovery.MODEL_REPORTED:
            setattr(target, attribute, None)
        target.research_evidence = [
            i for i in target.research_evidence
            if not (isinstance(i, dict) and i.get("field") == name and i.get("model_reported"))]
        research._apply_firmographics(
            target, reading.data, source="gemini_grounded_search", allowed_source_urls=support["grounding_urls"],
            strict_response=True, grounding_supports=support["grounding_supports"],
            grounding_redirects=support["grounding_redirects"], grounding_available=True,
            searched_fields={name}, stage=reading.stage)

    def said(target: Company, name: str) -> list[str]:
        record = {"research_evidence": target.research_evidence, "research_outcomes": target.research_outcomes}
        outcome = target.research_outcomes.get(name) or {}
        values = evidence_strength._field_values(
            outcome, evidence_strength._field_evidence(record, name, outcome), name)
        return sorted({str(v).strip().lower() for v in values})

    evidence, proved = list(company.research_evidence), []
    for name in open_:
        trial = company.model_copy(deep=True)
        judge(trial, name)
        outcome = trial.research_outcomes.get(name) or {}
        if (outcome.get("status") in _ACCEPTED and outcome.get("verification") != recovery.MODEL_REPORTED
                and said(trial, name) == said(company, name)):
            judge(company, name)
            proved.append(name)
    search_provider.label(company, found, evidence)
    return proved


def _join_outcome(company: Company, before: Any) -> None:
    """The field's record after more people were judged: what it said before stays, with what is new added."""
    after = company.research_outcomes.get("leadership")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return
    joined = {**after}
    if before.get("status") in _ACCEPTED or after.get("status") not in _ACCEPTED:
        joined = {**after, **before}
        if after.get("candidate") and not before.get("candidate") and before.get("status") in _ACCEPTED:
            joined.pop("candidate", None)
    waiting = [*(before.get("unconfirmed_people") or []), *(after.get("unconfirmed_people") or [])]
    shown = [recency._claim_of(i) for i in recency.leaders(company)]
    waiting = [i for i in waiting if not any(titles.same_person(c.get("name"), c.get("title"), w.get("name"), w.get("title"))
                                             for w in (recency._claim_of(i),) for c in shown)]
    unique: list[dict[str, Any]] = []
    for item in waiting:
        c = recency._claim_of(item)
        if not any(titles.same_person(c.get("name"), c.get("title"), u.get("name"), u.get("title"))
                   for u in map(recency._claim_of, unique)):
            unique.append(item)
    joined.pop("unconfirmed_people", None)
    if unique:
        joined["unconfirmed_people"] = unique
    if before.get("superseded_people"):
        joined["superseded_people"] = before["superseded_people"]
    keys = [i["evidence_key"] for i in recency.leaders(company) if i.get("evidence_key")]
    if keys:
        joined["evidence_keys"] = keys
    company.research_outcomes["leadership"] = joined


async def _finish(company: Company, run_id: Optional[str], documents: Any) -> None:
    """What research does last, for the people just added."""
    from . import reconciliation, source_links
    from .discovery import research

    recovery.release_model_reported(company)
    recovery.hold_model_reported(False)
    search_provider.label_released(company)
    recovery.release(company)
    for step in (lambda: recovery.confirm_held_people(company, run_id=run_id, documents=documents),
                 lambda: source_links.check(company)):
        try:
            await step()
        except Exception as exc:        # a page that cannot be read never costs the leaders found
            print(f"  [WARN] checking leaders of {company.domain} stopped: {type(exc).__name__}: {exc}")
    reconciliation.reconcile_company(company)
    recency.reconcile(company)
    old = company.research_outcomes.get("_summary")
    if isinstance(old, dict):
        company.research_outcomes["_summary"] = {
            **{k: old[k] for k in ("research_stages", "stage_failures", "resumed_stages", "reconciliation",
                                   "conflict_fields") if k in old},
            **research._apply_grounding_demotion(company, research.enrichment_completeness(company))}
