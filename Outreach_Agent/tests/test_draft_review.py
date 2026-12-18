"""Fixing a held draft is reported -- and never approves it.

An item sits in ``needs_review`` for independent reasons (recipient, research, personalization). An edit
(an instruction sent to /revise, text saved by hand, a re-check) is judged by one rule (``draft_review``): a
real, company-specific message. The verdict and what else still holds the item are reported, but **the item
never moves**: only a person's explicit approval (``POST /items/{id}/approve``) puts it in ``pending``.
The final send gate stays as it was.
"""

from __future__ import annotations

import pytest

from outreach import api, db, draft_review, personalize, pipeline
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachEvent, OutreachItem
from outreach.personalize import DraftedMessage

DOMAIN = "pathai.com"
SIGNATURE = personalize._sender_signature(load_config())

PATHAI_SUBJECT = "Staffing PathAI's machine learning and pathology data roles"
PATHAI_BODY = (
    "Hi Dana,\n\n"
    "PathAI's work applying machine learning to pathology, so that pathologists can reach faster and more "
    "accurate cancer diagnoses, is the kind of work that is hard to staff. I noticed you are hiring a Machine "
    "Learning Engineer and a Pathology Data Annotator in Boston.\n\n"
    "CSG places engineers who have shipped machine learning in regulated healthcare settings. Would a short "
    "call next week be useful to compare notes on those two roles?\n\n"
    f"Best,\n{SIGNATURE}"
)


def _prospect(*, verification: str | None = "valid", email: str | None = "dana@pathai.com", review: bool = False,
              description: str | None = (
                  "PathAI builds AI-powered research tools and diagnostics that help pathologists detect cancer "
                  "and plan treatment, with a lab network and drug-development partnerships."),
              ) -> ImportedProspect:
    contacts = [{"email": email, "verification": verification}] if email else []
    raw: dict = {"contacts": contacts}
    if review:
        raw["handoff"] = {"advanced": True, "review_required": True}
    return ImportedProspect(
        research_domain=DOMAIN, name="PathAI", tier="A", score=88, industry="Digital pathology",
        region="Boston, MA", description=description, contact_email=email, contact_name="Dana",
        open_reqs=[{"title": "Machine Learning Engineer"}, {"title": "Pathology Data Annotator"}],
        raw_prospect=raw)


def _setup(conn, monkeypatch, *, prospect: ImportedProspect | None = None, stage: str = "needs_review",
           personalized_from: str = "template_only", to_email: str | None = "dana@pathai.com",
           subject: str | None = None, body: str | None = None) -> str:
    monkeypatch.setattr(db, "connect", lambda: conn)
    prospect = prospect or _prospect()
    db.upsert_prospect(conn, prospect)
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="East Coast", research_run_id="run1"))
    fallback = personalize._fallback_template(prospect, SIGNATURE)
    db.create_item(conn, OutreachItem(
        item_id="item1", campaign_id="camp1", research_domain=DOMAIN, stage=stage,
        subject=subject or fallback.subject, body=body or fallback.body,
        personalized_from=personalized_from, to_email=to_email))
    return "item1"


def _sent(monkeypatch) -> list[dict]:
    """Every email that would leave: nothing may."""
    calls: list[dict] = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: calls.append(k) or "msg-1")
    return calls


def _save(item_id: str, subject: str = PATHAI_SUBJECT, body: str = PATHAI_BODY) -> dict:
    return api.save_draft(item_id, api.DraftRequest(subject=subject, body=body))


# --- the PathAI case ---------------------------------------------------------------------------------

def test_pathai_manual_edit_is_resolved_but_the_item_stays_in_review(conn, monkeypatch):
    """The PathAI card: a hand-written, company-specific email on a Hunter-valid address with strong research.
    Every hold is cleared and it still does NOT move: a person approves it."""
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch)

    result = _save(item_id)

    assert result["stage"] == "needs_review" and result["promoted"] is False
    assert result["personalization"] == "resolved" and result["still_held_for"] == []
    assert result["send_blocked"] is False
    item = db.get_item(conn, item_id)
    assert item.stage == "needs_review"
    assert (item.subject, item.body) == (PATHAI_SUBJECT, PATHAI_BODY)
    assert item.personalized_from == "manual_edit"
    assert item.to_email == "dana@pathai.com"
    assert sent == []


def test_pathai_instruction_edit_through_revise_stays_in_review_too(conn, monkeypatch):
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch)
    monkeypatch.setattr(api.personalize, "revise_message", lambda cfg, p, **k: DraftedMessage(
        subject=PATHAI_SUBJECT, body=PATHAI_BODY, personalized_from="revision"))

    result = api.revise_item(item_id, api.ReviseRequest(instruction="write it about their pathology work"))

    assert result["stage"] == "needs_review" and result["promoted"] is False
    assert result["personalization"] == "resolved"
    assert db.get_item(conn, item_id).stage == "needs_review"
    assert sent == []


