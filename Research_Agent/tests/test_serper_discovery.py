"""Company discovery with plain Serper searches (RESEARCH_DISCOVERY_PROVIDER=serper). Invented names, no network, no
model: a fake Serper answers every search and a fake Gemini lists the names its prompt holds."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import httpx
import pytest

from csg import discover, geo_scope, hq_lookup, hq_screen, search_provider as sp
from csg.config import load_config
from csg.discovery import WebSearchProvider, serper_search as ss
from csg.discovery.base import SERPER_SEARCH
from csg.search_provider import Result
from test_region_replacement import Saved, go, inside, rounds, world  # noqa: F401

CFG = load_config()
GA = geo_scope.run_scope(CFG, "GA")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(ss.SWITCH, "serper")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setenv(sp.PERMISSION, "serper")


def row(url, title, text=""):
    return Result(url=url, title=title, shown=text, text=text)


# --- the switch -------------------------------------------------------------------------------

@pytest.mark.parametrize("wanted, key, permission, expected", [
    ("", "k", "serper", (False, None)), ("google", "k", "serper", (False, None)),
    ("bing", "k", "serper", (False, "unknown_provider")), ("serper", "", "serper", (False, "no_key")),
    ("serper", "k", "", (False, "permission_not_confirmed")), ("serper", "k", "exa", (False, "permission_not_confirmed")),
    ("Serper", "k", "exa,serper", (True, None))])
def test_it_needs_the_switch_a_key_and_the_recorded_permission(monkeypatch, wanted, key, permission, expected):
    for name, value in ((ss.SWITCH, wanted), ("SERPER_API_KEY", key), (sp.PERMISSION, permission)):
        monkeypatch.setenv(name, value)
    assert ss.choice() == expected


def test_off_by_default(monkeypatch):
    monkeypatch.delenv(ss.SWITCH, raising=False)
    monkeypatch.setenv("SERPER_API_KEY", "k")
    monkeypatch.setenv(sp.PERMISSION, "serper")
    assert ss.choice() == (False, None)


def test_asked_for_without_permission_google_finds_the_companies_and_the_run_says_why(world, monkeypatch):
    monkeypatch.setenv(ss.SWITCH, "serper")
    monkeypatch.setenv("SERPER_API_KEY", "k")
    monkeypatch.setenv(sp.PERMISSION, "")
    world.rounds = rounds("one two")
    stats = go(world, 2)
    assert stats.eligible_found == 2 and len(world.provider_calls) == 1
    stats.pipeline = None
    assert stats.as_dict()["discovery_search"]["serper_not_used"] == "permission_not_confirmed"


# --- the searches -----------------------------------------------------------------------------

@pytest.mark.parametrize("region", list(CFG.regions))
def test_the_rounds_of_one_run_ask_different_searches_in_every_region(region):
    asked = [q for turn in range(discover.DISCOVERY_MAX_ROUNDS) for _kind, q in ss.searches(CFG, region, turn)]
    assert len(asked) == 20 * discover.DISCOVERY_MAX_ROUNDS and len(set(asked)) > 0.95 * len(asked)
    assert {k for k, _q in ss.searches(CFG, region, 0)} == {"board", "linkedin", "list", "news"}
    assert ss.searches(CFG, region, 3) == ss.searches(CFG, region, 3)
    hub = CFG.region_hubs(region)[0]
    assert sum(hub in q for q in asked) > len(asked) / 4        # the largest hub is not crowded out


# --- who is no customer -----------------------------------------------------------------------

@pytest.mark.parametrize("about, expected", [
    ("Northwind is a managed IT services provider in Atlanta.", "it_services"),
    ("Northwind is an identity management and cybersecurity consulting firm.", "it_services"),
    ("For 20 years Northwind has delivered bespoke software.", "it_services"),
    ("Northwind, the digital marketing agency", "it_services"),
    ("GT Northwind is a student organization at the university.", "not_a_company"),
    ("Northwind is a 501(c)(3) working for clean energy.", "not_a_company"),
    ("Industry: Staffing and Recruiting ; Company size: 11-50 employees", "not_a_company"),
    ("Northwind ceased operations in 2025.", "closed"),
    ("Industry: IT Services and IT Consulting ; Company size: 51-200 employees", ss.LATER),
    ("Industry: IT Services and IT Consulting ; Company size: 1,001-5,000 employees", None),
    ("Industry: IT Services and IT Consulting ; Company size: 10,001+ employees", ss.LATER),     # larger than asked for first
    ("Industry: Software Development ; Company size: 5,001-10,000 employees", ss.LATER),
    ("Northwind builds payment software for banks.", None),
    ("Our customers include consultancies and schools.", None),
    ("Northwind manages freight for retailers. Contact support.", None)])
def test_what_a_company_says_of_itself_decides_whether_it_can_be_a_customer(about, expected):
    assert ss.not_a_customer(CFG, "Northwind", "", "northwind.com", [row("https://northwind.com", "Northwind", about)]) == expected


@pytest.mark.parametrize("name, kind, domain, expected", [
    ("Northwind", "it_services", "", "it_services"), ("Northwind", "no", "", "not_a_company"),
    ("Northwind Staffing", "own", "", "not_a_company"), ("Northwind", "", "northwind.edu", "not_a_company"),
    ("Northwind", "own", "northwind.com", None), ("Northwind", "", "", None)])
def test_the_reading_and_the_name_leave_out_what_google_was_told_to_exclude(name, kind, domain, expected):
    assert ss.not_a_customer(CFG, name, kind, domain) == expected


# --- the company's own website ----------------------------------------------------------------

LINKEDIN = "https://www.linkedin.com/company/northwind"


@pytest.mark.parametrize("name, results, origin, expected", [
    # Its own LinkedIn page states the address, even one spelled differently from the name.
    ("Northwind", [row("https://northwind.com", "Northwind | Kites"),
                   row(LINKEDIN, "Northwind", "Website: https://www.northwind.io. Industry: Software")], LINKEDIN, "northwind.io"),
    # A namesake's page found on the way does not, when its address has another word in it.
    ("Seamark", [row("https://www.seamark-boats.co.jp", "Seamark Industrial Co."),
                 row("https://www.linkedin.com/company/seamark-boats", "Seamark", "Website: http://www.seamark-boats.co.jp"),
                 row("https://seamark.com/contact", "Contact", "hello@seamark.com Savannah, GA")], "", "seamark.com"),
    ("The Harbor Company", [row("https://www.harborcompany.com/about", "About The Harbor Company")], "", "harborcompany.com"),
    ("Proseware", [row("https://prosewarebio.com", "Contact Proseware")], "", "prosewarebio.com"),
    # A short form needs two of its own pages that name the company in full.
    ("Applied Signals Inc", [row("https://appsiginc.com/a", "Applied Signals | Traffic"),
                             row("https://appsiginc.com/b", "Careers", "2026 Applied Signals, Inc.")], "", "appsiginc.com"),
    ("Applied Signals Inc", [row("https://appsiginc.com/a", "Applied Signals | Traffic")], "", None),
    # Somebody else's address: part of the name, a news site, a directory, a board.
    ("Contoso Mailbird", [row("https://contoso.com", "Contoso Mailbird joins")], "", None),
    ("Early Point Health", [row("https://www.pressfile.com/1", "Early Point Health raises"),
                            row("https://www.pressfile.com/2", "Early Point Health names")], "", None),
    ("Northwind", [row("https://www.zoominfo.com/c/northwind", "Northwind"),
                   row("https://jobs.lever.co/northwind", "Northwind jobs")], "", None),
    ("Northwind", [row("https://northwind.com", "Domain for sale", "Buy this name")], "", None),
    ("Northwind", [], "", None)])
def test_a_website_is_taken_only_with_something_that_ties_it_to_the_company(name, results, origin, expected):
    found = ss.website(name, results, origin=origin)
    assert (found[0] if found else None) == expected


def test_an_address_the_model_read_is_not_believed_by_itself():
    assert ss.website("Northwind", [row("https://x.example.org", "Kites")], shown="northwind.com") is None


# --- where it is headquartered ----------------------------------------------------------------

def candidate(source=SERPER_SEARCH, **more):
    return ss.CompanyCandidate(**{"domain": "northwind.com", "name": "Northwind Labs", "source": source, "location": "GA",
                                  "discovered_at": "2027-01-01T00:00:00Z", **more})


def said(*places, own=False):
    return [hq_lookup.Said(hq_screen.read_place(p), f"publisher{n}.com", f"https://publisher{n}.com", p, own)
            for n, p in enumerate(places)]


@pytest.mark.parametrize("before, own, asks_exa", [
    (["Atlanta, GA", "Atlanta, GA"], False, False), (["Atlanta, GA"], True, False), (["Denver, CO"], False, False),
    (["Atlanta, GA"], False, True), (["Atlanta, GA", "Denver, CO"], False, True), ([], False, True)])
def test_exa_is_paid_only_when_neither_the_company_nor_two_publishers_place_it(monkeypatch, before, own, asks_exa):
    import asyncio

    asked = []

    async def find(company, provider, queries, **_kw):
        asked.extend((q.provider, str(q)) for q in queries)
        return sp.Found(provider, list(queries))

    monkeypatch.setattr(hq_lookup, "_providers", lambda: ("serper", "exa"))
    monkeypatch.setattr(sp, "find", find)
    looked = asyncio.run(hq_lookup.look_up([candidate()], GA, said_before={"northwind.com": said(*before, own=own)}))
    assert [p for p, _q in asked] == (["exa"] if asks_exa else [])      # never the first search over again
    if asks_exa:
        assert looked["northwind.com"].verdict.place == hq_screen.UNKNOWN      # and its silence confirms nothing


@pytest.mark.parametrize("source, stays", [(SERPER_SEARCH, False), ("gemini_grounded_search", True)])
def test_the_place_beside_a_name_never_places_a_company_found_by_plain_searches(source, stays):
    one = candidate(source, headquarters="Atlanta, GA")
    assert (hq_lookup.settle(one, None, None, GA) is None) is stays
    printed = hq_screen.Verdict(hq_screen.UNKNOWN, printed=hq_screen.INSIDE)
    assert hq_lookup.settle(one, printed, None, GA) is None             # its own site's only address does


# --- whole runs -------------------------------------------------------------------------------

class Web:
    """Serper: each search for companies returns the next names, each search for a website that company's site."""

    def __init__(self, monkeypatch, *turns, place="Atlanta, GA", texts=None, status=200):
        self.turns, self.place, self.texts, self.status = [t.split() for t in turns], place, texts or {}, status
        self.searches, self.lookups, self.read = [], [], []
        monkeypatch.setattr(sp, "new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.answer)))
        monkeypatch.setattr(ss.SerperDiscovery, "_generate", lambda _self, *a, **k: self.generate(*a, **k))
        real = ss.SerperDiscovery.__init__
        monkeypatch.setattr(ss.SerperDiscovery, "__init__", lambda _self, **k: real(_self, **{**k, "cfg": CFG}))
        monkeypatch.setenv("GEMINI_API_KEY", "k")

    def answer(self, request):
        q = json.loads(request.content)["q"]
        if self.status != 200:
            return httpx.Response(self.status, json={})
        if q.endswith("company official website headquarters"):
            name = re.match(r'"([^"]+)"', q)[1]
            self.lookups.append(name)
            domain = name.split()[0].lower()
            text = self.texts.get(domain, f"{name} is headquartered in {self.place}. It sells software.")
            return httpx.Response(200, json={"credits": 1, "organic": [
                {"link": f"https://{domain}.com/about", "title": f"About {name}", "snippet": text},
                {"link": f"https://{domain}.com/careers", "title": f"Careers at {name}", "snippet": "Join us"}]})
        turn = len(self.searches) // 20
        self.searches.append(q)
        names = self.turns[turn] if turn < len(self.turns) else []
        return httpx.Response(200, json={"credits": 1, "organic": [
            {"link": f"https://news.example.org/{n}", "title": f"{n.title()} Works is hiring", "snippet": "engineers"}
            for n in names]})

    def generate(self, prompt, *, kind, config):
        self.read.append((kind, config))
        listed = re.findall(r"^(\d+)\. https://news\.example\.org/(\w+)$", prompt, re.M)
        return SimpleNamespace(text=json.dumps({"companies": [
            {"n": int(n), "name": f"{name.title()} Works", "kind": "own"} for n, name in listed]}))


def google(monkeypatch, *batches):
    """What Google answers once it is asked; returns the rounds it was asked for."""
    asked = []

    async def discover_(self, region, limit=100, *, round_index=0, exclude=None):
        asked.append(round_index)
        names = batches[round_index].split() if round_index < len(batches) else []
        # As the real one does: the name of the provider that is asking.
        return [candidate(self.name, domain=f"{n}.com", name=f"{n.title()} Works") for n in names]

    monkeypatch.setattr(WebSearchProvider, "discover", discover_)
    return asked


def test_a_run_reads_plain_searches_without_a_search_tool_and_records_where_each_company_came_from(world, monkeypatch, on):
    web, asked = Web(monkeypatch, "one two three"), google(monkeypatch)
    stats = go(world, 3)
    assert inside(world) == ["one.com", "three.com", "two.com"] and stats.discovery_stop_reason == "target_reached"
    assert not asked and not world.provider_calls and len(web.lookups) == 3
    for kind, config in web.read:
        assert kind == ss.READING and "tools" not in config and config["response_mime_type"] == "application/json"
    assert stats.discovery_search["names"] == 3 and stats.discovery_search["websites"] == 3


def test_rounds_go_on_with_other_searches_until_the_number_asked_for_is_reached(world, monkeypatch, on):
    web, asked = Web(monkeypatch, "one", "", "", "two", "", "", "three four"), google(monkeypatch)
    stats = go(world, 3)
    assert stats.eligible_found == 3 and stats.discovery_rounds == 3 and not asked
    assert len(set(web.searches)) > 0.95 * len(web.searches)


def test_names_not_needed_yet_are_used_before_anything_more_is_searched(world, monkeypatch, on):
    names = [f"name{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(50)]
    web = Web(monkeypatch, " ".join(names))
    google(monkeypatch)
    world.home = "GA"
    # Half of the first names are consultancies by their own words, so the first round is short.
    web.texts = {n: "We are an IT consulting firm in Atlanta, GA." for n in names[:16]}
    stats = go(world, 10)
    assert stats.eligible_found == 10 and len(web.searches) == 20 and stats.discovery_rounds == 2
    assert stats.discovery_search["left_out_it_services"] == 16


def test_when_plain_searches_run_dry_google_is_asked_for_the_rest_and_the_run_says_so(world, monkeypatch, on):
    Web(monkeypatch, "one")
    asked = google(monkeypatch, "two one", "three")
    stats = go(world, 3)
    assert inside(world) == ["one.com", "three.com", "two.com"] and asked == [0, 1]
    assert stats.discovery_search["google_asked_because"] == "exhausted" and stats.discovery_stop_reason == "target_reached"


def test_what_google_finds_is_recorded_and_judged_as_googles(world, monkeypatch, on):
    Web(monkeypatch, "one")
    google(monkeypatch, "two three")
    stats = go(world, 3)
    assert {c["domain"]: c["source"] for c in stats.discovery_state["candidates"]} == {
        "one.com": SERPER_SEARCH, "two.com": "gemini_grounded_search", "three.com": "gemini_grounded_search"}
    found_by = {r["domain"]: r["provider_name"] for r in world.conn.tables["discovery_sources"]}
    assert found_by["one.com"] == SERPER_SEARCH and found_by["two.com"] == "gemini_grounded_search"


def test_a_company_whose_result_names_another_city_is_looked_up_last_not_dropped(monkeypatch, on):
    """The city may only be where a job is. Its sources decide, and the left-out list then says why."""
    provider = ss.SerperDiscovery(fetcher=None, cfg=CFG, api_key="k")
    rows = [("board", f"https://news.example.org/{n}", {"name": f"{n} Works", "kind": "own", "hq": hq})
            for n, hq in (("far", "Denver, CO"), ("near", "Atlanta, GA"), ("none", ""))]
    provider._take(CFG, "GA", rows, lambda _d, _n: None, {})
    assert [n["name"] for n in sorted(provider.names, key=lambda n: n["order"])] == ["near Works", "none Works", "far Works"]
    assert provider.names[0]["order"] == ss._DOUBTFUL


def test_a_name_left_over_from_the_last_run_is_not_queued_again(monkeypatch, on):
    provider = ss.SerperDiscovery(fetcher=None, cfg=CFG, api_key="k")
    provider.resume({"turn": 3, "names": [{"name": "One Works", "order": 1}], "asked": ["twoworks"]}, same_run=False)
    provider._take(CFG, "GA", [("list", "https://news.example.org/x", {"name": n, "kind": "own"})
                               for n in ("One Works", "Two Works")], lambda _d, _n: None, {})
    assert [n["name"] for n in provider.names] == ["One Works", "Two Works"]


def test_google_is_asked_for_two_rounds_at_most_and_a_short_run_ends(world, monkeypatch, on):
    Web(monkeypatch, "one")
    asked = google(monkeypatch, "two", "three", "four", "five")
    stats = go(world, 9)
    assert asked == [0, 1] and stats.eligible_found == 3 and stats.discovery_stop_reason == "round_limit"


@pytest.mark.parametrize("status", [401, 402, 500])
def test_when_serper_cannot_answer_google_is_asked_at_once(world, monkeypatch, on, status):
    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(sp.asyncio, "sleep", no_wait)
    Web(monkeypatch, "one", status=status)
    asked = google(monkeypatch, "two three")
    stats = go(world, 2)
    assert asked == [0] and stats.eligible_found == 2
    assert stats.discovery_search["google_asked_because"] in ("serper_refused", "serper_unavailable")


def test_an_answer_that_cannot_be_read_does_not_end_the_run(world, monkeypatch, on):
    web = Web(monkeypatch, "one")
    monkeypatch.setattr(ss.SerperDiscovery, "_generate", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("503")))
    asked = google(monkeypatch, "two")
    stats = go(world, 1)
    assert stats.discovery_search["google_asked_because"] == "reading_failed" and asked == [0] and not web.lookups
    assert stats.discovery_state["search"]["turn"] == 0         # those results were never read: the next run asks again


def test_a_stored_company_is_recognised_by_name_before_a_search_is_paid_for_it(world, monkeypatch, on):
    web = Web(monkeypatch, "one two")
    google(monkeypatch)
    go(world, 2)
    web2 = Web(monkeypatch, "one two three")
    stats = go(world, 1, run_id="r2")
    assert web.lookups and web2.lookups == ["Three Works"] and stats.eligible_found == 1
    assert stats.excluded_before_discovery["researched_in_state"] + stats.excluded_before_discovery["settled"] == 2


def test_a_restart_pays_for_nothing_twice_and_the_next_run_goes_on_with_other_searches(world, monkeypatch, on):
    google(monkeypatch)
    web, saved = Web(monkeypatch, "one", "", "", "two three"), Saved()
    saved.stop = lambda key, status, payload: key == "discovery" and status == "done"
    with pytest.raises(BaseException):
        go(world, 3, saved=saved)
    spent = len(web.searches), len(web.lookups)
    saved.stop = lambda *a: False
    stats = go(world, 3, saved=saved)
    assert stats.eligible_found == 3 and (len(web.searches), len(web.lookups)) == spent
    used, turn = set(web.searches), saved["discovery"]["payload"]["state"]["search"]["turn"]
    assert turn * 20 == len(web.searches)
    monkeypatch.setattr(discover, "_last_discovery", lambda _conn, region: saved["discovery"]["payload"])
    later = Web(monkeypatch, "four")
    assert go(world, 1, run_id="r2").eligible_found == 1
    assert len(set(later.searches) & used) < 0.2 * len(later.searches)      # only the few news searches come round again


def test_a_company_elsewhere_is_left_out_by_what_the_website_search_already_said(world, monkeypatch, on):
    monkeypatch.setenv(hq_screen.SWITCH, "true")

    async def silent(candidates, scope, **_kw):
        return {}

    monkeypatch.setattr(hq_screen, "screen", silent)
    web = Web(monkeypatch, "one two", texts={"two": "Two Works is headquartered in Denver, CO. It sells software."})
    google(monkeypatch)
    stats = go(world, 2)
    assert inside(world) == ["one.com"] and [o["domain"] for o in stats.left_out_by_location] == ["two.com"]
    assert len(web.lookups) == 2        # nothing was searched again to place them


def test_every_search_is_in_the_usage_log_as_serper_discovery(monkeypatch, on):
    import asyncio

    real, seen = sp.track, []

    def track(provider, kind, **kw):
        seen.append((provider, kw["stage"], kw["run_id"]))
        return real(provider, kind, **kw)

    monkeypatch.setattr(sp, "track", track)
    web = Web(monkeypatch, "one")
    provider = ss.SerperDiscovery(fetcher=None, cfg=CFG, run_id="r9", api_key="k")
    asyncio.run(provider.discover("GA", 1))
    assert len(seen) == len(web.searches) + 1 and set(seen) == {("serper", "discovery", "r9")}


def test_an_answer_cut_short_keeps_the_companies_it_named():
    text = '{"companies":[{"n":1,"name":"One Works"},{"n":2,"name":"Two Works","hq":"Atlanta, GA"},{"n":3,"na'
    assert [e["name"] for e in ss._entries(text)] == ["One Works", "Two Works"] and ss._entries("sorry") == []
