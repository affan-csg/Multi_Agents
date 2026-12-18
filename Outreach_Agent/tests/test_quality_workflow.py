"""Phases 1, 5 and 6 through the real workflow: campaign creation, the board, redraft, revise, manual saves.

The model is stubbed (``personalize._call_llm``); the in-memory PostgREST fake stands in for Supabase. The invariants
this file pins: a quality check is INFORMATION -- it is recorded and shown, and it never approves, promotes, holds,
blocks or sends anything, and a person can still approve an item that has warnings (Phase 1 decision C).
"""

from __future__ import annotations

import json

import pytest

from outreach import api, db, draft_quality, ingest, llm, pipeline, personalize
from outreach.config import load_config
from outreach.models import ImportedProspect, OutreachItem

SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"

MIDDLE_A = (
    "{co} has a Senior Platform Engineer role open in {city} that has been listed since September, and it centres on "
    "running Kubernetes on AWS. Platform hires like that tend to take longer than a team expects.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about "
    "that role, or is someone else closer to it?")
MIDDLE_B = (
    "{co}'s Data Engineer opening is remote, with Spark and Airflow pipelines at the centre of it. Roles like that are "
    "slow to staff when the work needs both skills at once.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. If it helps, I can send a short outline "
    "of how I would approach that search.")


def answer(middle, co="Northwind", city="Austin", subject="Platform hiring at {co}", **extra):
    return json.dumps({"subject": subject.format(co=co), "body": middle.format(co=co, city=city),
                       "facts_used": ["R1"], "csg_claims": ["csg_identity"], **extra})


POSTINGS = [
    {"title": "Senior Platform Engineer", "location": "Austin, TX", "url_kind": "job", "practice_area": "DevSecOps/Platform",
     "posted_at": "2026-09-01T00:00:00Z", "description": "You will run our Kubernetes clusters on AWS."},
    {"title": "Data Engineer", "location": "Remote", "description": "Build pipelines with Spark and Airflow."},
]


def seed(conn, domain="northwind.io", name="Northwind"):
    db.upsert_prospect(conn, ImportedProspect(
        research_domain=domain, name=name, research_run_id="run1", tier="A", score=90, industry="Logistics software",
        description=f"{name} builds route-optimization software for freight carriers.", hiring_signal="confirmed",
        contact_name="Dana Lee", contact_email=f"dana@{domain}", contact_position="Head of Talent Acquisition",
        open_reqs=POSTINGS,
        raw_prospect={"handoff": {"ready": True, "advanced": True},
                      "contacts": [{"email": f"dana@{domain}", "verification": "valid", "position": "Head of Talent Acquisition"}]}))


