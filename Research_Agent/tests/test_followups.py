"""The two follow-ups: people in one request, the business in another. All offline."""

from __future__ import annotations

import asyncio

import pytest

from csg import coverage
from csg.discovery import research
from csg.models import Company


def company(name="Calder Clinics", domain="calderclinics.org") -> Company:
    return Company(domain=domain, name=name)


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(coverage, "ENABLED", True)
    monkeypatch.setattr(coverage, "SPLIT", True)


def test_the_people_question_asks_only_about_people():
    plan = coverage.plan(company(), part="people")
    assert set(plan.topics) <= {"missing_roles", "office_conflict", "unconfirmed_people", "leadership_changes"}
    assert plan.fields == ()


def test_the_business_question_leaves_people_alone():
    plan = coverage.plan(company(), part="business")
    assert {"ownership", "hiring"} <= set(plan.topics)
    assert not {"missing_roles", "unconfirmed_people", "leadership_changes"} & set(plan.topics)


def test_every_decision_maker_the_record_lacks_is_asked_for():
    question = " ".join(coverage.plan(company(), part="people").questions)
    for role in ("CEO", "CTO", "CFO", "People Officer", "Engineering", "Talent", "Security", "Product", "COO"):
        assert role in question


def test_both_parts_together_are_the_combined_question():
    both = coverage.plan(company())
    parts = coverage.plan(company(), part="people").topics + coverage.plan(company(), part="business").topics
    assert both.topics == parts


def run(monkeypatch, target, **kwargs):
    asked: list[tuple[str, str]] = []

    async def stage(company, stage_name, fields, prompt, **_kwargs):
        asked.append((stage_name, prompt))
        return {"reason": None, "calls": 1, "rejected": set()}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "_enrich_stage", stage)
    asyncio.run(research.enrich_company_firmographics(target, **kwargs))
    return asked


def test_a_company_is_researched_in_four_stages_and_two_follow_ups(monkeypatch):
    asked = run(monkeypatch, company())
    assert [s for s, _ in asked] == [
        "identity", "financials", "profile", "market", "gap_people", "gap_fill"]
    people, business = asked[4][1], asked[5][1]
    assert "Who currently holds these roles" in people and "Who owns it today" not in people
    assert "Who owns it today" in business and "Who currently holds these roles" not in business
    for _stage, prompt in asked:
        assert "Calder Clinics" in prompt


def test_the_combined_question_is_still_available(monkeypatch):
    monkeypatch.setattr(coverage, "SPLIT", False)
    assert [s for s, _ in run(monkeypatch, company())][4:] == ["gap_fill"]


def test_a_finished_people_follow_up_is_recognised_on_resume(monkeypatch):
    target = company()
    run(monkeypatch, target)
    assert research._stage_outcomes_intact(target, research.PEOPLE_STAGE)
    assert target.research_outcomes[coverage.PEOPLE_KEY]["completed"] is True
    assert research.PEOPLE_STAGE in [
        m["stage"] for m in target.research_outcomes["_metrics"]["stage_metrics"] if not m["reason"]]


def test_nothing_is_followed_up_when_no_stage_got_an_answer(monkeypatch):
    asked: list[str] = []

    async def stage(company, stage_name, fields, prompt, **_kwargs):
        asked.append(stage_name)
        return {"reason": "timeout", "calls": 1, "rejected": set()}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "_enrich_stage", stage)
    asyncio.run(research.enrich_company_firmographics(company()))
    assert asked == ["identity", "financials", "profile", "market"]


@pytest.mark.parametrize("stage,phrase", [
    ("identity", "dateline"), ("financials", "as the company announced it"),
    ("profile", "job titles"), ("market", "last two years"), ("gap_people", "start date"),
])
def test_each_stage_is_told_how_to_avoid_the_known_mistakes(stage, phrase):
    assert phrase in coverage.search_rules(company(), stage)
