"""A company a person added to a run's Top N (Research's manual refill) reaches Outreach like any selected
company: under the same run, once, and without a second item for anyone already in the campaign.

Research reports the original selection and its additions together (`GET /runs/{id}/advancement`); Outreach
reads only that list. Invented data, no network.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from outreach import db
from outreach.config import load_config
from test_tier_advancement import RANKED, TOP5, _Client, _ten  # noqa: F401  (fixtures of the same shape)

REFILL = "b4.com"        # the sixth-ranked company: first beyond the original five


@pytest.fixture
def world(conn, monkeypatch):
    from outreach import ingest

    rows, details = _ten()
    client = _Client(rows, details, selection=TOP5)
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: client)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: SimpleNamespace(
        subject="s", body="b", personalized_from="qualification"))
    cfg = load_config()
    cfg.raw["selection"] = {**cfg.raw.get("selection", {}), "min_score": None}
    return SimpleNamespace(client=client, cfg=cfg, conn=conn, ingest=ingest)


def _campaign(w, **kw):
    return w.ingest.create_campaign_from_prospects(
        w.conn, w.cfg, research_run_id="run-9", tiers=["A", "B"], **kw)[0]


def _domains(w, campaign) -> list[str]:
    return sorted(i.research_domain for i in db.list_items(w.conn, campaign_id=campaign.campaign_id))


def test_a_replacement_is_imported_under_the_same_run_and_marked_advanced(world):
    world.ingest.import_prospects(world.conn, world.cfg, "run-9", tiers=["A", "B"])
    assert REFILL not in {p.research_domain for p in db.list_prospects(world.conn)}

    world.client.selection = TOP5 + [REFILL]                       # Research now reports the addition too
    imported, _ = world.ingest.import_prospects(world.conn, world.cfg, "run-9", tiers=["A", "B"])

    added = db.get_prospect(world.conn, REFILL)
    assert REFILL in {p.research_domain for p in imported}
    assert added.research_run_id == "run-9" and "run-9" in added.research_run_ids
    assert added.advanced is True
    # the next-ranked company nobody added is still outside the selection
    assert db.get_prospect(world.conn, "b5.com") is None


def test_a_replacement_adds_one_item_to_the_existing_campaign_and_never_a_second(world):
    world.ingest.import_prospects(world.conn, world.cfg, "run-9", tiers=["A", "B"])
    campaign = _campaign(world)
    assert _domains(world, campaign) == sorted(TOP5)
    before = {i.item_id: i.stage for i in db.list_items(world.conn, campaign_id=campaign.campaign_id)}

    world.client.selection = TOP5 + [REFILL]
    world.ingest.import_prospects(world.conn, world.cfg, "run-9", tiers=["A", "B"])
    again = _campaign(world, campaign_id=campaign.campaign_id)

    assert again.campaign_id == campaign.campaign_id
    assert _domains(world, campaign) == sorted(TOP5 + [REFILL])
    items = db.list_items(world.conn, campaign_id=campaign.campaign_id)
    assert len(items) == len(TOP5) + 1
    for item in items:                                              # the original items are untouched
        if item.item_id in before:
            assert item.stage == before[item.item_id]

    # Adding again with nothing new creates nothing. Both re-creates are now
    # idempotent no-ops that return the SAME campaign unchanged rather than
    # raising -- targeting it by id, or by its same (run, name) -- so a retry or
    # a double-submit can never split the run across a second campaign or add a
    # duplicate item. The invariant that matters: no new item, exactly one REFILL.
    assert _campaign(world, campaign_id=campaign.campaign_id).campaign_id == campaign.campaign_id
    assert _campaign(world, name=campaign.name).campaign_id == campaign.campaign_id
    assert len(db.list_items(world.conn, campaign_id=campaign.campaign_id)) == len(TOP5) + 1
    assert sum(i.research_domain == REFILL for i in db.list_items(world.conn)) == 1
    assert len([c for c in db.list_campaigns(world.conn) if c.research_run_id == "run-9"]) == 1


def test_a_replacement_with_no_usable_email_is_imported_and_waits_in_manual_review(world):
    world.details_without = world.client._details[REFILL]
    world.client._details[REFILL] = {**world.details_without, "contacts": [], "outreach_ready": False}
    world.client.selection = TOP5 + [REFILL]

    imported, excluded = world.ingest.import_prospects(world.conn, world.cfg, "run-9", tiers=["A", "B"])

    assert REFILL in {p.research_domain for p in imported}            # a missing address leaves nobody out
    assert db.get_prospect(world.conn, REFILL).contact_email is None
    assert REFILL not in {e["domain"] for e in excluded}
    item = next(i for i in db.list_items(world.conn, campaign_id=_campaign(world).campaign_id)
                if i.research_domain == REFILL)
    assert item.stage == "needs_review" and item.to_email is None
