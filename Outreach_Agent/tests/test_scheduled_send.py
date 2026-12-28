"""Scheduled emails send themselves, and only the ones a person asked for."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import HTTPException

from outreach import api, db, pipeline, scheduled_send
from outreach.models import OutreachEvent, OutreachItem


@pytest.fixture(autouse=True)
def _setup(conn, monkeypatch):
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    monkeypatch.setattr(conn, "close", lambda: None, raising=False)
    scheduled_send._last_heartbeat = None


def card(conn, item_id="i1", stage="pending", at=None, campaign="c1"):
    conn.insert("outreach_items", [OutreachItem(
        item_id=item_id, campaign_id=campaign, research_domain=f"{item_id}.example", stage=stage,
        to_email=f"a@{item_id}.example", subject="s", body="b", scheduled_at=at).model_dump(mode="json")])


@pytest.fixture
def sends(monkeypatch):
    """What reaches the send path: each call's items, with the claim applied as the pipeline would."""
    mailed: list[str] = []

    def fake(conn, cfg, campaign_id, *, only, claim, **_):
        stats = pipeline.SendStats(total=len(only))
        for item in db.list_items(conn, campaign_id=campaign_id):
            if item.item_id in only and claim(item):
                mailed.append(item.item_id)
                stats.sent += 1
        return stats

    monkeypatch.setattr(pipeline, "send_campaign", fake)
    monkeypatch.setattr(scheduled_send, "load_config", lambda: None)
    return mailed


def later(minutes):
    return (db.utcnow() + timedelta(minutes=minutes)).isoformat() + "Z"


def test_a_scheduled_email_goes_once_when_its_time_comes(conn, sends):
    card(conn)
    api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(10)))
    assert scheduled_send.send_due(conn)["sent"] == 0
    assert scheduled_send.send_due(conn, now=db.utcnow() + timedelta(minutes=11))["sent"] == 1
    scheduled_send.send_due(conn, now=db.utcnow() + timedelta(minutes=12))
    assert sends == ["i1"]


def test_a_schedule_saved_as_a_reminder_never_fires(conn, sends):
    card(conn, at=later(-5))
    assert scheduled_send.send_due(conn)["sent"] == 0 and sends == []


def test_leaving_approval_cancels_it_even_if_approved_again(conn, sends):
    card(conn)
    api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(10)))
    db.set_stage(conn, "i1", "needs_review", actor="system")
    db.set_stage(conn, "i1", "pending", actor="user")
    scheduled_send.send_due(conn, now=db.utcnow() + timedelta(minutes=11))
    assert sends == []


def test_a_cancelled_schedule_does_not_send(conn, sends):
    card(conn)
    api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(10)))
    api.schedule_item("i1", api.ScheduleRequest(scheduled_at=None))
    scheduled_send.send_due(conn, now=db.utcnow() + timedelta(minutes=11))
    assert sends == []


def test_a_day_late_is_dropped_not_sent(conn, sends):
    card(conn)
    api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(1)))
    result = scheduled_send.send_due(conn, now=db.utcnow() + timedelta(hours=26))
    assert result["missed"] == 1 and sends == [] and db.get_item(conn, "i1").scheduled_at is None


def test_only_approved_cards_and_future_times_can_be_scheduled(conn):
    card(conn, stage="needs_review")
    with pytest.raises(HTTPException) as refused:
        api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(10)))
    assert refused.value.status_code == 409
    with pytest.raises(HTTPException) as past:
        api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(-60)))
    assert past.value.status_code == 400


def test_one_campaign_is_never_sent_twice_at_once(conn):
    now = db.utcnow()
    assert db.claim_automation_lease(conn, "send:c1", "other", now=now, until=now + timedelta(minutes=10))
    card(conn)
    with pytest.raises(pipeline.SendBusy):
        pipeline.send_campaign(conn, None, "c1")


def test_the_scheduler_route_needs_its_token(monkeypatch):
    from outreach.automation import routes

    monkeypatch.setenv("AUTOMATION_TRIGGER_TOKEN", "secret")
    with pytest.raises(HTTPException):
        routes.send_scheduled(automation_token="wrong")


def test_through_the_real_send_path_a_due_email_is_sent_once(conn):
    from outreach.config import load_config
    from outreach.models import Campaign, ImportedProspect

    cfg = load_config()
    cfg.raw["sending"]["dry_run"] = True
    db.create_campaign(conn, Campaign(campaign_id="c1", channel="email"))
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="i1.example", name="Acme", contact_email="a@i1.example", contact_name="Jane",
        raw_prospect={"contacts": [{"email": "a@i1.example", "verification": "valid"}]}))
    card(conn)
    card(conn, item_id="i2")                                   # approved, not scheduled: must stay
    api.schedule_item("i1", api.ScheduleRequest(scheduled_at=later(1)))

    due = db.utcnow() + timedelta(minutes=2)
    assert scheduled_send.send_due(conn, cfg, now=due)["sent"] == 1
    assert scheduled_send.send_due(conn, cfg, now=due)["sent"] == 0
    assert db.get_item(conn, "i1").stage == "sent" and db.get_item(conn, "i2").stage == "pending"


def test_a_second_first_caller_cannot_reset_the_lease(conn, monkeypatch):
    now = db.utcnow()
    until = now + timedelta(minutes=10)
    assert db.claim_automation_lease(conn, "send:c9", "first", now=now, until=until)
    real, calls = conn.select, []

    def stale(table, **params):                # the second caller looked before the row existed
        calls.append(table)
        return [] if len(calls) == 1 else real(table, **params)

    def duplicate(table, rows):
        raise db.SupabaseError("duplicate key")

    monkeypatch.setattr(conn, "select", stale)
    monkeypatch.setattr(conn, "insert", duplicate)
    assert not db.claim_automation_lease(conn, "send:c9", "second", now=now, until=until)
