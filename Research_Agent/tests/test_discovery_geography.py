"""Where a company is headquartered is settled before anything is paid for it, for every region.

Offline: the company sites are fakes behind the real page reader, and the search is a list. The four companies
of the Georgia run of 2026-12-30 that were researched in full and only then found to be elsewhere are the first
cases here.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from csg import discover, geo_scope, hq_screen, search_provider
from csg.config import load_config
from csg.discovery import exclusion, web_search
from csg.discovery.base import CompanyCandidate
from csg.discovery.site_profile import FetchedPage
from csg.models import Company, ProvenanceValue
from pg_fake import FakeConn

CFG = load_config()
GA = geo_scope.run_scope(CFG, "GA")
REAL_SCREEN = hq_screen.screen


@pytest.fixture(autouse=True)
def checking(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_CHECK_HQ", "true")


class Sites:
    """Company sites by address. Anything not listed is a 404; ``down`` hosts do not answer."""

    def __init__(self, pages: dict[str, str], down=(), robots=None):
        self.pages, self.down, self.robots, self.asked = pages, set(down), robots or {}, []

    async def fetch(self, url, **_kw):
        self.asked.append(url)
        host, _, path = url.split("://", 1)[1].partition("/")
        if host.removeprefix("www.") in self.down:
            return FetchedPage(url=url, error="transport_error")
        if path == "robots.txt":
            text = self.robots.get(host)
            return FetchedPage(url=url, status=200 if text else 404, body=text or "")
        body = self.pages.get(f"{host}/{path}".rstrip("/"))
        return FetchedPage(url=url, status=200 if body else 404, body=body or "")


def html(*lines, links=(), head=""):
    nav = "".join(f'<a href="/{p}">{p.title()}</a>' for p in links)
    return f"<html><head>{head}</head><body><nav>{nav}</nav>" + "".join(f"<p>{line}</p>" for line in lines) + "</body></html>"


def org(city, region, country="US"):
    return ('<script type="application/ld+json">' + json.dumps({
        "@context": "https://schema.org", "@type": "Organization", "name": "X",
        "address": {"@type": "PostalAddress", "addressLocality": city, "addressRegion": region,
                    "addressCountry": country}}) + "</script>")


def found(domain, name=None, headquarters=None):
    return CompanyCandidate(domain=domain, name=name or domain.split(".")[0].title(), source="search", location="GA",
                            headquarters=headquarters, discovered_at=datetime.now(timezone.utc))


def check(site, candidate, scope=GA):
    return asyncio.run(REAL_SCREEN([candidate], scope, site))[candidate.domain]


# --- one company --------------------------------------------------------------------------------

@pytest.mark.parametrize("candidate, pages, reason", [
    (found("zinnia.com", "Zinnia"),
     {"zinnia.com": html("Insurance technology.", links=("about",)),
      "zinnia.com/about": html("Zinnia is headquartered in Greenwich, Connecticut, with an office in Alpharetta, Georgia.")},
     "headquartered in Connecticut, outside the states this run covers"),
    (found("worthai.com", "Worth AI"),
     {"worthai.com": html("Underwriting.", links=("privacy-policy",)),
      "worthai.com/privacy-policy": html("Our headquarters are located in Orlando, Florida.")},
     "headquartered in Florida, outside the states this run covers"),
    (found("fetcherr.io", "Fetcherr"),
     {"fetcherr.io": html("Airline pricing.", links=("contact",)),
      "fetcherr.io/contact": html("Headquarters: Netanya, Israel")},
     "headquartered outside the United States"),
])
def test_a_company_whose_own_site_places_it_elsewhere_is_outside(candidate, pages, reason):
    verdict = check(Sites(pages), candidate)
    assert (verdict.place, verdict.reason) == (hq_screen.OUTSIDE, reason)
    assert verdict.url and verdict.excerpt                              # what said so is kept


@pytest.mark.parametrize("claim", [None, "Sykesville, MD"])
def test_a_site_that_does_not_say_is_never_a_reason_to_leave_a_company_out(claim):
    """eriasventures.com: only a directory knew. The search's word alone does not exclude it."""
    site = Sites({"eriasventures.com": html("Mission software for the government.", links=("about",)),
                  "eriasventures.com/about": html("We hire cleared engineers.")})
    assert check(site, found("eriasventures.com", "Erias Ventures", claim)).place == hq_screen.UNKNOWN


@pytest.mark.parametrize("line", [
    "Acme is headquartered in Atlanta, Georgia.",
    "Headquarters: Alpharetta, GA",
    "Acme is headquartered in Atlanta, GA and London.",
])
def test_an_in_region_headquarters_is_confirmed_whatever_the_search_said(line):
    assert check(Sites({"acme.com": html(line)}), found("acme.com", "Acme", "Austin, TX")).place == hq_screen.INSIDE


@pytest.mark.parametrize("line", [
    "We have offices in Austin, Texas and Denver, Colorado.",             # offices
    "Acme is based in Austin, Texas.",                                     # not the word headquarters
    "Our East Coast headquarters is in New York, New York.",               # one of several
    "Our US headquarters are in Dallas, Texas.",
    "Acme was formerly headquartered in Austin, Texas.",                   # not today
    "In 2026 Acme moved, and it is no longer headquartered in Austin, Texas.",
    "Our customer Globex is headquartered in Austin, Texas.",              # someone else
    "Acme is headquartered in Springfield.",                               # which one?
])
def test_a_weaker_statement_leaves_the_question_open(line):
    assert check(Sites({"acme.com": html(line)}), found("acme.com", "Acme")).place == hq_screen.UNKNOWN


@pytest.mark.parametrize("line", [
    "Our Southeast headquarters is in Atlanta, Georgia.", "Our US headquarters are in Atlanta, Georgia."])
def test_a_regional_headquarters_in_the_region_is_an_office_not_the_headquarters(line):
    assert check(Sites({"acme.com": html(line)}), found("acme.com", "Acme")).place == hq_screen.UNKNOWN
    both = Sites({"acme.com": html("Acme is headquartered in Austin, Texas.", links=("contact",)), "acme.com/contact": html(line)})
    assert check(both, found("acme.com", "Acme")).place == hq_screen.OUTSIDE


