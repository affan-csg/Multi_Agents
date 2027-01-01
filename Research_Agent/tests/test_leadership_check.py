"""The hybrid's second reading for leaders held back until the tier is known (RESEARCH_LEADERSHIP_AFTER_TIER).
No network, no model."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from csg import leadership_check as lc, pipeline, recency, recovery, search_provider as sp
from csg.config import load_config
from csg.models import Company

import test_search_hybrid as hybrid
from test_ats_failure_classification import Conn, Web
from test_search_hybrid import BOTH_LINE, TEAM, environment, leaders, person, two_readings  # noqa: F401
from test_search_provider import exa

MAIN = {"leadership": [person("Dana Fox", "Chief Financial Officer")]}
MORE = {"leadership": [person("Lee Park", "Chief Technology Officer"), person("Dana Fox", "CFO")]}


@pytest.fixture(autouse=True)
def nothing_left_over():
    lc._HELD.clear()
    yield
    lc._HELD.clear()


def held_back(monkeypatch, main=MAIN, people=MORE, **more):
    monkeypatch.setenv(lc.SWITCH, "true")
    with lc.scored_next():
        return two_readings(monkeypatch, main, people, **more)


def settle(company, wanted=True, why="tier_b"):
    status = asyncio.run(lc.settle(company, None, wanted, why))
    assert not recovery.holding()
    return status


def stages(asked):
    return [s for s, _p in asked if s.endswith("_people")]


def shown(company):
    """Each leader with what the record says about them, in a comparable form."""
    keep = ("claim", "source_url", "excerpt", "confidence", "source_tier", "verification_method", "model_reported",
            "search_provider", "source_text")
    return sorted(json.dumps({k: i.get(k) for k in keep}, sort_keys=True) for i in recency.leaders(company))


def test_off_by_default_the_second_reading_is_made_during_research(monkeypatch):
    with lc.scored_next():
        company, _calls, asked = two_readings(monkeypatch, MAIN, MORE)
    assert stages(asked) == ["search_people"] and leaders(company) == {"Dana Fox", "Lee Park"}
    assert not lc.record(company) and not lc._HELD
    assert settle(company) is None and stages(asked) == ["search_people"]


def test_research_nobody_scores_afterwards_is_never_held_back(monkeypatch):
    monkeypatch.setenv(lc.SWITCH, "true")
    company, _calls, asked = two_readings(monkeypatch, MAIN, MORE)
    assert stages(asked) == ["search_people"] and not lc.record(company)


def test_done_later_it_gives_the_same_leaders_on_the_same_evidence(monkeypatch):
    now, _calls, _asked = two_readings(monkeypatch, MAIN, MORE)
    with monkeypatch.context() as again:
        later, _calls, asked = held_back(again)
        assert leaders(later) == {"Dana Fox"} and stages(asked) == []
        assert lc.record(later) == {"status": "pending"}
        requests = later.research_outcomes["_v2"]["requests"]
        assert settle(later) == "done"
    assert shown(later) == shown(now) and stages(asked) == ["search_people"]
    outcome, expected = later.research_outcomes["leadership"], now.research_outcomes["leadership"]
    assert outcome["status"] == expected["status"] and len(outcome["evidence_keys"]) == len(expected["evidence_keys"])
    assert later.research_outcomes["_summary"]["counts"] == now.research_outcomes["_summary"]["counts"]
    record = lc.record(later)
    assert record["status"] == "done" and record["why"] == "tier_b" and record["added"] == 1
    assert later.research_outcomes["_v2"]["requests"] == requests + 1 == now.research_outcomes["_v2"]["requests"]
    assert later.research_outcomes["_v2"]["spent_usd"] == pytest.approx(now.research_outcomes["_v2"]["spent_usd"])
    assert not lc._HELD and settle(later) is None       # once


def test_for_tier_d_nothing_more_is_asked_and_what_was_found_stays(monkeypatch):
    company, _calls, asked = held_back(monkeypatch)
    before = shown(company)
    sent = len(asked)
    assert settle(company, wanted=False, why="tier_d") == "skipped"
    assert len(asked) == sent and shown(company) == before and not lc._HELD
    assert {k: lc.record(company)[k] for k in ("status", "why")} == {"status": "skipped", "why": "tier_d"}


def test_a_later_run_that_scores_it_higher_makes_the_reading_whatever_the_switch_says(monkeypatch):
    company, _calls, asked = held_back(monkeypatch)
    settle(company, wanted=False, why="tier_d")
    monkeypatch.delenv(lc.SWITCH)
    assert settle(company) == "done"
    assert leaders(company) == {"Dana Fox", "Lee Park"} and lc.record(company)["searched_again"]
    assert stages(asked) == ["search_people"]


def test_after_a_restart_the_people_are_searched_for_again(monkeypatch):
    company, _calls, asked = held_back(monkeypatch)
    lc._HELD.clear()
    company = Company.model_validate(json.loads(company.model_dump_json()))
    assert settle(company) == "done" and leaders(company) == {"Dana Fox", "Lee Park"}
    assert lc.record(company)["usd"] > 0


def test_the_cost_of_the_reading_counts_each_search_once(monkeypatch):
    company, _calls, _asked = held_back(monkeypatch)
    lc._HELD.clear()        # the searches are made again, so the reading has some of its own
    before = company.research_outcomes["_v2"]["spent_usd"]
    assert settle(company) == "done"
    state = company.research_outcomes["_v2"]
    assert lc.record(company)["usd"] == pytest.approx(state["spent_usd"] - before)


@pytest.mark.parametrize("extra", [
    person("Lee Park", "Chief Technology Officer", url="https://made-up.example.org/team"),
    person("Lee Park", "Chief Revenue Officer"), person("Max Roe", "President")])
def test_the_later_reading_accepts_nobody_the_earlier_one_would_not(monkeypatch, extra):
    now, _c, _a = two_readings(monkeypatch, MAIN, {"leadership": [extra]})
    with monkeypatch.context() as again:
        later, _c, _a = held_back(again, people={"leadership": [extra]})
        settle(later)
    assert shown(later) == shown(now)
    waiting = lambda c: sorted(recency._claim_of(i)["name"]
                               for i in c.research_outcomes["leadership"].get("unconfirmed_people") or [])
    assert waiting(later) == waiting(now)


@pytest.mark.parametrize("line, accepted", [
    ("Max Roe is Chief Product Officer of Northwind.", True),
    ("Max Roe spoke at the Northwind summer party.", False),
    ("Max Roe is Chief Product Officer of Contoso.", False)])
def test_somebody_named_without_proof_is_accepted_once_a_result_states_it(monkeypatch, line, accepted):
    """The main answer named them; only a page opened for the second reading can confirm it."""
    main = {"leadership": [*MAIN["leadership"], person("Max Roe", "Chief Product Officer")]}
    company, _c, _a = held_back(monkeypatch, main=main)
    waiting = lambda: [recency._claim_of(i)["name"]
                       for i in company.research_outcomes["leadership"].get("unconfirmed_people") or []]
    assert leaders(company) == {"Dana Fox"} and waiting() == ["Max Roe"]
    reading = next(iter(lc._HELD.values())).readings[0]
    first = reading.found.results[0]
    reading.found.results.append(dataclasses.replace(
        first, url="https://www.northwind.com/people", title="Northwind people", text=line))
    settle(company)
    assert ("Max Roe" in leaders(company)) is accepted
    assert waiting() == ([] if accepted else ["Max Roe"])


PRODUCT = {"products": ["Tracker"], "products_source_url": TEAM, "products_excerpt": "Northwind offers Tracker"}


@pytest.mark.parametrize("line, proved", [
    ("Northwind offers Tracker to carriers.", True),
    ("Northwind moved to a new office.", False),
    ("Contoso offers Tracker to carriers.", None)])       # whatever the ordinary rules say of it
def test_a_page_opened_for_people_proves_the_main_answers_other_facts_too(monkeypatch, line, proved):
    """Made during research the page counts for the whole answer, so it does when it is read later."""
    main, title, text = {**MAIN, **PRODUCT}, "Northwind team", f"{BOTH_LINE} {line}"
    with monkeypatch.context() as at_once:
        now, _calls, _asked = two_readings(at_once, main, MORE, body=exa((TEAM, title, text)))
    expected = now.research_outcomes["products"].get("verification") != recovery.MODEL_REPORTED
    assert proved is None or expected is proved

    company, _calls, _asked = held_back(monkeypatch, main=main)
    before = company.research_outcomes["products"]
    assert before["status"] in lc._ACCEPTED and before["verification"] == recovery.MODEL_REPORTED
    (reading,) = next(iter(lc._HELD.values())).readings
    page = sp.Result(url=TEAM, title=title, text=text, kind=sp.PAGE_TEXT, provider="exa")
    assert lc._prove(company, reading, sp.Found("hybrid", [], results=[page])) == (["products"] if expected else [])
    (item,) = [i for i in company.research_evidence if i.get("field") == "products"]
    after = company.research_outcomes["products"]
    assert bool(item.get("model_reported")) is not expected and after["value"] == before["value"] == ["Tracker"]
    assert (after.get("verification") != recovery.MODEL_REPORTED) is expected
    assert expected or after == before


def test_a_fact_that_would_come_out_different_is_left_as_it_is(monkeypatch):
    company, _calls, _asked = held_back(monkeypatch, main={**MAIN, **PRODUCT})
    (reading,) = next(iter(lc._HELD.values())).readings
    reading.data = {**reading.data, "products": ["Tracker", "Planner"]}
    before = company.model_dump_json()
    page = sp.Result(url=TEAM, title="Northwind", text="Northwind offers its products Tracker and Planner.",
                     kind=sp.PAGE_TEXT, provider="exa")
    assert lc._prove(company, reading, sp.Found("hybrid", [], results=[page])) == []
    assert company.model_dump_json() == before


def test_nobody_is_added_when_leaders_were_not_asked_for(monkeypatch):
    """The company's own site settled its leaders, so the reading only counts for who joined or left."""
    company, _c, _a = held_back(monkeypatch)
    held = next(iter(lc._HELD.values()))
    held.readings[0].asked = tuple(f for f in held.readings[0].asked if f != "leadership")
    before = shown(company)
    assert settle(company) == "done" and shown(company) == before


