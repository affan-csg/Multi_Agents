"""One independent, targeted re-ask for a stage whose answer came back ungrounded.

The rules under test: only an ungrounded stage with unresolved recoverable candidates is eligible;
the request never shows the earlier values; it is made at most once per stage and at most
``MAX_CALLS`` times per company; a grounded second answer is accepted through the ordinary rules
and an ungrounded one leaves the first candidates untouched with the second answer beside them.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import test_research_phase2 as t2  # noqa: E402

from csg import reground, recovery  # noqa: E402
from csg.discovery import research  # noqa: E402
from csg.models import Company  # noqa: E402

MARK = "INDEPENDENT RE-VERIFICATION"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(reground, "ENABLED", True)
    monkeypatch.setattr(reground, "MAX_CALLS", 2)
    # Re-grounding is the explicit rollback path (RESEARCH_REGROUND=true), used with the
    # earlier behaviour: a rejected value stays a candidate rather than model_reported.
    monkeypatch.setattr(recovery, "MODEL_REPORTED_ENABLED", False)
    monkeypatch.setattr(research, "PAGE_RECOVERY", False)      # no page is fetched in these tests
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 0)
    monkeypatch.setattr(research, "log_event", lambda *a, **k: None)


def _ungrounded(text: str):
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(
        grounding_chunks=[], grounding_supports=[], web_search_queries=["acme"]))])


def _install(monkeypatch, handler):
    """handler(prompt) -> (payload dict | Exception, grounded: bool)."""
    prompts: list[str] = []

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs["contents"]
                prompts.append(prompt)
                payload, grounded = handler(prompt)
                if isinstance(payload, Exception):
                    raise payload
                text = json.dumps(payload)
                return t2._response(text) if grounded else _ungrounded(text)

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient())
    return prompts


def _run(company: Company):
    return asyncio.run(research.enrich_company_firmographics(company))


def _regrounds(prompts: list[str]) -> list[str]:
    return [p for p in prompts if MARK in p]


# --- the whole flow --------------------------------------------------------------------

def test_a_grounded_second_answer_is_accepted_and_the_first_candidate_is_kept(monkeypatch):
    def handler(prompt):
        return t2._payload_for(prompt), MARK in prompt or "TARGETED GAP" in prompt

    prompts = _install(monkeypatch, handler)
    company = Company(domain="acme.com", name="Acme")
    _run(company)

    asked = _regrounds(prompts)
    assert 1 <= len(asked) <= reground.MAX_CALLS
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "accepted_and_mapped" and company.headquarters.value["city"] == "Austin"
    assert "verification" not in outcome or outcome["verification"] != "page_verified"
    kept = outcome["regrounded"]
    assert kept["from_stage"] == "identity" and kept["stage"] == "reground_identity"
    assert kept["replaced_candidate"]["value"]["city"] == "Austin"       # the first answer is still on record
    assert kept["replaced_candidate"]["reason_code"] == "grounding_unavailable"
    record = company.research_outcomes["_reground"]["identity"]
    assert record["status"] == "completed" and record["grounded"] is True
    assert company.research_outcomes["_metrics"]["reground"][0]["accepted"] >= 1
    assert company.research_outcomes["_metrics"]["provider_calls"] == len(prompts)


def test_the_request_never_shows_the_earlier_values_and_asks_only_the_unresolved_fields(monkeypatch):
    def handler(prompt):
        payload = t2._payload_for(prompt)
        if MARK not in prompt:
            if "headquarters" in payload:
                payload["headquarters"] = {"city": "Zzyzx", "state": "CA", "country": "United States"}
            if "revenue" in payload:
                payload["revenue"] = "$7.77M annual revenue"
        return payload, MARK in prompt

    prompts = _install(monkeypatch, handler)
    company = Company(domain="acme.com", name="Acme")
    _run(company)

    asked = _regrounds(prompts)
    assert asked
    for prompt in asked:
        assert "Zzyzx" not in prompt and "7.77M" not in prompt         # the earlier values are not shown
        assert "set aside; you have not been shown it" in prompt
        assert "null is a correct answer" in prompt
        assert len(t2._requested_fields(prompt)) <= reground.FIELD_LIMIT
    # The first stage prompts, by contrast, carry no such block.
    assert all(MARK not in p for p in prompts if p not in asked)


def test_a_second_answer_that_is_still_ungrounded_leaves_the_first_candidates_untouched(monkeypatch):
    def handler(prompt):
        payload = t2._payload_for(prompt)
        if MARK in prompt and "headquarters" in payload:
            payload["headquarters"] = {"city": "Dallas", "state": "TX", "country": "United States"}
        return payload, False

    prompts = _install(monkeypatch, handler)
    company = Company(domain="acme.com", name="Acme")
    _run(company)

    assert _regrounds(prompts)
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "found_but_rejected"
    assert company.headquarters is None                                   # a candidate is never a fact
    candidate = outcome["candidate"]
    assert candidate["value"]["city"] == "Austin"                         # the first answer, unchanged
    assert candidate["stage"] == "identity"
    assert candidate["second_attempts"][0]["value"]["city"] == "Dallas"   # the second, beside it
    assert candidate["second_attempts"][0]["stage"] == "reground_identity"
    assert outcome["reground"]["result"] == "still_ungrounded"
    assert outcome["reground"]["second_candidate"]["value"]["city"] == "Dallas"
    assert company.research_evidence == [] or all(
        e.get("field") != "headquarters" for e in company.research_evidence)


def test_each_stage_is_asked_at_most_once_and_the_company_at_most_the_ceiling(monkeypatch):
    monkeypatch.setattr(reground, "MAX_CALLS", 3)
    prompts = _install(monkeypatch, lambda p: (t2._payload_for(p), False))
    company = Company(domain="acme.com", name="Acme")
    _run(company)

    scopes = [tuple(t2._requested_fields(p)) for p in _regrounds(prompts)]
    assert 1 <= len(scopes) <= 3
    assert len(set(scopes)) == len(scopes)                                # no stage twice
    records = company.research_outcomes["_reground"]
    assert all(r["status"] == "completed" for r in records.values())
    # Everything is spent: planning again asks for nothing.
    assert reground.plan(company, research._STAGE_FIELDS, research._STAGE_ORDER, max_calls=9) == []


def test_a_failed_request_restores_the_candidates_and_spends_the_stage(monkeypatch):
    def handler(prompt):
        if MARK in prompt:
            return ValueError("provider fault"), False
        return t2._payload_for(prompt), False

    prompts = _install(monkeypatch, handler)
    company = Company(domain="acme.com", name="Acme")
    _run(company)

    assert _regrounds(prompts)
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "found_but_rejected"
    assert outcome["candidate"]["value"]["city"] == "Austin"
    assert outcome["reground"]["result"] == "request_failed"
    assert all(r["status"] == "failed" for r in company.research_outcomes["_reground"].values())
    # A failed reground is not a failed stage: the company is not marked unanswered because of it.
    assert not research.operational_stage_failures(company.research_outcomes)


def test_a_grounded_stage_is_never_asked_again(monkeypatch):
    prompts = _install(monkeypatch, lambda p: (t2._payload_for(p), True))
    company = Company(domain="acme.com", name="Acme")
    _run(company)
    assert _regrounds(prompts) == []
    assert "_reground" not in company.research_outcomes


def test_the_switch_turns_the_extra_request_off(monkeypatch):
    monkeypatch.setattr(reground, "ENABLED", False)
    prompts = _install(monkeypatch, lambda p: (t2._payload_for(p), False))
    _run(Company(domain="acme.com", name="Acme"))
    assert _regrounds(prompts) == []


# --- who is eligible ------------------------------------------------------------------------

def _held(company: Company, field: str, stage: str, *, status="found_but_rejected",
          code="grounding_unavailable", **extra) -> None:
    candidate = {"value": "x", "stage": stage, "reason_code": code, "verification": None, **extra}
    company.research_outcomes[field] = {"status": status, "candidate": candidate, "reason_code": code}


def _ungrounded_stages(company: Company, *stages: str) -> None:
    company.research_outcomes["_grounding"] = {"unavailable_stages": list(stages)}


STAGES = {"identity": ("headquarters", "business_category", "official_website"),
          "financials": ("revenue", "funding"), "profile": ("description", "services"),
          "market": ("products",)}


def test_only_unresolved_recoverable_candidates_of_an_ungrounded_stage_are_asked():
    company = Company(domain="acme.com", name="Acme")
    _ungrounded_stages(company, "identity")
    _held(company, "headquarters", "identity")                                   # eligible
    _held(company, "business_category", "identity", status="searched_but_not_found")
    company.research_outcomes["official_website"] = {"status": "accepted_and_mapped"}
    _held(company, "revenue", "financials")                                       # its stage was grounded
    plan = reground.plan(company, STAGES, ("identity", "financials", "profile", "market"))
    assert plan == [("identity", ("headquarters",))]


def test_a_judgement_a_shape_failure_and_a_field_already_asked_are_not_asked():
    company = Company(domain="acme.com", name="Acme")
    _ungrounded_stages(company, "identity")
    _held(company, "headquarters", "identity", code="financial_concept_mismatch")
    _held(company, "business_category", "identity", shape_valid=False)
    _held(company, "official_website", "identity")
    company.research_outcomes["official_website"]["reground"] = {"result": "still_ungrounded"}
    assert reground.plan(company, STAGES, ("identity",)) == []


def test_a_candidate_from_another_stage_is_not_this_stages_question():
    company = Company(domain="acme.com", name="Acme")
    _ungrounded_stages(company, "identity")
    _held(company, "headquarters", "gap_fill")
    assert reground.plan(company, STAGES, ("identity",)) == []


def test_the_stages_with_the_most_core_fields_are_asked_first_within_the_ceiling():
    company = Company(domain="acme.com", name="Acme")
    _ungrounded_stages(company, "identity", "financials", "profile", "market")
    for field, stage in (("headquarters", "identity"), ("business_category", "identity"),
                         ("revenue", "financials"), ("description", "profile"), ("products", "market")):
        _held(company, field, stage)
    plan = reground.plan(company, STAGES, ("identity", "financials", "profile", "market"),
                         core_fields=("headquarters", "business_category", "revenue", "description"),
                         max_calls=2)
    assert [stage for stage, _ in plan] == ["identity", "financials"]
    assert reground.plan(company, STAGES, ("identity",), max_calls=0) == []


def test_a_spent_stage_is_never_planned_but_an_unanswered_one_may_be_repeated():
    company = Company(domain="acme.com", name="Acme")
    _ungrounded_stages(company, "identity")
    _held(company, "headquarters", "identity")
    company.research_outcomes["_reground"] = {"identity": {"status": "in_flight"}}
    assert reground.plan(company, STAGES, ("identity",)) == [("identity", ("headquarters",))]
    company.research_outcomes["_reground"]["identity"]["status"] = "completed"
    assert reground.plan(company, STAGES, ("identity",)) == []


def test_the_field_list_is_bounded_so_the_answer_stays_short():
    big = {"identity": tuple(f"f{i}" for i in range(25))}
    company = Company(domain="acme.com", name="Acme")
    _ungrounded_stages(company, "identity")
    for field in big["identity"]:
        _held(company, field, "identity")
    (stage, fields), = reground.plan(company, big, ("identity",))
    assert len(fields) == reground.FIELD_LIMIT


# --- nothing existing is overwritten ------------------------------------------------------------

def test_capturing_a_second_answer_does_not_replace_the_first_candidate():
    company = Company(domain="acme.com", name="Acme")
    company.research_outcomes["headquarters"] = {
        "status": "found_but_rejected", "reason": "grounding unavailable", "reason_code": "grounding_unavailable"}
    recovery.capture_candidates(company, {"headquarters": {"city": "Austin"}, "headquarters_source_url": "https://a.com/1"},
                                ["headquarters"], {}, stage="identity")
    company.research_outcomes["headquarters"]["status"] = "found_but_rejected"
    recovery.capture_candidates(company, {"headquarters": {"city": "Dallas"}, "headquarters_source_url": "https://b.com/2"},
                                ["headquarters"], {}, stage="reground_identity")
    first = recovery.registry(company)["headquarters"]
    assert first["value"] == {"city": "Austin"} and first["stage"] == "identity"
    assert first["second_attempts"][0]["value"] == {"city": "Dallas"}
    assert first["second_attempts"][0]["source_url"] == "https://b.com/2"


def test_gap_fill_does_not_ask_a_third_time_about_a_field_already_asked_again(monkeypatch):
    monkeypatch.setattr(research, "RESEARCH_GAP_FIELD_LIMIT", 60)
    company = Company(domain="acme.com", name="Acme")
    _held(company, "headquarters", "identity")
    # A rejected value is an answer, never a gap-fill question, with or without a re-ask.
    assert "headquarters" not in research._gap_fill_fields(company)
    company.research_outcomes["headquarters"]["reground"] = {"result": "still_ungrounded"}
    assert "headquarters" not in research._gap_fill_fields(company)