@pytest.mark.parametrize("line", [
    "Our second headquarters is in Atlanta, Georgia.", "Our new headquarters is in Atlanta, Georgia."])
def test_a_second_or_new_headquarters_in_the_region_keeps_the_company(line):
    site = Sites({"acme.com": html("Acme is headquartered in Austin, Texas.", links=("contact",)), "acme.com/contact": html(line)})
    assert check(site, found("acme.com", "Acme")).place != hq_screen.OUTSIDE


def test_pages_that_disagree_keep_the_company():
    site = Sites({"acme.com": html("Acme is headquartered in Austin, Texas.", links=("contact",)),
                  "acme.com/contact": html("Corporate Headquarters: Atlanta, GA")})
    assert check(site, found("acme.com", "Acme")).place == hq_screen.INSIDE


def test_an_address_in_markup_needs_the_search_to_agree():
    site = Sites({"acme.com": html("Software.", head=org("Austin", "TX"))})
    assert check(site, found("acme.com", "Acme")).place == hq_screen.UNKNOWN
    assert check(site, found("acme.com", "Acme", "Atlanta, GA")).place == hq_screen.UNKNOWN
    agreed = check(site, found("acme.com", "Acme", "Austin, TX"))
    assert (agreed.place, agreed.basis) == (hq_screen.OUTSIDE, "own_site_and_search")


def test_a_city_with_no_state_needs_the_search_to_name_the_same_city():
    site = Sites({"acme.com": html("Acme is headquartered in Orlando.")})
    assert check(site, found("acme.com", "Acme", "Miami, FL")).place == hq_screen.UNKNOWN
    assert check(site, found("acme.com", "Acme", "Orlando, FL")).place == hq_screen.OUTSIDE


@pytest.mark.parametrize("claim, lines", [
    ("Bryan, TX", ["216 West 26th Street, Bryan, TX 77803"]),
    ("Fairlawn, OH, USA", ["4205 Highlander Pkwy", "Fairlawn,", "OH 44333"]),
    ("Park City, Utah", ["Park City Utah, 84060"]),
    ("Netanya, Israel", ["Ha-Gavish St 4,Netanya"]),                        # fetcherr.io's contact page
])
def test_a_postal_address_confirms_the_headquarters_the_search_named(claim, lines):
    site = Sites({"acme.com": html("Software."), "acme.com/contact": html(*lines)})
    verdict = check(site, found("acme.com", "Acme", claim))
    assert (verdict.place, verdict.basis) == (hq_screen.OUTSIDE, "own_site_and_search")
    # The address alone, or with a different claim, is only an office.
    assert check(site, found("acme.com", "Acme")).place == hq_screen.UNKNOWN
    assert check(site, found("acme.com", "Acme", "Denver, CO")).place == hq_screen.UNKNOWN


@pytest.mark.parametrize("local", ["3423 Piedmont Rd NE, Atlanta, GA 30305", "Alpharetta, Georgia"])
def test_an_address_inside_the_region_stops_an_address_elsewhere_from_excluding(local):
    site = Sites({"acme.com": html("500 Congress Ave, Austin, TX 78701", local)})
    assert check(site, found("acme.com", "Acme", "Austin, TX")).place == hq_screen.UNKNOWN
    # It does not outweigh a page that says where the headquarters is (zinnia.com has an Alpharetta office).
    site = Sites({"acme.com": html("Acme is headquartered in Austin, Texas.", local)})
    assert check(site, found("acme.com", "Acme")).place == hq_screen.OUTSIDE


def test_the_command_line_names_a_company_left_out_for_its_location_and_never_calls_it_researched():
    from csg import cli, discover

    stats = discover.DiscoveryStats()
    stats.discovery_target, stats.eligible_found, stats.discovery_stop_reason = 5, 5, "target_reached"
    stats.excluded_before_discovery = {"researched_in_state": 0, "out_of_region": 1}
    stats.left_out_by_location = [{"domain": "zinnia.com", "reason": "headquartered in Connecticut"}]
    text = " ".join(cli._discovery_target_lines(stats))
    assert "because of location: 1: zinnia.com (headquartered in Connecticut)" in text
    assert "already researched" not in text
    stats.outside_after_research = [{"domain": "far.com", "reason": "headquartered in Ohio"}]
    assert "kept for their own region: 1: far.com (headquartered in Ohio)" in " ".join(cli._discovery_target_lines(stats))


def test_a_site_that_cannot_be_read_is_unknown_and_robots_is_respected():
    assert check(Sites({}, down=("acme.com",)), found("acme.com", "Acme", "Austin, TX")).place == hq_screen.UNKNOWN
    site = Sites({"acme.com": html("Hi.", links=("about",)),
                  "acme.com/about": html("Acme is headquartered in Austin, Texas.")},
                 robots={"acme.com": "User-agent: *\nDisallow: /about"})
    assert check(site, found("acme.com", "Acme")).place == hq_screen.UNKNOWN
    assert not any(url.endswith("/about") for url in site.asked)


def test_few_pages_are_read_and_a_region_with_no_known_states_reads_none():
    links = ("about", "contact", "privacy", "terms", "company", "offices", "legal")
    site = Sites({"acme.com": html("Hi.", links=links), **{f"acme.com/{p}": html("Nothing here.") for p in links}})
    check(site, found("acme.com", "Acme"))
    pages = [u for u in site.asked if not u.endswith("robots.txt")]
    assert len(pages) <= hq_screen.MAX_PAGES + 1
    idle = Sites({})
    nowhere = geo_scope.run_scope(CFG, "Atlanta Metro")
    assert asyncio.run(REAL_SCREEN([found("acme.com")], nowhere, idle)) == {} and idle.asked == []


