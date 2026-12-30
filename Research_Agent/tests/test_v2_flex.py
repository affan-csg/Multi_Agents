"""The read-first pipeline with Flex PayGo switched on (RESEARCH_PIPELINE=v2 + RESEARCH_GEMINI_FLEX): research,
a refresh of stored research, the search a run left owing, and a request Google ends itself. No network or model."""

from __future__ import annotations

import pytest

from csg import refresh
from csg.discovery import pipeline_v2, research

import test_deadline_retry as retry
import test_discovery_geography as geography
from test_deadline_retry import content, deadline, nothing_fails


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ("RESEARCH_MAX_USD_PER_COMPANY", "RESEARCH_V2_MAX_REQUESTS", "RESEARCH_GEMINI_FLEX_TIMEOUT_SECONDS",
                 "RESEARCH_ENRICH_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    monkeypatch.setenv("RESEARCH_GEMINI_FLEX", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "STAGE_RETRIES", 1)
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)


@pytest.fixture
def sent(monkeypatch):
    """How each request was to be served, in order."""
    made, build = [], research._request_config

    def recorded():
        made.append(build())
        return made[-1]

    monkeypatch.setattr(research, "_request_config", recorded)
    return made


def all_flex(sent) -> bool:
    return bool(sent) and all(
        c["http_options"]["headers"]["X-Vertex-AI-LLM-Shared-Request-Type"] == "flex"
        and c["http_options"]["timeout"] >= 900_000 for c in sent)


@pytest.fixture
def at_home():
    token = pipeline_v2.RUN_STATES.set(geography.CT_RUN)
    yield
    pipeline_v2.RUN_STATES.reset(token)


def test_flex_changes_how_a_company_is_researched_in_nothing_but_the_service(monkeypatch, sent):
    flex, asked, failure = retry.run(monkeypatch, nothing_fails)
    assert failure is None and all_flex(sent)
    sent.clear()
    monkeypatch.delenv("RESEARCH_GEMINI_FLEX")
    standard, same, _failure = retry.run(monkeypatch, nothing_fails)
    assert asked == same and content(flex) == content(standard) and not any("http_options" in c for c in sent)


def test_the_owed_search_is_one_flex_request(monkeypatch, sent, at_home):
    company = geography.left_out()
    before = geography.without(company, *geography.OWED_FIELDS)
    refresh.begin(company)
    company, asked, failure = retry.run(monkeypatch, nothing_fails, company=company)
    refresh.finish(company, failure=failure)
    # That run's page differs from the stored one, so it is read (no search) before the one search.
    assert failure is None and asked == ["read", "search"] and all_flex(sent)
    assert geography.without(company, *geography.OWED_FIELDS) == before


@pytest.mark.parametrize("ended, searches", [(1, 2), (9, 2)])
def test_a_search_google_ends_is_asked_once_more_and_never_costs_what_is_stored(monkeypatch, sent, at_home, ended, searches):
    company = geography.left_out()
    before = geography.without(company)
    refresh.begin(company)
    company, asked, failure = retry.run(
        monkeypatch, lambda kind, n: deadline() if kind == "search" and n <= ended else None, company=company)
    refresh.finish(company, failure=failure)
    assert asked.count("search") == searches and all_flex(sent)
    assert company.research_outcomes["_v2"]["unpriced_requests"] == min(ended, searches)
    if ended > searches:
        assert failure == "timeout"
        kept = geography.without(company)
        assert {f: kept[f] for f in kept if f not in ("headquarters",)} == {f: before[f] for f in before if f != "headquarters"}
        assert "hiring_service_fit" in refresh.unfinished(company)      # still owed to the next run at home
    else:
        assert failure is None and refresh.unfinished(company) == ()


def test_an_outdated_value_is_refreshed_over_flex(monkeypatch, sent):
    company = geography.left_out()
    company.research_outcomes["_v2"]["skipped"] = []
    company.research_outcomes["industry"] = geography.outcome(300)
    assert refresh.begin(company) == ("industry",)
    company, asked, failure = retry.run(monkeypatch, nothing_fails, company=company)
    assert failure is None and asked.count("search") <= 2 and all_flex(sent)
