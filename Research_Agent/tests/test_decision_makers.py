"""The hybrid's targeted round for the people who decide on hiring, and its rules for conflicting information.
No network, no model."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from csg import claim_matching as cm
from csg import consistency, decision_makers as dm, recency, search_provider as sp
from csg.models import Company, ProvenanceValue

from test_search_hybrid import Both, leaders, use_hybrid
from test_search_provider import Provider, environment, exa, run, serper, use  # noqa: F401

TEAM = "https://www.dealroom-news.com/northwind-leadership"
PROFILE = "https://www.linkedin.com/in/jo-lane"
NEWER = "https://www.prnewswire.com/news/northwind-ceo"
SITE = "https://northwind.com"
DANA = "Dana Fox is Chief Executive Officer of Northwind."
JO = "Jo Lane - Talent Acquisition Manager - Northwind"


def company(**more):
    return Company(domain="northwind.com", name="Northwind", **more)


def person(name, title, url=TEAM, excerpt=""):
    return {"name": name, "title": title, "source_url": url, "excerpt": excerpt or f"{name}, {title}"}


def leader(name, title, url=TEAM, method="gemini_grounded_search", **more):
    return {"field": "leadership", "claim": {"name": name, "title": title}, "source_url": url,
            "verification_method": method, "evidence_key": name, **more}


# --- which offices count -------------------------------------------------------------------

@pytest.mark.parametrize("title, kind", [
    ("Chief Executive Officer", dm.TOP), ("President & CEO", dm.TOP), ("Vice President of Sales", None),
    ("Vice President, Sales", None),
    ("Founder", None), ("Chief Technology Officer", dm.TECHNOLOGY), ("Director of Engineering", dm.TECHNOLOGY),
    ("VP, Information Technology", dm.TECHNOLOGY), ("Head of Talent Acquisition", dm.RECRUITING),
    ("Talent Acquisition Manager", dm.RECRUITING), ("Chief Financial Officer", None), ("", None), (None, None)])
def test_the_three_offices(title, kind):
    assert dm.kind_of(title) == kind


def test_only_what_is_open_disputed_or_old_is_needed():
    full = [("Ann Ray", "CEO", "a"), ("Sam Reed", "CTO", "b"), ("Jo Lane", "Head of Talent", "c")]
    today = date(2026, 12, 31)
    assert dm.needs(full) == []
    assert [(n.kind, n.why) for n in dm.needs(full[:1])] == [(dm.RECRUITING, "missing"), (dm.TECHNOLOGY, "missing")]
    (clash,) = dm.needs([*full, ("Pat Vance", "Chief Executive Officer", "d")])
    assert (clash.kind, clash.why, set(clash.people)) == (dm.TOP, "disputed", {"Ann Ray", "Pat Vance"})
    dates = {"a": date(2023, 1, 1)}
    assert [n.why for n in dm.needs(full, dates.get, today)] == ["old"]
    assert dm.needs(full, {"a": date(2026, 1, 1)}.get, today) == []


def test_one_person_under_two_spellings_is_no_dispute():
    assert not dm.disputes([("Robert Hale", "CEO", ""), ("Bob Hale", "Chief Executive Officer", "")])


def test_the_searches_are_few_new_and_all_sent_to_serper():
    needed = dm.needs([("Ann Ray", "CEO", ""), ("Pat Vance", "CEO", "")])
    texts = sp.targeted(company(), "Northwind", needed)
    assert len(texts) == sp.TARGETED_QUERIES and {t.provider for t in texts} == {"serper"}
    assert '"Ann Ray" OR "Pat Vance"' in texts[0]
    assert not set(sp.targeted(company(), "Northwind", needed, done=texts)) & set(texts)
    full = [f"q{n}" for n in range(sp.HYBRID_MAX_QUERIES - 1)]
    assert len(sp.targeted(company(), "Northwind", needed, done=full)) == 1
    assert sp.targeted(company(), "Northwind", []) == []


# --- the round itself ----------------------------------------------------------------------

class Rounds(Both):
    """Serper answers a targeted search with ``late`` and any other with nothing."""

    def __init__(self, monkeypatch, exa_body, late, status=200):
        super().__init__(monkeypatch, exa_body=exa_body)
        self.late, self.late_status = late, status

    def answer(self, request):
        import httpx

        response = super().answer(request)
        name, query = self.sent[-1]
        if name == "serper" and "theorg.com" in query:
            return httpx.Response(self.late_status, json=self.late)
        return response


def research(monkeypatch, main, people, *, late=None, status=200, body=None, retry_main=False):
    from csg.discovery import research as module

    use_hybrid(monkeypatch)
    both = Rounds(monkeypatch, body or exa((TEAM, "Northwind leadership", DANA)),
                  late or serper((PROFILE, JO, "Talent Acquisition Manager at Northwind")), status)
    real, asked = module._fetch_stage, []

    async def fetch(held, stage, fields, prompt, **more):
        asked.append((stage, prompt))
        reply = await real(held, stage, fields, prompt, **more)
        if stage.endswith("_people"):
            return {**reply, "data": people}
        return {**reply, "data": main} if stage == "search" else reply

    monkeypatch.setattr(module, "_fetch_stage", fetch)
    done, calls = run(monkeypatch)
    return done, calls, asked, both


CEO = {"leadership": [person("Dana Fox", "Chief Executive Officer", excerpt=DANA)]}
RECRUITER = {"leadership": [person("Jo Lane", "Talent Acquisition Manager", PROFILE, JO)]}


def test_an_open_office_is_searched_for_and_the_person_found_is_kept(monkeypatch):
    done, calls, asked, both = research(monkeypatch, CEO, RECRUITER)
    late = [q for q in both.queries("serper") if "theorg.com" in q]
    assert len(late) == 2                       # recruiting and engineering; the chief executive is known
    (prompt,) = [p for s, p in asked if s == "search_people"]
    assert "Look first for:" in prompt and "who leads recruiting" in prompt and "who runs Northwind" not in prompt
    assert prompt.index(PROFILE) < prompt.index(TEAM)
    assert leaders(done) >= {"Dana Fox"}
    everyone = leaders(done) | {i["claim"]["name"] for i in
                                done.research_outcomes["leadership"].get("unconfirmed_people") or []}
    assert "Jo Lane" in everyone
    record = done.research_outcomes["_v2"]["search_provider"]
    assert record["stages"]["search"]["targeted"] == 2 and record["queries"] == len(both.sent)
    assert record["usd"] == pytest.approx(0.007 * len(both.queries("exa")) + 0.001 * len(both.queries("serper")))
    assert not any(c["google"] for c in calls)


def test_nothing_more_is_searched_when_every_office_is_known(monkeypatch):
    everybody = {"leadership": [person("Dana Fox", "Chief Executive Officer"), person("Sam Reed", "CTO"),
                                person("Jo Lane", "Head of Talent")]}
    done, _calls, asked, both = research(monkeypatch, everybody, {})
    assert not any("theorg.com" in q for q in both.queries("serper"))
    assert "targeted" not in done.research_outcomes["_v2"]["search_provider"]["stages"]["search"]
    assert "Look first for:" not in dict(asked)["search_people"]


def test_a_person_with_no_returned_source_does_not_close_the_office(monkeypatch):
    invented = {"leadership": [*CEO["leadership"], person("Sam Reed", "CTO", "https://made-up.example.org/x")]}
    _done, _calls, asked, _both = research(monkeypatch, invented, {})
    assert "who leads engineering" in dict(asked)["search_people"]


def test_failing_targeted_searches_do_not_undo_the_stage(monkeypatch):
    done, calls, _asked, _both = research(monkeypatch, CEO, {}, status=500)
    state = done.research_outcomes["_v2"]
    assert "search" in state["done"] and leaders(done) == {"Dana Fox"}
    assert state["search_provider"]["failed"] == 2 and not any(c["google"] for c in calls)


def test_a_stage_answered_from_two_searches_stands_when_the_two_after_it_fail(monkeypatch):
    every = sp.queries_for
    monkeypatch.setattr(sp, "queries_for", lambda *a, **k: every(*a, **k)[:2])
    done, calls, _asked, _both = research(monkeypatch, CEO, {}, status=500)
    assert "search" in done.research_outcomes["_v2"]["done"] and not any(c["google"] for c in calls)


def test_the_round_is_the_hybrids_alone(monkeypatch):
    use(monkeypatch, "serper")
    sent = Provider(monkeypatch, serper((TEAM, "Northwind leadership", DANA)))
    run(monkeypatch, CEO)
    assert not any("theorg.com" in str(q) for q in sent.queries)


@pytest.mark.parametrize("limit", ["2", "3"])       # at 3 the last request belongs to the follow-up search
def test_the_round_respects_the_request_limit(monkeypatch, limit):
    monkeypatch.setenv("RESEARCH_V2_MAX_REQUESTS", limit)
    _done, _calls, asked, both = research(monkeypatch, CEO, RECRUITER)
    assert not any(s.endswith("_people") for s, _p in asked)
    assert not any("theorg.com" in q for q in both.queries("serper"))


def test_an_address_returned_twice_is_one_result_with_both_texts():
    first = sp.Result(url=TEAM, shown="old", text="old")
    out = sp.join([first], [sp.Result(url=TEAM + "/", shown="new", text="new", published="2026-01-02"),
                            sp.Result(url=PROFILE, shown="x", text="x")])
    assert out[0] is first and first.shown == "new\nold" and first.published == "2026-01-02" and len(out) == 2


# --- who no longer holds an office ---------------------------------------------------------

def results(*texts, provider="hybrid"):
    return sp.Found(provider, ["q"], results=[
        sp.Result(url=f"https://news{n}.example.org/a", title="Northwind news", text=t, shown=t)
        for n, t in enumerate(texts)])


BOTH = {"leadership": [person("Dana Fox", "Chief Executive Officer"), person("Pat Vance", "Chief Executive Officer")]}
NOW = "Pat Vance is Chief Executive Officer of Northwind."


@pytest.mark.parametrize("said, kept", [
    ("Dana Fox, former Chief Executive Officer of Northwind, spoke in May.", {"Pat Vance"}),
    ("Former Northwind CEO Dana Fox spoke in May.", {"Pat Vance"}),
    ("Dana Fox stepped down as Northwind CEO in 2025.", {"Pat Vance"}),
    # Not evidence that she left:
    ("Dana Fox is Chief Executive Officer of Northwind.", {"Dana Fox", "Pat Vance"}),
    ("Dana Fox, former partner at Acme Capital, is Chief Executive Officer of Northwind.", {"Dana Fox", "Pat Vance"}),
    ("Dana Fox took over as Northwind CEO after Lee Park retired.", {"Dana Fox", "Pat Vance"}),
    ("Former Contoso CEO Dana Fox joined the panel.", {"Dana Fox", "Pat Vance"}),
    ("Contoso's former CEO Dana Fox joined the panel.", {"Dana Fox", "Pat Vance"}),
    ("The former CEO Dana Fox joined the panel.", {"Pat Vance"}),
    ("Dana Fox, former Chief Executive Officer of Contoso, spoke in May.", {"Dana Fox", "Pat Vance"})])
def test_only_somebody_a_result_calls_former_is_left_out(said, kept):
    out = sp.leave_out_former(company(), {k: list(v) for k, v in BOTH.items()}, results(said, NOW))
    assert {p["name"] for p in out["leadership"]} == kept


def test_both_stay_when_nobody_is_confirmed_in_the_office_now():
    said = "Former Northwind CEO Dana Fox spoke in May."
    out = sp.leave_out_former(company(), {k: list(v) for k, v in BOTH.items()}, results(said))
    assert len(out["leadership"]) == 2


def test_the_measured_providers_answers_are_not_touched():
    said = "Former Northwind CEO Dana Fox spoke in May."
    out = sp.leave_out_former(company(), {k: list(v) for k, v in BOTH.items()}, results(said, NOW, provider="exa"))
    assert len(out["leadership"]) == 2


@pytest.fixture
def every_leader(monkeypatch):
    monkeypatch.setenv("RESEARCH_KEEP_EVERY_LEADER", "true")


def test_an_older_appointment_settles_it_only_when_every_other_source_is_older(monkeypatch, every_leader):
    def resolved(published):
        held = company(research_evidence=[
            leader("Pat Vance", "CEO", NEWER, appointed="2024-06-01"),
            leader("Dana Fox", "CEO", **({"source_published": published} if published else {}))])
        return recency.resolve_offices(held), leaders(held)

    assert resolved("2023-02-01") == ([], {"Pat Vance"})
    for published in ("2025-02-01", None):          # newer, or not dated: nothing is settled
        conflicts, held = resolved(published)
        assert conflicts and held == {"Pat Vance", "Dana Fox"}
    monkeypatch.setenv("RESEARCH_KEEP_EVERY_LEADER", "false")
    assert resolved("2023-02-01")[0]


@pytest.mark.parametrize("title", ["CEO of Northwind India", "President, Northwind Germany", "CEO, EMEA"])
def test_the_head_of_one_country_does_not_displace_the_head_of_the_company(title):
    held = company(research_evidence=[
        leader("Dana Fox", "CEO"), leader("Raj Mehta", title, SITE + "/team", "official_site_fetch")])
    assert recency.resolve_offices(held) == [] and leaders(held) == {"Dana Fox", "Raj Mehta"}


@pytest.mark.parametrize("line, result", [
    ("Raj Mehta, CEO of Northwind India", None), ("Raj Mehta, CEO of Northwind", cm.CONTRADICTED),
    ("Raj Mehta, CEO of Northwind, based in India", cm.CONTRADICTED)])
def test_a_page_naming_a_country_head_does_not_contradict_the_chief_executive(line, result):
    page = cm.Document(url=SITE + "/team", heading="Northwind leadership team",
                       blocks=["Northwind leadership team", line, "Northwind makes software. " * 40])
    about = sp.subject_for(company())(page.url)
    got = cm.match_person(page, about, "Dana Fox", "CEO").result
    assert (got == cm.CONTRADICTED) == (result == cm.CONTRADICTED)


# --- people the site quotes ------------------------------------------------------------------

def site(*people):
    return company(research_evidence=[leader(n, t, SITE + path, "official_site_fetch") for n, t, path in people])


TEAM_PAGE = [(f"Person Number{n}", f"Vice President of Area {n}", "/team") for n in range(5)]


def test_a_quoted_customer_is_not_a_leader(every_leader):
    held = site(("Kim Ott", "Founder of Powerful Accounting", ""), ("Lou Day", "Finance Director", ""),
                ("Dana Fox", "CEO", ""), *TEAM_PAGE)
    recency.reconcile(held)
    assert leaders(held) == {"Dana Fox", *(p[0] for p in TEAM_PAGE)}
    assert {i["claim"]["name"] for i in held.research_outcomes["leadership"]["superseded_people"]} == {"Kim Ott", "Lou Day"}


@pytest.mark.parametrize("title", [
    "Vice President of Talent & Operations", "President of Contoso", "Founder of Northwind", "CEO of Northwind India",
    "Product Owner of Payments", "HR Business Partner of Delivery", "Co-Founder & CEO", "Partner"])
def test_titles_that_do_not_say_another_employer(title, every_leader):
    held = site(("Dana Fox", title, "/about"))
    recency.reconcile(held)
    assert leaders(held) == {"Dana Fox"}


def test_people_stay_without_a_team_page_or_when_it_lists_them(every_leader):
    held = site(("Lou Day", "Finance Director", ""), *TEAM_PAGE[:4])
    recency.reconcile(held)
    assert "Lou Day" in leaders(held)
    brands = site(*TEAM_PAGE, ("Ann Ray", "CEO of Everly Life", "/team"))
    recency.reconcile(brands)
    assert "Ann Ray" in leaders(brands)


def test_googles_flow_sets_nobody_aside(monkeypatch):
    monkeypatch.delenv("RESEARCH_KEEP_EVERY_LEADER", raising=False)
    held = site(("Kim Ott", "Founder of Powerful Accounting", ""), *TEAM_PAGE)
    recency.reconcile(held)
    assert "Kim Ott" in leaders(held)


# --- disagreeing headcounts -------------------------------------------------------------------

def test_every_headcount_a_result_states_of_the_company_is_noted_and_the_value_stays():
    held = company(employee_count=ProvenanceValue(value=22, source="x"))
    found = results("Northwind has 60 employees.", "Northwind has 11-50 employees.", "Contoso has 900 employees.",
                    "Northwind grew from 300 employees.")
    sp.note_headcounts(held, found)
    assert {(i["low"], i["high"]) for i in held.research_outcomes[consistency.HEADCOUNTS_KEY]["items"]} == {
        (60, 60), (11, 50)}
    assert held.employees == 22
    assert [f["low"] for f in consistency.headcount_conflict(held)] == [22, 60]
    assert "sources disagree" in (consistency.review(held) and consistency.display_note(held, "employee_range", "22"))
    other = company()
    sp.note_headcounts(other, sp.Found("serper", ["q"], results=found.results))
    assert consistency.HEADCOUNTS_KEY not in other.research_outcomes


def test_a_tier_lost_to_one_of_two_headcounts_is_recorded_not_changed(monkeypatch):
    from types import SimpleNamespace

    from csg import pipeline

    monkeypatch.setattr(pipeline, "evaluate", lambda _c, held, _p, _n: SimpleNamespace(
        tier="B" if held.employees >= 50 else "C"))
    held = company(employee_count=ProvenanceValue(value=22, source="x"))
    now, result = datetime.now(timezone.utc), SimpleNamespace(tier="C")
    assert pipeline.better_with_other_headcount(None, held, [], now, result) == {}
    sp.note_headcounts(held, results("Northwind has 60 employees."))
    out = pipeline.better_with_other_headcount(None, held, [], now, result)
    assert out["tier_if_other_headcount"]["tier"] == "B" and held.employees == 22 and result.tier == "C"
    assert pipeline.better_with_other_headcount(None, held, [], now, SimpleNamespace(tier="A")) == {}