def test_the_check_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_CHECK_HQ", "false")
    site = Sites({"acme.com": html("Acme is headquartered in Austin, Texas.")})
    assert asyncio.run(REAL_SCREEN([found("acme.com", "Acme")], GA, site)) == {} and site.asked == []


@pytest.mark.parametrize("region", ["GA", "East Coast", "Midwest", "West Coast", "Texas"])
@pytest.mark.parametrize("city, state", [
    ("Atlanta", "Georgia"), ("Stamford", "Connecticut"), ("Chicago", "Illinois"), ("Seattle", "Washington"),
    ("Austin", "Texas")])
def test_every_region_uses_the_states_it_covers(region, city, state):
    scope = geo_scope.run_scope(CFG, region)
    verdict = check(Sites({"acme.com": html(f"Acme is headquartered in {city}, {state}.")}), found("acme.com", "Acme"), scope)
    covered = geo_scope.normalize_state(state) in scope.states
    assert verdict.place == (hq_screen.INSIDE if covered else hq_screen.OUTSIDE)


# --- the search is asked for headquarters --------------------------------------------------------

def test_both_questions_ask_for_companies_headquartered_in_the_region():
    for region, label in (("GA", "Georgia"), ("Midwest", "US Midwest")):
        for prompt in web_search.build_discovery_prompts(CFG, region, 20):
            assert f"headquartered in {label}" in prompt and f"headquarters must be in {label}" in prompt
            assert '"headquarters": "City, State"' in prompt


@pytest.mark.parametrize("answer, stated", [
    ({"headquarters": "Orlando, FL"}, "Orlando, FL"),
    ({"headquarters": {"city": "Netanya", "country": "Israel"}}, "Netanya, Israel"),
    ({"hq": " Atlanta,  GA "}, "Atlanta, GA"), ({"headquarters": ""}, None), ({"headquarters": "Unknown"}, None),
    ({"headquarters": "City, State"}, None), ({}, None),
])
def test_the_headquarters_the_search_names_is_kept_as_a_claim(answer, stated):
    assert web_search._stated_headquarters(answer) == stated


def test_the_region_searched_is_never_taken_as_the_companys_location():
    """The bug: every candidate carried location=GA, so the only early check compared GA with GA."""
    assert hq_screen.claimed(found("acme.com"), GA) is None
    assert hq_screen.rank(found("acme.com"), None, GA) == hq_screen.OPEN


# --- the search loop -------------------------------------------------------------------------------

class NoClient:
    """Stands for the HTTP client the look-up shares: building a real one takes most of a second."""

    async def aclose(self):
        pass


def search(monkeypatch, rounds, sites, *, region="GA", limit=10, stored=(), partial=None, saves=None, surplus=(), v2=False,
           says=None, asked=None):
    """One discovery over ``rounds`` of answers. Returns (domains to research, stats, searches made). ``says`` is
    what a profile page found by the look-up states for a domain; ``asked`` collects the look-ups made."""
    async def find(company, provider, queries, **kw):
        if asked is not None:
            asked.append((company.domain, provider))
        line = (says or {}).get(company.domain)
        slug = company.domain.split(".")[0]
        return search_provider.Found(provider=provider, queries=list(queries), results=[search_provider.Result(
            url=f"https://www.linkedin.com/company/{slug}", title=company.name, text=line, shown=line)] if line else [])

    monkeypatch.setattr(search_provider, "choice", lambda: ("hybrid", None))
    monkeypatch.setattr(search_provider, "find", find)
    monkeypatch.setattr(search_provider, "new_client", NoClient)
    if v2:
        monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    calls = []

    class Provider:
        async def discover(self, region, limit, round_index=0, exclude=None):
            calls.append([d for _, d in exclude or []])
            return list(rounds[round_index]) if round_index < len(rounds) else []

    async def screen(candidates, scope, fetcher=None):
        return await REAL_SCREEN(candidates, scope, sites)

    monkeypatch.setattr(hq_screen, "screen", screen)
    monkeypatch.setattr(discover, "_saved_surplus", lambda conn, region: list(surplus))
    conn = FakeConn()
    if stored:
        conn.add("companies", *stored)
    stats = discover.DiscoveryStats(region=region, run_id="r1")

    def save(key, status, payload):
        if saves is not None:
            saves.append(json.loads(json.dumps(payload)))
        return True

    kept = asyncio.run(discover._discover_candidates(
        Provider(), conn, CFG, region, limit, "r1", stats, None, save, None, partial))
    return [c.domain for c in kept], stats, calls


SITES = Sites({
    "in1.com": html("In1 is headquartered in Atlanta, Georgia."),
    "in2.com": html("In2 is headquartered in Savannah, Georgia."),
    "out1.com": html("Out1 is headquartered in Orlando, Florida."),
    "out2.com": html("Out2 is headquartered in Greenwich, Connecticut."),
    "silent.com": html("We make software."), "silent2.com": html("We make software."),
})


def test_out_of_state_companies_never_use_up_the_target(monkeypatch):
    kept, stats, calls = search(monkeypatch, [[found("out1.com"), found("out2.com"), found("in1.com")], [found("in2.com")]],
                                SITES, limit=2)
    assert kept == ["in1.com", "in2.com"] and stats.discovery_stop_reason == "target_reached"
    assert stats.excluded_before_discovery["out_of_region"] == 2
    assert {o["domain"]: o["reason"] for o in stats.left_out_by_location} == {
        "out1.com": "headquartered in Florida, outside the states this run covers",
        "out2.com": "headquartered in Connecticut, outside the states this run covers"}
    assert {"out1.com", "out2.com"} <= set(calls[1])                     # and the search is told not to return them
    assert stats.as_dict()["left_out_by_location"] == stats.left_out_by_location


UNCONFIRMED = "headquarters not confirmed in the states this run covers"


