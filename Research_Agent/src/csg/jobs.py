"""Durable job state and conditional worker claims for Supabase-backed jobs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid
from typing import Any, Optional

from .db import SupabaseConn, utcnow

TABLE = "agent_jobs"
CHECKPOINT_TABLE = "agent_job_checkpoints"
# How long a job waits for a worker that went away without a word. Renewed every minute while the worker is alive.
LEASE_SECONDS = 300


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def create(
    conn: SupabaseConn,
    *,
    kind: str,
    payload: dict[str, Any],
    run_id: Optional[str] = None,
    total: int = 0,
    idempotency_key: Optional[str] = None,
    status: str = "pending",
) -> dict[str, Any]:
    """Insert a durable job row. `status` defaults to "pending", which is what
    every existing caller wants; the domain-scoped resume path opens its rows
    as "reserving" so the worker cannot claim them until arbitration finishes
    (see api._start_scoped_resume).
    """
    job_id = str(uuid.uuid4())
    now = utcnow()
    row = {
        "job_id": job_id, "kind": kind, "run_id": run_id,
        "status": status, "done": 0, "total": total,
        "request_payload": payload, "idempotency_key": idempotency_key,
        "created_at": _iso(now), "updated_at": _iso(now),
    }
    if idempotency_key:
        existing = getattr(conn, "select", None)
        if callable(existing):
            rows = conn.select(TABLE, idempotency_key=f"eq.{idempotency_key}", limit=1)
            if rows:
                rows[0]["_created"] = False
                return rows[0]
    insert = getattr(conn, "insert_if_absent", None)
    if callable(insert):
        result = conn.insert_if_absent(
            TABLE, [row], "idempotency_key" if idempotency_key else "job_id",
        )
        if result:
            result[0]["_created"] = True
            return result[0]
        if idempotency_key:
            rows = conn.select(TABLE, idempotency_key=f"eq.{idempotency_key}", limit=1)
            if rows:
                rows[0]["_created"] = False
                return rows[0]
    row["_created"] = True
    return row


def get(conn: SupabaseConn, job_id: str) -> Optional[dict[str, Any]]:
    rows = conn.select(TABLE, job_id=f"eq.{job_id}", limit=1)
    return rows[0] if rows else None


def peek(conn: SupabaseConn, job_id: str) -> Optional[tuple[Any, Any]]:
    """``(status, updated_at)`` of a job, or None when it does not exist. Every write to a job row stamps
    ``updated_at``, so an unchanged pair means an unchanged job: a watcher reads the whole row only when it moves."""
    rows = conn.select(TABLE, job_id=f"eq.{job_id}", select="status,updated_at", limit=1)
    return (rows[0].get("status"), rows[0].get("updated_at")) if rows else None


def owns(conn: SupabaseConn, job_id: str, worker_id: str) -> bool:
    # Asked many times during a run, so only the three columns that decide it are read (never the job's result).
    rows = conn.select(TABLE, job_id=f"eq.{job_id}", select="status,worker_id,lease_until", limit=1)
    row = rows[0] if rows else None
    if not row or row.get("status") != "running" or row.get("worker_id") != worker_id:
        return False
    lease_until = row.get("lease_until")
    if not lease_until:
        return False
    if isinstance(lease_until, str):
        lease_until = datetime.fromisoformat(lease_until.replace("Z", "+00:00"))
    if lease_until.tzinfo is not None:
        lease_until = lease_until.astimezone(timezone.utc).replace(tzinfo=None)
    return lease_until > utcnow()


# A job a worker may take, by status: the column that must lie in the past. Listed in the order they are offered.
_DUE_COLUMN = {"pending": "updated_at", "running": "lease_until", "quota_blocked": "quota_blocked_until"}


def _due_at(row: dict[str, Any]) -> str:
    return str(row.get("created_at" if row.get("status") == "pending" else _DUE_COLUMN[row["status"]]) or "")


def recoverable(conn: SupabaseConn, limit: int = 50) -> list[dict[str, Any]]:
    """Jobs a worker may claim now: pending ones whose delay has passed, running ones whose lease has lapsed and
    quota-blocked ones whose wait is over -- in that order, oldest first. ONE request, because an idle worker asks
    this all day. It only finds candidates: `claim` re-checks every condition atomically before any work starts."""
    now = _iso(utcnow())
    due = ",".join(f'and(status.eq.{status},{column}.lt."{now}")' for status, column in _DUE_COLUMN.items())
    rows = conn.select(TABLE, **{"or": f"({due})"}, order="created_at.asc", limit=limit * len(_DUE_COLUMN))
    order = list(_DUE_COLUMN)
    return sorted((r for r in rows if r.get("status") in _DUE_COLUMN),
                  key=lambda r: (order.index(r["status"]), _due_at(r)))


def claim(conn: SupabaseConn, job_id: str, worker_id: str) -> bool:
    now = utcnow()
    payload = {
        "status": "running",
        "worker_id": worker_id,
        "started_at": _iso(now),
        "lease_until": _iso(now + timedelta(seconds=LEASE_SECONDS)),
        "quota_blocked_until": None,
        "updated_at": _iso(now),
    }
    rows = conn.update_returning(
        TABLE,
        payload,
        job_id=f"eq.{job_id}", status="eq.pending",
    )
    if rows:
        return True
    rows = conn.update_returning(
        TABLE,
        payload,
        job_id=f"eq.{job_id}", status="eq.running", lease_until=f"lt.{_iso(now)}",
    )
    if rows:
        return True
    rows = conn.update_returning(
        TABLE,
        payload,
        job_id=f"eq.{job_id}", status="eq.quota_blocked",
        quota_blocked_until=f"lt.{_iso(now)}",
    )
    return bool(rows)


def cancel(conn: SupabaseConn, job_id: str) -> bool:
    """Atomically cancel a job that has not already reached a terminal state."""
    now = utcnow()
    rows = conn.update_returning(
        TABLE,
        {
            "status": "cancelled",
            "error": "Cancelled by user.",
            "finished_at": _iso(now),
            "lease_until": None,
            "updated_at": _iso(now),
        },
        job_id=f"eq.{job_id}",
        status="in.(pending,running)",
    )
    return bool(rows)


def requeue(conn: SupabaseConn, job_id: str, worker_id: str, *, delay_seconds: float) -> bool:
    """Return a live owned job to pending after a retryable downstream failure."""
    now = utcnow()
    rows = conn.update_returning(
        TABLE,
        {
            "status": "pending",
            "worker_id": None,
            "lease_until": None,
            "error": None,
            "quota_blocked_until": None,
            "updated_at": _iso(now + timedelta(seconds=max(0.0, delay_seconds))),
        },
        job_id=f"eq.{job_id}",
        status="eq.running",
        worker_id=f"eq.{worker_id}",
        lease_until=f"gt.{_iso(now)}",
    )
    return bool(rows)


def release(conn: SupabaseConn, job_id: str, worker_id: str) -> bool:
    """End this worker's lease now. The job stays "running", so whoever takes it resumes it rather than starts it."""
    now = _iso(utcnow())
    return bool(conn.update_returning(
        TABLE, {"lease_until": now, "updated_at": now},
        job_id=f"eq.{job_id}", status="eq.running", worker_id=f"eq.{worker_id}", lease_until=f"gt.{now}",
    ))


