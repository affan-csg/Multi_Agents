"""Durable job state and conditional worker claims for Supabase-backed jobs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid
from typing import Any, Optional

from .db import SupabaseConn, utcnow

TABLE = "agent_jobs"
LEASE_SECONDS = 600


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def create(
    conn: SupabaseConn,
    *,
    kind: str,
    payload: dict[str, Any],
    campaign_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    job_id = str(uuid.uuid4())
    now = utcnow()
    row = {
        "job_id": job_id, "kind": kind, "campaign_id": campaign_id,
        "status": "pending", "done": 0, "total": 0,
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
    insert = getattr(conn, "insert", None)
    if callable(insert):
        conn.insert(TABLE, [row])
    row["_created"] = True
    return row


def active_import(conn: SupabaseConn, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The import into this campaign that asks for exactly the same work and is still alive, or None.

    A caller that stopped waiting asks again; starting a second job beside the first would draft every company
    twice. Alive means queued, or running, within one lease: a job left behind longer than that is the recovery
    scan's to finish, and a new request is not held up by it."""
    select = getattr(conn, "select", None)
    if not callable(select) or not payload.get("campaign_id"):
        return None

    def same(other: dict[str, Any]) -> bool:
        def normal(value: Any) -> Any:
            return sorted(value) if isinstance(value, list) else value
        return all(normal(payload.get(k)) == normal(other.get(k)) for k in set(payload) | set(other))

    rows = select(TABLE, kind="eq.import", campaign_id=f"eq.{payload['campaign_id']}",
                  status="in.(pending,running)", order="created_at.desc", limit=10)
    now = utcnow()
    for row in rows:
        stamp = row.get("lease_until") if row.get("status") == "running" else row.get("updated_at")
        if not stamp or not same(row.get("request_payload") or {}):
            continue
        until = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if row.get("status") != "running":
            until += timedelta(seconds=LEASE_SECONDS)
        if until.tzinfo:                        # the database answers with an offset; utcnow() is naive UTC
            until = until.astimezone(timezone.utc).replace(tzinfo=None)
        if until > now:
            return row
    return None


def get(conn: SupabaseConn, job_id: str) -> Optional[dict[str, Any]]:
    rows = conn.select(TABLE, job_id=f"eq.{job_id}", limit=1)
    return rows[0] if rows else None


def recoverable(conn: SupabaseConn, limit: int = 50) -> list[dict[str, Any]]:
    """Pending jobs, then running ones whose lease has lapsed, oldest first. One request: the scan repeats all day.
    It only finds candidates; `claim` re-checks the condition atomically before any work starts."""
    now = _iso(utcnow())
    rows = conn.select(TABLE, **{"or": f'(status.eq.pending,and(status.eq.running,lease_until.lt."{now}"))'},
                       order="created_at.asc", limit=2 * limit)
    return ([r for r in rows if r.get("status") == "pending"]
            + sorted((r for r in rows if r.get("status") == "running"), key=lambda r: str(r.get("lease_until") or "")))


def claim(conn: SupabaseConn, job_id: str, worker_id: str) -> bool:
    now = utcnow()
    payload = {
        "status": "running",
        "worker_id": worker_id,
        "started_at": _iso(now),
        "lease_until": _iso(now + timedelta(seconds=LEASE_SECONDS)),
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
    return bool(rows)


def update(conn: SupabaseConn, job_id: str, **fields: Any) -> None:
    now = utcnow()
    fields["updated_at"] = _iso(now)
    if fields.get("status") in ("done", "error"):
        fields["finished_at"] = _iso(now)
        fields["lease_until"] = None
    elif fields.get("status") == "running":
        fields["lease_until"] = _iso(now + timedelta(seconds=LEASE_SECONDS))
    conn.update(TABLE, fields, job_id=f"eq.{job_id}")


def worker_id() -> str:
    return f"{os.getpid()}:{uuid.uuid4()}"
