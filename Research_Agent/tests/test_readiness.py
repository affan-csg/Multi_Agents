"""Nothing that limits how much research can come back: prompts, lengths, follow-ups. All offline."""

from __future__ import annotations

import asyncio

import pytest

from csg import coverage, research_fields
from csg.discovery import research
from csg.models import Company


def company(**outcomes) -> Company:
    target = Company(domain="harbourfreight.example", name="Harbour Freight Lines")
    target.research_outcomes.update(outcomes)
    return target


@pytest.mark.parametrize("stage", research._STAGE_ORDER)
def test_every_stage_asks_for_one_sentence_per_item_not_per_field(stage):
    prompt = research._render_prompt("harbourfreight.example", "Harbour Freight Lines", research._STAGE_FIELDS[stage])
    assert "one short sentence per field" not in prompt
    assert "a separate sentence for EACH item" in prompt


def test_list_fields_are_named_and_asked_for_in_full():
    prompt = research._render_prompt("harbourfreight.example", "Harbour Freight Lines", research._STAGE_FIELDS["market"])
    for field in ("products", "customers", "partnerships", "recent_news", "initiatives", "stated_challenges"):
        assert field in prompt.split("These are lists:")[1].split(".")[0]
    assert "Never add an item no source states" in prompt


def test_a_request_without_lists_is_not_told_about_lists():
    assert "These are lists:" not in research._stage_scope_text(("revenue", "arr"))


def test_a_long_challenge_is_kept_whole():
    challenge = ("The sheer complexity of compliance frameworks, with thousands of controls across multiple cloud"
                 " providers, made the manual creation of remediation instructions for every control impractical")
    assert len(challenge) > 160
    value, error = research_fields.normalize_value(research_fields.spec_for("stated_challenges"), [challenge])
    assert not error and value == [challenge]


# --- the follow-up ------------------------------------------------------------------------

def test_a_stage_that_never_answered_is_asked_again_first():
    # The identity stage answered, the market stage did not: its fields have no outcome at all.
    answered = {name: {"status": "searched_but_not_found"} for name in research._STAGE_FIELDS["identity"]}
    target = company(_metrics={"stages": 4}, **answered)
    fields = coverage.plan(target, part="business").fields
    for name in ("products", "customers", "partnerships", "recent_news", "initiatives", "stated_challenges"):
        assert name in fields


def test_fields_looked_for_once_get_a_second_try():
    missing = {name: {"status": "searched_but_not_found"}
               for name in ("revenue", "arr", "partnerships", "operating_locations", "products")}
    settled = {name: {"status": "accepted_and_mapped", "value": "x"}
               for name in (*coverage._VALUABLE, *coverage._ALSO_ASK) if name not in missing}
    assert set(coverage.plan(company(**settled, **missing), part="business").fields) == set(missing)


def test_the_follow_up_never_asks_about_the_industry_scoring_reads():
    target = company(_metrics={"stages": 4}, industry={"status": "discovery_hint_unverified"})
    assert "industry" not in coverage.plan(target, part="business").fields


def _run(monkeypatch, failing: dict[str, str]):
    """Run the whole research with a stand-in model; ``failing`` stages fail the first time."""
    asked: list[str] = []

    async def stage(target, stage_name, fields, prompt, **_kwargs):
        asked.append(stage_name)
        first = asked.count(stage_name) == 1
        return {"reason": failing.get(stage_name) if first else None, "calls": 1, "rejected": set()}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(coverage, "ENABLED", True)
    monkeypatch.setattr(coverage, "SPLIT", True)
    monkeypatch.setattr(research, "STAGE_RETRIES", 1)
    monkeypatch.setattr(research, "_enrich_stage", stage)
    target = company()
    asyncio.run(research.enrich_company_firmographics(target))
    return asked, target


@pytest.mark.parametrize("stage", ["gap_people", "gap_fill", "market"])
@pytest.mark.parametrize("reason", ["timeout", "connection_error", "parse_error", "empty_response"])
def test_a_lost_answer_is_asked_for_once_more(monkeypatch, stage, reason):
    asked, target = _run(monkeypatch, {stage: reason})
    assert asked.count(stage) == 2 and len(asked) == 7
    record = next(m for m in target.research_outcomes["_metrics"]["stage_metrics"] if m["stage"] == stage)
    assert record["reason"] is None and record["calls"] == 2


def test_a_refused_request_is_not_repeated(monkeypatch):
    asked, _target = _run(monkeypatch, {"gap_fill": "request_error"})
    assert asked.count("gap_fill") == 1