class Model:
    def __init__(self, monkeypatch, *replies):
        self.prompts, self.replies = [], list(replies)
        monkeypatch.setattr(personalize, "_call_llm", self)

    def __call__(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies[min(len(self.prompts), len(self.replies)) - 1]
        if reply is None:
            llm.record_failure("unavailable")
        return reply


def make(conn, *domains):
    for d in domains:
        seed(conn, d, d.split(".")[0].title())
    campaign, _ = ingest.create_campaign_from_prospects(conn, load_config(), limit=10, tiers=["A"])
    return campaign, {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}


def checks(conn, item_id):
    return [e for e in db.list_events(conn, item_id) if e.event_type == draft_quality.QUALITY_EVENT]


@pytest.fixture(autouse=True)
def _api_db(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)


# --- creation ----------------------------------------------------------------------------------------------

def test_a_clean_draft_is_recorded_as_checked_and_waits_in_manual_review(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    assert item.stage == "needs_review" and item.personalized_from == "research_data"
    assert item.body.startswith("Hi Dana,") and item.body.endswith(SIG)
    (event,) = checks(conn, item.item_id)
    assert event.detail["ok"] is True and event.detail["source"] == "campaign_creation" and event.actor == "system"
    assert event.detail["opening_style"] and event.detail["cta_style"] and event.detail["repaired"] is False
    assert [e for e in db.list_events(conn, item.item_id) if e.event_type == "stage_change"] == []


def test_the_board_shows_the_recorded_check(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A + " We guarantee a shortlist."))
    campaign, items = make(conn, "northwind.io")
    (row,) = api.campaign_items(campaign.campaign_id)
    quality = row["draft_quality"]
    assert quality["errors"] >= 1 and quality["source"] == "campaign_creation"
    assert any(i["code"] == "banned_claim" and i["severity"] == "error" and i["message"] for i in quality["issues"])
    # an unsupported claim that survived its retries is no longer "Awaiting approval": the card says why it needs a read.
    # It is still in Manual Review, still approvable by a person, and nothing was moved.
    assert row["stage"] == "needs_review" and row["hold_reasons"] == ["draft_quality"]


def test_a_template_draft_is_checked_too_and_keeps_its_failure(conn, monkeypatch):
    Model(monkeypatch, None)
    campaign, items = make(conn, "northwind.io")
    (row,) = api.campaign_items(campaign.campaign_id)
    assert row["personalized_from"] == "template_only" and row["draft_failure"]["code"] == "unavailable"
    assert row["draft_quality"]["source"] == "campaign_creation" and row["draft_quality"]["rules"]    # every draft has a check


def test_later_drafts_in_a_campaign_are_compared_with_earlier_ones(conn, monkeypatch):
    # The model gives every company the same shape of email. The second is flagged as a copy of the first and is repaired
    # once with a different style; the repair (a genuinely different email) is kept.
    m = Model(monkeypatch, answer(MIDDLE_A, co="Alpha"), answer(MIDDLE_A, co="Bravo"), answer(MIDDLE_B, co="Bravo"))
    campaign, items = make(conn, "alpha.io", "bravo.io")
    assert len(m.prompts) == 3                                  # 1 + (1 draft + 1 repair)
    assert "Already used in this campaign" in m.prompts[1] and "Alpha has a Senior Platform Engineer" in m.prompts[1]
    assert "wording closely matches another draft" in m.prompts[2]
    second = items["bravo.io"] if "Data Engineer opening" in items["bravo.io"].body else items["alpha.io"]
    assert "Data Engineer opening" in second.body
    (event,) = checks(conn, second.item_id)
    assert event.detail["repaired"] is True and event.detail["ok"] is True


def test_a_copy_that_cannot_be_repaired_is_kept_with_the_repetition_attached_on_both_sides(conn, monkeypatch):
    m = Model(monkeypatch, answer(MIDDLE_A, co="Alpha"), answer(MIDDLE_A, co="Bravo"))
    campaign, items = make(conn, "alpha.io", "bravo.io")
    flagged = [i for i in items.values() if any(
        x["code"].startswith("repetitive") for x in checks(conn, i.item_id)[-1].detail["issues"])]
    # a copy is mutual: the later draft was flagged when it was written and the campaign-wide check now flags the one
    # written first too (it never saw the other). Both stay in Manual Review with the repetition attached.
    assert len(flagged) == 2 and all(i.stage == "needs_review" for i in flagged)
    detail = checks(conn, flagged[0].item_id)[-1].detail
    assert detail["similar_to"] and all(i["severity"] == "warning" for i in detail["issues"] if i["code"].startswith("repetitive"))
    # Alpha: 1 call. Bravo: a draft + the 2 configured retries. The campaign check then gave Alpha ONE redraft (a draft + 2
    # retries): its answer was no better, so it was not kept and Alpha's text is untouched.
    assert len(m.prompts) == 7
    assert "Alpha has a Senior Platform Engineer" in items["alpha.io"].body


# --- a check never approves, holds, blocks or sends ----------------------------------------------------------

def test_an_email_with_errors_can_still_be_approved_by_a_person_and_nothing_sends_before(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k) or "m1")
    Model(monkeypatch, answer(MIDDLE_A + " We guarantee a shortlist."))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    assert checks(conn, item.item_id)[-1].detail["errors"] >= 1

    pipeline.send_campaign(conn, load_config(), campaign.campaign_id)
    assert sent == [] and db.get_item(conn, item.item_id).stage == "needs_review"      # needs_review never sends

    api.approve_item(item.item_id)                                                      # a person decides, errors and all
    approved = db.get_item(conn, item.item_id)
    assert approved.stage == "pending"
    assert [e.actor for e in db.list_events(conn, item.item_id) if e.to_stage == "pending"] == ["user"]


