"""The optional Gemini cost controls: each is off unless switched on, each works
alone, and none lets an answer count for more than it did. No network or model."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
from google.genai import types

from csg import claim_matching, cost_controls
from csg.config import load_config
from csg.discovery import research, web_search
from csg.models import Company

ABOUT = "https://northwind.com/about"
SENTENCE = "Northwind is headquartered in Austin, United States."
HQ = {"headquarters": {"city": "Austin", "country": "United States"}, "headquarters_source_url": ABOUT,
      "headquarters_excerpt": SENTENCE}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in (*cost_controls.FLAGS, "RESEARCH_SEARCH_BUDGETS", "RESEARCH_MAX_OUTPUT_TOKENS",
                 "RESEARCH_GEMINI_THINKING_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)


def reply(answer: dict) -> types.GenerateContentResponse:
    """A reply that searched but returned no sources: the shape that is asked again."""
    return types.GenerateContentResponse.model_validate({"candidates": [{
        "content": {"role": "model", "parts": [{"text": json.dumps(answer)}]}, "finish_reason": "STOP",
        "grounding_metadata": {"web_search_queries": ["northwind"]}}]})


def page(text: str = SENTENCE):
    return claim_matching.read_document(ABOUT, f"<html><body><h1>Northwind</h1><p>{text}</p></body></html>")


def research_identity(monkeypatch, answer: dict, *, site_text: str | None):
    """Run research; returns the company, the identity request count and every request's config."""
    asked, configs, first = {"identity": 0}, [], []

    class Models:
        @staticmethod
        def generate_content(**kwargs):
            question = str(kwargs.get("contents"))
            configs.append((question, kwargs.get("config")))
            first[:] = first or [question]
            if question == first[0]:
                asked["identity"] += 1
                return reply(answer)
            return reply({})

    class Client:
        models = Models()

        def close(self):
            pass

    async def own_site(_company):
        return [page(site_text)] if site_text else []

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: Client())
    monkeypatch.setattr(research, "_read_own_site", own_site)
    monkeypatch.setattr(research, "SITE_FIRST", True)   # off by default in the test suite
    company = Company(domain="northwind.com", name="Northwind")
    asyncio.run(research.enrich_company_firmographics(company))
    return company, asked["identity"], configs


def states(company, data, documents, fields=("headquarters",), core=("headquarters",), monkeypatch=None):
    monkeypatch.setitem(cost_controls.CORE_STAGE_FIELDS, "identity", core)
    return cost_controls.own_site_states_answer(company, "identity", fields, data, {}, documents)


# --- everything off -----------------------------------------------------------------------------

def test_with_every_flag_off_the_request_is_unchanged():
    assert research._request_config() == {"temperature": 0.1, "tools": [{"google_search": {}}]}
    assert cost_controls.active() == []
    assert cost_controls.search_budget_rule("identity") == ""
    assert cost_controls.discovery_query_size(20, 15) == 15
    assert cost_controls.max_output_tokens() is None


@pytest.mark.parametrize("flag", cost_controls.FLAGS)
def test_each_flag_switches_on_alone(monkeypatch, flag):
    monkeypatch.setenv(flag, "true")
    assert cost_controls.active() == [flag]


# --- low thinking and the output ceiling --------------------------------------------------------

def test_low_thinking_and_an_explicit_level_wins(monkeypatch):
    monkeypatch.setenv(cost_controls.LOW_THINKING, "true")
    assert research._request_config()["thinking_config"] == {"thinking_level": "LOW"}
    monkeypatch.setenv("RESEARCH_GEMINI_THINKING_LEVEL", "medium")
    assert research._request_config()["thinking_config"] == {"thinking_level": "MEDIUM"}


def test_the_output_ceiling(monkeypatch):
    monkeypatch.setenv(cost_controls.OUTPUT_LIMIT, "true")
    assert research._request_config()["max_output_tokens"] == 40_000
    monkeypatch.setenv("RESEARCH_MAX_OUTPUT_TOKENS", "not a number")
    assert research._request_config()["max_output_tokens"] == 40_000
    monkeypatch.setenv("RESEARCH_MAX_OUTPUT_TOKENS", "50000")
    assert research._request_config()["max_output_tokens"] == 50_000
    # The request the SDK is given must be valid.
    types.GenerateContentConfig.model_validate(research._request_config())


# --- search budgets -----------------------------------------------------------------------------

def test_budgets_are_per_stage_and_can_be_overridden(monkeypatch):
    monkeypatch.setenv(cost_controls.SEARCH_BUDGET, "true")
    assert "at most 10 search queries" in cost_controls.search_budget_rule("identity")
    assert "at most 14 search queries" in cost_controls.search_budget_rule("profile")
    monkeypatch.setenv("RESEARCH_SEARCH_BUDGETS", "profile=6, identity=oops")
    assert "at most 6 search queries" in cost_controls.search_budget_rule("profile")
    assert "at most 10 search queries" in cost_controls.search_budget_rule("identity")


@pytest.mark.parametrize("on", [False, True])
def test_the_budget_reaches_the_research_prompt_only_when_on(monkeypatch, on):
    if on:
        monkeypatch.setenv(cost_controls.SEARCH_BUDGET, "true")
    _company, _asked, configs = research_identity(monkeypatch, HQ, site_text=None)
    assert ("SEARCH BUDGET" in configs[0][0]) is on


# --- discovery ----------------------------------------------------------------------------------

