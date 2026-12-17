"""The last check before an email leaves (``pipeline.send_campaign`` -> ``recipients.send_block``).

Whatever put an item in ``pending`` -- an approval, a redraft, an import, a row from before these rules --
Send writes only to an address that can be used, that is the one the draft was prepared for, and, when Hunter
has not confirmed it (accept-all, unknown), that a person approved *by name*. An item Send may not email goes
back to ``needs_review`` with the reason in its audit trail: nothing is sent, nothing is marked failed,
nothing is deleted.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from outreach import api, db, pipeline, recipients
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem

ADDR = "cto@onetrust.example"


@pytest.fixture
def world(conn, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]) or "mid")
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)
    cfg = load_config()
    cfg.raw["sending"]["dry_run"] = False
    db.create_campaign(conn, Campaign(campaign_id="c1", channel="email"))

    class W:
        pass

    w = W()
    w.conn, w.sent, w.cfg = conn, sent, cfg
    return w


def prospect(w, domain="onetrust.example", email=ADDR, verification="accept_all"):
    contacts = [{"email": email, "verification": verification}] if email else []
    db.upsert_prospect(w.conn, ImportedProspect(
        research_domain=domain, name=domain, contact_email=email, raw_prospect={"contacts": contacts}))


def pending_item(w, domain="onetrust.example", to_email=ADDR, approved_by=None, approved_address=None,
                 item_id="i1"):
    """A ``pending`` item, moved there by ``approved_by`` ("user" or "system"); ``approved_address`` is what
    the approval recorded (None = an approval from before the address was kept)."""
    item = OutreachItem(item_id=item_id, campaign_id="c1", research_domain=domain, stage="needs_review",
                        subject="s", body="b", to_email=to_email, personalized_from="pain_summary")
    db.create_item(w.conn, item)
    detail = {"reason": "manually approved from needs review"}
    if approved_address:
        detail["recipient"] = approved_address
    if approved_by:
        db.set_stage(w.conn, item_id, "pending", actor=approved_by, detail=detail)
    else:
        w.conn.update("outreach_items", {"stage": "pending"}, item_id=f"eq.{item_id}")  # no audit row at all
    return item


def send(w):
    return pipeline.send_campaign(w.conn, w.cfg, "c1")


def stage(w, item_id="i1"):
    return db.get_item(w.conn, item_id).stage


# --- an address Hunter confirmed follows the normal rules ------------------------------------

def test_a_valid_address_is_sent_without_any_approval(world):
    prospect(world, verification="valid")
    pending_item(world, approved_by=None)
    stats = send(world)
    assert world.sent == [ADDR] and stats.sent == 1 and stats.held == {} and stage(world) == "sent"


# --- the OneTrust case: pending on an accept-all address ---------------------------------------

def test_a_pending_accept_all_address_is_not_sent_just_because_it_is_pending(world):
    prospect(world)
    pending_item(world, approved_by=None)
    stats = send(world)
    assert world.sent == [] and stats.sent == 0 and stats.failed == 0
    assert "accept-all" in stats.held["onetrust.example"]
    assert stage(world) == "needs_review"


def test_an_approval_from_before_the_address_was_recorded_does_not_count(world):
    """OneTrust was approved by a person, but the approval never said which address: not enough."""
    prospect(world)
    pending_item(world, approved_by="user", approved_address=None)
    send(world)
    assert world.sent == [] and stage(world) == "needs_review"


def test_the_system_putting_an_item_in_pending_is_not_an_approval(world):
    prospect(world)
    pending_item(world, approved_by="system", approved_address=ADDR)
    send(world)
    assert world.sent == [] and stage(world) == "needs_review"


def test_a_persons_approval_of_this_very_address_lets_it_go(world):
    prospect(world)
    pending_item(world, approved_by="user", approved_address=ADDR)
    stats = send(world)
    assert world.sent == [ADDR] and stats.sent == 1 and stage(world) == "sent"


def test_approval_of_another_address_does_not_carry_over(world):
    prospect(world)
    pending_item(world, approved_by="user", approved_address="someone.else@onetrust.example")
    send(world)
    assert world.sent == [] and stage(world) == "needs_review"


@pytest.mark.parametrize("verification", [None, "unknown", "webmail"])
def test_unknown_verification_needs_the_same_approval(world, verification):
    prospect(world, verification=verification)
    pending_item(world, approved_by=None)
    send(world)
    assert world.sent == [] and stage(world) == "needs_review"
    api_item = db.get_item(world.conn, "i1")
    assert api_item.to_email == ADDR            # the draft and its recipient are kept for the reviewer


# --- an address that can never be used ---------------------------------------------------------------

@pytest.mark.parametrize("verification", ["invalid", "disposable"])
def test_an_invalid_address_is_never_sent_even_when_approved(world, verification):
    prospect(world, verification=verification)
    pending_item(world, approved_by="user", approved_address=ADDR)
    stats = send(world)
    assert world.sent == [] and stats.failed == 0 and stage(world) == "needs_review"
    assert db.get_item(world.conn, "i1").to_email is None   # no recipient is shown for it any more
    assert stats.held["onetrust.example"].startswith("no contact email that can be used")


def test_a_malformed_address_is_never_sent(world):
    prospect(world, email="not-an-address", verification="valid")
    pending_item(world, to_email="not-an-address", approved_by="user", approved_address="not-an-address")
    send(world)
    assert world.sent == []


# --- a different person than the one the draft was prepared for ----------------------------------------

def test_a_changed_valid_address_is_held_and_the_new_one_shown(world):
    prospect(world, email="new.person@onetrust.example", verification="valid")
    pending_item(world, to_email="old.person@onetrust.example")
    stats = send(world)
    assert world.sent == [] and "changed" in stats.held["onetrust.example"]
    item = db.get_item(world.conn, "i1")
    assert item.stage == "needs_review" and item.to_email == "new.person@onetrust.example"


# --- what Send leaves behind --------------------------------------------------------------------------------

def test_a_held_item_keeps_its_draft_and_says_why_in_its_audit_trail(world):
    prospect(world)
    pending_item(world, approved_by=None)
    send(world)
    item = db.get_item(world.conn, "i1")
    assert (item.subject, item.body) == ("s", "b") and item.sent_at is None and item.error is None
    moves = [e for e in db.list_events(world.conn, "i1") if e.to_stage == "needs_review"]
    assert moves and moves[-1].actor == "system"
    assert moves[-1].detail["send_blocked"] == "approval_required" and moves[-1].detail["previous_recipient"] == ADDR


def test_one_held_item_does_not_stop_the_rest_and_a_second_send_does_nothing_more(world):
    prospect(world)
    prospect(world, domain="fine.example", email="a@fine.example", verification="valid")
    pending_item(world, approved_by=None)
    pending_item(world, domain="fine.example", to_email="a@fine.example", item_id="i2")
    first = send(world)
    assert world.sent == ["a@fine.example"] and (first.sent, first.skipped) == (1, 1)
    again = send(world)
    assert again.total == 0 and world.sent == ["a@fine.example"]


def test_the_synthetic_test_campaign_is_not_held(world):
    prospect(world, domain="test-pending.csg-internal.invalid", email="owner@example.test", verification=None)
    pending_item(world, domain="test-pending.csg-internal.invalid", to_email="owner@example.test")
    send(world)
    assert world.sent == ["owner@example.test"]


# --- approving in place, and what the board shows ----------------------------------------------------------

def test_approving_a_blocked_pending_item_records_the_address_and_lets_it_go(world):
    prospect(world)
    pending_item(world, approved_by="user", approved_address=None)          # the OneTrust situation
    assert api.campaign_items("c1")[0]["send_blocked"] is True
    assert api.approve_item("i1") == {"status": "ok"}
    [row] = api.campaign_items("c1")
    assert row["stage"] == "pending" and row["send_blocked"] is False and row["recipient_approved"] is True
    send(world)
    assert world.sent == [ADDR]
    approval = [e for e in db.list_events(world.conn, "i1") if e.actor == "user" and e.to_stage == "pending"][-1]
    assert approval.detail["recipient"] == ADDR and approval.detail["verification"] == "accept_all"


def test_a_pending_item_that_needs_no_approval_cannot_be_approved(world):
    prospect(world, verification="valid")
    pending_item(world)
    with pytest.raises(HTTPException) as err:
        api.approve_item("i1")
    assert err.value.status_code == 400


def test_the_board_names_what_is_wrong_with_each_recipient(world):
    prospect(world, domain="a.example", email="a@a.example", verification="accept_all")
    prospect(world, domain="u.example", email="u@u.example", verification=None)
    prospect(world, domain="i.example", email="i@i.example", verification="invalid")
    prospect(world, domain="n.example", email=None)
    prospect(world, domain="v.example", email="v@v.example", verification="valid")
    for i, (domain, addr) in enumerate([("a.example", "a@a.example"), ("u.example", "u@u.example"),
                                        ("i.example", "i@i.example"), ("n.example", None),
                                        ("v.example", "v@v.example")]):
        item = OutreachItem(item_id=f"r{i}", campaign_id="c1", research_domain=domain, stage="needs_review",
                            to_email=addr, personalized_from="pain_summary")
        db.create_item(world.conn, item)
    rows = {r["research_domain"]: r for r in api.campaign_items("c1")}
    assert {d: r["hold_reasons"] for d, r in rows.items()} == {
        "a.example": ["accept_all_recipient"], "u.example": ["unknown_recipient"],
        "i.example": ["invalid_recipient"], "n.example": ["needs_contact"], "v.example": ["awaiting_approval"]}
    assert rows["a.example"]["verification"] == "accept_all" and rows["a.example"]["recipient_status"] == "unverified"
    assert rows["i.example"]["recipient"] is None and rows["n.example"]["recipient"] is None


def test_a_valid_pending_item_shows_no_hold(world):
    prospect(world, verification="valid")
    pending_item(world)
    [row] = api.campaign_items("c1")
    assert row["hold_reasons"] == [] and row["send_blocked"] is False and row["recipient_status"] == "valid"


# --- the rule itself --------------------------------------------------------------------------------------------

def test_approved_address_reads_only_the_latest_move_into_pending():
    class E:
        def __init__(self, actor, recipient=None):
            self.event_type, self.to_stage, self.actor = "stage_change", "pending", actor
            self.detail = {"recipient": recipient} if recipient else {}

    assert recipients.approved_address([]) is None
    assert recipients.approved_address([E("user", "a@x.example")]) == "a@x.example"
    assert recipients.approved_address([E("user", "a@x.example"), E("system")]) is None
    assert recipients.approved_address([E("system"), E("user", "b@x.example")]) == "b@x.example"