def test_an_edit_leaves_no_stage_change_in_the_audit_trail(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _save(item_id)

    events = db.list_events(conn, item_id)
    assert [e for e in events if e.event_type == "stage_change"] == []
    edits = [e for e in events if e.event_type == draft_review.EDIT_EVENT]
    assert len(edits) == 1 and edits[0].detail["personalization"] == "resolved"
    assert edits[0].actor == "user" and edits[0].to_stage == "needs_review"


def test_only_a_persons_approval_moves_it_and_the_final_gate_still_holds(conn, monkeypatch):
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch)
    _save(item_id)
    assert db.get_item(conn, item_id).stage == "needs_review"
    api.approve_item(item_id)                                   # the person's explicit approval
    moves = [e for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]
    assert [(e.from_stage, e.to_stage, e.actor) for e in moves] == [("needs_review", "pending", "user")]
    assert db.get_item(conn, item_id).stage == "pending"
    # Hunter now says the address is invalid: the check before the email still refuses it.
    db.upsert_prospect(conn, _prospect(verification="invalid"))

    stats = pipeline.send_campaign(conn, load_config(), "camp1")

    assert sent == [] and stats.sent == 0 and stats.held
    assert db.get_item(conn, item_id).stage == "needs_review"


# --- a message that is not personalized stays --------------------------------------------------------

def _stays(conn, item_id: str, result: dict, *problem: str) -> None:
    assert result["stage"] == "needs_review" and result["promoted"] is False
    assert result["personalization"] == "unresolved"
    assert set(problem) <= set(result["problems"])
    assert db.get_item(conn, item_id).stage == "needs_review"
    assert not [e for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]


