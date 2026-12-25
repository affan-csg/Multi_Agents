"""What the Outreach Agent asks of its database, and proof that asking for less changed no decision.

Three kinds of test (invented data, no network, nothing sent):

* BUDGETS: an idle cycle, the prospect list, the campaign board and a batch of drafts stay within a fixed number of
  requests and bytes. A change that quietly brings back a full-table read fails here, not on the monthly bill.
* EQUIVALENCE: the cheaper path decides exactly what the item-by-item path decides, over many generated states.
* SAFETY: a reply, a booking or a second worker arriving in the middle of a cycle still wins, and a cheap read that
  fails or may be incomplete falls back to the full one.
"""

from __future__ import annotations

import copy
import json
import random
import threading
from collections import Counter
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

import test_automation_followups as followups
import test_feedback_examples as example_data
import test_quality_gate_paths as quality
from conftest import FakeConn
from outreach import api, db, db_usage, draft_quality as dq, ingest, jobs
from outreach.automation import runner
from outreach.config import load_config
from outreach.conversation import engine, inbox, responder
from outreach.conversation.inbox import InboundEmail
from outreach.conversation.settings import set_settings
from outreach.learning import examples
from outreach.learning.context import ContextBuilder
from outreach.models import Campaign, ConversationMessage, ImportedProspect, OutreachItem

BIG = "x" * 50_000        # stands for the research record of one company


class Metered(FakeConn):
    """The fake database, counting requests and the size of every answer. ``cap`` cuts answers as the server does."""

    def __init__(self, tables=None, cap=None):
        super().__init__()
        self.tables, self.cap, self.log = copy.deepcopy(tables or {}), cap, []

    def select(self, table, select="*", **kw):
        rows = super().select(table, select=select, **kw)
        rows = rows[:self.cap] if self.cap else rows
        self.log.append((table, "read", select, len(json.dumps(rows, default=str))))
        return rows

    def _wrote(self, table):
        self.log.append((table, "write", "", 0))

    def upsert(self, table, *a, **kw):
        self._wrote(table)
        return super().upsert(table, *a, **kw)

    def insert(self, table, *a, **kw):
        self._wrote(table)
        return super().insert(table, *a, **kw)

    def update(self, table, *a, **kw):
        self._wrote(table)
        return super().update(table, *a, **kw)

    def update_returning(self, table, *a, **kw):
        self._wrote(table)
        return super().update_returning(table, *a, **kw)

    def delete(self, table, **kw):
        self._wrote(table)
        return super().delete(table, **kw)

    def reset(self):
        self.log.clear()

    @property
    def bytes_read(self):
        return sum(size for *_, size in self.log)

    def reads(self, table):
        return [columns for t, kind, columns, _ in self.log if t == table and kind == "read"]

    def full_reads(self, table):
        return [c for c in self.reads(table) if c == "*"]


@pytest.fixture
def metered():
    return Metered()


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def imap(monkeypatch):
    monkeypatch.setattr(inbox, "imap_configured", lambda: True)
    monkeypatch.setattr(inbox, "fetch_replies", lambda **kw: [])


def company(i, **kw):
    return ImportedProspect(research_domain=f"c{i:03}.com", name=f"Company {i}", tier="A", score=90 - i % 50,
                            contact_email=f"p@c{i:03}.com", contact_name="Dana Lee", research_run_id="run1",
                            research_run_ids=["run1"],
                            open_reqs=[{"title": f"Role {n}", "external_id": str(n), "description": BIG} for n in range(i % 8)],
                            raw_prospect={"research_assessment": {"fit": i}, "handoff": {"advanced": True}, "company": BIG}, **kw)


