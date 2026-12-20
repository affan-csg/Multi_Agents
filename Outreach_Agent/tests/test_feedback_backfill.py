"""Backfill of the emails people already wrote by hand: nothing is invented, nothing existing is modified, the dry run
writes nothing, and what is kept can be used as style examples without being mistaken for proven successes."""

from __future__ import annotations

import copy
from datetime import timedelta

from typer.testing import CliRunner

from outreach import cli, db
from outreach.learning import backfill, examples, outcomes, snapshots

BODY = ("Hi Priya,\n\nI saw {co} is hiring a platform engineer and wanted to ask how you are covering it. Hiring for a role "
        "like that usually takes longer than a team expects. Are you the right person to talk to about it, or is someone "
        "else closer?\n\nBest,\nAffan Jan\nCareer Source Group LLC")
MONDAY = "2026-12-21T14:15:00+00:00"


def _ts(days_ago=0, hours_ago=0):
    return (db.utcnow() - timedelta(days=days_ago, hours=hours_ago)).isoformat()


def world(conn):
    """A database shaped like the real one: hand-written sent and pending emails, one declined, an unedited AI email that
    was sent, an unsent AI draft, and the built-in test fixtures."""
    conn.tables["campaigns"] = [{"campaign_id": "c1", "name": "GA B"}]
    conn.tables["prospects"] = []
    items, events = [], []

    def add(item_id, domain, stage, source, *, sent_days=None, scheduled=None, edits=1, approved=True, contact="Priya Shah"):
        conn.tables["prospects"].append({"research_domain": domain, "name": domain.split(".")[0].title(), "tier": "B",
                                         "contact_name": contact})
        items.append({"item_id": item_id, "campaign_id": "c1", "research_domain": domain, "stage": stage, "channel": "email",
                      "subject": f"Hiring at {domain}", "body": BODY.format(co=domain), "personalized_from": source,
                      "to_email": f"p@{domain}", "sent_at": _ts(sent_days) if sent_days is not None else None,
                      "scheduled_at": scheduled, "created_at": _ts(5), "stage_updated_at": _ts(2), "followup_count": 0,
                      "provider_message_id": "m" if sent_days is not None else None})
        for n in range(edits if source == "manual_edit" else 0):
            events.append({"event_id": f"{item_id}-edit{n}", "item_id": item_id, "event_type": "draft_edited",
                           "actor": "user", "created_at": _ts(4, hours_ago=n), "detail": {"source": "manual"}})
        if approved:
            events.append({"event_id": f"{item_id}-ok", "item_id": item_id, "event_type": "stage_change", "from_stage": "needs_review",
                           "to_stage": "pending", "actor": "user", "created_at": _ts(3), "detail": {"recipient": f"p@{domain}"}})

    add("sent1", "alpha.com", "sent", "manual_edit", sent_days=3)
    add("sent2", "beta.com", "sent", "manual_edit", sent_days=3)
    add("declined", "gamma.com", "not_interested", "manual_edit", sent_days=3)
    add("pend1", "delta.com", "pending", "manual_edit", scheduled=MONDAY)
    add("pend2", "epsilon.com", "pending", "manual_edit", scheduled=MONDAY)
    add("ai_sent", "zeta.com", "sent", "pain_summary", sent_days=3)
    add("ai_draft", "eta.com", "needs_review", "pain_summary", approved=False)
    add("fix1", "test-pending.csg-internal.invalid", "waiting", "test_fixture", sent_days=90, approved=False)
    conn.tables["outreach_items"], conn.tables["outreach_events"] = items, events
    conn.tables.setdefault("draft_snapshots", [])
    return conn


def frozen(conn, *, without=("draft_snapshots",)):
    return {t: copy.deepcopy(rows) for t, rows in conn.tables.items() if t not in without}


# --- the plan ---------------------------------------------------------------------------------------------

