"""Capture: every version of an email's text is kept, nothing is overwritten, and a failure is never silent.

Covers: manual edits (the bug where ``source="manual"`` failed validation and was swallowed), the original AI draft,
the human-edited draft, the approved text and the text that was sent; the relationships each snapshot keeps; the
append-only rule; and the guarantees around it (nothing is approved or sent by capturing, a capture failure is
logged and audited and never blocks the user's action, a database without migration 017 is one warning).
"""

from __future__ import annotations

import logging

import pytest

from outreach import api, db, ingest, personalize, pipeline
from outreach.channels import SendError
from outreach.config import load_config
from outreach.learning import db as learning_db
from outreach.learning import snapshots
from outreach.learning.models import DraftVersion
from outreach.models import Campaign, ImportedProspect, OutreachItem
from outreach.personalize import DraftedMessage

DOMAIN = "pathai.com"
SIGNATURE = personalize._sender_signature(load_config())
AI_SUBJECT = "Staffing PathAI's machine learning roles"
AI_BODY = ("Hi Dana,\n\nPathAI applies machine learning to pathology, and I noticed you are hiring a Machine Learning "
           "Engineer in Boston. Roles like that are hard to fill quickly. CSG is a US talent delivery firm specialised in "
           "technology and AI hiring, and we would be glad to help. Would a short call next week be useful?\n\n"
           f"Best,\n{SIGNATURE}")
HUMAN_SUBJECT = "ML hiring at PathAI"
HUMAN_BODY = ("Hi Dana,\n\nI saw PathAI is hiring a Machine Learning Engineer in Boston. Are you the right person to talk "
              f"to about that role, or is someone else closer to it?\n\nBest,\n{SIGNATURE}")


def _prospect() -> ImportedProspect:
    return ImportedProspect(
        research_domain=DOMAIN, name="PathAI", tier="A", score=88, industry="Digital pathology", region="Boston, MA",
        description="PathAI builds AI-powered research tools and diagnostics that help pathologists detect cancer.",
        contact_email="dana@pathai.com", contact_name="Dana",
        open_reqs=[{"title": "Machine Learning Engineer"}],
        raw_prospect={"contacts": [{"email": "dana@pathai.com", "verification": "valid"}]})


def _setup(conn, monkeypatch, *, stage="needs_review", personalized_from="pain_summary", with_original=True,
           item_id="item1", domain=DOMAIN) -> str:
    monkeypatch.setattr(db, "connect", lambda: conn)
    db.upsert_prospect(conn, _prospect())
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="East Coast", research_run_id="run1"))
    db.create_item(conn, OutreachItem(
        item_id=item_id, campaign_id="camp1", research_domain=domain, stage=stage, subject=AI_SUBJECT, body=AI_BODY,
        personalized_from=personalized_from, to_email="dana@pathai.com"))
    if with_original:
        snapshots.capture(conn, item_id, snapshots.AI_DRAFT, source="campaign_creation")
    return item_id


def _kinds(conn, item_id):
    return [s["kind"] for s in snapshots.list_snapshots(conn, item_id=item_id)]


def _save(item_id, subject=HUMAN_SUBJECT, body=HUMAN_BODY):
    return api.save_draft(item_id, api.DraftRequest(subject=subject, body=body))


# --- manual edits ------------------------------------------------------------------------------------

def test_the_draft_source_that_used_to_fail_validation_is_now_valid():
    """The root cause: 'manual' was not an allowed DraftSource, so every typed edit raised and was swallowed."""
    version = DraftVersion(version_id="v", item_id="i", campaign_id="c", source="manual")
    assert version.source == "manual"


def test_a_typed_edit_is_stored_as_a_version_and_as_a_snapshot(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)

    _save(item_id)

    versions = learning_db.list_draft_versions(conn, item_id=item_id)
    assert [v.source for v in versions] == ["manual"]
    assert versions[0].before_body == AI_BODY and versions[0].after_body == HUMAN_BODY
    assert _kinds(conn, item_id) == ["ai_draft", "human_edit"]
    typed = snapshots.list_snapshots(conn, item_id=item_id, kind="human_edit")[0]
    assert typed["subject"] == HUMAN_SUBJECT and typed["body"] == HUMAN_BODY
    assert typed["source"] == "manual" and typed["actor"] == "user" and typed["created_at"]


