"""The campaign quality gate: what keeps the email-quality problems of the Dec 17 campaign from coming back.

Each test names the problem it pins. Invented data, the model is a stub, nothing reaches Gemini, Hunter or an inbox.

* every drafted email is checked, however it was written (v2, the generic template, the v1 pipeline) and through every
  campaign-entry path covered here (campaign creation, "add prospects");
* a draft that fails is re-drafted and re-checked (bounded retries, the SAME rules, kept only if strictly better);
* each draft is judged against the whole campaign, later drafts included, and a copy is flagged on both sides;
* a draft that still fails is shown as needing a read ("draft_quality"), never as "Awaiting approval" -- and is still
  approvable by a person; passing or failing never approves, moves or sends anything;
* results record the rules that made them; stale ones are recognised on a GET without writing, and refreshed only by an
  explicit POST (dry run by default) or as part of a write the person asked for;
* grounding is not loosened to get a pass.
"""

from __future__ import annotations

import json

import pytest

from outreach import api, db, draft_quality as dq, ingest, personalize, quality_gate
from outreach.config import load_config
from outreach.models import Campaign, OutreachEvent, OutreachItem

from test_quality_workflow import MIDDLE_A, MIDDLE_B, SIG, Model, answer, checks, seed


@pytest.fixture(autouse=True)
def _api_db(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)


STOCK = "I’m reaching out about hiring. " + MIDDLE_A            # a typographic apostrophe: the CallRail opener
GOOD = MIDDLE_A


def create(conn, cfg=None, *domains):
    for d in domains:
        seed(conn, d, d.split(".")[0].title())
    campaign, _ = ingest.create_campaign_from_prospects(conn, cfg or load_config(), limit=10, tiers=["A"])
    return campaign, {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}


def stages(conn, campaign_id):
    return {i.research_domain: i.stage for i in db.list_items(conn, campaign_id=campaign_id)}


def stage_changes(conn, item_id):
    return [e for e in db.list_events(conn, item_id) if e.event_type == "stage_change"]


def board(campaign_id):
    return {r["research_domain"]: r for r in api.campaign_items(campaign_id)}


# --- every draft is checked, however it was written ---------------------------------------------------------------

def test_a_v2_draft_is_checked_and_stamped_with_the_rules_that_made_it(conn, monkeypatch):
    Model(monkeypatch, answer(GOOD))
    campaign, items = create(conn, None, "northwind.io")
    (event,) = checks(conn, items["northwind.io"].item_id)
    assert event.detail["source"] == "campaign_creation" and event.detail["rules"] == dq.rules_fingerprint()
    assert board(campaign.campaign_id)["northwind.io"]["draft_quality"]["rules_current"] is True


def test_the_generic_template_is_checked_too(conn, monkeypatch):
    Model(monkeypatch, None)                                                # the model is unavailable: template fallback
    campaign, items = create(conn, None, "northwind.io")
    item = items["northwind.io"]
    assert item.personalized_from == "template_only"
    (event,) = checks(conn, item.item_id)
    assert event.detail["rules"] == dq.rules_fingerprint()


def test_the_v1_pipeline_is_checked_too(conn, monkeypatch):
    cfg = load_config()
    cfg.personalization["pipeline"] = "v1"
    body = GOOD.format(co="Northwind", city="Austin")
    monkeypatch.setattr(personalize, "_call_llm", lambda prompt: f"SUBJECT: Platform hiring at Northwind\n\nBODY: Hi Dana,\n\n{body}\n\nBest,\n{SIG}")
    campaign, items = create(conn, cfg, "northwind.io")
    item = items["northwind.io"]
    assert item.personalized_from in ("research_data", "pain_summary", "recommended_angle")
    (event,) = checks(conn, item.item_id)
    assert event.detail["source"] == "campaign_creation" and event.detail["rules"]


