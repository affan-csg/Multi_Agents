"""Run spending limit, moved and renamed companies, and cheaper discovery."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from csg import aliases, discover, gemini_queue, run_budget, site_screen, usage_tracker
from csg.discovery import pipeline_v2


class Rows:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def select(self, table, **params):
        return self.rows[int(params.get("offset", 0)):][:int(params.get("limit", 1000))]


def test_a_run_past_its_limit_sends_nothing(monkeypatch):
    monkeypatch.setenv(run_budget.ENV_LIMIT, "1.0")
    sent = []
    with run_budget.scope(Rows(), "r1", 3) as budget:
        run_budget.add(0.9)
        with pytest.raises(run_budget.BudgetExceeded):
            gemini_queue.generate_content(lambda: sent.append(1), call_kind="enrich_firmographics")

        async def request():
            sent.append(1)

        with pytest.raises(run_budget.BudgetExceeded):
            asyncio.run(gemini_queue.generate_content_async(request, call_kind="enrich_firmographics"))
    assert not sent and budget.refused == 2
    assert usage_tracker.classify_error(run_budget.BudgetExceeded("x")) == "budget_exhausted"


def test_requests_in_flight_count_against_the_limit(monkeypatch):
    monkeypatch.setenv(run_budget.ENV_LIMIT, "0.7")
    with run_budget.scope(Rows(), "r1", 1):
        with run_budget.reserve("enrich_firmographics"):
            with run_budget.reserve("enrich_firmographics"):
                with pytest.raises(run_budget.BudgetExceeded):
                    with run_budget.reserve("enrich_firmographics"):
                        pass
        with run_budget.reserve("enrich_firmographics"):     # released once finished
            pass


def test_a_restarted_run_keeps_what_it_had_spent(monkeypatch):
    monkeypatch.setenv(run_budget.ENV_LIMIT, "2.0")
    rows = Rows([{"est_cost_usd": 0.5, "grounding_requests": 100}])
    with run_budget.scope(rows, "r1", 1) as budget:
        assert budget.spent == pytest.approx(1.9)
    with run_budget.scope(rows, "r1", 1, resumes=False) as budget:
        assert budget.spent == 0.0


@pytest.mark.parametrize("pipeline", ["", "v2"])
@pytest.mark.parametrize("limit", [None, "", "0", "-1", "lots"])
def test_spending_never_stops_a_run_unless_a_limit_is_set(monkeypatch, pipeline, limit):
    monkeypatch.setenv("RESEARCH_PIPELINE", pipeline)
    monkeypatch.setenv("RESEARCH_MAX_USD_PER_COMPANY", "0.01")    # a company limit sets no run limit
    if limit is None:
        monkeypatch.delenv(run_budget.ENV_LIMIT, raising=False)
    else:
        monkeypatch.setenv(run_budget.ENV_LIMIT, limit)
    sent = []
    with run_budget.scope(Rows([{"est_cost_usd": 10_000.0}]), "r1", 3) as budget:
        run_budget.add(10_000.0)
        gemini_queue.generate_content(lambda: sent.append(1), call_kind="enrich_firmographics")
    assert budget is None and sent


@pytest.mark.parametrize("said", [
    "Polygon.io is Now Massive",
    "We have just renamed Polygon.io to Massive.com, effective today.",
])
def test_a_name_with_a_dot_is_still_a_stated_rename(said):
    assert aliases.rename_statement("polygon.io", "Polygon.io", "massive", f"<p>{said}</p>")


class Site:
    """A fetcher over a fixed set of pages; ``moves`` are permanent redirects."""

    def __init__(self, pages, moves=()):
        self.pages, self.moves = pages, dict(moves)

    async def fetch(self, url, **_):
        hops = []
        if url.rstrip("/") in self.moves:
            target = self.moves[url.rstrip("/")]
            hops, url = [(301, url, target)], target
        body = self.pages.get(url.rstrip("/"))
        return SimpleNamespace(url=url, status=200 if body is not None else 404, body=body or "",
                               error=None, redirects=tuple(hops))


def screened(site, domain, name):
    return asyncio.run(site_screen.screen([SimpleNamespace(domain=domain, name=name)], site))


def test_a_stated_rename_is_kept_and_a_silent_move_is_not():
    moves = {"https://oldco.com": "https://newco.com"}
    renamed = Site({"https://newco.com": "<title>Newco</title> Oldco is now Newco."}, moves)
    silent = Site({"https://newco.com": "<title>Newco</title> Software."}, moves)
    assert screened(renamed, "oldco.com", "Oldco")["oldco.com"].renamed
    move = screened(silent, "oldco.com", "Oldco")["oldco.com"]
    assert (move.target, move.renamed) == ("newco.com", False)


LINKS = "<a href='https://www.northwindretail.com'>Visit</a> <a href='https://northwindmoney.com'>Visit</a>"


@pytest.mark.parametrize("body, expected", [
    ("<title>Northwind Retail and Northwind Money</title> Two separate companies. " + LINKS, "northwindretail.com"),
    ("<title>Northwind Money and Northwind Retail</title>" + LINKS, "northwindmoney.com"),     # the one named first
    ("<title>Northwind</title>" + LINKS, None),                                     # names neither of them
    ("<title>Northwind Retail</title> No link.", None),
    ("<title>Northwind Retail</title>" + LINKS + "<p>" + "Our software plans the week. " * 100, None),  # a real site
    ("<title>Contoso Retail</title><a href='https://contosoretail.com'>Visit</a>", None),       # not its own name
])
def test_a_page_that_only_points_to_the_companies_that_followed_names_the_first(body, expected):
    move = screened(Site({"https://northwind.com": body}), "northwind.com", "Northwind Corporation").get("northwind.com")
    assert (move.target, move.renamed) == (expected, True) if expected else move is None


def test_a_company_that_did_not_move_is_left_alone():
    site = Site({"https://oldco.com": "<title>Oldco</title>"})
    assert screened(site, "oldco.com", "Oldco") == {}
    assert screened(Site({}), "oldco.com", "Oldco") == {}


def test_discovery_is_told_to_search_broadly(monkeypatch):
    assert "at most 12 search queries" in pipeline_v2.discovery_rule()
    monkeypatch.setenv("RESEARCH_V2_DISCOVERY_QUERIES", "8")
    assert "at most 8 search queries" in pipeline_v2.discovery_rule()


def test_leftover_companies_are_reused_only_for_their_own_region():
    company = {"domain": "a.com", "name": "A", "source": "s", "source_url": "https://a.com", "location": "GA",
               "discovered_at": "2026-12-28T00:00:00+00:00"}
    rows = Rows([{"payload": {"region": "TX", "surplus": [dict(company, domain="t.com")]}},
                 {"payload": {"region": "GA", "surplus": [company]}}])
    assert [c.domain for c in discover._surplus_of(discover._last_discovery(rows, "GA"))] == ["a.com"]
    assert discover._surplus_of(discover._last_discovery(rows, "CA")) == []
    assert discover._surplus_of(discover._last_discovery(object(), "GA")) == []


def discovered(domain, location="GA"):
    from csg.discovery.base import CompanyCandidate

    return CompanyCandidate(domain=domain, name=domain.split(".")[0], source="s", source_url=f"https://{domain}",
                            location=location, discovered_at="2026-12-28T00:00:00+00:00")


def search_once(monkeypatch, found, *, limit, moved=None, saved=()):
    """One V2 discovery over an empty database; returns (companies, stats, searches made)."""
    from pg_fake import FakeConn

    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    searches = []

    class Provider:
        async def discover(self, **kwargs):
            searches.append(kwargs)
            return [discovered(d) for d in found]

    async def screen(batch, fetcher=None):
        return moved or {}

    monkeypatch.setattr(site_screen, "screen", screen)
    monkeypatch.setattr(discover, "_surplus_of", lambda _last: list(saved))
    cfg = SimpleNamespace(resolve_region=lambda r: r or "GA", region_states=lambda r: {"GA"})
    stats = discover.DiscoveryStats()
    kept = asyncio.run(discover._discover_candidates(
        Provider(), FakeConn(), cfg, "GA", limit, "r1", stats, None, None, None, None))
    return [c.domain for c in kept], stats, len(searches)


def test_what_a_search_returns_beyond_the_request_is_kept(monkeypatch):
    kept, stats, _ = search_once(monkeypatch, ["a1.com", "b1.com", "c1.com"], limit=2)
    assert kept == ["a1.com", "b1.com"]
    assert [c["domain"] for c in stats.discovery_surplus] == ["c1.com"]


def test_leftovers_can_fill_a_run_without_any_search(monkeypatch):
    saved = [discovered("a1.com"), discovered("away.com", "TX"), discovered("b1.com"), discovered("c1.com")]
    kept, stats, searches = search_once(monkeypatch, [], limit=2, saved=saved)
    assert (kept, searches) == (["a1.com", "b1.com"], 0)
    assert [c["domain"] for c in stats.discovery_surplus] == ["c1.com"]


def test_a_company_that_moved_without_saying_why_is_left_out(monkeypatch):
    moved = {"a1.com": site_screen.Move("big.com", False)}
    kept, stats, _ = search_once(monkeypatch, ["a1.com", "b1.com"], limit=1, moved=moved)
    assert kept == ["b1.com"]
    assert stats.moved_domains == [{"domain": "a1.com", "moved_to": "big.com"}]


def test_a_renamed_company_and_its_new_domain_are_one(monkeypatch):
    moved = {"a1.com": site_screen.Move("newa.com", True, "Newa")}
    kept, _, _ = search_once(monkeypatch, ["a1.com", "newa.com", "b1.com"], limit=2, moved=moved)
    assert kept == ["a1.com", "b1.com"]


def test_a_page_pointing_to_a_stored_company_is_that_company_and_otherwise_stays(monkeypatch):
    from csg.discovery import exclusion

    moved = {"a1.com": site_screen.Move("a1retail.com", True)}
    assert search_once(monkeypatch, ["a1.com", "b1.com"], limit=1, moved=moved)[0] == ["a1.com"]
    stored = {"domain": "a1retail.com", "name": "A1 Retail", "region": "GA", "hq_state": "GA", "status": "scored"}
    monkeypatch.setattr(exclusion.ResearchedIndex, "load", classmethod(
        lambda cls, conn, scope, own=(), *, legacy=False: cls([stored], scope, own, legacy=legacy)))
    kept, stats, _ = search_once(monkeypatch, ["a1.com", "b1.com"], limit=1, moved=moved)
    assert kept == ["b1.com"] and not stats.moved_domains


def test_a_site_that_answers_only_under_www_is_still_read():
    class OnlyWww(Site):
        async def fetch(self, url, **_):
            if "//www." not in url:
                return SimpleNamespace(url=url, status=0, body="", error="transport_error: ConnectError", redirects=())
            return await super().fetch(url)

    body = "<title>Northwind Retail and Northwind Money</title>" + LINKS
    assert screened(OnlyWww({"https://www.northwind.com": body}), "northwind.com", "Northwind")["northwind.com"].target \
        == "northwindretail.com"
    assert screened(OnlyWww({}), "northwind.com", "Northwind") == {}
