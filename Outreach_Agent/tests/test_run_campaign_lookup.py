"""`GET /runs/{run_id}/campaign` tells Research which campaign a run is already using.

The remaining hand-off inconsistency (follow-up to the 2026-12-23 incident): recovery
(the automatic hand-off and ``csg complete-handoff``) always targeted the run's
DETERMINISTIC hand-off campaign id. But a manual "New campaign" made for a run uses a
different, name-based id. So when a run was already handed off to a manual campaign,
recovery pointed at an empty deterministic campaign and would have duplicated every card
into the wrong one. This endpoint lets Research find the campaign the run is ACTUALLY
using, so recovery reconciles THAT one instead of minting a second.

These tests pin the Outreach side:
  * a run with no campaign answers ``campaign_id: null`` (Research falls back to the
    deterministic id);
  * a run with one campaign answers that campaign;
  * a run with several (a manual one in use plus an empty deterministic twin) answers the
    one that already holds the most cards, deterministically.
"""

from __future__ import annotations

import uuid

from outreach import api as outreach_api
from outreach import db
from outreach.models import Campaign, OutreachItem


def _campaign(conn, campaign_id, run_id, name):
    db.create_campaign(conn, Campaign(campaign_id=campaign_id, name=name,
                                      research_run_id=run_id, channel="email"))


def _card(conn, campaign_id, domain):
    db.create_item(conn, OutreachItem(item_id=str(uuid.uuid4()), campaign_id=campaign_id,
                                      research_domain=domain, stage="needs_review", channel="email"))


def _call(conn, monkeypatch, run_id):
    monkeypatch.setattr(outreach_api.db, "connect", lambda: conn)
    return outreach_api.run_campaign(run_id)


def test_run_with_no_campaign_answers_none(conn, monkeypatch):
    body = _call(conn, monkeypatch, "run-x")
    assert body["campaign_id"] is None
    assert body["item_count"] == 0
    assert body["candidates"] == []


def test_run_with_one_campaign_answers_it(conn, monkeypatch):
    _campaign(conn, "camp-1", "run-x", "GA")
    _card(conn, "camp-1", "a.com")
    body = _call(conn, monkeypatch, "run-x")
    assert body["campaign_id"] == "camp-1"
    assert body["item_count"] == 1


def test_a_manual_campaign_in_use_wins_over_an_empty_deterministic_twin(conn, monkeypatch):
    """The real incident shape: a manual "New campaign" that holds every card plus an
    empty deterministic hand-off campaign for the same run. Recovery must land on the
    one in use, never the empty one."""
    _campaign(conn, "det-empty", "run-x", "run-x hand-off")      # deterministic, empty
    _campaign(conn, "manual-live", "run-x", "GA (Dec 23)")       # manual, in use
    for d in ("a.com", "b.com", "c.com"):
        _card(conn, "manual-live", d)
    body = _call(conn, monkeypatch, "run-x")
    assert body["campaign_id"] == "manual-live"
    assert body["item_count"] == 3
    # both are reported as candidates, most-carded first
    assert [c["campaign_id"] for c in body["candidates"]] == ["manual-live", "det-empty"]


def test_ties_break_to_the_oldest_campaign_deterministically(conn, monkeypatch):
    """Two empty same-run campaigns: the answer is stable (oldest first), so a hand-off
    and a later recovery pick the same one every time."""
    _campaign(conn, "older", "run-x", "A")
    _campaign(conn, "newer", "run-x", "B")
    body = _call(conn, monkeypatch, "run-x")
    # created_at.asc from campaigns_for_run + stable sort keeps the oldest on a 0-0 tie
    assert body["campaign_id"] == "older"


def test_campaigns_for_run_filters_by_run(conn):
    _campaign(conn, "mine", "run-x", "mine")
    _campaign(conn, "other", "run-y", "other")
    ids = [c.campaign_id for c in db.campaigns_for_run(conn, "run-x")]
    assert ids == ["mine"]