def test_add_prospects_to_an_existing_campaign_checks_the_new_drafts_the_same_way(conn, monkeypatch):
    Model(monkeypatch, answer(GOOD, co="Alpha"), answer(MIDDLE_B, co="Bravo"))
    campaign, items = create(conn, None, "alpha.io")
    seed(conn, "bravo.io", "Bravo")
    ingest.add_prospects_to_campaign(conn, load_config(), campaign.campaign_id, domains=["bravo.io"])
    added = {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}["bravo.io"]
    assert [e.detail["source"] for e in checks(conn, added.item_id)][0] == "campaign_creation"
    assert all(e.detail["rules"] == dq.rules_fingerprint() for e in checks(conn, added.item_id))


def test_passing_or_failing_never_approves_moves_or_sends(conn, monkeypatch):
    m = Model(monkeypatch, answer(GOOD, co="Alpha"), answer(STOCK, co="Bravo"))
    campaign, items = create(conn, None, "alpha.io", "bravo.io")
    assert set(stages(conn, campaign.campaign_id).values()) == {"needs_review"}
    assert all(stage_changes(conn, i.item_id) == [] for i in items.values())
    assert all(i.sent_at is None for i in db.list_items(conn, campaign_id=campaign.campaign_id))


# --- a draft that fails is improved, re-checked, and kept only if strictly better -----------------------------------

def test_a_stock_opener_is_redrafted_and_the_clean_answer_is_kept(conn, monkeypatch):
    m = Model(monkeypatch, answer(STOCK), answer(GOOD))
    campaign, items = create(conn, None, "northwind.io")
    item = items["northwind.io"]
    assert "reaching out" not in item.body.lower() and len(m.prompts) == 2
    (event,) = checks(conn, item.item_id)
    assert event.detail["repaired"] is True and event.detail["ok"] is True
    assert board(campaign.campaign_id)["northwind.io"]["hold_reasons"] == ["awaiting_approval"]       # ready for a person


def test_the_retries_are_bounded_by_the_setting(conn, monkeypatch):
    m = Model(monkeypatch, answer(STOCK))                                    # the model never improves
    campaign, items = create(conn, None, "northwind.io")
    assert len(m.prompts) == 3                                               # the first draft + repair_attempts (2)
    cfg = load_config()
    cfg.personalization["quality"] = {"repair_attempts": 0}
    m2 = Model(monkeypatch, answer(STOCK))
    create(conn, cfg, "other.io")
    assert len(m2.prompts) == 1


def test_a_rewrite_that_adds_an_unsupported_claim_is_never_kept_to_win_a_pass(conn, monkeypatch):
    worse = answer(GOOD + " We guarantee a shortlist, and our DevOps engineers start next week.")
    m = Model(monkeypatch, answer(STOCK), worse, worse)
    campaign, items = create(conn, None, "northwind.io")
    item = items["northwind.io"]
    assert "guarantee" not in item.body and "DevOps" not in item.body and "reaching out" in item.body.lower()
    issues = {i["code"] for i in checks(conn, item.item_id)[-1].detail["issues"]}
    assert "generic_language" in issues and "banned_claim" not in issues and "unconfirmed_service" not in issues


# --- what still fails is flagged for Manual Review, with reasons --------------------------------------------------------

def test_a_draft_that_cannot_be_fixed_is_flagged_not_treated_as_ready(conn, monkeypatch):
    Model(monkeypatch, answer(STOCK))
    campaign, items = create(conn, None, "northwind.io")
    row = board(campaign.campaign_id)["northwind.io"]
    assert row["stage"] == "needs_review" and row["hold_reasons"] == ["draft_quality"]
    assert "generic_language" in row["draft_quality"]["unresolved"]
    assert any(i["code"] == "generic_language" and i["message"] for i in row["draft_quality"]["issues"])   # clear reasons


