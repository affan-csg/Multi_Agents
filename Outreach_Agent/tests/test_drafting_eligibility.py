"""Audit finding C -- which prospects get a model-written draft, compared with the earlier (v1) rule.

v1 wrote with the model from a description, an industry, open roles or Research's score explanation, and used the
template when it had none of them (a region on its own never counted). v2 had drifted: a region alone was "substance"
(a model draft with nothing to say) while a score explanation alone was not (a template although Research recorded why
the company fits). Both are put back in line, WITHOUT letting the model state anything the research does not support:
the scoring reasons reach it only as a "do not quote" analyst note, stripped of points, tier and scoring mechanics, and
the quality check still rejects any number or claim the fact sheet does not hold. Model stubbed; nothing leaves the process.
"""

from __future__ import annotations

import pytest

from outreach import context, draft_quality as dq, personalize
from outreach.config import load_config
from outreach.models import ImportedProspect
from test_drafting_v2 import MIDDLE, Model, answer

GENERIC = ("Hiring for technical roles often outruns a team's recruiting capacity, and Northwind may be feeling that now.\n\n"
           "CSG is a US talent delivery firm specialised in technology and AI hiring. Would a short intro call be worthwhile?")


def generic():
    return answer(body=GENERIC, facts_used=[])


REASONS = ["+12 Hiring: 14 open reqs, 9 posted in the last 30 days", "+6 Geography: US presence in 3 states",
           "+0 Hiring: unavailable: size (scaled 1.40x, cap 1.5)", "+5 Data Completeness: 30 of 100 points unscorable"]


def bare(**kw):
    base = dict(research_domain="northwind.io", name="Northwind", contact_name="Dana Lee", contact_email="dana@northwind.io",
                contact_position="Head of Talent Acquisition")
    base.update(kw)
    return ImportedProspect(**base)


def with_reasons(**kw):
    return bare(raw_prospect={"score": {"explanation": REASONS, "tier": "A", "score": 88}}, **kw)


def draft(p):
    # These tests are about WHAT the model is given and asked, not about retries: one call each (a thin draft would
    # otherwise earn ``repair_attempts`` more, see test_quality_gate.py).
    cfg = load_config()
    cfg.personalization["quality"] = {"repair_attempts": 0}
    return personalize.draft_message(cfg, p)


# --- a region alone is not enough --------------------------------------------------------------------------

def test_a_region_alone_is_not_something_to_write_from(monkeypatch):
    m = Model(monkeypatch, answer())
    result = draft(bare(region="US"))

    assert m.prompts == []                                           # the model is never asked
    assert result.personalized_from == "template_only"
    assert result.failure is not None and result.failure.code == "no_research_data"
    sheet = context.build(bare(region="US"))
    assert [f.text for f in sheet.facts] == ["Region: US"] and not sheet.has_substance


def test_a_bare_tier_and_score_are_not_something_to_write_from(monkeypatch):
    m = Model(monkeypatch, answer())
    result = draft(bare(region="US", tier="A", score=91))
    assert m.prompts == [] and result.personalized_from == "template_only"


def test_a_region_still_appears_beside_a_real_fact():
    sheet = context.build(bare(region="US", industry="Logistics software"))
    assert sheet.has_substance
    assert [f.text for f in sheet.facts] == ["Industry: Logistics software", "Region: US"]


# --- a score explanation alone is ---------------------------------------------------------------------------

def test_a_score_explanation_alone_gets_a_model_draft(monkeypatch):
    m = Model(monkeypatch, generic())
    result = draft(with_reasons())

    assert len(m.prompts) == 1 and result.personalized_from == "research_data" and result.failure is None
    assert context.build(with_reasons()).has_substance


def test_the_scoring_reasons_reach_the_model_only_as_a_stripped_do_not_quote_note(monkeypatch):
    m = Model(monkeypatch, generic())
    draft(with_reasons())
    prompt = m.prompts[0]

    notes = prompt.split("ANALYST NOTES (")[1].split("\n\n")[0]
    assert "Hiring: 14 open reqs, 9 posted in the last 30 days" in notes and "Geography: US presence in 3 states" in notes
    assert "do NOT quote" in prompt
    for internal in ("+12", "+6", "unavailable", "scaled", "Data Completeness", "unscorable", "Tier", "88"):
        assert internal not in notes, internal
    facts = prompt.split("COMPANY FACTS")[1].split("CURRENT OPEN ROLES")[0]
    assert "14 open reqs" not in facts                                # an analyst note is never a company fact


def test_scoring_mechanics_alone_are_not_something_to_write_from(monkeypatch):
    m = Model(monkeypatch, answer())
    noise = bare(raw_prospect={"score": {"explanation": [REASONS[2], REASONS[3], "Scored 91: heavy hiring", "-4 Size: small"]}})
    result = draft(noise)
    assert m.prompts == [] and result.personalized_from == "template_only"
    assert not context.build(noise).has_substance


def test_the_eligibility_matches_the_earlier_pipeline_for_every_combination():
    cases = {
        "region only": (bare(region="US"), False),
        "tier and score only": (bare(tier="A", score=90), False),
        "description": (bare(description="Builds route software."), True),
        "industry": (bare(industry="Logistics"), True),
        "score explanation": (with_reasons(), True),
    }
    for label, (p, expected) in cases.items():
        assert personalize._has_research_signal(p) is expected, label          # v1
        assert context.build(p).has_substance is expected, label               # v2


# --- the evidence rules are untouched -----------------------------------------------------------------------

def test_a_draft_from_a_score_explanation_cannot_state_what_only_the_note_said(monkeypatch):
    """The note says "14 open reqs"; it is not a company fact, so an email stating it is an unsupported claim, repaired once."""
    claim = MIDDLE.replace("Northwind has a Senior Platform Engineer role open in Austin that has been listed since September, and it",
                           "Northwind has 14 open reqs, and they")
    m = Model(monkeypatch, answer(body=claim), answer(body=claim))
    result = personalize.draft_message(load_config(), with_reasons())     # default settings: the first draft + 2 retries

    assert len(m.prompts) == 3                                       # the retries the pipeline allows, never more
    assert any(i.code == "unsupported_number" and "14" in i.detail for i in result.quality.issues)
    assert result.quality.errors


def test_a_draft_with_no_company_fact_is_flagged_as_weakly_personalized(monkeypatch):
    Model(monkeypatch, generic())
    result = draft(with_reasons())
    assert "weak_personalization" in {i.code for i in result.quality.issues}
    assert result.quality.errors == []                                # weak, not wrong: information for the reviewer
