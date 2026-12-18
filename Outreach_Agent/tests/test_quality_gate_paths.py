"""The three paths that used to bypass the quality gate (invented data, the model is a stub, nothing is sent or fetched).

1. SEND TIME. A card with no stored email is drafted and checked, then handed to a person: it is never sent in the same breath,
   because the person approved a card, not an email they had read. A card with text but no current check is checked first and,
   if the check cannot run at all, goes back to review. An approved, checked email is still sent.
2. RE-IMPORT. When the facts an email rests on, or the person it is written to, change, the stored text is checked again against
   the new research; an approved card that now fails goes back to review. The text is never rewritten and no model is called.
3. AUTOMATION LOOP. Every cycle keeps the quality results of unsent emails current, for every campaign, without a model call,
   without touching an email, a stage, an approval or a recipient, and without a quality problem failing the cycle.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from outreach import db, draft_quality as dq, ingest, personalize, pipeline
from outreach.automation import runner
from outreach.config import load_config
from outreach.conversation import inbox
from outreach.conversation.settings import set_settings
from outreach.models import Campaign, OutreachEvent, OutreachItem

from test_quality_workflow import MIDDLE_A, MIDDLE_B, SIG, Model, answer, checks, seed

T0 = datetime(2026, 5, 1, 12, 0, 0)
BODY = f"Hi Dana,\n\n{MIDDLE_A.format(co='Northwind', city='Austin')}\n\nBest,\n{SIG}"


@pytest.fixture(autouse=True)
def _env(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)
    sent: list[str] = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]) or "msg-1")
    return sent


@pytest.fixture
def sent(_env):
    return _env


def card(conn, domain="northwind.io", *, stage="pending", text=True, campaign="camp1", item_id=None):
    if db.get_campaign(conn, campaign) is None:
        db.create_campaign(conn, Campaign(campaign_id=campaign, name=campaign, research_run_id="run1", created_at=T0))
    seed(conn, domain, domain.split(".")[0].title())
    item = OutreachItem(item_id=item_id or f"item-{domain}", campaign_id=campaign, research_domain=domain, stage=stage,
                        to_email=f"dana@{domain}", personalized_from="research_data",
                        **({"subject": "Platform hiring at Northwind", "body": BODY} if text else {}))
    db.create_item(conn, item)
    return item


def stage_moves(conn, item_id):
    return [e for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]


def legacy(conn, item_id, errors=4):
    """A result recorded before results carried a fingerprint: the state of every card of the Dec 17 campaign."""
    db.add_event(conn, OutreachEvent(event_id=f"{item_id}-legacy", item_id=item_id, event_type=dq.QUALITY_EVENT, actor="system",
                                     detail={"ok": False, "errors": errors, "warnings": 0, "source": "backfill", "issues": []}))


# ======================================================================================================================
# 1. send time
# ======================================================================================================================

def test_a_card_with_no_stored_email_is_drafted_and_checked_then_given_to_a_person_never_sent(conn, monkeypatch, sent):
    Model(monkeypatch, answer(MIDDLE_A))
    item = card(conn, text=False)
    stats = pipeline.send_campaign(conn, load_config(), "camp1")

    assert sent == [] and stats.sent == 0 and stats.skipped == 1 and "northwind.io" in stats.held
    after = db.get_item(conn, item.item_id)
    assert after.stage == "needs_review" and after.subject and after.body.endswith(SIG)         # written, kept, back in review
    (event,) = checks(conn, item.item_id)
    assert event.detail["source"] == "send_time" and event.detail["rules"] == dq.rules_fingerprint()   # and checked
    (move,) = stage_moves(conn, item.item_id)
    assert move.actor == "system" and move.detail["send_blocked"] == "no_stored_draft"
    assert not any(e.actor == "user" for e in db.list_events(conn, item.item_id))                  # nobody approved the new text


def test_the_text_written_at_send_time_goes_back_for_approval_and_only_a_person_can_send_it(conn, monkeypatch, sent):
    Model(monkeypatch, answer(MIDDLE_A))
    item = card(conn, text=False)
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert pipeline.send_campaign(conn, load_config(), "camp1").total == 0                        # nothing pending: nothing sent
    from outreach import api
    api.approve_item(item.item_id)                                                                 # a person reads and approves
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    assert stats.sent == 1 and sent == ["dana@northwind.io"]


def test_a_generic_fallback_written_at_send_time_is_held_too_with_its_reason_and_check(conn, monkeypatch, sent):
    Model(monkeypatch, None)                                                                       # the model is unavailable
    item = card(conn, text=False)
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    after = db.get_item(conn, item.item_id)
    assert sent == [] and after.stage == "needs_review" and after.personalized_from == "template_only"
    events = {e.event_type for e in db.list_events(conn, item.item_id)}
    assert {"draft_failed", dq.QUALITY_EVENT, "stage_change"} <= events
    assert stats.failed == 0                                                                       # held, not failed


def test_if_nothing_can_be_drafted_the_card_is_handed_to_a_person_not_failed_or_sent(conn, monkeypatch, sent):
    item = card(conn, text=False)
    monkeypatch.setattr(pipeline, "draft_message", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    after = db.get_item(conn, item.item_id)
    assert sent == [] and after.stage == "needs_review" and not after.body and stats.failed == 0
    assert "RuntimeError" in stats.held["northwind.io"]


def test_a_half_written_card_counts_as_having_no_stored_email(conn, monkeypatch, sent):
    Model(monkeypatch, answer(MIDDLE_A))
    item = card(conn, text=False)
    db.update_item_fields(conn, item.item_id, subject="Only a subject")
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == [] and db.get_item(conn, item.item_id).stage == "needs_review"


def test_an_approved_email_with_no_recorded_check_is_checked_before_it_is_sent(conn, monkeypatch, sent):
    item = card(conn)
    assert checks(conn, item.item_id) == []
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    assert stats.sent == 1 and sent == ["dana@northwind.io"]                                       # the person's approval stands
    (event,) = checks(conn, item.item_id)
    assert event.detail["source"] == "send_time" and event.detail["rules"] == dq.rules_fingerprint()
    assert db.get_item(conn, item.item_id).body == BODY                                            # the text is exactly what was approved


def test_a_result_made_under_older_rules_is_replaced_before_the_email_is_sent(conn, monkeypatch, sent):
    item = card(conn)
    legacy(conn, item.item_id)
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == ["dana@northwind.io"]
    latest = dq.latest(db.list_events(conn, item.item_id))
    assert latest["source"] == "send_time" and latest["stale"] is False


def test_a_current_result_is_not_rewritten_at_send_time(conn, monkeypatch, sent):
    item = card(conn)
    prospect = db.get_prospect(conn, "northwind.io")
    dq.check_and_record(conn, load_config(), item, prospect, item.subject, item.body, source="manual")
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert [c.detail["source"] for c in checks(conn, item.item_id)] == ["manual"] and sent == ["dana@northwind.io"]


def test_if_the_check_cannot_be_run_the_email_is_not_sent_and_goes_back_to_review(conn, monkeypatch, sent):
    item = card(conn)
    monkeypatch.setattr(dq, "check_and_record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    stats = pipeline.send_campaign(conn, load_config(), "camp1")
    after = db.get_item(conn, item.item_id)
    assert sent == [] and after.stage == "needs_review" and after.body == BODY and stats.failed == 0
    assert "could not be run" in stats.held["northwind.io"]
    (move,) = stage_moves(conn, item.item_id)
    assert move.detail["send_blocked"] == "unchecked_draft"


def test_a_failing_result_does_not_override_a_persons_approval_at_send_time(conn, monkeypatch, sent):
    """Quality is information for the approver: an approved email whose check shows a problem is still the person's call."""
    item = card(conn)
    db.update_item_fields(conn, item.item_id, body=BODY.replace("Best,", "I’m reaching out.\n\nBest,"))
    pipeline.send_campaign(conn, load_config(), "camp1")
    assert sent == ["dana@northwind.io"]
    assert "generic_language" in dq.latest(db.list_events(conn, item.item_id))["unresolved"]