def update(conn: SupabaseConn, job_id: str, worker_id: str, **fields: Any) -> bool:
    now = utcnow()
    fields["updated_at"] = _iso(now)
    if fields.get("status") in ("done", "error"):
        fields["finished_at"] = _iso(now)
        fields["lease_until"] = None
        fields["quota_blocked_until"] = None
    elif fields.get("status") == "quota_blocked":
        fields["lease_until"] = None
        fields["worker_id"] = None
    elif fields.get("status") == "running":
        fields["lease_until"] = _iso(now + timedelta(seconds=LEASE_SECONDS))
    rows = conn.update_returning(
        TABLE, fields, job_id=f"eq.{job_id}", worker_id=f"eq.{worker_id}",
        status="eq.running", lease_until=f"gt.{_iso(now)}",
    )
    return bool(rows)


def resume_quota_blocked(conn: SupabaseConn, job_id: str) -> bool:
    now = utcnow()
    rows = conn.update_returning(
        TABLE,
        {"status": "pending", "worker_id": None, "lease_until": None,
         "quota_blocked_until": None, "error": None, "updated_at": _iso(now)},
        job_id=f"eq.{job_id}", status="eq.quota_blocked",
    )
    return bool(rows)


def resume_all_quota_blocked(conn: SupabaseConn) -> int:
    now = utcnow()
    rows = conn.update_returning(
        TABLE,
        {"status": "pending", "worker_id": None, "lease_until": None,
         "quota_blocked_until": None, "error": None, "updated_at": _iso(now)},
        status="eq.quota_blocked",
    )
    return len(rows)


def get_checkpoint(conn: SupabaseConn, job_id: str, checkpoint_key: str) -> Optional[dict[str, Any]]:
    rows = conn.select(
        CHECKPOINT_TABLE,
        job_id=f"eq.{job_id}",
        checkpoint_key=f"eq.{checkpoint_key}",
        limit=1,
    )
    return rows[0] if rows else None


def list_checkpoints(conn: SupabaseConn, job_id: str) -> list[dict[str, Any]]:
    return conn.select(CHECKPOINT_TABLE, job_id=f"eq.{job_id}", order="checkpoint_key.asc")


def save_checkpoint(
    conn: SupabaseConn,
    job_id: str,
    worker_id: str,
    checkpoint_key: str,
    *,
    status: str,
    payload: Optional[dict[str, Any]] = None,
) -> bool:
    """Persist a checkpoint only while this worker still owns a live lease."""
    result = conn.rpc("save_agent_job_checkpoint", {
        "p_job_id": job_id,
        "p_checkpoint_key": checkpoint_key,
        "p_worker_id": worker_id,
        "p_status": status,
        "p_payload": payload or {},
    })
    return result is True


def worker_id() -> str:
    return f"{os.getpid()}:{uuid.uuid4()}"