def test_a_flagged_draft_can_still_be_approved_by_a_person_and_only_by_a_person(conn, monkeypatch):
    Model(monkeypatch, answer(STOCK))
    campaign, items = create(conn, None, "northwind.io")
    item = items["northwind.io"]
    assert stage_changes(conn, item.item_id) == []                            # nothing approved it
    assert api.approve_item(item.item_id) == {"status": "ok"}                 # a person's approval is still the only way forward
    assert db.get_item(conn, item.item_id).stage == "pending"
    (move,) = stage_changes(conn, item.item_id)
    assert move.actor == "user"
    pending = board(campaign.campaign_id)["northwind.io"]
    assert "draft_quality" not in pending["hold_reasons"] and pending["send_blocked"] is False     # approved: never a send hold


# --- each draft is judged against the whole campaign ------------------------------------------------------------------

def _two_copies(conn, monkeypatch):
    """Two drafts that were each fine when written alone (no sibling existed) and are copies of each other now."""
    seed(conn, "alpha.io", "Alpha")
    seed(conn, "bravo.io", "Bravo")
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="Camp", research_run_id="run1"))
    cfg = load_config()
    made = {}
    for domain, co in (("alpha.io", "Alpha"), ("bravo.io", "Bravo")):
        body = f"Hi Dana,\n\n{GOOD.format(co=co, city='Austin')}\n\nBest,\n{SIG}"
        item = OutreachItem(item_id=f"i-{co}", campaign_id="camp1", research_domain=domain, stage="needs_review",
                            subject=f"Platform hiring at {co}", body=body, to_email=f"dana@{domain}", personalized_from="research_data")
        db.create_item(conn, item)
        prospect = db.get_prospect(conn, domain)
        report = dq.evaluate(cfg, prospect, item.subject, body, sheet=__import__("outreach.context", fromlist=["x"]).sheet_for(cfg, prospect), siblings=[])
        dq.record(conn, item.item_id, report, source="campaign_creation")
        made[domain] = item
    return cfg, made