def test_the_generic_template_with_the_company_name_stays(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    generic = personalize._fallback_template(_prospect(), SIGNATURE)

    result = _save(item_id, generic.subject, generic.body)

    _stays(conn, item_id, result, "generic_template")
    assert "generic_draft" in result["hold_reasons"]


def test_the_template_with_a_few_words_changed_stays(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    generic = personalize._fallback_template(_prospect(), SIGNATURE)
    body = generic.body.replace("Worth a quick 15-minute call", "Would you be open to a 15-minute call")

    _stays(conn, item_id, _save(item_id, "Hiring support for PathAI", body), "generic_template")


def test_a_generic_pitch_that_only_names_the_company_stays(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    body = ("Hi Dana,\n\nWe help growing organizations like PathAI scale quickly. Our recruiters have placed "
            "hundreds of professionals across many functions, and our process is fast, flexible and "
            "transparent from the first conversation to the first day. If your priorities change this "
            "quarter, we would be glad to share how our approach has worked for others in a brief call.\n\n"
            f"Best,\n{SIGNATURE}")

    _stays(conn, item_id, _save(item_id, "A partner for PathAI's growth", body), "no_company_specifics")


@pytest.mark.parametrize("placeholder", ["{{contact_name}}", "[Company Name]", "<first name>", "{first_name}",
                                         "BODY_UNAVAILABLE"])
def test_an_unresolved_placeholder_stays(conn, monkeypatch, placeholder):
    item_id = _setup(conn, monkeypatch)
    body = PATHAI_BODY.replace("Hi Dana", f"Hi {placeholder}")

    _stays(conn, item_id, _save(item_id, body=body), "unresolved_placeholder")


def test_a_placeholder_in_the_subject_stays(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _stays(conn, item_id, _save(item_id, subject="A question for [Company]"), "unresolved_placeholder")


@pytest.mark.parametrize("subject, problem", [("Hello", "missing_subject"),
                                              ("Two\nlines here", "invalid_subject"),
                                              ("x " * 150, "invalid_subject")])
def test_a_meaningless_subject_stays(conn, monkeypatch, subject, problem):
    item_id = _setup(conn, monkeypatch)
    _stays(conn, item_id, _save(item_id, subject=subject), problem)


def test_a_one_line_message_stays(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _stays(conn, item_id, _save(item_id, body="Hi Dana, can we talk about hiring? Thanks."), "missing_body")


def test_the_signature_alone_does_not_make_a_message_long_enough(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _stays(conn, item_id, _save(item_id, body=f"Hi Dana, let's talk.\n\nBest,\n{SIGNATURE}"), "missing_body")


def test_an_empty_save_is_refused(conn, monkeypatch):
    from fastapi import HTTPException
    item_id = _setup(conn, monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _save(item_id, subject="  ", body="")
    assert exc.value.status_code == 400
    assert db.get_item(conn, item_id).personalized_from == "template_only"


def test_a_company_with_nothing_known_cannot_be_checked_so_it_stays(conn, monkeypatch):
    """No description, angle or reasons to compare with: the check never guesses, a person approves."""
    bare = ImportedProspect(research_domain=DOMAIN, name="PathAI", contact_email="dana@pathai.com",
                            raw_prospect={"contacts": [{"email": "dana@pathai.com", "verification": "valid"}]})
    item_id = _setup(conn, monkeypatch, prospect=bare)

    _stays(conn, item_id, _save(item_id), "no_company_specifics")


# --- other reasons for review are never overridden ---------------------------------------------------

@pytest.mark.parametrize("prospect, held_for", [
    (_prospect(email=None), "needs_contact"),
    (_prospect(verification="invalid"), "invalid_recipient"),
    (_prospect(verification="disposable"), "invalid_recipient"),
    (_prospect(verification="accept_all"), "accept_all_recipient"),
    (_prospect(verification="unknown"), "unknown_recipient"),
    (_prospect(verification=None), "unknown_recipient"),
    (_prospect(review=True), "weak_research"),
])
def test_a_good_message_does_not_override_another_reason(conn, monkeypatch, prospect, held_for):
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch, prospect=prospect)

    result = _save(item_id)

    assert result["stage"] == "needs_review" and result["promoted"] is False
    assert result["personalization"] == "resolved"          # the personalization part is settled ...
    assert held_for in result["still_held_for"]             # ... and the other reason is still named
    assert held_for in result["hold_reasons"] and "generic_draft" not in result["hold_reasons"]
    assert db.get_item(conn, item_id).stage == "needs_review"
    assert not [e for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]
    assert sent == []


def test_a_changed_recipient_needs_a_person_again(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch, to_email="old.contact@pathai.com")

    result = _save(item_id)

    assert result["stage"] == "needs_review" and "recipient_changed" in result["still_held_for"]
    assert db.get_item(conn, item_id).to_email == "old.contact@pathai.com"   # not silently replaced


def test_accept_all_is_released_only_by_a_persons_approval(conn, monkeypatch):
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch, prospect=_prospect(verification="accept_all"))
    _save(item_id)
    assert db.get_item(conn, item_id).stage == "needs_review"

    api.approve_item(item_id)        # the existing person's approval, recording the address

    assert db.get_item(conn, item_id).stage == "pending"
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    assert stats.sent == 1 and len(sent) == 1


def test_an_item_held_for_something_else_is_not_moved_by_any_edit(conn, monkeypatch):
    """Its draft was never the problem (it was drafted well); only the recipient was."""
    item_id = _setup(conn, monkeypatch, prospect=_prospect(verification="accept_all"),
                     personalized_from="pain_summary", subject="Earlier subject here",
                     body=PATHAI_BODY)
    # Hunter later confirms the address: the edit still must not decide that for a person.
    db.upsert_prospect(conn, _prospect(verification="valid"))

    result = _save(item_id)

    assert result["stage"] == "needs_review" and result["personalization"] == "not_applicable"
    assert db.get_item(conn, item_id).stage == "needs_review"


def test_an_edit_to_an_approved_pending_item_sends_it_back_to_review(conn, monkeypatch):
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch, stage="pending", personalized_from="pain_summary", body=PATHAI_BODY,
                     subject=PATHAI_SUBJECT)

    result = _save(item_id, subject="A tighter subject about PathAI")

    assert result["stage"] == "needs_review" and result["returned_to_review"] is True and result["promoted"] is False
    item = db.get_item(conn, item_id)
    assert item.stage == "needs_review" and item.subject == "A tighter subject about PathAI"
    moves = [(e.from_stage, e.to_stage, e.actor, e.detail.get("edited_after_approval"))
             for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]
    assert moves == [("pending", "needs_review", "system", True)]
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == []                                            # it needs approving again before it can go


def test_saving_the_same_text_leaves_an_approved_item_pending(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch, stage="pending", personalized_from="pain_summary", body=PATHAI_BODY,
                     subject=PATHAI_SUBJECT)

    result = _save(item_id)                                      # identical subject and body

    assert result["stage"] == "pending" and result["returned_to_review"] is False
    # The edit is recorded, and so is the automatic quality check of the text (information only: no stage event).
    assert [e.event_type for e in db.list_events(conn, item_id)] == [draft_review.EDIT_EVENT, "draft_checked"]


# --- a first failed edit, then a good one ------------------------------------------------------------

def test_a_second_edit_that_fixes_it_is_resolved_and_still_waits_for_approval(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    generic = personalize._fallback_template(_prospect(), SIGNATURE)
    first = _save(item_id, generic.subject, generic.body)
    assert first["stage"] == "needs_review"
    # The first attempt is still held for personalization, and the card says so.
    assert "generic_draft" in api.campaign_items("camp1")[0]["hold_reasons"]

    second = _save(item_id)

    assert second["stage"] == "needs_review" and second["promoted"] is False
    assert second["personalization"] == "resolved"
    assert db.get_item(conn, item_id).stage == "needs_review"
    edits = [e for e in db.list_events(conn, item_id) if e.event_type == draft_review.EDIT_EVENT]
    assert [e.detail["personalization"] for e in edits] == ["unresolved", "resolved"]


def test_an_edited_draft_is_not_overwritten_by_the_bulk_redraft(conn, monkeypatch):
    """The bulk 'redraft generic' action spends searches on template-only items: an edited one is not one."""
    item_id = _setup(conn, monkeypatch)
    _save(item_id, "Hiring support for PathAI", PATHAI_BODY.replace("Machine Learning", "Machine"))
    assert db.get_item(conn, item_id).personalized_from == "manual_edit"
    monkeypatch.setattr(api.personalize, "draft_message", lambda *a, **k: pytest.fail("redrafted an edited draft"))

    assert api.redraft_generic_items("camp1")["checked"] == 0


# --- cards edited before this check existed ----------------------------------------------------------

def test_a_card_a_person_already_fixed_is_reported_resolved_by_a_recheck_and_stays(conn, monkeypatch):
    """Like the PathAI card on the board today: edited by instruction, nothing was recorded."""
    sent = _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch, personalized_from="revision", subject=PATHAI_SUBJECT, body=PATHAI_BODY)

    result = api.recheck_draft(item_id)

    assert result["stage"] == "needs_review" and result["promoted"] is False
    assert result["personalization"] == "resolved"
    assert db.get_item(conn, item_id).stage == "needs_review"
    assert (db.get_item(conn, item_id).subject, db.get_item(conn, item_id).body) == (PATHAI_SUBJECT, PATHAI_BODY)
    assert sent == []


def test_a_recheck_of_the_unchanged_template_stays(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    result = api.recheck_draft(item_id)
    assert result["stage"] == "needs_review" and "generic_template" in result["problems"]


def test_a_recheck_does_not_free_a_card_a_safety_check_put_back(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch, personalized_from="revision", subject=PATHAI_SUBJECT, body=PATHAI_BODY)
    db.add_event(conn, OutreachEvent(
        event_id="held-1", item_id=item_id, event_type="stage_change", from_stage="pending",
        to_stage="needs_review", actor="system",
        detail={"reason": "the recipient changed", "send_blocked": "recipient_changed"}))

    result = api.recheck_draft(item_id)

    assert result["stage"] == "needs_review" and result["personalization"] == "not_applicable"


def test_a_recheck_only_applies_to_a_card_in_review(conn, monkeypatch):
    from fastapi import HTTPException
    item_id = _setup(conn, monkeypatch, stage="pending", personalized_from="pain_summary")
    with pytest.raises(HTTPException) as exc:
        api.recheck_draft(item_id)
    assert exc.value.status_code == 400


# --- the content check on its own --------------------------------------------------------------------

def test_check_is_deterministic_and_names_what_the_message_states():
    cfg = load_config()
    first = draft_review.check(cfg, _prospect(), PATHAI_SUBJECT, PATHAI_BODY)
    assert first.personalized and len(first.specifics) >= draft_review.MIN_SPECIFIC_TERMS
    assert draft_review.check(cfg, _prospect(), PATHAI_SUBJECT, PATHAI_BODY) == first
    assert "cancer" in " ".join(first.specifics) or "cancer"[:6] in first.specifics


def test_check_without_a_cached_company_says_so():
    assert draft_review.check(load_config(), None, PATHAI_SUBJECT, PATHAI_BODY).problems == ("no_prospect",)


def test_the_senders_own_signature_is_not_company_specific():
    cfg = load_config()
    prospect = _prospect(description="Careers and Georgia staffing in Alpharetta.")
    body = ("Hi Dana,\n\nWe help companies hire. " + "Our recruiters work quickly on every request. " * 6 +
            f"\n\nBest,\n{SIGNATURE}")
    assert not draft_review.check(cfg, prospect, "Hiring help for you", body).personalized


# --- the board reads the same history ----------------------------------------------------------------

def test_a_legacy_revised_card_shows_awaiting_approval_not_generic_draft(conn, monkeypatch):
    _setup(conn, monkeypatch, personalized_from="revision", subject=PATHAI_SUBJECT, body=PATHAI_BODY)
    card = api.campaign_items("camp1")[0]
    assert card["stage"] == "needs_review" and card["hold_reasons"] == ["awaiting_approval"]


def test_a_template_card_still_shows_generic_draft(conn, monkeypatch):
    _setup(conn, monkeypatch)
    assert api.campaign_items("camp1")[0]["hold_reasons"] == ["generic_draft"]
