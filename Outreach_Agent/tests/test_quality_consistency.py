"""Audit finding F (server side) -- the quality information a card shows is always about the email it shows.

* a redraft answers with the check of the NEW text and the card's current hold reasons (the Dashboard patches both);
* changing the recipient re-runs the check, because the greeting (and so the text) followed the person;
* a draft made before the check existed gets one (``POST /campaigns/{id}/check-drafts``) without changing anything;
* a positioning guide that fails to load is never silent: it is logged, reported by ``/positioning/status`` and shown as a
  ``positioning_unavailable`` warning on every draft check (the guide still confirms nothing, so drafts say LESS).

Invented data, no network, no model, nothing sent.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from outreach import api, db, draft_quality as dq, drafting, positioning, recipient_change
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem
from outreach.personalize import DraftedMessage

SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
BODY = (
    "Hi Dana,\n\nNorthwind has a Senior Platform Engineer role open in Austin, and it centres on running Kubernetes on "
    "AWS. Platform hires like that tend to take longer than a team expects.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to "
    "about that role, or is someone else closer to it?\n\nBest,\n" + SIG)
POSTINGS = [{"title": "Senior Platform Engineer", "location": "Austin, TX", "url_kind": "job",
             "description": "You will run our Kubernetes clusters on AWS and improve deployment reliability."}]


def contacts():
    return [{"email": "dana@northwind.io", "first_name": "Dana", "last_name": "Lee", "position": "Head of Talent Acquisition",
             "verification": "valid"},
            {"email": "sam@northwind.io", "first_name": "Sam", "last_name": "Park", "position": "Senior Recruiter",
             "verification": "valid"}]


@pytest.fixture
def world(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="Camp", research_run_id="run1"))
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="northwind.io", research_run_id="run1", name="Northwind", tier="A", score=90,
        industry="Logistics software", description="Northwind builds route-optimization software for freight carriers.",
        contact_name="Dana Lee", contact_email="dana@northwind.io", contact_position="Head of Talent Acquisition",
        hiring_signal="confirmed", open_reqs=POSTINGS,
        raw_prospect={"handoff": {"advanced": True}, "contacts": contacts()}))
    item = OutreachItem(item_id="i1", campaign_id="camp1", research_domain="northwind.io", stage="needs_review",
                        subject="Platform hiring at Northwind", body=BODY, to_email="dana@northwind.io",
                        personalized_from="research_data")
    db.create_item(conn, item)
    return SimpleNamespace(conn=conn, item=item)


def sources(conn, item_id="i1"):
    return [e.detail.get("source") for e in db.list_events(conn, item_id) if e.event_type == dq.QUALITY_EVENT]


def checked(w, source="campaign_creation"):
    prospect = db.get_prospect(w.conn, "northwind.io")
    return dq.check_and_record(w.conn, load_config(), db.get_item(w.conn, "i1"), prospect, w.item.subject, w.item.body,
                               source=source)


# --- changing the recipient re-runs the check ------------------------------------------------------------------

def test_changing_the_recipient_checks_the_draft_as_it_now_reads(world):
    assert checked(world).ok
    assert sources(world.conn) == ["campaign_creation"]

    result = api.change_item_recipient("i1", api.RecipientRequest(email="sam@northwind.io"))

    assert db.get_item(world.conn, "i1").body.startswith("Hi Sam,")            # the greeting followed the person
    assert sources(world.conn) == ["campaign_creation", "recipient_change"]    # ... and so did the check
    assert result["draft_quality"]["source"] == "recipient_change"
    assert result["stage"] == "needs_review"                                    # and nothing was approved or moved


def test_the_check_judges_the_greeting_against_the_new_recipient_not_the_company_default(world, monkeypatch):
    """If the greeting is NOT swapped (a draft that does not open with a plain "Hi <name>,"), the new check says so."""
    checked(world)
    monkeypatch.setattr(recipient_change, "swap_greeting", lambda body, old, new: (body, False))

    result = api.change_item_recipient("i1", api.RecipientRequest(email="sam@northwind.io"))

    issues = {i["code"]: i for i in result["draft_quality"]["issues"]}
    assert "greeting_mismatch" in issues and "Dana" in issues["greeting_mismatch"]["detail"]
    assert "Sam" in issues["greeting_mismatch"]["detail"]


def test_changing_to_the_same_recipient_still_leaves_one_consistent_check(world):
    checked(world)
    api.change_item_recipient("i1", api.RecipientRequest(email="dana@northwind.io"))
    latest = dq.quality_by_item(world.conn, ["i1"])["i1"]
    assert latest["ok"] and latest["source"] == "recipient_change"


def test_a_sent_email_is_never_rechecked_by_a_recipient_change(world):
    db.set_stage(world.conn, "i1", "sent", actor="user", detail={})
    with pytest.raises(Exception):
        api.change_item_recipient("i1", api.RecipientRequest(email="sam@northwind.io"))
    assert sources(world.conn) == []


# --- a redraft answers with the check of its own text ----------------------------------------------------------

def test_a_redraft_returns_the_check_of_the_new_text_and_the_cards_current_hold_reasons(world, monkeypatch):
    checked(world)
    new_body = BODY.replace("Platform hires like that tend to take longer than a team expects.",
                            "Roles like that often outlast a team's own recruiting capacity.")
    report = dq.evaluate(load_config(), db.get_prospect(world.conn, "northwind.io"), "A fresh take", new_body)
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: DraftedMessage(
        subject="A fresh take", body=new_body, personalized_from="research_data", quality=report))

    result = api.redraft_item("i1")

    assert result["subject"] == "A fresh take" and result["kept_existing_draft"] is False
    assert result["draft_quality"]["source"] == "redraft"
    assert sources(world.conn) == ["campaign_creation", "redraft"]
    assert result["hold_reasons"] and result["recipient_status"] == "valid"      # what the card needs to repaint itself
    assert result["stage"] == "needs_review"


# --- drafts made before the check existed ------------------------------------------------------------------------

def test_a_draft_with_no_recorded_check_gets_one_and_nothing_else_changes(world):
    sent = OutreachItem(item_id="i2", campaign_id="camp1", research_domain="other.io", stage="sent", subject="s", body="b")
    db.upsert_prospect(world.conn, ImportedProspect(research_domain="other.io"))
    db.create_item(world.conn, sent)
    before = db.get_item(world.conn, "i1").model_dump(mode="json")
    assert all(not i.get("draft_quality") for i in api.campaign_items("camp1"))      # the board shows none yet
    assert dq.quality_by_item(world.conn, ["i1"]) == {"i1": None}

    result = api.check_campaign_drafts("camp1")

    assert result == {"checked": 1, "already_checked": 0, "skipped": 0}
    assert sources(world.conn) == ["backfill"] and sources(world.conn, "i2") == []        # the sent one is not touched
    assert db.get_item(world.conn, "i1").model_dump(mode="json") == before
    card = next(i for i in api.campaign_items("camp1") if i["item_id"] == "i1")
    assert card["draft_quality"]["source"] == "backfill"
    assert api.check_campaign_drafts("camp1") == {"checked": 0, "already_checked": 1, "skipped": 0}   # repeating adds none
    assert sources(world.conn) == ["backfill"]


def test_the_backfill_never_calls_a_model(world, monkeypatch):
    from outreach import personalize
    monkeypatch.setattr(personalize, "_call_llm", lambda prompt: pytest.fail("the check must not call a model"))
    api.check_campaign_drafts("camp1")


def test_the_backfill_refuses_an_unknown_campaign(world):
    with pytest.raises(Exception) as err:
        api.check_campaign_drafts("nope")
    assert getattr(err.value, "status_code", None) == 404


# --- a broken positioning guide is visible ----------------------------------------------------------------------

BROKEN = {
    "not yaml at all": "claims: [unclosed",
    "a claim with no id": "claims:\n  - {kind: identity, status: confirmed, text: x, source: y}\n",
    "a confirmed claim with no source": "claims:\n  - {id: a, kind: identity, status: confirmed, text: x}\n",
    "an unknown status": "claims:\n  - {id: a, kind: identity, status: maybe, text: x, source: y}\n",
    "a pattern that does not compile": "never_claim:\n  - {id: bad, pattern: '(unclosed', reason: r}\n",
    "a list instead of a mapping": "- a\n- b\n",
}


@pytest.fixture(autouse=True)
def _fresh_log_memory(monkeypatch):
    monkeypatch.setattr(positioning, "_LOGGED", set())


@pytest.mark.parametrize("label", list(BROKEN))
def test_a_malformed_guide_confirms_nothing_but_says_why(label, tmp_path, caplog):
    path = tmp_path / "guide.yaml"
    path.write_text(BROKEN[label], encoding="utf-8")

    with caplog.at_level(logging.ERROR, logger=positioning.logger.name):
        guide = positioning.load_or_empty(path)

    assert guide.confirmed() == [] and guide.error                      # nothing confirmed ...
    assert any("positioning guide is unusable" in r.getMessage() for r in caplog.records)    # ... and it is logged
    status = positioning.status(path)
    assert status["ok"] is False and status["error"] == guide.error and status["confirmed_claims"] == 0


def test_the_same_problem_is_logged_once(tmp_path, caplog):
    path = tmp_path / "guide.yaml"
    path.write_text("claims: [unclosed", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger=positioning.logger.name):
        for _ in range(3):
            positioning.load_or_empty(path)
    assert len([r for r in caplog.records if "unusable" in r.getMessage()]) == 1


def test_a_missing_guide_is_reported_too(tmp_path):
    guide = positioning.load_or_empty(tmp_path / "nope.yaml")
    assert guide.error and not positioning.status(tmp_path / "nope.yaml")["ok"]


def test_the_packaged_guide_loads_cleanly_and_is_not_an_error():
    status = positioning.status()
    assert status == {"ok": True, "error": None, "confirmed_claims": 1, "claims": status["claims"]}
    assert positioning.load_or_empty().error == ""
    assert positioning.Positioning.empty().error == ""                     # deliberately empty is not a failure


def test_every_draft_check_reports_the_unusable_guide(world, tmp_path):
    path = tmp_path / "guide.yaml"
    path.write_text("claims: [unclosed", encoding="utf-8")
    guide = positioning.load_or_empty(path)

    report = dq.evaluate(load_config(), db.get_prospect(world.conn, "northwind.io"), world.item.subject, BODY, guide=guide)
    good = dq.evaluate(load_config(), db.get_prospect(world.conn, "northwind.io"), world.item.subject, BODY,
                       guide=positioning.load())

    issue = next(i for i in report.issues if i.code == "positioning_unavailable")
    assert issue.severity == dq.WARNING and issue.detail and issue.category == "configuration"
    assert "positioning_unavailable" not in good.codes()
    assert not report.needs_repair() or report.errors                 # a warning never forces a repair by itself


def test_the_status_route_and_a_draft_made_with_a_broken_guide(world, monkeypatch, tmp_path):
    path = tmp_path / "guide.yaml"
    path.write_text("claims: [unclosed", encoding="utf-8")
    monkeypatch.setattr(positioning, "asset_path", lambda *parts: path)

    status = api.positioning_status()
    assert status["ok"] is False and status["error"]

    from outreach import personalize
    monkeypatch.setattr(personalize, "_call_llm", lambda prompt: (
        '{"subject": "Platform hiring at Northwind", "body": "' + BODY.split("\n\n", 1)[1].rsplit("\n\nBest", 1)[0].replace("\n", "\\n")
        + '", "facts_used": ["R1"], "csg_claims": []}'))
    drafted = drafting.draft(load_config(), db.get_prospect(world.conn, "northwind.io"))
    assert "positioning_unavailable" in drafted.quality.codes()