def test_that_is_remembered_across_a_restart(monkeypatch):
    company, _c, _a = held_back(monkeypatch)
    lc._HELD.clear()
    company.research_outcomes["_v2"][lc.KEY]["changes_only"] = True
    before = shown(company)
    settle(company)
    assert shown(company) == before and lc.record(company)["changes_only"] is True


def test_one_person_with_and_without_an_honorific_is_shown_once(monkeypatch):
    main = {"leadership": [person("Dr. Dana Fox", "Chief Financial Officer")]}
    company, _c, _a = held_back(monkeypatch, main=main, people={"leadership": []})
    assert len(leaders(company)) == 1
    outcome = company.research_outcomes["leadership"]
    outcome["unconfirmed_people"] = [{"field": "leadership", "claim": {"name": "Dana Fox", "title": "Chief Financial Officer"},
                                      "source_url": TEAM, "excerpt": "Dana Fox"}]
    settle(company)
    assert len(leaders(company)) == 1


def test_a_former_holder_the_main_answer_gave_is_still_left_out(monkeypatch):
    line = "Max Roe, former Chief Technology Officer of Northwind, retired. Lee Park is Chief Technology Officer of Northwind."
    body = exa((TEAM, "Northwind leadership", line))
    main = {"leadership": [person("Max Roe", "Chief Technology Officer", excerpt=line)]}
    new = {"leadership": [person("Lee Park", "Chief Technology Officer", excerpt=line)]}
    now, _c, _a = two_readings(monkeypatch, main, new, body=body)
    with monkeypatch.context() as again:
        later, _c, _a = held_back(again, main=main, people=new, body=body)
        settle(later)
    assert leaders(later) == leaders(now) == {"Lee Park"}


