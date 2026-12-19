"""Follow-ups never go out on a weekend.

Follow-up #1 is scheduled 7 days and #2 14 days after the original send. When
that scheduled moment falls on Monday-Friday it is sent as scheduled; when it
falls on a Saturday or Sunday (UTC, like every other timer) it waits for the
following TUESDAY -- not Monday -- at the same time of day. The rule applies to
both follow-ups and changes nothing else: caps, spacing, the reply/booking
blocks, the idempotency ledger and the day-2 / day-21 moves are exercised by
test_followup_schedule.py, test_conversation_followup.py and
test_automation_followups.py, and still pass unchanged.

Nothing here can send an email: the pure policy sends nothing, and the engine
tests replace the channel with a recorder.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from outreach import db
from outreach.config import load_config
from outreach.conversation import engine, followup, responder
from outreach.conversation import routes as conv_routes
from outreach.conversation.settings import set_settings
from outreach.models import Campaign, ConversationSettings, ImportedProspect, OutreachItem

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)
DAY = {MON: "Mon", TUE: "Tue", WED: "Wed", THU: "Thu", FRI: "Fri", SAT: "Sat", SUN: "Sun"}

# 2026-03-02 is a Monday; one send per weekday of that week, 09:00 UTC.
WEEK_OF_SENDS = {d: datetime(2026, 3, 2 + d, 9, 0, 0) for d in range(7)}


def _settings(**kw) -> ConversationSettings:
    return ConversationSettings(campaign_id="c", enabled=True, **kw)


def _item(sent_at, stage="waiting", **kw) -> OutreachItem:
    base = dict(
        item_id="i1", campaign_id="c", research_domain="acme.com", stage=stage,
        to_email="a@acme.com", sent_at=sent_at, created_at=sent_at,
    )
    base.update(kw)
    return OutreachItem(**base)


def _act(item, now, settings=None, **ctx):
    return followup.next_action(
        item, settings or _settings(), followup.FollowupContext(**ctx), now=now,
    )


def test_fixture_dates_are_the_weekdays_they_claim():
    for d, moment in WEEK_OF_SENDS.items():
        assert moment.weekday() == d


# --- the date rule itself -----------------------------------------------------

@pytest.mark.parametrize("day,shift", [
    (MON, 0), (TUE, 0), (WED, 0), (THU, 0), (FRI, 0), (SAT, 3), (SUN, 2),
])
def test_weekend_adjusted_moves_only_saturday_and_sunday_to_tuesday(day, shift):
    moment = datetime(2026, 3, 2 + day, 14, 30, 15)
    out = followup.weekend_adjusted(moment)
    assert out == moment + timedelta(days=shift)
    assert out.time() == moment.time()          # time of day is kept
    if shift:
        assert out.weekday() == TUE             # Tuesday, never Monday


def test_saturday_and_sunday_are_not_moved_to_monday():
    sat, sun = datetime(2026, 3, 7, 9), datetime(2026, 3, 8, 9)
    assert followup.weekend_adjusted(sat) == datetime(2026, 3, 10, 9)
    assert followup.weekend_adjusted(sun) == datetime(2026, 3, 10, 9)


# --- both follow-ups, for a send on every day of the week ------------------------

@pytest.mark.parametrize("send_day", range(7), ids=lambda d: f"sent-{DAY[d]}")
def test_both_followups_land_on_a_weekday_never_a_weekend(send_day):
    sent = WEEK_OF_SENDS[send_day]
    for n, day in ((1, 7), (2, 14)):
        due = followup.followup_due_at(sent, day)
        assert due.weekday() < SAT                  # Monday-Friday only
        raw = sent + timedelta(days=day)
        if raw.weekday() < SAT:
            assert due == raw                       # as scheduled
        else:
            assert due.weekday() == TUE and due > raw
            assert due - raw <= timedelta(days=3)


@pytest.mark.parametrize("send_day", [MON, TUE, WED, THU, FRI], ids=lambda d: f"sent-{DAY[d]}")
def test_weekday_schedule_is_untouched(send_day):
    """Sent Monday-Friday: day 7 and day 14 are the same weekday, so both go
    out exactly on the scheduled day, to the minute."""
    sent = WEEK_OF_SENDS[send_day]
    item = _item(sent)
    one = _act(item, sent + timedelta(days=7))
    assert (one.kind, one.number) == ("send_followup", 1)
    assert _act(item, sent + timedelta(days=7) - timedelta(minutes=1)).kind == "none"

    sent1 = dict(followups_sent=1, last_followup_sent_at=sent + timedelta(days=7))
    item1 = _item(sent, followup_count=1)
    two = _act(item1, sent + timedelta(days=14), **sent1)
    assert (two.kind, two.number) == ("send_followup", 2)
    assert _act(item1, sent + timedelta(days=14) - timedelta(minutes=1), **sent1).kind == "none"


@pytest.mark.parametrize("send_day,label", [(SAT, "Saturday"), (SUN, "Sunday")])
def test_followup_scheduled_for_a_weekend_waits_for_tuesday(send_day, label):
    """Sent on a weekend, day 7 and day 14 both fall on that weekend day."""
    sent = WEEK_OF_SENDS[send_day]
    item = _item(sent)
    scheduled = sent + timedelta(days=7)
    assert scheduled.weekday() == send_day
    tuesday = datetime(2026, 3, 17, 9, 0, 0)

    # Not on the scheduled weekend day, not Sunday, and NOT Monday.
    for probe in (scheduled, scheduled + timedelta(hours=14), datetime(2026, 3, 15, 23, 59),
                  datetime(2026, 3, 16, 0, 0), datetime(2026, 3, 16, 9, 0), datetime(2026, 3, 16, 23, 59),
                  tuesday - timedelta(seconds=1)):
        assert _act(item, probe).kind == "none", f"{label} send: must not go on {probe:%a %H:%M:%S}"

    first = _act(item, tuesday)
    assert (first.kind, first.number) == ("send_followup", 1)
    # Once Tuesday has come it stays due (a late tick still sends it).
    assert _act(item, tuesday + timedelta(days=2)).kind == "send_followup"

    # Follow-up 2: scheduled seven days later, the same weekend day.
    item1 = _item(sent, followup_count=1)
    sent1 = dict(followups_sent=1, last_followup_sent_at=tuesday)
    second_tuesday = datetime(2026, 3, 24, 9, 0, 0)
    for probe in (datetime(2026, 3, 21, 9), datetime(2026, 3, 22, 9), datetime(2026, 3, 23, 9),
                  second_tuesday - timedelta(seconds=1)):
        assert _act(item1, probe, **sent1).kind == "none", probe
    two = _act(item1, second_tuesday, **sent1)
    assert (two.kind, two.number) == ("send_followup", 2)


def test_the_postponed_time_of_day_is_kept():
    sent = datetime(2026, 3, 7, 17, 45, 10)             # Saturday
    item = _item(sent)
    assert _act(item, datetime(2026, 3, 17, 17, 45, 9)).kind == "none"
    assert _act(item, datetime(2026, 3, 17, 17, 45, 10)).kind == "send_followup"


def test_a_late_saturday_night_schedule_still_counts_as_saturday():
    sent = datetime(2026, 3, 7, 23, 59, 0)              # Saturday 23:59 UTC
    assert followup.followup_due_at(sent, 7) == datetime(2026, 3, 17, 23, 59, 0)


def test_the_weekday_decision_is_taken_in_utc_for_aware_timestamps():
    from datetime import timezone

    sent = datetime(2026, 3, 7, 9, 0, 0, tzinfo=timezone.utc)
    assert followup.followup_due_at(sent, 7) == datetime(2026, 3, 17, 9, 0, 0)


def test_a_weekday_item_picked_up_late_is_sent_as_soon_as_it_is_seen():
    """The rule moves SCHEDULED weekend dates only; a weekday follow-up that is
    merely overdue (downtime) is handled exactly as before."""
    sent = WEEK_OF_SENDS[MON]
    assert _act(_item(sent), sent + timedelta(days=12)).kind == "send_followup"


# --- what the rule does not change -----------------------------------------------

def test_reason_and_due_in_days_describe_the_postponement():
    sent = WEEK_OF_SENDS[SAT]
    now = sent + timedelta(days=7, hours=1)             # Saturday evening
    a = _act(_item(sent), now)
    assert a.kind == "none" and a.number == 1
    assert "weekend" in a.reason and "Tuesday" in a.reason
    assert a.due_in_days == pytest.approx(
        (datetime(2026, 3, 17, 9) - now).total_seconds() / 86400.0
    )
    weekday = _act(_item(WEEK_OF_SENDS[WED]), WEEK_OF_SENDS[WED] + timedelta(days=6))
    assert "weekend" not in weekday.reason


@pytest.mark.parametrize("ctx", [
    dict(inbound_intents={"interested"}), dict(inbound_intents={"not_interested"}),
    dict(inbound_intents={"bounce"}), dict(has_booking=True),
], ids=["replied", "opted-out", "bounced", "booked"])
def test_blockers_still_stop_a_postponed_followup_on_tuesday(ctx):
    sent = WEEK_OF_SENDS[SAT]
    assert _act(_item(sent), datetime(2026, 3, 17, 10), **ctx).kind == "none"


def test_a_reply_on_record_still_blocks_on_tuesday():
    sent = WEEK_OF_SENDS[SUN]
    item = _item(sent, last_inbound_at=sent + timedelta(days=3))
    assert _act(item, datetime(2026, 3, 17, 10)).kind == "none"


def test_ledger_state_still_blocks_a_postponed_followup():
    sent = WEEK_OF_SENDS[SAT]
    tuesday = datetime(2026, 3, 17, 10)
    for status in ("claimed", "drafted", "skipped", "sent"):
        assert _act(_item(sent), tuesday, attempt_status={1: status}).kind == "none"
    assert _act(_item(sent), tuesday, attempt_status={1: "failed"}, attempt_failures={1: 3}).kind == "none"
    assert _act(_item(sent), tuesday, attempt_status={1: "failed"}, attempt_failures={1: 2}).kind == "send_followup"


def test_the_cap_still_applies():
    sent = WEEK_OF_SENDS[SAT]
    assert _act(_item(sent), datetime(2026, 3, 17, 10), _settings(max_followups=0)).kind == "none"
    done = _item(sent, followup_count=2)
    a = _act(done, datetime(2026, 3, 24, 10), followups_sent=2, last_followup_sent_at=datetime(2026, 3, 24, 9))
    assert a.kind != "send_followup"


def test_minimum_spacing_between_followups_still_applies():
    """Custom days [5, 8] sent on a Monday: #1 is Saturday -> Tuesday (day 8)
    and #2 is Tuesday (day 8); #2 still waits three days after #1 goes out."""
    sent = WEEK_OF_SENDS[MON]
    s = _settings(followup_days=[5, 8], no_response_after_days=30)
    tuesday = sent + timedelta(days=8)
    assert _act(_item(sent), tuesday, s).number == 1
    item1 = _item(sent, followup_count=1)
    a = _act(item1, tuesday + timedelta(hours=2), s, followups_sent=1, last_followup_sent_at=tuesday)
    assert a.kind == "none" and "spacing" in a.reason
    assert _act(item1, tuesday + timedelta(days=3), s, followups_sent=1, last_followup_sent_at=tuesday).number == 2