def test_recording_a_check_changes_no_stage(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    before = db.get_item(conn, item.item_id)
    report = draft_quality.check_and_record(conn, load_config(), before, db.get_prospect(conn, "northwind.io"),
                                            before.subject, before.body, source="recheck")
    assert report.ok and db.get_item(conn, item.item_id).stage == "needs_review"
    assert [e.detail["source"] for e in checks(conn, item.item_id)] == ["campaign_creation", "recheck"]


def test_the_check_never_calls_a_model(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    monkeypatch.setattr(personalize, "_call_llm", lambda p: pytest.fail("a quality check must not call a model"))
    item = items["northwind.io"]
    api.recheck_draft(item.item_id)
    api.item_preview(item.item_id)
    api.campaign_items(campaign.campaign_id)


# --- editing an approved email still sends it back -------------------------------------------------------------

def _approved(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    api.approve_item(item.item_id)
    return campaign, db.get_item(conn, item.item_id)


def test_a_manual_edit_of_an_approved_email_goes_back_and_is_checked(conn, monkeypatch):
    campaign, approved = _approved(conn, monkeypatch)
    body = approved.body.replace("Platform hires", "Hires")
    out = api.save_draft(approved.item_id, type("R", (), {"subject": approved.subject, "body": body})())
    assert out["stage"] == "needs_review" and out["returned_to_review"] is True and out["promoted"] is False
    assert out["draft_quality"]["source"] == "manual"
    assert checks(conn, approved.item_id)[-1].detail["source"] == "manual"


def test_a_manual_edit_with_a_problem_is_shown_not_refused(conn, monkeypatch):
    campaign, approved = _approved(conn, monkeypatch)
    body = approved.body.replace("Platform hires like that", "We guarantee 50 placements. Hires like that")
    out = api.save_draft(approved.item_id, type("R", (), {"subject": approved.subject, "body": body})())
    codes = {i["code"] for i in out["draft_quality"]["issues"]}
    assert {"banned_claim", "unsupported_number"} <= codes
    assert db.get_item(conn, approved.item_id).body == body                  # saved exactly as typed


def test_rechecking_records_and_returns_the_result(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    out = api.recheck_draft(items["northwind.io"].item_id)
    assert out["draft_quality"]["source"] == "recheck" and out["draft_quality"]["ok"] is True


def test_the_preview_includes_the_recorded_check(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    assert api.item_preview(items["northwind.io"].item_id)["draft_quality"]["ok"] is True


# --- redraft (Phase 6) ----------------------------------------------------------------------------------------

def test_a_redraft_avoids_the_previous_styles_and_shows_the_previous_text(conn, monkeypatch):
    m = Model(monkeypatch, answer(MIDDLE_A), answer(MIDDLE_B))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    first = checks(conn, item.item_id)[-1].detail
    out = api.redraft_item(item.item_id)
    prompt = m.prompts[1]
    assert "REDRAFT" in prompt and item.subject in prompt and "Platform hires like that" in prompt
    second = checks(conn, item.item_id)[-1].detail
    assert second["source"] == "redraft" and second["opening_style"] != first["opening_style"]
    assert second["cta_style"] != first["cta_style"]
    assert out["stage"] == "needs_review" and out["kept_existing_draft"] is False and out["draft_quality"]["ok"] is True
    assert "Data Engineer opening" in db.get_item(conn, item.item_id).body


def test_a_redraft_is_compared_with_the_other_drafts_of_its_campaign(conn, monkeypatch):
    m = Model(monkeypatch, answer(MIDDLE_A, co="Alpha"), answer(MIDDLE_B, co="Bravo"), answer(MIDDLE_A, co="Bravo"),
              answer(MIDDLE_B, co="Bravo"))
    campaign, items = make(conn, "alpha.io", "bravo.io")
    bravo = items["bravo.io"]
    api.redraft_item(bravo.item_id)
    prompt = m.prompts[2]
    assert "Already used in this campaign" in prompt and "Alpha has a Senior Platform Engineer" in prompt
    used = prompt.split("Already used in this campaign")[1].split("This is a REDRAFT")[0]
    assert "Bravo's Data Engineer opening" not in used            # the draft being replaced is not its own sibling


def test_a_failed_redraft_keeps_the_text_and_the_old_check(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A), None)
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    out = api.redraft_item(item.item_id)
    after = db.get_item(conn, item.item_id)
    assert out["kept_existing_draft"] is True and (after.subject, after.body) == (item.subject, item.body)
    assert [e.detail["source"] for e in checks(conn, item.item_id)] == ["campaign_creation"]     # no new check for old text


def test_a_failed_redraft_of_an_approved_email_keeps_it_approved(conn, monkeypatch):
    campaign, approved = _approved(conn, monkeypatch)
    Model(monkeypatch, None)
    out = api.redraft_item(approved.item_id)
    after = db.get_item(conn, approved.item_id)
    assert out["kept_existing_draft"] is True and after.stage == "pending" and after.body == approved.body


def test_a_successful_redraft_of_an_approved_email_still_sends_it_back(conn, monkeypatch):
    campaign, approved = _approved(conn, monkeypatch)
    Model(monkeypatch, answer(MIDDLE_B))
    out = api.redraft_item(approved.item_id)
    assert out["stage"] == "needs_review" and db.get_item(conn, approved.item_id).stage == "needs_review"


def test_bulk_redraft_records_a_check_for_each_upgraded_item(conn, monkeypatch):
    Model(monkeypatch, None)
    campaign, items = make(conn, "alpha.io", "bravo.io")
    assert all(i.personalized_from == "template_only" for i in items.values())
    Model(monkeypatch, answer(MIDDLE_A, co="Alpha"), answer(MIDDLE_B, co="Bravo"), answer(MIDDLE_B, co="Bravo"))
    out = api.redraft_generic_items(campaign.campaign_id)
    assert out["upgraded"] == 2 and out["still_generic"] == 0
    for item in items.values():
        assert checks(conn, item.item_id)[-1].detail["source"] == "redraft_generic"
        assert db.get_item(conn, item.item_id).stage == "needs_review"


# --- revise (Phase 6) -------------------------------------------------------------------------------------------

class Req:
    def __init__(self, instruction):
        self.instruction = instruction


def test_revise_applies_a_supported_change_and_records_a_check(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    shorter = item.body.replace("Platform hires like that tend to take longer than a team expects.", "")
    Model(monkeypatch, json.dumps({"subject": item.subject, "body": shorter, "note": ""}))
    out = api.revise_item(item.item_id, Req("drop the second sentence"))
    assert out["applied"] is True and out["note"] == "" and out["draft_quality"]["source"] == "revise"
    assert "Platform hires like that" not in db.get_item(conn, item.item_id).body
    assert out["stage"] == "needs_review"


def test_revise_with_an_unsupported_request_changes_nothing_and_says_why(conn, monkeypatch):
    campaign, approved = _approved(conn, monkeypatch)
    invented = approved.body.replace("Platform hires like", "We have placed 40 platform engineers; hires like")
    m = Model(monkeypatch, json.dumps({"subject": approved.subject, "body": invented, "note": ""}))
    out = api.revise_item(approved.item_id, Req("say we placed 40 platform engineers"))
    after = db.get_item(conn, approved.item_id)
    assert out["applied"] is False and "not applied" in out["note"] and out["stage"] == "pending"
    assert (after.subject, after.body, after.stage) == (approved.subject, approved.body, "pending")   # still approved, untouched
    assert len(m.prompts) == 2                                                                          # one repair attempt, no more
    assert [e for e in db.list_events(conn, approved.item_id) if e.event_type == "draft_edited"] == []


def test_revise_shows_the_models_own_note(conn, monkeypatch):
    Model(monkeypatch, answer(MIDDLE_A))
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    Model(monkeypatch, json.dumps({"subject": item.subject, "body": item.body,
                                   "note": "CSG's nearshore delivery is not an approved claim, so I did not add it."}))
    out = api.revise_item(item.item_id, Req("mention our nearshore delivery"))
    assert out["applied"] is True and "not an approved claim" in out["note"]


def test_a_failed_revision_is_still_a_502_that_changes_nothing(conn, monkeypatch):
    from fastapi import HTTPException
    campaign, approved = _approved(conn, monkeypatch)
    Model(monkeypatch, None)
    with pytest.raises(HTTPException) as exc:
        api.revise_item(approved.item_id, Req("shorter"))
    assert exc.value.status_code == 502
    after = db.get_item(conn, approved.item_id)
    assert after.stage == "pending" and after.body == approved.body


def test_an_edited_approved_email_via_revise_goes_back_for_approval(conn, monkeypatch):
    campaign, approved = _approved(conn, monkeypatch)
    shorter = approved.body.replace("Platform hires like that tend to take longer than a team expects.", "")
    Model(monkeypatch, json.dumps({"subject": approved.subject, "body": shorter, "note": ""}))
    out = api.revise_item(approved.item_id, Req("drop the second sentence"))
    assert out["stage"] == "needs_review" and out["returned_to_review"] is True


def test_the_existing_template_fallback_for_a_first_draft_is_unchanged(conn, monkeypatch):
    Model(monkeypatch, None)
    campaign, items = make(conn, "northwind.io")
    item = items["northwind.io"]
    assert item.personalized_from == "template_only" and item.stage == "needs_review" and item.body.endswith(SIG)
    assert [c.detail["source"] for c in checks(conn, item.item_id)] == ["campaign_creation"]     # format-only check
