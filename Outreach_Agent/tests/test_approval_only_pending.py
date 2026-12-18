"""A person's explicit approval is the ONLY way an existing item reaches ``pending``.

Regression for two bypasses that used to move an item on by themselves:

* ``draft_review.settle_after_edit`` (saving, revising or re-checking a draft) moved a ``needs_review`` item to
  ``pending`` (actor ``system``) when its draft was personalized and every other gate was clear;
* ``api._place_after_redraft`` (``/items/{id}/redraft``, ``/campaigns/{id}/redraft-generic``) did the same.

Both are tested here in the strongest case for the bypass -- a Hunter-confirmed address, research Research
stands behind, an item held only because its draft was the generic template, and a good company-specific
email -- and in the cases the recovery workflow creates: a company with no contact that a person adds a
hand-typed (unverified) contact to, with and without weak research (CallRail and Fullstory are exactly these).
Nothing here sends anything.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from outreach import api, db, draft_review, pipeline
from outreach.config import load_config
from outreach.models import ImportedProspect, OutreachEvent
from outreach.personalize import DraftedMessage

from test_draft_review import DOMAIN, PATHAI_BODY, PATHAI_SUBJECT, _prospect, _save, _sent, _setup


def _stage_changes(conn, item_id: str) -> list[OutreachEvent]:
    return [e for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]


def _stub_drafting(monkeypatch) -> None:
    """The model is never called: a redraft yields a good, personalized draft."""
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: DraftedMessage(
        subject=PATHAI_SUBJECT, body=PATHAI_BODY, personalized_from="pain_summary"))
    monkeypatch.setattr(api.personalize, "revise_message", lambda cfg, p, **k: DraftedMessage(
        subject=PATHAI_SUBJECT, body=PATHAI_BODY, personalized_from="revision"))


# every way of saving, editing or redrafting an email ---------------------------------------------------

def _save_by_hand(item_id: str) -> dict:
    return _save(item_id)


def _revise(item_id: str) -> dict:
    return api.revise_item(item_id, api.ReviseRequest(instruction="make it about their pathology work"))


def _recheck(item_id: str) -> dict:
    return api.recheck_draft(item_id)


def _save_through_the_contact_route(item_id: str) -> dict:
    return api.add_manual_contact(item_id, api.ManualContactRequest(subject=PATHAI_SUBJECT, body=PATHAI_BODY))


def _redraft(item_id: str) -> dict:
    return api.redraft_item(item_id)


def _redraft_generic(item_id: str) -> dict:
    return api.redraft_generic_items("camp1")


ROUTES = [_save_by_hand, _revise, _recheck, _save_through_the_contact_route, _redraft, _redraft_generic]
ids = [f.__name__.lstrip("_") for f in ROUTES]


def _prepare_for_recheck(conn, item_id: str, route) -> None:
    """A re-check judges the draft already stored, so that one needs the good text in place first."""
    if route is _recheck:
        db.update_item_fields(conn, item_id, subject=PATHAI_SUBJECT, body=PATHAI_BODY, personalized_from="revision")


@pytest.mark.parametrize("route", ROUTES, ids=ids)
def test_a_hunter_valid_strongly_researched_item_with_a_good_draft_still_waits_for_a_person(conn, monkeypatch, route):
    """The strongest case for a bypass: every gate is clear, and the item still stays in Manual Review."""
    sent = _sent(monkeypatch)
    _stub_drafting(monkeypatch)
    item_id = _setup(conn, monkeypatch)                                    # valid address, template_only draft
    _prepare_for_recheck(conn, item_id, route)

    result = route(item_id)

    assert db.get_item(conn, item_id).stage == "needs_review"
    assert result.get("stage", "needs_review") == "needs_review" and not result.get("promoted")
    assert _stage_changes(conn, item_id) == []                              # nothing moved it, not even "system"
    assert sent == []

    # Only a person's approval moves it, and it is recorded as theirs.
    api.approve_item(item_id)
    moves = _stage_changes(conn, item_id)
    assert [(e.from_stage, e.to_stage, e.actor) for e in moves] == [("needs_review", "pending", "user")]
    assert sent == []                                                       # Pending is still not sending


@pytest.mark.parametrize("route", ROUTES, ids=ids)
def test_the_draft_is_still_saved_and_checked_it_just_never_approves(conn, monkeypatch, route):
    """The fix removes the move, not the help: the edit is stored and the verdict is still reported."""
    _sent(monkeypatch)
    _stub_drafting(monkeypatch)
    item_id = _setup(conn, monkeypatch)
    _prepare_for_recheck(conn, item_id, route)

    result = route(item_id)

    item = db.get_item(conn, item_id)
    assert (item.subject, item.body) == (PATHAI_SUBJECT, PATHAI_BODY)
    if route in (_save_by_hand, _revise, _recheck, _save_through_the_contact_route):
        assert result["personalization"] == "resolved" and result["still_held_for"] == []
        assert [e.detail["personalization"] for e in db.list_events(conn, item_id)
                if e.event_type == draft_review.EDIT_EVENT] == ["resolved"]


def test_settling_an_edit_reports_ready_but_leaves_the_stage_alone(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    item = db.get_item(conn, item_id)
    db.update_item_fields(conn, item_id, subject=PATHAI_SUBJECT, body=PATHAI_BODY, personalized_from="manual_edit")

    settled = draft_review.settle_after_edit(
        conn, load_config(), item, db.get_prospect(conn, DOMAIN), subject=PATHAI_SUBJECT, body=PATHAI_BODY, source="manual")

    assert settled.stage == "needs_review" and settled.promoted is False
    assert settled.personalization == "resolved" and settled.still_held_for == []
    assert db.get_item(conn, item_id).stage == "needs_review"


# CallRail / Fullstory: no contact, a hand-typed (unverified) contact -----------------------------------

def _no_contact_prospect(*, weak: bool) -> ImportedProspect:
    raw: dict = {"contacts": [], "handoff": {"advanced": True, "review_required": weak}}
    return ImportedProspect(
        research_domain=DOMAIN, name="PathAI", tier="B", score=65, industry="Digital pathology", region="Boston, MA",
        description=("PathAI builds AI-powered research tools and diagnostics that help pathologists detect cancer "
                     "and plan treatment, with a lab network and drug-development partnerships."),
        open_reqs=[{"title": "Machine Learning Engineer"}, {"title": "Pathology Data Annotator"}],
        advanced=True, raw_prospect=raw)


TYPED = dict(name="Dana Reyes", position="Head of Talent Acquisition", email="dana.reyes@pathai.com",
             source_detail="the company's team page", notes="met at a conference")


@pytest.mark.parametrize("weak", [False, True], ids=["fullstory_like", "callrail_like_weak_research"])
@pytest.mark.parametrize("route", ROUTES, ids=ids)
def test_a_company_with_no_contact_and_a_typed_contact_can_never_reach_pending_without_approval(
        conn, monkeypatch, route, weak):
    sent = _sent(monkeypatch)
    _stub_drafting(monkeypatch)
    item_id = _setup(conn, monkeypatch, prospect=_no_contact_prospect(weak=weak), to_email=None)
    assert db.get_item(conn, item_id).stage == "needs_review"
    assert "needs_contact" in api.campaign_items("camp1")[0]["hold_reasons"]

    # The person adds a contact and writes the email by hand: unverified, never approved.
    added = api.add_manual_contact(item_id, api.ManualContactRequest(subject=PATHAI_SUBJECT, body=PATHAI_BODY, **TYPED))
    assert added["stage"] == "needs_review" and added["unverified"] is True
    assert db.get_item(conn, item_id).to_email == "dana.reyes@pathai.com"
    assert db.get_item(conn, item_id).stage == "needs_review"

    # ... and then every other way of saving or redrafting.
    _prepare_for_recheck(conn, item_id, route)
    route(item_id)
    assert db.get_item(conn, item_id).stage == "needs_review"
    assert _stage_changes(conn, item_id) == []
    holds = api.campaign_items("camp1")[0]["hold_reasons"]
    assert holds and "needs_contact" not in holds and "unknown_recipient" in holds     # an unverified address holds it

    # Nothing is sent, and a send run finds nothing to send.
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == [] and stats.sent == 0

    # Explicit approval is the one way in, and it records exactly what was approved: an unverified address.
    api.approve_item(item_id)
    assert db.get_item(conn, item_id).stage == "pending"
    moves = _stage_changes(conn, item_id)
    assert [(e.from_stage, e.to_stage, e.actor) for e in moves] == [("needs_review", "pending", "user")]
    assert moves[0].detail["recipient"] == "dana.reyes@pathai.com" and moves[0].detail["verification"] is None


def test_an_item_with_no_contact_cannot_be_approved_at_all(conn, monkeypatch):
    from fastapi import HTTPException
    _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch, prospect=_no_contact_prospect(weak=False), to_email=None)
    _save(item_id)                                          # a good email, still nobody to send it to
    with pytest.raises(HTTPException) as exc:
        api.approve_item(item_id)
    assert exc.value.status_code == 400
    assert db.get_item(conn, item_id).stage == "needs_review"


def test_the_typed_contact_is_still_unverified_after_every_save_and_redraft(conn, monkeypatch):
    _sent(monkeypatch)
    _stub_drafting(monkeypatch)
    item_id = _setup(conn, monkeypatch, prospect=_no_contact_prospect(weak=False), to_email=None)
    api.add_manual_contact(item_id, api.ManualContactRequest(**TYPED))
    _save(item_id)
    api.redraft_item(item_id)
    api.recheck_draft(item_id)
    typed = [c for c in db.get_prospect(conn, DOMAIN).raw_prospect["contacts"] if c["email"] == "dana.reyes@pathai.com"]
    assert len(typed) == 1 and typed[0]["verification"] is None and typed[0]["source"] == "manual"
    assert api.campaign_items("camp1")[0]["recipient_status"] != "valid"


# a structural guard -------------------------------------------------------------------------------------

SRC = Path(api.__file__).resolve().parent


def test_the_only_code_that_moves_an_item_to_pending_is_the_persons_approval():
    """Every `set_stage(..., "pending", ...)` in the package: only `approve_item`, always as the person. A new one
    anywhere else fails here, so a future shortcut is a deliberate, reviewed change."""
    found: list[tuple[str, str, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r'set_stage\(\s*[^,]+,\s*[^,]+,\s*"pending"\s*,\s*actor\s*=\s*([^,\)]+)', text):
            line = text.count("\n", 0, m.start()) + 1
            func = re.findall(r"^def (\w+)", text[:m.start()], flags=re.M)[-1]
            found.append((path.name, func, m.group(1).strip()))
    assert found == [("api.py", "approve_item", '"user"')], found


# --- new items always start in Manual Review ------------------------------------------------------------------

def test_campaign_creation_never_chooses_pending():
    """The one place that builds items for a real campaign has no way to pick `pending` any more. Items are made by
    ``ingest._create_items`` -- the single builder behind campaign creation AND "add prospects to a campaign"."""
    import inspect
    from outreach import ingest
    for fn in (ingest.create_campaign_from_prospects, ingest.add_prospects_to_campaign, ingest._create_items):
        assert not re.search(r'stage\s*=.*"pending"', inspect.getsource(fn)), f"{fn.__name__} must not create a pending item"
    assert 'stage="needs_review"' in inspect.getsource(ingest._create_items)
    assert "OutreachItem(" not in inspect.getsource(ingest.create_campaign_from_prospects)   # it only goes through the builder
    assert "OutreachItem(" not in inspect.getsource(ingest.add_prospects_to_campaign)


# --- an approved email that is edited needs approving again ---------------------------------------------------

def _approved(conn, monkeypatch, *, verification="valid"):
    """An item a person approved: created in review, then approved through the one route. (The caller has
    already made `_sent(monkeypatch)`, so the list it holds is the one every send goes to.)"""
    item_id = _setup(conn, monkeypatch, prospect=_prospect(verification=verification),
                     personalized_from="pain_summary", subject=PATHAI_SUBJECT, body=PATHAI_BODY)
    api.approve_item(item_id)
    assert db.get_item(conn, item_id).stage == "pending"
    return item_id


def _edit_by_hand(item_id):
    return _save(item_id, subject="A different subject about PathAI's pathology roles")


def _edit_by_instruction(item_id):
    return api.revise_item(item_id, api.ReviseRequest(instruction="shorter"))


def _edit_through_the_contact_route(item_id):
    return api.add_manual_contact(item_id, api.ManualContactRequest(
        subject="A different subject about PathAI's pathology roles", body=PATHAI_BODY))


def _redraft_changes_text(item_id):
    return api.redraft_item(item_id)


def _redraft_generic_changes_text(item_id):
    return api.redraft_generic_items("camp1")


EDITS = [_edit_by_hand, _edit_by_instruction, _edit_through_the_contact_route, _redraft_changes_text,
         _redraft_generic_changes_text]


@pytest.mark.parametrize("edit", EDITS, ids=[f.__name__.lstrip("_") for f in EDITS])
def test_editing_an_approved_pending_email_sends_it_back_and_it_needs_approving_again(conn, monkeypatch, edit):
    sent = _sent(monkeypatch)
    monkeypatch.setattr(api.personalize, "revise_message", lambda cfg, p, **k: DraftedMessage(
        subject="Revised subject for PathAI", body=PATHAI_BODY + "\nP.S. Happy to share examples.",
        personalized_from="revision"))
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: DraftedMessage(
        subject="Fresh subject for PathAI", body=PATHAI_BODY + "\nP.S. Fresh.", personalized_from="template_only"))
    item_id = _approved(conn, monkeypatch)
    if edit is _redraft_generic_changes_text:
        db.update_item_fields(conn, item_id, personalized_from="template_only")     # the bulk route's only targets

    edit(item_id)

    assert db.get_item(conn, item_id).stage == "needs_review"
    last = _stage_changes(conn, item_id)[-1]
    assert (last.from_stage, last.to_stage, last.actor) == ("pending", "needs_review", "system")
    assert last.detail["edited_after_approval"] is True
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == []                                       # the old approval is not enough for the new text

    api.approve_item(item_id)                               # approving again is the way back, and it is recorded
    moves = [(e.from_stage, e.to_stage, e.actor) for e in _stage_changes(conn, item_id)]
    assert moves == [("needs_review", "pending", "user"), ("pending", "needs_review", "system"),
                     ("needs_review", "pending", "user")]
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert len(sent) == 1


def test_an_edited_approval_of_an_unconfirmed_address_is_recorded_again(conn, monkeypatch):
    """An accept-all address is sent only with a person's approval of that exact address: the approval of the old
    text does not carry over to the edited one, and the new approval records the address again."""
    sent = _sent(monkeypatch)
    item_id = _approved(conn, monkeypatch, verification="accept_all")
    _edit_by_hand(item_id)
    assert db.get_item(conn, item_id).stage == "needs_review"
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == []

    api.approve_item(item_id)
    approvals = [e for e in _stage_changes(conn, item_id) if e.to_stage == "pending" and e.actor == "user"]
    assert len(approvals) == 2 and approvals[-1].detail["recipient"] == "dana@pathai.com"
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert len(sent) == 1


def test_an_edit_to_an_item_that_was_never_approved_changes_nothing_about_its_stage(conn, monkeypatch):
    _sent(monkeypatch)
    item_id = _setup(conn, monkeypatch, personalized_from="pain_summary", subject=PATHAI_SUBJECT, body=PATHAI_BODY)
    result = _edit_by_hand(item_id)
    assert result["stage"] == "needs_review" and result["returned_to_review"] is False
    assert _stage_changes(conn, item_id) == []


def test_a_sent_item_cannot_be_edited_or_sent_back(conn, monkeypatch):
    from fastapi import HTTPException
    _sent(monkeypatch)
    item_id = _approved(conn, monkeypatch)
    db.set_stage(conn, item_id, "sent", actor="system")
    with pytest.raises(HTTPException) as exc:
        _edit_by_hand(item_id)
    assert exc.value.status_code == 400 and db.get_item(conn, item_id).stage == "sent"
