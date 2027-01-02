"""FastAPI API for starting Research jobs and reporting durable job state.

Long-running execution and recovery run in the independent ``csg.worker``
service. This app keeps the existing REST/WebSocket contract and reads job
progress from the Supabase ledger, so API instances can scale independently.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import logging
import os
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from fastapi.encoders import jsonable_encoder
from fastapi import FastAPI, Header, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, model_validator

from . import contact_relevance, contacts as contacts_mod, db, dedupe as dedupe_mod, discover as discover_mod, qualify as qualify_mod, handoff
from . import advance, db_usage, job_display, recipients, research_gate, source_access
from . import usage_tracker
from . import refill as refill_mod
from . import rescore as rescore_mod
from . import snapshots
from . import export_excel, export_pdf
from .ats import normalize_domain
from .config import load_config, update_icp_basics
from .discovery import DiscoveryError
from .discovery.research import present_discover_result, present_stored_enrichment_summary
from .dossier import build_dossier, dossier_summary
from . import found_values
from . import job_lease, jobs
from .diagnostics import log_event, log_only
from .gemini_queue import GeminiQuotaBlocked, GeminiRetryLater, resume_global_quota, scheduler_status
from .models import Prospect
from .research_assessment import ResearchAssessmentInput, build_assessment
from .outreach_client import OutreachClientError

_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None
_RECOVERY_INTERVAL_SECONDS = 15
_JOB_HEARTBEAT_INTERVAL_SECONDS = min(60, jobs.LEASE_SECONDS // 3)
# A heartbeat that could not be written is tried again this soon, for as long as the lease can still be ours.
_JOB_HEARTBEAT_RETRY_SECONDS = 5

# --- domain-scoped resume ---------------------------------------------------
# Ceiling on distinct stalled domains a single resume may select. The limit is
# on distinct work, not raw list length: duplicates collapse while normalizing.
MAX_RESUME_DOMAINS = 3
# Status a resume job is created in while its overlap is being arbitrated. No
# worker claims it (jobs.recoverable only looks at pending/stale-running/
# expiring-quota_blocked), so a request that dies mid-arbitration can never
# leave spend the worker would pick up later.
_RESUME_RESERVATION_STATUS = "reserving"
# A reservation older than this belongs to a request that never finished
# (process died); it no longer blocks a new resume and is ignored.
_RESUME_RESERVATION_STALE_SECONDS = 120
# PostgREST has no cross-row transaction, so two requests that insert a
# reservation at almost the same moment can each read the run before the other
# has inserted -- and then both promote. Waiting briefly before arbitrating lets
# both rows land first, so every racer sees the same committed set and the
# job-id tie-break in _release_reservation decides for all of them. The cost is
# a sub-second delay on a human-triggered resume only.
_RESUME_ARBITRATION_SETTLE_SECONDS = 0.15
_RESUME_LIVE_STATUSES = ("pending", "running", "quota_blocked")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    # Job execution and recovery are owned by csg.worker, not this API process.
    global _MAIN_LOOP
    _MAIN_LOOP = asyncio.get_running_loop()
    yield


app = FastAPI(title="CSG Research Agent API", lifespan=_lifespan)


@app.exception_handler(handoff.SelectionReadError)
async def _selection_unreadable(_request: Any, exc: handoff.SelectionReadError) -> Response:
    """A run's recorded Top-N selection could not be read (a database error). Anything that
    needs it -- the hand-off exports -- answers 503 and says so; it is never answered as if the
    run had recorded no selection."""
    return Response(content=json.dumps({"detail": str(exc)}), status_code=503, media_type="application/json")

app.add_middleware(
    CORSMiddleware,
    # Vite picks the next free port when 5173 is taken, so allow the local
    # dev range rather than pinning one port.
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1):5\d{3}",
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------------------------------------------------------
# Local subscribers are only a delivery optimization; the authoritative
# snapshot is in Supabase so status survives restarts and instance changes.
# ----------------------------------------------------------------------------

@dataclass
class Job:
    job_id: str
    kind: str  # "discover" | "run" | "qualify" | "contacts"
    run_id: Optional[str] = None
    status: str = "pending"  # pending -> running -> done | error
    done: int = 0
    total: int = 0
    current_domain: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    quota_blocked_until: Optional[str] = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    loop: Optional[asyncio.AbstractEventLoop] = None
    persist: bool = True
    worker_id: Optional[str] = None
    _state_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    ownership_lost: threading.Event = field(default_factory=threading.Event, repr=False)
    renewed_at: Optional[float] = None      # time.time() just before the lease was last taken or renewed

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            snapshot = {
                "job_id": self.job_id, "kind": self.kind, "run_id": self.run_id,
                "status": self.status, "done": self.done, "total": self.total,
                "current_domain": self.current_domain, "result": self.result, "error": self.error,
            }
            if self.quota_blocked_until is not None:
                snapshot["quota_blocked_until"] = self.quota_blocked_until
            return snapshot

    def set_worker_id(self, worker_id: str) -> None:
        with self._state_lock:
            self.worker_id = worker_id
            self.renewed_at = time.time()

    def lease_over(self) -> bool:
        """Whether another worker may have this job by now, as far as this process can tell by itself."""
        return self.ownership_lost.is_set() or (
            self.renewed_at is not None and time.time() - self.renewed_at >= jobs.LEASE_SECONDS)

    def publish(self, worker_id: str, **updates: Any) -> bool:
        with self._state_lock:
            if self.worker_id != worker_id:
                self.ownership_lost.set()
                return False
            payload = self.snapshot()
            payload.update(updates)
            before = {"status": self.status, "done": self.done, "total": self.total,
                      "current_domain": self.current_domain, "run_id": self.run_id}
            asked = time.time()
            conn = db.connect()
            try:
                persisted = jobs.update(
                    conn, self.job_id, worker_id,
                    status=payload["status"], run_id=payload["run_id"],
                    done=payload["done"], total=payload["total"],
                    current_domain=payload["current_domain"],
                    result=payload["result"], error=payload["error"],
                    quota_blocked_until=payload.get("quota_blocked_until"),
                )
            finally:
                conn.close()
            if not persisted:
                self.ownership_lost.set()
                log_event(
                    "job_update_rejected",
                    job_id=self.job_id,
                    kind=self.kind,
                    worker_id=worker_id,
                    before=before,
                    updates=updates,
                    reason="stale_worker_or_lease",
                )
                return False
            self.renewed_at = asked
            for name, value in updates.items():
                setattr(self, name, value)
            snap = self.snapshot()
            subscribers = list(self.subscribers)
        log_event(
            "job_progress",
            job_id=self.job_id,
            kind=self.kind,
            worker_id=worker_id,
            status=snap["status"],
            done=snap["done"],
            total=snap["total"],
            current_domain=snap["current_domain"],
            run_id=snap["run_id"],
            before=before,
            persisted=True,
        )
        for q in subscribers:
            if self.loop is not None:
                self.loop.call_soon_threadsafe(q.put_nowait, snap)
        return True


_JOBS: dict[str, Job] = {}


def _start_job_heartbeat(job: Job, worker_id: str) -> tuple[threading.Event, threading.Thread]:
    """Renew the lease while the job runs. A beat that fails (a dropped connection, a database that is briefly away,
    an instance that was paused) says nothing about who owns the job, so it is tried again: the job is given up only
    when the database says it is somebody else's, or when the lease must have run out."""
    stop = threading.Event()

    def pulse() -> None:
        wait = _JOB_HEARTBEAT_INTERVAL_SECONDS
        while not stop.wait(wait):
            try:
                if not job.publish(worker_id):
                    job.ownership_lost.set()
                    return
                wait = _JOB_HEARTBEAT_INTERVAL_SECONDS
            except Exception:
                logger.exception("Research job heartbeat failed for %s", job.job_id)
                if job.lease_over():
                    job.ownership_lost.set()
                    return
                wait = min(_JOB_HEARTBEAT_INTERVAL_SECONDS, _JOB_HEARTBEAT_RETRY_SECONDS)

    if job.renewed_at is None:
        job.renewed_at = time.time()
    job_lease.watch(job.lease_over)
    thread = threading.Thread(target=pulse, name=f"research-job-{job.job_id}", daemon=True)
    thread.start()
    return stop, thread


def _stop_job_heartbeat(heartbeat: Optional[tuple[threading.Event, threading.Thread]]) -> None:
    if heartbeat is None:
        return
    stop, thread = heartbeat
    stop.set()
    thread.join()
    job_lease.watch(None)


def hand_back(job: Job) -> bool:
    """This process is being stopped: end the lease now, so that the next worker goes on from the job's checkpoints
    at once instead of after the lease runs out. Nothing more is written for the job from here."""
    job.ownership_lost.set()        # first: a heartbeat that waits for the database may hold the lock
    with job._state_lock:
        worker_id, job.worker_id = job.worker_id, None
        if not worker_id:
            return False
        conn = db.connect()
        try:
            released = jobs.release(conn, job.job_id, worker_id)
        finally:
            conn.close()
    log_event("job_handed_back", job_id=job.job_id, kind=job.kind, worker_id=worker_id, released=released)
    return released


def _ensure_job_owned(job: Job) -> None:
    if job.ownership_lost.is_set():
        raise asyncio.CancelledError("Research job ownership was lost")


def _ensure_durable_job_owned(job: Job, worker_id: str, conn: db.SupabaseConn) -> None:
    if job.ownership_lost.is_set():
        raise asyncio.CancelledError("Research job ownership was lost")
    if jobs.owns(conn, job.job_id, worker_id):
        return
    job.ownership_lost.set()
    row = jobs.get(conn, job.job_id)
    message = "Research job was cancelled" if row and row.get("status") == "cancelled" else "Research job ownership was lost"
    raise asyncio.CancelledError(message)


def _handle_gemini_pause(job: Job, worker_id: str, conn: db.SupabaseConn,
                         exc: GeminiQuotaBlocked | GeminiRetryLater) -> None:
    if isinstance(exc, GeminiQuotaBlocked):
        until = None
        if exc.retry_after is not None:
            until = (datetime.now(timezone.utc) + timedelta(seconds=exc.retry_after)).isoformat()
        job.publish(worker_id, status="quota_blocked", error=str(exc), quota_blocked_until=until)
        log_event("job_quota_blocked", job_id=job.job_id, kind=job.kind,
                  classification=exc.classification, quota_blocked_until=until)
        return
    if jobs.requeue(conn, job.job_id, worker_id, delay_seconds=exc.delay_seconds):
        log_event("job_gemini_retry_queued", job_id=job.job_id, kind=job.kind,
                  classification=exc.classification, delay_seconds=exc.delay_seconds)
    else:
        job.ownership_lost.set()


def _new_job(kind: str, run_id: Optional[str] = None, payload: Optional[dict[str, Any]] = None,
             idempotency_key: Optional[str] = None, total: int = 0) -> Job:
    conn = db.connect()
    try:
        row = jobs.create(conn, kind=kind, payload=payload or {}, run_id=run_id, total=total,
                          idempotency_key=idempotency_key)
    finally:
        conn.close()
    # loop is the captured main event loop (see _capture_main_loop), not
    # whatever thread this function happens to run on -- sync `def` route
    # handlers run in an anyio worker thread with no event loop of their own,
    # and capturing the loop only when a WebSocket connects would silently
    # drop any progress event published before the frontend opens one.
    job = Job(job_id=row["job_id"], kind=kind, run_id=row.get("run_id") or run_id,
              status=row.get("status", "pending"), loop=_MAIN_LOOP)
    job.start_allowed = row.get("_created", True)
    _JOBS[job.job_id] = job
    return job


# ----------------------------------------------------------------------------
# request/response models
# ----------------------------------------------------------------------------

class DiscoverRequest(BaseModel):
    """The only input to an autonomous run. Everything else -- size band,
    financial thresholds, practice areas, priority rules -- is embedded in
    icp.yaml and never supplied per run.

    `auto_qualify_top`, when set, chains LLM qualification + Hunter.io contact
    discovery onto the run for the top N scored companies (Tier A/B only) --
    same selection the CLI's `--auto-qualify-top` flag drives, see
    discover.run_discovery. Costs real LLM tokens and Hunter.io quota (free
    tier: 25 searches/month), so this is opt-in per run, not a default."""
    region: Optional[str] = None      # None = the active region in icp.yaml
    limit: int = 100
    use_cache: bool = True
    label: Optional[str] = None
    auto_qualify_top: Optional[int] = None
    # The other way to choose who advances: every Tier A ("A"), every Tier A and B ("AB") or every Tier A, B and
    # C ("ABC") company the run scores, with no count. A run is asked for a count or a tier, never both.
    auto_qualify_tiers: Optional[Literal["A", "AB", "ABC"]] = None

    @model_validator(mode="after")
    def _one_way_to_choose(self) -> "DiscoverRequest":
        if self.auto_qualify_tiers is not None and self.auto_qualify_top:
            raise ValueError("choose either auto_qualify_top (a count) or auto_qualify_tiers, not both")
        return self


class QualifyRequest(BaseModel):
    tiers: Optional[list[str]] = None   # None = the tiers the run was started with (handoff.manual_tiers)
    limit_reqs: int = 8
    force: bool = False
    # Restricts qualification to exactly these domains (e.g. a single
    # company's "Qualify with AI" button) instead of every company matching
    # `tiers` -- see qualify.pending_rows. None (the default) means no
    # restriction, preserving the existing tiers-only behavior.
    domains: Optional[list[str]] = None


class RescoreRequest(BaseModel):
    # Reuse an existing rescore run_id (e.g. retrying --qualify after it
    # failed) instead of minting a new one and duplicating the score row.
    run_id: Optional[str] = None
    qualify: bool = False
    # The research run to take postings from; the newest one when omitted.
    research_run_id: Optional[str] = None


