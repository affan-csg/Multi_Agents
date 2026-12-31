"""The look-up made before research when a company's own site does not say where it is headquartered.

Offline, with invented companies. The sentences have the shapes real searches returned for the Georgia run that let
ten companies from other states through.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from csg import geo_scope, hq_lookup, hq_screen, search_provider
from csg.config import load_config
from csg.discovery import web_search
from csg.discovery.base import CompanyCandidate
from csg.hq_screen import INSIDE, OUTSIDE, UNKNOWN, Verdict

GA = geo_scope.run_scope(load_config(), "GA")


def company(domain="northwindhq.com", name="Northwind", headquarters=None):
    return CompanyCandidate(domain=domain, name=name, source="s", location="GA", headquarters=headquarters,
                            discovered_at=datetime.now(timezone.utc))


def page(url, text, title=""):
    return search_provider.Result(url=url, title=title, text=text, shown=text)


LINKEDIN = "https://www.linkedin.com/company/northwindhq"
CRUNCHBASE = "https://www.crunchbase.com/organization/northwindhq"


def verdict(*pages, who=None, scope=GA):
    return hq_lookup.judge(hq_lookup.read(pages, who or company()), scope)[0].place


# --- places ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Boulder, Colorado, United States, with an office in Atlanta, GA", ["CO"]),
    ("2300 Main St Irvine, CA 92614", ["CA"]), ("600 Oak Drive, Ellabell GA, 31308 USA", ["GA"]),
    ("Washington, D.C.", ["DC"]), ("Kansas City, Missouri", ["MO"]), ("New York City", ["NY"]), ("Maryland", ["MD"]),
    ("Austin, TX and Atlanta, GA", ["TX", "GA"]),
    ("Toronto, ON, Canada", ["elsewhere"]), ("Perth, WA, Australia", ["elsewhere"]), ("Tel Aviv, Israel", ["elsewhere"]),
    ("Atlanta", []), ("Kansas City", []), ("Virginia Beach", []),
    ("Atlanta, we deliver across the USA, Canada, Mexico and India", []),       # a list of markets, not a place
    ("London with offices in Atlanta, GA", []), ("Austin; Atlanta, GA", []),
])
def test_the_place_a_phrase_names_first(text, expected):
    assert [w.state or w.kind for w in hq_lookup.places(text)] == expected


# --- one source -----------------------------------------------------------------------------

@pytest.mark.parametrize("url, text", [
    (LINKEDIN, "Headquartered in {}, United States, with offices in Encinitas and San Diego."),
    (LINKEDIN, "Website\nhttps://northwindhq.com\nHeadquarters\n{}"),
    (CRUNCHBASE, "Northwind is located in {}, United States ."),
    (CRUNCHBASE, "{}, United States"),
    ("https://news.example/a", "Northwind (northwindhq.com), based in {}, raised money."),
    ("https://news.example/a", "{}-based Northwind raised money. See northwindhq.com."),
    ("https://northwindhq.com/about", "Northwind (HQ)12 Main St {} 30301."),
    ("https://northwindhq.com/about", "Headquarters 38 Edwards Rd, Ste. 800 {} 30301"),
    ("https://pitchbook.com/profiles/company/1-2", "northwindhq.com\nHeadquarters: Northwind is headquartered in {}, United States"),
])
def test_each_shape_a_search_returns_is_read(url, text):
    assert verdict(page(url, text.format("Atlanta, GA"))) == INSIDE
    assert verdict(page(url, text.format("Austin, TX"))) == OUTSIDE


@pytest.mark.parametrize("url, text", [
    # Another company of the same one-word name: nothing on the page ties it to this web address.
    ("https://www.linkedin.com/company/northwind-traders", "Headquartered in Austin, Texas, United States."),
    ("https://news.example/a", "Northwind is headquartered in Austin, Texas."),
    # This company's page, about someone or somewhere else.
    (CRUNCHBASE, "Its customer Globex is headquartered in Austin, Texas."),
    (LINKEDIN, "Our US headquarters are in Austin, Texas."), (LINKEDIN, "Northwind was formerly headquartered in Austin, Texas."),
    (LINKEDIN, "Northwind has offices in Austin, Texas."), (LINKEDIN, "Headquartered in Springfield."),
    ("https://news.example/a", "northwindhq.com\nAustin, Texas, United States"),       # a bare line counts on a profile only
])
def test_what_says_nothing_about_this_company_is_not_used(url, text):
    assert verdict(page(url, text)) == UNKNOWN


def test_a_name_of_several_words_is_enough_to_know_the_company():
    who = company("acmerec.com", "Acme Recommerce Group, Inc.")
    said = "Acme Recommerce Group is headquartered in Denver, Colorado."
    assert verdict(page("https://news.example/a", said), who=who) == OUTSIDE
    assert verdict(page("https://linkedin.com/company/acme-recommerce-group-llc", "Headquartered in Macon, Georgia."), who=who) == INSIDE


# --- sources together -------------------------------------------------------------------------

def test_publishers_are_counted_once_each_and_a_tie_decides_nothing():
    here, there = page(LINKEDIN, "Headquartered in Atlanta, Georgia."), page(CRUNCHBASE, "Northwind is located in Austin, Texas .")
    third = page("https://www.cbinsights.com/company/northwindhq", "Northwind is located in Austin, Texas .")
    assert verdict(here, there) == UNKNOWN
    assert verdict(here, there, page(CRUNCHBASE + "/about", "Northwind is located in Austin, Texas .")) == UNKNOWN
    assert verdict(here, there, third) == OUTSIDE


def test_the_companys_own_statement_outweighs_directories():
    own = page("https://northwindhq.com/about", "Northwind is headquartered in Atlanta, Georgia.")
    elsewhere = [page(LINKEDIN, "Headquartered in Austin, Texas."), page(CRUNCHBASE, "Northwind is located in Austin, Texas .")]
    assert verdict(own, *elsewhere) == INSIDE


def test_two_headquarters_one_of_them_here_keep_the_company():
    assert verdict(page(LINKEDIN, "Headquartered in Austin, Texas and Atlanta, Georgia.")) == INSIDE


# --- asking: cheapest first, and no more than needed -------------------------------------------

class Searches:
    """Stands where ``search_provider.find`` stands: (provider) -> text of a profile page, or a failure."""

    def __init__(self, monkeypatch, provider="hybrid", **answers):
        self.answers, self.asked = answers, []
        monkeypatch.setattr(search_provider, "choice", lambda: (provider, None))
        monkeypatch.setattr(search_provider, "find", self.find)

    async def find(self, who, provider, queries, **kw):
        assert kw["stage"] == hq_lookup.STAGE and kw["run_id"] == "r1" and len(queries) == 1
        self.asked.append(provider)
        answer = self.answers.get(provider, "")
        if answer in ("down", "refused"):
            return search_provider.Found(provider=provider, queries=queries, failed=1, refused=answer == "refused")
        return search_provider.Found(provider=provider, queries=queries,
                                     results=[page(f"https://linkedin.com/company/{who.domain.split('.')[0]}", answer)] if answer else [])


def look_up(*companies, google=None):
    return asyncio.run(hq_lookup.look_up(list(companies), GA, run_id="r1", ask_google=google, client=object()))


def test_the_dear_search_is_made_only_when_the_cheap_one_settles_nothing(monkeypatch):
    s = Searches(monkeypatch, serper="Headquartered in Austin, Texas.", exa="Headquartered in Atlanta, Georgia.")
    assert look_up(company())["northwindhq.com"].verdict.place == OUTSIDE and s.asked == ["serper"]
    s = Searches(monkeypatch, exa="Headquartered in Atlanta, Georgia.")
    assert look_up(company())["northwindhq.com"].verdict.place == INSIDE and s.asked == ["serper", "exa"]


@pytest.mark.parametrize("provider, asked", [("serper", ["serper", "serper"]), ("exa", ["exa"])])
def test_only_the_providers_research_may_use_are_asked(monkeypatch, provider, asked):
    s = Searches(monkeypatch, provider)
    got = look_up(company())["northwindhq.com"]
    assert s.asked == asked and got.answered and got.verdict.place == UNKNOWN


def test_google_is_asked_in_batches_and_only_for_companies_nothing_else_answered(monkeypatch):
    batches = []

    async def google(batch):
        batches.append([c.domain for c in batch])
        return {c.domain: ("Austin, TX, United States", "https://a.example/x") for c in batch if c.domain != "c3.com"}

    s = Searches(monkeypatch, serper="Headquartered in Atlanta, Georgia.")
    look_up(company(), google=google)
    assert batches == []
    many = [company(f"c{i}.com", f"C{i}") for i in range(12)]
    s = Searches(monkeypatch, serper="refused", exa="refused")
    found = look_up(*many, google=google)
    assert [len(b) for b in batches] == [10, 2]
    assert len(s.asked) <= 2 * hq_lookup.CONCURRENCY                     # a refused key is not tried for all twelve
    assert found["c0.com"].verdict.place == OUTSIDE and found["c0.com"].verdict.url == "https://a.example/x"
    assert found["c3.com"].verdict.place == UNKNOWN and not found["c3.com"].answered
    monkeypatch.setattr(search_provider, "choice", lambda: (None, "no_key"))       # Google-only research
    assert look_up(company(), google=google)["northwindhq.com"].verdict.place == OUTSIDE


def test_a_failure_is_never_raised_and_never_an_answer(monkeypatch):
    async def broken(batch):
        raise RuntimeError("quota")

    Searches(monkeypatch, serper="down", exa="down")
    got = look_up(company(), google=broken)["northwindhq.com"]
    assert got.verdict.place == UNKNOWN and not got.answered


def test_the_requests_are_named_and_priced_in_the_usage_log(monkeypatch, isolated_usage_rows):
    """Through the real client code: one Serper search, its cost, this run and its own stage."""
    from csg import usage_tracker

    class Client:
        async def post(self, url, headers, json):
            assert "serper" in url and json["q"] == '"Northwind" northwindhq.com headquarters'
            body = {"credits": 1, "organic": [{"link": CRUNCHBASE, "title": "Northwind",
                                               "snippet": "Northwind is located in Austin, Texas, United States ."}]}
            return SimpleNamespace(status_code=200, json=lambda: body, headers={})

    monkeypatch.setattr(search_provider, "choice", lambda: ("hybrid", None))
    before = len(isolated_usage_rows)
    got = asyncio.run(hq_lookup.look_up([company()], GA, run_id="r1", client=Client()))
    assert got["northwindhq.com"].verdict.place == OUTSIDE
    usage_tracker.flush(5)
    row, = [r for r in isolated_usage_rows[before:] if r.get("run_id") == "r1"]
    assert (row["provider"], row["stage"], row["domain"], row["est_cost_usd"]) == ("serper", "hq_check", "northwindhq.com", 0.001)


# --- the Google question ------------------------------------------------------------------------

def google_reply(rows, searched=True):
    chunks = [SimpleNamespace(web=SimpleNamespace(uri="https://a.example", title="a"))] if searched else []
    return SimpleNamespace(text=f"```json\n{json.dumps(rows)}\n```", candidates=[SimpleNamespace(
        grounding_metadata=SimpleNamespace(web_search_queries=["q"], grounding_chunks=chunks))])


def test_google_answers_for_the_companies_asked_and_only_when_it_searched(monkeypatch):
    provider = web_search.WebSearchProvider(fetcher=None, api_key="k")
    prompts = []
    rows = [{"domain": "www.northwindhq.com", "headquarters": "Austin, TX, USA", "source_url": "https://a.example"},
            {"domain": "other.com", "headquarters": "Atlanta, GA"}, {"domain": "quiet.com", "headquarters": ""}]
    for searched, expected in ((True, {"northwindhq.com": ("Austin, TX, USA", "https://a.example")}), (False, {})):
        monkeypatch.setattr(provider, "_generate",
                            lambda prompt, kind: prompts.append((kind, prompt)) or google_reply(rows, searched))
        assert asyncio.run(provider.locate([company(), company("quiet.com", "Quiet")])) == expected
    kind, prompt = prompts[0]
    assert kind == "hq_check" and "Northwind (northwindhq.com)" in prompt and "branch office" in prompt


def test_an_unreadable_google_answer_costs_only_its_own_batch(monkeypatch):
    provider = web_search.WebSearchProvider(fetcher=None, api_key="k")
    asked = []

    def generate(prompt, kind):
        asked.append(prompt)
        reply = google_reply([{"domain": "c11.com", "headquarters": "Atlanta, GA, USA", "source_url": "https://a.example"}])
        if len(asked) == 1:
            reply.text = "[1] I could not finish [2"
        return reply

    monkeypatch.setattr(provider, "_generate", generate)
    monkeypatch.setattr(hq_lookup, "_providers", lambda: ())
    several = [company(f"c{n}.com", f"Company {n}") for n in range(12)]
    found = asyncio.run(hq_lookup.look_up(several, GA, ask_google=provider.locate))
    assert len(asked) == 2 and found["c11.com"].verdict.place == INSIDE
    assert all(found[f"c{n}.com"].verdict.place == UNKNOWN for n in range(11))


# --- the decision ---------------------------------------------------------------------------------

def looked(place=UNKNOWN, publishers=1):
    reason = "headquartered in Texas, outside the states this run covers" if place == OUTSIDE else ""
    return hq_lookup.Looked(Verdict(place, reason, basis="search_sources"), publishers if place != UNKNOWN else 0, True)


@pytest.mark.parametrize("claim, site, found, researched", [
    (None, Verdict(INSIDE), looked(), True),
    ("Atlanta, GA", Verdict(OUTSIDE, "x"), looked(), False),
    (None, Verdict(UNKNOWN), looked(INSIDE), True),
    ("Austin, TX", Verdict(UNKNOWN), looked(INSIDE), True),                     # the search that found it was wrong
    ("Atlanta, GA", Verdict(UNKNOWN), looked(OUTSIDE), False),                  # and here too
    ("Atlanta, GA", Verdict(UNKNOWN), looked(), True),                          # nothing contradicts the claim
    (None, Verdict(UNKNOWN), looked(), False), (None, None, None, False),       # nothing places it anywhere
    ("Austin, TX", Verdict(UNKNOWN), looked(), False),
    (None, Verdict(UNKNOWN, printed=INSIDE), looked(), True),                   # the only address on its site is here
    ("Atlanta, GA", Verdict(UNKNOWN, printed=OUTSIDE), looked(), False),
    (None, Verdict(UNKNOWN, printed=INSIDE), looked(OUTSIDE, 1), True),         # one directory against its own address
    (None, Verdict(UNKNOWN, printed=INSIDE), looked(OUTSIDE, 2), False),
])
def test_a_company_is_researched_only_when_something_places_it_in_the_run(claim, site, found, researched):
    why = hq_lookup.settle(company(headquarters=claim), site, found, GA)
    assert (why is None) == researched
    if why is not None:
        assert why.reason and (why.basis == "unconfirmed") == (why.reason == hq_lookup.NOT_CONFIRMED)


def test_the_addresses_on_the_companys_site_are_a_hint_only_when_they_agree():
    def said(*states):
        return [hq_screen._Said(geo_scope.Location("state", s), "", False, "u", "e", True) for s in states]

    assert hq_screen.judge(said("GA", "GA"), GA, None).printed == INSIDE
    assert hq_screen.judge(said("TX"), GA, None).printed == OUTSIDE
    assert hq_screen.judge(said("GA", "TX"), GA, None).printed == ""