def test_sent_to_waiting_and_the_terminal_move_are_not_shifted():
    """Neither sends an email, and neither is a follow-up."""
    sent = WEEK_OF_SENDS[SAT]
    assert _act(_item(sent, "sent"), sent + timedelta(days=2)).kind == "move_waiting"      # Monday
    done = _item(sent, followup_count=2)
    ctx = dict(followups_sent=2, last_followup_sent_at=sent + timedelta(days=17))
    assert _act(done, sent + timedelta(days=21), **ctx).kind == "mark_no_response"         # Saturday


def test_defaults_are_unchanged():
    s = _settings()
    assert (s.followup_after_days, s.followup_days, s.no_response_after_days) == (2, [7, 14], 21)
    assert s.auto_reply is False


# --- through the engine (sending replaced by a recorder) ---------------------------

NOW_SEED = datetime(2026, 3, 7, 9, 0, 0)    # the original send: Saturday


@pytest.fixture
def cfg():
    return load_config()


def _seed(conn, sent_at):
    db.create_campaign(conn, Campaign(campaign_id="camp-1", name="Test", created_at=sent_at))
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="acme.com", name="Acme", contact_email="cto@acme.com", contact_name="Dana",
    ))
    db.create_item(conn, OutreachItem(
        item_id="item-1", campaign_id="camp-1", research_domain="acme.com", stage="waiting",
        to_email="cto@acme.com", subject="Hiring support", body="Original pitch.",
        provider_message_id="<orig@csg>", sent_at=sent_at, created_at=sent_at, stage_updated_at=sent_at,
    ))


