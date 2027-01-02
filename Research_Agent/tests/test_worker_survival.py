"""A paused, stopped or killed worker never leaves a run stuck (2027-01-02: one run was restarted seven times).

Offline. Each test is one way a worker went, or can go, away in the middle of a run.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from csg import api, db, discover, job_lease, jobs, pipeline, usage_tracker, worker
from csg.config import load_config
from csg.db import utcnow
from csg.models import Company
from jobweb import Conn
from test_jobs_recovery import FakeConn


def _running(**more):
    return {"job_id": "job-1", "status": "running", "worker_id": "w-1", "done": 0, "total": 2,
            "lease_until": (utcnow() + timedelta(minutes=4)).isoformat(), **more}


def _job():
    return api.Job(job_id="job-1", kind="discover", status="running", worker_id="w-1")


# --- the heartbeat --------------------------------------------------------------------------------

class Flaky(FakeConn):
    """A database that cannot be reached for the first `failures` writes."""
    def __init__(self, row, failures):
        super().__init__(row)
        self.failures = failures

    def update_returning(self, *args, **kwargs):
        if self.failures:
            self.failures -= 1
            raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
        return super().update_returning(*args, **kwargs)


def _beat(monkeypatch, conn):
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_RETRY_SECONDS", 0.01)
    job = _job()
    return job, api._start_job_heartbeat(job, "w-1")


def test_a_heartbeat_that_fails_is_tried_again_and_the_job_is_kept(monkeypatch):
    conn = Flaky(_running(), failures=3)
    job, heartbeat = _beat(monkeypatch, conn)
    try:
        assert conn.updated.wait(2)
        assert not job.ownership_lost.is_set() and heartbeat[1].is_alive()
    finally:
        api._stop_job_heartbeat(heartbeat)


def test_a_heartbeat_stops_when_the_job_is_another_workers(monkeypatch):
    job, heartbeat = _beat(monkeypatch, Flaky(_running(worker_id="w-2"), failures=1))
    heartbeat[1].join(2)
    assert not heartbeat[1].is_alive() and job.ownership_lost.is_set()


def test_a_heartbeat_gives_up_once_the_lease_must_have_run_out(monkeypatch):
    monkeypatch.setattr(jobs, "LEASE_SECONDS", 0.05)
    job, heartbeat = _beat(monkeypatch, Flaky(_running(), failures=10_000))
    heartbeat[1].join(2)
    assert not heartbeat[1].is_alive() and job.ownership_lost.is_set()


def test_several_heartbeats_fit_in_a_lease():
    assert jobs.LEASE_SECONDS <= 300
    assert api._JOB_HEARTBEAT_INTERVAL_SECONDS * 4 <= jobs.LEASE_SECONDS


# --- being told to stop ---------------------------------------------------------------------------

def test_a_job_handed_back_can_be_taken_at_once_and_is_resumed_not_restarted(monkeypatch):
    row = _running()
    conn = FakeConn(row)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    job = _job()
    assert api.hand_back(job)
    assert row["status"] == "running"           # "pending" would make a forced qualification start over
    assert job.ownership_lost.is_set()
    assert not job.publish("w-1", done=1)       # a late heartbeat cannot take the lease back
    time.sleep(0.01)
    assert jobs.claim(conn, "job-1", "w-2")


def test_a_job_that_is_already_another_workers_is_not_touched(monkeypatch):
    row = _running(worker_id="w-2")
    lease = row["lease_until"]
    monkeypatch.setattr(api.db, "connect", lambda: FakeConn(row))
    assert not api.hand_back(_job())
    assert row["lease_until"] == lease


def test_a_worker_told_to_stop_hands_its_job_back_before_it_is_killed(monkeypatch):
    started, handed = threading.Event(), threading.Event()
    row = {"job_id": "job-1", "kind": "discover", "status": "pending", "request_payload": {"limit": 1}}

    def runs(job, _request):
        started.set()
        assert handed.wait(3)                   # it goes on until it is told that the job is no longer its own

    monkeypatch.setattr(worker, "_STOP", threading.Event())
    monkeypatch.setattr(worker, "SHUTDOWN_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(worker, "_recoverable_rows", lambda: [dict(row)])
    monkeypatch.setattr(worker.research_api, "_run_discover_job", runs)
    monkeypatch.setattr(worker.research_api, "hand_back", lambda job: handed.set() if job.job_id == "job-1" else None)

    async def stop():
        context = worker._lifespan(worker.app)
        await context.__aenter__()
        assert await asyncio.to_thread(started.wait, 2)
        await asyncio.wait_for(context.__aexit__(None, None, None), 3)

    asyncio.run(stop())
    assert handed.is_set() and worker._ACTIVE_JOB is None


# --- nothing is bought for a job that may be another worker's -------------------------------------

@pytest.fixture
def recorded(monkeypatch):
    rows = []
    monkeypatch.setattr(usage_tracker, "_record_async", lambda usage, _ms: rows.append(usage.provider))
    return rows


@pytest.mark.parametrize("provider", ["gemini", "exa", "serper", "hunter"])
@pytest.mark.parametrize("lost", ["lease_ran_out", "taken_or_handed_back"])
def test_no_provider_is_asked_once_the_lease_is_over(monkeypatch, recorded, provider, lost):
    monkeypatch.setattr(api.db, "connect", lambda: FakeConn(_running()))
    job = _job()
    heartbeat = api._start_job_heartbeat(job, "w-1")
    try:
        with usage_tracker.track(provider, "call"):
            pass
        if lost == "lease_ran_out":         # the process stood still for longer than its lease
            job.renewed_at -= jobs.LEASE_SECONDS
        else:
            job.ownership_lost.set()
        with pytest.raises(asyncio.CancelledError):
            with usage_tracker.track(provider, "call"):
                pytest.fail("sent")
    finally:
        api._stop_job_heartbeat(heartbeat)
    assert recorded == [provider]           # what was not sent is not counted either
    with usage_tracker.track(provider, "call"):     # the next job, or none: nothing is left behind
        pass


def test_a_request_whose_wait_outlasted_the_lease_is_not_sent(monkeypatch):
    from csg import gemini_queue
    sent, over = [], [False]

    def admitted():
        over[0] = True                      # the lease ends while the request is waiting for its turn
        return {"wait_seconds": 0, "current_rpm": 1}

    async def request():
        sent.append(1)

    async def main():
        job_lease.watch(lambda: over[0])
        await gemini_queue.generate_content_async(request, call_kind="enrich_firmographics")
    monkeypatch.setattr(gemini_queue, "_reserve", admitted)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main())
    assert sent == []


def test_every_renewal_counts_from_before_it_was_asked_for(monkeypatch):
    monkeypatch.setattr(api.db, "connect", lambda: FakeConn(_running()))
    job = _job()
    assert not job.lease_over()             # a job nobody claimed here has no lease to lose
    job.renewed_at = time.time() - 250
    before = time.time()
    assert job.publish("w-1", done=1) and before - 1 <= job.renewed_at <= time.time() and not job.lease_over()
    monkeypatch.setattr(jobs, "update", lambda *_a, **_k: False)
    kept = job.renewed_at
    assert not job.publish("w-1", done=2) and job.renewed_at == kept and job.lease_over()


# --- a reading that was paid for is kept at once --------------------------------------------------

def _company(**outcomes):
    return Company(domain="a.com", name="A", research_outcomes={"industry": {"status": "accepted"}, **outcomes})


def test_a_finished_reading_goes_into_the_research_checkpoint_and_nothing_else_does():
    store = {"enrich:a.com": {"status": "done", "payload": {
        "company": _company(_v2={"leadership_check": {"status": "pending"}}, leadership={"n": 1}, _missing={"x": 1})
        .model_dump(mode="json"), "reason": None, "request_version": "v"}}}

    def save(key, status, payload):
        store[key] = {"status": status, "payload": payload}
        return True
    # Job discovery has written on the company since; then the reading adds a leader and settles one record.
    company = _company(_v2={"leadership_check": {"status": "pending"}}, leadership={"n": 1}, _missing={"x": 1},
                       _ats_detection={"found": "now"})
    company.ats_provider = "greenhouse"
    before = company.model_dump(mode="json")
    company.research_outcomes.update(_v2={"leadership_check": {"status": "done"}}, leadership={"n": 2})
    company.research_outcomes.pop("_missing")
    company.research_evidence = [{"field": "leadership", "claim": "Dana Fox"}]
    pipeline._keep_reading(Conn(), company, before, store.get, save)

    kept = store["enrich:a.com"]
    assert kept["status"] == "done" and kept["payload"]["request_version"] == "v"
    restored = discover._restore_checkpoint_company(kept, _company())
    assert restored.research_outcomes["_v2"]["leadership_check"]["status"] == "done"
    assert restored.research_outcomes["leadership"] == {"n": 2} and "_missing" not in restored.research_outcomes
    assert restored.research_evidence == company.research_evidence
    assert restored.ats_provider is None and "_ats_detection" not in restored.research_outcomes


def test_a_reading_is_not_kept_by_a_worker_that_lost_the_job():
    store = {"enrich:a.com": {"status": "done", "payload": {"company": _company().model_dump(mode="json")}}}
    with pytest.raises(asyncio.CancelledError):
        pipeline._keep_reading(Conn(), _company(), {}, store.get, lambda *_a: False)


@pytest.mark.parametrize("load", [None, lambda _key: None])
def test_without_a_research_checkpoint_the_reading_is_kept_on_the_stored_company(load):
    conn = Conn()
    company = _company(leadership={"n": 2})
    pipeline._keep_reading(conn, company, _company().model_dump(mode="json"), load, lambda *_a: pytest.fail("saved"))
    assert conn.tables["companies"][0]["research_outcomes"]["leadership"] == {"n": 2}


# --- a company that keeps killing the worker ------------------------------------------------------

class Killed(BaseException):
    """The process is gone: nothing below it runs."""


def _score(monkeypatch, store, domains, deadly=(), together=None):
    """One worker's attempt. Returns the companies it finished and its stats (None when it was killed)."""
    finished, now = [], set()

    async def process(_fetcher, _conn, _cfg, company, *_args, **_kwargs):
        now.add(company.domain)
        if together is not None:
            together.append(set(now))
        await asyncio.sleep(0.01)
        if company.domain in deadly:
            raise Killed
        finished.append(company.domain)
        now.discard(company.domain)

    def save(key, status, payload):
        store[key] = {"status": status, "payload": payload}
        return True

    monkeypatch.setattr(pipeline, "_process_one", process)
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    try:
        stats = asyncio.run(pipeline.run(
            cfg, [Company(domain=d, name=d) for d in domains], Conn(), "disc-survive-0001",
            checkpoint_load=store.get, checkpoint_save=save))
    except Killed:
        stats = None
    return finished, stats


