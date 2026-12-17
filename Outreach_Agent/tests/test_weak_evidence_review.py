"""Tier A/B advance whatever the evidence, but a draft is sendable (`pending`)
only with a recipient AND research Research stands behind. Weak or insufficient
research holds the draft in `needs_review` even when a contact exists, and a
person alone moves it on. Invented data; nothing is sent."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from outreach import api, db, ingest, pipeline
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem
from outreach.personalize import DraftedMessage

PERSONAL = DraftedMessage(subject="Hi", body="body", personalized_from="pain_summary")
GENERIC = DraftedMessage(subject="Hi", body="body", personalized_from="template_only")


def _handoff(review_required: bool) -> dict:
    return {"handoff": {"ready": True, "reasons": [], "advanced": True, "review_required": review_required,
                        "advisories": [{"code": "research_evidence_weak", "detail": "weak"}] if review_required else []}}


def _seed(conn, domain, tier="A", *, contact=True, weak=False, qualified=True, score=80, handoff=True):
    db.upsert_prospect(conn, ImportedProspect(
        research_domain=domain, research_run_id="run-78", tier=tier, score=score,
        contact_email=f"pat@{domain}" if contact else None,
        pain_summary="hiring urgently" if qualified else None,
        raw_prospect={**(_handoff(weak) if handoff else {}),
                      **({"contacts": [{"email": f"pat@{domain}", "verification": "valid"}]} if contact else {})}))


@pytest.fixture(autouse=True)
def _no_send_rate_limit_sleep(monkeypatch):
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)


@pytest.fixture
def drafts(monkeypatch):
    """Every draft is personalized unless a test changes `drafts.result`."""
    state = type("S", (), {"result": PERSONAL})()
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: state.result)
    return state


def _stages(conn, run="run-78", **kw):
    campaign, excluded = ingest.create_campaign_from_prospects(
        conn, load_config(), research_run_id=run, tiers=kw.pop("tiers", ["A", "B"]), **kw)
    return campaign, excluded, {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}


# --- campaign preparation ----------------------------------------------------------

@pytest.mark.parametrize("tier", ["A", "B"])
def test_strong_evidence_and_a_contact_enter_the_pending_workflow(conn, drafts, tier):
    _seed(conn, "strong.example", tier)
    _, _, items = _stages(conn)
    assert items["strong.example"].stage == "pending"
    assert items["strong.example"].to_email == "pat@strong.example"


@pytest.mark.parametrize("tier", ["A", "B"])
def test_weak_evidence_with_a_contact_is_held_in_needs_review(conn, drafts, tier):
    _seed(conn, "weak.example", tier, weak=True)
    _, excluded, items = _stages(conn)
    assert items["weak.example"].stage == "needs_review"          # prepared, not blocked
    assert items["weak.example"].to_email == "pat@weak.example"   # the recipient is kept for the reviewer
    assert items["weak.example"].personalized_from == "pain_summary"
    assert excluded == []


@pytest.mark.parametrize("tier", ["A", "B"])
def test_weak_evidence_never_becomes_pending_however_good_the_draft(conn, drafts, tier):
    drafts.result = PERSONAL
    for i in range(4):
        _seed(conn, f"weak{i}.example", tier, weak=True, qualified=bool(i % 2), score=90 - i)
    _, _, items = _stages(conn, limit=10)
    assert len(items) == 4 and {i.stage for i in items.values()} == {"needs_review"}


@pytest.mark.parametrize("tier", ["A", "B"])
def test_a_tier_ab_company_without_a_contact_is_kept_but_gets_no_item(conn, drafts, tier):
    _seed(conn, "nocontact.example", tier, contact=False)
    _seed(conn, "other.example", tier)
    _, excluded, items = _stages(conn)
    assert set(items) == {"other.example"}
    assert [e["domain"] for e in excluded] == ["nocontact.example"]
    assert db.get_prospect(conn, "nocontact.example").tier == tier   # research stays cached


def test_weak_evidence_and_no_contact_is_not_prepared(conn, drafts):
    _seed(conn, "both.example", "A", contact=False, weak=True, qualified=False)
    with pytest.raises(ValueError, match="no contactable cached prospects"):
        _stages(conn)
    assert db.list_items(conn) == []


def test_missing_qualification_alone_keeps_the_existing_rule(conn, drafts):
    """No qualification is not weak evidence: a personalized draft is pending, a generic one is held."""
    _seed(conn, "unqual.example", "A", qualified=False)
    _, _, items = _stages(conn)
    assert items["unqual.example"].stage == "pending"

    drafts.result = GENERIC
    _seed(conn, "generic.example", "B", qualified=False)
    _, _, items = _stages(conn)
    assert items["generic.example"].stage == "needs_review"


def test_a_prospect_cached_without_the_selection_marker_cannot_enter_a_run_associated_campaign(conn, drafts):
    """Nothing is inferred from tier: a cached prospect Research did not mark as advanced from the
    run's recorded selection (an import from before the selection existed) is not prepared."""
    _seed(conn, "old.example", "A", handoff=False)
    with pytest.raises(ValueError, match="no contactable cached prospects"):
        _stages(conn)
    # ... and a campaign that is not tied to a research run is no way around it
    with pytest.raises(ValueError, match="no contactable cached prospects"):
        _stages(conn, run=None)
    assert db.list_items(conn) == []