# ======================================================================================================================
# 2. re-import
# ======================================================================================================================

STAMP = {"ready": True, "reasons": [], "advanced": True, "review_required": False, "advisories": []}
KUBE = {"title": "Senior Platform Engineer", "location": "Austin, TX", "url_kind": "job", "practice_area": "DevSecOps/Platform",
        "posted_at": "2026-09-01T00:00:00Z", "description": "You will run our Kubernetes clusters on AWS."}
SPARK = {"title": "Data Engineer", "location": "Remote", "url_kind": "job",
         "description": "Build pipelines with Spark and Airflow."}
DANA = {"email": "dana@northwind.io", "first_name": "Dana", "last_name": "Lee", "position": "Head of Talent Acquisition", "verification": "valid"}
PAT = {"email": "pat@northwind.io", "first_name": "Pat", "last_name": "Kim", "position": "Senior Recruiter", "verification": "valid"}


def detail(postings, people=(DANA,), description="Northwind builds route-optimization software for freight carriers."):
    return {"company": {"domain": "northwind.io", "name": "Northwind", "description": description, "industry": "Logistics software"},
            "score": {"tier": "A", "score": 90}, "qualification": {}, "postings": list(postings),
            "contacts": [dict(p) for p in people], "handoff": STAMP}


def imported(conn, cfg, postings, people=(DANA,), **kw):
    return ingest._refresh_prospect(conn, detail(postings, people, **kw), "run1", cfg)


