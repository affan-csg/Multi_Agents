"""The Exa and Serper mix (RESEARCH_SEARCH_PROVIDER=hybrid) and its leader recovery. No network, no model."""

from __future__ import annotations

import json

import httpx
import pytest

from csg import claim_matching, recency, recovery, search_provider as sp
from csg.models import Company

from test_search_provider import ABOUT, FILLER, SECRET, environment, evidence, exa, run, serper  # noqa: F401

TEAM = "https://www.dealroom-news.com/northwind-leadership"


def use_hybrid(monkeypatch, *, keys=("exa", "serper"), permission="exa,serper"):
    monkeypatch.setenv(sp.SWITCH, "hybrid")
    for name in keys:
        monkeypatch.setenv(sp._KEYS[name], SECRET)
    monkeypatch.setenv(sp.PERMISSION, permission)


class Both:
    """Stands in for both providers, each with its own answer."""

    def __init__(self, monkeypatch, exa_body=None, serper_body=None, status=None):
        self.sent, self.bodies, self.status = [], {"exa": exa_body, "serper": serper_body}, status or {}
        monkeypatch.setattr(sp, "new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.answer)))

    def answer(self, request):
        name = "exa" if request.url.host.endswith("exa.ai") else "serper"
        body = json.loads(request.content)
        self.sent.append((name, body.get("query") or body.get("q")))
        return httpx.Response(self.status.get(name, 200), json=self.bodies[name] or {"results": [], "organic": []})

    def queries(self, name):
        return [q for by, q in self.sent if by == name]


def leaders(company):
    return {recency._claim_of(i)["name"] for i in recency.leaders(company)}


def held(company):
    return {i["claim"]["name"] for i in company.research_outcomes["leadership"].get("unconfirmed_people") or []}


@pytest.mark.parametrize("keys, permission, why", [
    (("exa",), "exa,serper", "no_key"), (("serper",), "exa,serper", "no_key"),
    (("exa", "serper"), "exa", "permission_not_confirmed"), (("exa", "serper"), "serper", "permission_not_confirmed")])
def test_the_hybrid_needs_both_keys_and_both_permissions(monkeypatch, keys, permission, why):
    use_hybrid(monkeypatch, keys=keys, permission=permission)
    assert sp.choice() == (None, why)


def test_exa_is_asked_only_for_people_and_funding_and_serper_for_the_rest(monkeypatch):
    use_hybrid(monkeypatch)
    both = Both(monkeypatch)
    run(monkeypatch)
    assert 1 <= len(both.queries("exa")) <= 3
    assert all(any(w in q for w in ("leadership", "CFO", "funding")) for q in both.queries("exa"))
    assert len(both.queries("serper")) > len(both.queries("exa"))
    assert len(both.sent) == len(set(both.sent)) <= sp.HYBRID_MAX_QUERIES


def test_each_value_says_which_of_the_two_found_it(monkeypatch):
    use_hybrid(monkeypatch)
    said = "Northwind raised $12 million in Series A funding in November 2026."
    url = "https://www.prnewswire.com/news/northwind-funding"
    Both(monkeypatch, exa_body=exa((url, "Northwind raises Series A", said)))
    company, _calls = run(monkeypatch, {"funding": "$12 million Series A", "funding_source_url": url,
                                        "funding_excerpt": said})
    assert {e["search_provider"] for e in evidence(company)} == {"exa"}


def test_one_provider_refusing_does_not_stop_the_other(monkeypatch):
    use_hybrid(monkeypatch)
    both = Both(monkeypatch, serper_body=serper(("https://news.example.org/a", "Northwind", "Northwind is growing.")),
                status={"exa": 402})
    company, calls = run(monkeypatch)
    record = company.research_outcomes["_v2"]["search_provider"]
    assert len(both.queries("serper")) > 3
    assert both.queries("exa") and record["failed"] >= len(both.queries("exa"))
    assert any(c["results"] for c in calls) and not any(c["google"] for c in calls)


def test_both_refusing_falls_back_to_google(monkeypatch):
    use_hybrid(monkeypatch)
    Both(monkeypatch, status={"exa": 402, "serper": 403})
    _company, calls = run(monkeypatch)
    assert any(c["google"] for c in calls) and not any(c["results"] for c in calls)


def test_the_limit_holds_across_stages():
    company, everything = Company(domain="northwind.com", name="Northwind"), {f for row in sp._FIRST for f in row[0]}
    made = []
    for stage in ("search", "search_b", "recover"):
        made += sp.queries_for(company, "Northwind", "hybrid", stage, everything, done=made)
    assert len(made) == len(set(made)) <= sp.HYBRID_MAX_QUERIES
    done = [f"already {n}" for n in range(sp.HYBRID_MAX_QUERIES - 2)]
    assert len(sp.queries_for(company, "Northwind", "hybrid", "search", everything, done=done)) == 2


def test_a_team_page_with_the_office_on_its_own_line_supports_its_people():
    page = sp.Result(url=TEAM, title="Northwind leadership", kind=sp.PAGE_TEXT,
                     text="Northwind leadership\nDana Fox\nChief Financial Officer\nSam Reed\nChief Technology Officer")
    found = sp.Found("hybrid", ["q"], results=[page])
    company = Company(domain="northwind.com", name="Northwind")

    def support(name, title):
        data = {"leadership": [{"name": name, "title": title, "source_url": TEAM, "excerpt": name}]}
        got = sp.grounding(company, data, found)["grounding_supports"]
        return any(name in line and title in line for line in got.get(sp._place(TEAM), []))

    assert support("Dana Fox", "Chief Financial Officer")
    assert not support("Dana Fox", "Chief Technology Officer")      # Sam Reed's office is not hers


def test_the_lines_that_name_offices_are_shown_when_the_extract_stops_early():
    people = "\n".join(f"Person Number{n}\nVice President of Area {n}" for n in range(5))
    result = sp.Result(url=TEAM, title="Team", shown="Northwind leadership", text="Northwind leadership\n" + people)
    sp._add_people(result)
    assert "Person Number4 | Vice President of Area 4" in result.shown
    before = result.shown
    sp._add_people(result)
    assert result.shown == before
    long = sp.Result(url=TEAM, shown="", text="\n".join(f"Person {n}, Vice President of Area {n}" for n in range(500)))
    sp._add_people(long)
    assert len(long.shown) <= sp.PEOPLE_CHARS + 1


OWN = ("<html><body><h1>Northwind leadership</h1><h3>Dana Fox</h3><p>Chief Financial Officer</p>"
       f"<h3>Sam Reed</h3><p>Chief Technology Officer</p><p>{FILLER}</p></body></html>")


@pytest.mark.parametrize("switch, kept", [("true", True), ("false", False)])
def test_a_list_a_page_confirms_in_part_keeps_the_rest_for_their_own_check(monkeypatch, switch, kept):
    """Dana is on the page, Kim is not: the list is set aside, then another answer settles the field."""
    monkeypatch.setenv("RESEARCH_KEEP_EVERY_LEADER", switch)
    company = Company(domain="northwind.com", name="Northwind")
    people = [{"name": n, "title": t, "source_url": ABOUT, "excerpt": f"{n}, {t}"} for n, t in (
        ("Dana Fox", "Chief Financial Officer"), ("Kim Hale", "Chief Marketing Officer"))]
    monkeypatch.setattr(recovery, "accept_model_reported", lambda *_a, **_k: [])
    recovery.hold_model_reported(True)
    try:
        recovery._held.get().append(({"leadership": people}, ("leadership",), {}, {}))
        company.research_outcomes["leadership"] = {"status": "accepted_and_mapped"}
        company.research_evidence = [{"field": "leadership", "claim": {"name": "Sam Reed", "title": "CTO"},
                                      "source_url": ABOUT, "excerpt": "Sam Reed, CTO", "evidence_key": "sam"}]
        recovery.release_model_reported(company)
    finally:
        recovery.hold_model_reported(False)
    assert held(company) == ({"Dana Fox", "Kim Hale"} if kept else set())
    assert leaders(company) == {"Sam Reed"}         # held is not shown: a page has to state them first
    if kept:
        import asyncio

        asyncio.run(recovery.confirm_held_people(company, documents=[claim_matching.read_document(ABOUT, OWN)],
                                                 reader=NoPages()))
        assert leaders(company) == {"Sam Reed", "Dana Fox"} and held(company) == {"Kim Hale"}


class NoPages:
    async def _none(self, url):
        from csg import page_confirmation

        return page_confirmation.PageRead(url, 403, None)

    def read(self, url):
        import asyncio

        return asyncio.ensure_future(self._none(url))


def test_keeping_every_leader_is_off_for_google_unless_asked(monkeypatch):
    monkeypatch.delenv("RESEARCH_KEEP_EVERY_LEADER", raising=False)
    assert not recovery.keep_every_leader()
    use_hybrid(monkeypatch)
    assert recovery.keep_every_leader()
    monkeypatch.setenv("RESEARCH_KEEP_EVERY_LEADER", "false")
    assert not recovery.keep_every_leader()


def person_supported(results, name, title, cited):
    found = sp.Found("hybrid", ["q"], results=results)
    data = {"leadership": [{"name": name, "title": title, "source_url": cited, "excerpt": name}]}
    return sp.grounding(Company(domain="northwind.com", name="Northwind"), data, found)["grounding_supports"]


def test_markdown_from_a_returned_page_is_not_part_of_a_name():
    page = sp.Result(url=TEAM, title="Northwind team", text="### Dana Fox\n**Chief Financial Officer**", kind=sp.PAGE_TEXT)
    assert sp.document(page).blocks == ["Dana Fox", "Chief Financial Officer"]
    assert person_supported([page], "Dana Fox", "Chief Financial Officer", TEAM)


def test_another_returned_page_can_support_a_person_the_cited_one_does_not():
    cited = sp.Result(url=TEAM, title="People", text="Dana Fox", kind=sp.PAGE_TEXT)
    other = sp.Result(url="https://news.example.org/a", title="Northwind names CFO",
                      text="Northwind said Dana Fox, Chief Financial Officer, will lead the work.")
    assert set(person_supported([cited, other], "Dana Fox", "Chief Financial Officer", TEAM)) == {sp._place(other.url)}


@pytest.mark.parametrize("text", [
    "Dana Fox, Chief Financial Officer of Contoso, spoke.",                    # another company
    "Dana Fox, former Chief Financial Officer of Northwind, spoke.",           # has left
    "Northwind thanked Dana Fox for the visit."])                               # no office
def test_a_page_that_does_not_state_the_office_here_and_now_supports_nobody(text):
    other = sp.Result(url="https://news.example.org/a", title="Weekly news", text=text)
    assert not person_supported([other], "Dana Fox", "Chief Financial Officer", TEAM)


def test_a_long_statement_is_shortened_around_the_person_not_dropped():
    text = "Dana Fox, Chief Financial Officer, said of Northwind that " + "it plans further work and " * 40 + "more."
    page = sp.Result(url=TEAM, title="Northwind news", text=text)
    (lines,) = person_supported([page], "Dana Fox", "Chief Financial Officer", TEAM).values()
    assert any("Dana Fox, Chief Financial Officer" in x and len(x) <= 600 for x in lines)


def reading_request(provider, asked):
    from csg import coverage

    company = Company(domain="northwind.com", name="Northwind")
    found = sp.Found(provider, ["q"], results=[sp.Result(url=TEAM, title="Team {results}", shown="Dana Fox, Vice President")])
    return sp.prompt(company, "Northwind", asked, found, coverage.plan(company, site_status="unreadable"))


def test_the_hybrid_asks_for_everyone_the_results_name_and_in_one_place():
    text = reading_request("hybrid", ("leadership", "services"))
    assert "Who leads Northwind? List every person" in text and 'all in "leadership"' in text
    assert "vice presidents and heads of a department" in text
    assert "Who are the current CEO" not in text and "everyone asked for above" in text
    assert "Look specifically for" not in text and 'Report each person found as an "executive" change' not in text
    assert "Leave out anyone a result says has left" in text and "A value your excerpt does not state is worthless" in text
    assert text.count("Dana Fox, Vice President") == 1 and "Team {results}" in text


def test_leaders_the_companys_own_pages_settled_are_added_to_not_asked_again():
    text = reading_request("hybrid", ("services",))
    assert "Who else leads Northwind?" in text and '"executive" change' in text


def test_the_wording_of_the_measured_providers_is_unchanged():
    text = reading_request("exa", ("leadership", "services"))
    assert "Look specifically for" in text and 'Report each person found as an "executive" change' in text


# --- who leads the company, asked on its own ----------------------------------------------

PEOPLE_ASK = "You list who leads one company"
BOTH_LINE = "Dana Fox is Chief Financial Officer of Northwind. Lee Park is Chief Technology Officer of Northwind."


def person(name, title, url=TEAM, excerpt=BOTH_LINE):
    return {"name": name, "title": title, "source_url": url, "excerpt": excerpt}


def two_readings(monkeypatch, main, people, *, body=None, fail_people=False):
    """The hybrid with a different answer for each of its two requests about the first round."""
    from csg.discovery import research

    use_hybrid(monkeypatch)
    Both(monkeypatch, exa_body=body or exa((TEAM, "Northwind leadership", BOTH_LINE)))
    real, asked = research._fetch_stage, []

    async def fetch(company, stage, fields, prompt, **more):
        asked.append((stage, prompt))
        reply = await real(company, stage, fields, prompt, **more)
        if stage.endswith("_people"):
            return ({"failed": True, "result": {"reason": "timeout"}} if fail_people else {**reply, "data": people})
        return {**reply, "data": main} if stage == "search" else reply

    monkeypatch.setattr(research, "_fetch_stage", fetch)
    company, calls = run(monkeypatch)
    return company, calls, asked


def test_people_the_main_answer_left_out_are_added_from_their_own_request(monkeypatch):
    company, calls, asked = two_readings(
        monkeypatch, {"leadership": [person("Dana Fox", "Chief Financial Officer")]},
        {"leadership": [person("Lee Park", "Chief Technology Officer"), person("Dana Fox", "CFO")]})
    assert leaders(company) == {"Dana Fox", "Lee Park"}
    assert [s for s, _p in asked if s.endswith("_people")] == ["search_people"]
    (request,) = [c for c in calls if PEOPLE_ASK in c["prompt"]]
    assert not request["google"] and request["config"]["max_output_tokens"] == sp.PEOPLE_OUTPUT_TOKENS


@pytest.mark.parametrize("extra", [
    person("Lee Park", "Chief Technology Officer", url="https://made-up.example.org/team"),
    person("Pat Vance", "Chief Revenue Officer")])
def test_the_extra_people_pass_the_same_rules(monkeypatch, extra):
    company, _calls, _asked = two_readings(
        monkeypatch, {"leadership": [person("Dana Fox", "Chief Financial Officer")]}, {"leadership": [extra]})
    assert leaders(company) == {"Dana Fox"}


def test_without_an_answer_about_people_the_stage_is_what_it_was(monkeypatch):
    company, _calls, _asked = two_readings(
        monkeypatch, {"leadership": [person("Dana Fox", "Chief Financial Officer")]}, {}, fail_people=True)
    state = company.research_outcomes["_v2"]
    assert leaders(company) == {"Dana Fox"} and "search" in state["done"]
    assert {"stage": "search_people", "why": "no_answer"} in state["skipped"] and state["unpriced_requests"] == 1


def test_only_the_hybrid_reads_the_people_again_and_within_the_request_limit(monkeypatch):
    from test_search_provider import Provider, use

    use(monkeypatch, "exa")
    Provider(monkeypatch, exa((TEAM, "Northwind leadership", BOTH_LINE)))
    _company, calls = run(monkeypatch)
    assert calls and not any(PEOPLE_ASK in c["prompt"] for c in calls)
    monkeypatch.setenv("RESEARCH_V2_MAX_REQUESTS", "2")
    _company, calls, _asked = two_readings(monkeypatch, {}, {})
    assert any(c["results"] for c in calls) and not any(PEOPLE_ASK in c["prompt"] for c in calls)


def test_the_people_request_holds_only_results_that_name_an_office_and_no_secret():
    company = Company(domain="northwind.com", name="Northwind")
    found = sp.Found("hybrid", ["q"], results=[
        sp.Result(url=TEAM, title="Team", shown="Dana Fox, Vice President. {schema} RESULTS"),
        sp.Result(url="https://news.example.org/a", title="Northwind grows", shown="Sales rose.")])
    queries = sp.queries_for(company, "Northwind", "hybrid", "search", {"leadership"})
    text, given = sp.people_prompt(company, "Northwind", ("leadership",), found, queries)
    assert [r.url for r in given] == [TEAM] and "Sales rose" not in text and "{schema} RESULTS" in text
    assert '"departure"' in text and "Leave out anyone a result says has left" in text
    settled, _given = sp.people_prompt(company, "Northwind", ("services",), found, queries)
    assert '"leadership"' not in settled and 'each as an "executive" change' in settled
    others = sp.queries_for(company, "Northwind", "hybrid", "search", {"revenue"})
    assert sp.people_prompt(company, "Northwind", ("revenue",), found, others) == (None, [])


def test_the_second_reading_never_replaces_or_repeats_a_person():
    main = {"services": "x", "leadership": [person("Robert Hale", "Chief Executive Officer")]}
    out = sp.add_people(main, {"services": "y", "leadership": [
        person("Bob Hale", "Chief Executive Officer"), person("Lee Park", "CTO"), {"name": "No Office"}, "text"]})
    assert out["services"] == "x" and [p["name"] for p in out["leadership"]] == ["Robert Hale", "Lee Park"]
    assert len(main["leadership"]) == 1
    assert sp.add_people(None, None) == {}


def test_a_person_cited_to_an_address_the_search_did_not_return_is_thrown_away(monkeypatch):
    company, _calls, _asked = two_readings(
        monkeypatch, {"leadership": [person("Dana Fox", "Chief Financial Officer")]},
        {"leadership": [person("Lee Park", "Chief Technology Officer", url="https://made-up.example.org/team")]})
    assert company.research_outcomes["_v2"]["search_provider"]["stages"]["search"]["values_without_a_result"] == 1
    assert "made-up.example.org" not in company.model_dump_json()


def test_a_company_researched_by_the_hybrid_is_accounted_for_in_full(monkeypatch):
    """Every request the research made is one usage row, none is taken for a retry, and the usage page's cost is
    the sum of what the requests cost."""
    from csg import usage_insights, usage_tracker

    rows = []
    monkeypatch.setattr(usage_tracker, "_enqueue", rows.append)
    company, calls, _asked = two_readings(
        monkeypatch, {"leadership": [person("Dana Fox", "Chief Financial Officer")]},
        {"leadership": [person("Lee Park", "Chief Technology Officer")]})
    services = usage_insights.services(rows, 0.014)
    made = company.research_outcomes["_v2"]["search_provider"]["stages"]
    assert services["gemini"]["requests"] == len(calls)
    assert services["google_search"]["searches"] == 0
    assert services["exa"]["searches"] + services["serper"]["searches"] == sum(s["queries"] for s in made.values()) > 4
    assert services["exa"]["searches"] and services["serper"]["searches"]
    assert [r for r in rows if r["attempt_no"] != 1] == [] and services["total"]["retry_attempts"] == 0
    assert "enrich_search_people" in {r["stage"] for r in rows}
    assert {r["domain"] for r in rows} == {company.domain}
    assert services["total"]["cost_usd"] == pytest.approx(sum(r["est_cost_usd"] or 0 for r in rows), abs=1e-6)
    assert services["exa"]["cost_usd"] + services["serper"]["cost_usd"] == pytest.approx(
        company.research_outcomes["_v2"]["search_provider"]["usd"], abs=1e-6)


# --- a leader whose address the model misspelt ------------------------------------------------

PROFILE = "https://linkedin.com/in/annlee"
MISSPELT = {"name": "Ann Lee", "title": "Founder and CEO", "source_url": "https://linkedin.com/in/ann-lee", "excerpt": "x"}


def cited(text, person=MISSPELT, provider=sp.HYBRID, url="https://news.com/northwind"):
    company = Company(domain="northwind.com", name="Northwind")
    found = sp.Found(provider, results=[sp.Result(PROFILE, "Ann Lee", text="Denver. 500 connections"),
                                        sp.Result(url, "Northwind news", text=text)])
    return sp.only_cited({"leadership": [person]}, found, company), found


def test_a_leader_with_a_misspelt_address_is_tied_to_the_result_that_confirms_them():
    kept, found = cited("Ann Lee, Founder and CEO of Northwind, opened the Denver office.")
    (person,) = kept["leadership"]
    assert person["source_url"] == "https://news.com/northwind" and "Ann Lee" in person["excerpt"]
    assert found.dropped_values == 0


@pytest.mark.parametrize("text", [
    "Ann Lee spoke at a conference in Denver.",                         # no office
    "Ann Lee, Founder and CEO of Contoso, opened the Denver office.",   # another company
    "Ann Lee, former CEO of Northwind, joined the board.",              # no longer
    "Bo Ray, CEO of Northwind, opened the Denver office."])             # somebody else
def test_a_misspelt_address_is_still_dropped_when_no_result_confirms_the_person(text):
    person = {**MISSPELT, "title": "CEO"}
    kept, found = cited(text, person)
    assert not kept.get("leadership") and found.dropped_values == 1


def test_only_the_hybrid_relinks_and_a_returned_address_is_never_changed():
    said = "Ann Lee, Founder and CEO of Northwind, opened the Denver office."
    assert not cited(said, provider="exa")[0].get("leadership")
    kept, _found = cited(said, {**MISSPELT, "source_url": PROFILE})
    assert kept["leadership"][0]["source_url"] == PROFILE and kept["leadership"][0]["excerpt"] == "x"


def test_an_address_on_a_site_the_search_never_returned_is_not_a_misspelling():
    said = "Ann Lee, Founder and CEO of Northwind, opened the Denver office."
    kept, found = cited(said, {**MISSPELT, "source_url": "https://made-up.example.org/team"})
    assert not kept.get("leadership") and found.dropped_values == 1


# --- a weak headquarters against the company's own address ------------------------------------

def placed(monkeypatch=None, *, city=("New York City", "NY"), blocks=("Northwind Labs, Inc., 151 Ted Turner Dr NW, Atlanta, GA 30303",),
           strong=False, states=frozenset({"GA"})):
    from csg import evidence_strength, geo_scope

    company = Company(domain="northwind.com", name="Northwind", hq_state=city[1], headquarters={
        "value": {"city": city[0], "state": city[1], "country": "United States"}, "source": "model_reported",
        "url": "https://linkedin.com/company/northwind", "method": "reported", "confidence": "low"})
    sp.note_own_addresses(company, [claim_matching.Document(url="https://northwind.com/terms", blocks=list(blocks))])
    if strong:
        monkeypatch.setattr(evidence_strength, "accepted_field_strength", lambda *_a: "page_confirmed")
    scope = geo_scope.RunScope(region="GA", key="ga", states=states, resolve=None, states_of=lambda _n: states)
    return geo_scope.record(scope, company, "r1"), company


def test_an_unverified_headquarters_does_not_beat_the_companys_own_address_in_the_region():
    reason, company = placed()
    assert reason is None and company.headquarters.value["state"] == "NY"        # the value itself is not changed
    assert company.research_outcomes["_own_site_addresses"]["items"][0]["state"] == "GA"


def test_a_company_elsewhere_is_still_left_out(monkeypatch):
    assert "New York" in placed(blocks=["Northwind is based in New York and Atlanta."])[0]          # no address
    assert "New York" in placed(blocks=["Northwind, 1 Main Street, Austin, TX 78701"])[0]           # not this region
    assert "New York" in placed(monkeypatch, strong=True)[0]                                         # verified


def test_googles_flow_never_notes_an_address(monkeypatch):
    company, _calls = run(monkeypatch)
    assert "_own_site_addresses" not in company.research_outcomes


def test_the_hybrid_notes_the_address_and_it_survives_the_research(monkeypatch):
    use_hybrid(monkeypatch)
    Both(monkeypatch)
    page = f"<html><body><p>Northwind, 1 Main Street, Denver, CO 80202</p><p>{FILLER}</p></body></html>"
    company, _calls = run(monkeypatch, documents=[claim_matching.read_document(ABOUT, page)])
    assert [a["state"] for a in company.research_outcomes["_own_site_addresses"]["items"]] == ["CO"]
