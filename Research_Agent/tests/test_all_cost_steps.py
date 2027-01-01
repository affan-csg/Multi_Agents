"""All seven cost switches, the hybrid and the headquarters check in one run, from finding the companies to the Usage
page. Invented companies, no network, no model: fakes answer Serper, Exa and Gemini, everything between them is real."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from google.genai import types

from csg import (api, citations, claim_matching, discover, flex, hq_lookup, hq_screen, leadership_check as lc, pipeline,
                 search_provider as sp, site_answers, usage_export, usage_tracker)
from csg.config import load_config
from csg.discovery import research, serper_search as ss
from csg.discovery.web_search import WebSearchProvider
from jobweb import Conn
from test_ats_failure_classification import Web
from test_region_replacement import go, world  # noqa: F401

SEVEN = {flex.FLEX_SWITCH: "true", flex.FLEX_STAGES: "discovery,qualify", "RESEARCH_V2_LEGAL_PAGE_CHARS": "2000",
         lc.SWITCH: "true", lc.SECOND_SEARCH: "true", citations.SWITCH: "true", site_answers.SWITCH: "true",
         ss.SWITCH: "serper"}
SETUP = {"RESEARCH_PIPELINE": "v2", "GEMINI_API_KEY": "k", sp.SWITCH: "hybrid", sp.PERMISSION: "exa,serper",
         "EXA_API_KEY": "e", "SERPER_API_KEY": "s", hq_screen.SWITCH: "true", "RESEARCH_REGROUND": "false"}
# name -> (tier it is scored in, what the results say of it)
COMPANIES = {"one": ("B", "is headquartered in Atlanta, GA. It makes One Tracker."),
             "two": ("D", "is headquartered in Atlanta, GA. It makes Two Tracker."),
             "three": ("B", "is headquartered in Denver, CO. It makes Three Tracker."),
             "four": ("B", "is an IT consulting firm headquartered in Atlanta, GA.")}
NAMES = {"one": "One Works", "two": "Two Works", "three": "Three Works", "four": "Four Works"}


class Services:
    """Serper, Exa and Gemini, and every request each one got."""

    def __init__(self, monkeypatch):
        self.searches: list[tuple[str, str]] = []
        self.asked: list[dict] = []
        monkeypatch.setattr(sp, "new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.search)))
        monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: self)
        self.models = self

    def close(self):
        pass

    # --- searches ---
    def search(self, request):
        exa, body = request.url.host.endswith("exa.ai"), json.loads(request.content)
        query = body.get("query") or body["q"]
        self.searches.append(("exa" if exa else "serper", query))
        mine = next((k for k, n in NAMES.items() if n.lower() in query.lower()), None)
        if mine is None:            # a search for companies: a posting for each, on a board
            rows = [(f"https://news.example.org/{k}", f"{n} is hiring", "engineers in Atlanta") for k, n in NAMES.items()]
        elif "COO president" in query:
            rows = [(f"https://{mine}.com/managers", f"{NAMES[mine]} managers",
                     f"Lee Park is Chief Technology Officer of {NAMES[mine]}.")]
        else:
            rows = [(f"https://{mine}.com/team", f"About {NAMES[mine]}",
                     f"{NAMES[mine]} {COMPANIES[mine][1]} Dana Fox is Chief Financial Officer of {NAMES[mine]}. "
                     f"{NAMES[mine]} has 250 employees.")]
            if query.endswith("official website headquarters"):
                rows.append((f"https://{mine}.com/careers", f"Careers at {NAMES[mine]}", "Join us"))
        if exa:
            return httpx.Response(200, json={"results": [
                {"url": u, "title": t, "text": x, "highlights": [x]} for u, t, x in rows], "costDollars": {"total": 0.007}})
        return httpx.Response(200, json={"credits": 1, "organic": [{"link": u, "title": t, "snippet": x} for u, t, x in rows]})

    # --- Gemini ---
    def generate_content(self, **kwargs):
        prompt, config = kwargs["contents"], kwargs.get("config") or {}
        is_flex = bool((config.get("http_options") or {}).get("headers"))
        self.asked.append({"prompt": prompt, "google": bool(config.get("tools")), "flex": is_flex})
        if prompt.startswith("You list companies"):
            said = {"companies": [{"n": int(n), "name": NAMES[k], "kind": "own"} for n, k in
                                  re.findall(r"^(\d+)\. https://news\.example\.org/(\w+)$", prompt, re.M)]}
        elif "RESULTS\n" in prompt or prompt.startswith("You list who leads"):
            said = {"leadership": [
                {"name": who, "title": title, "source_url": n, "excerpt": f"{who} is {title}"}
                for who, title, page in (("Dana Fox", "Chief Financial Officer", "team"),
                                         ("Lee Park", "Chief Technology Officer", "managers"))
                if (n := self.cite(prompt, page))]}
        else:
            said = {}
        return types.GenerateContentResponse.model_validate({
            "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(said)}]}, "finish_reason": "STOP"}],
            "usage_metadata": {"prompt_token_count": 1000, "candidates_token_count": 100,
                               **({"traffic_type": "ON_DEMAND_FLEX"} if is_flex else {})}})

    def cite(self, prompt, page):
        """How an answer cites the result at ``/page``: by its number with step 4, else by its address."""
        hit = re.search(rf"=== RESULT (\d+): (https://\w+\.com/{page}) ===", prompt)
        return (int(hit[1]) if citations.enabled() else hit[2]) if hit else None


@pytest.fixture
def run_all(world, monkeypatch, isolated_usage_rows):  # noqa: F811
    """A whole run: real discovery, headquarters check, research, scoring step and usage rows."""
    def start(limit, *, run_id, environment=SEVEN):
        for name in SEVEN:
            monkeypatch.delenv(name, raising=False)
        for name, value in {**SETUP, **environment}.items():
            monkeypatch.setenv(name, value)
        fake, cfg = Services(monkeypatch), load_config()
        cfg.raw["page_confirmation"] = {"enabled": False}
        world.cfg = cfg
        real_provider = ss.SerperDiscovery.__init__
        monkeypatch.setattr(ss.SerperDiscovery, "__init__", lambda self, **k: real_provider(self, **{**k, "cfg": load_config()}))
        monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)

        async def no_site(_candidates, _scope, **_kw):
            return {}

        async def own_site(company):
            page = f"<html><body><h1>{company.name}</h1><p>{' '.join(['Our tracker helps teams plan the week.'] * 40)}</p></body></html>"
            return [claim_matching.read_document(f"https://{company.domain}/about", page)]

        monkeypatch.setattr(hq_screen, "screen", no_site)
        monkeypatch.setattr(research, "_read_own_site", own_site)
        monkeypatch.setattr(discover, "enrich_company_firmographics", REAL_ENRICH)
        monkeypatch.setattr(pipeline, "Fetcher", lambda **_kw: Web(pages={}, posts={}))
        monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
        monkeypatch.setattr(pipeline, "evaluate", lambda cfg_, company, *rest: REAL_EVALUATE(
            cfg_, company, *rest).model_copy(update={"tier": COMPANIES[company.domain.split(".")[0]][0]}))
        kept = {}

        async def score(cfg_, companies, conn, rid, **kw):
            kept.update({c.domain: c for c in companies})
            return await REAL_PIPELINE(cfg_, companies, Conn(), rid, leaders=kw["leaders"])

        monkeypatch.setattr(discover.pipeline, "run", score)
        stats = go(world, limit, run_id=run_id)
        assert usage_tracker.flush()
        rows = [r for r in isolated_usage_rows if r.get("run_id") == run_id]
        return stats, kept, fake, rows

    return start


REAL_ENRICH, REAL_PIPELINE, REAL_EVALUATE = discover.enrich_company_firmographics, pipeline.run, pipeline.evaluate


def people(company):
    from csg import decision_makers
    return {name for name, _title, _url in decision_makers.held(company)}


def test_a_run_with_every_step_on(run_all, monkeypatch):
    stats, kept, fake, rows = run_all(2, run_id="disc-all-seven")
    # Discovery: the consultancy and the company elsewhere are left out, and say so; Google is never asked.
    assert set(kept) == {"one.com", "two.com"} and stats.discovery_stop_reason == "target_reached"
    assert stats.discovery_search["left_out_it_services"] == 1 == stats.as_dict()["discovery_search"]["left_out_it_services"]
    assert not any(a["google"] for a in fake.asked)
    # Research: the second leader search is made for the Tier B company alone, and only it gets the second reading.
    later = [q for by, q in fake.searches if "COO president" in q]
    assert len(later) == 1 and "One Works" in later[0]
    assert people(kept["one.com"]) == {"Dana Fox", "Lee Park"} and people(kept["two.com"]) == {"Dana Fox"}
    assert lc.record(kept["one.com"])["searches_made"] == 1 and lc.record(kept["two.com"])["searches_not_made"] == 1
    # Evidence: numbers were turned back into the addresses the searches returned.
    for company in kept.values():
        cited = {e["source_url"] for e in company.research_evidence if e.get("field") == "leadership"}
        assert cited and all(str(u).startswith(f"https://{company.domain}/") for u in cited)
    # Flex: every model request of the run.
    assert all(a["flex"] for a in fake.asked)


def test_the_usage_page_adds_up_every_request_of_it(run_all, monkeypatch):
    _stats, kept, fake, rows = run_all(2, run_id="disc-all-usage")
    searches = {name: sum(by == name for by, _q in fake.searches) for name in ("serper", "exa")}
    assert {p: sum(r["provider"] == p for r in rows) for p in ("serper", "exa", "gemini")} == {
        **searches, "gemini": len(fake.asked)}
    for n, r in enumerate(rows):
        r.setdefault("created_at", "2027-01-01T10:00:00+00:00")
    monkeypatch.setattr(api, "_usage_rows_for_window", lambda *_a: ([dict(r) for r in rows], None))
    page = api.get_usage(run_id="disc-all-usage", group_by="stage")
    flex_request = (1000 * 1.5 + 100 * 7.5) / 1e6 / 2
    expected = {"gemini": flex_request * len(fake.asked), "google_search": 0,
                "exa": 0.007 * searches["exa"], "serper": 0.001 * searches["serper"]}
    assert {k: page["services"][k]["cost_usd"] for k in expected} == pytest.approx(expected)
    assert page["services"]["total"]["cost_usd"] == pytest.approx(sum(expected.values()))
    stages = {b["group"]: b for b in page["breakdown"]}
    assert sum(b["est_cost_usd"] + b["exa_cost_usd"] + b["serper_cost_usd"] for b in stages.values()) == pytest.approx(
        sum(expected.values()))
    assert stages["discovery"]["serper_searches"] >= 20 and stages["discovery"]["est_cost_usd"] > 0
    # What each company carries for itself is what its own rows add up to.
    for domain, company in kept.items():
        own = sum(r["est_cost_usd"] or 0 for r in rows if r.get("domain") == domain and r["stage"] != hq_lookup.STAGE)
        assert company.research_outcomes["_v2"]["spent_usd"] == pytest.approx(own, abs=1e-5)


def test_with_every_switch_off_none_of_it_happens(run_all, monkeypatch):
    async def google(self, region, limit=100, *, round_index=0, exclude=None):
        return [ss.CompanyCandidate(domain=f"{n}.com", name=NAMES[n], source=self.name, location=region,
                                    headquarters="Atlanta, GA", discovered_at="2027-01-01T00:00:00Z") for n in ("one", "two")]

    monkeypatch.setattr(discover, "WebSearchProvider", WebSearchProvider)
    monkeypatch.setattr(WebSearchProvider, "discover", google)
    stats, kept, fake, rows = run_all(2, run_id="disc-none", environment={})
    assert stats.discovery_search is None and "discovery_search" not in stats.as_dict()
    assert sum("COO president" in q for _by, q in fake.searches) == 2 and not any(a["flex"] for a in fake.asked)
    assert all(people(c) == {"Dana Fox", "Lee Park"} and not lc.record(c) for c in kept.values())
    assert not any(r["stage"] == "discovery" for r in rows)
