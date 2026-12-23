"""The import job reconciles its campaign: every selected company is accounted for.

The production incident (run reported 2026-12-23): a research run selected 12
Tier A/B/C companies, but the automatic hand-off reached Outreach with only 5 of
them, and the hand-off still reported success. The earlier fix isolated a single
company's fetch failure (so the batch no longer aborts) but did nothing to notice
that companies were then *missing* from the campaign -- the import reported ``done``
with imported=5 and the hand-off trusted it.

These tests pin the reconciliation layer on the Outreach side:

  * an import with a ``campaign_id`` reports a ``reconciliation`` block comparing
    the run's selection against the cards actually in that campaign now;
  * a company that could not be fetched (surfaced as ``fetch_failed``) makes the
    campaign INCOMPLETE -- never a silent success;
  * re-running the import brings in only what is still missing (idempotent), and
    once every selected company is carded the reconciliation reads ``complete``.
"""

from __future__ import annotations

import pytest

from outreach import api as outreach_api
from outreach import db, ingest


def _detail(domain: str, tier: str = "A", score: float = 80.0) -> dict:
    return {
        "company": {"domain": domain, "name": domain.split(".")[0].title()},
        "score": {"tier": tier, "score": score},
        "qualification": {"pain_summary": "needs recruiters"},
        "postings": [],
        "contacts": [{"email": f"lead@{domain}"}],
        "handoff": {"ready": True, "advanced": True},
        "outreach_ready": True,
    }


class _FakeResearchClient:
    """Imports the domains in ``importable`` and reports the rest as fetch failures.
    Set on the class per test via ``configure``."""

    importable: list[str] = []
    failures: list[dict] = []

    def __init__(self, _cfg):
        self.blocked_outside_top_n = []
        self.without_contact = []
        self.fetch_failed = list(type(self).failures)

    def qualified_prospects(self, run_id, *, tiers=None, min_score=None, require_contact_email=True,
                            limit=None, domains=None):
        wanted = [d for d in (domains or []) if d in type(self).importable]
        return [_detail(d) for d in wanted], []

    def close(self):
        pass


@pytest.fixture
def _wire(monkeypatch, conn):
    """Wire the import job to the fake Research client and the given conn."""
    monkeypatch.setattr(ingest, "ResearchClient", _FakeResearchClient)
    monkeypatch.setattr(outreach_api.jobs, "claim", lambda *a, **k: True)
    monkeypatch.setattr(outreach_api.Job, "publish", lambda self: None)
    monkeypatch.setattr(outreach_api.db, "connect", lambda: conn)

    def run_import(*, run_id, domains, campaign_id=None, importable=None, failures=None):
        _FakeResearchClient.importable = list(importable if importable is not None else domains)
        _FakeResearchClient.failures = list(failures or [])
        job = outreach_api.Job(job_id=f"job-{run_id}", kind="import")
        outreach_api._run_import_job(job, outreach_api.ImportRequest(
            run_id=run_id, domains=domains, campaign_id=campaign_id))
        return job

    return run_import


def _campaign(conn, campaign_id="camp-recon"):
    from outreach.models import Campaign
    db.create_campaign(conn, Campaign(campaign_id=campaign_id, name="Recon", research_run_id="run", channel="email"))
    return campaign_id


# --------------------------------------------------------------------------
# _reconcile_campaign itself
# --------------------------------------------------------------------------

def test_reconcile_reports_complete_when_every_selected_company_is_carded(conn):
    cid = _campaign(conn)
    from outreach.models import OutreachItem
    import uuid
    for d in ("a.com", "b.com"):
        db.create_item(conn, OutreachItem(item_id=str(uuid.uuid4()), campaign_id=cid, research_domain=d,
                                          stage="needs_review", channel="email"))
    recon = outreach_api._reconcile_campaign(conn, cid, selected=["a.com", "b.com"])
    assert recon["complete"] is True
    assert sorted(recon["carded"]) == ["a.com", "b.com"]
    assert recon["missing"] == []


def test_reconcile_reports_missing_when_a_selected_company_has_no_card(conn):
    cid = _campaign(conn)
    from outreach.models import OutreachItem
    import uuid
    db.create_item(conn, OutreachItem(item_id=str(uuid.uuid4()), campaign_id=cid, research_domain="a.com",
                                      stage="needs_review", channel="email"))
    recon = outreach_api._reconcile_campaign(conn, cid, selected=["a.com", "b.com", "c.com"])
    assert recon["complete"] is False
    assert recon["carded"] == ["a.com"]
    assert sorted(recon["missing"]) == ["b.com", "c.com"]


def test_reconcile_counts_a_fetch_failure_as_not_complete_but_not_missing(conn):
    """A fetch-failed company is tracked apart from ``missing`` (it was tried and
    could not be read), but it still makes the campaign incomplete."""
    cid = _campaign(conn)
    from outreach.models import OutreachItem
    import uuid
    db.create_item(conn, OutreachItem(item_id=str(uuid.uuid4()), campaign_id=cid, research_domain="a.com",
                                      stage="needs_review", channel="email"))
    recon = outreach_api._reconcile_campaign(conn, cid, selected=["a.com", "b.com"], fetch_failed=["b.com"])
    assert recon["complete"] is False
    assert recon["carded"] == ["a.com"]
    assert recon["missing"] == []            # b.com is a fetch failure, tracked separately
    assert recon["fetch_failed"] == ["b.com"]


