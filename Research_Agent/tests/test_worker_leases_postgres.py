"""Leases, restarts and duplicates against a real PostgreSQL behind a real PostgREST: what the offline tests in
test_worker_survival.py and test_jobs_recovery.py assume about the database is what it does.

Skipped unless the backends are named (see pg_harness.py and test_advancement_postgres.py):
    CSG_TEST_PG_BIN     directory holding initdb, pg_ctl and psql
    CSG_TEST_POSTGREST  path to a postgrest executable
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

import pg_harness
from csg import api, db, jobs, pipeline, usage_tracker, worker
from csg.db import utcnow
from csg.models import Company

PG_BIN, POSTGREST = os.environ.get("CSG_TEST_PG_BIN"), os.environ.get("CSG_TEST_POSTGREST")
pytestmark = pytest.mark.skipif(
    not (PG_BIN and POSTGREST), reason="set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST to run")
RUN = "disc-lease-0001"


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    with pg_harness.disposable_cluster(
            tmp_path_factory.mktemp("pglease"), Path(PG_BIN), postgrest=Path(POSTGREST)) as made:
        assert made.rest_url.startswith("http://127.0.0.1:")
        yield made


def _connect(cluster):
    conn = db.SupabaseConn(cluster.rest_url, cluster.service_key)
    conn._client = httpx.Client(base_url=cluster.rest_url, headers=db._supabase_headers(cluster.service_key),
                                timeout=30, transport=httpx.HTTPTransport(retries=2, verify=False))      # plain http on loopback
    return conn


@pytest.fixture
def conn(cluster, monkeypatch):
    cluster.sql("SET session_replication_role = replica;\n" + "".join(
        f"DELETE FROM {t};\n" for t in ("agent_job_checkpoints", "agent_jobs", "scores", "job_postings", "companies",
                                        "runs")), user="postgres")
    monkeypatch.setattr(db, "connect", lambda *a, **k: _connect(cluster))
    made = _connect(cluster)
    yield made
    made.close()


def _job(conn, **payload):
    return jobs.create(conn, kind="discover", payload={"region": "GA", "limit": 5, **payload}, run_id=RUN)["job_id"]


def _lease_runs_out(cluster, job_id):
    """The passing of time: nobody renewed the lease."""
    cluster.sql(f"UPDATE agent_jobs SET lease_until = now() - interval '1 second' WHERE job_id = '{job_id}';")


def _moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)


def _at_once(count, call):
    """`count` workers doing the same thing at the same moment, each over its own connection."""
    gate = threading.Barrier(count)

    def one(n):
        gate.wait()
        return call(n)
    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(one, range(count)))


# --- who owns the job -----------------------------------------------------------------------------

@pytest.mark.parametrize("state", ["pending", "lapsed", "quota"])
def test_of_many_workers_claiming_at_once_exactly_one_gets_the_job(cluster, conn, state):
    own = [_connect(cluster) for _ in range(10)]
    for round_ in range(8):
        job_id = _job(conn)
        if state == "lapsed":
            assert jobs.claim(conn, job_id, "dead")
            _lease_runs_out(cluster, job_id)
        if state == "quota":
            cluster.sql(f"UPDATE agent_jobs SET status = 'quota_blocked', quota_blocked_until = now() - interval "
                        f"'1 second' WHERE job_id = '{job_id}';")
        got = _at_once(10, lambda n: jobs.claim(own[n], job_id, f"w-{n}"))
        assert got.count(True) == 1, (round_, got)
        assert jobs.get(conn, job_id)["worker_id"] == f"w-{got.index(True)}"
    for c in own:
        c.close()


def test_a_live_lease_cannot_be_taken_and_one_that_ended_is_closed_to_the_worker_that_had_it(cluster, conn):
    job_id = _job(conn)
    assert jobs.claim(conn, job_id, "old") and not jobs.claim(conn, job_id, "new")
    assert jobs.save_checkpoint(conn, job_id, "old", "k", status="done", payload={"by": "old"})
    _lease_runs_out(cluster, job_id)

    def refused():          # every way a worker writes for its job
        assert not jobs.owns(conn, job_id, "old")
        assert not jobs.update(conn, job_id, "old", status="running", done=3)
        assert not jobs.update(conn, job_id, "old", status="done", result={"by": "old"})
        assert not jobs.save_checkpoint(conn, job_id, "old", "k", status="done", payload={"by": "late"})
        assert not jobs.requeue(conn, job_id, "old", delay_seconds=0)
        assert not jobs.release(conn, job_id, "old")

    refused()               # although nobody has taken it yet
    assert jobs.claim(conn, job_id, "new")
    refused()
    row = jobs.get(conn, job_id)
    assert (row["status"], row["worker_id"], row["result"]) == ("running", "new", None)
    assert jobs.get_checkpoint(conn, job_id, "k")["payload"] == {"by": "old"}


def test_a_takeover_and_the_old_workers_last_write_cannot_both_win(cluster, conn):
    """The old worker finishes the job in the instant its lease is taken: one of the two happened, never both."""
    sides = [_connect(cluster) for _ in range(2)]
    for round_ in range(40):
        job_id = _job(conn)
        assert jobs.claim(conn, job_id, "old")
        # The lease ends while both are on their way.
        cluster.sql(f"UPDATE agent_jobs SET lease_until = clock_timestamp() + interval '{150 + 4 * round_} ms' "
                    f"WHERE job_id = '{job_id}';")
        ends = _moment(jobs.get(conn, job_id)["lease_until"])

        def go(n):
            while _moment(utcnow().isoformat()) < ends - timedelta(milliseconds=2):
                pass
            if n == 0:
                return jobs.update(sides[0], job_id, "old", status="done", result={"by": "old"})
            while jobs.get(sides[1], job_id)["status"] == "running":
                if jobs.claim(sides[1], job_id, "new"):
                    return True
            return False
        finished, taken = _at_once(2, go)
        row = jobs.get(conn, job_id)
        assert finished != taken
        assert (row["status"], row["worker_id"]) == (("done", "old") if finished else ("running", "new"))
    for c in sides:
        c.close()


def test_no_checkpoint_of_the_old_worker_lands_after_the_takeover(cluster, conn):
    job_id = _job(conn)
    assert jobs.claim(conn, job_id, "old")
    stop, late = threading.Event(), []
    mine = _connect(cluster)

    def keeps_writing():
        n = 0
        while not stop.is_set():
            n += 1
            if jobs.save_checkpoint(mine, job_id, "old", "k", status="started", payload={"by": "old", "n": n}) and taken.is_set():
                late.append(n)
    taken = threading.Event()
    thread = threading.Thread(target=keeps_writing)
    thread.start()
    try:
        time.sleep(0.3)
        assert jobs.release(conn, job_id, "old")
        time.sleep(0.01)
        assert jobs.claim(conn, job_id, "new")
        assert jobs.save_checkpoint(conn, job_id, "new", "k", status="started", payload={"by": "new"})
        time.sleep(0.05)        # a write answered before the takeover may still be on its way back to the old worker
        taken.set()
        time.sleep(0.5)
    finally:
        stop.set()
        thread.join()
        mine.close()
    assert late == [] and jobs.get_checkpoint(conn, job_id, "k")["payload"] == {"by": "new"}


# --- the heartbeat and the shutdown ---------------------------------------------------------------

def test_the_heartbeat_outlives_lost_connections_and_keeps_renewing_the_lease(cluster, conn, monkeypatch):
    job_id = _job(conn)
    assert jobs.claim(conn, job_id, "w-1")
    first, failures = jobs.get(conn, job_id)["lease_until"], [4]

    def connect(*_a, **_k):
        if failures[0]:
            failures[0] -= 1
            raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
        return _connect(cluster)
    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(api, "_JOB_HEARTBEAT_RETRY_SECONDS", 0.05)
    job = api.Job(job_id=job_id, kind="discover", status="running", run_id=RUN)
    job.set_worker_id("w-1")
    heartbeat = api._start_job_heartbeat(job, "w-1")
    try:
        deadline = time.monotonic() + 10
        while jobs.get(conn, job_id)["lease_until"] <= first and time.monotonic() < deadline:
            time.sleep(0.05)
        assert failures == [0] and not job.ownership_lost.is_set()
        assert jobs.get(conn, job_id)["lease_until"] > first and not jobs.claim(conn, job_id, "w-2")
    finally:
        api._stop_job_heartbeat(heartbeat)


def test_a_worker_told_to_stop_hands_over_and_the_next_one_goes_on_at_once(cluster, conn, monkeypatch):
    job_id, reached, gone = _job(conn), threading.Event(), threading.Event()
    seen: list = []

    async def first(cfg, *, checkpoint_save, ensure_owned, **_kw):
        assert checkpoint_save("step", "done", {"by": "first"})
        reached.set()
        while True:             # in the middle of something that does not end by itself
            await asyncio.sleep(0.02)
            try:
                ensure_owned()
            except asyncio.CancelledError:
                while jobs.recoverable(conn) == []:     # told at once; the lease itself ends a moment later
                    time.sleep(0.01)
                seen.append(checkpoint_save("step", "done", {"by": "first, too late"}))
                gone.set()
                raise

    monkeypatch.setattr(worker, "_STOP", threading.Event())
    monkeypatch.setattr(worker, "SHUTDOWN_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(worker, "_recoverable_rows", lambda: [] if reached.is_set() else jobs.recoverable(conn))
    monkeypatch.setattr(api.discover_mod, "run_discovery", first)

    async def life():
        context = worker._lifespan(worker.app)
        await context.__aenter__()
        assert await asyncio.to_thread(reached.wait, 15)
        began = time.monotonic()
        await asyncio.wait_for(context.__aexit__(None, None, None), 8)
        return time.monotonic() - began
    took = asyncio.run(life())
    assert gone.is_set() and seen == [False] and took < 8          # Cloud Run allows ten seconds
    row = jobs.get(conn, job_id)
    assert row["status"] == "running"                               # to be gone on with, not started again
    assert [r["job_id"] for r in jobs.recoverable(conn)] == [job_id]
    assert jobs.claim(conn, job_id, "next") and jobs.get_checkpoint(conn, job_id, "step")["payload"] == {"by": "first"}


def test_a_worker_that_wakes_up_after_its_lease_buys_nothing_and_changes_nothing(cluster, conn, monkeypatch):
    """2027-01-02: an instance stood still for 15 minutes, woke, and bought a search for a run another one had."""
    job_id, asleep, wake = _job(conn), threading.Event(), threading.Event()
    bought, outcome = [], []

    async def run(cfg, *, checkpoint_save, **_kw):
        with usage_tracker.track("exa", "web_search", run_id=RUN, domain="alpha.example"):
            bought.append("before")
        asleep.set()
        wake.wait(20)
        try:
            with usage_tracker.track("exa", "web_search", run_id=RUN, domain="alpha.example"):
                bought.append("after")
        finally:
            outcome.append(checkpoint_save("step", "done", {"by": "the one that slept"}))
    monkeypatch.setattr(api.discover_mod, "run_discovery", run)
    job = api.Job(job_id=job_id, kind="discover", run_id=RUN)
    thread = threading.Thread(target=api._run_discover_job, args=(job, api.DiscoverRequest(region="GA", limit=5)))
    thread.start()
    assert asleep.wait(15)
    _lease_runs_out(cluster, job_id)
    job.renewed_at -= jobs.LEASE_SECONDS + 1        # ... and as its own clock tells it
    assert jobs.claim(conn, job_id, "the next one")
    assert jobs.save_checkpoint(conn, job_id, "the next one", "step", status="done", payload={"by": "the next one"})
    wake.set()
    thread.join(20)
    row = jobs.get(conn, job_id)
    assert not thread.is_alive() and bought == ["before"] and outcome == [False]
    assert (row["status"], row["worker_id"], row["error"]) == ("running", "the next one", None)
    assert jobs.get_checkpoint(conn, job_id, "step")["payload"] == {"by": "the next one"}


# --- a worker killed in the middle of a run -------------------------------------------------------

def _seed_research(conn, job_id):
    """Every company's research is finished and paid for; the second reading for leaders is still to come."""
    from lease_worker import DOMAINS
    assert jobs.claim(conn, job_id, "researcher")
    for d in DOMAINS:
        company = Company(domain=d, name=d.split(".")[0].title(), region="GA", research_outcomes={
            "_summary": {"status": "complete"}, "industry": {"status": "accepted_and_mapped"},
            "_v2": {"leadership_check": {"status": "pending"}}})
        assert jobs.save_checkpoint(conn, job_id, "researcher", f"enrich:{d}", status="done", payload={
            "company": company.model_dump(mode="json"), "reason": None, "completeness": {"status": "complete"},
            "request_version": "test", "kept": "as it was"})
    assert jobs.release(conn, job_id, "researcher")
    return DOMAINS


