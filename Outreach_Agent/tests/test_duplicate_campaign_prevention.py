"""Creating a campaign for a run must be idempotent by (run, name).

The incident: a run's prospects ended up split across TWO campaigns with the
exact same name (11 + 4), because each campaign-create with no explicit
campaign_id minted a fresh uuid -- so a retry or a double-submit made a second
identical campaign. These tests pin the guard: a second create for the same run
and name REUSES the first campaign (and only adds cards for prospects that do
not have one yet), while two DIFFERENT names for one run stay separate.
"""

from __future__ import annotations

from outreach import db, ingest
from outreach.config import load_config
from outreach.models import ImportedProspect


def _seed(conn, domain, tier="A", score=80, run="run1"):
    db.upsert_prospect(conn, ImportedProspect(
        research_domain=domain, research_run_id=run, tier=tier, score=score,
        contact_email=f"contact@{domain}",
        raw_prospect={"handoff": {"ready": True, "advanced": True},
                      "contacts": [{"email": f"contact@{domain}", "verification": "valid"}]},
    ))


def test_same_run_and_name_reuses_the_campaign(conn):
    cfg = load_config()
    _seed(conn, "a.com"); _seed(conn, "b.com"); _seed(conn, "c.com")

    c1, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"])
    # A second create with the SAME run + name (e.g. a double-submit) must not
    # make a second campaign.
    c2, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"])

    assert c1.campaign_id == c2.campaign_id
    assert len([c for c in db.list_campaigns(conn) if c.research_run_id == "run1"]) == 1
    # All three prospects are carded exactly once -- no splitting, no duplicates.
    items = db.list_items(conn, campaign_id=c1.campaign_id)
    assert sorted(i.research_domain for i in items) == ["a.com", "b.com", "c.com"]


def test_different_names_for_one_run_stay_separate(conn):
    cfg = load_config()
    _seed(conn, "a.com"); _seed(conn, "b.com")

    c1, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="Tier A", research_run_id="run1", tiers=["A"], domains=["a.com"])
    c2, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="Tier A + B", research_run_id="run1", tiers=["A"], domains=["b.com"])

    assert c1.campaign_id != c2.campaign_id
    assert len([c for c in db.list_campaigns(conn) if c.research_run_id == "run1"]) == 2


def test_same_name_different_runs_stay_separate(conn):
    cfg = load_config()
    _seed(conn, "a.com", run="run1")
    _seed(conn, "b.com", run="run2")

    c1, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"])
    c2, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run2", tiers=["A"])

    assert c1.campaign_id != c2.campaign_id


def test_explicit_campaign_id_is_unaffected_by_the_name_guard(conn):
    """When a caller passes a campaign_id, that is the target -- the (run,name)
    guard must not interfere (the handoff and Tier-C paths rely on this)."""
    cfg = load_config()
    _seed(conn, "a.com")

    c1, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1",
        campaign_id="fixed-id-123", tiers=["A"])
    assert c1.campaign_id == "fixed-id-123"


def test_concurrent_creates_converge_on_one_campaign_even_if_the_find_guard_misses(conn, monkeypatch):
    """The real race: two simultaneous creates can BOTH pass the (run, name)
    lookup before either has inserted (classic TOCTOU). Simulate that by forcing
    the lookup to always miss, then create twice. The deterministic (run, name)
    campaign_id + upsert-on-primary-key must still yield exactly ONE campaign row
    (and no duplicate items), with no DB-level unique constraint on (run, name)."""
    cfg = load_config()
    _seed(conn, "a.com"); _seed(conn, "b.com")

    # Defeat the sequential reuse guard to model the concurrent window.
    monkeypatch.setattr(db, "find_campaign_by_run_and_name", lambda *a, **k: None)

    c1, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"])
    c2, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"])

    assert c1.campaign_id == c2.campaign_id                       # same deterministic id
    run_campaigns = [c for c in db.list_campaigns(conn) if c.research_run_id == "run1"]
    assert len(run_campaigns) == 1                                # one row, not two
    items = db.list_items(conn, campaign_id=c1.campaign_id)
    domains = [i.research_domain for i in items]
    assert sorted(domains) == ["a.com", "b.com"] and len(domains) == len(set(domains))


def test_a_campaign_with_no_run_still_gets_a_unique_id(conn):
    """A no-run campaign is never deduped (nothing to key on): two such creates
    stay separate, exactly as before the guard."""
    cfg = load_config()
    # Seed advanced prospects with no run so list_prospects(run_id=None) sees them.
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="x.com", research_run_id=None, tier="A", score=80, contact_email="c@x.com",
        raw_prospect={"handoff": {"ready": True, "advanced": True},
                      "contacts": [{"email": "c@x.com", "verification": "valid"}]}))
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="y.com", research_run_id=None, tier="A", score=70, contact_email="c@y.com",
        raw_prospect={"handoff": {"ready": True, "advanced": True},
                      "contacts": [{"email": "c@y.com", "verification": "valid"}]}))

    c1, _ = ingest.create_campaign_from_prospects(conn, cfg, name="Same", tiers=["A"], domains=["x.com"])
    c2, _ = ingest.create_campaign_from_prospects(conn, cfg, name="Same", tiers=["A"], domains=["y.com"])
    assert c1.campaign_id != c2.campaign_id


def test_second_create_adds_only_new_prospects_and_never_duplicates_items(conn):
    cfg = load_config()
    _seed(conn, "a.com"); _seed(conn, "b.com")

    c1, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"], domains=["a.com"])
    first = {i.item_id for i in db.list_items(conn, campaign_id=c1.campaign_id)}

    # A later create for the same run+name, now covering b.com too: reuses the
    # campaign, keeps a.com's existing card untouched, adds b.com once.
    _seed(conn, "b.com")  # already seeded; harmless re-cache
    c2, _ = ingest.create_campaign_from_prospects(
        conn, cfg, name="GA — (Dec 22, 2026)", research_run_id="run1", tiers=["A"], domains=["a.com", "b.com"])

    assert c2.campaign_id == c1.campaign_id
    items = db.list_items(conn, campaign_id=c1.campaign_id)
    domains = [i.research_domain for i in items]
    assert sorted(domains) == ["a.com", "b.com"]
    assert len(domains) == len(set(domains))        # no duplicate items
    # a.com's original item is the same row (same item_id), not recreated.
    assert first <= {i.item_id for i in items}
