from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import threading
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from csg import api, jobs
from csg.db import utcnow


class FakeConn:
    def __init__(self, row):
        self.row = row
        self.updated = threading.Event()

    def select(self, table, **params):
        if params.get("job_id") == f"eq.{self.row['job_id']}":
            return [self.row]
        return []

    def update_returning(self, table, data, **filters):
        if filters.get("job_id") != f"eq.{self.row['job_id']}":
            return []
        if self.row.get("status") == "pending" and filters.get("status") == "eq.pending":
            self.row.update(data)
            return [self.row]
        if filters.get("worker_id") and filters.get("status") == "eq.running":
            if filters["worker_id"] != f"eq.{self.row.get('worker_id')}":
                return []
            lease_filter = filters.get("lease_until", "")
            if not lease_filter.startswith("gt."):
                return []
            if datetime.fromisoformat(self.row["lease_until"]) <= datetime.fromisoformat(lease_filter[3:]):
                return []
            self.row.update(data)
            self.updated.set()
            return [self.row]
        if filters.get("worker_id") and not filters.get("status"):
            if filters["worker_id"] != f"eq.{self.row.get('worker_id')}":
                return []
            self.row.update(data)
            self.updated.set()
            return [self.row]
        if self.row.get("status") != "running" or filters.get("status") != "eq.running":
            return []
        lease_filter = filters.get("lease_until", "")
        if not lease_filter.startswith("lt."):
            return []
        if datetime.fromisoformat(self.row["lease_until"]) >= datetime.fromisoformat(lease_filter[3:]):
            return []
        self.row.update(data)
        self.row["status"] = "running"
        return [self.row]

    def update(self, table, data, **filters):
        if filters.get("job_id") != f"eq.{self.row['job_id']}":
            return
        if filters.get("worker_id") and filters["worker_id"] != f"eq.{self.row.get('worker_id')}":
            return
        self.row.update(data)
        self.updated.set()

    def close(self):
        pass


def test_claim_reclaims_expired_running_job():
    now = utcnow()
    row = {
        "job_id": "job-1",
        "status": "running",
        "worker_id": "worker-a",
        "lease_until": (now - timedelta(minutes=5)).isoformat(),
        "started_at": (now - timedelta(minutes=10)).isoformat(),
        "updated_at": now.isoformat(),
    }

    conn = FakeConn(row)

    assert jobs.claim(conn, "job-1", "worker-b") is True
    assert row["worker_id"] == "worker-b"
    assert row["status"] == "running"
    assert row["lease_until"] != (now - timedelta(minutes=5)).isoformat()


def test_claim_does_not_reclaim_unexpired_running_job():
    now = utcnow()
    row = {
        "job_id": "job-2",
        "status": "running",
        "worker_id": "worker-a",
        "lease_until": (now + timedelta(minutes=5)).isoformat(),
    }

    assert jobs.claim(FakeConn(row), "job-2", "worker-b") is False
    assert row["worker_id"] == "worker-a"


@pytest.mark.parametrize("status", ["pending", "running"])
def test_cancel_transitions_active_job_to_terminal_and_clears_lease(status):
    now = utcnow()
    row = {
        "job_id": "job-cancel", "status": status, "worker_id": "worker-a",
        "lease_until": (now + timedelta(minutes=5)).isoformat(),
    }

    class CancelConn:
        def update_returning(self, table, data, **filters):
            if filters.get("job_id") != "eq.job-cancel" or filters.get("status") != "in.(pending,running)":
                return []
            if row["status"] not in ("pending", "running"):
                return []
            row.update(data)
            return [row]

    assert jobs.cancel(CancelConn(), "job-cancel")
    assert row["status"] == "cancelled"
    assert row["worker_id"] == "worker-a"
    assert row["lease_until"] is None
    assert row["finished_at"]
    assert jobs.claim(FakeConn(row), "job-cancel", "worker-b") is False


