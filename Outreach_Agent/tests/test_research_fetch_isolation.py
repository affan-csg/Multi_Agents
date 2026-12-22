"""Research -> Outreach import must survive a single company's fetch failing.

The production incident (run disc-258e159f..., 2026-12-22): the Outreach import
job fetched each selected company's detail back from the Research Agent one at a
time, and ONE company's reverse call timed out -- which raised out of the loop
and failed the whole import of all 15 companies, so nothing was cached and no
campaign was created. These tests pin the fix:

  * a per-company fetch failure is isolated (retried, then recorded), never
    aborting the batch;
  * failed companies are surfaced (``fetch_failed``), never silently dropped;
  * the companies that DID fetch are still imported, and the campaign step runs
    for them;
  * re-running the import is safe and idempotent (no duplicate prospects/items).
"""

from __future__ import annotations

import pytest

from outreach import api as outreach_api
from outreach import db, ingest
from outreach import research_client as rc
from outreach.config import load_config
from outreach.research_client import ResearchClient, ResearchClientError


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _detail(domain: str, tier: str = "A", score: float = 80.0) -> dict:
    """A minimal Research /companies/{domain} response that ``advances``."""
    return {
        "company": {"domain": domain, "name": domain.split(".")[0].title()},
        "score": {"tier": tier, "score": score},
        "qualification": {"pain_summary": "needs recruiters"},
        "postings": [],
        "contacts": [{"email": f"lead@{domain}"}],
        # handoff.ready drives ``advances``; True = Research hands it over.
        "handoff": {"ready": True},
        "outreach_ready": True,
    }


def _client_with_details(cfg, *, selected, rows, detail_fn):
    """A real ResearchClient wired to a controllable detail fetcher.

    ``advancement`` and ``companies`` are stubbed to supply the selection and
    the scored rows; ``company_detail`` is replaced by ``detail_fn`` so each
    test decides how a given domain behaves (returns a detail, or raises).
    """
    client = ResearchClient(cfg)
    client.advancement = lambda run_id: {"recorded": True, "domains": list(selected)}  # type: ignore[assignment]
    client.companies = lambda run_id, **kw: list(rows)  # type: ignore[assignment]
    client.company_detail = detail_fn  # type: ignore[assignment]
    return client


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """Retries back off with time.sleep; tests must not actually wait."""
    monkeypatch.setattr(rc.time, "sleep", lambda *_a, **_k: None)


# --------------------------------------------------------------------------
# ResearchClient.qualified_prospects -- the per-company isolation itself
# --------------------------------------------------------------------------

def test_single_company_timeout_does_not_abort_the_batch():
    cfg = load_config()
    rows = [{"domain": "a.com", "tier": "A", "score": 90},
            {"domain": "slow.com", "tier": "A", "score": 85},
            {"domain": "b.com", "tier": "B", "score": 70}]

    def detail(run_id, domain):
        if domain == "slow.com":
            raise ResearchClientError("read timed out", retryable=True)
        return _detail(domain)

    client = _client_with_details(cfg, selected=["a.com", "slow.com", "b.com"], rows=rows, detail_fn=detail)
    prospects, excluded = client.qualified_prospects("run", tiers=["A", "B"])

    assert {p["company"]["domain"] for p in prospects} == {"a.com", "b.com"}
    assert excluded == []
    assert [f["domain"] for f in client.fetch_failed] == ["slow.com"]
    assert client.fetch_failed[0]["retryable"] is True
    assert "timed out" in client.fetch_failed[0]["error"]


def test_multiple_failures_are_each_recorded_and_the_rest_import():
    cfg = load_config()
    rows = [{"domain": d, "tier": "A", "score": 80} for d in ("a.com", "x.com", "b.com", "y.com", "c.com")]

    def detail(run_id, domain):
        if domain in ("x.com", "y.com"):
            raise ResearchClientError("boom", retryable=True)
        return _detail(domain)

    client = _client_with_details(cfg, selected=[r["domain"] for r in rows], rows=rows, detail_fn=detail)
    prospects, _ = client.qualified_prospects("run", tiers=["A"])

    assert {p["company"]["domain"] for p in prospects} == {"a.com", "b.com", "c.com"}
    assert sorted(f["domain"] for f in client.fetch_failed) == ["x.com", "y.com"]


def test_all_companies_failing_yields_no_prospects_but_no_exception():
    cfg = load_config()
    rows = [{"domain": d, "tier": "A", "score": 80} for d in ("a.com", "b.com")]

    def detail(run_id, domain):
        raise ResearchClientError("down", retryable=True)

    client = _client_with_details(cfg, selected=[r["domain"] for r in rows], rows=rows, detail_fn=detail)
    prospects, excluded = client.qualified_prospects("run", tiers=["A"])

    assert prospects == [] and excluded == []
    assert sorted(f["domain"] for f in client.fetch_failed) == ["a.com", "b.com"]


def test_partial_success_keeps_excluded_and_fetch_failed_separate():
    """A not-ready company (Research declines it) and a fetch failure are
    different outcomes and must land in different buckets."""
    cfg = load_config()
    rows = [{"domain": d, "tier": "A", "score": 80} for d in ("ok.com", "notready.com", "fail.com")]

    def detail(run_id, domain):
        if domain == "fail.com":
            raise ResearchClientError("timeout", retryable=True)
        d = _detail(domain)
        if domain == "notready.com":
            d["handoff"] = {"ready": False}
            d["outreach_ready"] = False
        return d

    client = _client_with_details(cfg, selected=[r["domain"] for r in rows], rows=rows, detail_fn=detail)
    prospects, excluded = client.qualified_prospects("run", tiers=["A"])

    assert {p["company"]["domain"] for p in prospects} == {"ok.com"}
    assert [e["domain"] for e in excluded] == ["notready.com"]
    assert [f["domain"] for f in client.fetch_failed] == ["fail.com"]