def test_the_plan_keeps_the_human_written_emails_and_invents_no_original_ai_draft(conn):
    world(conn)

    plan = backfill.plan(conn)

    summary = plan.summary()
    assert summary["human_written_items"] == 5 and summary["human_written_sent"] == 3 and summary["human_written_not_sent"] == 2
    assert summary["unedited_ai_sent_items"] == 1 and summary["original_ai_drafts_invented"] == 0
    kinds = {(r["item_id"], r["kind"]) for r in plan.rows}
    assert ("sent1", "human_edit") in kinds and ("sent1", "sent") in kinds and ("pend1", "approved") in kinds
    assert not any(k == "ai_draft" and i in {"sent1", "sent2", "declined", "pend1", "pend2"} for i, k in kinds)
    assert all(r["backfilled"] is True and r["source"] == "backfill" for r in plan.rows)
    human = [r for r in plan.rows if r["kind"] == "human_edit"]
    assert human and all(r["original_ai_available"] is False and r["detail"]["original_ai_available"] is False for r in human)
    assert snapshots.original_ai([dict(r) for r in plan.rows if r["item_id"] == "sent1"]) is None


def test_unsent_ai_drafts_and_the_test_fixtures_are_left_alone(conn):
    world(conn)
    plan = backfill.plan(conn)
    assert "ai_draft" not in {r["item_id"] for r in plan.rows} and "fix1" not in {r["item_id"] for r in plan.rows}
    reasons = {s["item_id"]: s["reason"] for s in plan.skipped}
    assert "unsent AI draft" in reasons["ai_draft"] and "test fixture" in reasons["fix1"]


def test_sent_and_approved_rows_hold_the_text_the_item_holds_and_the_audit_times(conn):
    world(conn)
    plan = backfill.plan(conn)
    sent = next(r for r in plan.rows if r["item_id"] == "sent1" and r["kind"] == "sent")
    approved = next(r for r in plan.rows if r["item_id"] == "sent1" and r["kind"] == "approved")
    item = next(i for i in conn.tables["outreach_items"] if i["item_id"] == "sent1")

    assert sent["body"] == item["body"] and sent["subject"] == item["subject"] and sent["detail"]["sent_at"] == item["sent_at"]
    assert approved["detail"]["approved_at"] and approved["detail"]["recipient"] == "p@alpha.com"
    assert sent["campaign_id"] == "c1" and sent["research_domain"] == "alpha.com" and sent["to_email"] == "p@alpha.com"
    assert sent["contact_name"] == "Priya Shah"


def test_an_approval_or_send_that_an_edit_could_have_changed_is_not_claimed(conn):
    world(conn)
    conn.tables["outreach_events"].append({"event_id": "late", "item_id": "sent1", "event_type": "draft_edited",
                                            "actor": "user", "created_at": _ts(0), "detail": {}})        # an edit AFTER send
    plan = backfill.plan(conn)
    kinds = {r["kind"] for r in plan.rows if r["item_id"] == "sent1"}
    assert kinds == {"human_edit"}
    assert sum("cannot be proven" in s["reason"] for s in plan.skipped if s["item_id"] == "sent1") == 2


def test_planning_changes_nothing(conn):
    world(conn)
    before = copy.deepcopy(conn.tables)
    backfill.plan(conn)
    assert conn.tables == before


# --- applying ---------------------------------------------------------------------------------------------

def test_apply_adds_snapshots_and_changes_no_item_stage_recipient_or_schedule(conn):
    world(conn)
    before = frozen(conn)

    result = backfill.apply(conn, backfill.plan(conn))

    assert result["written"] == len(conn.tables["draft_snapshots"]) > 0
    assert frozen(conn) == before                       # items, events, campaigns, prospects, versions: byte-identical
    pending = [i for i in conn.tables["outreach_items"] if i["stage"] == "pending"]
    assert {i["scheduled_at"] for i in pending} == {MONDAY} and len(pending) == 2
    assert {s["research_domain"] for s in conn.tables["draft_snapshots"]}.isdisjoint({"test-pending.csg-internal.invalid"})