def test_cancel_does_not_overwrite_a_terminal_job():
    row = {"job_id": "job-done", "status": "done"}

    class CancelConn:
        def update_returning(self, table, data, **filters):
            return []

    assert not jobs.cancel(CancelConn(), "job-done")
    assert row["status"] == "done"


def test_cancelled_job_is_no_longer_owned_by_worker():
    row = {
        "job_id": "job-cancelled", "status": "cancelled", "worker_id": "worker-a",
        "lease_until": None,
    }

    assert not jobs.owns(FakeConn(row), "job-cancelled", "worker-a")


@pytest.mark.parametrize("offset_hours", [0, 5])
def test_owns_normalizes_timezone_aware_supabase_lease(offset_hours):
    lease_until = (utcnow() + timedelta(minutes=5)).replace(tzinfo=timezone.utc)
    lease_until = lease_until.astimezone(timezone(timedelta(hours=offset_hours))).isoformat()
    row = {
        "job_id": "job-aware-lease", "status": "running", "worker_id": "worker-a",
        "lease_until": lease_until,
    }

    assert jobs.owns(FakeConn(row), "job-aware-lease", "worker-a")


def test_owns_rejects_expired_timezone_aware_lease():
    lease_until = (utcnow() - timedelta(seconds=30)).replace(tzinfo=timezone.utc).isoformat()
    row = {
        "job_id": "job-expired-aware-lease", "status": "running", "worker_id": "worker-a",
        "lease_until": lease_until,
    }

    assert not jobs.owns(FakeConn(row), "job-expired-aware-lease", "worker-a")


def test_cancel_endpoint_returns_authoritative_cancelled_snapshot(monkeypatch):
    row = {
        "job_id": "job-cancel-api", "kind": "discover", "run_id": "run-1",
        "status": "running", "done": 2, "total": 10, "current_domain": "pipeline: example.com",
        "result": None, "error": None,
    }

    class CancelConn:
        def close(self):
            pass

    monkeypatch.setattr(api.db, "connect", lambda: CancelConn())
    monkeypatch.setattr(api.jobs, "get", lambda _conn, _job_id: row)

    def cancel(_conn, _job_id):
        row.update(status="cancelled", error="Cancelled by user.")
        return True

    monkeypatch.setattr(api.jobs, "cancel", cancel)

    assert api.cancel_job("job-cancel-api") == {
        "job_id": "job-cancel-api", "kind": "discover", "run_id": "run-1",
        "status": "cancelled", "done": 2, "total": 10,
        "current_domain": "pipeline: example.com", "result": None,
        "error": "Cancelled by user.", "updated_at": None,
    }


def test_concurrent_recovery_claims_allow_only_one_worker():
    now = utcnow()
    row = {
        "job_id": "job-claim-race", "status": "pending", "worker_id": None,
        "lease_until": None, "updated_at": now.isoformat(),
    }
    conn = FakeConn(row)
    barrier = threading.Barrier(2)

    def claim(worker_id):
        barrier.wait()
        return jobs.claim(conn, "job-claim-race", worker_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ["worker-a", "worker-b"]))

    assert sorted(results) == [False, True]
    assert row["worker_id"] in ("worker-a", "worker-b")
    assert datetime.fromisoformat(row["lease_until"]) > utcnow()


def test_concurrent_job_creation_with_same_idempotency_key_returns_one_job():
    class IdempotencyConn:
        def __init__(self):
            self.rows = []
            self.lock = threading.Lock()
            self.inserts_ready = threading.Barrier(2)

        def select(self, table, **filters):
            key = filters.get("idempotency_key", "")
            return [dict(row) for row in self.rows if f"eq.{row.get('idempotency_key')}" == key]

        def insert_if_absent(self, table, rows, on_conflict):
            self.inserts_ready.wait()
            with self.lock:
                candidate = rows[0]
                if any(row.get(on_conflict) == candidate.get(on_conflict) for row in self.rows):
                    return []
                self.rows.append(dict(candidate))
                return [self.rows[-1]]

    conn = IdempotencyConn()

    def create_job():
        return jobs.create(
            conn, kind="discover", payload={"limit": 1}, idempotency_key="same-request",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: create_job(), range(2)))

    assert results[0]["job_id"] == results[1]["job_id"]
    assert sorted(result["_created"] for result in results) == [False, True]
    assert len(conn.rows) == 1