@pytest.mark.parametrize("tier", ["C", "D"])
def test_lower_tiers_keep_their_rule(conn, drafts, tier):
    """C/D are never advanced (Research selects only Tier A/B), so they never reach any normal
    campaign, with a run or without; a contact email does not admit them."""
    _seed(conn, "low-contact.example", tier, handoff=False)
    _seed(conn, "low-nocontact.example", tier, contact=False, handoff=False)
    with pytest.raises(ValueError):
        _stages(conn, tiers=["C", "D"])
    with pytest.raises(ValueError):
        _stages(conn, run=None, tiers=["C", "D"])
    assert db.list_items(conn) == []


def test_the_review_flag_survives_the_cache_round_trip(conn):
    _seed(conn, "weak.example", "A", weak=True)
    assert db.get_prospect(conn, "weak.example").needs_evidence_review is True
    _seed(conn, "strong.example", "A")
    assert db.get_prospect(conn, "strong.example").needs_evidence_review is False


# --- redraft cannot promote a held item ---------------------------------------------

def _item(conn, domain, stage="needs_review"):
    if not db.get_campaign(conn, "camp1"):
        db.create_campaign(conn, Campaign(campaign_id="camp1", name="t", research_run_id="run-78"))
    item = OutreachItem(item_id=f"item-{domain}", campaign_id="camp1", research_domain=domain, stage=stage,
                        to_email=f"pat@{domain}", subject="s", body="b", personalized_from="template_only")
    db.create_item(conn, item)
    return item.item_id


@pytest.fixture
def api_conn(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: PERSONAL)
    return conn


def test_redraft_promotes_a_strong_item_but_not_a_weak_one(api_conn):
    _seed(api_conn, "strong.example", "A")
    _seed(api_conn, "weak.example", "A", weak=True)
    strong, weak = _item(api_conn, "strong.example"), _item(api_conn, "weak.example")

    assert api.redraft_item(strong)["stage"] == "pending"
    assert api.redraft_item(weak)["stage"] == "needs_review"
    assert db.get_item(api_conn, weak).stage == "needs_review"


def test_bulk_redraft_promotes_a_strong_item_but_not_a_weak_one(api_conn):
    _seed(api_conn, "strong.example", "A")
    _seed(api_conn, "weak.example", "A", weak=True)
    strong, weak = _item(api_conn, "strong.example"), _item(api_conn, "weak.example")

    result = api.redraft_generic_items("camp1")

    assert result["upgraded"] == 2                     # both drafts improved
    assert db.get_item(api_conn, strong).stage == "pending"
    assert db.get_item(api_conn, weak).stage == "needs_review"


# --- a person decides; nothing sends on its own ---------------------------------------

def test_contactless_items_cannot_be_approved_or_sent(api_conn, monkeypatch):
    """An item without an address can only be one created before the rule; it stays unsendable."""
    _seed(api_conn, "nocontact.example", "A", contact=False)
    campaign = Campaign(campaign_id="legacy", research_run_id="run-78", name="n")
    db.create_campaign(api_conn, campaign)
    item = OutreachItem(item_id="i-legacy", campaign_id="legacy", research_domain="nocontact.example",
                        stage="needs_review", subject="Hi", body="body", personalized_from="pain_summary")
    db.create_item(api_conn, item)
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(a))

    with pytest.raises(HTTPException) as err:
        api.approve_item(item.item_id)
    assert err.value.status_code == 400
    # even forced into pending, the send run refuses it: no recipient
    db.set_stage(api_conn, item.item_id, "pending", actor="test")
    stats = pipeline.send_campaign(api_conn, load_config(), campaign.campaign_id)
    assert sent == [] and stats.skipped == 1
    assert db.get_item(api_conn, item.item_id).stage == "failed"


def test_a_weak_evidence_item_is_sent_only_after_a_person_approves_it(api_conn, drafts, monkeypatch):
    _seed(api_conn, "weak.example", "A", weak=True)
    _seed(api_conn, "strong.example", "A", score=70)
    campaign, _, items = _stages(api_conn)
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]))
    assert sent == []                                         # preparing the campaign emailed nobody

    pipeline.send_campaign(api_conn, load_config(), campaign.campaign_id)   # a person starts a send
    assert sent == ["pat@strong.example"]                     # the held item was not touched
    assert db.get_item(api_conn, items["weak.example"].item_id).stage == "needs_review"

    assert api.approve_item(items["weak.example"].item_id) == {"status": "ok"}   # explicit human approval
    assert sent == ["pat@strong.example"]                     # approving does not send either
    pipeline.send_campaign(api_conn, load_config(), campaign.campaign_id)
    assert sent == ["pat@strong.example", "pat@weak.example"]


def test_nothing_sends_automatically_after_preparation(conn, drafts, monkeypatch):
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(a))
    _seed(conn, "strong.example", "A")
    _seed(conn, "weak.example", "B", weak=True)
    _seed(conn, "nocontact.example", "B", contact=False)
    _, _, items = _stages(conn)
    assert sent == []
    assert {d: i.stage for d, i in items.items()} == {
        "strong.example": "pending", "weak.example": "needs_review"}