class ContactsRequest(BaseModel):
    tiers: Optional[list[str]] = None   # None = the tiers the run was started with (handoff.manual_tiers)
    limit_per_domain: int = 10
    force: bool = False
    # Only these companies of the run (the company page's "Find contacts"); None means
    # every company in the tiers. Each lookup spends Hunter quota.
    domains: Optional[list[str]] = None


class AdvanceRequest(BaseModel):
    """Continue a run: who advances. Both omitted = the run's recorded selection, or its original tier choice."""
    tiers: Optional[Literal["A", "AB", "ABC"]] = None
    limit: Optional[int] = None


def _contact_candidates(conn: Any, run_id: str, req: ContactsRequest) -> tuple[list[str], dict[str, str]]:
    """The companies to search in Hunter, and the ones left out because this run found them outside its states."""
    wanted = None if req.domains is None else {normalize_domain(d) for d in req.domains}
    # Named companies are searched whatever their eligible tier; a whole-run search keeps to the run's tiers.
    tiers = req.tiers or (list(handoff.SELECTABLE_TIERS) if wanted is not None else handoff.manual_tiers(conn, run_id))
    domains = [r["domain"] for r in db.get_scores(conn, run_id)
               if r["tier"] in tiers and (wanted is None or r["domain"] in wanted)]
    outside = db.outside_marks(conn, run_id, domains)
    return [d for d in domains if d not in outside], outside


def _contact_targets(conn: Any, run_id: str, req: ContactsRequest) -> list[str]:
    return _contact_candidates(conn, run_id, req)[0]


class SuppressRequest(BaseModel):
    domain: str
    reason: str = "client"


class SaveRequest(BaseModel):
    domain: str
    note: Optional[str] = None


class RenameRunRequest(BaseModel):
    label: str


class ResumeRequest(BaseModel):
    """Optional body for POST /runs/{run_id}/resume.

    Omitted entirely = resume every stalled domain, exactly as before. When
    present, `domains` must be a non-empty subset of the run's current stalled
    set (see api.MAX_RESUME_DOMAINS), so a controlled 2-3 company validation can
    run without touching the rest of the run.
    """
    domains: Optional[list[str]] = None


class ResearchAssessmentCreateRequest(ResearchAssessmentInput):
    source_run_id: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def require_separate_hiring_fields(cls, value: Any) -> Any:
        if isinstance(value, dict):
            for row in value.get("hiring_model_assessments") or []:
                if isinstance(row, dict) and "regional_hiring" not in row:
                    raise ValueError("regional_hiring is required; location evidence is not staffing openness")
        return value


# ----------------------------------------------------------------------------
# background job runners (executed in a worker thread)
# ----------------------------------------------------------------------------