def test_a_copy_that_only_the_later_draft_could_see_is_found_and_the_earlier_one_is_redrafted(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    assert all(not dq.latest(db.list_events(conn, i.item_id))["unresolved"] for i in made.values())    # clean when written
    m = Model(monkeypatch, answer(MIDDLE_B, co="Bravo"))
    out = quality_gate.settle_campaign(conn, cfg, "camp1")
    assert out["checked"] == 2 and out["redrafted"] == 1                       # one rewrite resolves the pair
    bodies = {i.item_id: i.body for i in db.list_items(conn, campaign_id="camp1")}
    assert bodies["i-Alpha"] != bodies["i-Bravo"]
    redrafted = [i for i in ("i-Alpha", "i-Bravo") if any(c.detail["source"] == "campaign_review" and c.detail["repaired"] for c in checks(conn, i))]
    assert len(redrafted) == 1 and "Data Engineer opening" in bodies[redrafted[0]]
    assert all(i.stage == "needs_review" for i in db.list_items(conn, campaign_id="camp1"))
    final = {i: dq.latest(db.list_events(conn, i)) for i in ("i-Alpha", "i-Bravo")}
    assert all(not f["unresolved"] and f["rules_current"] for f in final.values())      # neither is flagged any more


def test_a_draft_a_person_has_written_is_flagged_but_never_rewritten(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    for item_id in ("i-Alpha", "i-Bravo"):
        db.update_item_fields(conn, item_id, personalized_from="manual_edit")
    m = Model(monkeypatch, answer(MIDDLE_B, co="Alpha"))
    before = {i.item_id: i.body for i in db.list_items(conn, campaign_id="camp1")}
    out = quality_gate.settle_campaign(conn, cfg, "camp1")
    assert m.prompts == [] and out["redrafted"] == 0 and out["unresolved"] == 2
    assert {i.item_id: i.body for i in db.list_items(conn, campaign_id="camp1")} == before


def test_a_draft_that_already_used_its_retries_is_not_redrafted_again(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    prospect = db.get_prospect(conn, "alpha.io")
    bad = dq.evaluate(cfg, prospect, made["alpha.io"].subject, made["alpha.io"].body.replace("Best,", "We guarantee it.\n\nBest,"),
                      sheet=__import__("outreach.context", fromlist=["x"]).sheet_for(cfg, prospect), siblings=[])
    dq.record(conn, "i-Alpha", bad, source="campaign_creation")          # it failed on its own when it was made
    m = Model(monkeypatch, answer(MIDDLE_B, co="Alpha"))
    quality_gate.settle_campaign(conn, cfg, "camp1", item_ids=["i-Alpha"])
    assert m.prompts == []                                                # reported, not retried a second time


def test_the_gate_is_idempotent(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    Model(monkeypatch, answer(MIDDLE_B, co="Alpha"))
    quality_gate.settle_campaign(conn, cfg, "camp1")
    n = sum(len(checks(conn, i)) for i in ("i-Alpha", "i-Bravo"))
    m = Model(monkeypatch, answer(MIDDLE_B, co="Alpha"))
    again = quality_gate.settle_campaign(conn, cfg, "camp1")
    assert m.prompts == [] and again["redrafted"] == 0 and again["recorded"] == 0
    assert sum(len(checks(conn, i)) for i in ("i-Alpha", "i-Bravo")) == n


# --- stale results ---------------------------------------------------------------------------------------------------

def _legacy_result(conn, item_id, errors):
    """A result recorded before results carried a fingerprint, as the 8 cards of the campaign had."""
    db.add_event(conn, OutreachEvent(event_id=f"{item_id}-legacy", item_id=item_id, event_type=dq.QUALITY_EVENT, actor="system",
                                     detail={"ok": False, "errors": errors, "warnings": 0, "source": "backfill", "issues": [
                                         {"code": "unconfirmed_service", "severity": "error", "message": "m",
                                          "detail": "CSG places direct-hire (permanent) talent"}] * errors}))


def test_reading_the_board_flags_a_stale_result_and_writes_nothing(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    _legacy_result(conn, "i-Alpha", 1)
    events_before = [len(db.list_events(conn, i)) for i in ("i-Alpha", "i-Bravo")]
    rows = board("camp1")
    assert rows["alpha.io"]["draft_quality"]["stale"] is True and rows["alpha.io"]["draft_quality"]["rules_current"] is None
    assert rows["bravo.io"]["draft_quality"]["stale"] is False
    assert [len(db.list_events(conn, i)) for i in ("i-Alpha", "i-Bravo")] == events_before         # a GET never writes


def test_the_refresh_route_is_a_dry_run_unless_asked_and_then_only_appends(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    _legacy_result(conn, "i-Alpha", 4)
    shots = {i.item_id: (i.stage, i.subject, i.body, i.to_email) for i in db.list_items(conn, campaign_id="camp1")}
    n = len(db.list_events(conn, "i-Alpha"))

    plan = api.refresh_campaign_quality("camp1")
    assert plan["apply"] is False and plan["events_written"] == 0 and len(db.list_events(conn, "i-Alpha")) == n
    row = next(r for r in plan["items"] if r["item_id"] == "i-Alpha")
    assert row["reason"] == "stale" and row["old"]["errors"] == 4 and row["new"]["errors"] == 0

    done = api.refresh_campaign_quality("camp1", apply=True)
    assert done["events_written"] >= 1 and len(db.list_events(conn, "i-Alpha")) == n + 1
    assert {i.item_id: (i.stage, i.subject, i.body, i.to_email) for i in db.list_items(conn, campaign_id="camp1")} == shots
    assert board("camp1")["alpha.io"]["draft_quality"]["stale"] is False
    assert all(e.event_type != "stage_change" for e in db.list_events(conn, "i-Alpha"))


def test_a_refresh_keeps_a_genuine_error_it_does_not_launder_it(conn, monkeypatch):
    cfg, made = _two_copies(conn, monkeypatch)
    item = db.get_item(conn, "i-Alpha")
    db.update_item_fields(conn, "i-Alpha", body=item.body.replace("Best,", "We place DevOps engineers and guarantee results.\n\nBest,"))
    _legacy_result(conn, "i-Alpha", 4)
    api.refresh_campaign_quality("camp1", apply=True)
    latest = dq.latest(db.list_events(conn, "i-Alpha"))
    assert "unconfirmed_service" in latest["unresolved"] or "banned_claim" in latest["unresolved"]
    assert board("camp1")["alpha.io"]["hold_reasons"] == ["draft_quality"]


def test_creating_new_drafts_also_refreshes_the_campaigns_stale_results(conn, monkeypatch):
    Model(monkeypatch, answer(GOOD, co="Alpha"), answer(MIDDLE_B, co="Bravo"))
    campaign, items = create(conn, None, "alpha.io")
    alpha = items["alpha.io"]
    db.add_event(conn, OutreachEvent(event_id="old-result", item_id=alpha.item_id, event_type=dq.QUALITY_EVENT, actor="system",
                                     detail={"ok": False, "errors": 4, "warnings": 0, "source": "backfill", "issues": []}))
    assert dq.latest(db.list_events(conn, alpha.item_id))["stale"] is True
    seed(conn, "bravo.io", "Bravo")
    ingest.add_prospects_to_campaign(conn, load_config(), campaign.campaign_id, domains=["bravo.io"])
    latest = dq.latest(db.list_events(conn, alpha.item_id))
    assert latest["stale"] is False and latest["source"] == "refresh"
    assert db.get_item(conn, alpha.item_id).stage == "needs_review"


def test_a_checker_or_guide_change_makes_every_older_result_stale(conn, monkeypatch):
    Model(monkeypatch, answer(GOOD))
    campaign, items = create(conn, None, "northwind.io")
    assert board(campaign.campaign_id)["northwind.io"]["draft_quality"]["stale"] is False
    monkeypatch.setattr(dq, "CHECKER_VERSION", dq.CHECKER_VERSION + 1)
    assert board(campaign.campaign_id)["northwind.io"]["draft_quality"]["stale"] is True


# --- redrafts and edits by a person go through the same gate (already wired; pinned here) ----------------------------------

def test_a_persons_redraft_is_checked_with_the_campaign_around_it_and_stays_in_review(conn, monkeypatch):
    Model(monkeypatch, answer(GOOD, co="Alpha"), answer(MIDDLE_B, co="Bravo"))
    campaign, items = create(conn, None, "alpha.io", "bravo.io")
    item = items["bravo.io"]
    m = Model(monkeypatch, answer(MIDDLE_B, co="Bravo"))
    out = api.redraft_item(item.item_id)
    assert out["stage"] == "needs_review"
    assert checks(conn, item.item_id)[-1].detail["source"] == "redraft" and checks(conn, item.item_id)[-1].detail["rules"]
    assert "Already used in this campaign" in m.prompts[0]                         # the campaign's other drafts are in the prompt


def test_a_typed_edit_is_checked_and_the_hold_reason_follows_the_result(conn, monkeypatch):
    Model(monkeypatch, answer(GOOD))
    campaign, items = create(conn, None, "northwind.io")
    item = items["northwind.io"]
    api.save_draft(item.item_id, api.DraftRequest(subject="Platform hiring at Northwind",
                                                  body=item.body.replace("CSG is", "I’m reaching out because CSG is")))
    row = board(campaign.campaign_id)["northwind.io"]
    assert checks(conn, item.item_id)[-1].detail["source"] == "manual"
    assert row["hold_reasons"] == ["draft_quality"] and "generic_language" in row["draft_quality"]["unresolved"]
    assert row["stage"] == "needs_review"
