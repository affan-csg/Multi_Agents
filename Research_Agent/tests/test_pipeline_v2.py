"""Read first, search second (RESEARCH_PIPELINE=v2). No network or model."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from google.genai import types

from csg import claim_matching, recovery
from csg.discovery import pipeline_v2, research
from csg.models import Company
from csg.usage_tracker import spend_meter, track

ABOUT = "https://northwind.com/about"
SENTENCE = "Northwind is headquartered in Austin, United States."
FILLER = " ".join(f"Northwind workflow module {n} helps operations teams plan their week." for n in range(40))
HQ = {"headquarters": {"city": "Austin", "country": "United States"}, "headquarters_source_url": ABOUT,
      "headquarters_excerpt": SENTENCE}


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ("RESEARCH_MAX_USD_PER_COMPANY", "RESEARCH_V2_MAX_REQUESTS", "RESEARCH_GEMINI_FLEX",
                 "RESEARCH_GEMINI_THINKING_LEVEL", "RESEARCH_OPT_LOW_THINKING", "RESEARCH_OPT_OUTPUT_LIMIT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)


def page(text: str = SENTENCE, url: str = ABOUT):
    body = "".join(f"<p>{p}</p>" for p in (text, FILLER))
    return claim_matching.read_document(url, f"<html><body><h1>Northwind</h1>{body}</body></html>")


def run(monkeypatch, *, extraction: dict | None = None, searches: dict | None = None, documents=None,
        company: Company | None = None, queries: int = 3, fail_first_search: bool = False):
    """Research one company with a fake model. Returns the company and every request made."""
    calls: list[dict] = []

    class Models:
        @staticmethod
        def generate_content(**kwargs):
            config = kwargs.get("config") or {}
            searching = bool(config.get("tools"))
            calls.append({"search": searching, "prompt": kwargs.get("contents"), "config": config})
            if searching and fail_first_search and sum(c["search"] for c in calls) == 1:
                raise ValueError("bad request")
            answer = (searches if searching else extraction) or {}
            candidate = {"content": {"role": "model", "parts": [{"text": json.dumps(answer)}]},
                         "finish_reason": "STOP"}
            if searching:
                candidate["grounding_metadata"] = {"web_search_queries": ["q"] * queries}
            return types.GenerateContentResponse.model_validate({
                "candidates": [candidate],
                "usage_metadata": {"prompt_token_count": 1000, "candidates_token_count": 1000}})

    class Client:
        models = Models()

        def close(self):
            pass

    pages = [page()] if documents is None else documents

    async def own_site(_company):
        return pages

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: Client())
    monkeypatch.setattr(research, "_read_own_site", own_site)
    company = company or Company(domain="northwind.com", name="Northwind")
    failure = asyncio.run(research.enrich_company_firmographics(company))
    assert (failure is not None) is fail_first_search
    assert not recovery.holding()
    return company, calls


def field(company, name="headquarters") -> dict:
    return company.research_outcomes.get(name) or {}


# --- the shape of a run -------------------------------------------------------------------------

def test_the_site_is_read_without_search_and_a_stated_value_is_page_verified(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ)
    first = calls[0]
    assert not first["search"]
    assert first["config"]["thinking_config"] == {"thinking_level": "LOW"}
    assert first["config"]["response_mime_type"] == "application/json"
    assert "=== PAGE 1: " + ABOUT in first["prompt"]
    types.GenerateContentConfig.model_validate(first["config"])
    assert (field(company)["status"], field(company)["verification"]) == ("accepted_and_mapped", "page_verified")
    assert company.headquarters.value["city"] == "Austin"
    assert [c["search"] for c in calls[1:]] == [True]      # one search, nothing repeated
    assert "_v2" in company.research_outcomes and company.research_outcomes["_v2"]["in_progress"] is False


def test_a_verified_field_is_not_searched_for_again(monkeypatch):
    _company, calls = run(monkeypatch, extraction=HQ)
    asked = calls[1]["prompt"].split("Research and return ONLY these fields:")[1].split(".")[0]
    assert "headquarters" not in asked and "revenue" in asked


def test_a_value_no_page_states_is_searched_and_stays_unverified(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ, documents=[page("Northwind sells tea.")])
    asked = calls[1]["prompt"].split("Research and return ONLY these fields:")[1].split(".")[0]
    assert "headquarters" in asked
    assert (field(company)["status"], field(company)["verification"]) == ("accepted_and_mapped", "model_reported")


def test_a_value_the_page_contradicts_is_not_accepted(monkeypatch):
    company, _calls = run(monkeypatch, extraction=HQ,
                          documents=[page("Northwind is headquartered in Dallas, United States.")])
    assert field(company).get("status") != "accepted_and_mapped"


def test_an_unreadable_site_gets_two_searches_and_no_extraction(monkeypatch):
    company, calls = run(monkeypatch, documents=[])
    assert len(calls) == 2 and all(c["search"] for c in calls)      # identity and financials, then the rest
    assert {"stage": "extract", "why": "site_unreadable"} in company.research_outcomes["_v2"]["skipped"]


def test_what_a_search_did_not_find_is_not_searched_again(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ)
    assert len(calls) == 2
    assert field(company, "revenue")["status"] == "searched_but_not_found"
    assert pipeline_v2.recovery_fields(company) == ()


def test_recovery_asks_again_only_for_what_a_failed_search_lost(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ, fail_first_search=True)
    recovery_prompts = [c["prompt"] for c in calls[2:]]
    assert len(recovery_prompts) == 1
    asked = recovery_prompts[0].split("Research and return ONLY these fields:")[1].split(".")[0]
    assert "headquarters" not in asked and "revenue" in asked
    assert "at most 6 search queries" in recovery_prompts[0]
    assert set(pipeline_v2.recovery_fields(company)) <= set(pipeline_v2.CRITICAL_FIELDS)


# --- cost limits --------------------------------------------------------------------------------

def test_there_is_no_dollar_cap_by_default(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ, queries=100_000)
    assert len(calls) > 1
    assert "cost_cap" not in {s["why"] for s in company.research_outcomes["_v2"]["skipped"]}


def test_no_request_is_started_after_the_dollar_cap(monkeypatch):
    monkeypatch.setenv("RESEARCH_MAX_USD_PER_COMPANY", "0.001")
    company, calls = run(monkeypatch, extraction=HQ)
    assert len(calls) == 1
    state = company.research_outcomes["_v2"]
    assert {s["why"] for s in state["skipped"]} == {"cost_cap"}
    assert state["spent_usd"] == pytest.approx(1000 * 1.5e-6 + 1000 * 7.5e-6)
    # Never asked, so never recorded as searched for and not found.
    assert not [f for f, o in company.research_outcomes.items()
                if isinstance(o, dict) and o.get("status") == "searched_but_not_found"]
    assert field(company)["verification"] == "page_verified"


def test_the_request_cap(monkeypatch):
    monkeypatch.setenv("RESEARCH_V2_MAX_REQUESTS", "2")
    company, calls = run(monkeypatch, extraction=HQ, fail_first_search=True)
    assert len(calls) == 2
    assert {s["why"] for s in company.research_outcomes["_v2"]["skipped"]} == {"request_cap"}


def test_search_queries_count_toward_the_spend(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ, queries=10)
    searches = sum(c["search"] for c in calls)
    state = company.research_outcomes["_v2"]
    assert state["search_queries"] == 10 * searches
    assert state["spent_usd"] == pytest.approx(len(calls) * 0.009 + searches * 10 * 0.014)


def test_the_spend_meter_only_counts_inside_its_block():
    with spend_meter() as spend:
        with track("gemini", "enrich_firmographics", model="gemini-3.8-flash"):
            pass
    with track("gemini", "enrich_firmographics", model="gemini-3.8-flash"):
        pass
    assert spend.requests == 1


# --- reuse and restarts -------------------------------------------------------------------------

def test_unchanged_pages_are_not_extracted_twice(monkeypatch):
    company, _calls = run(monkeypatch, extraction=HQ)
    company, calls = run(monkeypatch, extraction=HQ, company=company)
    assert all(c["search"] for c in calls)
    assert {"stage": "extract", "why": "pages_unchanged"} in company.research_outcomes["_v2"]["skipped"]
    assert field(company)["verification"] == "page_verified"


def test_a_restarted_run_does_not_pay_for_a_finished_request(monkeypatch):
    company = Company(domain="northwind.com", name="Northwind")
    saved: dict = {}

    def checkpoint(stage, _reason):
        if stage == "extract":
            saved.update(company.model_dump(mode="json"))

    calls: list[bool] = []

    class Models:
        @staticmethod
        def generate_content(**kwargs):
            searching = bool(kwargs["config"].get("tools"))
            calls.append(searching)
            answer = {} if searching else {"legal_name": "Northwind Traders", "legal_name_source_url": ABOUT,
                                           "legal_name_excerpt": "Northwind Traders"}
            return types.GenerateContentResponse.model_validate({"candidates": [{
                "content": {"role": "model", "parts": [{"text": json.dumps(answer)}]}, "finish_reason": "STOP"}]})

    class Client:
        models = Models()

        def close(self):
            pass

    async def own_site(_company):
        return [page()]

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: Client())
    monkeypatch.setattr(research, "_read_own_site", own_site)
    asyncio.run(research.enrich_company_firmographics(company, stage_callback=checkpoint))
    assert saved["research_outcomes"]["_v2"]["in_progress"] is True

    restored = Company.model_validate(saved)
    calls.clear()
    asyncio.run(research.enrich_company_firmographics(restored))
    assert all(calls)                                       # no second extraction
    assert field(restored, "legal_name").get("verification") == "model_reported"   # the paid answer is kept
    assert "pending" not in restored.research_outcomes["_v2"]


@pytest.mark.parametrize("field_name, age, fresh", [
    ("headquarters", 300, True), ("headquarters", 400, False), ("revenue", 100, True),
    ("revenue", 200, False), ("recent_news", 60, True), ("recent_news", 120, False)])
def test_how_long_an_accepted_value_is_reused(field_name, age, fresh):
    company = Company(domain="northwind.com")
    company.research_outcomes[field_name] = {
        "status": "accepted_and_mapped",
        "checked_at": (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()}
    assert pipeline_v2.settled(company, field_name) is fresh


def test_openings_are_left_to_job_discovery_when_the_site_has_a_careers_page():
    company = Company(domain="northwind.com")
    fields = pipeline_v2.all_fields()
    assert "open_roles" not in pipeline_v2.search_fields(company, fields, 99, has_careers_page=True)
    assert "open_roles" in pipeline_v2.search_fields(company, fields, 99)
    assert pipeline_v2.search_fields(company, fields, 6) == pipeline_v2.CRITICAL_FIELDS


# --- the corpus and the request options ---------------------------------------------------------

def test_the_corpus_puts_useful_pages_first_repeats_nothing_and_is_capped():
    documents = [page("Read our blog.", "https://northwind.com/blog/x"),
                 page("Meet the team.", "https://northwind.com/team"),
                 page("Welcome.", "https://northwind.com/")]
    corpus = pipeline_v2.build_corpus(documents, total=100_000, per_page=100_000)
    assert corpus.urls[:2] == ("https://northwind.com/", "https://northwind.com/team")
    assert corpus.text.count("workflow module 7 ") == 1
    small = pipeline_v2.build_corpus(documents, total=300, per_page=200)
    assert len(small.text) < 700 and not small.readable
    assert pipeline_v2.build_corpus([], total=10, per_page=10).urls == ()


def test_off_by_default_the_request_is_unchanged(monkeypatch):
    monkeypatch.delenv("RESEARCH_PIPELINE")
    assert not pipeline_v2.enabled()
    assert research._request_config() == {"temperature": 0.1, "tools": [{"google_search": {}}]}
    company, calls = run(monkeypatch, extraction=HQ, searches=HQ)
    assert all(c["search"] for c in calls) and "_v2" not in company.research_outcomes


def test_flex_is_requested_only_when_switched_on(monkeypatch):
    assert "http_options" not in research._request_config()
    monkeypatch.setenv("RESEARCH_GEMINI_FLEX", "true")
    config = research._request_config()
    assert config["http_options"]["headers"]["X-Vertex-AI-LLM-Shared-Request-Type"] == "flex"
    types.GenerateContentConfig.model_validate(config)


def test_the_harness_arm_switches_on_only_the_new_pipeline():
    from test_cost_controls import harness

    on = {k: v for k, v in harness().arm_environment("v2", "").items() if v}
    assert on == {"RESEARCH_PIPELINE": "v2"}


def test_what_the_pages_leave_out_is_not_a_faulty_response(monkeypatch):
    monkeypatch.setenv("RESEARCH_V2_MAX_REQUESTS", "1")      # the extraction alone
    company, _calls = run(monkeypatch, extraction=HQ)
    assert not (company.research_outcomes.get("_missing_response_fields") or {}).get("missing")
    assert "response_schema" not in (company.research_outcomes["_summary"].get("blocking_fields") or {})
