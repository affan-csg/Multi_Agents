"""Outreach and Conversation wording uses verified facts only (outreach/verified.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from outreach import context, personalize, verified
from outreach.conversation import responder
from outreach.models import ImportedProspect

pytestmark = pytest.mark.strict_evidence

SENTENCE = "Builds route planning software for carriers."
HQ = {"value": {"city": "Savannah", "state": "GA"}, "url": "https://acme.com", "method": "reported"}
SIZE = {"value": 4200, "url": "https://acme.com", "method": "reported"}


def company(**flags):
    raw = {
        "company": {"description": SENTENCE, "industry": "Freight Logistics", "headquarters": HQ, "employee_count": SIZE},
        "score": {"explanation": ["+8 Hiring: 14 open reqs"]},
        "postings": [{"title": "Data Engineer", "source": "ats"}, {"title": "Ghost Role", "source": "web_search"}],
    }
    if flags:
        raw["field_support"] = flags
    return ImportedProspect(
        research_domain="acme.com", name="Acme", contact_name="Dana", description=SENTENCE, industry="Freight Logistics",
        region="Georgia", pain_summary="Scaling urgently.", recommended_angle="Lead with speed.",
        open_reqs=list(raw["postings"]), raw_prospect=raw)


def everything_said(p):
    template = personalize._fallback_template(p, "Sig")
    return context.build(p).render() + responder._research_context(p) + template.subject + template.body


def test_a_cached_company_with_no_flags_has_no_verified_claim():
    said = everything_said(company())
    for claim in (SENTENCE, "Freight Logistics", "Savannah", "4200", "4,200", "Georgia", "Scaling urgently",
                  "Lead with speed", "14 open reqs", "Ghost Role"):
        assert claim not in said, claim
    assert "Data Engineer" in said


def test_only_the_supported_fields_are_said():
    said = everything_said(company(description=True, industry=False, headquarters=True))
    assert SENTENCE in said and "Savannah" in said
    assert "Freight Logistics" not in said and "4,200" not in said


def test_the_template_reads_well_without_an_industry():
    body = personalize._fallback_template(company(), "Sig").body
    assert "your industry" not in body and "  " not in body


def test_reading_the_view_never_changes_the_stored_company():
    p = company()
    verified.view(p)
    assert p.description == SENTENCE and p.raw_prospect["company"]["industry"] == "Freight Logistics"
    assert verified.view(verified.view(p)) == verified.view(p)


def test_unverified_values_in_a_text_are_found():
    assert verified.mentions(company(), "With 4,200 people in Savannah, freight logistics is busy.") == [
        "4,200", "Freight Logistics", "Savannah"]
    assert verified.mentions(company(headquarters=True, industry=True, employee_range=True),
                             "4,200 people in Savannah, freight logistics.") == []


def event(**detail):
    return SimpleNamespace(detail=detail)


def test_an_older_model_draft_is_held_once():
    p = company()
    assert verified.predates_rule(p, "research_data", [])
    assert not verified.predates_rule(p, "research_data", [event(evidence=verified.EVIDENCE_MARK)])
    assert not verified.predates_rule(p, "research_data", [event(send_blocked=verified.HOLD_CODE)])
    assert not verified.predates_rule(p, "manual", [])                     # a person's own words
    assert not verified.predates_rule(company(description=True, industry=True, headquarters=True, employee_range=True),
                                      "research_data", [])                 # nothing it could have used


def test_a_reply_stating_an_unverified_value_is_kept_as_a_draft(monkeypatch):
    stored, sent = [], []
    monkeypatch.setattr(responder.db, "add_conversation_message", lambda conn, m: stored.append(m))
    monkeypatch.setattr(responder, "send_via_channel", lambda *a, **k: sent.append(k) or "id")
    monkeypatch.setattr(responder, "sender_identity", lambda cfg, s: "us@example.com")
    out = responder.store_and_maybe_send(
        None, None, SimpleNamespace(item_id="i", sender_email=None, channel="email"), SimpleNamespace(auto_reply=True),
        subject="Re: hi", body="Good luck in Savannah.", to_email="d@acme.com", prospect=company())
    assert out.draft_pending and not sent and stored[0].draft_pending


def test_send_returns_an_older_draft_to_review_once_then_sends_it(conn, monkeypatch):
    from outreach import db, pipeline
    from outreach.config import load_config
    from outreach.models import Campaign, OutreachItem

    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]) or "id")
    monkeypatch.setattr(pipeline, "sender_identity", lambda cfg, s: "us@example.com")
    p = company().model_copy(update={"contact_email": "d@acme.com"})
    p.raw_prospect["contacts"] = [{"email": "d@acme.com", "verification": "valid", "first_name": "Dana"}]
    db.upsert_prospect(conn, p)
    db.create_campaign(conn, Campaign(campaign_id="c", name="C"))
    db.create_item(conn, OutreachItem(item_id="i", campaign_id="c", research_domain="acme.com", stage="pending",
                                      to_email="d@acme.com", subject="Hiring at Acme", body="Hi Dana,\n\nText.",
                                      personalized_from="research_data"))

    stats = pipeline.send_campaign(conn, load_config(), "c")
    assert not sent and stats.skipped == 1 and db.get_item(conn, "i").stage == "needs_review"
    assert db.get_item(conn, "i").body == "Hi Dana,\n\nText."

    db.set_stage(conn, "i", "pending", actor="user", detail={"recipient": "d@acme.com"})    # read and approved again
    assert pipeline.send_campaign(conn, load_config(), "c").sent == 1 and sent == ["d@acme.com"]