def test_reconcile_with_no_selection_is_trivially_complete(conn):
    cid = _campaign(conn)
    recon = outreach_api._reconcile_campaign(conn, cid, selected=None)
    assert recon["complete"] is True and recon["missing"] == []


# --------------------------------------------------------------------------
# the import job surfaces reconciliation
# --------------------------------------------------------------------------

def test_import_with_campaign_reports_incomplete_when_a_company_is_fetch_failed(_wire, conn):
    cid = _campaign(conn)
    job = _wire(
        run_id="run", domains=["a.com", "b.com", "c.com"], campaign_id=cid,
        importable=["a.com", "b.com"],
        failures=[{"domain": "c.com", "name": "C", "tier": "A", "error": "timed out",
                   "status": None, "retryable": True}],
    )
    assert job.status == "done", job.error
    recon = job.result["reconciliation"]
    assert recon["complete"] is False
    assert sorted(recon["carded"]) == ["a.com", "b.com"]
    assert recon["fetch_failed"] == ["c.com"]
    # the two importable companies really are carded; the failed one is not
    carded = {i.research_domain for i in db.list_items(conn, campaign_id=cid)}
    assert "a.com" in carded and "b.com" in carded and "c.com" not in carded


def test_import_with_campaign_reports_complete_when_all_card(_wire, conn):
    cid = _campaign(conn)
    job = _wire(run_id="run", domains=["a.com", "b.com"], campaign_id=cid)
    assert job.status == "done", job.error
    assert job.result["reconciliation"]["complete"] is True
    assert sorted(job.result["reconciliation"]["carded"]) == ["a.com", "b.com"]


def test_re_running_the_import_brings_in_only_what_was_missing(_wire, conn):
    """First pass cards 2 of 3 (one fetch failure); a second pass, with the fetch now
    working, brings the third in and the campaign reconciles complete -- idempotently
    (no duplicate cards for the two already there)."""
    cid = _campaign(conn)
    _wire(run_id="run", domains=["a.com", "b.com", "c.com"], campaign_id=cid,
          importable=["a.com", "b.com"],
          failures=[{"domain": "c.com", "name": "C", "tier": "A", "error": "x", "status": None, "retryable": True}])
    # second pass: everything fetches now
    job = _wire(run_id="run", domains=["a.com", "b.com", "c.com"], campaign_id=cid, importable=["a.com", "b.com", "c.com"])

    assert job.result["reconciliation"]["complete"] is True
    items = db.list_items(conn, campaign_id=cid)
    domains = [i.research_domain for i in items]
    assert sorted(domains) == ["a.com", "b.com", "c.com"]
    assert len(domains) == len(set(domains))      # idempotent: no duplicate cards


def test_import_without_campaign_has_no_reconciliation(_wire, conn):
    """A cache-only import (no campaign_id) never claims to reconcile a campaign."""
    job = _wire(run_id="run", domains=["a.com", "b.com"])
    assert job.status == "done", job.error
    assert "reconciliation" not in job.result


def test_recovery_into_an_existing_manual_campaign_adds_only_what_is_missing(_wire, conn, monkeypatch):
    """The live-incident shape, end to end on the Outreach side: a manual "New campaign"
    already holds some of a run's cards, and recovery (an import targeting that campaign,
    the id chosen by ``run_campaign``) brings in ONLY the missing companies -- no second
    campaign, no duplicate card for the ones already there, and the campaign reconciles
    complete. The existing cards are left exactly as they were."""
    from outreach.models import Campaign, OutreachItem
    import uuid
    # A manual "New campaign" the run is already using, under a name-based id different
    # from any deterministic hand-off id, already holding 2 of the run's 3 companies.
    db.create_campaign(conn, Campaign(campaign_id="manual-live", name="GA (Dec 23)",
                                      research_run_id="run", channel="email"))
    existing_ids = {}
    for d in ("a.com", "b.com"):
        iid = str(uuid.uuid4())
        existing_ids[d] = iid
        db.create_item(conn, OutreachItem(item_id=iid, campaign_id="manual-live", research_domain=d,
                                          stage="needs_review", channel="email", to_email=f"lead@{d}"))
    # Also an empty deterministic twin for the same run -- recovery must NOT choose it.
    db.create_campaign(conn, Campaign(campaign_id="det-empty", name="run hand-off",
                                      research_run_id="run", channel="email"))

    # The run resolves to the in-use manual campaign, never the empty twin.
    monkeypatch.setattr(outreach_api.db, "connect", lambda: conn)
    assert outreach_api.run_campaign("run")["campaign_id"] == "manual-live"

    # Recovery: import the full selection INTO that campaign.
    job = _wire(run_id="run", domains=["a.com", "b.com", "c.com"], campaign_id="manual-live")
    assert job.status == "done", job.error
    assert job.result["reconciliation"]["complete"] is True

    # Only the missing company was carded; the two existing cards are untouched (same item ids),
    # and no second campaign was created.
    items = db.list_items(conn, campaign_id="manual-live")
    by_domain = {i.research_domain: i for i in items}
    assert sorted(by_domain) == ["a.com", "b.com", "c.com"]
    assert by_domain["a.com"].item_id == existing_ids["a.com"]      # unchanged
    assert by_domain["b.com"].item_id == existing_ids["b.com"]      # unchanged
    assert len(db.list_items(conn, campaign_id="det-empty")) == 0   # empty twin never touched
    assert len(db.campaigns_for_run(conn, "run")) == 2              # no third campaign minted