def test_a_failed_reading_costs_nothing_that_was_there_and_stays_owed(monkeypatch):
    company, _calls, _asked = held_back(monkeypatch, fail_people=True)
    before = shown(company)
    assert settle(company) == "failed" and shown(company) == before
    assert lc.record(company)["problem"] == "timeout"

    async def broken(*_a, **_k):
        raise RuntimeError("no")

    monkeypatch.setattr(lc, "_read", broken)
    assert settle(company) == "failed" and shown(company) == before


def test_without_the_hybrid_the_reading_stays_owed(monkeypatch):
    company, _calls, asked = held_back(monkeypatch)
    monkeypatch.delenv(sp.SWITCH)
    assert settle(company) is None and lc.record(company)["status"] == "pending" and stages(asked) == []


def test_the_company_limits_still_hold(monkeypatch):
    company, _calls, asked = held_back(monkeypatch)
    monkeypatch.setenv("RESEARCH_V2_MAX_REQUESTS", str(company.research_outcomes["_v2"]["requests"]))
    assert settle(company) == "failed" and lc.record(company)["problem"] == "company_limit" and stages(asked) == []


def test_when_too_many_wait_the_reading_is_made_at_once(monkeypatch):
    monkeypatch.setattr(lc, "MAX_HELD", 0)
    company, _calls, asked = held_back(monkeypatch)
    assert stages(asked) == ["search_people"] and not lc.record(company)