def test_confirmed_companies_come_before_claimed_ones_and_an_unknown_one_is_not_researched(monkeypatch):
    kept, stats, _ = search(monkeypatch, [[found("silent.com"), found("silent2.com", headquarters="Macon, GA"), found("in1.com")]],
                            SITES, limit=3)
    assert kept == ["in1.com", "silent2.com"]
    assert stats.left_out_by_location == [
        {"domain": "silent.com", "name": "Silent", "reason": UNCONFIRMED, "basis": "unconfirmed"}]
    assert stats.excluded_before_discovery["headquarters_unconfirmed"] == 1
    assert "out_of_region" not in stats.excluded_before_discovery       # nobody said it is elsewhere
    kept, _, _ = search(monkeypatch, [[found("silent.com"), found("in1.com")]], SITES, limit=1)
    assert kept == ["in1.com"]


def test_one_the_search_alone_places_elsewhere_is_researched_only_when_a_source_places_it_here(monkeypatch):
    away = found("silent.com", headquarters="Austin, TX")
    kept, stats, _ = search(monkeypatch, [[away, found("in1.com")]], SITES, limit=2)
    assert kept == ["in1.com"] and [o["domain"] for o in stats.left_out_by_location] == ["silent.com"]
    kept, stats, _ = search(monkeypatch, [[away, found("in1.com")]], SITES, limit=2,
                            says={"silent.com": "Headquartered in Macon, Georgia, United States."})
    assert kept == ["in1.com", "silent.com"] and stats.left_out_by_location == []


def test_the_run_that_let_ten_companies_through(monkeypatch):
    """Their sites did not say, and "does not say" went on to paid research. Two were claimed for Atlanta."""
    quiet = Sites({f"{n}.com": html("We make software.") for n in ("away1", "away2", "away3", "home1")} | SITES.pages)
    says = {"away1.com": "Away1 is located in Miami, Florida, United States .",
            "away2.com": "Headquartered in Denver, Colorado, United States, with an office in Atlanta.",
            "away3.com": "Ellicott City, Maryland, United States", "home1.com": "Home1 is located in Tucker, Georgia, United States ."}
    first = [found("away1.com"), found("away2.com", headquarters="Atlanta, GA"), found("away3.com"), found("home1.com")]
    kept, stats, calls = search(monkeypatch, [first, [found("in1.com")], [found("in2.com")]], quiet, limit=3, says=says)
    assert kept == ["home1.com", "in1.com", "in2.com"] and stats.discovery_stop_reason == "target_reached"
    assert {o["domain"]: o["reason"].split(",")[0] for o in stats.left_out_by_location} == {
        "away1.com": "headquartered in Florida", "away2.com": "headquartered in Colorado",
        "away3.com": "headquartered in Maryland"}
    assert all(o["basis"] == "search_sources" and o["url"] and o["excerpt"] for o in stats.left_out_by_location)
    assert {"away1.com", "away2.com", "away3.com"} <= set(calls[1])


@pytest.mark.parametrize("region, home, away", [
    ("GA", "Macon, Georgia", "Austin, Texas"), ("East Coast", "Boston, Massachusetts", "Atlanta, Georgia"),
    ("Midwest", "Columbus, Ohio", "Columbus, Georgia"), ("West Coast", "Portland, Oregon", "Portland, Maine"),
    ("Texas", "Austin, Texas", "Toronto, Ontario, Canada")])
def test_every_region_is_filled_only_with_its_own(monkeypatch, region, home, away):
    quiet = Sites({f"{n}.com": html("We make software.") for n in ("one", "two", "three", "four")})
    says = {"one.com": f"Headquartered in {away}.", "two.com": f"Headquartered in {home}.",
            "three.com": f"Headquartered in {away}.", "four.com": f"Headquartered in {home}."}
    kept, stats, _ = search(monkeypatch, [[found("one.com"), found("two.com"), found("three.com")], [found("four.com")]],
                            quiet, region=region, limit=2, says=says)
    assert kept == ["two.com", "four.com"] and stats.excluded_before_discovery["out_of_region"] == 2


def test_rounds_that_bring_only_companies_from_elsewhere_do_not_mean_the_region_has_run_out(monkeypatch):
    away = [[found(f"away{r}{i}.com") for i in range(2)] for r in range(4)]
    says = {c.domain: "Headquartered in Austin, Texas." for batch in away for c in batch}
    kept, stats, _ = search(monkeypatch, [*away, [found("in1.com")]], SITES, limit=1, says=says)
    assert kept == ["in1.com"] and stats.discovery_rounds == 5
    # With nothing new at all it still stops, and the searching is never endless.
    kept, stats, calls = search(monkeypatch, [away[0]], SITES, limit=1, says=says)
    assert kept == [] and stats.discovery_stop_reason == "exhausted" and len(calls) == 1 + discover.DISCOVERY_STALL_ROUNDS
    endless = [[found(f"far{r}.com")] for r in range(50)]
    kept, stats, calls = search(monkeypatch, endless, SITES, limit=1)
    assert kept == [] and stats.discovery_stop_reason == "round_limit" and len(calls) == discover.DISCOVERY_MAX_ROUNDS


def test_only_the_companies_the_target_still_needs_are_looked_up(monkeypatch):
    asked = []
    batch = [found("in1.com"), *(found(f"quiet{i}.com", headquarters="Macon, GA") for i in range(6))]
    kept, stats, _ = search(monkeypatch, [batch], SITES, limit=3, v2=True, asked=asked,
                            says={f"quiet{i}.com": "Headquartered in Macon, Georgia." for i in range(6)})
    assert len(kept) == 3 and asked == [("quiet0.com", "serper"), ("quiet1.com", "serper")]     # never in1, never the rest
    assert len(stats.discovery_surplus) == 4                             # kept for a later run, which looks them up itself


