"""Dedicated long-lived worker service for durable Research jobs."""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException

from . import db, db_usage, jobs
from . import api as research_api
from . import gemini_queue
from .diagnostics import DEFAULT_WORKER_VERSION, log_event, worker_version

logger = logging.getLogger("csg.worker")
# How often the queue is asked for work. Every scan is a database request, so an idle worker asks less often: at the
# short interval while there is (or has just been) work, at the idle one after IDLE_AFTER_SECONDS without any.
POLL_INTERVAL_SECONDS = float(os.environ.get("RESEARCH_WORKER_POLL_SECONDS", "5"))
IDLE_POLL_INTERVAL_SECONDS = float(os.environ.get("RESEARCH_WORKER_IDLE_POLL_SECONDS", "30"))
IDLE_AFTER_SECONDS = float(os.environ.get("RESEARCH_WORKER_IDLE_AFTER_SECONDS", "120"))
# /readyz is probed every few seconds. A database answer this recent is still an answer; an older one is asked again.
READY_EVIDENCE_SECONDS = 90.0
# A queue scan proves the database answers but not that the Gemini scheduler's own row is there, so that is still
# checked now and then even while scans succeed.
SCHEDULER_RECHECK_SECONDS = 900.0
WORKER_ENABLED = os.environ.get("RESEARCH_WORKER_ENABLED", "true").lower() not in {"0", "false", "no"}
WORKER_IMPLEMENTATION = DEFAULT_WORKER_VERSION
_WORKER_ID = jobs.worker_id()
_STOP = threading.Event()
_STARTED = False
_ACTIVE_JOB_ID: str | None = None
_ACTIVE_JOB: research_api.Job | None = None
# Cloud Run kills a container 10 seconds after asking it to stop. A job that does not end by itself in this time is
# handed back, so that the next worker takes it at once.
SHUTDOWN_GRACE_SECONDS = 4.0
# One endless step (a text pattern on an awkward page) stops every thread of this process, the heartbeat too, and nothing
# in Python can interrupt it. After this long without any thread having run, the process prints where it stands and ends,
# so that a new worker goes on without the company it was stuck on. Shorter than a job's lease; 0 switches it off.
FREEZE_SECONDS = float(os.environ.get("RESEARCH_WORKER_FREEZE_SECONDS", "180"))
_LAST_SCAN_AT: str | None = None
_SCAN_CONN: Any = None                       # one client for every scan, dropped after a failure
_LAST_SCAN_OK: float | None = None           # time.monotonic() of the last scan that got an answer
_LAST_SCHEDULER_OK: float | None = None      # ... and of the last successful scheduler check


def _close_scan_conn() -> None:
    global _SCAN_CONN
    conn, _SCAN_CONN = _SCAN_CONN, None
    if conn is not None:
        conn.close()


def _recoverable_rows() -> list[dict[str, Any]]:
    global _SCAN_CONN
    if _SCAN_CONN is None:
        _SCAN_CONN = db.connect()
    try:
        return jobs.recoverable(_SCAN_CONN)
    except Exception:
        _close_scan_conn()
        raise


def _poll_delay(last_activity: float, now: float) -> float:
    """Seconds until the next scan. Never shorter than the working interval, even if the idle one is set below it."""
    if now - last_activity < IDLE_AFTER_SECONDS:
        return POLL_INTERVAL_SECONDS
    return max(POLL_INTERVAL_SECONDS, IDLE_POLL_INTERVAL_SECONDS)


async def _wait(seconds: float) -> None:
    """Sleep, but notice a shutdown within a second: a long idle wait must not hold up the container's stop."""
    deadline = time.monotonic() + seconds
    while not _STOP.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(1.0, remaining))


def _dispatch(row: dict[str, Any]) -> None:
    """Run one persisted request; each runner performs the atomic claim."""
    global _ACTIVE_JOB_ID, _ACTIVE_JOB
    job_id = row["job_id"]
    payload = row.get("request_payload") or {}
    job = research_api.Job(
        job_id=job_id,
        kind=row["kind"],
        run_id=row.get("run_id"),
        status=row.get("status", "pending"),
        done=row.get("done", 0),
        total=row.get("total", 0),
        current_domain=row.get("current_domain"),
        result=row.get("result"),
        error=row.get("error"),
    )
    if row["kind"] == "discover" and not payload.get("domains") and not job.run_id:
        job.run_id = jobs.new_run_id()

    if row["kind"] == "discover" and payload.get("domains"):
        runner = research_api._run_resume_job
        args = (job, row.get("run_id") or payload["run_id"], payload["domains"])
    elif row["kind"] == "discover":
        runner = research_api._run_discover_job
        args = (job, research_api.DiscoverRequest.model_validate(payload))
    elif row["kind"] == "qualify" and "tiers" in payload:
        runner = research_api._run_qualify_job
        request = research_api.QualifyRequest.model_validate(payload)
        if row.get("status") in ("running", "quota_blocked"):
            request.force = False
        args = (job, row["run_id"], request)
    elif row["kind"] == "qualify":
        runner = research_api._run_qualify_retry_job
        args = (job, row["run_id"])
    elif row["kind"] == "advance":
        runner = research_api._run_advance_job
        args = (job, row["run_id"], research_api.AdvanceRequest.model_validate(payload))
    elif row["kind"] == "contacts":
        runner = research_api._run_contacts_job
        request = research_api.ContactsRequest.model_validate(payload)
        if row.get("status") == "running":
            request.force = False
        args = (job, row["run_id"], request)
    else:
        log_event("worker_unsupported_job", job_id=job_id, kind=row.get("kind"), worker_id=_WORKER_ID)
        return

    _ACTIVE_JOB_ID, _ACTIVE_JOB = job_id, job
    log_event(
        "worker_dispatch",
        job_id=job_id,
        kind=row["kind"],
        worker_id=_WORKER_ID,
        prior_worker_id=row.get("worker_id"),
        prior_status=row.get("status"),
        prior_lease_until=row.get("lease_until"),
    )
    try:
        runner(*args)
    finally:
        _ACTIVE_JOB_ID = _ACTIVE_JOB = None