def test_the_original_ai_draft_is_never_overwritten_by_the_edit(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)

    _save(item_id)
    _save(item_id, "Another subject", HUMAN_BODY.replace("right person", "best person"))

    original = snapshots.list_snapshots(conn, item_id=item_id, kind="ai_draft")
    assert len(original) == 1 and original[0]["body"] == AI_BODY and original[0]["subject"] == AI_SUBJECT
    assert len(snapshots.list_snapshots(conn, item_id=item_id, kind="human_edit")) == 2   # both edits kept
    assert db.get_item(conn, item_id).body != AI_BODY                                       # the live card moved on


def test_a_typed_edit_never_approves_or_sends(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k) or "m")
    item_id = _setup(conn, monkeypatch)

    _save(item_id)

    assert db.get_item(conn, item_id).stage == "needs_review"
    assert "approved" not in _kinds(conn, item_id) and "sent" not in _kinds(conn, item_id)
    assert sent == []


def test_a_card_from_before_snapshots_keeps_its_stored_text_before_the_first_edit(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch, with_original=False)          # no snapshot yet: made before this existed

    _save(item_id)

    snaps = snapshots.list_snapshots(conn, item_id=item_id)
    assert [s["kind"] for s in snaps] == ["ai_draft", "human_edit"]
    assert snaps[0]["body"] == AI_BODY and snaps[0]["detail"]["basis"] == "stored_text_before_first_snapshot"
    assert snapshots.edit_pair(snaps) is not None                       # a real (AI text, person's text) pair


def test_a_card_already_hand_edited_before_snapshots_is_not_passed_off_as_an_ai_draft(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch, personalized_from="manual_edit", with_original=False)

    _save(item_id)

    snaps = snapshots.list_snapshots(conn, item_id=item_id)
    assert [s["kind"] for s in snaps] == ["human_edit", "human_edit"]
    assert snaps[0]["original_ai_available"] is False
    assert snapshots.original_ai(snaps) is None and snapshots.edit_pair(snaps) is None


