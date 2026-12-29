"""The hand-off waits for a working job, resumes after giving up, and names the campaign for its run."""

from __future__ import annotations

import httpx
import pytest

from csg import discover
from csg.outreach_client import OutreachClient, OutreachClientError


def _client(handler) -> OutreachClient:
    client = OutreachClient("http://fake-outreach:8001")
    client._client = httpx.Client(base_url=client.base, transport=httpx.MockTransport(handler))
    return client


def test_a_job_that_keeps_progressing_outlasts_the_quiet_limit(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("csg.outreach_client.time.monotonic", lambda: clock["now"])
    monkeypatch.setattr("csg.outreach_client.time.sleep", lambda _s: clock.__setitem__("now", clock["now"] + 200))
    seen = {"n": 0}

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"job_id": "j"})
        seen["n"] += 1
        if seen["n"] == 3:
            return httpx.Response(503, text="busy")          # one failed status read does not lose the job
        if seen["n"] < 8:
            return httpx.Response(200, json={"status": "running", "done": seen["n"], "total": 8})
        return httpx.Response(200, json={"status": "done", "result": {"imported": 8}})

    assert _client(handler).import_prospects("run", tiers=["A"], timeout=300) == {"imported": 8}
    assert clock["now"] > 300


def test_a_job_with_no_progress_is_given_up_on(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("csg.outreach_client.time.monotonic", lambda: clock["now"])
    monkeypatch.setattr("csg.outreach_client.time.sleep", lambda _s: clock.__setitem__("now", clock["now"] + 200))

    def handler(request):
        return httpx.Response(200, json={"job_id": "j"} if request.method == "POST" else {"status": "running"})

    with pytest.raises(OutreachClientError, match="without progress"):
        _client(handler).import_prospects("run", tiers=["A"], timeout=300)


def test_a_wait_that_gave_up_is_asked_again():
    class Client:
        calls = 0

        def create_campaign(self, **_):
            return {}

        def import_prospects(self, run_id, *, campaign_id=None, **_):
            Client.calls += 1
            if Client.calls == 1:
                raise OutreachClientError("did not finish", retryable=True)
            return {"imported": 1, "reconciliation": {"selected": ["a.com"], "carded": ["a.com"], "missing": [],
                                                      "complete": True}}

    result = discover.run_handoff_import(Client(), run_id="r", selected=["a.com"], tiers=["A"], campaign_name="n")
    assert result["status"] == "complete" and Client.calls == 2


class _Conn:
    def __init__(self, **tables):
        self.tables = tables

    def select(self, table, **_):
        return self.tables.get(table, [])


def test_the_campaign_is_named_for_the_runs_region_and_start_date():
    conn = _Conn(runs=[{"started_at": "2026-12-28T15:05:42+00:00"}],
                 agent_jobs=[{"request_payload": {"region": "GA"}}])
    stats = discover.DiscoveryStats(run_id="disc-172d589f", selected_tier_counts={"B": 4, "C": 5},
                                    auto_qualify_tiers="ABC")
    discover.describe_run(conn, stats.run_id, stats)
    assert discover._campaign_name(stats.run_id, stats, 9) == "GA — 4 Tier B + 5 Tier C (Dec 28, 2026)"


def test_a_run_with_no_job_takes_its_companies_region(monkeypatch):
    monkeypatch.setattr(discover.db, "get_scores", lambda *_: [{"region": "TX"}, {"region": "TX"}, {"region": "GA"}])
    stats = discover.DiscoveryStats(run_id="r")
    discover.describe_run(_Conn(), "r", stats)
    assert stats.region == "TX"
