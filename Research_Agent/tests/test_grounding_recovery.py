"""A reply that arrives without grounding is asked once more, nothing the first answer
said is lost, and the model's word is never counted as a second source.

No network, model or database. Some tests replay a real pair of saved Gemini replies
(local files, never committed; CSG_SAVED_REPLIES names the folder) and skip without it.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from google.genai import types

from csg import evidence_strength as es
from csg import references
from csg.discovery import research
from csg.models import Company

SAVED = Path(os.environ.get("CSG_SAVED_REPLIES")
             or Path(__file__).resolve().parents[1] / "data" / "live_validation")


def saved_reply(run: str, domain: str, stage: str) -> dict:
    path = SAVED / run / f"replies_{domain}.jsonl"
    if not path.exists():
        pytest.skip("saved replies are not on this machine")
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record["key"].endswith(f":{stage}"):
            return record["payload"]["replies"][0]["response"]
    raise AssertionError(f"no saved reply for {stage}")


def reply(answer: dict, *grounded: tuple[str, str]) -> dict:
    """A model reply; ``grounded`` pairs are (source URL, sentence Google ties to it)."""
    metadata: dict = {"web_search_queries": ["northwind"]}
    if grounded:
        metadata["grounding_chunks"] = [{"web": {"uri": url}} for url, _ in grounded]
        metadata["grounding_supports"] = [
            {"segment": {"text": text}, "grounding_chunk_indices": [i]}
            for i, (_, text) in enumerate(grounded)]
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(answer)}]},
                            "finish_reason": "STOP", "grounding_metadata": metadata}]}


EMPTY = reply({}, ("https://a.example", "x"))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0)


def research_with(monkeypatch, *identity_replies, domain="northwind.com", name="Northwind"):
    """Run research; each time the first (identity) question is asked it gets the next of these
    replies, and every other question a grounded reply with nothing in it. Returns the company and
    how often the first question was asked."""
    asked = {"identity": 0}
    first_question: list[str] = []
    queue = list(identity_replies)

    class Models:
        @staticmethod
        def generate_content(**kwargs):
            question = str(kwargs.get("contents"))
            if not first_question:
                first_question.append(question)
            if question == first_question[0]:
                asked["identity"] += 1
                if queue:
                    return types.GenerateContentResponse.model_validate(queue.pop(0))
            return types.GenerateContentResponse.model_validate(EMPTY)

    class Client:
        models = Models()

        def close(self):
            pass

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: Client())
    company = Company(domain=domain, name=name)
    asyncio.run(research.enrich_company_firmographics(company))
    return company, asked


def accepted(company):
    return {k: o for k, o in company.research_outcomes.items() if not k.startswith("_") and isinstance(o, dict)
            and o.get("status") in ("accepted_and_mapped", "carried_forward")}


def backed(company):
    return {k for k, o in accepted(company).items() if o.get("verification") != "model_reported"}


# --- the retry --------------------------------------------------------------------------------

ABOUT = "https://northwind.com/about"
SENTENCE = "Northwind is headquartered in Austin, United States."
HQ = {"headquarters": {"city": "Austin", "country": "United States"}, "headquarters_source_url": ABOUT,
      "headquarters_excerpt": SENTENCE}
LEGAL = {"legal_name": "Northwind Traders Inc.", "legal_name_source_url": ABOUT,
         "legal_name_excerpt": "Northwind Traders Inc. is the legal name of Northwind."}
HQ_GROUNDED = (ABOUT, SENTENCE)


def test_what_only_the_first_answer_said_is_kept_and_labelled(monkeypatch):
    company, asked = research_with(monkeypatch, reply({**HQ, **LEGAL}), reply(HQ, HQ_GROUNDED))
    assert asked["identity"] == 2
    assert "headquarters" in backed(company)
    kept = accepted(company)["legal_name"]
    assert kept["verification"] == "model_reported" and kept["confidence"] == "low"


def test_where_both_answered_the_grounded_value_stands_and_the_first_is_stored(monkeypatch):
    first = {**HQ, "headquarters": {"city": "Dallas", "country": "United States"},
             "headquarters_excerpt": "Northwind is headquartered in Dallas, United States."}
    company, _asked = research_with(monkeypatch, reply(first), reply(HQ, HQ_GROUNDED))
    assert "headquarters" in backed(company)
    assert "Austin" in str(company.headquarters.value)
    stored = company.research_outcomes["headquarters"]["first_answer"]
    assert stored["value"]["city"] == "Dallas" and stored["verification"] == "model_reported"


def test_a_value_the_retry_gets_refused_does_not_displace_the_first_answers(monkeypatch):
    # Corrupted text is refused by the judgement rules, grounded or not.
    garbled = {**HQ, "headquarters": {"city": "Aust�n", "country": "United States"}}
    company, _asked = research_with(monkeypatch, reply(HQ), reply(garbled, HQ_GROUNDED))
    assert accepted(company)["headquarters"]["verification"] == "model_reported"


def test_an_unreadable_retry_leaves_the_first_answer(monkeypatch):
    broken = reply({}, HQ_GROUNDED)
    broken["candidates"][0]["content"]["parts"][0]["text"] = "no json here"
    company, asked = research_with(monkeypatch, reply(HQ), broken)
    assert asked["identity"] == 2 and "headquarters" in accepted(company)


def test_the_retry_can_still_be_switched_off(monkeypatch):
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 0)
    company, asked = research_with(monkeypatch, reply(HQ))
    assert asked["identity"] == 1 and "headquarters" not in backed(company)


# The one prompt in the saved runs that was sent twice, word for word.
def saved_pair():
    return (saved_reply("live", "cyble.com", "identity"),
            saved_reply("live_cyble_rerun", "cyble.com", "identity"))


def test_saved_replies_the_grounded_answer_is_used_and_nothing_is_lost(monkeypatch):
    ungrounded, grounded = saved_pair()
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 0)
    alone, _ = research_with(monkeypatch, ungrounded, domain="cyble.com", name="Cyble")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 1)
    company, asked = research_with(monkeypatch, ungrounded, grounded, domain="cyble.com", name="Cyble")
    assert asked["identity"] == 2
    assert {"headquarters", "founded_year", "legal_name", "official_website"} <= backed(company)
    assert set(accepted(alone)) <= set(accepted(company))


def test_saved_replies_a_second_empty_answer_changes_nothing(monkeypatch):
    ungrounded, _ = saved_pair()
    company, asked = research_with(monkeypatch, ungrounded, reply({}), domain="cyble.com", name="Cyble")
    assert asked["identity"] == 2
    assert "headquarters" in accepted(company) and "headquarters" not in backed(company)


def test_saved_replies_a_grounded_answer_is_not_asked_again(monkeypatch):
    _, grounded = saved_pair()
    _company, asked = research_with(monkeypatch, grounded, domain="cyble.com", name="Cyble")
    assert asked["identity"] == 1


# --- the model's word is not corroboration ----------------------------------------------------

def evidence(url, **extra):
    return {"field": "funding_rounds", "claim": {"funding_rounds": ["Series B"]}, "source_url": url,
            "excerpt": "Series B", "evidence_type": "direct", "source_tier": 2, **extra}


def stored(*items):
    return {"domain": "northwind.com", "research_evidence": list(items), "research_outcomes": {
        "funding_rounds": {"status": "accepted_and_mapped", "value": ["Series B"]}}}


def strength(*items):
    return es.accepted_field_strength(stored(*items), "funding_rounds")


WIRE = "https://www.prnewswire.com/news-releases/a"
PRESS = "https://www.reuters.com/business/b"
UNREAD = {"model_reported": True, "confidence": "low"}
GROUNDED = {"confidence": "medium"}


def test_two_ungrounded_claims_are_not_corroboration():
    items = (evidence(WIRE, **UNREAD), evidence(PRESS, **UNREAD))
    company = stored(*items)
    assert strength(*items) not in es.SUPPORTED_CLASSES
    grades = es.claim_grades(company, "funding_rounds", company["research_outcomes"]["funding_rounds"], list(items))
    assert "corroborated" not in grades.values()
    assert references.field_references(company, "funding_rounds")["attribution"] != "corroborated"


def test_an_ungrounded_claim_does_not_corroborate_a_grounded_one():
    assert strength(evidence(WIRE, confidence="low"), evidence(PRESS, **UNREAD)) != "corroborated"


def test_two_grounded_publishers_still_corroborate():
    assert strength(evidence(WIRE, **GROUNDED), evidence(PRESS, **GROUNDED)) == "corroborated"