def test_applying_twice_changes_nothing_the_second_time(conn):
    world(conn)
    backfill.apply(conn, backfill.plan(conn))
    snapshot_ids = [s["snapshot_id"] for s in conn.tables["draft_snapshots"]]

    plan = backfill.plan(conn)
    assert plan.rows == [] and plan.already_present == len(snapshot_ids)
    assert backfill.apply(conn, plan)["written"] == 0
    assert [s["snapshot_id"] for s in conn.tables["draft_snapshots"]] == snapshot_ids


def test_apply_refuses_before_the_migration_is_applied(conn, monkeypatch):
    world(conn)
    monkeypatch.setattr(snapshots, "table_available", lambda c: False)
    plan = backfill.plan(conn)
    assert plan.table_available is False and plan.rows           # a dry run still works and reports what it would do
    try:
        backfill.apply(conn, plan)
    except RuntimeError as exc:
        assert "017_draft_snapshots.sql" in str(exc)
    else:                                                          # pragma: no cover
        raise AssertionError("apply must refuse")
    assert conn.tables["draft_snapshots"] == []


def test_the_command_is_a_dry_run_unless_asked(conn, monkeypatch):
    world(conn)
    monkeypatch.setattr(db, "connect", lambda: conn)
    runner = CliRunner()

    dry = runner.invoke(cli.app, ["learning", "backfill", "--show", "3"])
    assert dry.exit_code == 0 and "Dry run: nothing was written" in dry.stdout and "human_written_items: 5" in dry.stdout
    assert conn.tables["draft_snapshots"] == []

    real = runner.invoke(cli.app, ["learning", "backfill", "--apply"])
    assert real.exit_code == 0 and "Wrote" in real.stdout and conn.tables["draft_snapshots"]


# --- what the backfilled emails can and cannot be used for ----------------------------------------------------

def test_backfilled_emails_become_style_examples_without_claiming_any_success(conn):
    world(conn)
    backfill.apply(conn, backfill.plan(conn))

    eligible, excluded = examples.collect(conn)

    by_id = {e.item_id: e for e in eligible}
    assert set(by_id) == {"sent1", "sent2", "pend1", "pend2"}                        # the declined one is not a model
    assert {e["item_id"]: e["reason"] for e in excluded}["declined"].startswith("the recipient declined")
    assert by_id["pend1"].outcome == examples.APPROVED_UNSENT and by_id["sent1"].outcome == examples.WAITING
    assert not any(e.outcome == examples.POSITIVE for e in eligible)                 # nobody replied: nothing is "successful"
    assert all(e.backfilled for e in eligible)
    assert {e.research_domain for e in eligible} == {"alpha.com", "beta.com", "delta.com", "epsilon.com"}   # associations kept


def test_sent_outcomes_are_attributed_not_assumed(conn):
    world(conn)
    conn.tables["conversation_messages"] = [{"message_id": "m1", "item_id": "sent2", "direction": "inbound",
                                              "intent": "interested", "created_at": _ts(1)}]
    backfill.apply(conn, backfill.plan(conn))

    rows = {r["item_id"]: r for r in outcomes.sent_cohort(conn)}

    assert rows["sent2"]["positive"] is True and rows["sent1"]["positive"] is False
    assert rows["declined"]["replied"] is True and rows["declined"]["positive"] is False and rows["declined"]["failed"] is True
    assert rows["ai_sent"]["lineage"] == outcomes.UNEDITED and rows["sent1"]["lineage"] == outcomes.EDITED
    assert all(not r["mature"] for r in rows.values())                                # sent 3 days ago: no rate yet
    assert outcomes.summarize(list(rows.values()))["mature"] == 0
    assert examples.collect(conn)[0] and next(e for e in examples.collect(conn)[0] if e.item_id == "sent2").outcome == examples.POSITIVE
