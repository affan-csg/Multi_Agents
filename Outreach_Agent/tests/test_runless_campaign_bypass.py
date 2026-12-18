"""A normal campaign takes only prospects Research advanced from a run's recorded
Top-N selection -- with or without a research run id. A cached Tier A/B prospect
with a contact email but no `advanced` stamp (imported before the selection
existed, or never selected) is not a way around the cap, through the library,
the API or the CLI. The synthetic test campaign is a separate workflow and stays
as it was. Invented data; nothing is sent."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from typer.testing import CliRunner

from outreach import api, cli, db, ingest
from outreach.config import load_config
from outreach.models import ImportedProspect
from outreach.personalize import DraftedMessage

PERSONAL = DraftedMessage(subject="Hi", body="body", personalized_from="pain_summary")
STAMPED = {"handoff": {"ready": True, "reasons": [], "advanced": True, "review_required": False, "advisories": []}}


def _cache(conn, domain, tier="A", *, stamped, contact=True, run="run-old", score=80):
    db.upsert_prospect(conn, ImportedProspect(
        research_domain=domain, research_run_id=run, tier=tier, score=score,
        contact_email=f"pat@{domain}" if contact else None, pain_summary="hiring urgently",
        raw_prospect={**(STAMPED if stamped else {}),
                      **({"contacts": [{"email": f"pat@{domain}", "verification": "valid"}]} if contact else {})}))


@pytest.fixture(autouse=True)
def _wiring(conn, monkeypatch):
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: PERSONAL)
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(conn, "close", lambda: None, raising=False)
    return conn


def _items(conn):
    return {i.research_domain: i for i in db.list_items(conn)}


# --- the library ----------------------------------------------------------------

@pytest.mark.parametrize("tier", ["A", "B"])
def test_an_unstamped_cached_prospect_cannot_enter_a_runless_campaign(conn, tier):
    _cache(conn, "old.example", tier, stamped=False)
    with pytest.raises(ValueError, match="no eligible cached prospects"):
        ingest.create_campaign_from_prospects(conn, load_config(), tiers=["A", "B"])
    assert db.list_items(conn) == [] and db.list_campaigns(conn) == []


def test_only_the_stamped_prospects_enter_a_runless_campaign_and_wait_for_approval(conn):
    _cache(conn, "selected.example", "A", stamped=True, score=70)
    _cache(conn, "old-high.example", "A", stamped=False, score=99)       # outranks it, still not admitted
    _cache(conn, "old-b.example", "B", stamped=False, score=90)
    campaign, _ = ingest.create_campaign_from_prospects(conn, load_config(), tiers=["A", "B"])
    items = _items(conn)
    assert set(items) == {"selected.example"}
    assert items["selected.example"].stage == "needs_review" and items["selected.example"].to_email == "pat@selected.example"


def test_unstamped_prospects_are_not_admitted_by_naming_them_in_domains(conn):
    _cache(conn, "old.example", "A", stamped=False)
    with pytest.raises(ValueError):
        ingest.create_campaign_from_prospects(conn, load_config(), tiers=["A"], domains=["old.example"])
    assert db.list_items(conn) == []


def test_a_contactless_unstamped_prospect_is_not_prepared_but_a_contactless_stamped_one_is(conn):
    _cache(conn, "selected.example", "A", stamped=True)
    _cache(conn, "selected-nocontact.example", "A", stamped=True, contact=False)
    _cache(conn, "old-nocontact.example", "A", stamped=False, contact=False)
    _, excluded = ingest.create_campaign_from_prospects(conn, load_config(), tiers=["A"])
    items = _items(conn)
    assert set(items) == {"selected.example", "selected-nocontact.example"}      # the stamp decides, not the contact
    assert items["selected-nocontact.example"].stage == "needs_review" and items["selected-nocontact.example"].to_email is None
    assert excluded == []


def test_the_stamp_is_not_inferred_from_tier_or_score(conn):
    _cache(conn, "top.example", "A", stamped=False, score=100)
    assert db.get_prospect(conn, "top.example").advanced is False
    with pytest.raises(ValueError):
        ingest.create_campaign_from_prospects(conn, load_config(), tiers=["A"], limit=5)


# --- the API --------------------------------------------------------------------

def test_the_api_refuses_a_runless_campaign_over_unstamped_cached_prospects(conn):
    _cache(conn, "old.example", "A", stamped=False)
    _cache(conn, "old-b.example", "B", stamped=False)
    with pytest.raises(HTTPException) as err:
        api.create_campaign(api.CampaignCreateRequest(tiers=["A", "B"]))
    assert err.value.status_code == 400 and "no eligible cached prospects" in str(err.value.detail)
    assert db.list_items(conn) == [] and db.list_campaigns(conn) == []


def test_the_api_prepares_only_the_stamped_prospects_without_a_run_id(conn):
    _cache(conn, "selected.example", "A", stamped=True, score=60)
    _cache(conn, "old.example", "A", stamped=False, score=99)
    got = api.create_campaign(api.CampaignCreateRequest(tiers=["A", "B"]))
    assert got["item_count"] == 1 and set(_items(conn)) == {"selected.example"}


def test_a_run_associated_campaign_still_works_for_its_stamped_prospects(conn):
    _cache(conn, "selected.example", "A", stamped=True, run="run-78")
    got = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-78", tiers=["A", "B"]))
    assert got["item_count"] == 1 and got["campaign"]["research_run_id"] == "run-78"


# --- the CLI --------------------------------------------------------------------

def test_the_cli_refuses_a_runless_campaign_over_unstamped_cached_prospects(conn):
    _cache(conn, "old.example", "A", stamped=False)
    result = CliRunner().invoke(cli.app, ["campaign", "create", "--tiers", "A,B"])
    assert result.exit_code != 0 and isinstance(result.exception, ValueError)
    assert "no eligible cached prospects" in str(result.exception)
    assert db.list_items(conn) == []


def test_the_cli_prepares_only_the_stamped_prospects_without_a_run_id(conn):
    _cache(conn, "selected.example", "A", stamped=True)
    _cache(conn, "old.example", "A", stamped=False, score=99)
    result = CliRunner().invoke(cli.app, ["campaign", "create", "--tiers", "A,B"])
    assert result.exit_code == 0, result.output
    assert set(_items(conn)) == {"selected.example"}


# --- the separate synthetic test campaign -----------------------------------------

def test_the_synthetic_test_campaign_is_unaffected(conn):
    campaign = ingest.create_test_campaign(conn, load_config())
    items = db.list_items(conn, campaign_id=campaign.campaign_id)
    assert len(items) == 2 and {i.stage for i in items} <= {"pending", "needs_review"}
    assert not any(i.research_domain in {"selected.example"} for i in items)
