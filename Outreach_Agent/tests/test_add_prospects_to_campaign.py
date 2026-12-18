"""An import only fills the prospect cache; putting cached companies into a campaign is its own, explicit step.

``ingest.add_prospects_to_campaign`` (``POST /campaigns/{id}/prospects``) and an import started with a
``campaign_id`` create a Manual Review card for each ELIGIBLE company that has none in the campaign the person
named. These tests pin: the cards appear, in the chosen campaign; a repeat creates nothing and never touches an
existing card; nothing ineligible becomes a card; nothing is approved, moved to Pending or sent. Invented data,
no network, no model.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from outreach import api, db, ingest
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem
from test_tier_advancement import TOP5, _Client, _ten


def _prospect(domain, tier="A", score=80, advanced=True, contact=True, name=None):
    return ImportedProspect(
        research_domain=domain, research_run_id="run-9", research_run_ids=["run-9"], name=name or domain, tier=tier,
        score=score, contact_email=f"pat@{domain}" if contact else None,
        raw_prospect={**({"handoff": {"ready": True, "advanced": True}} if advanced else {}),
                      **({"contacts": [{"email": f"pat@{domain}", "verification": "valid"}]} if contact else {})})


@pytest.fixture
def world(conn, monkeypatch):
    drafted: list[str] = []

    def fake_draft(cfg, p, **kwargs):
        drafted.append(p.research_domain)
        return SimpleNamespace(subject=f"Hello {p.research_domain}", body="body", personalized_from="research_data")

    monkeypatch.setattr(ingest, "draft_message", fake_draft)
    cfg = load_config()
    campaign = Campaign(campaign_id="camp-1", name="My campaign", research_run_id=None)
    other = Campaign(campaign_id="camp-2", name="Other campaign", research_run_id=None)
    db.create_campaign(conn, campaign)
    db.create_campaign(conn, other)
    return SimpleNamespace(conn=conn, cfg=cfg, campaign=campaign, other=other, drafted=drafted)


def _items(w, campaign_id="camp-1"):
    return {i.research_domain: i for i in db.list_items(w.conn, campaign_id=campaign_id)}


# --- the import alone never makes a card (the bug this fixes) ---------------------------------------

def test_an_import_alone_creates_no_campaign_card(world, monkeypatch):
    rows, details = _ten()
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: _Client(rows, details, selection=TOP5))

    imported, _ = ingest.import_prospects(world.conn, world.cfg, "run-9", tiers=["A", "B"])

    assert len(imported) == len(TOP5)
    assert db.list_items(world.conn) == []                       # cached, but no card anywhere


# --- adding to the named campaign ---------------------------------------------------------------------

def test_eligible_prospects_become_manual_review_cards_in_the_chosen_campaign_only(world):
    for d in ("a.com", "b.com"):
        db.upsert_prospect(world.conn, _prospect(d))
    db.upsert_prospect(world.conn, _prospect("nocontact.com", contact=False))

    report = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com", "b.com", "nocontact.com"])

    items = _items(world)
    assert sorted(items) == ["a.com", "b.com", "nocontact.com"]
    assert {i.stage for i in items.values()} == {"needs_review"}   # never Pending, never sent
    assert all(i.sent_at is None for i in items.values())
    assert items["a.com"].to_email == "pat@a.com" and items["nocontact.com"].to_email is None
    assert _items(world, "camp-2") == {}                           # nothing leaks into another campaign
    assert {r["domain"] for r in report["added"]} == {"a.com", "b.com", "nocontact.com"}
    assert report["awaiting_contact"] == ["nocontact.com"]
    assert report["campaign_id"] == "camp-1" and report["campaign_name"] == "My campaign"
    assert not (report["already_in_campaign"] or report["engaged_elsewhere"] or report["not_eligible"]
                or report["not_imported"])


def test_adding_by_run_takes_every_cached_prospect_of_that_run(world):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    other_run = _prospect("z.com")
    other_run.research_run_id, other_run.research_run_ids = "run-1", ["run-1"]
    db.upsert_prospect(world.conn, other_run)

    report = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", run_id="run-9")

    assert [r["domain"] for r in report["added"]] == ["a.com"]
    assert sorted(_items(world)) == ["a.com"]


def test_nothing_is_added_unless_the_caller_names_companies_or_a_run(world):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    with pytest.raises(ingest.AddProspectsError, match="name the companies"):
        ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1")
    assert db.list_items(world.conn) == []


def test_an_unknown_or_synthetic_campaign_is_refused_and_nothing_is_written(world):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    test_campaign = Campaign(campaign_id="camp-test", name="Test Campaign", selection={"test": True})
    db.create_campaign(world.conn, test_campaign)

    with pytest.raises(ingest.AddProspectsError) as unknown:
        ingest.add_prospects_to_campaign(world.conn, world.cfg, "nope", domains=["a.com"])
    with pytest.raises(ingest.AddProspectsError) as synthetic:
        ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-test", domains=["a.com"])

    assert unknown.value.status == 404 and synthetic.value.status == 400
    assert db.list_items(world.conn) == [] and world.drafted == []


# --- re-importing / repeating never duplicates and never touches an existing card ------------------------

def test_repeating_the_add_creates_nothing_and_leaves_existing_cards_untouched(world):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    db.upsert_prospect(world.conn, _prospect("b.com"))
    ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"])
    # a person has worked on a.com's card: their own recipient, an approved draft, then it was sent
    item = _items(world)["a.com"]
    db.update_item_fields(world.conn, item.item_id, to_email="chosen@a.com", subject="Hand written",
                          body="My own words", personalized_from="manual_edit")
    db.set_stage(world.conn, item.item_id, "sent", actor="user", detail={})
    before = db.get_item(world.conn, item.item_id).model_dump(mode="json")
    drafted_before = list(world.drafted)

    again = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com", "b.com"])

    assert [r["domain"] for r in again["added"]] == ["b.com"]
    assert [r["domain"] for r in again["already_in_campaign"]] == ["a.com"]
    assert again["already_in_campaign"][0]["stage"] == "sent"
    assert db.get_item(world.conn, item.item_id).model_dump(mode="json") == before     # byte for byte
    assert world.drafted == drafted_before + ["b.com"]             # a.com was not even drafted again
    third = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com", "b.com"])
    assert third["added"] == [] and len(db.list_items(world.conn, campaign_id="camp-1")) == 2


def test_a_failed_card_in_this_campaign_is_not_overwritten_either(world):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    db.create_item(world.conn, OutreachItem(item_id="old", campaign_id="camp-1", research_domain="a.com",
                                            stage="failed", subject="kept", body="kept", error="smtp"))

    report = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"])

    assert report["added"] == [] and report["already_in_campaign"][0]["stage"] == "failed"
    assert db.get_item(world.conn, "old").subject == "kept"


def test_a_company_may_be_in_several_campaigns_and_each_card_keeps_its_own_recipient(world):
    """Uniqueness is (campaign_id, research_domain): a card elsewhere is reported, not a reason to refuse, and it is untouched."""
    db.upsert_prospect(world.conn, _prospect("a.com"))
    db.create_item(world.conn, OutreachItem(item_id="elsewhere", campaign_id="camp-2", research_domain="a.com",
                                            stage="pending", subject="s", body="b", to_email="chosen@a.com"))
    before = db.get_item(world.conn, "elsewhere").model_dump(mode="json")

    report = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"])

    assert [r["domain"] for r in report["added"]] == ["a.com"]
    assert report["added"][0]["other_campaigns"] == [
        {"campaign_id": "camp-2", "campaign_name": "Other campaign", "stage": "pending", "engaged": False}]
    new = _items(world)["a.com"]
    assert new.stage == "needs_review" and new.campaign_id == "camp-1" and new.item_id != "elsewhere"
    assert new.to_email == "pat@a.com"                                   # the company default, not the other card's pick
    assert db.get_item(world.conn, "elsewhere").model_dump(mode="json") == before
    assert len(db.items_for_domains(world.conn, ["a.com"])) == 2


@pytest.mark.parametrize("stage", ["sent", "waiting", "replied", "booked", "not_interested"])
def test_a_company_another_campaign_already_contacted_is_held_back_until_confirmed(world, stage):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    db.create_item(world.conn, OutreachItem(item_id="elsewhere", campaign_id="camp-2", research_domain="a.com",
                                            stage=stage, subject="s", body="b"))

    held = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"])

    assert held["added"] == [] and _items(world) == {} and world.drafted == []
    assert [r["domain"] for r in held["engaged_elsewhere"]] == ["a.com"]
    assert held["engaged_elsewhere"][0]["other_campaigns"][0]["engaged"] is True
    plan = ingest.plan_add_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"])
    assert plan.engaged_elsewhere("a.com") and [p.research_domain for p in plan.addable] == ["a.com"]

    confirmed = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"], confirm_engaged=True)

    assert [r["domain"] for r in confirmed["added"]] == ["a.com"] and confirmed["engaged_elsewhere"] == []
    assert _items(world)["a.com"].stage == "needs_review"                 # still a person's approval away from sending
    assert db.get_item(world.conn, "elsewhere").stage == stage


def test_a_failed_card_elsewhere_is_not_an_engagement(world):
    db.upsert_prospect(world.conn, _prospect("a.com"))
    db.create_item(world.conn, OutreachItem(item_id="elsewhere", campaign_id="camp-2", research_domain="a.com",
                                            stage="failed", subject="s", body="b"))
    report = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["a.com"])
    assert [r["domain"] for r in report["added"]] == ["a.com"] and report["engaged_elsewhere"] == []


# --- ineligible prospects never become cards -------------------------------------------------------------------

def test_ineligible_prospects_are_reported_with_a_reason_and_never_become_cards(world):
    db.upsert_prospect(world.conn, _prospect("ok.com"))
    db.upsert_prospect(world.conn, _prospect("tier-d.com", tier="D"))
    db.upsert_prospect(world.conn, _prospect("no-tier.com", tier=None))
    db.upsert_prospect(world.conn, _prospect("unselected.com", advanced=False))

    report = ingest.add_prospects_to_campaign(
        world.conn, world.cfg, "camp-1", domains=["ok.com", "tier-d.com", "no-tier.com", "unselected.com", "uncached.com"])

    assert sorted(_items(world)) == ["ok.com"]
    reasons = {r["domain"]: r["reason"] for r in report["not_eligible"]}
    assert reasons == {"tier-d.com": ingest.TIER_NOT_QUALIFIED, "no-tier.com": ingest.TIER_NOT_QUALIFIED,
                       "unselected.com": ingest.NOT_ADVANCED}
    assert all(r["message"] for r in report["not_eligible"])
    assert [r["domain"] for r in report["not_imported"]] == ["uncached.com"]
    assert "tier-d.com" not in world.drafted and "unselected.com" not in world.drafted


def test_the_plan_reads_only_and_says_what_each_company_would_do(world):
    db.upsert_prospect(world.conn, _prospect("new.com", score=90))
    db.upsert_prospect(world.conn, _prospect("here.com"))
    db.upsert_prospect(world.conn, _prospect("d.com", tier="D"))
    ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["here.com"])
    drafted = list(world.drafted)

    plan = ingest.plan_add_to_campaign(world.conn, world.cfg, "camp-1", all_cached=True)

    assert [p.research_domain for p in plan.addable] == ["new.com"]
    assert [r["domain"] for r in plan.already_in_campaign] == ["here.com"]
    assert [r["domain"] for r in plan.not_eligible] == ["d.com"]
    assert world.drafted == drafted and sorted(_items(world)) == ["here.com"]    # nothing drafted or written


# --- the API --------------------------------------------------------------------------------------------------

@pytest.fixture
def served(world, monkeypatch):
    monkeypatch.setattr(api.db, "connect", lambda: world.conn)
    monkeypatch.setattr(world.conn, "close", lambda: None, raising=False)
    monkeypatch.setattr(api, "load_config", lambda: world.cfg)
    return world


def test_the_add_route_reports_every_outcome(served):
    db.upsert_prospect(served.conn, _prospect("a.com"))
    db.upsert_prospect(served.conn, _prospect("d.com", tier="D"))

    report = api.add_prospects("camp-1", api.AddProspectsRequest(domains=["a.com", "d.com", "gone.com"]))

    assert [r["domain"] for r in report["added"]] == ["a.com"]
    assert [r["domain"] for r in report["not_eligible"]] == ["d.com"]
    assert [r["domain"] for r in report["not_imported"]] == ["gone.com"]
    view = api.addable_prospects("camp-1")
    assert {p["domain"]: p["status"] for p in view["prospects"]} == {"a.com": "already_in_campaign", "d.com": "not_eligible"}


def test_the_plan_route_lists_other_cards_and_flags_an_engaged_company(served):
    db.upsert_prospect(served.conn, _prospect("a.com"))
    db.upsert_prospect(served.conn, _prospect("b.com"))
    db.create_item(served.conn, OutreachItem(item_id="x1", campaign_id="camp-2", research_domain="a.com", stage="pending"))
    db.create_item(served.conn, OutreachItem(item_id="x2", campaign_id="camp-2", research_domain="b.com", stage="sent"))

    rows = {p["domain"]: p for p in api.addable_prospects("camp-1")["prospects"]}

    assert rows["a.com"]["status"] == rows["b.com"]["status"] == "addable"
    assert rows["a.com"]["engaged_elsewhere"] is False and rows["b.com"]["engaged_elsewhere"] is True
    assert rows["b.com"]["other_campaigns"][0]["campaign_name"] == "Other campaign"
    held = api.add_prospects("camp-1", api.AddProspectsRequest(domains=["a.com", "b.com"]))
    assert [r["domain"] for r in held["added"]] == ["a.com"] and [r["domain"] for r in held["engaged_elsewhere"]] == ["b.com"]
    done = api.add_prospects("camp-1", api.AddProspectsRequest(domains=["b.com"], confirm_engaged=True))
    assert [r["domain"] for r in done["added"]] == ["b.com"]


def test_the_add_route_refuses_unknown_campaigns_and_empty_requests(served):
    with pytest.raises(HTTPException) as unknown:
        api.add_prospects("nope", api.AddProspectsRequest(domains=["a.com"]))
    with pytest.raises(HTTPException) as empty:
        api.add_prospects("camp-1", api.AddProspectsRequest())
    with pytest.raises(HTTPException) as plan:
        api.addable_prospects("nope")
    assert (unknown.value.status_code, empty.value.status_code, plan.value.status_code) == (404, 400, 404)


def test_an_import_for_an_unknown_campaign_is_refused_before_anything_is_queued(served, monkeypatch):
    queued = []
    monkeypatch.setattr(api, "_new_job", lambda **kw: queued.append(kw))
    with pytest.raises(HTTPException) as err:
        api.start_import(api.ImportRequest(run_id="run-9", campaign_id="nope"))
    assert err.value.status_code == 404 and queued == []


# --- the import job with a campaign ---------------------------------------------------------------------

@pytest.fixture
def import_job(served, monkeypatch):
    rows, details = _ten()
    client = _Client(rows, details, selection=TOP5)
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: client)
    monkeypatch.setattr(api.jobs, "claim", lambda *a, **k: True)
    monkeypatch.setattr(api.Job, "publish", lambda self: None)
    served.cfg.raw["selection"] = {**served.cfg.raw.get("selection", {}), "min_score": None}

    def run(**request):
        job = api.Job(job_id="job-1", kind="import")
        api._run_import_job(job, api.ImportRequest(run_id="run-9", tiers=["A", "B"], **request))
        return job

    return SimpleNamespace(run=run, world=served)


def test_an_import_with_a_campaign_creates_a_card_for_every_imported_company(import_job):
    job = import_job.run(campaign_id="camp-1")

    assert job.status == "done" and job.result["imported"] == len(TOP5)
    campaign = job.result["campaign"]
    assert sorted(r["domain"] for r in campaign["added"]) == sorted(TOP5)
    items = _items(import_job.world)
    assert sorted(items) == sorted(TOP5) and {i.stage for i in items.values()} == {"needs_review"}
    assert job.result["blocked_outside_top_n"]                     # the companies outside the Top N stay out
    assert "campaign_error" not in job.result


def test_importing_again_into_the_same_campaign_adds_no_second_card(import_job):
    import_job.run(campaign_id="camp-1")
    first = {i.item_id for i in _items(import_job.world).values()}

    job = import_job.run(campaign_id="camp-1")

    assert job.result["campaign"]["added"] == []
    assert sorted(r["domain"] for r in job.result["campaign"]["already_in_campaign"]) == sorted(TOP5)
    assert {i.item_id for i in _items(import_job.world).values()} == first


def test_an_import_without_a_campaign_only_fills_the_cache(import_job):
    job = import_job.run()

    assert job.status == "done" and job.result["imported"] == len(TOP5) and "campaign" not in job.result
    assert db.list_items(import_job.world.conn) == []


def test_a_failure_adding_to_the_campaign_keeps_the_import_and_says_so(import_job, monkeypatch):
    monkeypatch.setattr(ingest, "add_prospects_to_campaign",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("drafting broke")))

    job = import_job.run(campaign_id="camp-1")

    assert job.status == "done" and "drafting broke" in job.result["campaign_error"]
    assert len(db.list_prospects(import_job.world.conn)) == len(TOP5)       # the import is kept