def reimport_world(conn, stage="pending"):
    """Northwind imported with its Kubernetes role, one email about that role approved (or waiting), result clean."""
    cfg = load_config()
    imported(conn, cfg, [KUBE])
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="c", research_run_id="run1", created_at=T0))
    item = OutreachItem(item_id="i1", campaign_id="camp1", research_domain="northwind.io", stage="needs_review",
                        subject="Platform hiring at Northwind", body=BODY, to_email="dana@northwind.io",
                        personalized_from="research_data")
    db.create_item(conn, item)
    prospect = db.get_prospect(conn, "northwind.io")
    dq.check_and_record(conn, cfg, db.get_item(conn, "i1"), prospect, item.subject, item.body, source="campaign_creation")
    if stage == "pending":
        db.set_stage(conn, "i1", "pending", actor="user", detail={"reason": "manually approved from needs review",
                                                                  "recipient": "dana@northwind.io", "verification": "valid"})
    return cfg


def forbid_model(monkeypatch):
    monkeypatch.setattr(personalize, "_call_llm", lambda prompt: pytest.fail("a re-import must never call a model"))


def test_when_the_facts_change_an_approved_email_that_no_longer_passes_goes_back_to_review_unchanged(conn, monkeypatch):
    cfg = reimport_world(conn)
    forbid_model(monkeypatch)
    before = db.get_item(conn, "i1")
    imported(conn, cfg, [SPARK])                                    # the Kubernetes role (and AWS) are gone from the research

    after = db.get_item(conn, "i1")
    assert after.stage == "needs_review" and (after.subject, after.body, after.to_email) == (before.subject, before.body, before.to_email)
    latest = dq.latest(db.list_events(conn, "i1"))
    assert latest["source"] == "reimport" and latest["unresolved"]
    move = stage_moves(conn, "i1")[-1]
    assert move.actor == "system" and move.to_stage == "needs_review" and move.detail["draft_quality"]
    assert [e.actor for e in stage_moves(conn, "i1")] == ["user", "system"]                       # approval was a person's; no new one


def test_a_waiting_draft_is_rechecked_and_flagged_with_its_reasons(conn, monkeypatch):
    from outreach import api
    cfg = reimport_world(conn, stage="needs_review")
    forbid_model(monkeypatch)
    imported(conn, cfg, [SPARK])
    row = next(r for r in api.campaign_items("camp1"))
    assert row["stage"] == "needs_review" and row["hold_reasons"] == ["draft_quality"] and row["draft_quality"]["source"] == "reimport"
    assert db.get_item(conn, "i1").body == BODY                                                   # never silently rewritten


def test_an_approved_email_that_still_passes_stays_approved(conn, monkeypatch):
    cfg = reimport_world(conn)
    forbid_model(monkeypatch)
    imported(conn, cfg, [KUBE, SPARK])                              # more is known; everything the email says is still true
    assert db.get_item(conn, "i1").stage == "pending"
    assert dq.latest(db.list_events(conn, "i1"))["source"] == "reimport"                          # but it was checked again
    assert [e.actor for e in stage_moves(conn, "i1")] == ["user"]


def test_nothing_relevant_changed_means_no_recheck_and_no_new_record(conn, monkeypatch):
    cfg = reimport_world(conn)
    n = len(db.list_events(conn, "i1"))
    imported(conn, cfg, [KUBE])
    assert len(db.list_events(conn, "i1")) == n and db.get_item(conn, "i1").stage == "pending"


