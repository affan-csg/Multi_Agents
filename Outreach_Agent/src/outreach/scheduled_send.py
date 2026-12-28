"""Send approved emails at the time a person scheduled them for.

An email goes out automatically only when all of this holds:

- it is still ``pending`` (a person approved it and it has not left that stage since it was scheduled);
- its schedule was set through the current schedule action, which records that sending
  automatically was asked for (schedules saved before that were reminders and never fire);
- the time has come, and is no more than ``GRACE`` ago;
- every ordinary send check passes (``pipeline.send_campaign``).

Something has to call ``send_due``: the in-process loop (AUTO_SYNC_ENABLED) or, on Cloud Run,
Cloud Scheduler on POST /automation/send-scheduled.
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from . import db, pipeline
from .config import Config, load_config
from .models import OutreachEvent, OutreachItem

logger = logging.getLogger("outreach.scheduled_send")

ARMED = "auto_send_armed"
MISSED = "scheduled_send_missed"
# Later than this the moment the person chose has passed: the email is not sent.
GRACE = timedelta(hours=24)
FORGET_AFTER = timedelta(days=7)
HEARTBEAT_JOB = "scheduled_send"
HEARTBEAT_EVERY = timedelta(minutes=4)

_last_heartbeat: Optional[datetime] = None


def naive_utc(value: Any) -> Optional[datetime]:
    """A time as naive UTC, the form ``db.utcnow`` uses; None when it cannot be read."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def arm(conn: db.SupabaseConn, item_id: str, scheduled_at: str) -> None:
    """Record that a person asked for this email to be sent automatically at this time."""
    db.add_event(conn, OutreachEvent(event_id=str(uuid.uuid4()), item_id=item_id, event_type=ARMED,
                                     actor="user", detail={"scheduled_at": scheduled_at}))


def armed(item: OutreachItem, events: Iterable[OutreachEvent]) -> bool:
    """Was automatic sending asked for, for this very time, with the approval unbroken since?"""
    wanted = naive_utc(item.scheduled_at)
    asked = False
    for event in events:                       # oldest first
        if event.event_type == ARMED:
            asked = naive_utc(event.detail.get("scheduled_at")) == wanted
        elif event.event_type == "stage_change" and event.from_stage == "pending" and event.to_stage != "pending":
            asked = False                      # edited, held or moved: scheduling it again is a new decision
    return asked


def last_checked(conn: db.SupabaseConn) -> Optional[str]:
    """When something last looked for scheduled email; None when nothing ever has."""
    seen = db.get_automation_state(conn, HEARTBEAT_JOB).last_success_at
    value = naive_utc(seen)
    return value.isoformat() + "Z" if value else None


def _heartbeat(conn: db.SupabaseConn, now: datetime) -> None:
    global _last_heartbeat
    if _last_heartbeat is None or now - _last_heartbeat >= HEARTBEAT_EVERY or now < _last_heartbeat:
        db.update_automation_state(conn, HEARTBEAT_JOB, last_success_at=now)
        _last_heartbeat = now


def _claim(conn: db.SupabaseConn, item: OutreachItem) -> bool:
    """Take this one email just before it leaves: unchanged, and never taken twice."""
    fresh = db.get_item(conn, item.item_id)
    if not fresh or fresh.stage != "pending" or naive_utc(fresh.scheduled_at) != naive_utc(item.scheduled_at):
        return False
    return bool(conn.update_returning("outreach_items", {"scheduled_at": None}, item_id=f"eq.{item.item_id}",
                                      stage="eq.pending", scheduled_at="not.is.null"))


def send_due(conn: db.SupabaseConn, cfg: Optional[Config] = None, *,
             now: Optional[datetime] = None) -> dict[str, Any]:
    """Send what is due. Cheap when nothing is scheduled: one narrow read."""
    now = now or db.utcnow()
    out: dict[str, Any] = {"sent": 0, "failed": 0, "held": 0, "missed": 0, "errors": []}
    _heartbeat(conn, now)
    waiting = conn.select("outreach_items", stage="eq.pending", scheduled_at="not.is.null",
                          select="item_id,campaign_id,scheduled_at")
    due: dict[str, set[str]] = {}
    for row in waiting:
        when = naive_utc(row.get("scheduled_at"))
        if when is None or when > now or now - when > FORGET_AFTER:
            continue                           # long-past reminders are not even read again
        item = db.get_item(conn, row["item_id"])
        if item is None or not armed(item, db.list_events(conn, item.item_id)):
            continue
        if now - when > GRACE:
            db.update_item_fields(conn, item.item_id, scheduled_at=None)
            db.add_event(conn, OutreachEvent(event_id=str(uuid.uuid4()), item_id=item.item_id, event_type=MISSED,
                                             actor="system", detail={"scheduled_at": str(row["scheduled_at"])}))
            out["missed"] += 1
            continue
        due.setdefault(item.campaign_id, set()).add(item.item_id)

    cfg = cfg or (load_config() if due else None)
    for campaign_id, item_ids in due.items():
        try:
            stats = pipeline.send_campaign(conn, cfg, campaign_id, only=item_ids,
                                           claim=lambda item: _claim(conn, item))
        except pipeline.SendBusy:
            continue                           # a Send is running; what it leaves is picked up next time
        except Exception as exc:               # one campaign must not stop the others
            logger.exception("scheduled send failed for %s", campaign_id)
            out["errors"].append(f"{campaign_id}: {type(exc).__name__}: {exc}")
            continue
        out["sent"] += stats.sent
        out["failed"] += stats.failed
        out["held"] += len(stats.held)
    if any(out[k] for k in ("sent", "failed", "held", "missed")):
        logger.info("scheduled send: %s", out)
    return out


def run(cfg: Optional[Config] = None) -> dict[str, Any]:
    conn = db.connect()
    try:
        return send_due(conn, cfg)
    finally:
        conn.close()


def owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