def test_one_discovery_query_asks_for_enough_when_on(monkeypatch):
    cfg = load_config()
    standard = web_search.build_discovery_prompts(cfg, cfg.resolve_region("GA"), 20)
    assert "List 15 " in standard[0]
    monkeypatch.setenv(cost_controls.DISCOVERY_ON_DEMAND, "true")
    assert "List 25 " in web_search.build_discovery_prompts(cfg, cfg.resolve_region("GA"), 20)[0]
    assert cost_controls.discovery_query_size(500, 255) == 255   # never fewer than before


@pytest.mark.parametrize("returned, calls", [(20, 1), (8, 2)])
def test_the_second_discovery_query_runs_only_when_the_first_is_short(monkeypatch, returned, calls):
    monkeypatch.setenv(cost_controls.DISCOVERY_ON_DEMAND, "true")
    made = []

    async def no_wait(_seconds):
        return None

    class Response:
        def __init__(self):
            self.text = json.dumps([{"name": f"C{len(made)}{i}", "domain": f"c{len(made)}x{i}.com"}
                                    for i in range(returned)])

    def generate(self, prompt):
        made.append(prompt)
        return Response()

    monkeypatch.setattr(web_search.WebSearchProvider, "_generate", generate)
    monkeypatch.setattr(web_search.asyncio, "sleep", no_wait)
    provider = web_search.WebSearchProvider(fetcher=None, api_key="k", cfg=load_config())
    asyncio.run(provider.discover(region="GA", limit=20))
    assert len(made) == calls


# --- not repeating a request the company's own site already answers ------------------------------

def test_the_site_must_state_every_value(monkeypatch):
    company = Company(domain="northwind.com", name="Northwind")
    assert states(company, HQ, [page()], monkeypatch=monkeypatch) == ("headquarters",)
    elsewhere = [page("Northwind is headquartered in Dallas, United States.")]
    assert states(company, HQ, elsewhere, monkeypatch=monkeypatch) == ()
    assert states(company, HQ, [], monkeypatch=monkeypatch) == ()
    assert company.research_outcomes == {}   # reads only


def test_a_missing_core_field_or_an_unconfirmable_value_means_ask_again(monkeypatch):
    company = Company(domain="northwind.com", name="Northwind")
    assert states(company, HQ, [page()], core=("headquarters", "industry"), monkeypatch=monkeypatch) == ()
    more = {**HQ, "legal_name": "Northwind Traders Inc.", "legal_name_source_url": ABOUT}
    assert states(company, more, [page()], fields=("headquarters", "legal_name"),
                  monkeypatch=monkeypatch) == ()


@pytest.mark.parametrize("on, expected", [(False, 2), (True, 1)])
def test_skipping_the_repeat_leaves_the_value_verified_on_the_companys_page(monkeypatch, on, expected):
    monkeypatch.setitem(cost_controls.CORE_STAGE_FIELDS, "identity", ("headquarters",))
    if on:
        monkeypatch.setenv(cost_controls.SKIP_REASK, "true")
    company, asked, _configs = research_identity(monkeypatch, HQ, site_text=SENTENCE)
    assert asked == expected
    if on:
        outcome = company.research_outcomes["headquarters"]
        assert outcome["status"] == "accepted_and_mapped"
        assert outcome["verification"] == "page_verified"


def test_the_repeat_still_happens_when_the_site_does_not_say_it(monkeypatch):
    monkeypatch.setitem(cost_controls.CORE_STAGE_FIELDS, "identity", ("headquarters",))
    monkeypatch.setenv(cost_controls.SKIP_REASK, "true")
    _company, asked, _configs = research_identity(monkeypatch, HQ, site_text="Northwind sells tea.")
    assert asked == 2


# --- the A/B harness -----------------------------------------------------------------------------

def harness():
    path = Path(__file__).resolve().parents[1] / "scripts" / "ab_cost_controls.py"
    spec = importlib.util.spec_from_file_location("ab_cost_controls", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_harness_arms_and_dry_run(capsys, monkeypatch):
    ab = harness()
    assert set(ab.arm_environment("control", "").values()) == {""}
    combined = ab.arm_environment("optimized", "")
    assert combined[cost_controls.PAGE_FIRST] == "true" and not combined[cost_controls.LOW_THINKING]
    medium = ab.arm_environment("medium_thinking", "")
    assert {k: v for k, v in medium.items() if v} == {"RESEARCH_GEMINI_THINKING_LEVEL": "medium"}
    assert ab.arm_environment("custom", "low_thinking")[cost_controls.LOW_THINKING] == "true"
    with pytest.raises(SystemExit):
        ab.arm_environment("custom", "nonsense")
    monkeypatch.setattr("sys.argv", ["x", "run", "--domain", "a.com", "--name", "A", "--arm", "optimized"])
    ab.main()
    assert "nothing spent" in capsys.readouterr().out


def test_harness_counts_model_reported_as_unsupported():
    fields = {"a": {"status": "accepted_and_mapped", "verification": "page_verified"},
              "b": {"status": "accepted_and_mapped", "verification": "model_reported"},
              "c": {"status": "found_but_rejected"}}
    assert harness().supported(fields) == {"a"}


def test_harness_paces_itself_without_the_database(monkeypatch):
    from csg import gemini_queue

    monkeypatch.setattr(gemini_queue, "_reserve", gemini_queue._reserve)   # restored afterwards
    monkeypatch.setattr(gemini_queue, "_record", gemini_queue._record)
    harness()._local_pacing(spacing=30)
    assert gemini_queue._reserve()["wait_seconds"] == 0
    assert 0 < gemini_queue._reserve()["wait_seconds"] <= 30
    assert gemini_queue._record(True)