async def _worker_loop() -> None:
    global _LAST_SCAN_AT, _LAST_SCAN_OK, _LAST_SCHEDULER_OK
    if not WORKER_ENABLED:
        log_event("worker_disabled", worker_id=_WORKER_ID)
        return
    log_event("worker_started", worker_id=_WORKER_ID, poll_interval_seconds=POLL_INTERVAL_SECONDS,
              idle_poll_interval_seconds=IDLE_POLL_INTERVAL_SECONDS)
    last_activity = time.monotonic()
    while not _STOP.is_set():
        try:
            rows = await asyncio.to_thread(_recoverable_rows)
            _LAST_SCAN_AT = datetime.now(timezone.utc).isoformat()
            _LAST_SCAN_OK = time.monotonic()
            for row in rows:
                if _STOP.is_set():
                    break
                try:
                    await asyncio.to_thread(_dispatch, row)
                finally:
                    last_activity = time.monotonic()
        except Exception:
            _LAST_SCAN_OK = _LAST_SCHEDULER_OK = None   # readiness must ask for itself, not lean on an earlier answer
            logger.exception("Research worker scan failed")
            log_event("worker_scan_error", worker_id=_WORKER_ID)
        await _wait(_poll_delay(last_activity, time.monotonic()))
    _close_scan_conn()
    log_event("worker_stopping", worker_id=_WORKER_ID, active_job_id=_ACTIVE_JOB_ID)


async def _hand_back_active_job() -> None:
    job = _ACTIVE_JOB
    if job is None:
        return
    try:
        await asyncio.to_thread(research_api.hand_back, job)
    except Exception:       # the lease then runs out by itself
        logger.exception("Research job %s could not be handed back", job.job_id)


def _end_if_frozen(stop: threading.Event) -> None:
    """Keep putting off the end of the process. The countdown is not a Python thread, so a frozen one cannot stop it."""
    try:
        while not stop.is_set():
            faulthandler.dump_traceback_later(FREEZE_SECONDS, exit=True)
            stop.wait(min(10.0, FREEZE_SECONDS / 4))
    except (OSError, RuntimeError, ValueError):       # no real stderr to write to
        logger.warning("the worker cannot watch itself for freezing")
    finally:
        faulthandler.cancel_dump_traceback_later()


@asynccontextmanager
async def _lifespan(_: FastAPI):
    global _STARTED, _LAST_SCAN_OK, _LAST_SCHEDULER_OK
    _STOP.clear()
    _LAST_SCAN_OK = _LAST_SCHEDULER_OK = None
    _STARTED = True
    task = asyncio.create_task(_worker_loop())
    awake = threading.Event()
    guard = threading.Thread(target=_end_if_frozen, args=(awake,), name="freeze-guard", daemon=True)
    if WORKER_ENABLED and FREEZE_SECONDS > 0:
        guard.start()
    try:
        yield
    finally:
        _STOP.set()
        done, _pending = await asyncio.wait({task}, timeout=SHUTDOWN_GRACE_SECONDS)
        if not done:
            await _hand_back_active_job()
        await task
        awake.set()
        if guard.ident:
            guard.join(5)
        _STARTED = False


app = FastAPI(title="CSG Research Worker", lifespan=_lifespan)


@app.get("/healthz")
@app.get("/livez")
def healthz() -> dict[str, Any]:
    """Liveness probe.

    Also served at /livez because Cloud Run's front end reserves the exact
    path /healthz and returns 404 before the request reaches the container.
    """
    return {
        "status": "ok",
        "worker_enabled": WORKER_ENABLED,
        "worker_id": _WORKER_ID,
        "worker_version": worker_version(),
        "worker_implementation": WORKER_IMPLEMENTATION,
        "gemini_queue_backend": (
            "shared_supabase" if gemini_queue.uses_shared_scheduler() else "process_local"
        ),
        "active_job_id": _ACTIVE_JOB_ID,
        "last_scan_at": _LAST_SCAN_AT,
        "database_usage": {k: v for k, v in db_usage.snapshot().items() if k != "tables"},
    }


def _recently_confirmed(now: float) -> bool:
    """The database answered within READY_EVIDENCE_SECONDS (a scan or a check), and the scheduler itself was seen
    within SCHEDULER_RECHECK_SECONDS. Nothing is assumed before the first real check."""
    if _LAST_SCHEDULER_OK is None or now - _LAST_SCHEDULER_OK > SCHEDULER_RECHECK_SECONDS:
        return False
    return now - max(_LAST_SCHEDULER_OK, _LAST_SCAN_OK or 0.0) <= READY_EVIDENCE_SECONDS


@app.get("/readyz")
def readyz() -> dict[str, str]:
    global _LAST_SCHEDULER_OK
    if not _STARTED or _STOP.is_set():
        raise HTTPException(status_code=503, detail="worker is not ready")
    if WORKER_ENABLED:
        if not gemini_queue.uses_shared_scheduler():
            raise HTTPException(status_code=503, detail="shared Gemini scheduler is not configured")
        if _recently_confirmed(time.monotonic()):
            return {"status": "ready"}
        try:
            gemini_queue.scheduler_status()
            _LAST_SCHEDULER_OK = time.monotonic()
        except gemini_queue.GeminiQueueUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"status": "ready" if WORKER_ENABLED else "paused"}


def main() -> None:
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8081")),
        log_level=os.environ.get("LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