def _run_discover_job(job: Job, req: DiscoverRequest) -> None:
    """Autonomous discovery: region in, ranked prospects out."""
    conn = db.connect()
    heartbeat = None
    worker_id = ""
    try:
        worker_id = jobs.worker_id()
        log_event("job_worker_claim", job_id=job.job_id, kind=job.kind, worker_id=worker_id, action="discover_start")
        if not jobs.claim(conn, job.job_id, worker_id):
            log_event("job_worker_claim_failed", job_id=job.job_id, kind=job.kind, worker_id=worker_id, action="discover_start", reason="claim_rejected")
            return
        job.set_worker_id(worker_id)
        heartbeat = _start_job_heartbeat(job, worker_id)
        cfg = load_config()
        job.publish(worker_id, status="running", total=req.limit)

        def load_checkpoint(key: str) -> Optional[dict[str, Any]]:
            return jobs.get_checkpoint(conn, job.job_id, key)

        def save_checkpoint(key: str, status: str, payload: dict[str, Any]) -> bool:
            return jobs.save_checkpoint(conn, job.job_id, worker_id, key, status=status, payload=payload)

        def progress(stage: str, done: int, total: int, detail: str) -> None:
            _ensure_durable_job_owned(job, worker_id, conn)
            if not job.publish(
                worker_id, done=done, total=total or req.limit,
                current_domain=f"{stage}: {detail}",
            ):
                _ensure_durable_job_owned(job, worker_id, conn)

        with snapshots.job_scope(job.job_id):
            stats = asyncio.run(discover_mod.run_discovery(
                cfg, region=req.region, limit=req.limit, conn=conn, run_id=job.run_id,
                label=req.label, use_cache=req.use_cache, on_progress=progress,
                auto_qualify_top=req.auto_qualify_top,
                **({"auto_qualify_tiers": req.auto_qualify_tiers} if req.auto_qualify_tiers else {}),
                checkpoint_load=load_checkpoint, checkpoint_save=save_checkpoint,
                ensure_owned=lambda: _ensure_durable_job_owned(job, worker_id, conn),
            ))
        job.publish(worker_id, run_id=stats.run_id, status="done", result=stats.as_dict())
    except asyncio.CancelledError:
        if not job.ownership_lost.is_set():
            job.publish(worker_id, status="error", error="Research job was cancelled and can be retried.")
    except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
        _handle_gemini_pause(job, worker_id, conn, exc)
    except DiscoveryError as exc:
        job.publish(worker_id, status="error", error=str(exc))
    except Exception as exc:
        job.publish(worker_id, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_job_heartbeat(heartbeat)
        conn.close()


def _run_resume_job(job: Job, run_id: str, domains: list[str]) -> None:
    """Continue an already-started run for the specific companies that
    stalled (see db.stalled_companies) -- does not re-run discovery, just
    re-enrichment + re-scoring for these domains under the same run_id."""
    conn = db.connect()
    heartbeat = None
    worker_id = ""
    try:
        worker_id = jobs.worker_id()
        if not jobs.claim(conn, job.job_id, worker_id):
            return
        job.set_worker_id(worker_id)
        heartbeat = _start_job_heartbeat(job, worker_id)
        cfg = load_config()
        job.publish(worker_id, status="running", total=len(domains))

        def load_checkpoint(key: str) -> Optional[dict[str, Any]]:
            return jobs.get_checkpoint_for_resume(
                conn, run_id, job.job_id, key,
            )

        def save_checkpoint(key: str, status: str, payload: dict[str, Any]) -> bool:
            return jobs.save_checkpoint(conn, job.job_id, worker_id, key, status=status, payload=payload)

        def progress(stage: str, done: int, total: int, detail: str) -> None:
            _ensure_durable_job_owned(job, worker_id, conn)
            if not job.publish(
                worker_id, done=done, total=total or len(domains),
                current_domain=f"{stage}: {detail}",
            ):
                _ensure_durable_job_owned(job, worker_id, conn)

        with snapshots.job_scope(job.job_id):
            stats = asyncio.run(discover_mod.resume_stalled(
                cfg, run_id, domains, conn=conn, on_progress=progress,
                checkpoint_load=load_checkpoint, checkpoint_save=save_checkpoint,
                ensure_owned=lambda: _ensure_durable_job_owned(job, worker_id, conn),
            ))
        job.publish(worker_id, run_id=stats.run_id, status="done", result=stats.as_dict())
    except asyncio.CancelledError:
        if not job.ownership_lost.is_set():
            job.publish(worker_id, status="error", error="Research job was cancelled and can be retried.")
    except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
        _handle_gemini_pause(job, worker_id, conn, exc)
    except DiscoveryError as exc:
        job.publish(worker_id, status="error", error=str(exc))
    except Exception as exc:
        job.publish(worker_id, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_job_heartbeat(heartbeat)
        conn.close()


def _run_qualify_job(job: Job, run_id: str, req: QualifyRequest) -> None:
    conn = db.connect()
    heartbeat = None
    worker_id = ""
    try:
        worker_id = jobs.worker_id()
        if not jobs.claim(conn, job.job_id, worker_id):
            return
        job.set_worker_id(worker_id)
        heartbeat = _start_job_heartbeat(job, worker_id)
        job.publish(worker_id, status="running")

        def progress(done: int, total: int, domain: str) -> None:
            _ensure_durable_job_owned(job, worker_id, conn)
            job.publish(worker_id, done=done, total=total, current_domain=domain)

        stats = asyncio.run(qualify_mod.qualify_run(
            conn, run_id, tiers=req.tiers, limit_reqs=req.limit_reqs,
            force=req.force, on_progress=progress, domains=req.domains,
            ensure_owned=lambda: _ensure_durable_job_owned(job, worker_id, conn),
        ))
        job.publish(worker_id, status="done", result=stats)
    except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
        _handle_gemini_pause(job, worker_id, conn, exc)
    except qualify_mod.QualificationError as exc:
        job.publish(worker_id, status="error", error=str(exc))
    except Exception as exc:
        job.publish(worker_id, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_job_heartbeat(heartbeat)
        conn.close()


def _run_advance_job(job: Job, run_id: str, req: AdvanceRequest) -> None:
    conn = db.connect()
    heartbeat = None
    worker_id = ""
    try:
        worker_id = jobs.worker_id()
        if not jobs.claim(conn, job.job_id, worker_id):
            return
        job.set_worker_id(worker_id)
        heartbeat = _start_job_heartbeat(job, worker_id)
        job.publish(worker_id, status="running")

        def progress(stage: str, done: int, total: int, detail: str) -> None:
            _ensure_durable_job_owned(job, worker_id, conn)
            job.publish(worker_id, done=done, total=total, current_domain=f"{stage}: {detail}")

        stats = asyncio.run(advance.run(
            conn, run_id, req.tiers, req.limit, on_progress=progress,
            checkpoint_load=lambda key: jobs.get_checkpoint(conn, job.job_id, key),
            checkpoint_save=lambda key, status, payload: jobs.save_checkpoint(
                conn, job.job_id, worker_id, key, status=status, payload=payload),
            ensure_owned=lambda: _ensure_durable_job_owned(job, worker_id, conn),
            attempt_id=job.job_id,
        ))
        job.publish(worker_id, status="done", result=stats.as_dict())
    except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
        _handle_gemini_pause(job, worker_id, conn, exc)
    except advance.AdvanceError as exc:
        job.publish(worker_id, status="error", error=str(exc))
    except Exception as exc:
        job.publish(worker_id, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_job_heartbeat(heartbeat)
        conn.close()


def _run_qualify_retry_job(job: Job, run_id: str) -> None:
    conn = db.connect()
    heartbeat = None
    worker_id = ""
    try:
        worker_id = jobs.worker_id()
        if not jobs.claim(conn, job.job_id, worker_id):
            return
        job.set_worker_id(worker_id)
        heartbeat = _start_job_heartbeat(job, worker_id)
        job.publish(worker_id, status="running")

        def progress(done: int, total: int, domain: str) -> None:
            job.publish(worker_id, done=done, total=total, current_domain=domain)

        stats = asyncio.run(qualify_mod.retry_failed_run(
            conn, run_id, on_progress=progress,
            ensure_owned=lambda: _ensure_durable_job_owned(job, worker_id, conn),
        ))
        job.publish(worker_id, status="done", result=stats)
    except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
        _handle_gemini_pause(job, worker_id, conn, exc)
    except qualify_mod.QualificationError as exc:
        job.publish(worker_id, status="error", error=str(exc))
    except Exception as exc:
        job.publish(worker_id, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_job_heartbeat(heartbeat)
        conn.close()


def _run_contacts_job(job: Job, run_id: str, req: ContactsRequest) -> None:
    conn = db.connect()
    heartbeat = None
    worker_id = ""
    try:
        worker_id = jobs.worker_id()
        if not jobs.claim(conn, job.job_id, worker_id):
            return
        job.set_worker_id(worker_id)
        heartbeat = _start_job_heartbeat(job, worker_id)
        job.publish(worker_id, status="running")

        domains, outside = _contact_candidates(conn, run_id, req)
        pending = domains if req.force else [d for d in domains if not db.has_acceptable_contact(conn, d)]
        job.publish(worker_id, total=len(pending))

        def progress(done: int, total: int, domain: str) -> None:
            job.publish(worker_id, done=done, total=total, current_domain=domain)

        def load_checkpoint(key: str) -> Optional[dict[str, Any]]:
            return jobs.get_checkpoint(conn, job.job_id, key)

        def save_checkpoint(key: str, status: str, payload: dict[str, Any]) -> bool:
            return jobs.save_checkpoint(conn, job.job_id, worker_id, key, status=status, payload=payload)

        stats = asyncio.run(contacts_mod.discover_run(
            conn, pending, limit_per_domain=req.limit_per_domain, force=req.force, on_progress=progress,
            checkpoint_load=load_checkpoint, checkpoint_save=save_checkpoint,
            quota=contacts_mod.account_quota(),
        ))
        if outside:
            stats["skipped_out_of_region"] = sorted(outside)
        job.publish(worker_id, status="done", result=stats)
    except contacts_mod.ContactDiscoveryError as exc:
        job.publish(worker_id, status="error", error=str(exc))
    except Exception as exc:
        job.publish(worker_id, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_job_heartbeat(heartbeat)
        conn.close()


# ----------------------------------------------------------------------------
# routes: discovery -- the whole input surface for starting a research run
# ----------------------------------------------------------------------------

@app.get("/regions")
def list_regions() -> dict[str, Any]:
    """Regions the agent can search, plus the configured default.

    This is the whole input surface for a research run -- the frontend needs
    nothing else to start one.
    """
    cfg = load_config()
    return {
        "active": cfg.active_region,
        "regions": [
            {
                "key": key,
                "label": (spec or {}).get("label") or key,
                "states": sorted(cfg.region_states(key)),
                "hubs": cfg.region_hubs(key),
            }
            for key, spec in cfg.regions.items()
        ],
        "icp": {
            "profile": cfg.raw.get("profile"),
            "size_band": [int(cfg.size.get("sweet_min", 0)), int(cfg.size.get("sweet_max", 0))],
            "revenue_min": (cfg.raw.get("financials") or {}).get("revenue_sweet_min"),
            "practice_areas": [a.key for a in cfg.enabled_areas],
        },
    }


@app.post("/discover")
def start_discover(req: DiscoverRequest, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    """Start an autonomous discovery run. Region is the only input."""
    cfg = load_config()
    job = _new_job(kind="discover", run_id=jobs.new_run_id(), payload=req.model_dump(),
                   idempotency_key=idempotency_key, total=req.limit)
    return {"job_id": job.job_id, "region": cfg.resolve_region(req.region)}


# ----------------------------------------------------------------------------
# routes: runs
# ----------------------------------------------------------------------------

@app.get("/runs")
def list_runs() -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        runs = conn.select("runs", order="started_at.desc", limit=50)
        ids = [r["run_id"] for r in runs]
        stalled = db.stalled_by_run(conn, ids)
        failed = db.failed_qualification_reasons(conn, ids)
        for r in runs:
            reasons = failed.get(r["run_id"], [])
            r["stalled_count"] = len(stalled.get(r["run_id"], []))
            r["qualification_failure_count"] = len(reasons)
            r["qualification_failure_reasons"] = {reason: reasons.count(reason) for reason in sorted(set(reasons))}
        return runs
    finally:
        conn.close()


@app.patch("/runs/{run_id}")
def rename_run(run_id: str, req: RenameRunRequest) -> dict[str, str]:
    label = req.label.strip()
    if not label:
        raise HTTPException(400, "label must not be empty")
    conn = db.connect()
    try:
        db.rename_run(conn, run_id, label)
        return {"status": "ok"}
    finally:
        conn.close()


def _as_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _normalized(value: Any) -> str:
    return dedupe_mod.normalize_domain(value)


def _domains_of(payload: Any) -> list[str]:
    """Domains recorded on a job payload, normalized; tolerant of junk because
    historical payloads are not guaranteed to match what this route writes."""
    if not isinstance(payload, dict):
        return []
    raw = payload.get("domains")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for value in raw:
        if not isinstance(value, str):
            continue
        domain = _normalized(value)
        if domain and domain not in out:
            out.append(domain)
    return out


def _selected_resume_domains(req: "ResumeRequest") -> list[str]:
    """Normalize/validate a caller-supplied subset. Raises 400 on anything the
    caller can fix; membership against the run's stalled set is checked by the
    route, which already has it."""
    raw = req.domains
    if raw is None:
        raise HTTPException(400, "domains is required: omit the body to resume every stalled company")
    if not raw:
        raise HTTPException(400, "domains must list at least one stalled company")
    selected: list[str] = []
    invalid: list[str] = []
    for value in raw:
        domain = _normalized(value)
        if not domain:
            invalid.append(str(value))
            continue
        if domain not in selected:
            selected.append(domain)
    if invalid:
        raise HTTPException(400, detail={
            "error": "invalid_domains", "domains": invalid,
            "message": "every domain must be a host name, e.g. 'example.com'",
        })
    if len(selected) > MAX_RESUME_DOMAINS:
        raise HTTPException(400, detail={
            "error": "too_many_domains", "domains": selected, "max_domains": MAX_RESUME_DOMAINS,
            "message": f"at most {MAX_RESUME_DOMAINS} distinct companies can be resumed at once",
        })
    return selected


def _live_resume_jobs(conn: db.SupabaseConn, run_id: str) -> list[dict[str, Any]]:
    """Jobs for this run that could still write enrichment/scoring for a domain.

    Discover jobs only: they are the ones that carry a domain list. A reservation
    counts as live only while it is fresh -- an older one belongs to a request
    whose process died, and must not block this run forever.
    """
    rows = conn.select(
        "agent_jobs", run_id=f"eq.{run_id}",
        select="job_id,kind,status,request_payload,created_at,updated_at",
        order="created_at.desc", limit=200,
    )
    now = datetime.now(timezone.utc)
    live: list[dict[str, Any]] = []
    for row in rows:
        if row.get("kind") != "discover":
            continue
        status = row.get("status")
        if status in _RESUME_LIVE_STATUSES:
            live.append(row)
            continue
        if status == _RESUME_RESERVATION_STATUS:
            seen = _as_utc(row.get("updated_at")) or _as_utc(row.get("created_at"))
            if seen is not None and (now - seen).total_seconds() <= _RESUME_RESERVATION_STALE_SECONDS:
                live.append(row)
    return live


def _resume_overlap(conn: db.SupabaseConn, run_id: str, domains: list[str], *,
                    exclude_job_id: Optional[str] = None,
                    include_reservations: bool = True) -> list[dict[str, Any]]:
    """Live jobs for this run that cover any of `domains`.

    `include_reservations=False` is the pre-insert fast path: before this request
    owns a job id it cannot take part in the tie-break between racing
    reservations, so another reservation must not short-circuit it -- only
    committed work (`pending`/`running`/`quota_blocked`) can.
    """
    wanted = set(domains)
    rows = _live_resume_jobs(conn, run_id)
    if not include_reservations:
        rows = [row for row in rows if row.get("status") in _RESUME_LIVE_STATUSES]
    return [
        row for row in rows
        if row.get("job_id") != exclude_job_id
        and wanted & set(_domains_of(row.get("request_payload")))
    ]


def _overlap_detail(rows: list[dict[str, Any]], domains: list[str]) -> dict[str, Any]:
    overlapping = sorted({d for row in rows for d in _domains_of(row.get("request_payload"))} & set(domains))
    return {
        "error": "overlapping_job_live",
        "message": "another job for this run is already working on these companies",
        "domains": overlapping,
        "jobs": [
            {"job_id": row.get("job_id"), "status": row.get("status"),
             "domains": _domains_of(row.get("request_payload"))}
            for row in rows
        ],
    }


def _released(conn: db.SupabaseConn, job_id: str) -> bool:
    """True when a reservation no longer needs releasing: another writer already
    promoted it (a same-key retry, or the winner of an insert race)."""
    rows = conn.select("agent_jobs", job_id=f"eq.{job_id}", select="status", limit=1)
    status = rows[0].get("status") if rows else None
    return status is not None and status not in (_RESUME_RESERVATION_STATUS, "cancelled")


def _release_reservation(conn: db.SupabaseConn, job_id: str, run_id: str,
                         selected: list[str], *, settle: bool = False) -> tuple[bool, Optional[dict[str, Any]]]:
    """Arbitrate one reservation against everything committed for this run, then
    promote it to "pending" if it wins.

    Returns `(released, conflict)`; `conflict` is the 409 detail when it loses.
    Two cases return `released=True` with no conflict: this call promoted the
    row, or a concurrent call (same key) had already released it -- both mean the
    job is queued exactly once.

    Ties between *racing reservations* (two requests with different keys that
    both inserted before either arbitrated) are broken deterministically on the
    lower job_id instead of both aborting, which would otherwise leave neither
    request queued. Committed work (`pending`/`running`/`quota_blocked`) always
    wins over a fresh reservation: that job is already going to run.

    `settle` waits out `_RESUME_ARBITRATION_SETTLE_SECONDS` before reading, so a
    rival that inserted microseconds after this request is still visible. With
    no such window, a racer whose read lands in that gap sees nothing, promotes,
    and leaves two jobs queued over the same companies.
    """
    if settle and _RESUME_ARBITRATION_SETTLE_SECONDS:
        time.sleep(_RESUME_ARBITRATION_SETTLE_SECONDS)
    rows = _resume_overlap(conn, run_id, selected, exclude_job_id=job_id)
    blocking = [row for row in rows if row.get("status") in _RESUME_LIVE_STATUSES]
    if blocking:
        return False, _overlap_detail(blocking, selected)
    reserving = [row for row in rows if row.get("status") == _RESUME_RESERVATION_STATUS]
    if any(str(row.get("job_id")) < job_id for row in reserving):
        return False, _overlap_detail(reserving, selected)
    promoted = conn.update_returning(
        "agent_jobs",
        {"status": "pending", "updated_at": datetime.now(timezone.utc).isoformat()},
        job_id=f"eq.{job_id}", status=f"eq.{_RESUME_RESERVATION_STATUS}",
    )
    if promoted or _released(conn, job_id):
        return True, None
    return False, {
        "error": "resume_reservation_lost", "job_id": job_id,
        "message": "the queued job changed state before it could be released to the worker",
    }


def _resume_replay(row: dict[str, Any], run_id: str, selected: list[str],
                   stalled_count: int, conn: Optional[db.SupabaseConn] = None) -> dict[str, Any]:
    """Answer a repeated Idempotency-Key. jobs.create matches keys only, so the
    stored payload has to be compared here -- a reused key with a different
    company set must never silently hand back the earlier job."""
    stored = _domains_of(row.get("request_payload"))
    if row.get("run_id") != run_id or set(stored) != set(selected):
        raise HTTPException(409, detail={
            "error": "idempotency_key_conflict",
            "message": "this Idempotency-Key was already used for a different request",
            "job_id": row.get("job_id"), "run_id": run_id,
            "stored_domains": sorted(stored), "requested_domains": sorted(selected),
        })
    if row.get("status") == _RESUME_RESERVATION_STATUS and conn is not None:
        # The key was claimed by an attempt that never finished queueing it (its
        # process died, or this is the loser of the insert race and the winner
        # has not released it yet). Finish the arbitration now: handing back a
        # "reserving" job_id would tell the caller a resume was queued that no
        # worker can ever claim.
        job_id = row["job_id"]
        try:
            released, conflict = _release_reservation(conn, job_id, run_id, selected)
            if not released:
                raise HTTPException(409, detail=conflict or {
                    "error": "resume_reservation_lost", "job_id": job_id,
                    "message": "the queued job could not be released to the worker",
                })
        except Exception:
            _abort_reservation(conn, job_id)
            raise
    return {"job_id": row["job_id"], "run_id": run_id, "stalled_count": stalled_count,
            "selected_domains": list(selected), "idempotent_replay": True}


def _abort_reservation(conn: db.SupabaseConn, job_id: str) -> None:
    """Cancel our own un-promoted reservation so nothing is left claimable.

    Conditional on the row still being "reserving": if it was promoted or
    cancelled concurrently there is nothing of ours left to undo.
    """
    now = datetime.now(timezone.utc).isoformat()
    with contextlib.suppress(Exception):
        conn.update_returning(
            "agent_jobs",
            {"status": "cancelled", "error": "Resume request lost arbitration before it was queued.",
             "finished_at": now, "updated_at": now},
            job_id=f"eq.{job_id}", status=f"eq.{_RESUME_RESERVATION_STATUS}",
        )


def _rpc_unavailable(exc: Exception) -> bool:
    """True when the database has not had migration 015 applied yet.

    PostgREST answers a missing function with 404 / PGRST202. Treating only that
    as "fall back" keeps a real failure (constraint, permission, timeout) from
    being silently downgraded to the weaker path.
    """
    text = str(exc)
    return "PGRST202" in text or (
        "enqueue_resume_job" in text and ("404" in text or "Could not find the function" in text)
    )


def _admit_resume(conn: db.SupabaseConn, run_id: str, domains: list[str],
                  idempotency_key: Optional[str]) -> dict[str, Any]:
    """Queue work through the database's atomic admission function.

    enqueue_resume_job (migration 015) takes a transaction-scoped advisory lock
    per requested domain -- and one per Idempotency-Key -- then checks overlap
    and inserts inside that single transaction. Two simultaneous requests are
    serialized by the database itself, so no timing window exists in which both
    could queue work over the same company, and a request that dies releases its
    lock on rollback instead of leaving a reservation behind.

    Both resume flavours go through it: a subset, and a whole-run resume whose
    `domains` are every currently stalled company. That is what stops a full-run
    resume and a scoped one from being admitted at the same time.
    """
    return conn.rpc("enqueue_resume_job", {
        "p_job_id": str(uuid.uuid4()),
        "p_run_id": run_id,
        "p_domains": list(domains),
        "p_total": len(domains),
        "p_idempotency_key": idempotency_key,
    })


def _admission_conflict(outcome: dict[str, Any], run_id: str, domains: list[str]) -> dict[str, Any]:
    """Shape the function's `conflict` result like the older overlap detail."""
    rows = [
        {"job_id": job.get("job_id"), "status": job.get("status"),
         "request_payload": {"run_id": run_id, "domains": list(job.get("domains") or [])}}
        for job in outcome.get("jobs") or []
    ]
    return _overlap_detail(rows, domains)


def _start_scoped_resume(conn: db.SupabaseConn, run_id: str, selected: list[str],
                         stalled_count: int, idempotency_key: Optional[str]) -> dict[str, Any]:
    """Queue a resume for a validated subset, atomically with overlap detection."""
    if not idempotency_key:
        raise HTTPException(400, detail={
            "error": "idempotency_key_required",
            "message": "resuming a subset of domains requires an Idempotency-Key header",
        })
    existing = conn.select("agent_jobs", idempotency_key=f"eq.{idempotency_key}", limit=1)
    if existing:
        return _resume_replay(existing[0], run_id, selected, stalled_count, conn)

    try:
        outcome = _admit_resume(conn, run_id, selected, idempotency_key) or {}
    except Exception as exc:
        if not _rpc_unavailable(exc):
            raise
        logger.warning("enqueue_resume_job is not installed (%s); using the reservation fallback", exc)
        return _start_scoped_resume_fallback(conn, run_id, selected, stalled_count, idempotency_key)

    status = outcome.get("status")
    if status == "queued":
        job_id = outcome["job_id"]
        log_event("resume_job_created", run_id=run_id, job_id=job_id,
                  stalled_count=stalled_count, selected_domains=list(selected),
                  scoped=True, arbiter="database_lock")
        return {"job_id": job_id, "run_id": run_id, "stalled_count": stalled_count,
                "selected_domains": list(selected)}
    if status == "existing":
        return _resume_replay(outcome["job"], run_id, selected, stalled_count, conn)
    if status == "conflict":
        raise HTTPException(409, detail=_admission_conflict(outcome, run_id, selected))
    raise HTTPException(500, detail={
        "error": "unexpected_admission_result",
        "message": "the resume admission function returned an unrecognized result",
    })


def _start_full_resume(conn: db.SupabaseConn, run_id: str, stalled: list[str],
                       idempotency_key: Optional[str]) -> dict[str, Any]:
    """Resume every stalled company, through the same admission as a subset.

    The response keeps the original three fields, and with nothing overlapping
    the result is exactly what it always was: one pending job over all stalled
    domains, no idempotency key required. What changes is that a full-run resume
    can no longer be admitted while a scoped (or another full-run) job is live
    over any of those companies -- it returns 409 instead of silently queueing
    duplicate work.
    """
    try:
        outcome = _admit_resume(conn, run_id, stalled, idempotency_key) or {}
    except Exception as exc:
        if not _rpc_unavailable(exc):
            raise
        logger.warning("enqueue_resume_job is not installed (%s); using the fallback", exc)
        return _start_full_resume_fallback(conn, run_id, stalled, idempotency_key)

    status = outcome.get("status")
    if status == "queued":
        job_id = outcome["job_id"]
        # Telemetry keeps only the size here: a full-run payload can be long.
        log_event("resume_job_created", run_id=run_id, job_id=job_id,
                  stalled_count=len(stalled), scoped=False, arbiter="database_lock")
        return {"job_id": job_id, "run_id": run_id, "stalled_count": len(stalled)}
    if status == "existing":
        # Same key as an earlier request: hand back that job, as jobs.create did.
        return {"job_id": outcome["job"]["job_id"], "run_id": run_id,
                "stalled_count": len(stalled)}
    if status == "conflict":
        raise HTTPException(409, detail=_admission_conflict(outcome, run_id, stalled))
    raise HTTPException(500, detail={
        "error": "unexpected_admission_result",
        "message": "the resume admission function returned an unrecognized result",
    })


def _start_full_resume_fallback(conn: db.SupabaseConn, run_id: str, stalled: list[str],
                                idempotency_key: Optional[str]) -> dict[str, Any]:
    """Pre-015 path for a whole-run resume.

    LIMITATION, stated plainly: without enqueue_resume_job there is no lock, so
    this can only refuse a *detected* overlap -- it cannot make two interleaved
    requests mutually exclusive. A full-run and a scoped request that pass their
    checks at the same moment can still both be queued. It never claims
    otherwise: the 409 is returned whenever a live job is visible, and the log
    records that the weaker path was used.
    """
    overlap = _resume_overlap(conn, run_id, stalled)
    if overlap:
        raise HTTPException(409, detail=_overlap_detail(overlap, stalled))

    job = _new_job(kind="discover", run_id=run_id,
                   payload={"run_id": run_id, "domains": stalled},
                   idempotency_key=idempotency_key, total=len(stalled))
    return {"job_id": job.job_id, "run_id": run_id, "stalled_count": len(stalled)}


def _start_scoped_resume_fallback(conn: db.SupabaseConn, run_id: str, selected: list[str],
                                  stalled_count: int, idempotency_key: Optional[str]) -> dict[str, Any]:
    """Pre-015 path: reserve -> arbitrate -> promote, with a settle window.

    Used only when the database has no enqueue_resume_job function, so code and
    schema can be deployed in either order. It is best-effort by construction
    (PostgREST has no multi-statement transaction); the database function is the
    correctness guarantee.
    """
    overlap = _resume_overlap(conn, run_id, selected, include_reservations=False)
    if overlap:
        raise HTTPException(409, detail=_overlap_detail(overlap, selected))

    row = jobs.create(
        conn, kind="discover", run_id=run_id,
        payload={"run_id": run_id, "domains": list(selected)},
        total=len(selected), idempotency_key=idempotency_key,
        status=_RESUME_RESERVATION_STATUS,
    )
    if not row.get("_created", True):
        # Lost the insert race for this key: the winner's row is authoritative.
        return _resume_replay(row, run_id, selected, stalled_count, conn)

    job_id = row["job_id"]
    try:
        released, conflict = _release_reservation(conn, job_id, run_id, selected, settle=True)
        if not released:
            raise HTTPException(409, detail=conflict or {
                "error": "resume_reservation_lost", "job_id": job_id,
                "message": "the queued job changed state before it could be released to the worker",
            })
    except Exception:
        _abort_reservation(conn, job_id)
        raise

    log_event("resume_job_created", run_id=run_id, job_id=job_id,
              stalled_count=stalled_count, selected_domains=list(selected), scoped=True)
    return {"job_id": job_id, "run_id": run_id, "stalled_count": stalled_count,
            "selected_domains": list(selected)}


@app.post("/runs/{run_id}/resume")
def resume_run(run_id: str, req: Optional[ResumeRequest] = None,
               idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    """Continue a stalled run when Gemini processing previously failed.

    Re-enriches only the selected domains and reruns them through the scoring
    pipeline under the same run_id.

    With no body this resumes every stalled company, unchanged -- same request
    contract, same response fields. With `{"domains": [...]}` it resumes only
    that subset, which must be drawn from the run's current stalled set and
    needs an Idempotency-Key.

    Both flavours go through the same admission (migration 015's
    enqueue_resume_job), so a full-run resume and a scoped one can never both be
    queued over the same company: the second returns 409 with the overlapping
    job and domains.
    """
    if run_id == "all":
        raise HTTPException(400, "'all' is not a real run and cannot be resumed")
    conn = db.connect()
    try:
        run_rows = conn.select("runs", run_id=f"eq.{run_id}", limit=1)
        if not run_rows:
            raise HTTPException(404, f"run {run_id!r} not found")
        stalled = db.stalled_companies(conn, run_id)
        if not stalled:
            raise HTTPException(400, "this run has nothing left to resume -- every company was already researched")
        if req is not None:
            selected = _selected_resume_domains(req)
            not_stalled = [domain for domain in selected if domain not in set(stalled)]
            if not_stalled:
                raise HTTPException(400, detail={
                    "error": "domains_not_stalled", "domains": not_stalled,
                    "stalled_count": len(stalled),
                    "message": "every domain must be currently stalled in this run",
                })
            return _start_scoped_resume(conn, run_id, selected, len(stalled), idempotency_key)
        return _start_full_resume(conn, run_id, stalled, idempotency_key)
    finally:
        conn.close()


@app.post("/runs/{run_id}/companies/{domain}/research-full")
def research_fully(run_id: str, domain: str,
                   idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    """Research a limited-research company in full (research_gate): one paid re-research,
    job discovery and re-score for this company under its run. ``all`` means the run that
    scored it last. Needs an Idempotency-Key, so a repeated click buys nothing twice."""
    if not idempotency_key:
        raise HTTPException(400, detail={"error": "idempotency_key_required",
                                         "message": "this request requires an Idempotency-Key header"})
    conn = db.connect()
    try:
        company = db.get_company(conn, domain)
        if not company:
            raise HTTPException(404, f"{domain} not found")
        if run_id == "all":
            run_id = next((r["run_id"] for r in db.latest_scores_per_domain(conn) if r["domain"] == domain), "")
        if not run_id or not any(r["domain"] == domain for r in db.get_scores(conn, run_id)):
            raise HTTPException(404, f"{domain} was not scored in this run")
        record = company.research_outcomes.get(research_gate.KEY) or {}
        if not (research_gate.is_limited(company.research_outcomes) or research_gate.full_requested(company)):
            raise HTTPException(400, "this company was already researched in full")
        # Saved before the job is queued: a worker may take the job at once.
        company.research_outcomes[research_gate.KEY] = {**record, "full_requested": True}
        db.upsert_company(conn, company)
        try:
            return _start_scoped_resume(conn, run_id, [company.domain], 1, idempotency_key)
        except HTTPException:
            company.research_outcomes[research_gate.KEY] = record
            db.upsert_company(conn, company)
            raise
    finally:
        conn.close()


def _delete_from_outreach(run_id: str) -> Optional[dict[str, Any]]:
    """Best-effort cascade of a run delete to the Outreach Agent, so any
    campaigns/prospects it imported from this run (see discover.py's
    _handoff_to_outreach) don't outlive it there. Mirrors that hand-off's own
    rule: returns None (skipped) if OUTREACH_API_BASE isn't configured, and
    turns a failure into a dict rather than raising -- the caller's own data
    has already been deleted successfully by the time this runs, and that
    must not be reported as failed just because Outreach is unreachable."""
    from .outreach_client import OutreachClient, OutreachClientError

    cfg = load_config()
    base = cfg.outreach_api_base
    if not base:
        return None
    client = OutreachClient(base)
    try:
        return client.delete_research_run(run_id)
    except OutreachClientError as exc:
        return {"error": str(exc)}
    finally:
        client.close()


@app.delete("/runs/{run_id}")
def delete_run(run_id: str) -> dict[str, Any]:
    """Deletes the run plus everything exclusively scoped to it -- companies
    only this run scored, and (via ON DELETE CASCADE) their job postings,
    contacts, saved-list entries, and suppression rows. A company also scored
    by another run is left untouched so that run's Companies tab keeps
    showing it. See db.delete_run's docstring for the exact rule.

    A run with a pending, running or quota-blocked job is refused with 409 and
    nothing is deleted (neither here nor in Outreach).

    Also cascades the delete to the Outreach Agent -- see
    _delete_from_outreach."""
    if run_id == "all":
        raise HTTPException(400, "'all' is not a real run and cannot be deleted")
    conn = db.connect()
    try:
        removed = db.delete_run(conn, run_id)
    except db.RunActiveError as exc:
        # Refused before anything was deleted; the Outreach cascade is not called.
        raise HTTPException(409, (
            f"This research run has not finished ({', '.join(exc.states)}). "
            "Wait for it to finish, or cancel it, then delete it.")) from exc
    finally:
        conn.close()

    result: dict[str, Any] = {"status": "ok", "companies_removed": removed}
    outreach_result = _delete_from_outreach(run_id)
    if outreach_result is not None:
        result["outreach"] = outreach_result
    return result


def _needs_reason(row: dict[str, Any]) -> bool:
    return not row.get("ats_provider") or row.get("hiring_signal") != "confirmed"


def _job_source_reasons(conn: Any, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Why each listed company has no confirmed ATS or job signal (``source_access.explain``), read from the
    stored evidence of only the companies that need one. A store that cannot be read leaves the rows without a
    reason (the Dashboard then says it was not determined); it never fails the list."""
    wanted = [r["domain"] for r in rows if _needs_reason(r)]
    if not wanted:
        return {}
    try:
        evidence = db.job_source_evidence(conn, wanted)
    except Exception:
        logger.warning("job source evidence could not be read for the company list", exc_info=True)
        return {}
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["domain"] in evidence:
            found[row["domain"]] = source_access.explain(evidence[row["domain"]], row.get("ats_provider"),
                                                         row.get("hiring_signal"))
    return found


def _needs_contact(conn: Any, rows: list[dict[str, Any]]) -> set[str]:
    """Listed companies a run selected that have no usable contact email yet. A note for the list ("Contact
    needed"), not a hold: they are handed to Outreach like any selected company and wait there in Manual Review
    until a contact is found or typed in. Each row is judged by the selection of the run that scored it. A store
    that cannot be read flags none; it never fails the list."""
    try:
        chosen: dict[Any, frozenset] = {}
        for run in {r.get("run_id") for r in rows if r.get("run_id")}:
            chosen[run] = handoff.advancement(conn, run) or frozenset()
        selected = sorted({r["domain"] for r in rows if r["domain"] in chosen.get(r.get("run_id"), ())})
        if not selected:
            return set()
        contacts = db.contacts_by_domain(conn, selected)
    except Exception:
        logger.warning("contact state could not be read for the company list", exc_info=True)
        return set()
    return {d for d in selected if not recipients.has_usable(contacts.get(d, []))}


@app.get("/runs/{run_id}/companies")
def run_companies(
    run_id: str,
    tier: Optional[str] = None,
    state: Optional[str] = None,
    industry: Optional[str] = None,
    min_score: Optional[float] = None,
    keyword: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Post-run filtering: tier, hq_state, industry substring, min score, and
    a keyword match against job titles/descriptions for this domain.
    run_id == 'all' shows every scored company once (its most recent score),
    across every run."""
    conn = db.connect()
    try:
        rows = db.latest_scores_per_domain(conn) if run_id == "all" else db.get_scores(conn, run_id)
        if run_id != "all":
            # Companies this run found that already existed: listed (flagged
            # existing_match) but never re-created, re-scored or handed off.
            scored = {r["domain"] for r in rows}
            rows = rows + [m for m in db.get_run_matches(conn, run_id) if m["domain"] not in scored]
        if tier:
            want = set(tier.upper())
            rows = [r for r in rows if r["tier"] in want]
        if min_score is not None:
            rows = [r for r in rows if r["score"] is not None and r["score"] >= min_score]
        if industry:
            needle = industry.lower()
            rows = [r for r in rows if r.get("industry") and needle in r["industry"].lower()]

        if state or keyword:
            domains = [r["domain"] for r in rows]
            companies = db.companies_by_domain(conn, domains) if state else {}
            postings = db.postings_by_domain(conn, domains) if keyword else {}

            filtered = []
            for r in rows:
                if state:
                    company = companies.get(r["domain"])
                    if not company or not company.hq_state or company.hq_state.upper() != state.upper():
                        continue
                if keyword:
                    needle = keyword.lower()
                    if not any(needle in (p.title or "").lower() or needle in (p.description or "").lower()
                               for p in postings.get(r["domain"], [])):
                        continue
                filtered.append(r)
            rows = filtered

        assessments = db.latest_research_assessment_summaries(conn, [row["domain"] for row in rows])
        reasons = _job_source_reasons(conn, rows)
        waiting = _needs_contact(conn, rows)
        return [
            {
                **row,
                "needs_contact": row["domain"] in waiting,
                "research_assessment": assessments.get(row["domain"]),
                "job_source_reason": reasons.get(row["domain"]),
            }
            for row in rows
        ]
    finally:
        conn.close()


@app.get("/runs/{run_id}/advancement")
def run_advancement(run_id: str) -> dict[str, Any]:
    """The run's recorded Top-N selection -- the one set of companies allowed to
    advance to Outreach. ``recorded`` is false when the run never recorded one
    (it then has no companies that advance by selection). Read-only.

    ``run_id == 'all'`` answers for the 'All research' view: each company counts
    under the run that most recently scored it, selected there or not."""
    conn = db.connect()
    try:
        # A store that cannot be read is an error (503), never "no selection":
        # Outreach must not report a missing selection for a run that has one.
        if run_id == "all":
            runs: dict[str, Optional[frozenset]] = {}
            domains = []
            for row in db.latest_scores_per_domain(conn):
                if row["run_id"] not in runs:
                    runs[row["run_id"]] = handoff.advancement(conn, row["run_id"], strict=True)
                if row["domain"] in (runs[row["run_id"]] or ()):
                    domains.append(row["domain"])
            return {"run_id": "all", "recorded": True, "top_n": None, "domains": domains}
        checkpoint = handoff.recorded_checkpoint(conn, run_id, strict=True)
        payload = (checkpoint or {}).get("payload") or {}
        recorded = isinstance(payload.get("domains"), list)
        # Companies a person added with the Top N refill advance like selected ones; the recorded selection
        # itself is untouched and still reported as ``recorded_domains``.
        added = handoff.refilled_domains(conn, run_id, strict=True) if recorded else []
        # Tier C companies added to the selection afterwards (csg.tier_c) advance like the selected ones.
        tier_c = handoff.tier_c_domains(conn, run_id, strict=True) if recorded else []
        domains = (list(payload["domains"]) + [d for d in [*added, *tier_c] if d not in payload["domains"]]
                   ) if recorded else []
        return {"run_id": run_id, "recorded": recorded, "top_n": payload.get("top_n") if recorded else None,
                "domains": list(dict.fromkeys(domains)), "recorded_domains": list(payload["domains"]) if recorded else [],
                "refilled": added, **({"tier_c_added": tier_c} if tier_c else {}),
                "beyond_cap": list(payload.get("beyond_cap") or []) if recorded else []}
    except handoff.SelectionReadError as exc:
        raise HTTPException(503, str(exc))
    finally:
        conn.close()


class RefillRequest(BaseModel):
    domains: list[str]
    # The most Hunter searches the person agrees to spend on these companies. Never assumed.
    approved_searches: int = 0


@app.get("/runs/{run_id}/advancement/refill")
def refill_plan(run_id: str) -> dict[str, Any]:
    """What a manual Top N refill would add: the selected companies with no usable email, the next-ranked
    replacements, and the most Hunter searches they could spend. Read-only; nothing is searched or recorded."""
    conn = db.connect()
    try:
        return refill_mod.plan(conn, run_id)
    except handoff.SelectionReadError as exc:
        raise HTTPException(503, str(exc))
    finally:
        conn.close()


@app.post("/runs/{run_id}/advancement/refill")
def refill_apply(run_id: str, req: RefillRequest,
                 idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    """Add the chosen replacements to the run's Top N (a separate record; the original selection is untouched)
    and start the contact lookup for those that need one. Refused unless ``approved_searches`` covers the most
    Hunter searches they could spend."""
    conn = db.connect()
    try:
        added = refill_mod.apply(conn, run_id, [normalize_domain(d) for d in req.domains], req.approved_searches)
    except refill_mod.RefillError as exc:
        raise HTTPException(exc.status, str(exc))
    except handoff.SelectionReadError as exc:
        raise HTTPException(503, str(exc))
    finally:
        conn.close()
    job_id = None
    if added["search_domains"]:
        job = _new_job(kind="contacts", run_id=run_id,
                       payload=ContactsRequest(domains=added["search_domains"]).model_dump(),
                       idempotency_key=idempotency_key, total=len(added["search_domains"]))
        job_id = job.job_id
    return {**added, "job_id": job_id}


@app.get("/runs/{run_id}/companies/{domain}")
def company_detail(run_id: str, domain: str) -> dict[str, Any]:
    """run_id == 'all' resolves to whichever run most recently scored this
    domain, same as the 'All research' Companies list."""
    conn = db.connect()
    try:
        company = db.get_company(conn, domain)
        if not company:
            raise HTTPException(404, f"{domain} not found")
        if run_id == "all":
            matches = [r for r in db.latest_scores_per_domain(conn) if r["domain"] == domain]
            effective_run_id = matches[0]["run_id"] if matches else None
        else:
            effective_run_id = run_id
        scores = [r for r in db.get_scores(conn, effective_run_id) if r["domain"] == domain] if effective_run_id else []
        postings = db.get_validated_postings(conn, domain, run_id=effective_run_id)
        qual = db.get_qualification(conn, domain, effective_run_id) if effective_run_id else None
        qual_attempt = db.get_qualification_attempt(conn, domain, effective_run_id) if effective_run_id else None
        stored_contacts = db.get_contacts(conn, domain)
        # Outreach imports through this route, so it carries contacts only for
        # a company that is ready. Held contacts stay stored, and a person can
        # see them through the review route below.
        # The run's own Top-N selection decides advancement; no selection on
        # record means the full readiness rule applies to everyone.
        state = handoff.selection_state(conn, effective_run_id)
        released = handoff.release(
            conn, run_id=effective_run_id, company=company,
            score_row=scores[0] if scores else None, qualification=qual, contacts=stored_contacts,
            lineage_row=(db.latest_score_for_domain(conn, domain)
                         if stored_contacts and not scores else None),
            selected=state.includes(domain), selection_status=state.status, selected_tiers=state.tiers_for(domain))
        people = contact_relevance.annotate(released.contacts)
        flags = Prospect.compute_outreach_flags(people)
        research_assessment = db.latest_research_assessment(conn, domain)
        company_payload = company.model_dump()
        # Why this company's job sources could not be read (blocked, throttled, script-rendered, an unsupported
        # vendor), worked out from the stored detection record each time it is shown; nothing is stored.
        source_state = source_access.source_status(company_payload.get("research_outcomes"), company.ats_provider,
                                                   getattr(company, "hiring_signal", None))
        company_payload["research_outcomes"] = present_stored_enrichment_summary(
            company_payload.get("research_outcomes") or {},
        )
        # The dossier is assembled from the same stored research the payload
        # already carries; the detail response only needs its compact summary.
        dossier = build_dossier(company, postings=postings)
        payload = {
            "company": company_payload,
            "job_source_status": source_state,
            "research_dossier": dossier_summary(dossier),
            # Which accepted fields their stored evidence supports; only those are labelled Verified.
            "field_support": found_values.support(company),
            "score": scores[0] if scores else None,
            "postings": [{**p.model_dump(mode="json"), **job_display.describe_posting(p)} for p in postings],
            "qualification": qual,
            # None if never attempted; otherwise the latest attempt's
            # {"status": "succeeded"|"failed", "error_reason", "error_detail",
            # "attempt_count", "last_attempted_at"} so the UI can show a
            # distinct "qualification failed, retry" state instead of the
            # generic "not qualified yet" for a company that was actually
            # tried and hit a real error.
            "qualification_attempt": qual_attempt,
            "contacts": people,
            # Where contact discovery stands (found / suitable / confirmed / what to do next), worked out from the
            # stored contacts and Hunter history each time it is shown; it carries no addresses.
            "contact_discovery": contacts_mod.discovery_summary(conn, domain, stored_contacts),
            "research_assessment": research_assessment.model_dump(mode="json") if research_assessment else None,
            # Single source of truth with the JSONL export (see
            # export.to_jsonl / Prospect.compute_outreach_flags): email is
            # required for outreach readiness, LinkedIn is a bonus signal.
            **flags,
            # "selection" says whether the run's recorded selection is known: recorded, none (never
            # recorded) or unreadable (the store could not be read -- retry, do not read it as "none").
            "handoff": {**released.decision.payload(),
                        **({"selection_error": state.error} if state.error else {})},
            **({"handoff_blocked": released.blocked} if released.blocked else {}),
        }
        if released.decision.ready:
            return payload
        # A held company's addresses must not travel in any other part either.
        addresses = [c.get("email") for c in stored_contacts]
        if research_assessment:
            addresses += [p.hunter_email for p in research_assessment.decision_makers]
        return handoff.redact_addresses(jsonable_encoder(payload), addresses)
    finally:
        conn.close()


@app.get("/runs/{run_id}/companies/{domain}/review-contacts")
def company_review_contacts(run_id: str, domain: str) -> dict[str, Any]:
    """Stored contacts for a person to review in the Dashboard, held or not.

    This is not a hand-off route: Outreach does not call it, and listing a
    contact here says nothing about whether it may be emailed -- see
    ``outreach_eligible``.
    """
    detail = company_detail(run_id, domain)
    conn = db.connect()
    try:
        return {
            "domain": domain, "review_only": True,
            "outreach_eligible": bool(detail["outreach_ready"]),
            "reasons": detail["handoff"]["reasons"],
            "review_contacts": db.get_contacts(conn, domain),
        }
    finally:
        conn.close()


@app.get("/runs/{run_id}/companies/{domain}/dossier")
def company_research_dossier(run_id: str, domain: str) -> dict[str, Any]:
    """The Company Research Dossier, assembled from already-stored research.

    Read-only and additive: it adds no research, calls no provider and does not
    touch the company record. ``run_id == 'all'`` resolves the run the same way
    the company-detail route does, so the Dashboard can use either.
    """
    conn = db.connect()
    try:
        company = db.get_company(conn, domain)
        if not company:
            raise HTTPException(404, f"{domain} not found")
        if run_id == "all":
            matches = [r for r in db.latest_scores_per_domain(conn) if r["domain"] == domain]
            effective_run_id = matches[0]["run_id"] if matches else None
        else:
            effective_run_id = run_id
        if effective_run_id:
            postings = db.get_validated_postings(conn, domain, run_id=effective_run_id)
        else:
            postings = db.get_validated_postings(conn, domain)
        return build_dossier(company, postings=postings)
    finally:
        conn.close()


def _outreach_client():
    """A client for the Outreach Agent, or None when OUTREACH_API_BASE is not configured (a standalone
    Research install: there is no Outreach to clean)."""
    from .outreach_client import OutreachClient

    base = load_config().outreach_api_base
    return OutreachClient(base) if base else None


@app.get("/companies/{domain}/delete-plan")
def company_delete_plan(domain: str) -> dict[str, Any]:
    """What `DELETE /companies/{domain}` would remove, counted: the Research records, and (asked of the
    Outreach Agent) its prospect, campaign items, drafts and conversation. Reads only. `refusal` says why a
    delete would be refused right now; `outreach.status` is `ok`, `not_configured` or `unreachable`."""
    from .outreach_client import OutreachClientError

    conn = db.connect()
    try:
        research = db.plan_company_delete(conn, domain)
    finally:
        conn.close()
    if research is None:
        raise HTTPException(404, f"{domain} not found")
    outreach: dict[str, Any]
    client = _outreach_client()
    if client is None:
        outreach = {"status": "not_configured"}
    else:
        try:
            outreach = {"status": "ok", **client.prospect_delete_plan(research["domain"])}
        except OutreachClientError as exc:
            outreach = {"status": "unreachable", "error": exc.detail or str(exc)}
        finally:
            client.close()
    return {"domain": research["domain"], "name": research["name"], "refusal": research["refusal"],
            "research": {k: v for k, v in research.items() if k not in ("domain", "name", "refusal")},
            "outreach": outreach}


@app.delete("/companies/{domain}")
def delete_company(domain: str, confirm_engaged: bool = False) -> dict[str, Any]:
    """Permanently delete one company from the active system, so a later run can discover it again: its
    research records (every run; see db.delete_company for exactly what goes and what is kept) AND its
    Outreach prospect, campaign items, drafts and conversation (`DELETE /prospects/{domain}` there).

    Order, so a failure never leaves an orphan or a half-deleted company the person cannot retry:

    1. Research checks it may delete (409, nothing written: suppression list, unfinished job).
    2. Outreach removes its records (idempotent). If Outreach cannot be reached, or refuses (409: an item
       was already sent or answered and `confirm_engaged` was not given), NOTHING has been deleted anywhere.
    3. Research removes the company. If that fails, the Outreach records are already gone and the company
       is still listed here: the answer says so and the same call can be repeated.

    Without OUTREACH_API_BASE (standalone Research) step 2 is skipped. Historical `research_*` records and
    the `company_deleted` diagnostics event (which carries Outreach's counts) are kept."""
    from .outreach_client import OutreachClientError

    conn = db.connect()
    try:
        try:
            stored_domain = db.check_company_deletable(conn, domain)
        except db.CompanyDeleteRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        if stored_domain is None:
            raise HTTPException(404, f"{domain} not found")

        outreach: dict[str, Any]
        client = _outreach_client()
        if client is None:
            outreach = {"status": "not_configured"}
        else:
            try:
                outreach = {"status": "ok", **client.delete_prospect(stored_domain, acknowledge_engaged=confirm_engaged)}
            except OutreachClientError as exc:
                if exc.status == 409:
                    raise HTTPException(409, exc.detail or str(exc)) from exc
                raise HTTPException(502, (
                    f"Nothing was deleted: the Outreach records for {stored_domain} could not be removed "
                    f"({exc.detail or exc}). Try again when Outreach is reachable.")) from exc
            finally:
                client.close()

        try:
            result = db.delete_company(conn, stored_domain)
        except db.CompanyDeleteRefused as exc:
            raise HTTPException(409, _after_outreach(stored_domain, outreach, str(exc))) from exc
        except Exception as exc:
            raise HTTPException(500, _after_outreach(stored_domain, outreach, f"the research records could not be removed ({exc})")) from exc
    finally:
        conn.close()
    if result is None:  # deleted by someone else between the check and now: Outreach is already clean
        raise HTTPException(404, f"{domain} not found")
    log_event("company_deleted_outreach", domain=stored_domain,
              **{k: v for k, v in outreach.items() if k in ("status", "found", "prospects_removed", "items_removed",
                                                           "engaged_items_removed", "drafts_removed",
                                                           "messages_removed", "events_removed", "campaigns_touched")})
    return {"status": "ok", **result, "outreach": outreach}


def _after_outreach(domain: str, outreach: dict[str, Any], why: str) -> str:
    removed = outreach.get("items_removed") or outreach.get("prospects_removed")
    if removed:
        return (f"The Outreach records for {domain} were already removed, but {why}. "
                "The company is still listed in Research; delete it again to finish.")
    return f"{why[:1].upper()}{why[1:]}. Nothing was deleted; the company is still listed."


@app.get("/companies/{domain}/research-assessment")
def get_company_research_assessment(domain: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        if db.get_company(conn, domain) is None:
            raise HTTPException(404, f"{domain} not found")
        assessment = db.latest_research_assessment(conn, domain)
        return {"assessment": assessment.model_dump(mode="json") if assessment else None}
    finally:
        conn.close()


@app.post("/companies/{domain}/research-assessments")
def create_company_research_assessment(
    domain: str, req: ResearchAssessmentCreateRequest,
) -> dict[str, Any]:
    conn = db.connect()
    try:
        if db.get_company(conn, domain) is None:
            raise HTTPException(404, f"{domain} not found")
        payload = ResearchAssessmentInput.model_validate(req.model_dump(exclude={"source_run_id"}))
        assessment = build_assessment(
            domain, payload,
            assessment_version=db.next_research_assessment_version(conn, domain),
            source_run_id=req.source_run_id,
        )
        db.save_research_assessment(conn, assessment)
        return assessment.model_dump(mode="json")
    finally:
        conn.close()


@app.post("/companies/{domain}/rescore")
def rescore_company_route(domain: str, req: Optional[RescoreRequest] = None) -> dict[str, Any]:
    """Rescore one already-researched company under a new synthetic run_id
    (or an existing one, via `run_id`, to retry `qualify` without rescoring
    again) -- see rescore.py. Writes a NEW `scores` row; the domain's
    original score from its discovery run is left untouched, and no `runs`
    row is created, so this never appears in GET /runs or the resume flow.
    `qualify=true` additionally runs the LLM qualification pass for this one
    domain (tier A/B only, costs real Gemini quota) under the same run_id.
    """
    req = req or RescoreRequest()
    conn = db.connect()
    try:
        cfg = load_config()
        try:
            result = asyncio.run(rescore_mod.rescore_domain(
                conn, cfg, domain, run_id=req.run_id, qualify=req.qualify,
                **({"research_run_id": req.research_run_id} if req.research_run_id else {}),
            ))
        except qualify_mod.QualificationError as exc:
            raise HTTPException(400, str(exc))
        if result["outcome"] == "missing_company":
            raise HTTPException(404, f"{domain} not found")
        if result["outcome"] in ("invalid_run_id", "unknown_research_run"):
            raise HTTPException(400, result["error"])
        if result["outcome"] in ("postings_need_rescan", "postings_unassociated"):
            raise HTTPException(409, result["error"])
        return result
    finally:
        conn.close()


@app.get("/runs/{run_id}/export/excel")
def export_excel_route(run_id: str) -> Response:
    """Downloadable, read-only export -- "Excel: Companies & Contacts" on
    the dashboard. One row per company scored in this run (list-level
    fields only: identity, ICP score/tier, firmographics, ATS/hiring
    signal, contact name/email/title/LinkedIn) -- never the full research
    report. Uses only already-stored data (db.get_scores/contacts_by_domain/
    companies_by_domain); never triggers a new research run. A run with zero
    companies still gets a valid, well-formed workbook with headers only."""
    conn = db.connect()
    try:
        content = export_excel.to_bytes(conn, run_id)
    finally:
        conn.close()
    filename = f"research_companies_{run_id}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/runs/{run_id}/export/pdf")
def export_pdf_route(run_id: str) -> Response:
    """Downloadable, read-only export -- "PDF Reports: All Companies" on the
    dashboard. One full company report per company scored in this run
    (everything CompanyDetail.tsx shows: overview/firmographics with
    provenance, ICP score + dimension breakdown + explanation, pain summary
    + recommended angle, contacts, open requisitions), bundled into a single
    ZIP -- the product owner explicitly said a ZIP of many PDFs is fine for
    a large run. Uses only already-stored data; never triggers a new
    research run. A run with zero companies still returns a valid, empty
    ZIP rather than erroring."""
    conn = db.connect()
    try:
        content = export_pdf.build_zip(conn, run_id)
    finally:
        conn.close()
    filename = f"research_reports_{run_id}.zip"
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _domains_scored_in(conn: db.SupabaseConn, run_id: str) -> Optional[set[str]]:
    """None means "no filtering" (run_id == 'all'); otherwise the set of
    domains scored in that run. saved_companies/contacts/suppression have no
    run_id column of their own (see schema.sql) -- every /runs/{run_id}/...
    route below filters them by intersecting with this set instead."""
    if run_id == "all":
        return None
    return {r["domain"] for r in db.get_scores(conn, run_id)}


# ----------------------------------------------------------------------------
# routes: saved companies -- nested under /runs/{run_id}/saved ('all' = every run)
# ----------------------------------------------------------------------------

@app.get("/runs/{run_id}/saved")
def list_saved(run_id: str) -> list[dict[str, Any]]:
    """Saved companies, enriched with company metadata and their most recent
    score (whichever run produced it) so the UI can render full cards."""
    conn = db.connect()
    try:
        saved = db.get_saved(conn)
        scoped = _domains_scored_in(conn, run_id)
        if scoped is not None:
            saved = [row for row in saved if row["domain"] in scoped]

        companies = db.companies_by_domain(conn, [row["domain"] for row in saved])
        # Group by saved_from_run so each distinct run is fetched once,
        # instead of once per saved company.
        scores_by_run: dict[str, dict[str, dict[str, Any]]] = {}
        for run in {row["saved_from_run"] for row in saved if row.get("saved_from_run")}:
            scores_by_run[run] = {r["domain"]: r for r in db.get_scores(conn, run)}

        out = []
        for row in saved:
            company = companies.get(row["domain"])
            saved_from_run = row.get("saved_from_run")
            score = scores_by_run.get(saved_from_run, {}).get(row["domain"]) if saved_from_run else None
            out.append({
                "domain": row["domain"],
                "saved_from_run": saved_from_run,
                "note": row.get("note"),
                "saved_at": row["saved_at"],
                "company": company.model_dump() if company else None,
                "score": score,
            })
        return out
    finally:
        conn.close()


@app.get("/runs/{run_id}/saved/domains")
def list_saved_domains(run_id: str) -> list[str]:
    """Just the domains -- what the companies table needs to render bookmark state."""
    conn = db.connect()
    try:
        domains = db.saved_domains(conn)
        scoped = _domains_scored_in(conn, run_id)
        if scoped is not None:
            domains &= scoped
        return sorted(domains)
    finally:
        conn.close()


@app.post("/runs/{run_id}/saved")
def save_company(run_id: str, req: SaveRequest) -> dict[str, str]:
    conn = db.connect()
    try:
        db.add_saved(conn, normalize_domain(req.domain), run_id if run_id != "all" else None, req.note)
        return {"status": "ok"}
    finally:
        conn.close()


@app.delete("/runs/{run_id}/saved/{domain}")
def unsave_company(run_id: str, domain: str) -> dict[str, str]:
    conn = db.connect()
    try:
        db.remove_saved(conn, normalize_domain(domain))
        return {"status": "ok"}
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# routes: suppression -- nested under /runs/{run_id}/suppression for URL
# consistency; suppression itself is not run-scoped data (a do-not-contact
# list, see schema.sql), so run_id is accepted but never filters the list --
# only POST records it, purely as provenance of which run you suppressed from.
# ----------------------------------------------------------------------------

@app.get("/runs/{run_id}/suppression")
def list_suppression(run_id: str) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        return db.list_suppression(conn)
    finally:
        conn.close()


@app.post("/runs/{run_id}/suppression")
def suppress_company(run_id: str, req: SuppressRequest) -> dict[str, str]:
    conn = db.connect()
    try:
        db.add_suppression(conn, normalize_domain(req.domain), req.reason)
        return {"status": "ok"}
    finally:
        conn.close()


@app.delete("/runs/{run_id}/suppression/{domain}")
def unsuppress_company(run_id: str, domain: str) -> dict[str, str]:
    conn = db.connect()
    try:
        db.remove_suppression(conn, normalize_domain(domain))
        return {"status": "ok"}
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# routes: settings
# ----------------------------------------------------------------------------

def _icp_basics(cfg) -> dict[str, Any]:
    """Every ICP criterion the Settings page's Built-in ICP card displays.
    Only sweet_min/sweet_max (Employee Size Band) and revenue_sweet_min
    (Revenue Target) are actually editable from there -- see
    config.update_icp_basics for the write side and its docstring for why
    the rest (region, tiers, weights, practice areas, disqualifiers) stay
    file-only edits. Everything below is still returned so the card can show
    the complete picture, just read-only for those fields."""
    financials = cfg.raw.get("financials") or {}
    disqualifiers = cfg.raw.get("disqualifiers") or {}
    return {
        "active_region": cfg.active_region,
        "available_regions": [
            {"key": key, "label": (spec or {}).get("label") or key}
            for key, spec in cfg.regions.items()
        ],
        "sweet_min": int(cfg.size.get("sweet_min", 0)),
        "sweet_max": int(cfg.size.get("sweet_max", 0)),
        "hard_min": int(cfg.size.get("hard_min", 0)),
        "hard_max": int(cfg.size.get("hard_max", 0)),
        "revenue_sweet_min": financials.get("revenue_sweet_min"),
        "funding_preferred": bool(financials.get("funding_preferred")),
        "tier_a_threshold": cfg.tiers.get("A"),
        "tier_b_threshold": cfg.tiers.get("B"),
        "tier_c_threshold": cfg.tiers.get("C"),
        "target_industries": cfg.raw.get("target_industries") or [],
        "practice_areas": [a.key for a in cfg.enabled_areas],
        "require_us_presence": bool(cfg.geo.get("require_us_presence")),
        "min_relevant_reqs": disqualifiers.get("min_relevant_reqs"),
        "competitor_recruiter_req_share": disqualifiers.get("competitor_recruiter_req_share"),
    }


@app.get("/settings")
def get_settings() -> dict[str, Any]:
    """Read-only view of the scoring profile and which LLM/contact-discovery
    API keys are configured. Never returns real key values -- only whether
    each is set, so this is safe to expose over the local API with no auth."""
    cfg = load_config()

    def key_status(name: str) -> dict[str, Any]:
        value = os.environ.get(name)
        return {"name": name, "configured": bool(value), "masked": _mask(value) if value else None}

    return {
        "profile": cfg.raw.get("profile"),
        "weights": cfg.weights,
        "tiers": cfg.tiers,
        "icp_basics": _icp_basics(cfg),
        "api_keys": [
            key_status("GEMINI_API_KEY"),
            key_status("HUNTER_API_KEY"),
            key_status("RESEARCH_SUPABASE_URL"),
            key_status("RESEARCH_SUPABASE_SERVICE_KEY"),
        ],
    }


class IcpBasicsUpdate(BaseModel):
    """Every field is optional -- only the ones provided are changed. These
    are the only two icp.yaml values the Settings page can edit (Employee
    Size Band and Revenue Target) -- see config.ICP_BASIC_FIELD_PATTERNS."""
    sweet_min: Optional[int] = None
    sweet_max: Optional[int] = None
    revenue_sweet_min: Optional[int] = None


@app.patch("/settings/icp")
def update_settings_icp(req: IcpBasicsUpdate) -> dict[str, Any]:
    """Edit a narrow set of safe icp.yaml values in place from the Settings
    page's Built-in ICP card -- see config.update_icp_basics. Only fields
    actually provided (non-None) are changed; the rest of icp.yaml, including
    every hand-written comment, is left byte-for-byte untouched."""
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(400, "no fields to update")
    try:
        cfg = update_icp_basics(fields)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"status": "ok", "icp_basics": _icp_basics(cfg)}


def _mask(value: str) -> str:
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}{'•' * 8}{value[-4:]}"


# ----------------------------------------------------------------------------
# routes: settings > usage (Gemini, Hunter.io, Exa and Serper)
# ----------------------------------------------------------------------------

_USAGE_PROVIDERS = ("gemini", "hunter", "exa", "serper")


def _empty_provider_summary() -> dict[str, Any]:
    return {
        "requests": 0, "successes": 0, "failures": 0, "retries": 0,
        "rate_limited_429": 0, "quota_exhausted": 0, "connection_errors": 0,
        "parse_errors": 0, "other_errors": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        "avg_latency_ms": None,
        # --- AI usage monitoring additions ----------------------------------
        "thinking_tokens": 0, "cached_tokens": 0, "tool_tokens": 0,
        "grounding_requests": 0, "est_cost_usd": 0.0,
        "retry_attempts": 0,  # rows with attempt_no > 1 (repair/retry overhead)
    }


_USAGE_SUM_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "thinking_tokens", "cached_tokens", "tool_tokens",
    "grounding_requests", "est_cost_usd",
)


@app.get("/db-usage")
def database_usage() -> dict[str, Any]:
    """What this server process has asked of the Research database since it started (requests and bytes per table),
    and what a month at that rate would be against the Free Plan's limits. In memory only: reading it costs nothing.
    The Research worker is another process and reports its own on /healthz and in its log."""
    return db_usage.snapshot()


def _usage_rows_for_window(
    since: Optional[str], until: Optional[str], hours: Optional[int], run_id: Optional[str] = None,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Read api_usage for a window, degrading to [] (never 500) if the table or
    its columns are absent. Returns the rows and the effective `since`."""
    from datetime import datetime, timedelta, timezone

    if since is None and hours is not None:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    try:
        conn = db.connect()
        try:
            run = {"run_id": run_id} if run_id else {}
            if until:
                rows = db.api_usage_between(conn, since, until, **run)
            elif since:
                rows = db.api_usage_since(conn, since, **run)
            else:
                rows = db.api_usage_all(conn, **run)
        finally:
            conn.close()
    except db.SupabaseError:
        rows = []
    return rows, since


def _is_full_month_window(since: Optional[str], until: Optional[str]) -> bool:
    """True when the window is a single calendar month (so the monthly grounding
    free allowance applies exactly once). Conservatively False when either bound
    is missing or unparseable -- the grounding estimate is then only approximate
    and the dashboard says so."""
    from datetime import datetime, timezone

    if not since or not until:
        return False
    try:
        a = datetime.fromisoformat(since.replace("Z", "+00:00"))
        b = datetime.fromisoformat(until.replace("Z", "+00:00"))
    except ValueError:
        return False
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return (
        a.year == b.year and a.month == b.month
        and a.day == 1 and a.hour == 0 and a.minute == 0
    )


@app.get("/settings/usage")
def get_usage(
    hours: Optional[int] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    group_by: Optional[str] = None,
    run_id: Optional[str] = None,
 tz_offset: Optional[int] = None,) -> dict[str, Any]:
    """Usage/quota rollup for Gemini, Hunter.io, Exa and Serper, for the
    Settings > Usage tab. Reads api_usage rows written best-effort by
    usage_tracker.py -- this table is purely observational, so an
    empty/missing table just means "no data yet", never an error surfaced to
    the caller.

    Three ways to scope the window, matching the tab's filter:
    - `since` (an ISO timestamp, e.g. a run's started_at) -- used verbatim as
      the cutoff. This is how "Latest Research Run" is implemented: the
      frontend already has every run's started_at from listRuns(), so it
      passes the latest one's directly rather than this endpoint needing to
      know anything about runs.
    - `hours` alone -- cutoff is now-hours (e.g. 24*7 for "Last 7 Days").
    - neither -- "All Time", no lower time bound at all.
    `since` wins if both are somehow passed.

    `run_id` keeps only that research run's requests, whenever they were made (later qualification and
    drafting included), and may be combined with any window. A run's searches are counted at list price:
    the free monthly allowance belongs to the account, not to a run.

    Returns both a per-provider summary (for the tab's top-line cards) and a
    day-bucketed time series per provider (for the "usage over time" chart).
    """
    rows, since = _usage_rows_for_window(since, until, hours, run_id)
    from . import usage_insights
    rows = usage_insights.to_local(usage_insights.fill_costs(rows), tz_offset)

    summary: dict[str, dict[str, Any]] = {p: _empty_provider_summary() for p in _USAGE_PROVIDERS}
    daily: dict[str, dict[str, dict[str, Any]]] = {p: {} for p in _USAGE_PROVIDERS}
    latency_totals: dict[str, list[int]] = {p: [] for p in _USAGE_PROVIDERS}
    # Grounding requests per CALENDAR MONTH (gemini only), so the monthly free
    # allowance is applied once per month rather than once per window.
    grounding_by_month: dict[str, int] = {}

    for r in rows:
        provider = r.get("provider")
        if provider not in summary:
            continue
        s = summary[provider]
        if provider == "gemini":
            g = r.get("grounding_requests")
            if isinstance(g, (int, float)) and not isinstance(g, bool):
                month = (r.get("created_at") or "")[:7] or "unknown"
                grounding_by_month[month] = grounding_by_month.get(month, 0) + int(g)
        s["requests"] += 1
        if r.get("success"):
            s["successes"] += 1
        else:
            s["failures"] += 1
            kind = r.get("error_kind") or "other"
            key = {
                "rate_limited": "rate_limited_429",
                "quota_exhausted": "quota_exhausted",
                "connection_error": "connection_errors",
                "parse_error": "parse_errors",
            }.get(kind, "other_errors")
            s[key] += 1
        s["retries"] += r.get("retry_count") or 0
        if (r.get("attempt_no") or 1) > 1:
            s["retry_attempts"] += 1
        for f in _USAGE_SUM_FIELDS:
            v = r.get(f)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                s[f] += v
        if r.get("latency_ms") is not None:
            latency_totals[provider].append(r["latency_ms"])

        day = (r.get("created_at") or "")[:10]
        if day:
            bucket = daily[provider].setdefault(
                day, {"requests": 0, "failures": 0, "total_tokens": 0, "est_cost_usd": 0.0,
                      "grounding_requests": 0})
            bucket["requests"] += 1
            if not r.get("success"):
                bucket["failures"] += 1
            bucket["total_tokens"] += r.get("total_tokens") or 0
            bucket["est_cost_usd"] += r.get("est_cost_usd") or 0.0
            bucket["grounding_requests"] += r.get("grounding_requests") or 0

    for p in _USAGE_PROVIDERS:
        lat = latency_totals[p]
        if lat:
            summary[p]["avg_latency_ms"] = round(sum(lat) / len(lat))
        summary[p]["est_cost_usd"] = round(summary[p]["est_cost_usd"], 6)

    from . import cost as _cost, usage_insights
    # Grounding (Google Search) is the single largest Vertex line item and is a
    # per-query charge with a free allowance granted PER CALENDAR MONTH, so cost
    # is computed month-by-month (the allowance applies once per month, not once
    # per window): a two-month window frees 2x, a sub-month window still frees one
    # month. `months` lets the dashboard show the per-month split.
    gemini_grounding = summary.get("gemini", {}).get("grounding_requests", 0)
    g_rates = _cost.grounding_rates()
    per_query = (g_rates or {}).get("per_thousand_after", 14.0) / 1000.0
    grounding_block: Optional[dict[str, Any]] = None
    if g_rates is not None:
        # One run is priced at list price: the free allowance belongs to the account and month.
        free = 0 if run_id else g_rates["free_requests_per_month"]
        n_months = max(len(grounding_by_month), 1)
        billable_total = sum(max(c - free, 0) for c in grounding_by_month.values())
        grounding_block = {
            "requests": gemini_grounding,
            "free_requests_per_month": free,
            "per_thousand_after": g_rates["per_thousand_after"],
            "months_covered": len(grounding_by_month),
            "free_allowance_total": free * n_months,
            "billable_requests": billable_total,
            "est_cost_usd": round(gemini_grounding * per_query, 6),   # list price
            # What the same searches would cost if the whole monthly allowance were still free. The
            # allowance is the account's, so it says nothing about one run, and this is not the bill.
            "after_allowance_usd": None if run_id else _cost.grounding_cost_by_month(grounding_by_month),
            "by_month": [
                {"month": m, "requests": c, "billable": max(c - free, 0)}
                for m, c in sorted(grounding_by_month.items())
            ],
            "full_month_window": _is_full_month_window(since, until),
        }

    return {
        "window_hours": hours,
        "since": since,
        "until": until,
        "units": usage_insights.units(rows, per_query),
        "services": usage_insights.services(rows, per_query),
        "history": usage_insights.history(rows),
        "alerts": usage_insights.alerts(rows, per_query),
        "filter_options": usage_insights.filter_options(rows),
        "cost_is_estimate": True,
        "pricing_version": _cost.pricing_version(),
        "dropped_records": usage_tracker.dropped_records(),
        "grounding": grounding_block,
        "breakdown": usage_insights.breakdown(usage_insights.metered(rows), group_by),
        "group_by": group_by if group_by in usage_insights.GROUP_KEYS else None,
        "providers": {
            p: {
                **summary[p],
                "daily": [
                    {"date": day, **counts, "est_cost_usd": round(counts.get("est_cost_usd", 0.0), 6)}
                    for day, counts in sorted(daily[p].items())
                ],
            }
            for p in _USAGE_PROVIDERS
        },
    }


@app.get("/settings/usage/runs")
def get_usage_runs() -> list[dict[str, Any]]:
    """Every saved research run, for the usage panel's run filter."""
    try:
        conn = db.connect()
        try:
            return db.usage_runs(conn)
        finally:
            conn.close()
    except db.SupabaseError:
        return []


@app.get("/settings/usage/log")
def get_usage_log(
    since: Optional[str] = None,
    until: Optional[str] = None,
    before_id: Optional[int] = None,
    limit: int = 100,
    provider: Optional[str] = None,
    agent: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    domain: Optional[str] = None,
    run_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    success: Optional[bool] = None,
) -> dict[str, Any]:
    """One keyset-paginated page of individual usage rows, newest first. Pass the
    returned `next_before_id` to fetch the following page. No prompt/response text
    is stored or returned -- counts, ids and the cost estimate only."""
    try:
        conn = db.connect()
        try:
            rows = db.api_usage_log_page(
                conn, since_iso=since, until_iso=until, before_id=before_id,
                limit=limit, provider=provider, agent=agent, stage=stage,
                model=model, domain=domain, run_id=run_id, campaign_id=campaign_id, success=success)
        finally:
            conn.close()
    except db.SupabaseError:
        rows = []
    from . import usage_insights
    rows = usage_insights.fill_costs(rows)
    next_before = rows[-1]["id"] if rows and "id" in rows[-1] else None
    return {
        "rows": rows,
        "next_before_id": next_before,
        "has_more": len(rows) >= max(1, min(int(limit), 500)),
        "cost_is_estimate": True,
    }


@app.get("/settings/usage/export")
def export_usage(
    format: str = "csv",
    kind: str = "log",
    since: Optional[str] = None,
    until: Optional[str] = None,
    hours: Optional[int] = None,
    group_by: Optional[str] = None,
    provider: Optional[str] = None,
    agent: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    domain: Optional[str] = None,
    run_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    success: Optional[bool] = None,
 tz_offset: Optional[int] = None,) -> Response:
    """Download usage as CSV or Excel. `kind=log` (every/filtered row) or
    `kind=summary` (aggregated by `group_by`). Honours the same filters as the
    panel so 'export what I'm looking at' works. Cost columns are estimates."""
    from . import usage_export

    fmt = (format or "csv").lower()
    if fmt not in ("csv", "xlsx"):
        raise HTTPException(status_code=400, detail="format must be csv or xlsx")

    filters = dict(provider=provider, agent=agent, stage=stage, model=model,
                   domain=domain, run_id=run_id, campaign_id=campaign_id, success=success)

    if kind == "summary":
        from . import usage_insights
        gb = group_by if group_by in usage_insights.GROUP_KEYS else "stage"
        rows, _ = _usage_rows_for_window(since, until, hours, run_id)
        rows = usage_insights.to_local(usage_insights.fill_costs(rows), tz_offset)
        summary_rows = usage_insights.breakdown(usage_insights.filter_rows(rows, **filters), gb) or []
        content = (usage_export.summary_xlsx(summary_rows, gb) if fmt == "xlsx"
                   else usage_export.summary_csv(summary_rows, gb))
        base = f"ai-usage-by-{gb}"
    else:
        if since is None and hours is not None:
            from datetime import datetime, timedelta, timezone
            since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        content = (usage_export.log_xlsx(since=since, until=until, tz_offset=tz_offset, **filters) if fmt == "xlsx"
                   else usage_export.log_csv(since=since, until=until, tz_offset=tz_offset, **filters))
        base = "ai-usage-log"

    if fmt == "xlsx":
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{base}.xlsx"
    else:
        media = "text/csv"
        filename = f"{base}.csv"
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ----------------------------------------------------------------------------
# routes: analytics
# ----------------------------------------------------------------------------

def _aggregate_analytics(rows: list[dict[str, Any]], run_id: str) -> dict[str, Any]:
    """Shared aggregation for both the single-run and all-runs analytics
    routes -- same arithmetic, just given a different set of score rows."""
    tiers: dict[str, int] = {"A": 0, "B": 0, "C": 0, "D": 0}
    industries: dict[str, dict[str, Any]] = {}
    providers: dict[str, int] = {}
    dimension_totals: dict[str, float] = {}
    dimension_counts: dict[str, int] = {}
    score_buckets = {f"{lo}-{lo + 9}": 0 for lo in range(0, 100, 10)}
    scatter = []

    for r in rows:
        tiers[r["tier"]] = tiers.get(r["tier"], 0) + 1

        ind = r.get("industry") or "Unknown"
        bucket = industries.setdefault(ind, {"industry": ind, "count": 0, "score_sum": 0.0})
        bucket["count"] += 1
        bucket["score_sum"] += r["score"]

        provider = r.get("ats_provider") or "none"
        providers[provider] = providers.get(provider, 0) + 1

        for dim, val in (r.get("dimensions") or {}).items():
            dimension_totals[dim] = dimension_totals.get(dim, 0.0) + val
            dimension_counts[dim] = dimension_counts.get(dim, 0) + 1

        lo = min(int(r["score"] // 10) * 10, 90)
        score_buckets[f"{lo}-{lo + 9}"] += 1

        metrics = r.get("metrics") or {}
        reqs = metrics.get("req_count")
        if isinstance(reqs, (int, float)):
            scatter.append({
                "domain": r["domain"],
                "reqs": reqs,
                "score": r["score"],
                "tier": r["tier"],
                "median_age": metrics.get("median_age_days"),
                # A reqs==0 point plotted here is ambiguous on its own -- a
                # confirmed empty board and an exhausted/undetectable job
                # signal both land at x=0. hiring_signal lets the chart (or
                # anyone reading this payload) tell them apart rather than
                # reading every x=0 dot as "confirmed no openings". See
                # models.HiringSignal / scoring.py's module docstring.
                "hiring_signal": r.get("hiring_signal"),
            })

    top_industries = sorted(
        (
            {
                "industry": v["industry"],
                "count": v["count"],
                "avg_score": round(v["score_sum"] / v["count"], 1),
            }
            for v in industries.values()
        ),
        key=lambda x: x["count"],
        reverse=True,
    )[:8]

    return {
        "run_id": run_id,
        "total": len(rows),
        "avg_score": round(sum(r["score"] for r in rows) / len(rows), 1) if rows else 0,
        "tiers": [{"tier": k, "count": v} for k, v in sorted(tiers.items())],
        "industries": top_industries,
        "providers": [{"provider": k, "count": v} for k, v in sorted(providers.items(), key=lambda kv: -kv[1])],
        "dimensions": [
            {"dimension": k, "avg": round(dimension_totals[k] / dimension_counts[k], 2)}
            for k in sorted(dimension_totals)
        ],
        "score_distribution": [{"bucket": k, "count": v} for k, v in score_buckets.items()],
        "scatter": scatter,
    }


@app.get("/runs/{run_id}/analytics")
def run_analytics(run_id: str) -> dict[str, Any]:
    """Pre-aggregated chart data for the analytics page. run_id == 'all'
    aggregates across every run's scores combined."""
    conn = db.connect()
    try:
        rows = db.all_scores(conn) if run_id == "all" else db.get_scores(conn, run_id)
        result = _aggregate_analytics(rows, run_id)
        # A point at zero open roles says why, when no role was confirmed (the same reason the company list shows).
        unconfirmed = [p for p in result["scatter"] if not p.get("reqs") and p.get("hiring_signal") != "confirmed"]
        if unconfirmed:
            by_domain = {r["domain"]: r for r in rows}
            reasons = _job_source_reasons(conn, [by_domain[p["domain"]] for p in unconfirmed if p["domain"] in by_domain])
            for point in unconfirmed:
                jobs = (reasons.get(point["domain"]) or {}).get("jobs")
                if jobs:
                    point["jobs_reason"] = {"code": jobs["code"], "label": jobs["label"]}
        return result
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# routes: qualify / contacts -- nested under /runs/{run_id}/...
# ----------------------------------------------------------------------------

@app.post("/runs/{run_id}/qualify")
def start_qualify(run_id: str, req: QualifyRequest, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    conn = db.connect()
    try:
        # A named company is qualified whatever its eligible tier; a whole-run request keeps to the run's tiers.
        req.tiers = req.tiers or (list(handoff.SELECTABLE_TIERS) if req.domains
                                  else handoff.manual_tiers(conn, run_id))
        pending = qualify_mod.pending_rows(conn, run_id, req.tiers, force=req.force, domains=req.domains)
        if not pending:
            blocked = qualify_mod.blocked_domains(conn, run_id, req.tiers, req.domains)
            return {"job_id": None, "message": "nothing to qualify",
                    **({"blocked_lineage_missing": blocked} if blocked else {})}
        provider = qualify_mod.backend_name()
    except qualify_mod.QualificationError as exc:
        raise HTTPException(400, str(exc))
    finally:
        conn.close()

    job = _new_job(kind="qualify", run_id=run_id, payload=req.model_dump(),
                   idempotency_key=idempotency_key, total=len(pending))
    return {"job_id": job.job_id, "provider": provider, "companies": len(pending)}


@app.get("/runs/{run_id}/qualify/failed")
def list_failed_qualifications(run_id: str) -> list[dict[str, Any]]:
    """Tier A/B companies in `run_id` whose last qualification attempt
    failed and have not since succeeded -- drives the Dashboard's "N
    qualifications failed, retry" affordance on both the Prospects/Companies
    list and the Company Profile page."""
    conn = db.connect()
    try:
        return qualify_mod.failed_rows(conn, run_id)
    finally:
        conn.close()


@app.post("/runs/{run_id}/qualify/retry-failed")
def start_qualify_retry(run_id: str, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    conn = db.connect()
    try:
        pending = qualify_mod.failed_rows(conn, run_id)
        if not pending:
            return {"job_id": None, "message": "nothing to retry"}
        provider = qualify_mod.backend_name()
    except qualify_mod.QualificationError as exc:
        raise HTTPException(400, str(exc))
    finally:
        conn.close()

    job = _new_job(kind="qualify", run_id=run_id, payload={"run_id": run_id},
                   idempotency_key=idempotency_key, total=len(pending))
    return {"job_id": job.job_id, "provider": provider, "companies": len(pending)}


@app.get("/runs/{run_id}/advance")
def advance_plan(run_id: str, tiers: Optional[str] = None, limit: Optional[int] = None,
                 summary: bool = False) -> dict[str, Any]:
    """What continuing this run would select and cost in Hunter searches. Read-only. ``summary`` answers only
    whether there is anything to offer, without reading company records."""
    conn = db.connect()
    try:
        return advance.overview(conn, run_id) if summary else advance.plan(conn, run_id, tiers, limit)
    except advance.AdvanceError as exc:
        raise HTTPException(exc.status, str(exc))
    except handoff.SelectionReadError as exc:
        raise HTTPException(503, str(exc))
    finally:
        conn.close()


@app.post("/runs/{run_id}/advance")
def start_advance(run_id: str, req: AdvanceRequest,
                  idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    """Select (once), qualify, find contacts and hand off to Outreach, without repeating research."""
    conn = db.connect()
    try:
        active = db._active_job_states(conn, run_id)
        if active:
            raise HTTPException(409, f"this run still has unfinished work ({', '.join(active)}); wait for it to finish")
        current = advance.check(conn, run_id, req.tiers, req.limit)
    except advance.AdvanceError as exc:
        raise HTTPException(exc.status, str(exc))
    except handoff.SelectionReadError as exc:
        raise HTTPException(503, str(exc))
    finally:
        conn.close()

    job = _new_job(kind="advance", run_id=run_id, payload=req.model_dump(), idempotency_key=idempotency_key,
                   total=len(current["companies"]))
    return {"job_id": job.job_id, "companies": len(current["companies"])}


@app.post("/runs/{run_id}/contacts")
def start_contacts(run_id: str, req: ContactsRequest, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    conn = db.connect()
    try:
        req.tiers = req.tiers or handoff.manual_tiers(conn, run_id)
        domains, outside = _contact_candidates(conn, run_id, req)
        pending = domains if req.force else [d for d in domains if not db.has_acceptable_contact(conn, d)]
        if not pending:
            left_out = "; ".join(f"{d} is {why}" for d, why in outside.items())
            return {"job_id": None, "message": "nothing to look up" + (f": {left_out}" if left_out else "")}
    finally:
        conn.close()

    job = _new_job(kind="contacts", run_id=run_id, payload=req.model_dump(),
                   idempotency_key=idempotency_key, total=len(pending))
    return {"job_id": job.job_id, "companies": len(pending)}


@app.get("/runs/{run_id}/contacts")
def list_contacts(run_id: str) -> list[dict[str, Any]]:
    """Every contact discovered so far -- what the Contacts page renders as a
    flat table. run_id == 'all' returns every contact across every run;
    otherwise filtered to domains scored in that run (contacts has no run_id
    column of its own -- a person's email doesn't change between runs)."""
    conn = db.connect()
    try:
        rows = db.all_contacts(conn)
        scoped = _domains_scored_in(conn, run_id)
        if scoped is not None:
            rows = [r for r in rows if r["domain"] in scoped]
        return rows
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# job status + progress streaming
# ----------------------------------------------------------------------------

def _job_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    snapshot = {
        "job_id": row["job_id"], "kind": row["kind"], "run_id": row.get("run_id"),
        "status": row["status"], "done": row.get("done", 0), "total": row.get("total", 0),
        "current_domain": row.get("current_domain"),
        "result": present_discover_result(row.get("result")) if isinstance(row.get("result"), dict) else row.get("result"),
        "error": row.get("error"),
        # Presentation metadata only: clients order overlapping poll/socket
        # responses by this value so an old poll cannot regress the UI.
        "updated_at": row.get("updated_at"),
    }
    if row.get("quota_blocked_until") is not None:
        snapshot["quota_blocked_until"] = row["quota_blocked_until"]
    return snapshot


@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = jobs.get(conn, job_id)
    finally:
        conn.close()
    if not row:
        log_event("job_status_missing", job_id=job_id, status="not_found")
        raise HTTPException(404, "job not found")
    snap = _job_snapshot(row)
    # Server log only: written to the database, this was one row per poll of every open page.
    log_only("job_status_read", job_id=job_id, status=snap["status"], done=snap["done"], total=snap["total"],
             worker_id=row.get("worker_id"), lease_until=row.get("lease_until"))
    return snap


@app.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = jobs.get(conn, job_id)
        if not row:
            raise HTTPException(404, "job not found")
        if row.get("kind") != "discover":
            raise HTTPException(409, "Only research discovery jobs can be cancelled here")
        if row.get("status") in ("pending", "running"):
            jobs.cancel(conn, job_id)
            row = jobs.get(conn, job_id)
        if not row:
            raise HTTPException(404, "job not found")
        snapshot = _job_snapshot(row)
        log_event("job_cancel_requested", **snapshot)
        return snapshot
    finally:
        conn.close()


@app.post("/jobs/{job_id}/resume")
def resume_quota_blocked_job(job_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = jobs.get(conn, job_id)
        if not row:
            raise HTTPException(404, "job not found")
        if row.get("status") in ("pending", "running"):
            return _job_snapshot(row)
        if row.get("status") != "quota_blocked" or not jobs.resume_quota_blocked(conn, job_id):
            raise HTTPException(409, "job is not quota-blocked")
    finally:
        conn.close()
    resume_global_quota()
    return job_status(job_id)


@app.get("/gemini-queue")
def gemini_queue_status() -> dict[str, Any]:
    return scheduler_status()


@app.post("/gemini-queue/resume")
def resume_gemini_queue() -> dict[str, Any]:
    resumed = resume_global_quota()
    conn = db.connect()
    try:
        resumed["resumed_jobs"] = jobs.resume_all_quota_blocked(conn)
    finally:
        conn.close()
    return resumed


# How often an open progress socket looks at the job, and how long it may stay silent: an unchanged snapshot is sent
# again after _WS_HEARTBEAT_SECONDS, which is how the browser knows the socket still delivers (Dashboard jobMonitor.ts).
_WS_CHECK_SECONDS = 3.0
_WS_HEARTBEAT_SECONDS = 15.0


class _JobView:
    """One job as its watchers on this server see it: however many sockets are open, the job is looked at once per
    interval, and its row is read in full only when its status or update time moved."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.watchers = 0
        self._lock = threading.Lock()
        self._snapshot: Optional[dict[str, Any]] = None
        self._checked_at = 0.0

    def read(self) -> dict[str, Any]:
        """The current snapshot. Raises like `job_status` when the job is gone or cannot be read."""
        with self._lock:
            now = time.monotonic()
            # A little under the interval, so a watcher waking slightly early still looks for itself.
            if self._snapshot is not None and now - self._checked_at < _WS_CHECK_SECONDS * 0.8:
                return self._snapshot
            if self._snapshot is None or self._moved():
                self._snapshot = job_status(self.job_id)
            self._checked_at = now
            return self._snapshot

    def _moved(self) -> bool:
        """False only when the light check positively shows the same row; any doubt reads the whole row."""
        assert self._snapshot is not None
        if not self._snapshot.get("updated_at"):
            return True
        try:
            conn = db.connect()
            try:
                seen = jobs.peek(conn, self.job_id)
            finally:
                conn.close()
        except Exception:
            return True
        return seen != (self._snapshot["status"], self._snapshot["updated_at"])


_JOB_VIEWS: dict[str, _JobView] = {}
_JOB_VIEWS_LOCK = threading.Lock()


@contextlib.contextmanager
def _watching(job_id: str):
    with _JOB_VIEWS_LOCK:
        view = _JOB_VIEWS.setdefault(job_id, _JobView(job_id))
        view.watchers += 1
    try:
        yield view
    finally:
        with _JOB_VIEWS_LOCK:
            view.watchers -= 1
            if view.watchers <= 0:
                _JOB_VIEWS.pop(job_id, None)


@app.websocket("/jobs/{job_id}/ws")
async def job_progress_ws(websocket: WebSocket, job_id: str) -> None:
    with _watching(job_id) as view:
        await _stream_job(websocket, view)


async def _stream_job(websocket: WebSocket, view: _JobView) -> None:
    await websocket.accept()
    try:
        last_snapshot = await asyncio.to_thread(view.read)
    except HTTPException:
        await websocket.close(code=4404)
        return

    try:
        await websocket.send_text(json.dumps(last_snapshot))
        if last_snapshot["status"] in ("done", "error", "cancelled", "quota_blocked"):
            return
        sent_at = time.monotonic()
        while True:
            await asyncio.sleep(_WS_CHECK_SECONDS)
            snap = await asyncio.to_thread(view.read)
            if snap == last_snapshot and time.monotonic() - sent_at < _WS_HEARTBEAT_SECONDS:
                continue
            last_snapshot = snap
            sent_at = time.monotonic()
            await websocket.send_text(json.dumps(snap))
            if snap["status"] in ("done", "error", "cancelled", "quota_blocked"):
                break
    except WebSocketDisconnect:
        pass