def test_a_company_that_always_kills_the_worker_ends_as_failed_and_the_others_are_scored(monkeypatch):
    store, left, scored, runs = {}, [f"c{n}.com" for n in range(12)], set(), 0
    while True:
        runs += 1
        assert runs <= pipeline.GIVE_UP_AFTER + 1, "the run never ends"
        finished, stats = _score(monkeypatch, store, left, deadly={"c3.com"})
        scored |= set(finished)
        left = [d for d in left if d not in scored]
        if stats is not None:
            break
    assert scored == {f"c{n}.com" for n in range(12)} - {"c3.com"}
    assert stats.failed == 1
    assert [(o["domain"], o["outcome"]) for o in stats.company_outcomes] == [("c3.com", "failed")]
    assert "the worker stopped 4 times" in stats.company_outcomes[0]["error"]


def test_companies_met_twice_by_a_dying_worker_are_read_one_at_a_time_and_last(monkeypatch):
    store = {pipeline.ATTEMPTS_KEY: {"status": "started", "payload": {"unfinished": {"a.com": 2, "b.com": 3}}}}
    together: list = []
    finished, stats = _score(monkeypatch, store, ["a.com", "b.com", "c.com", "d.com"], together=together)
    assert finished[-2:] == ["a.com", "b.com"] and set(finished[:2]) == {"c.com", "d.com"}
    assert {"a.com", "b.com"} not in together and {"a.com"} in together and {"b.com"} in together
    assert stats.failed == 0
    assert store[pipeline.ATTEMPTS_KEY] == {"status": "done", "payload": {"unfinished": {}}}


def test_without_a_job_nothing_is_remembered(monkeypatch):
    attempts = pipeline._Attempts(None, None)
    attempts.start("a.com")
    attempts.close()
    assert attempts.of("a.com") == 1


def test_a_note_that_cannot_be_saved_fails_neither_a_company_nor_the_run(monkeypatch):
    def refuses(*_args):
        raise httpx.ConnectError("database away")
    attempts = pipeline._Attempts(lambda _key: None, refuses)
    attempts.start("a.com")
    attempts.close()


def test_an_unreadable_record_counts_nothing():
    assert pipeline._Attempts(lambda _k: {"payload": {"unfinished": None}}, lambda *_a: True).unfinished == {}


def test_the_run_passes_its_checkpoints_to_scoring():
    import inspect

    from csg import discover
    assert "checkpoint_load=checkpoint_load, checkpoint_save=checkpoint_save,\n        )" in inspect.getsource(
        discover.run_discovery)


# --- the database connection ----------------------------------------------------------------------

def test_a_connection_that_could_not_be_opened_is_tried_again():
    conn = db.SupabaseConn("http://127.0.0.1:9", "sb_secret_x")
    try:
        assert conn._client._transport._pool._retries == 2
    finally:
        conn.close()