# --------------------------------------------------------------------------
# retry behaviour
# --------------------------------------------------------------------------

def test_a_transient_failure_is_retried_and_can_succeed():
    cfg = load_config()
    rows = [{"domain": "flaky.com", "tier": "A", "score": 80}]
    calls = {"n": 0}

    def detail(run_id, domain):
        calls["n"] += 1
        if calls["n"] < 2:
            raise ResearchClientError("temporary", retryable=True)
        return _detail(domain)

    client = _client_with_details(cfg, selected=["flaky.com"], rows=rows, detail_fn=detail)
    prospects, _ = client.qualified_prospects("run", tiers=["A"])

    assert {p["company"]["domain"] for p in prospects} == {"flaky.com"}
    assert client.fetch_failed == []
    assert calls["n"] == 2  # failed once, succeeded on the retry


def test_a_transient_failure_is_retried_the_bounded_number_of_times():
    cfg = load_config()
    rows = [{"domain": "dead.com", "tier": "A", "score": 80}]
    calls = {"n": 0}

    def detail(run_id, domain):
        calls["n"] += 1
        raise ResearchClientError("still down", retryable=True)

    client = _client_with_details(cfg, selected=["dead.com"], rows=rows, detail_fn=detail)
    prospects, _ = client.qualified_prospects("run", tiers=["A"])

    assert prospects == []
    assert [f["domain"] for f in client.fetch_failed] == ["dead.com"]
    assert calls["n"] == rc.RESEARCH_FETCH_ATTEMPTS  # exactly the cap, no more


def test_a_permanent_failure_is_not_retried():
    cfg = load_config()
    rows = [{"domain": "gone.com", "tier": "A", "score": 80}]
    calls = {"n": 0}

    def detail(run_id, domain):
        calls["n"] += 1
        raise ResearchClientError("GET ... -> 404", retryable=False, status=404)

    client = _client_with_details(cfg, selected=["gone.com"], rows=rows, detail_fn=detail)
    prospects, _ = client.qualified_prospects("run", tiers=["A"])

    assert prospects == []
    assert calls["n"] == 1  # a 404 is settled; no point asking again
    assert client.fetch_failed[0]["retryable"] is False
    assert client.fetch_failed[0]["status"] == 404


# --------------------------------------------------------------------------
# the import job end-to-end: a failure must not fail the job, and the
# campaign step must still run for the companies that fetched
# --------------------------------------------------------------------------

class _FakeResearchClient:
    """Stands in for ResearchClient at the ingest boundary. Imports the two
    healthy companies and reports the third as a fetch failure."""

    def __init__(self, _cfg):
        self.blocked_outside_top_n = []
        self.without_contact = []
        self.fetch_failed = [{
            "domain": "slow.com", "name": "Slow", "tier": "A",
            "error": "read timed out", "status": None, "retryable": True,
        }]

    def qualified_prospects(self, *_a, **_k):
        return [_detail("a.com"), _detail("b.com")], []

    def close(self):
        pass


def _run_import(conn, monkeypatch, *, campaign_id=None, recorded_domains=None):
    monkeypatch.setattr(ingest, "ResearchClient", _FakeResearchClient)
    monkeypatch.setattr(outreach_api.jobs, "claim", lambda *a, **k: True)
    monkeypatch.setattr(outreach_api.Job, "publish", lambda self: None)
    monkeypatch.setattr(outreach_api.db, "connect", lambda: conn)
    if recorded_domains is not None:
        monkeypatch.setattr(
            outreach_api.ingest, "add_prospects_to_campaign",
            lambda *a, **k: recorded_domains.append(k.get("domains")) or {"added": [], "campaign_id": a[2]},
        )
    job = outreach_api.Job(job_id="job-import", kind="import")
    outreach_api._run_import_job(job, outreach_api.ImportRequest(
        run_id="run", domains=["a.com", "b.com", "slow.com"], campaign_id=campaign_id))
    return job


def test_import_job_stays_done_and_surfaces_fetch_failed(conn, monkeypatch):
    job = _run_import(conn, monkeypatch)

    assert job.status == "done", job.error
    assert job.result["imported"] == 2
    assert sorted(job.result["domains"]) == ["a.com", "b.com"]
    assert [f["domain"] for f in job.result["fetch_failed"]] == ["slow.com"]
    # the two healthy companies are cached; the failed one is not
    assert db.get_prospect(conn, "a.com") is not None
    assert db.get_prospect(conn, "b.com") is not None
    assert db.get_prospect(conn, "slow.com") is None


def test_campaign_step_runs_for_only_the_successfully_imported_companies(conn, monkeypatch):
    seen_domains: list = []
    job = _run_import(conn, monkeypatch, campaign_id="camp-1", recorded_domains=seen_domains)

    assert job.status == "done", job.error
    # the campaign step got exactly the fetched companies, never the failed one
    assert seen_domains == [["a.com", "b.com"]]
    assert [f["domain"] for f in job.result["fetch_failed"]] == ["slow.com"]


def test_rerunning_the_import_is_idempotent_for_prospects(conn, monkeypatch):
    _run_import(conn, monkeypatch)
    _run_import(conn, monkeypatch)  # retry -- the failed company is still failing

    # One row per domain, not two: upsert is keyed by research_domain.
    all_domains = [p.research_domain for p in db.list_prospects(conn)]
    assert sorted(all_domains) == ["a.com", "b.com"]
    assert len(all_domains) == len(set(all_domains))