def _recorder(monkeypatch):
    sent = []
    monkeypatch.setattr(responder, "compose_followup", lambda *a, **kw: ("Re: Hiring support", "Quick thought."))
    monkeypatch.setattr(
        "outreach.conversation.responder.send_via_channel",
        lambda *a, **kw: sent.append(kw) or f"<sent{len(sent)}@csg>",
    )
    return sent


def test_engine_holds_a_weekend_followup_until_tuesday_then_sends_each_once(conn, cfg, monkeypatch):
    _seed(conn, NOW_SEED)                                  # Saturday 7 March, 09:00
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    sent = _recorder(monkeypatch)

    # Day 7 is Saturday 14 March: nothing goes Sat, Sun or Monday.
    for probe in (datetime(2026, 3, 14, 9), datetime(2026, 3, 14, 18), datetime(2026, 3, 15, 9),
                  datetime(2026, 3, 16, 9), datetime(2026, 3, 17, 8, 59)):
        r = engine.tick(conn, cfg, "camp-1", emails=[], now=probe)
        assert r.followups_sent == 0 and r.followups_drafted == 0, probe
    assert sent == [] and db.list_followup_attempts(conn, "item-1") == []

    # Tuesday 17 March 09:00: follow-up #1, once, however often the loop ticks.
    for minute in (0, 30, 60):
        engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 17, 9) + timedelta(minutes=minute))
    assert len(sent) == 1 and db.get_item(conn, "item-1").followup_count == 1

    # Day 14 is Saturday 21 March: held through the weekend and Monday, sent Tuesday 24 March.
    for probe in (datetime(2026, 3, 21, 9), datetime(2026, 3, 22, 9), datetime(2026, 3, 23, 9),
                  datetime(2026, 3, 24, 8, 59)):
        engine.tick(conn, cfg, "camp-1", emails=[], now=probe)
    assert len(sent) == 1
    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 24, 9))
    assert len(sent) == 2 and db.get_item(conn, "item-1").followup_count == 2
    assert [a.followup_number for a in db.list_followup_attempts(conn, "item-1")] == [1, 2]

    # And never a third, however long it runs.
    for day in range(25, 60, 3):
        engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 1) + timedelta(days=day))
    assert len(sent) == 2