def test_job_status_uses_persisted_state_instead_of_local_snapshot(monkeypatch):
    row = {
        "job_id": "job-authoritative", "kind": "discover", "run_id": "run-1",
        "status": "done", "done": 3, "total": 3, "current_domain": None,
        "result": {"scored": 3}, "error": None,
        "updated_at": "2026-11-25T17:56:44+00:00",
    }

    class StatusConn:
        def close(self):
            pass

    monkeypatch.setattr(api.db, "connect", lambda: StatusConn())
    monkeypatch.setattr(api.jobs, "get", lambda _conn, _job_id: row)
    local_job = api.Job(job_id="job-authoritative", kind="discover", status="running", done=1, total=3)
    monkeypatch.setattr(api, "_JOBS", {"job-authoritative": local_job})

    assert api.job_status("job-authoritative") == {
        "job_id": "job-authoritative", "kind": "discover", "run_id": "run-1",
        "status": "done", "done": 3, "total": 3, "current_domain": None,
        "result": {"scored": 3}, "error": None,
        "updated_at": "2026-11-25T17:56:44+00:00",
    }


def test_open_websocket_resyncs_terminal_state_after_local_worker_is_stale(monkeypatch):
    row = {
        "job_id": "job-ws", "kind": "discover", "run_id": "run-1",
        "status": "running", "done": 1, "total": 2, "current_domain": "a.example",
        "result": None, "error": None,
    }

    class StatusConn:
        def close(self):
            pass

    class FakeWebSocket:
        def __init__(self):
            self.messages = []

        async def accept(self):
            pass

        async def send_text(self, message):
            self.messages.append(message)
            if len(self.messages) == 1:
                row.update(status="done", done=2, current_domain=None, result={"scored": 2})

    monkeypatch.setattr(api.db, "connect", lambda: StatusConn())
    monkeypatch.setattr(api.jobs, "get", lambda _conn, _job_id: row)
    monkeypatch.setattr(api, "_JOBS", {
        "job-ws": api.Job(job_id="job-ws", kind="discover", status="running", done=1, total=2),
    })
    websocket = FakeWebSocket()

    asyncio.run(api.job_progress_ws(websocket, "job-ws"))

    assert [json.loads(message)["status"] for message in websocket.messages] == ["running", "done"]


def test_running_job_update_renews_only_the_owning_workers_lease():
    now = utcnow()
    row = {
        "job_id": "job-lease", "status": "running", "worker_id": "worker-a",
        "lease_until": (now + timedelta(seconds=1)).isoformat(),
    }
    conn = FakeConn(row)

    jobs.update(conn, "job-lease", worker_id="worker-b", status="running")
    assert row["lease_until"] == (now + timedelta(seconds=1)).isoformat()

    jobs.update(conn, "job-lease", worker_id="worker-a", status="running")
    assert datetime.fromisoformat(row["lease_until"]) >= now + timedelta(seconds=jobs.LEASE_SECONDS)


def test_expired_worker_cannot_mark_job_done():
    now = utcnow()
    row = {
        "job_id": "job-expired-completion", "status": "running",
        "worker_id": "worker-old", "lease_until": (now - timedelta(seconds=1)).isoformat(),
    }

    assert jobs.update(FakeConn(row), "job-expired-completion", "worker-old", status="done") is False
    assert row["status"] == "running"