def _worker(cluster, notes, job_id, *die):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(Path(__file__).with_name("lease_worker.py")), str(notes), job_id, *die],
        env={**os.environ, "CSG_TEST_REST_URL": cluster.rest_url, "CSG_TEST_REST_KEY": cluster.service_key,
             "RESEARCH_SUPABASE_URL": cluster.rest_url, "RESEARCH_SUPABASE_SERVICE_ROLE_KEY": cluster.service_key,
             "RESEARCH_JS_RENDER": "false", "RESEARCH_JOB_SEARCH": "false"},
        capture_output=True, text=True, encoding="utf-8", timeout=180)


def _noted(notes):
    return Counter(notes.read_text(encoding="utf-8").split("\n")[:-1])


@pytest.mark.parametrize("die_at", ["bought", "saved", "scored"])
def test_a_run_whose_worker_is_killed_is_finished_by_the_next_with_nothing_lost_or_done_twice(
        cluster, conn, tmp_path, die_at):
    job_id, notes = _job(conn), tmp_path / "notes.txt"
    domains = _seed_research(conn, job_id)

    killed = _worker(cluster, notes, job_id, die_at, domains[2])
    assert killed.returncode == 9, killed.stdout[-2000:] + killed.stderr[-3000:]
    assert jobs.get(conn, job_id)["status"] == "running" and not jobs.claim(conn, job_id, "too early")
    left = jobs.get_checkpoint(conn, job_id, pipeline.ATTEMPTS_KEY)["payload"]["unfinished"]
    assert left.get(domains[2]) == 1
    _lease_runs_out(cluster, job_id)

    after = _worker(cluster, notes, job_id)
    row = jobs.get(conn, job_id)
    assert after.returncode == 0 and row["status"] == "done", (row["error"], after.stdout[-2000:], after.stderr[-3000:])
    done = _noted(notes)
    scores = conn.select("scores", run_id=f"eq.{RUN}", select="domain")
    assert sorted(s["domain"] for s in scores) == sorted(domains)       # every company, once
    # Killed right after the purchase, before it could be kept, that one is made again; never any other.
    assert {d: done[f"bought {d}"] for d in domains} == {d: 2 if die_at == "bought" and d == domains[2] else 1 for d in domains}
    # Killed after the score was saved and before the company was marked as scored, it is scored again (free).
    assert {d: done[f"scored {d}"] for d in domains} == {d: 2 if die_at == "scored" and d == domains[2] else 1 for d in domains}
    assert {c["status"] for c in conn.select("companies", select="status")} <= {"scored", "disqualified"}
    for d in domains:
        kept = jobs.get_checkpoint(conn, job_id, f"enrich:{d}")
        assert kept["status"] == "done" and kept["payload"]["kept"] == "as it was"
        assert kept["payload"]["company"]["research_outcomes"]["_v2"]["leadership_check"]["status"] == "done"
        assert "_ats_detection" not in kept["payload"]["company"]["research_outcomes"]      # only what was bought
    told = {o["domain"]: o["outcome"] for o in row["result"]["company_outcomes"]}
    assert sorted(told) == sorted(domains) and set(told.values()) <= {"scored", "disqualified"}     # the whole run
    assert jobs.get_checkpoint(conn, job_id, pipeline.ATTEMPTS_KEY)["payload"]["unfinished"] == {}


def test_two_workers_sent_to_the_same_job_at_once_do_the_work_once(cluster, conn, tmp_path):
    job_id = _job(conn)
    domains = _seed_research(conn, job_id)
    notes = [tmp_path / "one.txt", tmp_path / "two.txt"]
    with ThreadPoolExecutor(2) as pool:
        for done in pool.map(lambda n: _worker(cluster, n, job_id), notes):
            assert done.returncode == 0, done.stderr[-3000:]
    assert jobs.get(conn, job_id)["status"] == "done"
    worked = [n for n in notes if n.exists()]
    assert len(worked) == 1                                             # the other one was refused the job
    assert _noted(worked[0]) == Counter({f"{w} {d}": 1 for w in ("bought", "saved", "scored") for d in domains})