def sent_campaign(conn, n, campaign="camp-1"):
    db.create_campaign(conn, Campaign(campaign_id=campaign, name=campaign, research_run_id="run1", created_at=followups.SENT_AT))
    for i in range(n):
        db.upsert_prospect(conn, company(i))
        db.create_item(conn, OutreachItem(
            item_id=f"{campaign}-{i:03}", campaign_id=campaign, research_domain=f"c{i:03}.com", stage="waiting",
            to_email=f"p@c{i:03}.com", subject="Hiring support", body="Pitch.", provider_message_id=f"<o{i}@csg>",
            sent_at=followups.SENT_AT, created_at=followups.SENT_AT, stage_updated_at=followups.SENT_AT))


# ======================================================================================================================
# quality upkeep (every scheduled cycle)
# ======================================================================================================================

def test_an_idle_cycle_over_sent_campaigns_reads_no_prospect_and_stays_within_its_budget(metered, cfg, imap):
    for c in range(5):
        sent_campaign(metered, 12, f"camp-{c}")
    runner.run_cycle(metered, cfg, now=quality.T0)
    metered.reset()

    result = runner.run_cycle(metered, cfg, now=quality.T0 + timedelta(minutes=31))

    assert result.status == "ok" and result.quality == {"campaigns": 0, "checked": 0, "refreshed": 0, "errors": 0}
    assert metered.reads("prospects") == []
    assert len(metered.log) <= 16 and metered.bytes_read < 10_000


def test_drafts_whose_result_is_current_cost_no_company_record(metered, cfg, imap, monkeypatch):
    quality.two_campaigns(metered)
    runner.run_cycle(metered, cfg, now=quality.T0)
    metered.reset()
    again = runner.run_cycle(metered, cfg, now=quality.T0 + timedelta(minutes=31))
    assert again.quality == {"campaigns": 2, "checked": 0, "refreshed": 0, "errors": 0}
    assert metered.reads("prospects") == []


def test_only_the_company_behind_a_stale_draft_is_read_in_full(metered, cfg):
    quality.card(metered, "northwind.io", stage="needs_review", item_id="a1")
    quality.card(metered, "bravo.io", stage="needs_review", item_id="b1")
    dq.check_unchecked(metered, cfg, "camp1")
    quality.legacy(metered, "a1")                      # the newest result of a1 was made under older rules
    metered.reset()

    plan = dq.refresh_stale(metered, cfg, "camp1", apply=True)

    assert plan["events_written"] == 1 and [r["item_id"] for r in plan["items"]] == ["a1"]
    assert sorted(metered.reads("prospects")) == ["*", "research_domain,name"]


@pytest.mark.parametrize("seed", range(6))
def test_upkeep_checks_every_draft_that_needs_it_and_no_other(metered, cfg, imap, seed):
    rng, expected_checked, expected_refreshed = random.Random(seed), set(), set()
    for i in range(12):
        stage = rng.choice(["needs_review", "pending", "sent", "waiting"])
        state = rng.choice(["none", "stale", "current"])
        campaign = f"camp-{rng.randrange(3)}"
        item = quality.card(metered, f"firm{i}.io", stage=stage, campaign=campaign, item_id=f"i{i}")
        if state == "stale":
            quality.legacy(metered, item.item_id)
        elif state == "current":
            report = dq.check_stored(cfg, item, db.get_prospect(metered, item.research_domain), [])
            dq.record(metered, item.item_id, report, source="manual")
        if stage in ("needs_review", "pending"):
            {"none": expected_checked, "stale": expected_refreshed}.get(state, set()).add(item.item_id)
    before = {i["item_id"]: dict(i) for i in metered.tables["outreach_items"]}

    result = runner.run_cycle(metered, cfg, now=quality.T0)

    assert (result.quality["checked"], result.quality["refreshed"]) == (len(expected_checked), len(expected_refreshed))
    for item_id in expected_checked | expected_refreshed:
        assert dq.latest(db.list_events(metered, item_id))["stale"] is False
    assert {i["item_id"]: dict(i) for i in metered.tables["outreach_items"]} == before