def test_owned_retryable_job_is_requeued_with_a_persisted_delay():
    now = utcnow()
    row = {
        "job_id": "job-handoff-retry", "status": "running",
        "worker_id": "worker-a", "lease_until": (now + timedelta(minutes=5)).isoformat(),
    }

    assert jobs.requeue(FakeConn(row), "job-handoff-retry", "worker-a", delay_seconds=30)
    assert row["status"] == "pending"
    assert row["worker_id"] is None
    assert row["lease_until"] is None
    assert datetime.fromisoformat(row["updated_at"]) > now + timedelta(seconds=20)


def test_discovery_heartbeat_thread_renews_the_persisted_job(monkeypatch):
    now = utcnow()
    row = {
        "job_id": "job-heartbeat", "status": "running", "worker_id": "worker-a",
        "lease_until": (now + timedelta(seconds=1)).isoformat(),
    }
    conn = FakeConn(row)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    job = api.Job(job_id="job-heartbeat", kind="discover", status="running", worker_id="worker-a")
    heartbeat = api._start_job_heartbeat(job, "worker-a")

    try:
        assert conn.updated.wait(1)
        assert datetime.fromisoformat(row["lease_until"]) >= now + timedelta(seconds=jobs.LEASE_SECONDS)
    finally:
        api._stop_job_heartbeat(heartbeat)
    assert not heartbeat[1].is_alive()


def test_reclaimed_worker_cannot_publish_over_current_owner(monkeypatch):
    now = utcnow()
    row = {
        "job_id": "job-owner", "status": "running", "worker_id": "worker-a",
        "lease_until": (now + timedelta(seconds=1)).isoformat(),
        "done": 0, "total": 2,
    }
    conn = FakeConn(row)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    job = api.Job(
        job_id="job-owner", kind="discover", status="running", done=0, total=2,
        worker_id="worker-a",
    )

    assert job.publish("worker-a", done=1, current_domain="enrich: first.example")
    row["lease_until"] = (utcnow() - timedelta(seconds=1)).isoformat()
    assert jobs.claim(conn, "job-owner", "worker-b")
    job.set_worker_id("worker-b")

    assert not job.publish("worker-a", done=99, current_domain="stale update")
    assert job.done == 1
    assert row["done"] == 1
    assert job.publish("worker-b", done=2, current_domain="pipeline: second.example")
    assert row["done"] == 2