def test_the_second_round_of_searches_does_not_look_for_leaders_that_have_their_own_coming(monkeypatch):
    company, _calls, asked = held_back(monkeypatch, main={})
    recover = [p for s, p in asked if s == "recover"]
    assert recover and '"leadership":' not in recover[0]
    settle(company)
    assert leaders(company) == {"Dana Fox", "Lee Park"}


@pytest.mark.parametrize("tier, more, expected", [
    ("A", {}, (True, "tier_a")), ("C", {}, (True, "tier_c")), ("D", {}, (False, "tier_d")),
    ("D", {"signal": "unknown"}, (False, "tier_d_openings_unconfirmed")),
    ("D", {"better_tier": True}, (True, "tier_d_headcount_disputed")),
    ("D", {"unverified": True}, (True, "tier_d_research_incomplete")),
    ("D", {"job_outcome": "failed_technical_error"}, (True, "tier_d_job_discovery_failed"))])
def test_only_a_settled_tier_d_is_left_out(tier, more, expected):
    assert lc.owed(tier, **more) == expected


# --- in the scoring step -------------------------------------------------------------------------

def scored(monkeypatch, tier, company, **more):
    """Score one company whose tier is ``tier``; what the check was told, and the run's counters."""
    real, told = pipeline.evaluate, []

    def evaluate(*args):
        return real(*args).model_copy(update={"tier": tier})

    async def settled(_company, _run, wanted, why):
        told.append((wanted, why))
        return "done" if wanted else "skipped"

    monkeypatch.setattr(pipeline, "evaluate", evaluate)
    monkeypatch.setattr(pipeline.leadership_check, "settle", settled)
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kw: Web(pages={}, posts={}))
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    stats = asyncio.run(pipeline.run(cfg, [company], Conn(), "disc-leaders-0001", **more))
    return told, stats


def waiting_company():
    return Company(domain="acme.com", name="Acme", research_outcomes={"_v2": {lc.KEY: {"status": "pending"}}})


@pytest.mark.parametrize("tier, wanted", [("B", True), ("C", True), ("D", False)])
def test_scoring_decides_by_the_tier_and_counts_it(monkeypatch, tier, wanted):
    told, stats = scored(monkeypatch, tier, waiting_company(), leaders=True)
    assert [w for w, _why in told] == [wanted]
    status = "done" if wanted else "skipped"
    assert stats.leadership_checks == {status: 1} and stats.company_outcomes[0]["leadership_check"] == status


def test_a_caller_that_may_not_spend_or_a_company_owed_nothing_is_left_alone(monkeypatch):
    told, stats = scored(monkeypatch, "B", waiting_company())
    assert told == [] and stats.leadership_checks == {}
    told, stats = scored(monkeypatch, "B", Company(domain="acme.com", name="Acme"), leaders=True)
    assert told == [] and "leadership_check" not in stats.company_outcomes[0]


# --- Exa's second search for people waits as well (RESEARCH_SECOND_LEADER_SEARCH_AFTER_TIER) ------------------

MANAGERS = "https://www.northwind.com/managers"
LEE = person("Lee Park", "Chief Technology Officer", url=MANAGERS, excerpt="Lee Park is Chief Technology Officer of Northwind.")
STAFF = "Northwind has 250 employees."