def test_engine_sends_a_weekday_followup_on_its_scheduled_day(conn, cfg, monkeypatch):
    _seed(conn, datetime(2026, 3, 4, 9, 0, 0))             # Wednesday
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    sent = _recorder(monkeypatch)

    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 10, 9))    # Tuesday, day 6
    assert sent == []
    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 11, 9))    # Wednesday, day 7
    assert len(sent) == 1
    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 18, 9))    # Wednesday, day 14
    assert len(sent) == 2


def test_engine_drafts_the_weekend_followup_on_tuesday_with_auto_reply_off(conn, cfg, monkeypatch):
    """Auto Reply OFF (the default): the draft appears on Tuesday, not on the
    weekend, and nothing is sent either way."""
    _seed(conn, NOW_SEED)
    set_settings(conn, "camp-1", enabled=True, auto_reply=False)
    sent = _recorder(monkeypatch)

    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 14, 9))
    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 16, 9))
    assert db.list_pending_drafts(conn, "item-1") == []
    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 17, 9))
    assert len(db.list_pending_drafts(conn, "item-1")) == 1
    assert sent == []


def test_a_reply_during_the_postponement_cancels_the_followup(conn, cfg, monkeypatch):
    _seed(conn, NOW_SEED)
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    sent = _recorder(monkeypatch)
    db.update_item_fields(conn, "item-1", last_inbound_at=datetime(2026, 3, 15, 12))

    engine.tick(conn, cfg, "camp-1", emails=[], now=datetime(2026, 3, 17, 9))
    assert sent == [] and db.list_followup_attempts(conn, "item-1") == []


def test_the_drawer_reports_tuesday_as_the_next_followup_time(conn, monkeypatch):
    sent_at = NOW_SEED                                      # Saturday
    db.create_campaign(conn, Campaign(campaign_id="c1", name="c", created_at=sent_at))
    db.upsert_prospect(conn, ImportedProspect(research_domain="a.com", name="A"))
    item = OutreachItem(
        item_id="i1", campaign_id="c1", research_domain="a.com", stage="waiting",
        to_email="x@a.com", sent_at=sent_at, created_at=sent_at, stage_updated_at=sent_at,
    )
    db.create_item(conn, item)
    monkeypatch.setattr(conv_routes, "utcnow", lambda: datetime(2026, 3, 12, 9))   # Thursday

    summary = conv_routes._followup_summary(conn, db.get_item(conn, "i1"), _settings(), [])
    assert summary["next_action"] == "Follow-up #1"
    due = datetime.fromisoformat(summary["next_action_at"])
    assert due.weekday() == TUE and abs(due - datetime(2026, 3, 17, 9)) < timedelta(minutes=1)