@pytest.mark.parametrize("outcome", ["done", "failed", "cancelled"])
def test_discovery_heartbeat_stops_when_worker_exits(monkeypatch, outcome):
    row = {
        "job_id": f"job-{outcome}", "status": "pending", "worker_id": None,
        "lease_until": None, "done": 0, "total": 0,
    }
    conn = FakeConn(row)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    monkeypatch.setattr(api.jobs, "worker_id", lambda: "worker-test")
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_INTERVAL_SECONDS", 3600)
    heartbeats = []
    start_heartbeat = api._start_job_heartbeat

    def capture_heartbeat(job, worker_id):
        heartbeat = start_heartbeat(job, worker_id)
        heartbeats.append(heartbeat)
        return heartbeat

    monkeypatch.setattr(api, "_start_job_heartbeat", capture_heartbeat)
    monkeypatch.setattr(api, "load_config", lambda: object())
    job = api.Job(job_id=row["job_id"], kind="discover")
    request = api.DiscoverRequest(limit=2)

    if outcome == "failed":
        monkeypatch.setattr(api, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("config failed")))
    elif outcome == "cancelled":
        async def cancelled_run(*_args, **_kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(api.discover_mod, "run_discovery", cancelled_run)
    else:
        async def successful_run(*_args, **_kwargs):
            return SimpleNamespace(run_id="run-1", as_dict=lambda: {"ok": True})

        monkeypatch.setattr(api.discover_mod, "run_discovery", successful_run)

    if outcome == "cancelled":
        api._run_discover_job(job, request)
    else:
        api._run_discover_job(job, request)

    assert len(heartbeats) == 1
    assert not heartbeats[0][1].is_alive()
    if outcome == "done":
        assert row["status"] == "done"
    elif outcome == "failed":
        assert row["status"] == "error"
        assert row["error"] == "RuntimeError: config failed"
    else:
        assert row["status"] == "error"
        assert row["error"] == "Research job was cancelled and can be retried."


def test_worker_dispatches_persisted_discovery(monkeypatch):
    from csg import worker

    job_row = {
        "job_id": "job-3", "kind": "discover", "status": "running", "total": 4,
        "request_payload": {"region": "US", "limit": 4}, "run_id": None,
        "lease_until": (utcnow() - timedelta(minutes=5)).isoformat(),
    }
    dispatched = []
    monkeypatch.setattr(worker.research_api, "_run_discover_job", lambda *args: dispatched.append(args))

    worker._dispatch(job_row)

    assert len(dispatched) == 1
    job, request = dispatched[0]
    assert job.job_id == "job-3"
    assert job.total == 4
    assert request.region == "US"
    assert request.limit == 4


def test_a_retryable_outreach_failure_does_not_turn_finished_research_into_a_failed_job(monkeypatch):
    """The 2026-12-14 job ended `error` ("OutreachClientError: ... /outreach/campaigns: The read operation
    timed out") although research, scoring, qualification and contacts had all finished. The hand-off is
    optional: the job is done, and the result says exactly how far the hand-off got."""
    from csg import discover
    from csg.config import load_config
    from csg.outreach_client import OutreachClientError
    import csg.outreach_client as outreach_client_mod

    class TimingOutClient:
        def __init__(self, base_url):
            pass

        def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
            # The campaign is created first; the drafting import below is what times out.
            return {"campaign": {"campaign_id": campaign_id}, "excluded_no_contact": []}

        def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
            raise OutreachClientError("Outreach Agent API unreachable: The read operation timed out", retryable=True)

        def close(self):
            pass

    row = {"job_id": "job-handoff", "status": "pending", "worker_id": None, "lease_until": None,
           "done": 0, "total": 0}
    conn = FakeConn(row)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    monkeypatch.setattr(api.jobs, "worker_id", lambda: "worker-test")
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_INTERVAL_SECONDS", 3600)
    monkeypatch.setattr(api, "load_config", load_config)
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", TimingOutClient)

    async def finished_research_then_handoff(cfg, *_args, **kwargs):
        stats = discover.DiscoveryStats(region="GA", run_id="run-1")
        stats.advanced_domains = ["a.com", "b.com"]
        await discover._handoff_to_outreach(
            cfg, "run-1", stats, kwargs.get("on_progress"),
            checkpoint_load=kwargs.get("checkpoint_load"), checkpoint_save=kwargs.get("checkpoint_save"),
            ensure_owned=kwargs.get("ensure_owned"),
        )
        return stats

    monkeypatch.setattr(api.discover_mod, "run_discovery", finished_research_then_handoff)
    saved = []
    monkeypatch.setattr(api.jobs, "save_checkpoint", lambda *a, **k: saved.append((a[3], k.get("status"))) or True)
    monkeypatch.setattr(api.jobs, "get_checkpoint", lambda *_a, **_k: None)

    job = api.Job(job_id="job-handoff", kind="discover")
    api._run_discover_job(job, api.DiscoverRequest(limit=2))

    assert row["status"] == "done", row.get("error")
    assert not row.get("error")
    outreach = json.loads(row["result"]) if isinstance(row.get("result"), str) else row["result"]
    outreach = outreach["outreach"]
    # The campaign was created; the drafting import timed out -- a retryable failure, so the job is still
    # "done" (research succeeded) and the hand-off is reported incomplete, never a silent success.
    assert outreach["stage"] == "import" and outreach["status"] == "incomplete"
    assert outreach["retryable"] is True
    assert saved == [("outreach_handoff", "started")]      # a resumed job may try the hand-off again