def searched(monkeypatch, *, both=True, held=True, size=STAFF, main=MAIN, people=None):
    """One company whose second leader search alone returns Lee Park; also gives every Exa search sent."""
    sent = []

    class Exa(hybrid.Both):
        def answer(self, request):
            reply = super().answer(request)
            name, query = self.sent[-1]
            if name != "exa":
                return reply
            sent.append(query)
            row = (MANAGERS, "Northwind managers", LEE["excerpt"]) if "COO president" in query else (
                TEAM, "Northwind leadership", f"Dana Fox is Chief Financial Officer of Northwind. {size}")
            return hybrid.httpx.Response(200, json=exa(row))

    monkeypatch.setattr(hybrid, "Both", Exa)
    if both:
        monkeypatch.setenv(lc.SECOND_SEARCH, "true")
    research = held_back if held else two_readings
    company, _calls, asked = research(monkeypatch, main=main, people=people or {"leadership": [LEE]})
    return company, sent, asked


def second(sent):
    return [q for q in sent if "COO president" in q]


def test_the_second_leader_search_is_made_during_research_by_default(monkeypatch):
    company, sent, _asked = searched(monkeypatch, both=False)
    assert len(second(sent)) == 1 and "searches_waiting" not in lc.record(company)


def test_its_switch_does_nothing_without_the_first_one(monkeypatch):
    company, sent, asked = searched(monkeypatch, held=False)
    assert len(second(sent)) == 1 and stages(asked) == ["search_people"] and not lc.record(company)
    assert leaders(company) == {"Dana Fox", "Lee Park"}


def test_it_waits_for_the_tier_and_then_gives_the_same_leaders(monkeypatch):
    with monkeypatch.context() as first:
        now, before, _asked = searched(first, both=False)
        settle(now)
    company, sent, asked = searched(monkeypatch)
    assert second(sent) == [] and lc.record(company) == {"status": "pending", "searches_waiting": 1}
    spent = company.research_outcomes["_v2"]["spent_usd"]
    assert settle(company) == "done" and len(second(sent)) == 1
    assert shown(company) == shown(now) and leaders(company) == {"Dana Fox", "Lee Park"}
    assert sorted(sent) == sorted(before)           # every search once, whenever it was made
    record, state, same = lc.record(company), company.research_outcomes["_v2"], now.research_outcomes["_v2"]
    assert record["searches_made"] == 1 and "searches_waiting" not in record
    assert state["spent_usd"] == pytest.approx(same["spent_usd"]) == pytest.approx(spent + record["usd"])
    assert state["requests"] == same["requests"] and state["search_queries"] == same["search_queries"]
    assert company.research_outcomes["_summary"]["counts"] == now.research_outcomes["_summary"]["counts"]


def test_it_is_never_made_for_tier_d_and_nothing_else_changes(monkeypatch):
    company, sent, asked = searched(monkeypatch)
    before, requests = company.research_evidence, len(asked)
    assert settle(company, wanted=False, why="tier_d") == "skipped"
    assert second(sent) == [] and len(asked) == requests and company.research_evidence == before
    assert leaders(company) == {"Dana Fox"} and lc.record(company)["searches_not_made"] == 1


def test_a_later_run_that_scores_it_higher_makes_it(monkeypatch):
    company, sent, _asked = searched(monkeypatch)
    settle(company, wanted=False, why="tier_d")
    monkeypatch.delenv(lc.SECOND_SEARCH)
    assert settle(company) == "done" and len(second(sent)) == 1 and leaders(company) == {"Dana Fox", "Lee Park"}


def test_after_a_restart_it_is_made_with_the_others(monkeypatch):
    company, sent, _asked = searched(monkeypatch)
    lc._HELD.clear()
    assert settle(company) == "done" and len(second(sent)) == 1 and leaders(company) == {"Dana Fox", "Lee Park"}


def test_it_is_made_at_once_when_nothing_states_how_many_people_work_there(monkeypatch):
    """The number of employees is scored, and this search is sometimes the only one to state it."""
    company, sent, _asked = searched(monkeypatch, size="Northwind moved to a new office.")
    assert len(second(sent)) == 1 and lc.record(company) == {"status": "pending"}
    settle(company)
    assert leaders(company) == {"Dana Fox", "Lee Park"} and len(second(sent)) == 1


def test_another_companys_headcount_is_not_this_ones(monkeypatch):
    _company, sent, _asked = searched(monkeypatch, size="Contoso has 900 employees.")
    assert len(second(sent)) == 1


def test_it_is_made_at_once_when_too_many_companies_wait(monkeypatch):
    monkeypatch.setattr(lc, "MAX_HELD", 0)
    company, sent, asked = searched(monkeypatch)
    assert len(second(sent)) == 1 and stages(asked) == ["search_people"] and not lc.record(company)
