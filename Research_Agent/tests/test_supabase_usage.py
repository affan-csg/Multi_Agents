"""How much the Research Agent asks of its database, and that asking less changed no answer.

The Free Plan was exceeded by a handful of paths that re-read or re-wrote the same data all day (an idle worker, a
probe, the run list, a progress page). Each is pinned here three ways: the answer is the one the earlier code gave
(equivalence), nothing is missed or done twice (the queue, the progress socket), and the number of requests and bytes
stays inside a budget, so the next costly read fails a test instead of a month.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time
from datetime import timedelta

import httpx
import pytest

from csg import api, db, db_usage, diagnostics, jobs, worker
from csg.db import utcnow
from csg.discovery.research import is_field_level_enrichment_reason, operational_stage_failures
from pg_fake import FakeConn


def _wire_bytes(rows) -> int:
    return len(json.dumps(rows, default=str))


class CountingConn(FakeConn):
    """Counts requests and answered bytes, like the bill does."""

    def __init__(self, **kw):
        super().__init__(strict_columns=True, **kw)
        self.requests, self.bytes = 0, 0

    def select(self, table, **params):
        rows = super().select(table, **params)
        self.requests += 1
        self.bytes += _wire_bytes(rows)
        return rows


# --- the run list ---------------------------------------------------------------------------------------------

def _reference_stalled(conn, run_id):
    """`stalled_companies` as it was before it stopped downloading every checkpoint payload."""
    found = conn.select("agent_jobs", run_id=f"eq.{run_id}", order="created_at.desc", limit=1000)
    latest = {}
    for job in found:
        for checkpoint in conn.select("agent_job_checkpoints", job_id=f"eq.{job['job_id']}", order="updated_at.desc"):
            key = checkpoint["checkpoint_key"]
            if key.startswith("enrich:"):
                latest.setdefault(key.removeprefix("enrich:"), (checkpoint, job.get("status", "")))
    failed = []
    for domain, (checkpoint, job_status) in latest.items():
        status, payload = checkpoint.get("status"), checkpoint.get("payload") or {}
        reason = payload.get("reason")
        operational = (bool(reason) and not is_field_level_enrichment_reason(reason)) or bool(
            operational_stage_failures((payload.get("company") or {}).get("research_outcomes")))
        completeness = payload.get("completeness") or {}
        counts = completeness.get("counts") or {}
        verified = counts.get("verified", -1)
        if verified == 0:
            verified = counts.get("model_reported", 0)
        zero = (status == "done" and not reason and verified == 0
                and completeness.get("status", "") in {"needs_review", "research_incomplete", "partial"})
        if (status == "queued" or (status == "failed" and (operational or not reason))
                or (status == "done" and operational)
                or (status == "started" and job_status in {"done", "error", "cancelled"}) or zero):
            failed.append(domain)
    return sorted(failed)


_REASONS = (None, "", "timeout", "quota_exhausted", "no_usable_fields", "missing_fields")
_COMPLETENESS = (
    None, {}, {"status": "complete", "counts": {"verified": 4}}, {"status": "partial", "counts": {"verified": 0}},
    {"status": "needs_review", "counts": {"verified": 0, "model_reported": 3}}, {"status": "partial"},
)
_STAGES = (None, [], [{"stage": "identity", "reason": None, "calls": 1}],
           [{"stage": "identity", "reason": "timeout", "calls": 1, "status": "failed"}])


def _payload(reason, completeness, stages, filler=""):
    company = {"domain": "x", "filler": filler}
    if stages is not None:
        company["research_outcomes"] = {"_metrics": {"stage_metrics": stages}}
    return {"company": company, "reason": reason, "completeness": completeness}


def _every_branch(conn):
    """One company per combination of what decides `stalled`, spread over runs whose jobs ended differently."""
    combos = list(itertools.product(("queued", "started", "failed", "done"), _REASONS, _COMPLETENESS, _STAGES))
    runs = []
    for job_status in ("running", "done", "error", "cancelled", "pending"):
        run = f"run-{job_status}"
        runs.append(run)
        conn.add("agent_jobs", {"job_id": f"job-{job_status}", "run_id": run, "status": job_status,
                                "created_at": "2026-12-01T00:00:00"})
        conn.add("agent_job_checkpoints", *(
            {"job_id": f"job-{job_status}", "checkpoint_key": f"enrich:c{i}.com", "status": status,
             "updated_at": f"2026-12-01T00:{i % 60:02d}:00", "payload": _payload(reason, completeness, stages)}
            for i, (status, reason, completeness, stages) in enumerate(combos)))
    return runs, len(combos)


def test_a_run_is_stalled_exactly_when_it_was_before_in_every_combination():
    conn = CountingConn()
    runs, combos = _every_branch(conn)
    batched = db.stalled_by_run(conn, runs)
    for run in runs:
        expected = _reference_stalled(conn, run)
        assert 0 < len(expected) < combos
        assert batched[run] == expected == db.stalled_companies(conn, run)


def test_the_newest_attempt_still_decides_and_other_checkpoints_never_count():
    conn = CountingConn()
    conn.add("agent_jobs",
             {"job_id": "old", "run_id": "r", "status": "error", "created_at": "2026-12-01T00:00:00"},
             {"job_id": "new", "run_id": "r", "status": "done", "created_at": "2026-12-02T00:00:00"})
    good = _payload(None, {"status": "complete", "counts": {"verified": 3}}, [])
    conn.add("agent_job_checkpoints",
             {"job_id": "old", "checkpoint_key": "enrich:fixed.com", "status": "failed", "payload": _payload("timeout", {}, [])},
             {"job_id": "new", "checkpoint_key": "enrich:fixed.com", "status": "done", "payload": good},
             {"job_id": "old", "checkpoint_key": "enrich:broken.com", "status": "done", "payload": good},
             {"job_id": "new", "checkpoint_key": "enrich:broken.com", "status": "queued", "payload": {}},
             {"job_id": "new", "checkpoint_key": "reply:broken.com", "status": "queued", "payload": {}},
             {"job_id": "new", "checkpoint_key": "site:other.com", "status": "failed", "payload": {}})
    assert db.stalled_companies(conn, "r") == db.stalled_by_run(conn, ["r"])["r"] == ["broken.com"]


def test_a_database_that_refuses_the_projection_is_still_answered():
    class NoJsonPath(CountingConn):
        def select(self, table, **params):
            if "->" in params.get("select", ""):
                raise db.SupabaseError("400: cannot project")
            return super().select(table, **params)

    conn = NoJsonPath()
    runs, _ = _every_branch(conn)
    assert db.stalled_by_run(conn, runs) == {run: _reference_stalled(conn, run) for run in runs}


def test_many_checkpoints_are_read_past_the_servers_row_cap():
    conn = CountingConn(row_cap=1000)
    conn.add("agent_jobs", {"job_id": "j", "run_id": "r", "status": "done", "created_at": "2026-12-01"})
    conn.add("agent_job_checkpoints", *({"job_id": "j", "checkpoint_key": f"enrich:c{i:05d}.com", "status": "queued",
                                         "payload": {}} for i in range(2300)))
    assert len(db.stalled_by_run(conn, ["r"])["r"]) == len(db.stalled_companies(conn, "r")) == 2300


def test_the_run_list_stays_inside_its_budget(monkeypatch):
    """Five runs of 27 companies as measured in production: 50-130 KB payloads, over a thousand checkpoints."""
    conn = CountingConn()
    filler = "x" * 50_000
    for r in range(5):
        conn.add("runs", {"run_id": f"run-{r}", "started_at": f"2026-12-0{r + 1}T00:00:00", "label": "L"})
        conn.add("agent_jobs", {"job_id": f"job-{r}", "run_id": f"run-{r}", "status": "done",
                                "created_at": "2026-12-01", "result": {"big": filler}})
        for c in range(27):
            for kind, count in (("enrich", 1), ("site", 1), ("reply", 6)):
                conn.add("agent_job_checkpoints", *({
                    "job_id": f"job-{r}", "checkpoint_key": f"{kind}:c{c}.com{f':{n}' if n else ''}", "status": "done",
                    "payload": _payload(None, {"status": "complete", "counts": {"verified": 9}},
                                        [{"stage": "identity", "reason": None}], filler)} for n in range(count)))
        conn.add("qualification_attempts", {"run_id": f"run-{r}", "domain": "c1.com", "status": "failed",
                                            "error_reason": "rate_limited", "error_detail": filler})
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    rows = api.list_runs()
    assert [r["run_id"] for r in rows] == [f"run-{r}" for r in range(4, -1, -1)]
    assert all(r["qualification_failure_reasons"] == {"rate_limited": 1} and r["stalled_count"] == 0 for r in rows)
    assert conn.requests <= 8
    assert conn.bytes < 110_000             # it was about 60 MB of JSON; mostly repeated keys, so far less when compressed


# --- the worker's queue ---------------------------------------------------------------------------------------

def _job(job_id, status, **kw):
    now = utcnow()
    past, future = (now - timedelta(minutes=5)).isoformat(), (now + timedelta(minutes=5)).isoformat()
    row = {"job_id": job_id, "kind": "discover", "status": status, "created_at": past, "updated_at": past,
           "lease_until": None, "quota_blocked_until": None}
    return {**row, **{k: {"past": past, "future": future}.get(v, v) for k, v in kw.items()}}


def test_one_request_finds_every_kind_of_waiting_job_and_nothing_else():
    conn = CountingConn()
    conn.add("agent_jobs",
             _job("unblocked", "quota_blocked", quota_blocked_until="past"),
             _job("crashed", "running", lease_until="past"),
             _job("waiting-2", "pending", created_at="2026-12-02"), _job("waiting-1", "pending", created_at="2026-12-01"),
             _job("delayed-retry", "pending", updated_at="future"),
             _job("working", "running", lease_until="future"),
             _job("still-blocked", "quota_blocked", quota_blocked_until="future"),
             _job("reserving", "reserving"), _job("finished", "done"), _job("cancelled", "cancelled"))
    assert [r["job_id"] for r in jobs.recoverable(conn)] == ["waiting-1", "waiting-2", "crashed", "unblocked"]
    assert conn.requests == 1


def test_the_poll_is_quick_after_work_and_slow_when_idle(monkeypatch):
    monkeypatch.setattr(worker, "POLL_INTERVAL_SECONDS", 5.0)
    monkeypatch.setattr(worker, "IDLE_POLL_INTERVAL_SECONDS", 30.0)
    monkeypatch.setattr(worker, "IDLE_AFTER_SECONDS", 120.0)
    assert worker._poll_delay(last_activity=1000.0, now=1000.0) == 5.0
    assert worker._poll_delay(last_activity=1000.0, now=1119.0) == 5.0
    assert worker._poll_delay(last_activity=1000.0, now=1121.0) == 30.0
    monkeypatch.setattr(worker, "IDLE_POLL_INTERVAL_SECONDS", 1.0)      # a mistaken setting never polls faster
    assert worker._poll_delay(last_activity=0.0, now=9999.0) == 5.0


def test_an_idle_worker_stays_inside_its_daily_budget():
    day, clock, scans = 86_400.0, 0.0, 0
    while clock < day:
        scans += 1
        clock += worker._poll_delay(0.0, clock)
    assert scans <= 3_000                  # it was 51,840 requests a day


def _run_loop(monkeypatch, scan, until, dispatch=lambda row: None):
    """Run the loop until ``until()`` holds, then stop it. A fixed run time would race a busy machine."""
    monkeypatch.setattr(worker, "WORKER_ENABLED", True)
    monkeypatch.setattr(worker, "_STOP", threading.Event())
    monkeypatch.setattr(worker, "_recoverable_rows", scan)
    monkeypatch.setattr(worker, "_dispatch", dispatch)

    async def main():
        task = asyncio.create_task(worker._worker_loop())
        deadline = time.monotonic() + 20
        while not until() and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        worker._STOP.set()
        await asyncio.wait_for(task, timeout=10)

    asyncio.run(main())


def test_work_resets_an_idle_worker_to_the_short_interval(monkeypatch):
    monkeypatch.setattr(worker, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(worker, "IDLE_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(worker, "IDLE_AFTER_SECONDS", 0.0)
    delays, done, queue = [], [], [[], [{"job_id": "a"}], []]
    original = worker._poll_delay
    monkeypatch.setattr(worker, "_poll_delay", lambda last, now: delays.append(last) or original(last, now))
    _run_loop(monkeypatch, lambda: queue.pop(0) if queue else [],
              until=lambda: len(delays) >= 2, dispatch=lambda row: done.append(row["job_id"]))
    assert done == ["a"]
    assert delays[0] < delays[1]           # the finished job became the latest activity


def test_a_long_idle_wait_does_not_hold_up_shutdown(monkeypatch):
    monkeypatch.setattr(worker, "POLL_INTERVAL_SECONDS", 600.0)
    waits, original = [], worker._wait
    monkeypatch.setattr(worker, "_wait", lambda s: waits.append(s) or original(s))
    _run_loop(monkeypatch, lambda: [], until=lambda: waits)
    assert waits == [600.0]                # it was inside the ten-minute wait; wait_for(10 s) above is the assertion


def test_the_scan_reuses_one_client_and_replaces_it_after_a_failure(monkeypatch):
    opened, fail = [], []

    class Conn:
        def __init__(self): opened.append(self); self.closed = False
        def close(self): self.closed = True

    def scan(_conn):
        if fail:
            raise db.SupabaseError("503")
        return []

    monkeypatch.setattr(worker, "_SCAN_CONN", None)
    monkeypatch.setattr(worker.db, "connect", Conn)
    monkeypatch.setattr(worker.jobs, "recoverable", scan)
    worker._recoverable_rows(), worker._recoverable_rows()
    assert len(opened) == 1
    fail.append(True)
    with pytest.raises(db.SupabaseError):
        worker._recoverable_rows()
    assert opened[0].closed
    fail.clear()
    worker._recoverable_rows()
    assert len(opened) == 2
    worker._close_scan_conn()


@pytest.fixture
def ready_worker(monkeypatch):
    checks = []
    monkeypatch.setattr(worker, "_STARTED", True)
    monkeypatch.setattr(worker, "_STOP", threading.Event())
    monkeypatch.setattr(worker, "WORKER_ENABLED", True)
    monkeypatch.setattr(worker, "_LAST_SCAN_OK", None)
    monkeypatch.setattr(worker, "_LAST_SCHEDULER_OK", None)
    monkeypatch.setattr(worker.gemini_queue, "uses_shared_scheduler", lambda: True)
    monkeypatch.setattr(worker.gemini_queue, "scheduler_status", lambda: checks.append(1))
    clock = [10_000.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    return checks, clock


def test_readiness_asks_the_database_first_and_then_reuses_recent_answers(monkeypatch, ready_worker):
    checks, clock = ready_worker
    monkeypatch.setattr(worker, "_LAST_SCAN_OK", clock[0])
    worker.readyz()
    assert len(checks) == 1                 # a scan alone never proves the scheduler is there
    for _ in range(86_400 // 10):           # a day of probes every 10 s, scanning every 30 s
        clock[0] += 10
        monkeypatch.setattr(worker, "_LAST_SCAN_OK", clock[0] - clock[0] % 30)
        assert worker.readyz() == {"status": "ready"}
    assert len(checks) <= 100               # it was 8,640 checks (two requests each) a day


def test_a_scheduler_that_stops_answering_is_reported_within_the_evidence_window(monkeypatch, ready_worker):
    _checks, clock = ready_worker
    worker.readyz()

    def offline():
        raise worker.gemini_queue.GeminiQueueUnavailable("offline")

    monkeypatch.setattr(worker.gemini_queue, "scheduler_status", offline)
    clock[0] += worker.READY_EVIDENCE_SECONDS + 1
    with pytest.raises(Exception) as caught:
        worker.readyz()
    assert caught.value.status_code == 503


def test_a_failed_scan_makes_readiness_ask_for_itself_at_once(monkeypatch):
    monkeypatch.setattr(worker, "_LAST_SCHEDULER_OK", 1.0)
    monkeypatch.setattr(worker, "_LAST_SCAN_OK", 1.0)
    monkeypatch.setattr(worker, "POLL_INTERVAL_SECONDS", 0.01)

    def broken():
        raise db.SupabaseError("503")

    _run_loop(monkeypatch, broken, until=lambda: worker._LAST_SCAN_OK is None)
    assert worker._LAST_SCAN_OK is None and worker._LAST_SCHEDULER_OK is None


# --- job progress ---------------------------------------------------------------------------------------------

class Socket:
    def __init__(self, on_send=lambda n: None):
        self.sent, self.on_send = [], on_send

    async def accept(self): ...

    async def send_text(self, text):
        self.sent.append(json.loads(text))
        self.on_send(len(self.sent))


@pytest.fixture
def progress(monkeypatch):
    conn = CountingConn()
    conn.add("agent_jobs", {"job_id": "j", "kind": "discover", "run_id": "r", "status": "running", "done": 1, "total": 9,
                            "updated_at": "2026-12-25T10:00:00", "worker_id": "w", "lease_until": None})
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    monkeypatch.setattr(api, "_WS_CHECK_SECONDS", 0.02)
    monkeypatch.setattr(api, "_WS_HEARTBEAT_SECONDS", 0.1)
    monkeypatch.setattr(api, "_JOB_VIEWS", {})
    row = conn.tables["agent_jobs"][0]

    def change(**fields):
        row.update(fields, updated_at=fields.get("updated_at") or utcnow().isoformat())

    return conn, change


def _full_reads(conn):
    return [p for t, p in conn.selects if t == "agent_jobs" and p["select"] == "*"]


def test_reading_a_jobs_status_writes_nothing_to_the_database(monkeypatch, progress):
    written = []
    monkeypatch.setattr(diagnostics, "_write_event", written.append)
    assert api.job_status("j")["done"] == 1
    assert not written


def test_an_unchanged_job_is_checked_lightly_and_repeated_as_a_heartbeat(progress):
    conn, change = progress
    socket = Socket(lambda n: change(status="done", done=9) if n == 3 else None)
    asyncio.run(asyncio.wait_for(api.job_progress_ws(socket, "j"), timeout=5))
    assert [s["status"] for s in socket.sent] == ["running", "running", "running", "done"]
    assert socket.sent[0] == socket.sent[1] == socket.sent[2]
    assert len(_full_reads(conn)) == 2      # the first look and the change; every other look was two columns
    assert api._JOB_VIEWS == {}


def test_every_change_reaches_every_viewer_and_viewers_share_the_reads(progress):
    conn, change = progress

    async def main():
        sockets = [Socket() for _ in range(5)]
        tasks = [asyncio.create_task(api.job_progress_ws(s, "j")) for s in sockets]

        async def all_have(done):       # a fixed pause would race the poll on a busy machine
            while not all(s.sent and s.sent[-1]["done"] == done for s in sockets):
                await asyncio.sleep(0.005)

        for seen, done in ((1, 2), (2, 3), (3, 4)):
            await asyncio.wait_for(all_have(seen), timeout=20)
            change(done=done)
        await asyncio.wait_for(all_have(4), timeout=20)
        change(status="done", done=9)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        return sockets

    sockets = asyncio.run(main())
    for socket in sockets:
        assert list(dict.fromkeys(s["done"] for s in socket.sent)) == [1, 2, 3, 4, 9]
        assert socket.sent[-1]["status"] == "done"
    assert len(_full_reads(conn)) == 5      # one per state, not one per viewer


def test_a_light_check_that_fails_reads_the_whole_row_instead_of_assuming(monkeypatch, progress):
    _conn, change = progress

    def broken(*_a):
        raise db.SupabaseError("500")

    monkeypatch.setattr(api.jobs, "peek", broken)
    socket = Socket(lambda n: change(status="error", error="x") if n == 1 else None)
    asyncio.run(asyncio.wait_for(api.job_progress_ws(socket, "j"), timeout=5))
    assert socket.sent[-1]["status"] == "error"


def test_every_job_write_moves_the_column_the_light_check_reads():
    """`peek` is only sound because no writer changes a job without stamping updated_at."""
    seen = []

    class Conn:
        def update_returning(self, table, data, **filters):
            seen.append(data)
            return [{"job_id": "j"}]

    conn = Conn()
    jobs.claim(conn, "j", "w"), jobs.cancel(conn, "j"), jobs.requeue(conn, "j", "w", delay_seconds=5)
    jobs.update(conn, "j", "w", done=3), jobs.resume_quota_blocked(conn, "j"), jobs.resume_all_quota_blocked(conn)
    assert len(seen) == 6 and all(d["updated_at"] for d in seen)


# --- what goes over the wire ----------------------------------------------------------------------------------

@pytest.fixture
def wire(monkeypatch):
    requests = []

    def answer(request):
        requests.append(request)
        minimal = "return=minimal" in request.headers.get("prefer", "")
        return httpx.Response(201 if request.method == "POST" else 200, content=b"" if minimal else b'[{"job_id":"j"}]')

    monkeypatch.setattr(db_usage, "METER", db_usage.Meter())
    conn = db.SupabaseConn("https://db.example", "sb_test")
    conn._client = httpx.Client(base_url=conn.base, transport=httpx.MockTransport(answer))
    yield conn, requests
    conn.close()


def test_saving_does_not_send_the_saved_rows_back(wire):
    conn, requests = wire
    conn.upsert("companies", [{"domain": "a.com"}], on_conflict="domain")
    conn.update("runs", {"label": "x"}, run_id="eq.r")
    assert [r.headers["prefer"] for r in requests] == ["resolution=merge-duplicates,return=minimal", "return=minimal"]


def test_a_claim_learns_which_row_it_won_and_nothing_more(wire):
    conn, requests = wire
    assert jobs.claim(conn, "j", "w") is True
    assert requests[0].url.params["select"] == "job_id" and requests[0].url.params["status"] == "eq.pending"
    assert requests[0].headers["prefer"] == "return=representation"
    assert conn.insert_if_absent("agent_jobs", [{"job_id": "j"}], "job_id") == [{"job_id": "j"}]
    assert "return=representation" in requests[1].headers["prefer"]


# --- monitoring -----------------------------------------------------------------------------------------------

def test_every_request_is_counted_per_table_failures_included(wire):
    conn, _requests = wire
    conn.select("companies", domain="eq.a.com")
    conn.select("companies", domain="eq.b.com")
    conn.rpc("save_agent_job_checkpoint", {})
    conn._client = httpx.Client(base_url=conn.base, transport=httpx.MockTransport(lambda r: httpx.Response(500, text="no")))
    with pytest.raises(db.SupabaseError):
        conn.select("scores")
    snap = db_usage.snapshot()
    assert {t["table"]: t["requests"] for t in snap["tables"]} == {
        "companies": 2, "rpc/save_agent_job_checkpoint": 1, "scores": 1}
    assert snap["requests"] == 4 and snap["bytes"] > 4 * len('[{"job_id":"j"}]') - 20
    assert snap["projected_month"] is None and snap["level"] == "unknown"      # just started: no projection yet


def test_counting_can_never_break_the_request_it_counts(monkeypatch, wire):
    conn, _ = wire

    def broken(*_a):
        raise RuntimeError("meter")

    monkeypatch.setattr(db_usage.METER, "record", broken)
    assert conn.select("companies") == [{"job_id": "j"}]


@pytest.mark.parametrize("bytes_per_hour, expected", [
    (1_000_000, "ok"), (4_500_000, "warn"), (6_000_000, "alert")])
def test_the_projection_warns_at_60_and_80_percent(bytes_per_hour, expected, capsys):
    clock = [0.0]
    meter = db_usage.Meter(clock=lambda: clock[0])
    meter.record("companies", bytes_per_hour)
    assert meter.snapshot()["level"] == "unknown"
    clock[0] = 3600.0
    meter.record("companies", 0)
    snap = meter.snapshot()
    assert snap["projected_month"]["egress_bytes"] == bytes_per_hour * 720 and snap["level"] == expected
    line = json.loads(capsys.readouterr().err.strip())               # one summary line an hour, on the server log
    assert line["message"] == "supabase_usage" and line["severity"] == ("INFO" if expected == "ok" else "WARNING")


def test_counting_from_many_threads_loses_nothing():
    meter = db_usage.Meter()
    threads = [threading.Thread(target=lambda: [meter.record("t", 10) for _ in range(500)]) for _ in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert (meter.snapshot()["requests"], meter.snapshot()["bytes"]) == (4000, 40_000)


def test_the_usage_page_counts_every_recorded_call_not_the_first_thousand(monkeypatch):
    conn = CountingConn(row_cap=1000)
    conn.add("api_usage", *({"id": f"{i:06d}", "created_at": f"2026-12-{1 + i % 20:02d}T00:00:00", "provider": "gemini",
                             "success": i % 10 != 0, "error_kind": None, "retry_count": 0, "total_tokens": 1,
                             "latency_ms": 5, "error_details": {"x": "y" * 500}} for i in range(3456)))
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    gemini = api.get_usage()["providers"]["gemini"]
    assert (gemini["requests"], gemini["failures"], gemini["total_tokens"]) == (3456, 346, 3456)
    assert sum(d["requests"] for d in gemini["daily"]) == 3456
    since = api.get_usage(since="2026-12-11T00:00:00")["providers"]["gemini"]["requests"]
    assert since == sum(1 for i in range(3456) if 1 + i % 20 >= 11)


def test_an_attempt_with_more_stages_than_the_light_read_covers_is_read_in_full():
    """The stages come by position; a failure recorded beyond the last position must not be missed."""
    conn = CountingConn()
    complete = {"status": "complete", "counts": {"verified": 3}}
    fine = [{"stage": f"s{i}", "reason": None} for i in range(db._STAGE_SLOTS)]
    conn.add("agent_jobs", {"job_id": "j", "run_id": "r", "status": "done", "created_at": "2026-12-01"})
    for name, stages in {"late.com": [*fine, {"stage": "x", "reason": None}, {"stage": "y", "reason": "timeout"}],
                         "last.com": [*fine[:-1], {"stage": "x", "reason": "timeout"}],
                         "fine.com": [*fine, {"stage": "x", "reason": None}], "exact.com": fine}.items():
        conn.add("agent_job_checkpoints", {"job_id": "j", "checkpoint_key": f"enrich:{name}", "status": "done",
                                           "updated_at": "2026-12-01T00:00:00", "payload": _payload(None, complete, stages)})
    assert db.stalled_by_run(conn, ["r"])["r"] == _reference_stalled(conn, "r") == ["last.com", "late.com"]


# --- AI usage monitoring reads stay inside their budget -----------------------

class _UsageCountingConn:
    """A minimal conn that counts selects and understands exactly the filters the
    usage readers use (and=(...), eq., order, limit). It never OFFSET-scans, so a
    test can prove the log pages by keyset, not by page offset."""

    def __init__(self, rows):
        self._rows = rows
        self.requests = 0
        self.bytes = 0
        self.saw_offset = False

    def close(self):
        pass

    def select(self, table, **params):
        self.requests += 1
        if "offset" in params and params["offset"]:
            self.saw_offset = True
        rows = list(self._rows)
        def _cmp(a, b):
            try:
                return float(a), float(b)
            except (TypeError, ValueError):
                return str(a), str(b)

        def _apply(rows, col, op, val):
            if op == "eq":
                return [r for r in rows if str(r.get(col)) == val]
            kept = []
            for r in rows:
                lv, rv = _cmp(r.get(col), val)
                if (op == "gt" and lv > rv) or (op == "lt" and lv < rv) or (op == "gte" and lv >= rv):
                    kept.append(r)
            return kept

        # Apply the and=(cond,cond) keyset/window conditions we actually emit.
        cond = params.get("and")
        if cond:
            for part in cond.strip("()").split(","):
                col, op, val = part.split(".", 2)
                rows = _apply(rows, col, op, val)
        for col in ("provider", "agent", "stage", "model", "domain", "run_id", "campaign_id", "id", "created_at"):
            if col in params:
                op, _, want = params[col].partition(".")
                rows = _apply(rows, col, op, want)
        order = params.get("order", "")
        if order.startswith("id."):
            rows.sort(key=lambda r: r["id"], reverse=order.endswith("desc"))
        limit = int(params.get("limit", len(rows)))
        rows = rows[:limit]
        self.bytes += len(json.dumps(rows, default=str))
        return rows


def _usage_rows(n):
    return [{"id": i, "provider": "gemini", "created_at": f"2026-12-20T00:00:{i % 60:02d}+00:00",
             "stage": "enrich", "agent": "research", "model": "gemini-3.8-flash",
             "est_cost_usd": 0.001, "total_tokens": 100} for i in range(1, n + 1)]


def test_usage_log_pages_by_keyset_never_offset():
    conn = _UsageCountingConn(_usage_rows(250))
    first = db.api_usage_log_page(conn, limit=100)
    assert len(first) == 100
    assert first[0]["id"] == 250 and first[-1]["id"] == 151  # newest first
    nxt = db.api_usage_log_page(conn, limit=100, before_id=first[-1]["id"])
    assert nxt[0]["id"] == 150
    assert conn.saw_offset is False          # keyset, never OFFSET on a growing table
    assert conn.requests == 2                # one request per page, bounded


def test_usage_between_pages_to_completeness():
    conn = _UsageCountingConn(_usage_rows(10))
    rows = db.api_usage_between(conn, None, None)
    assert len(rows) == 10
    # Keyset paging reads one page then one empty confirm -- bounded, never the
    # server's 1000-row cut masquerading as "all rows".
    assert conn.requests == 2
    assert conn.saw_offset is False
