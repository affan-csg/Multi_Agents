"""The Top-N advancement record against a real, disposable PostgreSQL and PostgREST,
driving the application's own persistence code (SupabaseConn, jobs, handoff,
discover, api, cli) over HTTP.

Skipped unless both are named (see test_snapshots_postgres.py):

    CSG_TEST_PG_BIN     directory holding initdb, pg_ctl and psql
    CSG_TEST_POSTGREST  path to a postgrest executable

The cluster is created for the test session, listens on loopback only, is
destroyed afterwards, and no database URL or key is read from anywhere: every
connection below is built from the cluster the harness started. Only the paid
providers are stubbed (qualification and contact lookup, which run *after* the
selection); nothing is sent and no provider is called.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

import pg_harness
from csg import api, db, discover, export, handoff, jobs
from csg.config import load_config
from csg.models import Company, ScoreResult

PG_BIN = os.environ.get("CSG_TEST_PG_BIN")
POSTGREST = os.environ.get("CSG_TEST_POSTGREST")
pytestmark = pytest.mark.skipif(
    not (PG_BIN and POSTGREST), reason="set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST to run")

ROOT = pg_harness.ROOT
MIGRATION = ROOT / "migrations" / "019_advancement_write_once.sql"
KEY = handoff.ADVANCEMENT_KEY
REAL_CSV, REAL_JSONL = export.to_csv, export.to_jsonl     # the stage helper below stubs these two names
RUN = "run-78"

# Ten companies, eight of them Tier A/B, listed in rank order (score, highest first).
TEN = [("a1.example", "A", 91.0), ("a2.example", "A", 84.0), ("b1.example", "B", 72.0),
       ("b2.example", "B", 70.0), ("b3.example", "B", 66.0), ("b4.example", "B", 61.0),
       ("b5.example", "B", 55.0), ("b6.example", "B", 50.0), ("c1.example", "C", 40.0),
       ("d1.example", "D", 12.0)]
TOP5 = [d for d, _, _ in TEN[:5]]
BEYOND = [d for d, _, _ in TEN[5:8]]


def _schema_before_019(directory: Path) -> Path:
    text = (ROOT / "schema.sql").read_text(encoding="utf-8")
    start = text.index("\n-- A run's Top-N advancement selection is write-once")
    end = text.index("FOR EACH ROW EXECUTE FUNCTION guard_advancement_checkpoint();") \
        + len("FOR EACH ROW EXECUTE FUNCTION guard_advancement_checkpoint();\n")
    path = directory / "schema_before_019.sql"
    path.write_text(text[:start] + text[end:], encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    base = tmp_path_factory.mktemp("pg019")
    with pg_harness.disposable_cluster(
        base, Path(PG_BIN), postgrest=Path(POSTGREST), sql_files=(_schema_before_019(base),),
    ) as made:
        assert made.rest_url.startswith("http://127.0.0.1:")      # the target is the disposable cluster
        assert not made.sql(
            "SELECT 1 FROM pg_trigger WHERE tgname = 'trg_guard_advancement_checkpoint';")  # a pre-019 database
        made.apply_file(MIGRATION)        # applied onto an existing database, as in production
        made.apply_file(MIGRATION)        # and again: it must be safe to repeat
        made.base = base
        yield made


def _connect(cluster) -> db.SupabaseConn:
    assert cluster.rest_url.startswith("http://127.0.0.1:")
    conn = db.SupabaseConn(cluster.rest_url, cluster.service_key)
    conn._client = httpx.Client(
        base_url=cluster.rest_url, headers=db._supabase_headers(cluster.service_key), timeout=30)
    return conn


@pytest.fixture
def conn(cluster, monkeypatch):
    cluster.sql(
        "SET session_replication_role = replica;\n"
        + "".join(f"DELETE FROM {t};\n" for t in (
            "agent_jobs", "scores", "contacts", "qualifications", "qualification_attempts",
            "job_postings", "companies", "runs")), user="postgres")
    monkeypatch.setattr(db, "connect", lambda *a, **k: _connect(cluster))
    made = _connect(cluster)
    yield made
    made.close()


@contextmanager
def unreadable(cluster, table="agent_job_checkpoints"):
    """A genuine database read error: the service role loses SELECT on the table."""
    cluster.sql(f"REVOKE SELECT ON {table} FROM service_role;")
    try:
        yield
    finally:
        cluster.sql(f"GRANT SELECT ON {table} TO service_role;")


def seed(conn, run, specs, *, odd=None):
    """Companies and scores, written through the application's own functions.
    `odd` maps a domain to "disqualified" or "no_lineage"."""
    db.start_run(conn, run, "test", len(specs))
    for domain, tier, score in specs:
        db.upsert_company(conn, Company(domain=domain, name=domain, region="US"))
        kind = (odd or {}).get(domain)
        metrics = ({"disqualified": True} if kind == "disqualified"
                   else {"lineage": {"status": "missing"}} if kind == "no_lineage" else {})
        db.save_score(conn, run, ScoreResult(domain=domain, score=score, tier=tier, metrics=metrics))


def running_job(conn, run, worker="worker-1"):
    job = jobs.create(conn, kind="discover", payload={"run_id": run}, run_id=run)
    assert jobs.claim(conn, job["job_id"], worker)
    return job["job_id"], worker


def hooks(conn, job_id, worker):
    """The checkpoint functions a Dashboard/API job passes to the stage (api._run_discover_job)."""
    return (lambda key: jobs.get_checkpoint(conn, job_id, key),
            lambda key, status, payload: jobs.save_checkpoint(conn, job_id, worker, key, status=status, payload=payload))


@pytest.fixture
def stub_providers(monkeypatch):
    """Qualification and Hunter contact lookup are the only things stubbed: they record who they were asked about."""
    seen = {"qualify": [], "contacts": []}

    async def qualify_run(c, run_id, *, domains, **kw):
        seen["qualify"].append(list(domains))
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def discover_run(c, domains, **kw):
        seen["contacts"].append(list(domains))
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda c, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda c, run_id, tiers=None: "x.jsonl")
    return seen


def stage(conn, run, n, hook=None):
    stats = discover.DiscoveryStats(region="US", run_id=run)
    load, save = hook or (None, None)
    asyncio.run(discover._auto_qualify_and_contact(
        conn, run, n, stats, None, checkpoint_load=load, checkpoint_save=save))
    return stats


def stored(cluster, run=RUN):
    """Straight from the database, bypassing the application."""
    rows = cluster.sql(
        "SELECT j.job_id || '|' || j.kind || '|' || c.payload::text FROM agent_job_checkpoints c "
        f"JOIN agent_jobs j USING (job_id) WHERE j.run_id = '{run}' AND c.checkpoint_key = '{KEY}';")
    return [r for r in rows.splitlines() if r]


def selection(domains, run=RUN, n=None):
    return handoff.Selection(run, n or len(domains), [{"domain": d} for d in domains], [], {}, False)


# --- the migration -----------------------------------------------------------------------------

def test_migration_019_matches_schema_sql_and_installs_the_guard(cluster):
    body = MIGRATION.read_text(encoding="utf-8")
    body = body[body.index("CREATE OR REPLACE FUNCTION guard_advancement_checkpoint"):]
    assert body in (ROOT / "schema.sql").read_text(encoding="utf-8")
    assert cluster.sql("SELECT COUNT(*) FROM pg_trigger WHERE tgname = 'trg_guard_advancement_checkpoint';") == "1"


# --- persistence: the run_record row and the checkpoint, through the real code -----------------

def test_a_run_record_and_its_checkpoint_are_written_and_read_back(cluster, conn):
    payload = {"run_id": RUN, "top_n": 5, "domains": ["z.example", "a.example", "m.example"], "beyond_cap": ["x.example"]}
    job = jobs.record_run_checkpoint(conn, RUN, KEY, payload)

    row = cluster.sql(f"SELECT kind || '|' || status FROM agent_jobs WHERE job_id = '{job['job_id']}';")
    assert row == "run_record|done"                                    # a finished row: no worker ever claims it
    fresh = _connect(cluster)                                          # a different connection, as another process
    got = handoff.recorded_checkpoint(fresh, RUN, strict=True)
    assert got["status"] == "done" and got["payload"] == payload
    assert got["payload"]["domains"] == ["z.example", "a.example", "m.example"]     # the ranking order survives
    assert handoff.advancement(fresh, RUN, strict=True) == frozenset(payload["domains"])
    assert handoff.recorded_checkpoint(fresh, "other-run", strict=True) is None     # genuinely nothing recorded


def test_the_selection_survives_a_database_and_postgrest_restart(cluster, conn):
    payload = {"run_id": RUN, "top_n": 2, "domains": ["a.example", "b.example"], "beyond_cap": []}
    jobs.record_run_checkpoint(conn, RUN, KEY, payload)
    conn.close()

    data = cluster.base / "pgdata"
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    subprocess.run([str(Path(PG_BIN) / "pg_ctl"), "-D", str(data), "-m", "immediate", "-w", "stop"], check=True, **quiet)
    subprocess.run([str(Path(PG_BIN) / "pg_ctl"), "-D", str(data), "-w", "-l", str(cluster.base / "postgres-restart.log"),
                    "-o", f"-p {cluster.port} -c listen_addresses=127.0.0.1 -c timezone=UTC", "start"], check=True, **quiet)
    deadline, last = time.monotonic() + 60, None
    while time.monotonic() < deadline:
        try:
            got = handoff.recorded_checkpoint(_connect(cluster), RUN, strict=True)
            break
        except handoff.SelectionReadError as exc:       # PostgREST is reconnecting
            last = exc
            time.sleep(1)
    else:
        raise AssertionError(f"database did not come back: {last}")
    assert got["payload"] == payload


# --- strict reads --------------------------------------------------------------------------------

def test_a_read_error_is_an_error_not_an_absent_selection(cluster, conn):
    jobs.record_run_checkpoint(conn, RUN, KEY, {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": []})

    with unreadable(cluster):                                          # a real PostgREST 403 on the table
        with pytest.raises(handoff.SelectionReadError):
            handoff.recorded_checkpoint(_connect(cluster), RUN, strict=True)
        with pytest.raises(handoff.SelectionReadError):
            handoff.advancement(_connect(cluster), RUN, strict=True)
        # consumers that only read still fail closed: "no selection known"
        assert handoff.advancement(_connect(cluster), RUN) is None
        # the API route says so plainly instead of reporting "no recorded selection"
        with pytest.raises(Exception) as err:
            api.run_advancement(RUN)
        assert getattr(err.value, "status_code", None) == 503
    assert handoff.advancement(_connect(cluster), RUN) == frozenset(TOP5)       # nothing was disturbed

    dead = db.SupabaseConn("http://127.0.0.1:9", cluster.service_key)            # nothing listening
    with pytest.raises(handoff.SelectionReadError):
        handoff.recorded_checkpoint(dead, RUN, strict=True)


def test_the_reported_failure_a_five_company_selection_a_read_error_and_n_3(cluster, conn, stub_providers):
    """Existing five-company selection; the resumed job (N is now 3) cannot read the record. It must not
    select, qualify, look up contacts or record anything, and must not hand over."""
    seed(conn, RUN, TEN)
    first = running_job(conn, RUN, "worker-1")
    stats = stage(conn, RUN, 5, hooks(conn, *first))
    assert stats.advanced_domains == TOP5 and stats.advancement_recorded is True
    assert stub_providers["qualify"] == [TOP5] and stub_providers["contacts"] == [TOP5]
    before = stored(cluster)
    assert len(before) == 1

    resumed = running_job(conn, RUN, "worker-2")                       # a new job for the same run
    with unreadable(cluster):
        stats = stage(conn, RUN, 3, hooks(conn, *resumed))
    assert stats.advancement_recorded is False
    assert stats.advancement_error                                     # reported, not hidden
    assert stats.advanced_domains in (None, [])                        # nothing selected, nothing authorized
    assert stub_providers["qualify"] == [TOP5] and stub_providers["contacts"] == [TOP5]   # no further spend
    assert stored(cluster) == before                                   # the record is exactly as it was

    # the read error is over: the same resumed job, still with N=3, keeps the original five
    stats = stage(conn, RUN, 3, hooks(conn, *resumed))
    assert stats.advanced_domains == TOP5 and stats.advancement_recorded is True
    assert stored(cluster) == before                                   # still one record, unchanged
    assert handoff.advancement(_connect(cluster), RUN) == frozenset(TOP5)


def test_the_outreach_handoff_is_skipped_when_the_selection_could_not_be_read(cluster, conn, stub_providers, monkeypatch):
    import csg.outreach_client as outreach_client_mod

    calls = []

    class Outreach:
        def __init__(self, base):
            calls.append("constructed")

    monkeypatch.setattr(outreach_client_mod, "OutreachClient", Outreach)
    monkeypatch.setenv("OUTREACH_API_BASE", "http://not-called")
    seed(conn, RUN, TEN)
    jobs.record_run_checkpoint(conn, RUN, KEY, {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": []})
    with unreadable(cluster):
        stats = stage(conn, RUN, 3)                                    # the command line: no job hooks
    assert stats.advancement_recorded is False
    asyncio.run(discover._handoff_to_outreach(load_config(), RUN, stats, None))
    assert calls == [] and stats.outreach is None


# --- write-once: sequential ------------------------------------------------------------------------

def test_the_job_checkpoint_path_is_write_once_for_the_advancement_key_only(cluster, conn):
    job, worker = running_job(conn, RUN)
    five = {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": BEYOND}
    three = dict(five, top_n=3, domains=TOP5[:3])

    assert jobs.save_checkpoint(conn, job, worker, KEY, status="done", payload=five) is True
    assert jobs.save_checkpoint(conn, job, worker, KEY, status="done", payload=five) is True      # an identical retry
    with pytest.raises(db.SupabaseError, match="409"):                                            # a conflicting write
        jobs.save_checkpoint(conn, job, worker, KEY, status="done", payload=three)
    assert handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"] == five                 # not overwritten

    # unrelated keys keep their ordinary semantics: the owner may rewrite them freely
    assert jobs.save_checkpoint(conn, job, worker, "enrich:a.example", status="started", payload={"n": 1}) is True
    assert jobs.save_checkpoint(conn, job, worker, "enrich:a.example", status="done", payload={"n": 2}) is True
    assert jobs.get_checkpoint(conn, job, "enrich:a.example")["payload"] == {"n": 2}
    # and the owner/lease protection is untouched
    assert jobs.save_checkpoint(conn, job, "intruder", KEY, status="done", payload=five) is False
    assert jobs.save_checkpoint(conn, job, "intruder", "enrich:a.example", status="done", payload={"n": 3}) is False
    assert jobs.get_checkpoint(conn, job, "enrich:a.example")["payload"] == {"n": 2}


def test_a_resumed_job_cannot_record_a_competing_selection_and_adopts_the_original(cluster, conn):
    seed(conn, RUN, TEN)                                               # adoption rebuilds the selection from stored scores
    original, w1 = running_job(conn, RUN, "worker-1")
    five = {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": BEYOND}
    assert jobs.save_checkpoint(conn, original, w1, KEY, status="done", payload=five)

    resumed, w2 = running_job(conn, RUN, "worker-2")
    with pytest.raises(db.SupabaseError, match="409"):
        jobs.save_checkpoint(conn, resumed, w2, KEY, status="done", payload=dict(five, top_n=3, domains=TOP5[:3]))
    with pytest.raises(db.SupabaseError, match="409"):                  # even the same list: one record per run
        jobs.save_checkpoint(conn, resumed, w2, KEY, status="done", payload=five)
    assert len(stored(cluster)) == 1 and stored(cluster)[0].startswith(f"{original}|discover|")

    # the application's answer to the refusal: adopt what is recorded, never replace it
    save = hooks(conn, resumed, w2)[1]
    final, ok = handoff.record_or_adopt(conn, RUN, 3, selection(TOP5[:3], n=3), save)
    assert ok is True and final.reused is True and final.domains == TOP5 and final.top_n == 5
    assert len(stored(cluster)) == 1


def test_run_record_duplicates_conflicts_and_retries(cluster, conn):
    seed(conn, RUN, TEN)
    five = {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": BEYOND}
    jobs.record_run_checkpoint(conn, RUN, KEY, five)
    assert len(stored(cluster)) == 1

    with pytest.raises(db.SupabaseError, match="409"):                  # a conflicting second record
        jobs.record_run_checkpoint(conn, RUN, KEY, dict(five, top_n=3, domains=TOP5[:3]))
    with pytest.raises(db.SupabaseError, match="409"):                  # a duplicate, even identical
        jobs.record_run_checkpoint(conn, RUN, KEY, five)
    assert len(stored(cluster)) == 1 and handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"] == five
    # the refused attempts left no empty run_record rows behind
    assert cluster.sql(f"SELECT COUNT(*) FROM agent_jobs WHERE run_id = '{RUN}' AND kind = 'run_record';") == "1"

    final, ok = handoff.record_or_adopt(conn, RUN, 3, selection(TOP5[:3], n=3))
    assert ok and final.reused and final.domains == TOP5                # adopted, not replaced

    # another run is independent
    jobs.record_run_checkpoint(conn, "run-79", KEY, dict(five, run_id="run-79", domains=["z.example"]))
    assert len(stored(cluster, "run-79")) == 1 and len(stored(cluster)) == 1


def test_a_partial_failure_leaves_nothing_behind_and_a_retry_records_once(cluster, conn, monkeypatch):
    five = {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": BEYOND}
    real = conn.upsert
    state = {"fail": True}

    def flaky(table, rows, on_conflict):
        if table == jobs.CHECKPOINT_TABLE and state["fail"]:
            state["fail"] = False
            raise db.SupabaseError("simulated network failure after the job row was written")
        return real(table, rows, on_conflict)

    monkeypatch.setattr(conn, "upsert", flaky)
    with pytest.raises(db.SupabaseError):                               # the job row was written, the checkpoint was not
        jobs.record_run_checkpoint(conn, RUN, KEY, five)
    assert stored(cluster) == []
    assert cluster.sql("SELECT COUNT(*) FROM agent_jobs WHERE kind = 'run_record';") == "0"    # cleaned up
    assert handoff.recorded_checkpoint(conn, RUN, strict=True) is None                         # still genuinely none

    jobs.record_run_checkpoint(conn, RUN, KEY, five)                    # the retry succeeds, once
    assert len(stored(cluster)) == 1
    # an orphan the cleanup could not remove is harmless: readers skip it, a record still lands
    cluster.sql("INSERT INTO agent_jobs (job_id, kind, run_id, status, created_at, updated_at) "
                "VALUES ('orphan', 'run_record', 'run-80', 'done', now(), now());")
    assert handoff.recorded_checkpoint(conn, "run-80", strict=True) is None
    jobs.record_run_checkpoint(conn, "run-80", KEY, dict(five, run_id="run-80"))
    assert handoff.advancement(conn, "run-80", strict=True) == frozenset(TOP5)


def test_the_guard_also_stops_a_direct_overwrite_of_the_table(cluster, conn):
    """Not only the application path: a raw upsert through PostgREST is refused too."""
    job = jobs.record_run_checkpoint(conn, RUN, KEY, {"run_id": RUN, "top_n": 2, "domains": ["a.example", "b.example"], "beyond_cap": []})
    with pytest.raises(db.SupabaseError, match="409"):
        conn.upsert(jobs.CHECKPOINT_TABLE, [{
            "job_id": job["job_id"], "checkpoint_key": KEY, "status": "done", "worker_id": "x",
            "payload": {"domains": ["evil.example"]}, "updated_at": "2026-12-09T00:00:00+00:00"}],
            on_conflict="job_id,checkpoint_key")
    assert handoff.advancement(conn, RUN, strict=True) == frozenset(["a.example", "b.example"])


# --- write-once: concurrent --------------------------------------------------------------------------

def _race(workers, fn):
    barrier = threading.Barrier(workers)
    results, errors = [None] * workers, []

    def go(i):
        try:
            barrier.wait()
            results[i] = fn(i)
        except Exception as exc:       # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(workers)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return results, errors


def test_concurrent_run_record_writers_produce_exactly_one_selection(cluster, conn):
    seed(conn, RUN, TEN)
    n = 10

    def write(i):
        c = _connect(cluster)
        try:
            final, ok = handoff.record_or_adopt(c, RUN, i + 1, selection(TOP5[: (i % 5) + 1], n=i + 1))
            return final.domains, ok
        finally:
            c.close()

    results, errors = _race(n, write)
    assert errors == [] and all(ok for _, ok in results)
    assert len(stored(cluster)) == 1                                    # one competing selection survived
    winner = handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"]["domains"]
    assert all(domains == winner for domains, _ in results)             # every writer ended up using the winner
    assert cluster.sql(f"SELECT COUNT(*) FROM agent_jobs WHERE run_id = '{RUN}' AND kind = 'run_record';") == "1"


def test_concurrent_resumed_jobs_produce_exactly_one_selection(cluster, conn):
    seed(conn, RUN, TEN)
    job_ids = [running_job(conn, RUN, f"worker-{i}") for i in range(6)]

    def write(i):
        c = _connect(cluster)
        try:
            job, worker = job_ids[i]
            final, ok = handoff.record_or_adopt(
                c, RUN, i + 1, selection(TOP5[: i % 5 + 1], n=i + 1), hooks(c, job, worker)[1])
            return final.domains, ok
        finally:
            c.close()

    results, errors = _race(6, write)
    assert errors == [] and all(ok for _, ok in results)
    assert len(stored(cluster)) == 1
    winner = handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"]["domains"]
    assert all(domains == winner for domains, _ in results)


# A bare PostgREST has no Supabase "/rest/v1" prefix; `_connect` swaps the client for the same reason in
# process, and this does the same in a spawned `csg` process. Nothing else about the application changes.
_BOOT = (
    "import httpx\n"
    "from csg import db\n"
    "_init = db.SupabaseConn.__init__\n"
    "def _patched(self, url, key):\n"
    "    _init(self, url, key); self._client.close()\n"
    "    self._client = httpx.Client(base_url=url, headers=db._supabase_headers(key), timeout=30)\n"
    "db.SupabaseConn.__init__ = _patched\n")


def _env(cluster):
    return {**os.environ, "RESEARCH_SUPABASE_URL": cluster.rest_url, "RESEARCH_SUPABASE_SERVICE_KEY": cluster.service_key}


def _csg(cluster, *args, run_dir):
    return subprocess.run([sys.executable, "-c", _BOOT + "from csg.cli import app; app()", *args],
                          capture_output=True, text=True, encoding="utf-8", env=_env(cluster), cwd=run_dir, timeout=180)


def test_concurrent_select_top_processes_agree_on_one_recorded_selection(cluster, conn, tmp_path):
    seed(conn, RUN, TEN)
    # verify the target before running anything: every CLI process must talk to the disposable cluster only
    probe = subprocess.run(
        [sys.executable, "-c", _BOOT + "print(db.connect()._client.base_url)"],
        capture_output=True, text=True, cwd=tmp_path, timeout=60, env=_env(cluster))
    assert probe.stdout.strip().rstrip("/") == cluster.rest_url, probe.stdout + probe.stderr

    n = 6
    results, errors = _race(n, lambda i: _csg(cluster, "select-top", RUN, str(i + 1), run_dir=tmp_path))
    assert errors == []
    assert all(r.returncode == 0 for r in results), [r.stdout + r.stderr for r in results]
    assert len(stored(cluster)) == 1
    winner = handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"]
    assert winner["domains"] == [d for d, _, _ in TEN][: winner["top_n"]]       # the first N of the ranking, whoever won
    recorded_msgs = [r for r in results if "recorded the Top" in r.stdout.replace("\n", " ")]
    assert len(recorded_msgs) == 1                                      # exactly one process won
    for r in results:                                                   # and every one reports the winner's list
        assert all(d in r.stdout for d in winner["domains"])
    assert cluster.sql(f"SELECT COUNT(*) FROM agent_jobs WHERE run_id = '{RUN}' AND kind = 'run_record';") == "1"

    again = _csg(cluster, "select-top", RUN, "2", run_dir=tmp_path)     # later: shown, never replaced
    assert "already recorded" in again.stdout and len(stored(cluster)) == 1


def test_select_top_with_an_unreadable_store_records_nothing(cluster, conn, tmp_path):
    seed(conn, RUN, TEN)
    with unreadable(cluster, "agent_jobs"):          # the first thing the reader looks at
        out = _csg(cluster, "select-top", RUN, "5", run_dir=tmp_path)
    text = " ".join((out.stdout + out.stderr).split())
    assert out.returncode == 1 and "could not read the recorded selection" in text, text
    assert "Traceback" not in text
    assert stored(cluster) == []
    assert cluster.sql("SELECT COUNT(*) FROM agent_jobs;") == "0"      # not even an empty run_record row


def test_select_top_with_an_unwritable_store_fails_cleanly_and_leaves_nothing(cluster, conn, tmp_path):
    seed(conn, RUN, TEN)
    cluster.sql("REVOKE INSERT, UPDATE ON agent_job_checkpoints FROM service_role;")
    try:
        out = _csg(cluster, "select-top", RUN, "5", run_dir=tmp_path)
    finally:
        cluster.sql("GRANT INSERT, UPDATE ON agent_job_checkpoints TO service_role;")
    text = " ".join((out.stdout + out.stderr).split())
    assert out.returncode == 1 and "could not record the selection" in text and "Traceback" not in text, text
    assert stored(cluster) == [] and cluster.sql("SELECT COUNT(*) FROM agent_jobs;") == "0"   # the job row was cleaned up
    ok = _csg(cluster, "select-top", RUN, "5", run_dir=tmp_path)       # and a retry records normally
    assert ok.returncode == 0 and len(stored(cluster)) == 1


# --- the complete flow on real rows ------------------------------------------------------------------

def test_ten_companies_n_5_advance_exactly_the_five_highest_ranked(cluster, conn, stub_providers):
    seed(conn, RUN, TEN)
    stats = stage(conn, RUN, 5, hooks(conn, *running_job(conn, RUN)))

    assert stats.advanced_domains == TOP5 and stats.not_advanced_beyond_cap == BEYOND
    assert stub_providers["qualify"] == [TOP5] and stub_providers["contacts"] == [TOP5]      # the same five, both stages
    payload = handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"]
    assert payload == {"run_id": RUN, "top_n": 5, "domains": TOP5, "beyond_cap": BEYOND}
    # the API route and the company page answer from the same record
    assert api.run_advancement(RUN)["domains"] == TOP5
    # No contact does not stop a company: the stubbed contact stage stored no address, and the five advance all the
    # same, each with a "no contact yet" note (in Outreach they wait in Manual Review as "Contact needed").
    for d in TOP5:
        page = api.company_detail(RUN, d)["handoff"]
        assert page["advanced"] is True and page["selection"] == "recorded" and page["reasons"] == [], d
        assert handoff.NEEDS_CONTACT_CODE in [a["code"] for a in page["advisories"]], d
    # Once each has a usable (valid) address stored, the same five still advance, and the note is gone.
    for d in TOP5:
        cluster.sql(f"INSERT INTO contacts (domain, email, first_name, position, seniority, verification, source, found_at) "
                    f"VALUES ('{d}', 'pat@{d}', 'Pat', 'VP People', 'senior', 'valid', 'hunter', now());", user="postgres")
    for d in TOP5:
        page = api.company_detail(RUN, d)["handoff"]
        assert page["advanced"] is True and handoff.NEEDS_CONTACT_CODE not in [a["code"] for a in page["advisories"]], d
    for d in BEYOND + ["c1.example", "d1.example"]:
        assert api.company_detail(RUN, d)["handoff"]["advanced"] is False, d
    # beyond-cap and Tier C/D stay in the research results
    assert {r["domain"] for r in db.get_scores(conn, RUN)} == {d for d, _, _ in TEN}


def test_disqualified_and_lineage_less_scores_never_take_a_slot(cluster, conn, stub_providers):
    specs = [("dq.example", "A", 99.0), ("nolineage.example", "A", 97.0)] + TEN[:6]
    seed(conn, RUN, specs, odd={"dq.example": "disqualified", "nolineage.example": "no_lineage"})
    stats = stage(conn, RUN, 5, hooks(conn, *running_job(conn, RUN)))

    assert stats.advanced_domains == TOP5                             # the next five eligible, in rank order
    assert "dq.example" not in stub_providers["qualify"][0] and "nolineage.example" not in stub_providers["contacts"][0]
    assert api.run_advancement(RUN)["domains"] == TOP5
    assert {"dq.example", "nolineage.example"} <= {r["domain"] for r in db.get_scores(conn, RUN)}   # kept in the results


def test_dashboard_and_command_line_record_the_identical_selection(cluster, conn, stub_providers):
    seed(conn, "run-dash", TEN)
    seed(conn, "run-cli", TEN)
    dash = stage(conn, "run-dash", 5, hooks(conn, *running_job(conn, "run-dash")))
    cli_stats = stage(conn, "run-cli", 5)                              # no job: the command line

    assert dash.advanced_domains == cli_stats.advanced_domains == TOP5
    assert dash.advancement_recorded is True and cli_stats.advancement_recorded is True
    a = handoff.recorded_checkpoint(conn, "run-dash", strict=True)["payload"]
    b = handoff.recorded_checkpoint(conn, "run-cli", strict=True)["payload"]
    assert {k: v for k, v in a.items() if k != "run_id"} == {k: v for k, v in b.items() if k != "run_id"}
    kinds = cluster.sql("SELECT run_id || ':' || kind FROM agent_jobs WHERE run_id IN ('run-dash','run-cli') ORDER BY 1;")
    assert kinds.splitlines() == ["run-cli:run_record", "run-dash:discover"]


def test_a_resumed_run_keeps_its_selection_even_if_n_changed(cluster, conn, stub_providers):
    seed(conn, RUN, TEN)
    stage(conn, RUN, 5, hooks(conn, *running_job(conn, RUN, "worker-1")))
    before = stored(cluster)

    for n in (2, 8, 0):
        stats = stage(conn, RUN, n, hooks(conn, *running_job(conn, RUN, f"w-{n}")))
        assert stats.advanced_domains == TOP5 and stats.advancement_recorded is True
    cli_stats = stage(conn, RUN, 3)                                    # a command-line re-run with a different N
    assert cli_stats.advanced_domains == TOP5
    assert stored(cluster) == before and len(before) == 1
    assert stub_providers["qualify"] == [TOP5] * 5                     # always the same five


# --- an adopted or reused selection is exactly the recorded list -------------------------------------

def test_a_deleted_score_row_does_not_shrink_a_recorded_selection(cluster, conn, stub_providers):
    seed(conn, RUN, TEN)
    stage(conn, RUN, 5, hooks(conn, *running_job(conn, RUN, "worker-1")))
    before = stored(cluster)
    assert stub_providers["qualify"] == [TOP5]

    conn.delete("scores", domain="eq.a2.example", run_id=f"eq.{RUN}")           # a recorded company's score row is gone
    cluster.sql(f"UPDATE scores SET tier = 'C' WHERE run_id = '{RUN}' AND domain = 'b2.example';",
                user="postgres")                                                # and another's tier changed

    stats = stage(conn, RUN, 3, hooks(conn, *running_job(conn, RUN, "worker-2")))    # resumed, N now 3
    assert stats.advanced_domains == TOP5 and stats.advancement_recorded is True       # the exact five, in order
    assert stub_providers["qualify"][-1] == TOP5 and stub_providers["contacts"][-1] == TOP5
    assert stats.held_for_review["a2.example"][0]["code"] == "score_record_missing"
    assert stored(cluster) == before                                                  # the record never changed

    # a writer that loses the race adopts the same exact list
    save = hooks(conn, *running_job(conn, RUN, "worker-3"))[1]
    final, ok = handoff.record_or_adopt(conn, RUN, 3, selection(TOP5[:3], n=3), save)
    assert ok and final.reused and final.domains == TOP5 and final.top_n == 5
    assert api.run_advancement(RUN)["domains"] == TOP5


# --- read failure vs. a genuinely missing selection ----------------------------------------------------------

def test_company_page_and_exports_tell_an_unreadable_selection_from_a_missing_one(cluster, conn, stub_providers):
    from fastapi.testclient import TestClient

    seed(conn, RUN, TEN)
    seed(conn, "run-none", TEN)                                          # a run that never recorded a selection
    stage(conn, RUN, 5, hooks(conn, *running_job(conn, RUN)))
    for d in ("a1.example", "b5.example"):
        db.save_contacts(conn, d, [{"email": f"pat@{d}", "first_name": "Pat"}], "hunter")
    web = TestClient(api.app)

    page = api.company_detail(RUN, "a1.example")["handoff"]
    assert page["selection"] == "recorded" and page["advanced"] is True and page["ready"] is True
    none = api.company_detail("run-none", "a1.example")["handoff"]
    assert none["selection"] == "none" and "selection_unreadable" not in [r["code"] for r in none["reasons"]]
    assert web.get(f"/runs/{RUN}/export/excel").status_code == 200
    assert web.get("/runs/run-none/export/excel").status_code == 200     # nothing recorded: exported as before

    with unreadable(cluster, "agent_jobs"):                              # a real PostgREST 403
        bad = api.company_detail(RUN, "a1.example")
        assert bad["handoff"]["selection"] == "unreadable" and bad["handoff"]["ready"] is False
        assert bad["handoff"]["reasons"][0]["code"] == "selection_unreadable"
        assert bad["contacts"] == [] and "pat@a1.example" not in str(bad)
        res = web.get(f"/runs/{RUN}/export/excel")
        assert res.status_code == 503 and "could not read the recorded selection" in res.json()["detail"]
        for writer, name in ((REAL_CSV, "x.csv"), (REAL_JSONL, "x.jsonl")):
            with pytest.raises(handoff.SelectionReadError):
                writer(conn, RUN, cluster.base / name)
        assert not (cluster.base / "x.csv").exists() and not (cluster.base / "x.jsonl").exists()
    assert api.company_detail(RUN, "a1.example")["handoff"]["selection"] == "recorded"      # and back


# --- the protection is active ------------------------------------------------------------------------------------

def test_the_write_once_protection_is_installed_and_enabled(cluster):
    assert cluster.sql("SELECT tgenabled FROM pg_trigger WHERE tgname = 'trg_guard_advancement_checkpoint' "
                       "AND tgrelid = 'agent_job_checkpoints'::regclass;") == "O"          # 'O': fires in every session
    assert cluster.sql("SELECT COUNT(*) FROM pg_proc WHERE proname = 'guard_advancement_checkpoint';") == "1"


def test_the_read_only_verification_script_passes_when_active_and_fails_when_not(cluster):
    script = (ROOT / "docs" / "advancement" / "verify_019_readonly.sql").read_text(encoding="utf-8")
    # nothing in it can write: look at the statement text only, not comments or string labels
    import re
    code = re.sub(r"'(?:[^']|'')*'", "''", "\n".join(l for l in script.splitlines() if not l.lstrip().startswith("--"))).upper()
    assert code.lstrip().startswith("SELECT")
    assert not any(re.search(rf"\b{w}\b", code) for w in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE", "GRANT"))

    def verdicts():
        return [line.split("|") for line in cluster.sql(script).splitlines()]

    rows = verdicts()
    assert len(rows) == 7 and all(r[-1] == "t" for r in rows), rows           # applied: every check passes
    cluster.sql("DROP TRIGGER trg_guard_advancement_checkpoint ON agent_job_checkpoints;")
    try:
        broken = verdicts()
        assert any(r[-1] == "f" for r in broken) and [r[1] for r in broken if r[-1] == "f"][:1] == ["trigger exists on agent_job_checkpoints"]
    finally:
        cluster.apply_file(MIGRATION)                                           # restore for the tests after this one
    cluster.sql("ALTER TABLE agent_job_checkpoints DISABLE TRIGGER trg_guard_advancement_checkpoint;")
    try:
        assert [r[1] for r in verdicts() if r[-1] == "f"] == ["trigger enabled in every session"]
    finally:
        cluster.sql("ALTER TABLE agent_job_checkpoints ENABLE TRIGGER trg_guard_advancement_checkpoint;")
    assert all(r[-1] == "t" for r in verdicts())