def test_a_campaign_with_unsent_cards_is_found_past_the_servers_row_cap():
    tables = {"outreach_items": [{"item_id": f"i{i:05}", "campaign_id": "early", "stage": "pending"} for i in range(1200)]
              + [{"item_id": "z", "campaign_id": "late", "stage": "needs_review"}]}
    assert db.campaigns_with_unsent_items(Metered(tables, cap=1000)) == {"early", "late"}


# ======================================================================================================================
# the prospect list, its count, the board and the "Add prospects" preview
# ======================================================================================================================

@pytest.fixture
def client(metered, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(db, "connect", lambda: metered)
    return TestClient(api.app)


def test_the_prospect_list_has_every_column_but_not_the_research_record(metered, client):
    sent_campaign(metered, 20)
    metered.reset()
    rows = client.get("/prospects").json()

    full = {p.research_domain: p.model_dump(mode="json") for p in db.list_prospects(metered)}
    assert [r["research_domain"] for r in rows] == [p.research_domain for p in db.list_prospects(metered)]
    for row in rows:
        whole = full[row["research_domain"]]
        assert row["raw_prospect"] == {k: whole["raw_prospect"][k] for k in ("handoff", "research_assessment")}
        assert row["open_reqs"] == [{"title": r["title"], "external_id": r["external_id"]} for r in whole["open_reqs"][:5]]
        for heavy in ("raw_prospect", "open_reqs"):
            row.pop(heavy), whole.pop(heavy)
        assert row == whole
    assert metered.log[0][3] < 20 * 1_500                              # the full records would be 50 KB and more each


def test_the_board_can_leave_the_assessment_out_and_the_badge_reads_no_list(metered, client):
    sent_campaign(metered, 7)
    assert {tuple(r["raw_prospect"]) for r in client.get("/prospects?assessment=false").json()} == {("handoff",)}
    metered.reset()
    assert client.get("/prospects/count").json() == {"count": 7}
    assert client.get("/prospects/count?run_id=run1").json() == {"count": 7}
    assert client.get("/prospects/count?run_id=other").json() == {"count": 0}
    assert set(metered.reads("prospects")) == {"research_domain"}


def test_the_count_is_not_cut_at_the_servers_row_cap():
    tables = {"prospects": [{"research_domain": f"d{i:05}.com"} for i in range(2300)]}
    assert db.count_prospects(Metered(tables, cap=1000)) == 2300


def test_every_prospect_column_the_model_has_is_in_the_list_projection():
    listed = set(db._PROSPECT_COLUMNS.split(",")) | {"raw_prospect", "open_reqs"}
    assert set(ImportedProspect.model_fields) == listed                # a new column must be added there, or shows blank


def test_the_board_reads_companies_only_for_cards_not_yet_sent(metered, client, monkeypatch):
    sent_campaign(metered, 10)
    db.upsert_prospect(metered, company(500))
    db.create_item(metered, OutreachItem(item_id="held", campaign_id="camp-1", research_domain="c500.com", stage="needs_review",
                                         to_email="p@c500.com", subject="Hi", body="Text"))
    metered.reset()
    board = client.get("/campaigns/camp-1/items").json()
    slim_bytes = metered.bytes_read

    real = db.prospects_by_domain                                      # the board as it was: every company loaded
    everyone = [p.research_domain for p in db.list_prospects(metered)]
    monkeypatch.setattr(db, "prospects_by_domain", lambda conn, domains: real(conn, everyone))
    assert client.get("/campaigns/camp-1/items").json() == board
    held = len(json.dumps(db.get_prospect(metered, "c500.com").model_dump(mode="json")))
    assert len(board) == 11 and slim_bytes < held + 20_000             # one company, not eleven


def test_the_add_prospects_preview_is_the_plan_itself(metered, cfg):
    sent_campaign(metered, 6)
    for i, handoff in enumerate([{"advanced": True}, {"advanced": False}, None, {"advanced": True, "review_required": True}]):
        p = company(600 + i)
        p.raw_prospect["handoff"] = handoff
        p.tier = "D" if i == 3 else "B"
        db.upsert_prospect(metered, p)

    def plan(**kw):
        return api._plan_view(ingest.plan_add_to_campaign(metered, cfg, "camp-1", **kw))

    assert plan(all_cached=True, preview=True) == plan(all_cached=True)
    assert plan(run_id="run1", preview=True) == plan(run_id="run1")
    metered.reset()
    plan(all_cached=True, preview=True)
    assert metered.full_reads("prospects") == []


# ======================================================================================================================
# example emails for the drafting prompt
# ======================================================================================================================

def _pool(conn):
    bad = example_data.RISK_BODY.replace("Hiring for that kind of role usually takes longer than a team expects.",
                                         "We've placed hundreds of engineers and we guarantee results.")
    for i in range(14):
        example_data.add_example(conn, f"e{i:02}", domain=f"x{i}.com", company=f"Firm{i}", tier="ABC"[i % 3],
                                 body=bad if i % 4 == 0 else example_data.RISK_BODY)


def test_the_same_examples_are_chosen_while_reading_only_the_best_candidates(metered, cfg):
    _pool(metered)
    target = ImportedProspect(research_domain="new.com", name="New", tier="A", industry="Risk software")
    eligible, _ = examples.collect(metered)
    for k in (1, 2, 3):
        ranked = sorted(eligible, key=lambda e: (-examples._score(e, target), e.item_id))
        everyone = {p.research_domain: p for p in db.list_prospects(metered)}
        reference = [e.item_id for e in ranked if examples._screened(cfg, e, everyone)][:k]
        metered.reset()
        chosen = [e.item_id for e in examples.select(metered, target, cfg=cfg, k=k, eligible=eligible)]
        assert chosen == reference and len(chosen) == k
        assert len(metered.reads("prospects")) <= 3


def test_a_batch_of_drafts_reads_each_example_company_once(metered, cfg):
    _pool(metered)
    builder = ContextBuilder(metered, cfg, purpose="create", campaign_id="c1")
    metered.reset()
    for i in range(10):
        assert builder.for_prospect(ImportedProspect(research_domain=f"new{i}.com", name=f"New {i}", tier="A"), item_id=f"n{i}")
    assert len(metered.full_reads("prospects")) <= 3                   # not one full table read per draft


# ======================================================================================================================
# the Conversation Agent: one overview per cycle, the full check only where something is due
# ======================================================================================================================

@pytest.fixture
def smtp(monkeypatch):
    box = []
    monkeypatch.setattr("outreach.conversation.responder.send_via_channel",
                        lambda *a, **kw: box.append(kw["to_email"]) or f"<fu{len(box)}@csg>")
    monkeypatch.setattr(responder, "compose_followup", lambda cfg_, item, prospect, *, followup_number, **kw: (
        "Re: Hiring support", f"Follow-up body number {followup_number}"))
    return box


def random_world(rng, n=30):
    """A campaign whose items are in every combination of stage, ledger, thread and booking the engine can meet."""
    conn, at = Metered(), followups.at
    db.create_campaign(conn, Campaign(campaign_id="camp-1", name="T", created_at=followups.SENT_AT))
    set_settings(conn, "camp-1", enabled=True, auto_reply=rng.random() < 0.7)
    for i in range(n):
        item_id, email = f"i{i:02}", rng.choice([f"p{i}@c{i}.com", f"P{i}@C{i}.com"])
        count = rng.choice([0, 0, 1, 2])
        db.upsert_prospect(conn, ImportedProspect(research_domain=f"c{i}.com", name=f"C{i}", contact_email=email))
        db.create_item(conn, OutreachItem(
            item_id=item_id, campaign_id="camp-1", research_domain=f"c{i}.com", to_email=email, subject="S", body="B",
            stage=rng.choice(["sent", "waiting", "waiting", "replied", "booked"]), provider_message_id=f"<o{i}@csg>",
            followup_count=count, sent_at=rng.choice([followups.SENT_AT, at(3), at(10), None]), created_at=followups.SENT_AT,
            stage_updated_at=followups.SENT_AT, last_inbound_at=at(4) if rng.random() < 0.1 else None))
        for number in range(1, rng.choice([count, count, count + 1]) + 1):
            status = rng.choice(["sent", "sent", "drafted", "failed", "claimed", "skipped"])
            message_id = f"m{i}-{number}" if status in ("sent", "drafted") and rng.random() < 0.9 else None
            conn.tables.setdefault("followup_attempts", []).append({
                "attempt_id": f"a{i}-{number}", "item_id": item_id, "followup_number": number, "status": status,
                "attempts": rng.randrange(1, 4), "message_id": message_id, "provider_message_id": None, "error": None,
                "claimed_at": at(7 * number).isoformat(), "updated_at": at(7 * number).isoformat()})
            if message_id and rng.random() < 0.9:              # a draft a person may have sent by hand, or a lost message
                gone = status == "sent" or rng.random() < 0.5
                db.add_conversation_message(conn, ConversationMessage(
                    message_id=message_id, item_id=item_id, direction="outbound", body="nudge", draft_pending=not gone,
                    sent_at=at(7 * number) if gone else None, created_at=at(7 * number)))
        if rng.random() < 0.25:
            db.add_conversation_message(conn, ConversationMessage(
                message_id=f"in{i}", item_id=item_id, direction="inbound", body="text", created_at=at(4),
                intent=rng.choice(["interested", "out_of_office", "bounce", None]), received_at=at(4)))
        if rng.random() < 0.2:
            by_item = rng.random() < 0.5
            conn.tables.setdefault("calendly_events", []).append({
                "calendly_event_uuid": f"cal{i}", "item_id": item_id if by_item else None,
                "invitee_email": "someone@else.com" if by_item else email.lower(), "status": rng.choice(["active", "canceled"])})
    return conn


def outcome(conn, box):
    """Everything a cycle may change, without generated ids and clock times."""
    items = [(i["item_id"], i["stage"], i["followup_count"]) for i in conn.tables["outreach_items"]]
    ledger = sorted((a["item_id"], a["followup_number"], a["status"], a["attempts"]) for a in conn.tables.get("followup_attempts", []))
    messages = Counter((m["item_id"], m["direction"], m["body"], m["draft_pending"]) for m in conn.tables.get("conversation_messages", []))
    events = Counter((e["item_id"], e["event_type"], e["actor"], e.get("to_stage")) for e in conn.tables.get("outreach_events", []))
    return items, ledger, messages, events, list(box)


def one_by_one(monkeypatch):
    monkeypatch.setattr(engine, "_overview", lambda conn, items: None)


@pytest.mark.parametrize("seed", range(25))
def test_the_overview_decides_exactly_what_checking_every_item_decides(cfg, smtp, monkeypatch, seed):
    rng = random.Random(seed)
    slim, day = random_world(rng), rng.choice([1, 2.5, 7, 9, 14, 21, 30])
    full = Metered(slim.tables)
    slim.reset()

    a = engine.tick(slim, cfg, "camp-1", emails=[], now=followups.at(day))
    slim_outcome = outcome(slim, smtp)
    smtp.clear()
    one_by_one(monkeypatch)
    b = engine.tick(full, cfg, "camp-1", emails=[], now=followups.at(day))

    assert slim_outcome == outcome(full, smtp)
    assert (a.followups_sent, a.followups_drafted, a.moved_to_waiting, a.moved_to_no_response, a.errors) == \
           (b.followups_sent, b.followups_drafted, b.moved_to_waiting, b.moved_to_no_response, b.errors)
    assert len(slim.log) < len(full.log)


def test_the_generated_worlds_do_reach_every_kind_of_action(cfg, smtp):
    """Guards the test above: equal outcomes mean nothing if nothing ever happened."""
    seen = Counter()
    for seed in range(25):
        rng = random.Random(seed)
        conn, day = random_world(rng), rng.choice([1, 2.5, 7, 9, 14, 21, 30])
        r = engine.tick(conn, cfg, "camp-1", emails=[], now=followups.at(day))
        seen.update(sent=r.followups_sent, drafted=r.followups_drafted, waiting=r.moved_to_waiting, ended=r.moved_to_no_response)
    assert all(seen[k] > 0 for k in ("sent", "drafted", "waiting", "ended")), seen


def test_an_idle_conversation_cycle_costs_the_same_for_ten_items_and_for_fifty(cfg, smtp):
    costs = {}
    for n in (10, 50):
        conn = Metered()
        sent_campaign(conn, n)
        set_settings(conn, "camp-1", enabled=True, auto_reply=True)
        conn.reset()
        r = engine.tick(conn, cfg, "camp-1", emails=[], now=followups.at(5))
        assert r.followups_sent == 0 and smtp == []
        costs[n] = len(conn.log)
    assert costs[10] == costs[50] <= 8                                 # it was about eight requests PER ITEM


def test_due_items_still_go_through_the_lock_and_the_fresh_check(cfg, smtp, monkeypatch):
    conn = Metered()
    sent_campaign(conn, 5)
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    locks, checks = [], []
    real_lock, real_check = db.claim_conversation_lock, engine._presend_check
    monkeypatch.setattr(db, "claim_conversation_lock", lambda c, i, **k: locks.append(i) or real_lock(c, i, **k))
    monkeypatch.setattr(engine, "_presend_check", lambda c, camp, i, *a: checks.append(i) or real_check(c, camp, i, *a))
    r = engine.tick(conn, cfg, "camp-1", emails=[], now=followups.at(7))
    assert r.followups_sent == 5 and len(locks) == 5 and Counter(checks) == Counter(locks * 2)


@pytest.mark.parametrize("what", ["reply", "booking", "switched off"])
def test_what_lands_after_the_overview_was_read_still_stops_the_follow_up(cfg, smtp, monkeypatch, what):
    conn = Metered()
    sent_campaign(conn, 1)
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    real = engine._overview

    def then_it_lands(c, items):
        seen = real(c, items)
        assert not seen.nothing_due(items[0], engine.get_settings(c, "camp-1"), followups.at(7))
        if what == "reply":
            db.add_conversation_message(c, ConversationMessage(message_id="r", item_id=items[0].item_id, direction="inbound",
                                                               body="Yes please", intent="interested", created_at=followups.at(7)))
        elif what == "booking":
            c.tables["calendly_events"] = [{"calendly_event_uuid": "b", "item_id": items[0].item_id, "invitee_email": "x@y.com"}]
        else:
            set_settings(c, "camp-1", enabled=False)
        return seen

    monkeypatch.setattr(engine, "_overview", then_it_lands)
    r = engine.tick(conn, cfg, "camp-1", emails=[], now=followups.at(7))
    assert r.followups_sent == 0 and smtp == [] and conn.tables.get("followup_attempts", []) == []


def test_two_workers_on_one_campaign_send_each_follow_up_once(cfg, smtp, monkeypatch):
    """Both workers read their overview before either acts: the worst case for a decision made from an older read."""
    conn, at_once, guard = Metered(), threading.Barrier(2, timeout=20), threading.RLock()
    sent_campaign(conn, 12)
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    for name in ("select", "insert", "upsert", "update", "update_returning", "delete"):     # each request is atomic
        def atomic(*a, _real=getattr(conn, name), **kw):
            with guard:
                return copy.deepcopy(_real(*a, **kw))
        setattr(conn, name, atomic)
    real = engine._overview

    def together(c, items):
        seen = real(c, items)
        at_once.wait()
        return seen

    monkeypatch.setattr(engine, "_overview", together)
    results = []
    workers = [threading.Thread(target=lambda: results.append(engine.tick(conn, cfg, "camp-1", emails=[], now=followups.at(7))))
               for _ in range(2)]
    [w.start() for w in workers]
    [w.join(30) for w in workers]

    assert len(results) == 2 and not any(r.errors for r in results)
    assert sorted(smtp) == sorted(f"p@c{i:03}.com" for i in range(12))      # each person once, nobody missed
    assert sum(r.followups_sent for r in results) == 12


def test_a_failed_overview_checks_every_item_one_by_one(cfg, smtp, monkeypatch):
    conn = Metered()
    sent_campaign(conn, 3)
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    monkeypatch.setattr(db, "followup_attempts_by_item", lambda *a: (_ for _ in ()).throw(db.SupabaseError("503")))
    r = engine.tick(conn, cfg, "camp-1", emails=[], now=followups.at(7))
    assert r.followups_sent == 3 and len(smtp) == 3 and not r.errors


def test_a_thread_answer_cut_by_the_server_is_read_again_item_by_item():
    ids = [f"i{n}" for n in range(4)]
    rows = [{"message_id": f"{i}-{m}", "item_id": i, "direction": "outbound", "body": "b", "draft_pending": False,
             "created_at": f"2026-03-02T00:{m // 60:02}:{m % 60:02}"} for m in range(400) for i in ids]
    threads = db.conversation_threads(Metered({"conversation_messages": rows}, cap=1000), ids)
    assert {i: len(t) for i, t in threads.items()} == {i: 400 for i in ids}


def test_mail_already_on_file_is_recognised_without_a_lock_and_new_mail_is_still_stored(cfg, smtp, monkeypatch):
    conn = Metered()
    sent_campaign(conn, 2)
    set_settings(conn, "camp-1", enabled=True, auto_reply=False)
    monkeypatch.setattr(engine.classifier, "classify", lambda cfg_, email_in, **k: "unclear")

    def mail(i, mid):
        return InboundEmail(message_id=mid, in_reply_to=f"<o{i}@csg>", references=[], from_email=f"p@c{i:03}.com",
                            to_email="us@csg.com", subject="Re: Hiring support", body="Sounds good", received_at=followups.at(3))

    first = engine.tick(conn, cfg, "camp-1", emails=[mail(0, "<r0>"), mail(0, "<r0>")], now=followups.at(3))
    assert (first.new_inbound, first.duplicates) == (1, 1)
    locks = []
    real = db.claim_conversation_lock
    monkeypatch.setattr(db, "claim_conversation_lock", lambda c, i, **k: locks.append(i) or real(c, i, **k))
    second = engine.tick(conn, cfg, "camp-1", emails=[mail(0, "<r0>"), mail(1, "<r1>")], now=followups.at(3.1))
    assert (second.new_inbound, second.duplicates) == (1, 1) and "camp-1-000" not in locks
    assert len([m for m in conn.tables["conversation_messages"] if m["direction"] == "inbound"]) == 2


# ======================================================================================================================
# job recovery and the wire
# ======================================================================================================================

def test_one_request_finds_every_job_that_can_be_recovered_and_no_other(metered):
    now = db.utcnow()
    def job(job_id, status, lease=None, age=0):
        return {"job_id": job_id, "status": status, "lease_until": (now + timedelta(minutes=lease)).isoformat() if lease else None,
                "created_at": (now - timedelta(hours=age)).isoformat()}
    metered.tables[jobs.TABLE] = [job("new", "pending"), job("old", "pending", age=3), job("dead", "running", lease=-1),
                                  job("alive", "running", lease=5), job("done", "done", lease=-9), job("bad", "error")]
    metered.reset()
    assert [j["job_id"] for j in jobs.recoverable(metered)] == ["old", "new", "dead"]
    assert len(metered.log) == 1


@pytest.fixture
def wire(monkeypatch):
    """The real client over a scripted transport: what is asked of PostgREST, and what is counted."""
    asked = []

    def handler(request):
        asked.append(request)
        body = [{"job_id": "j"}] if "representation" in request.headers.get("prefer", "") or request.method == "GET" else None
        return httpx.Response(200 if body else 204, json=body) if body else httpx.Response(204)

    conn = db.SupabaseConn("https://db.test", "key")
    conn._client = httpx.Client(base_url=conn.base, transport=httpx.MockTransport(handler), headers=dict(conn._client.headers))
    monkeypatch.setattr(db_usage, "METER", db_usage.Meter())
    return conn, asked


def test_a_write_brings_its_rows_back_only_when_asked_and_a_claim_only_its_key(wire):
    conn, asked = wire
    assert conn.upsert("prospects", [{"a": 1}], "a") == [] and conn.insert("outreach_events", [{"a": 1}]) == []
    conn.update("outreach_items", {"a": 1}, item_id="eq.1")
    assert all(r.headers["prefer"].endswith("return=minimal") for r in asked)
    assert conn.upsert("calendly_events", [{"a": 1}], "a", returning=True) == [{"job_id": "j"}]
    assert asked[-1].headers["prefer"] == "resolution=merge-duplicates,return=representation"
    assert conn.update_returning("agent_jobs", {"a": 1}, job_id="eq.j") == [{"job_id": "j"}]
    assert asked[-1].url.params["select"] == "job_id"
    assert conn.update_returning("some_other_table", {"a": 1}, a="eq.1") and "select" not in asked[-1].url.params


def test_every_request_is_counted_per_table_and_counting_never_breaks_one(wire, monkeypatch):
    conn, _ = wire
    conn.select("prospects")
    conn.select("prospects")
    conn.update("outreach_items", {"a": 1}, item_id="eq.1")
    counted = {t["table"]: t["requests"] for t in db_usage.snapshot()["tables"]}
    assert counted == {"prospects": 2, "outreach_items": 1} and db_usage.snapshot()["bytes"] > 0
    monkeypatch.setattr(db_usage.METER, "record", lambda *a: 1 / 0)
    assert conn.select("prospects") == [{"job_id": "j"}]


def test_a_month_is_projected_only_after_an_hour_and_warns_at_60_and_80_percent(capsys):
    clock = [0.0]
    meter = db_usage.Meter(clock=lambda: clock[0])
    meter.record("prospects", 100)
    assert meter.snapshot()["projected_month"] is None and meter.snapshot()["level"] == "unknown"
    clock[0] = 3600.0
    meter.record("prospects", 5_000_000)                               # 5 MB an hour is 3.6 GB a month: 72% of the plan
    snap = meter.snapshot()
    assert snap["level"] == "warn" and snap["projected_month"]["egress_bytes"] == 720 * 5_000_100
    line = json.loads(capsys.readouterr().err)
    assert line["message"] == "supabase_usage" and line["severity"] == "WARNING"
    assert [db_usage.level(e, 0) for e in (0, 3.1e9, 4.1e9)] == ["ok", "warn", "alert"]
    assert db_usage.level(0, 0.9e9) == "alert"


def test_both_agents_count_with_the_same_code():
    here = Path(db_usage.__file__)
    other = here.parents[3] / "Research_Agent" / "src" / "csg" / "db_usage.py"
    assert here.read_text(encoding="utf-8") == other.read_text(encoding="utf-8")


def test_the_usage_route_reads_nothing(metered, client):
    metered.reset()
    assert set(client.get("/db-usage").json()) >= {"requests", "bytes", "tables", "projected_month", "limits", "level"}
    assert metered.log == []