def test_revise_keeps_the_instruction_and_a_revision_snapshot(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    monkeypatch.setattr(api.personalize, "revise_message", lambda cfg, p, **k: DraftedMessage(
        subject=HUMAN_SUBJECT, body=HUMAN_BODY, personalized_from="revision"))

    api.revise_item(item_id, api.ReviseRequest(instruction="make it shorter"))

    assert _kinds(conn, item_id) == ["ai_draft", "revision"]
    revision = snapshots.list_snapshots(conn, item_id=item_id, kind="revision")[0]
    assert revision["instruction"] == "make it shorter" and revision["actor"] == "user"


def test_a_redraft_is_recorded_as_a_new_ai_draft_beside_the_first(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: DraftedMessage(
        subject="A different subject", body=AI_BODY.replace("hard to fill", "slow to fill"), personalized_from="pain_summary"))

    api.redraft_item(item_id)

    snaps = snapshots.list_snapshots(conn, item_id=item_id)
    assert [s["kind"] for s in snaps] == ["ai_draft", "ai_draft"]
    assert snaps[0]["body"] == AI_BODY and "slow to fill" in snaps[1]["body"]
    assert snapshots.original_ai(snaps)["snapshot_id"] == snaps[0]["snapshot_id"]


# --- approval and send -------------------------------------------------------------------------------

def test_approval_snapshots_the_text_the_person_approved(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _save(item_id)

    api.approve_item(item_id)

    assert db.get_item(conn, item_id).stage == "pending"
    approved = snapshots.list_snapshots(conn, item_id=item_id, kind="approved")
    assert len(approved) == 1 and approved[0]["body"] == HUMAN_BODY and approved[0]["subject"] == HUMAN_SUBJECT
    assert approved[0]["actor"] == "user" and approved[0]["detail"]["recipient"] == "dana@pathai.com"
    assert _kinds(conn, item_id) == ["ai_draft", "human_edit", "approved"]


def test_the_sent_snapshot_holds_exactly_what_left(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _save(item_id)
    api.approve_item(item_id)
    cfg = load_config()
    cfg.raw["sending"]["dry_run"] = True

    stats = pipeline.send_campaign(conn, cfg, "camp1")

    assert stats.sent == 1
    assert _kinds(conn, item_id) == ["ai_draft", "human_edit", "approved", "sent"]
    sent = snapshots.list_snapshots(conn, item_id=item_id, kind="sent")[0]
    assert sent["body"] == HUMAN_BODY and sent["subject"] == HUMAN_SUBJECT
    assert sent["to_email"] == "dana@pathai.com" and sent["campaign_id"] == "camp1" and sent["research_domain"] == DOMAIN
    assert sent["contact_name"] == "Dana"
    # every earlier snapshot is exactly as it was
    assert snapshots.list_snapshots(conn, item_id=item_id, kind="ai_draft")[0]["body"] == AI_BODY


def test_a_failed_send_records_no_sent_snapshot(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch)
    _save(item_id)
    api.approve_item(item_id)
    cfg = load_config()
    cfg.raw["sending"]["dry_run"] = False

    def boom(*a, **k):
        raise SendError("smtp down")
    monkeypatch.setattr(pipeline, "send_via_channel", boom)

    stats = pipeline.send_campaign(conn, cfg, "camp1")

    assert stats.failed == 1 and db.get_item(conn, item_id).stage == "failed"
    assert "sent" not in _kinds(conn, item_id)


def test_ingest_keeps_the_first_ai_draft_and_still_waits_for_approval(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    prospect = _prospect()
    db.upsert_prospect(conn, prospect)
    campaign = Campaign(campaign_id="camp9", name="New", research_run_id="run1")
    db.create_campaign(conn, campaign)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: DraftedMessage(
        subject=AI_SUBJECT, body=AI_BODY, personalized_from="pain_summary"))

    created = ingest._create_items(conn, load_config(), campaign, [prospect])

    item = created[0]
    assert item.stage == "needs_review"
    snaps = snapshots.list_snapshots(conn, item_id=item.item_id)
    assert [(s["kind"], s["source"]) for s in snaps] == [("ai_draft", "campaign_creation")]
    assert snaps[0]["body"] == AI_BODY and snaps[0]["original_ai_available"] is True


# --- the rules of the table itself ---------------------------------------------------------------------

def test_snapshots_are_append_only_and_identical_repeats_are_not_written_twice(conn, monkeypatch):
    item_id = _setup(conn, monkeypatch, with_original=False)
    first = snapshots.capture(conn, item_id, snapshots.AI_DRAFT, source="a")
    again = snapshots.capture(conn, item_id, snapshots.AI_DRAFT, source="b")
    assert again == first and len(snapshots.list_snapshots(conn, item_id=item_id)) == 1

    db.update_item_fields(conn, item_id, body=AI_BODY + " More.")
    snapshots.capture(conn, item_id, snapshots.AI_DRAFT, source="c")
    snaps = snapshots.list_snapshots(conn, item_id=item_id)
    assert len(snaps) == 2 and snaps[0]["body"] == AI_BODY                      # the first row was not rewritten
    assert snaps[1]["prev_snapshot_id"] == snaps[0]["snapshot_id"] and snaps[1]["seq"] > snaps[0]["seq"]


def test_the_test_campaigns_fixtures_are_never_snapshotted(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="Test", research_run_id="run1"))
    db.create_item(conn, OutreachItem(item_id="t1", campaign_id="camp1", research_domain="test-pending.csg-internal.invalid",
                                      subject="s", body="b"))
    assert snapshots.capture(conn, "t1", snapshots.AI_DRAFT, source="x") is None
    assert snapshots.list_snapshots(conn) == []


# --- failure is never silent, and never blocks ----------------------------------------------------------

def test_a_snapshot_failure_is_logged_audited_and_does_not_block_the_edit(conn, monkeypatch, caplog):
    item_id = _setup(conn, monkeypatch)

    def broken(*a, **k):
        raise RuntimeError("snapshot store broke")
    monkeypatch.setattr(snapshots, "record_snapshot", broken)

    with caplog.at_level(logging.ERROR, logger="outreach.learning"):
        result = _save(item_id)

    assert result["body"] == HUMAN_BODY and db.get_item(conn, item_id).body == HUMAN_BODY      # the edit succeeded
    assert any("could not record the human_edit snapshot" in r.getMessage() and r.exc_info for r in caplog.records)
    audit = [e for e in db.list_events(conn, item_id) if e.event_type == snapshots.FAILURE_EVENT]
    assert audit and audit[0].detail["kind"] == "human_edit" and "snapshot store broke" in audit[0].detail["error"]
    assert snapshots.failure_count(conn) == len(audit) >= 1


def test_a_draft_version_failure_is_logged_and_audited_not_swallowed(conn, monkeypatch, caplog):
    item_id = _setup(conn, monkeypatch)

    def broken(conn, **k):
        raise ValueError("version store broke")
    monkeypatch.setattr(learning_db, "record_draft_edit", broken)

    with caplog.at_level(logging.ERROR, logger="outreach.learning"):
        result = _save(item_id)

    assert result["body"] == HUMAN_BODY
    assert any("draft_version" in r.getMessage() for r in caplog.records)
    assert [e for e in db.list_events(conn, item_id) if e.event_type == snapshots.FAILURE_EVENT]
    assert learning_db.list_draft_versions(conn, item_id=item_id) == []


def test_a_database_without_migration_017_warns_once_and_everything_still_works(conn, monkeypatch, caplog):
    item_id = _setup(conn, monkeypatch, with_original=False)
    real_insert = conn.insert

    def insert(table, rows):
        if table == "draft_snapshots":
            raise db.SupabaseError('POST draft_snapshots -> 404: {"code":"PGRST205","message":"Could not find the table '
                                   "'public.draft_snapshots' in the schema cache\"}")
        return real_insert(table, rows)
    monkeypatch.setattr(conn, "insert", insert)

    with caplog.at_level(logging.WARNING, logger="outreach.learning"):
        _save(item_id)
        _save(item_id, "Again", HUMAN_BODY + " Thanks.")

    assert db.get_item(conn, item_id).subject == "Again"
    warnings = [r for r in caplog.records if "017_draft_snapshots.sql" in r.getMessage()]
    assert len(warnings) == 1                                                  # one warning, not one per edit
    assert [e for e in db.list_events(conn, item_id) if e.event_type == snapshots.FAILURE_EVENT] == []


def _without_the_new_tables(conn, monkeypatch):
    """A production database that has NOT had migration 017 applied: PostgREST answers 404 for both new tables, on reads
    and on writes alike."""
    real = {name: getattr(conn, name) for name in ("select", "insert", "upsert", "update", "delete")}

    def guard(name):
        def call(table, *args, **kwargs):
            if table in ("draft_snapshots", "learning_prompt_uses"):
                raise db.SupabaseError(f'{name} {table} -> 404: {{"code":"PGRST205","message":"Could not find the table '
                                       f"'public.{table}' in the schema cache\"}}")
            return real[name](table, *args, **kwargs)
        return call
    for name in real:
        monkeypatch.setattr(conn, name, guard(name))


def test_before_the_migration_is_applied_every_path_still_works_and_nothing_is_recorded(conn, monkeypatch, caplog):
    """Code deploys on push; migrations do not. The whole edit -> approve -> send flow, the draft guidance and the
    Dashboard views must work with the two new tables absent, with one warning each instead of failures."""
    from outreach.learning import feedback_routes
    from outreach.learning.context import learning_context_for
    from outreach.learning.engine import recompute_insights

    item_id = _setup(conn, monkeypatch, with_original=False)
    _without_the_new_tables(conn, monkeypatch)
    cfg = load_config()
    cfg.raw["sending"]["dry_run"] = True

    with caplog.at_level(logging.WARNING, logger="outreach.learning"):
        api.save_draft(item_id, api.DraftRequest(subject=HUMAN_SUBJECT, body=HUMAN_BODY))
        api.approve_item(item_id)
        recompute_insights(conn)
        context = learning_context_for(conn, cfg, _prospect(), purpose="redraft")
        stats = pipeline.send_campaign(conn, cfg, "camp1")
        overview = feedback_routes.feedback_overview()

    item = db.get_item(conn, item_id)
    assert stats.sent == 1 and item.stage == "sent" and item.body == HUMAN_BODY            # exactly as before the feature
    assert context is None                                                                  # nothing to add to a prompt
    assert overview["migration"]["applied"] is False and "017_draft_snapshots.sql" in overview["migration"]["message"]
    assert overview["capture"]["snapshots"] == 0
    assert [e for e in db.list_events(conn, item_id) if e.event_type == snapshots.FAILURE_EVENT] == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len([r for r in caplog.records if "draft_snapshots is missing" in r.getMessage()]) == 1