def new_run_id() -> str:
    return f"disc-{uuid.uuid4().hex}"


def get_checkpoint_for_resume(
    conn: SupabaseConn,
    run_id: str,
    resume_job_id: str,
    checkpoint_key: str,
) -> Optional[dict[str, Any]]:
    """Resolve an enrichment checkpoint for a scoped resume.

    Writes remain associated with ``resume_job_id``, but enrichment checkpoints
    are created by the original discovery job.  Prefer a checkpoint already
    written by this resume attempt, then fall back to the newest original job
    row for the same run that still carries the requested key.
    """
    exact = get_checkpoint(conn, resume_job_id, checkpoint_key)
    if exact:
        return exact

    rows = conn.select(
        TABLE,
        run_id=f"eq.{run_id}",
        kind="eq.discover",
        order="created_at.desc",
        select="job_id",
        limit=100,
    )
    for row in rows:
        job_id = row.get("job_id")
        if not job_id or job_id == resume_job_id:
            continue
        checkpoint = get_checkpoint(conn, job_id, checkpoint_key)
        if checkpoint:
            return checkpoint
    return None


# Run-level records written by a run that has no durable job of its own (the
# command line, or a selection recorded after the fact). The row is already
# finished when written, so the worker never recovers or runs it.
RECORD_KIND = "run_record"
_RUN_KINDS = f"in.(discover,{RECORD_KIND})"


def get_run_checkpoint(conn: SupabaseConn, run_id: str, checkpoint_key: str) -> Optional[dict[str, Any]]:
    """The newest checkpoint with this key written by any discovery job of the
    run (or a run-level record), or None. Read-only; used to find a run's
    recorded Top-N selection."""
    rows = conn.select(TABLE, run_id=f"eq.{run_id}", kind=_RUN_KINDS, order="created_at.desc", select="job_id", limit=100)
    for row in rows:
        job_id = row.get("job_id")
        checkpoint = get_checkpoint(conn, job_id, checkpoint_key) if job_id else None
        if checkpoint:
            return checkpoint
    return None


def list_run_checkpoints(conn: SupabaseConn, run_id: str, checkpoint_key: str) -> list[dict[str, Any]]:
    """Every checkpoint with this key written under the run's jobs and run records, oldest first. Read-only.
    Unlike ``get_run_checkpoint`` (the newest one), this is for records that accumulate: each one stays."""
    rows = conn.select(TABLE, run_id=f"eq.{run_id}", kind=_RUN_KINDS, order="created_at.desc", select="job_id", limit=100)
    ids = [r["job_id"] for r in rows if r.get("job_id")]
    if not ids:
        return []
    found = conn.select(CHECKPOINT_TABLE, job_id=f"in.({','.join(ids)})", checkpoint_key=f"eq.{checkpoint_key}")
    return sorted(found, key=lambda c: str(c.get("updated_at") or ""))


def record_run_checkpoint(
    conn: SupabaseConn, run_id: str, checkpoint_key: str, payload: dict[str, Any], *, status: str = "done",
    idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    """Persist a run-level checkpoint for a run with no running job to own one.

    Writes a job row that is already ``done`` (so no worker ever claims it) and
    the checkpoint under it. A run started from the dashboard saves its own
    checkpoints through its job instead (``save_checkpoint``); this is for the
    command line and for a selection recorded after the fact.

    ``idempotency_key`` makes the record ONE record however often, or however many times at once, it is asked for
    (``agent_jobs.idempotency_key`` is unique): a repeat finds the job the first call opened and, when its checkpoint
    is already there, writes nothing (the returned job says ``_recorded: False``); when only the job row is there (the
    first call stopped between its two writes) the repeat completes it. Only a job this call opened is ever removed
    after a failure. Without a key every call writes its own record, as before.
    """
    job = create(conn, kind=RECORD_KIND, payload={"source": "run_record", "key": checkpoint_key},
                 run_id=run_id, status="done", idempotency_key=idempotency_key)
    opened_here = job.get("_created", True)
    if not opened_here:
        if job.get("run_id") != run_id:
            raise RuntimeError(f"idempotency key {idempotency_key!r} already belongs to another run's record")
        if get_checkpoint(conn, job["job_id"], checkpoint_key):
            job["_recorded"] = False
            return job
    try:
        conn.upsert(CHECKPOINT_TABLE, [{
            "job_id": job["job_id"], "checkpoint_key": checkpoint_key, "status": status,
            "worker_id": "run_record", "payload": payload, "updated_at": _iso(utcnow()),
        }], on_conflict="job_id,checkpoint_key")
    except Exception:
        # The checkpoint was refused or lost (for an advancement selection: another
        # writer recorded first, migration 019). Do not leave a finished job row
        # that carries nothing behind; the caller decides what the failure means. A job this call did not
        # open (a repeat completing an earlier attempt's job row) is left for the next repeat.
        if opened_here:
            try:
                conn.delete(TABLE, job_id=f"eq.{job['job_id']}")
            except Exception:
                pass  # an empty run_record row is harmless: readers skip it
        raise
    return job
