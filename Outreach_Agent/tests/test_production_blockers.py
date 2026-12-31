"""Hybrid roles judged by responsibilities, unsupported generalities about hiring, and the daily spend limit."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from outreach import context, draft_quality, llm, spend_limit

TECHNICAL = ("You will design integrations between Salesforce and the billing system. Write Python scripts and SQL to move "
             "data. Build and maintain REST APIs and data pipelines.")
SELLING = ("You will own a quarterly quota, do outbound prospecting, close deals and manage renewals. Demo our REST API "
           "to buyers.")


@pytest.mark.parametrize("title", ["Senior Revenue Systems Manager", "Salesforce Administrator", "GTM Engineer",
                                   "Solutions Consultant", "Customer Solutions Engineer"])
def test_a_hybrid_title_counts_when_the_work_is_technical(title):
    assert context.is_relevant({"title": title, "description": TECHNICAL})
    assert not context.is_relevant({"title": title, "description": SELLING})
    assert not context.is_relevant({"title": title})            # nothing says what the work is


@pytest.mark.parametrize("title", ["Account Executive", "Technical Recruiter", "Product Marketing Manager",
                                   "Legal Operations Associate"])
def test_a_technical_description_never_makes_another_function_a_technology_role(title):
    assert not context.is_relevant({"title": title, "description": TECHNICAL})


def test_a_clear_technical_title_needs_no_description():
    assert context.is_relevant({"title": "Senior Software Engineer"})
    assert not context.is_relevant({"title": "Program Manager", "description": SELLING})


@pytest.mark.parametrize("title", ["Software Engineer, Backend, Accounting", "Systems Engineer, Legal Systems"])
def test_an_engineer_who_builds_for_an_office_team_is_still_an_engineer(title):
    assert context.is_relevant({"title": title})


def test_a_sales_job_with_a_target_stays_a_sales_job():
    assert not context.is_relevant({"title": "Sales Engineer", "description": TECHNICAL + " You carry a quota."})


@pytest.mark.parametrize("sentence", [
    "In network automation, finding specialized product managers for an agentic operations platform can require "
    "significant sourcing time.",
    "Teams building out analytics often find that kind of talent slow to land.",
    "Senior engineers are hard to find.",
    "Hiring in a competitive talent market takes care.",
])
def test_generalities_about_hiring_are_found(sentence):
    assert draft_quality.speculation(sentence)
    assert draft_quality.is_unresolved("warning", "generic_speculation")


@pytest.mark.parametrize("sentence", [
    "The role covers running the Kubernetes clusters behind the tracking service.",
    "Acme lists a Data Engineer that has been open for about 40 days.",
    "Sourcing onshore in the US and nearshore in Latin America is what CSG does.",
])
def test_statements_of_fact_are_not(sentence):
    assert not draft_quality.speculation(sentence)


def test_nothing_is_sent_past_the_daily_limit(monkeypatch):
    spend_limit.reset()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-123456")
    monkeypatch.setenv(spend_limit.ENV_LIMIT, "0.01")
    monkeypatch.setattr(spend_limit, "_recorded", lambda day: 0.0)
    monkeypatch.setattr(llm, "make_gemini_client", lambda key: pytest.fail("a request was made"))
    result = llm.generate("x", purpose="drafting")
    assert result.failure.code == "budget_exhausted"
    spend_limit.reset()


def test_the_limit_counts_what_was_already_spent_today(monkeypatch):
    spend_limit.reset()
    monkeypatch.setenv(spend_limit.ENV_LIMIT, "1.00")
    monkeypatch.setattr(spend_limit, "_recorded", lambda day: 0.98)
    assert not spend_limit.allows_request()
    spend_limit.reset()
    monkeypatch.setattr(spend_limit, "_recorded", lambda day: 0.20)
    assert spend_limit.allows_request()
    spend_limit.reset()
    monkeypatch.delenv(spend_limit.ENV_LIMIT)
    assert spend_limit.allows_request()


def test_a_reply_adds_to_the_day(monkeypatch):
    spend_limit.reset()
    monkeypatch.setenv(spend_limit.ENV_LIMIT, "0.10")
    monkeypatch.setattr(spend_limit, "_recorded", lambda day: 0.0)
    monkeypatch.setattr(spend_limit.cost, "estimate_cost", lambda tokens, model, traffic=None: 0.06)
    assert spend_limit.allows_request()
    spend_limit.add(SimpleNamespace(usage_metadata=None, candidates=[]), "gemini-3.8-flash")
    assert not spend_limit.allows_request()
    spend_limit.reset()