def test_with_the_check_off_nothing_is_read_looked_up_or_left_out(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_CHECK_HQ", "false")
    asked, idle = [], Sites(SITES.pages)
    kept, stats, _ = search(monkeypatch, [[found("out1.com"), found("silent.com")]], idle, limit=2, asked=asked)
    assert set(kept) == {"out1.com", "silent.com"} and asked == [] and idle.asked == [] and not stats.left_out_by_location


def test_a_region_with_no_states_leaves_nobody_out(monkeypatch):
    kept, stats, _ = search(monkeypatch, [[found("out1.com"), found("in1.com")]], SITES, region="Atlanta Metro", limit=2)
    assert kept == ["out1.com", "in1.com"] and not stats.left_out_by_location


def test_leftovers_are_checked_when_they_are_saved_and_when_they_are_used(monkeypatch):
    kept, stats, _ = search(monkeypatch, [[found("in1.com"), found("out1.com"), found("in2.com")]], SITES, limit=1, v2=True)
    assert kept == ["in1.com"] and [c["domain"] for c in stats.discovery_surplus] == ["in2.com"]
    kept, stats, calls = search(monkeypatch, [], SITES, limit=1, v2=True, surplus=[found("out1.com"), found("in1.com")])
    assert kept == ["in1.com"] and calls == [] and stats.excluded_before_discovery["out_of_region"] == 1


def test_a_restart_keeps_the_verdicts(monkeypatch):
    saves: list = []
    away = found("silent.com", headquarters="Austin, TX")
    search(monkeypatch, [[found("out1.com"), away, found("in1.com")]], SITES, limit=3, saves=saves)
    first = saves[0]
    again = Sites(SITES.pages)
    kept, stats, _ = search(monkeypatch, [[], [found("out1.com"), found("in2.com")]], again, limit=3, partial=first)
    assert kept == ["in1.com", "in2.com"]
    assert [o["domain"] for o in stats.left_out_by_location] == ["out1.com", "silent.com"]
    assert stats.excluded_before_discovery["out_of_region"] == 1 and not any("out1.com" in u for u in again.asked)
    assert stats.excluded_before_discovery["headquarters_unconfirmed"] == 1
    # One held back by the earlier version, to be researched if the run ended short, is checked like any other.
    older = {**first, "held_back": [found("silent2.com", headquarters="Austin, TX").model_dump(mode="json")]}
    kept, stats, _ = search(monkeypatch, [], SITES, limit=3, partial=older)
    assert kept == ["in1.com"] and "silent2.com" in [o["domain"] for o in stats.left_out_by_location]


def test_the_single_pass_leaves_them_out_too(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED", "false")
    kept, stats, _ = search(monkeypatch, [[found("out1.com"), found("silent.com"), found("in1.com")]], SITES, limit=5)
    assert kept == ["in1.com"]
    assert stats.excluded_before_discovery == {"out_of_region": 1, "headquarters_unconfirmed": 1}


# --- stored companies: ineligible here, eligible where they are headquartered -------------------------

def stored(domain, state, *, region="GA", country="United States", confidence="high", days=1, **extra):
    at = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return {"domain": domain, "name": domain.split(".")[0].title() + " Works", "region": region, "hq_state": state,
            "status": "scored", "first_seen": at, "last_checked": at, "research_outcomes": {},
            "headquarters": {"value": {"city": "X", "state": state, "country": country}, "source": "t", "url": None,
                             "method": "reported", "confidence": confidence, "fetched_at": at}, **extra}


FOUR = [stored("zinnia.com", "CT", confidence="low"), stored("worthai.com", "Florida"),
        stored("eriasventures.com", "MD", confidence="low"), stored("fetcherr.io", None, country="Israel", confidence="low")]


@pytest.mark.parametrize("region, eligible", [
    ("GA", set()),
    ("East Coast", {"zinnia.com", "worthai.com", "eriasventures.com"}),
    ("Florida", {"worthai.com"}), ("Connecticut", {"zinnia.com"}), ("MD", {"eriasventures.com"}),
    ("Midwest", set()), ("West Coast", set()),
    ("Israel", {"zinnia.com", "worthai.com", "eriasventures.com", "fetcherr.io"}),   # covers no US state: excludes nobody
])
def test_the_four_companies_are_eligible_only_where_they_are_headquartered(monkeypatch, region, eligible):
    names = [r["domain"] for r in FOUR]
    kept, stats, _ = search(monkeypatch, [[found(d) for d in names]], Sites({}), region=region, stored=FOUR)
    assert set(kept) == eligible
    if region in ("Midwest", "West Coast"):
        assert stats.excluded_before_discovery["out_of_region"] == 4


def test_a_company_its_own_region_already_considered_is_not_researched_again():
    row = stored("ct.com", "CT", region="East Coast")
    decide = lambda r, region: exclusion.ResearchedIndex([r], geo_scope.run_scope(CFG, region)).classify(  # noqa: E731
        FakeConn(), [SimpleNamespace(domain="ct.com", name=None)])[0]
    assert decide(row, "East Coast").verdict == exclusion.EXCLUDED_STATE
    # The Connecticut run covers it as well, and the East Coast run already looked at it for Connecticut.
    assert decide(row, "Connecticut").verdict == exclusion.EXCLUDED_STATE
    assert decide({**row, "region": "GA"}, "East Coast").verdict == exclusion.REELIGIBLE
    assert decide({**row, "region": None}, "East Coast").verdict == exclusion.EXCLUDED_STATE    # nothing says otherwise


def test_a_qualified_or_suppressed_company_stays_out_in_its_own_region_too():
    conn = FakeConn()
    conn.add("qualifications", {"domain": "worthai.com", "run_id": "old"})
    index = exclusion.ResearchedIndex(FOUR, geo_scope.run_scope(CFG, "East Coast"))
    assert index.classify(conn, [SimpleNamespace(domain="worthai.com", name=None)])[0].verdict == exclusion.EXCLUDED_SETTLED


def test_a_company_waiting_for_its_own_region_is_not_named_as_already_researched():
    hint = {d for _, d in exclusion.ResearchedIndex(FOUR, geo_scope.run_scope(CFG, "East Coast")).prompt_exclusions()}
    assert hint == set()
    assert {d for _, d in exclusion.ResearchedIndex(FOUR, GA).prompt_exclusions()} == {r["domain"] for r in FOUR}


def test_the_run_that_covers_a_company_becomes_its_region_and_the_earlier_mark_stays():
    company = Company(domain="zinnia.com", region="GA", hq_state="CT")
    geo_scope.record(GA, company, "ga-run")
    assert company.region == "GA" and geo_scope.marked_outside(company, "ga-run")
    geo_scope.record(geo_scope.run_scope(CFG, "East Coast"), company, "ec-run")
    assert company.region == "East Coast"
    assert geo_scope.marked_outside(company, "ec-run") is None and geo_scope.marked_outside(company, "ga-run")
    geo_scope.record(geo_scope.run_scope(CFG, "Connecticut"), company, "ct-run")
    assert company.region == "East Coast"                                  # already at home: nothing moves


def test_an_old_or_weak_stored_headquarters_is_checked_before_it_excludes(monkeypatch):
    away = lambda **kw: [stored("acme.com", "TX", region="Midwest", **kw)]  # noqa: E731
    here = Sites({"acme.com": html("Acme is headquartered in Atlanta, Georgia.")})
    there = Sites({"acme.com": html("Acme is headquartered in Austin, Texas.")})

    def run(site, rows, says=None):
        idle = Sites(site.pages)
        kept, stats, _ = search(monkeypatch, [[found("acme.com", "Acme")]], idle, stored=rows, says=says)
        return kept, bool(idle.asked), stats

    assert run(here, away())[:2] == ([], False)                             # recent and well sourced: no page is read
    for doubt in ({"confidence": "low"}, {"days": 500}):
        assert run(here, away(**doubt))[0] == ["acme.com"]                  # the company says it is here now
        assert run(there, away(**doubt))[0] == []
    assert run(Sites({}), away(confidence="low"))[0] == []                  # nothing better: the accepted value stands
    # Out of date: looked up again. It is believed until a source says the company has moved here.
    assert run(Sites({}), away(days=500))[0] == []
    assert run(Sites({}), away(days=500), {"acme.com": "Headquartered in Atlanta, Georgia."})[0] == ["acme.com"]


# --- what a stored company costs when it is taken in ----------------------------------------------------

def outcome(days, status="accepted_and_mapped"):
    return {"status": status, "checked_at": (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()}


def researched(days_by_field=None, default=5):
    from csg.discovery import pipeline_v2, research
    outcomes = {f: outcome((days_by_field or {}).get(f, default)) for f in pipeline_v2.all_fields()}
    outcomes["_summary"] = {"status": "complete_with_gaps", "missing_fields": {}, "blocking_fields": {}, "review_fields": {},
                            "request_version": research.ENRICH_REQUEST_VERSION}
    outcomes["_metrics"] = {"stage_metrics": []}
    return outcomes


def through_a_run(monkeypatch, outcomes, enrich):
    """An East Coast run takes in the Connecticut company a Georgia run found."""
    from test_dedupe import _Env
    env = _Env(monkeypatch, FakeConn())
    env.region_states = {"GA": {"GA"}, "East Coast": {"NY", "CT", "FL"}}
    row = stored("zinnia.com", "CT", description="Insurance platform", industry="Insurance")
    row["research_outcomes"] = {**outcomes, "_geography": {"ga-run": "headquartered in Connecticut, outside ..."}}
    row["revenue"] = {"value": "$100M", "source": "t", "url": "https://x.com", "method": "reported", "confidence": "high",
                      "fetched_at": row["last_checked"]}
    env.conn.add("companies", row)
    env.found = [("www.Zinnia.com", "Zinnia Works")]
    asked = []

    async def research_it(company, **_kw):
        from csg import refresh
        asked.append(refresh.pending(company))
        return enrich(company)

    monkeypatch.setattr(discover, "enrich_company_firmographics", research_it)
    stats = env.run("ec-run", region="East Coast", limit=1)
    return env, stats, asked


@pytest.mark.usefixtures("lineage_ok")
def test_recent_research_is_reused_whole_and_the_company_stays_one_record(monkeypatch):
    env, stats, asked = through_a_run(monkeypatch, researched(), lambda c: pytest.fail("nothing is out of date"))
    assert asked == [] and stats.reeligible == 1 and stats.enrich_skipped == 1
    assert [c["domain"] for c in env.companies] == ["zinnia.com"] and env.pipeline_domains == [["zinnia.com"]]
    row = env.companies[0]
    assert row["region"] == "East Coast" and row["description"] == "Insurance platform"
    assert row["research_outcomes"]["_geography"] == {"ga-run": "headquartered in Connecticut, outside ..."}
    # Now its own region has considered it: the next run there leaves it out, and Georgia still does.
    assert env.run("ec-2", region="East Coast", limit=1).excluded_before_discovery["researched_in_state"] == 1
    assert env.run("ga-2", region="GA", limit=1).excluded_before_discovery["out_of_region"] == 1


@pytest.mark.usefixtures("lineage_ok")
def test_only_what_is_out_of_date_is_asked_for_again(monkeypatch):
    def answer(company):
        assert company.revenue is None and company.description == "Insurance platform"     # only revenue is set aside
        company.revenue = ProvenanceValue(value="$250M", source="t")
        company.research_outcomes["revenue"] = outcome(0)

    env, stats, asked = through_a_run(monkeypatch, researched({"revenue": 300, "headquarters": 300}), answer)
    assert asked == [("revenue",)]                                                      # a headquarters lasts a year
    row = env.companies[0]
    assert row["revenue"]["value"] == "$250M" and row["hq_state"] == "CT"
    assert row["research_outcomes"]["_refresh"]["renewed"] == ["revenue"] and "kept" not in row["research_outcomes"]["_refresh"]
    assert len(env.companies) == 1


@pytest.mark.usefixtures("lineage_ok")
@pytest.mark.parametrize("answer", [lambda c: None, lambda c: "request_error", lambda c: 1 / 0])
def test_a_refresh_that_finds_nothing_or_fails_costs_nothing_that_was_stored(monkeypatch, answer):
    before = researched({"revenue": 300})
    env, stats, asked = through_a_run(monkeypatch, before, answer)
    row = env.companies[0]
    assert asked == [("revenue",)] and row["revenue"]["value"] == "$100M"
    assert row["research_outcomes"]["revenue"] == before["revenue"]
    assert stats.enrich_failures == {} and env.pipeline_domains == [["zinnia.com"]]
    assert row["research_outcomes"]["_summary"]["status"] in ("complete", "complete_with_gaps")


@pytest.mark.usefixtures("lineage_ok")
def test_a_company_research_itself_places_elsewhere_does_not_count_toward_the_target(monkeypatch):
    from test_dedupe import _Env
    monkeypatch.setenv("RESEARCH_DISCOVERY_CHECK_HQ", "false")
    env = _Env(monkeypatch, FakeConn())
    env.region_states = {"GA": {"GA"}}
    env.found = [("one.com", "One Works"), ("two.com", "Two Works")]

    async def research_it(company, **_kw):
        company.hq_state = "FL" if company.domain == "one.com" else "GA"

    monkeypatch.setattr(discover, "enrich_company_firmographics", research_it)
    stats = env.run("ga-run", region="GA", limit=2)
    assert (stats.discovery_target, stats.eligible_found, stats.discovery_shortfall) == (2, 1, 1)
    assert {c["domain"] for c in env.companies} == {"one.com", "two.com"}      # its research is kept for its own region
    assert stats.discovery_exhausted                       # it was looked for: replacing is in test_region_replacement.py


def test_the_refresh_can_be_switched_off(monkeypatch):
    from csg import refresh
    monkeypatch.setenv("RESEARCH_REFRESH_OUTDATED", "false")
    company = Company(domain="a.com", research_outcomes=researched({"revenue": 900}))
    assert refresh.begin(company) == () and refresh.pending(company) == ()


def test_the_v2_requests_of_a_refresh_name_only_the_outdated_field(monkeypatch):
    """The real pipeline with a fake model: one read of the pages and one search, both for revenue alone."""
    import test_pipeline_v2 as v2
    from csg import refresh
    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    from csg.discovery import research
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)
    company = Company(domain="northwind.com", name="Northwind", description="Planning software",
                      revenue=ProvenanceValue(value="$10M", source="t"), research_outcomes=researched({"revenue": 300}))
    assert refresh.begin(company) == ("revenue",)
    company, calls = v2.run(monkeypatch, company=company)
    assert [c["search"] for c in calls][:2] == [False, True] and len(calls) <= 3
    for call in calls:
        assert '"revenue"' in call["prompt"] and '"leadership"' not in call["prompt"] and '"industry"' not in call["prompt"]
    refresh.finish(company)
    assert company.revenue.value == "$10M" and company.description == "Planning software"
    assert company.research_outcomes["_refresh"]["renewed"] == []


def test_the_original_pipeline_asks_only_the_stage_that_holds_it(monkeypatch):
    import test_pipeline_v2 as v2
    from csg import refresh
    from csg.discovery import research
    monkeypatch.delenv("RESEARCH_PIPELINE", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("RESEARCH_EMPTY_GROUNDING_RETRIES", "0")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)
    company = Company(domain="northwind.com", name="Northwind", research_outcomes=researched({"revenue": 300}))
    refresh.begin(company)
    company, calls = v2.run(monkeypatch, company=company)
    stages = {m["stage"]: m.get("reused", False) for m in company.research_outcomes["_metrics"]["stage_metrics"]}
    assert stages["financials"] is False and all(reused for stage, reused in stages.items() if stage != "financials")
    assert '"revenue"' in calls[0]["prompt"] and '"funding"' not in calls[0]["prompt"]     # nor the rest of that stage


# --- a required field an earlier run left owing ----------------------------------------------------------

CT_RUN = frozenset({"CT", "NY", "FL"})


def left_out(ungrounded=True, **statuses):
    """What a Georgia run stored for a company headquartered in Connecticut: everything but its last search."""
    from csg.discovery import pipeline_v2, research
    import test_pipeline_v2 as v2
    outcomes = researched()
    for name in ("headquarters", "employee_range", "hiring_trends"):
        outcomes[name]["verification"] = "model_reported"
    outcomes["revenue"] = outcome(5, "searched_but_not_found")
    outcomes["hiring_service_fit"] = {**outcome(5, "found_but_rejected"), "reason": "claim is missing"}
    for name, status in statuses.items():
        outcomes[name] = outcome(5, status)
    corpus = pipeline_v2.build_corpus([v2.page()], total=160_000, per_page=14_000)
    outcomes["_v2"] = {"in_progress": False, "done": ["extract", "search"], "ungrounded": ungrounded, "corpus_sha": corpus.sha,
                       "extracted_at": outcome(5)["checked_at"], "skipped": [{"stage": "recover", "why": "outside_run_states"}]}
    where = ProvenanceValue(value={"city": "Greenwich", "state": "CT", "country": "United States"}, source="model_reported",
                            url="https://northwind.com", confidence="high" if not ungrounded else "low")
    return Company(domain="northwind.com", name="Northwind", description="Planning software", hq_state="CT", headquarters=where,
                   employee_count=ProvenanceValue(value=400, source="model_reported", confidence="low"), research_outcomes=outcomes)


OWED_FIELDS = ("hiring_service_fit", "headquarters", "employee_range", "hiring_trends")


@pytest.fixture
def at_home(monkeypatch):
    from csg.discovery import pipeline_v2, research
    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)
    monkeypatch.setattr(research, "STAGE_RETRIES", 0)
    token = pipeline_v2.RUN_STATES.set(CT_RUN)
    yield monkeypatch
    pipeline_v2.RUN_STATES.reset(token)


def without(company, *names):
    return {k: v for k, v in company.model_dump(mode="json")["research_outcomes"].items() if not k.startswith("_") and k not in names}


def test_the_run_at_home_buys_only_the_one_search_that_was_skipped(at_home):
    import test_pipeline_v2 as v2
    from csg import refresh
    company = left_out()
    before = without(company, *OWED_FIELDS)
    assert refresh.begin(company) == OWED_FIELDS and refresh.missing(company) == OWED_FIELDS
    company, calls = v2.run(at_home, company=company)
    assert [c["search"] for c in calls] == [True]                 # the pages are unchanged and are not read again
    prompt = calls[0]["prompt"]
    assert all(f'"{key}"' in prompt for key in ("headquarters", "hiring_service_fit", "hiring_trends"))
    assert not any(f'"{key}"' in prompt for key in ("revenue", "industry", "description", "services", "leadership", "products"))
    assert "Greenwich" not in prompt                              # the unproven value is not shown to the second search
    refresh.finish(company)
    assert without(company, *OWED_FIELDS) == before               # valid research is untouched, "not found" stays final
    # Nothing better came back: what was held is still held, and still labelled as the model's word.
    assert company.headquarters.value["city"] == "Greenwich" and company.hq_state == "CT" and company.employee_count.value == 400
    assert company.research_outcomes["employee_range"]["verification"] == "model_reported"
    assert company.research_outcomes["hiring_service_fit"]["status"] == "found_but_rejected"
    # It was asked, so no later run asks again.
    assert refresh.begin(company) == ()


def test_an_unproven_second_answer_never_replaces_the_held_one_and_a_proven_one_does():
    from csg import refresh
    for verification, expected in (("model_reported", 400), ("page_verified", 650)):
        company = left_out()
        company.research_outcomes["_refresh"] = {
            "fields": ["employee_range"], "missing": ["employee_range"], "started_at": "2026-12-30T00:00:00+00:00", "whole": {},
            "kept": {"employee_range": {"outcome": dict(company.research_outcomes["employee_range"]),
                                        "values": {"employee_count": company.employee_count.model_dump(mode="json")}}}}
        company.employee_count = ProvenanceValue(value=650, source="s")
        company.research_outcomes["employee_range"] = {**outcome(0), "verification": verification}
        refresh.finish(company)
        assert company.employee_count.value == expected
        assert company.research_outcomes["_refresh"]["renewed"] == ([] if expected == 400 else ["employee_range"])


def test_a_grounded_company_is_asked_only_for_what_is_absent(at_home):
    from csg import refresh
    assert refresh.unfinished(left_out(ungrounded=False)) == ("hiring_service_fit",)
    assert refresh.unfinished(left_out(ungrounded=False, hiring_service_fit="accepted_and_mapped")) == ()
    assert refresh.unfinished(left_out(ungrounded=False, hiring_service_fit="searched_but_not_found")) == ()
    # A headquarters accepted on weak evidence now decides the run it belongs to.
    weak = left_out(ungrounded=False)
    weak.headquarters.confidence = "low"
    assert refresh.unfinished(weak) == ("hiring_service_fit", "headquarters")


def test_nothing_is_bought_away_from_home_or_for_a_company_that_missed_nothing(at_home):
    from csg import refresh
    from csg.discovery import pipeline_v2
    token = pipeline_v2.RUN_STATES.set(frozenset({"GA"}))
    try:
        assert refresh.begin(left_out()) == ()
        assert refresh.unfinished(left_out(), home=True) == OWED_FIELDS      # its own site has just said it is at home
    finally:
        pipeline_v2.RUN_STATES.reset(token)
    whole = left_out()
    whole.research_outcomes["_v2"]["skipped"] = [{"stage": "extract", "why": "pages_unchanged"}]
    assert refresh.begin(whole) == ()
    at_home.setenv("RESEARCH_REFRESH_OUTDATED", "false")
    assert refresh.begin(left_out()) == ()


def test_a_search_that_failed_is_still_owed_and_costs_nothing_that_was_stored(at_home):
    import test_pipeline_v2 as v2
    from csg import refresh
    company = left_out()
    before = without(company)
    refresh.begin(company)
    company, calls = v2.run(at_home, company=company, fail_first_search=True)
    refresh.finish(company, failure="request_error")
    assert len(calls) == 1 and without(company) == before
    assert refresh.begin(company) == OWED_FIELDS                 # the next run at home may finish it


def test_a_search_cut_off_part_way_leaves_the_earlier_record(at_home):
    from csg import refresh
    company = left_out()
    stored_v2 = dict(company.research_outcomes["_v2"])
    refresh.begin(company)
    company.research_outcomes["_v2"] = {"in_progress": True, "done": [], "skipped": [], "pending": []}
    refresh.finish(company, failure="request_error")
    assert company.research_outcomes["_v2"] == stored_v2


def test_outdated_and_owed_fields_are_asked_for_together_and_only_once(at_home):
    import test_pipeline_v2 as v2
    from csg import refresh
    company = left_out()
    company.research_outcomes["industry"] = outcome(300)
    assert refresh.begin(company) == ("industry", *OWED_FIELDS) and refresh.missing(company) == OWED_FIELDS
    company, calls = v2.run(at_home, company=company)
    searches = [c["prompt"] for c in calls if c["search"]]
    assert len(searches) == 2 and [c["search"] for c in calls].count(False) == 1
    assert '"industry"' in searches[0] and '"hiring_trends"' not in searches[0]
    assert '"industry"' not in searches[1] and '"hiring_trends"' in searches[1]


@pytest.mark.usefixtures("lineage_ok")
def test_a_run_of_its_own_region_completes_the_company_in_place(monkeypatch):
    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    outcomes = left_out().research_outcomes

    def answer(company):
        company.research_outcomes["hiring_service_fit"] = outcome(0)
        company.research_outcomes["_v2"] = {**outcomes["_v2"], "done": ["recover"], "skipped": []}

    env, stats, asked = through_a_run(monkeypatch, outcomes, answer)
    assert asked == [OWED_FIELDS] and len(env.companies) == 1
    row = env.companies[0]
    assert row["research_outcomes"]["_refresh"]["renewed"] == ["hiring_service_fit"]
    assert row["hq_state"] == "CT" and row["region"] == "East Coast" and row["description"] == "Insurance platform"