def test_a_new_recipient_is_rechecked_and_the_greeting_that_no_longer_fits_is_flagged(conn, monkeypatch):
    cfg = reimport_world(conn)
    forbid_model(monkeypatch)
    imported(conn, cfg, [KUBE], people=(PAT,))                      # Dana is gone; the draft still says "Hi Dana,"
    item = db.get_item(conn, "i1")
    assert item.stage == "needs_review" and item.to_email == "pat@northwind.io" and item.body == BODY
    latest = dq.latest(db.list_events(conn, "i1"))
    assert latest["source"] == "reimport" and any(i["code"] == "greeting_mismatch" for i in latest["issues"])


def test_if_the_recheck_cannot_run_an_approved_card_is_returned_to_review_not_kept_silently(conn, monkeypatch):
    cfg = reimport_world(conn)
    monkeypatch.setattr(dq, "check_and_record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    imported(conn, cfg, [SPARK])                                    # the refresh itself still completes
    item = db.get_item(conn, "i1")
    assert item.stage == "needs_review" and item.body == BODY
    assert "could not be re-checked" in stage_moves(conn, "i1")[-1].detail["reason"]


def test_a_failed_recheck_leaves_a_waiting_card_exactly_as_it_was(conn, monkeypatch):
    cfg = reimport_world(conn, stage="needs_review")
    monkeypatch.setattr(dq, "check_and_record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    imported(conn, cfg, [SPARK])
    assert db.get_item(conn, "i1").stage == "needs_review" and db.get_item(conn, "i1").body == BODY


def test_a_sent_email_is_never_touched_by_a_re_import(conn, monkeypatch):
    cfg = reimport_world(conn)
    db.set_stage(conn, "i1", "sent", actor="system")
    n = len(db.list_events(conn, "i1"))
    imported(conn, cfg, [SPARK])
    assert db.get_item(conn, "i1").stage == "sent" and len(db.list_events(conn, "i1")) == n


# ======================================================================================================================
# 3. automation loop
# ======================================================================================================================

@pytest.fixture
def imap(monkeypatch):
    monkeypatch.setattr(inbox, "imap_configured", lambda: True)
    monkeypatch.setattr(inbox, "fetch_replies", lambda **kw: [])


def two_campaigns(conn):
    a = card(conn, "northwind.io", stage="needs_review", campaign="camp-a", item_id="a1")
    b = card(conn, "bravo.io", stage="pending", campaign="camp-b", item_id="b1")
    legacy(conn, "a1")                                              # a stale result; b1 has no result at all
    return a, b


def snapshot(conn):
    return {i.item_id: (i.stage, i.subject, i.body, i.to_email) for c in ("camp-a", "camp-b") for i in db.list_items(conn, campaign_id=c)}


def test_a_cycle_refreshes_stale_and_missing_results_and_changes_nothing_else(conn, monkeypatch, imap):
    cfg = load_config()
    a, b = two_campaigns(conn)
    forbid_model(monkeypatch)
    shots = snapshot(conn)
    result = runner.run_cycle(conn, cfg, now=T0)

    assert result.status == "ok" and result.quality == {"campaigns": 2, "checked": 1, "refreshed": 1, "errors": 0}
    assert dq.latest(db.list_events(conn, "a1"))["stale"] is False and dq.latest(db.list_events(conn, "b1"))["stale"] is False
    assert snapshot(conn) == shots                                                                  # text, stage, recipient: untouched
    assert all(e.event_type != "stage_change" for i in ("a1", "b1") for e in db.list_events(conn, i))
    assert db.get_automation_state(conn).last_result["quality"]["refreshed"] == 1                   # reported on the state row


def test_the_quality_upkeep_does_not_depend_on_the_conversation_agent_being_on(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    set_settings(conn, "camp-a", enabled=False)
    set_settings(conn, "camp-b", enabled=False)
    result = runner.run_cycle(conn, cfg, now=T0)
    assert result.quality["campaigns"] == 2 and dq.latest(db.list_events(conn, "a1"))["stale"] is False


def test_a_second_cycle_has_nothing_to_do_and_writes_nothing(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    runner.run_cycle(conn, cfg, now=T0)
    n = sum(len(db.list_events(conn, i)) for i in ("a1", "b1"))
    again = runner.run_cycle(conn, cfg, now=T0 + timedelta(minutes=31))
    assert again.quality["checked"] == 0 and again.quality["refreshed"] == 0
    assert sum(len(db.list_events(conn, i)) for i in ("a1", "b1")) == n


def test_a_changed_checker_makes_every_result_stale_and_the_next_cycle_refreshes_them(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    runner.run_cycle(conn, cfg, now=T0)
    monkeypatch.setattr(dq, "CHECKER_VERSION", dq.CHECKER_VERSION + 1)
    again = runner.run_cycle(conn, cfg, now=T0 + timedelta(minutes=31))
    assert again.quality["refreshed"] == 2 and dq.latest(db.list_events(conn, "a1"))["rules"] == dq.rules_fingerprint()


def test_a_quality_failure_is_reported_but_never_fails_the_cycle_or_changes_its_schedule(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    monkeypatch.setattr(dq, "refresh_stale", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    result = runner.run_cycle(conn, cfg, now=T0)
    state = db.get_automation_state(conn)
    assert result.status == "ok" and result.errors == []                                            # the cycle is not marked failed
    assert result.quality["errors"] == 2 and "db down" in result.quality["error"]
    assert state.consecutive_failures == 0 and state.next_run_at == T0 + timedelta(minutes=30)      # no early-retry backoff


def test_one_campaigns_failure_does_not_stop_the_others(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    real = dq.refresh_stale

    def flaky(c, cf, campaign_id, **k):
        if campaign_id == "camp-a":
            raise RuntimeError("only this one")
        return real(c, cf, campaign_id, **k)

    monkeypatch.setattr(dq, "refresh_stale", flaky)
    result = runner.run_cycle(conn, cfg, now=T0)
    assert result.quality["errors"] == 1 and result.quality["campaigns"] == 1
    assert dq.latest(db.list_events(conn, "b1")) is not None                                        # the other campaign was done


def test_the_upkeep_is_bounded_to_the_most_recent_campaigns(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    monkeypatch.setattr(runner, "MAX_QUALITY_CAMPAIGNS", 1)
    result = runner.run_cycle(conn, cfg, now=T0)
    assert result.quality["campaigns"] == 1


def test_a_skipped_locked_cycle_does_no_quality_work(conn, monkeypatch, imap):
    cfg = load_config()
    two_campaigns(conn)
    runner.ensure_state(conn)
    assert db.claim_automation_lease(conn, "sync", "other", now=T0, until=T0 + timedelta(minutes=20))
    result = runner.run_cycle(conn, cfg, now=T0 + timedelta(minutes=1))
    assert result.status == "skipped_locked" and result.quality is None
    assert [c.detail["source"] for c in checks(conn, "a1")] == ["backfill"]          # only the result the test seeded


# ======================================================================================================================
# reading never writes (found while reviewing the entry paths: the item preview used to draft and store an email on a GET)
# ======================================================================================================================

def test_the_item_preview_of_a_card_with_no_stored_email_reads_only(conn, monkeypatch):
    from outreach import api
    monkeypatch.setattr(personalize, "_call_llm", lambda prompt: pytest.fail("a GET must never call a model"))
    item = card(conn, text=False)
    before = (db.get_item(conn, item.item_id).model_dump(), len(db.list_events(conn, item.item_id)))
    out = api.item_preview(item.item_id)
    assert out["no_stored_draft"] is True and out["subject"] == "" and out["body"] == ""
    assert (db.get_item(conn, item.item_id).model_dump(), len(db.list_events(conn, item.item_id))) == before


def test_the_preview_of_a_stored_email_is_unchanged(conn, monkeypatch):
    from outreach import api
    item = card(conn)
    out = api.item_preview(item.item_id)
    assert out["subject"] == "Platform hiring at Northwind" and out["body"] == BODY and "no_stored_draft" not in out


def test_no_get_route_calls_a_writer_or_a_model_directly():
    """Reading a campaign must never write or call Gemini: a guard over every GET route of the Outreach API. (Name-based: it
    sees direct calls, not what a helper might do, so helpers used by a GET are kept pure by their own tests.)"""
    import ast
    import pathlib
    root = pathlib.Path(pipeline.__file__).parent
    writers = {"update_item_fields", "add_event", "set_stage", "draft_message", "revise_message", "upsert_prospect", "create_item",
               "check_and_record", "record_draft_failure", "create_campaign", "delete_item", "mark_sent", "mark_failed",
               "refresh_stale", "check_unchecked", "settle_campaign", "_record_quality", "_recheck_quality", "_call_llm",
               "update_automation_state"}
    offenders = []
    import warnings
    for path in root.rglob("*.py"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)         # some module has an old regex string; parsing is not running it
            tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            is_get = any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "get" for d in fn.decorator_list)
            called = {c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
                      for c in ast.walk(fn) if isinstance(c, ast.Call)}
            if is_get and called & writers:
                offenders.append((path.name, fn.name, sorted(called & writers)))
    assert offenders == []
