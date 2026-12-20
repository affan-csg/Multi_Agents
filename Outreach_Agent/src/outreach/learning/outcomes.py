"""Sent-email outcomes: which emails count, and what happened to them.

The rule this module exists to enforce: **only an email that was actually sent has an outcome, and only a sent
email that has had time to be answered enters a rate.**

* A draft, a card waiting for approval, a pending (approved, not yet sent) email: no outcome. Never "no reply".
* A sent email younger than ``learning.db.MATURITY_DAYS``: shown ("sent, waiting to see") but not in any rate.
* A sent email that was never snapshotted (it predates ``draft_snapshots``): its lineage is unknown, so it is
  not placed in the edited or the unedited group -- it is reported as ``unknown``.
* The built-in test campaign's fixtures are never evidence.

Reply attribution: a reply belongs to the item (one email per company per campaign); the ``sent`` snapshot is the
exact text that item received the reply to. ``replied`` is true when a person answered (an inbound message with a
reply intent, or a card in a reply stage); ``positive`` only when the intent was interested/booked or the card is
booked. Being sent is never treated as success.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from ..db import SupabaseConn
from . import db as learning_db
from . import snapshots

log = logging.getLogger("outreach.learning")

EDITED, UNEDITED, UNKNOWN = "edited", "unedited_ai", "unknown"


def _snapshots_by_item(conn: SupabaseConn) -> dict[str, list[dict[str, Any]]]:
    try:
        return snapshots.by_item(snapshots.list_snapshots(conn))
    except Exception:                               # noqa: BLE001 - migration 017 not applied yet, or a read error
        if snapshots.table_available(conn):
            log.exception("learning: could not read draft_snapshots")
        return {}


def lineage(snaps: Optional[list[dict[str, Any]]]) -> str:
    """edited: a person typed or directed a change; unedited_ai: only the model's own draft(s); unknown: no snapshots."""
    if not snaps:
        return UNKNOWN
    kinds = {s["kind"] for s in snaps}
    if kinds & {snapshots.HUMAN_EDIT, snapshots.REVISION}:
        return EDITED
    return UNEDITED if snapshots.AI_DRAFT in kinds else UNKNOWN


def sent_cohort(conn: SupabaseConn, *, now: Optional[datetime] = None,
                snaps_by_item: Optional[dict[str, list[dict[str, Any]]]] = None) -> list[dict[str, Any]]:
    """One row per SENT item (never a draft), with its outcome and how its text came to be."""
    items = [i for i in conn.select("outreach_items")
             if i.get("sent_at") and not snapshots.is_synthetic(i.get("research_domain"))]
    if not items:
        return []
    by_item = snaps_by_item if snaps_by_item is not None else _snapshots_by_item(conn)
    outcomes = learning_db.outreach_outcome_summary(conn, [i["item_id"] for i in items])
    rows = []
    for item in items:
        outcome = outcomes.get(item["item_id"])
        if outcome is None:
            continue
        snaps = by_item.get(item["item_id"])
        sent_snap = next((s for s in reversed(snaps or []) if s["kind"] == snapshots.SENT), None)
        rows.append({
            "item_id": item["item_id"], "campaign_id": item["campaign_id"], "research_domain": item["research_domain"],
            "stage": item.get("stage"), "sent_at": item.get("sent_at"),
            "mature": learning_db.is_mature(item.get("sent_at"), now=now),
            "replied": bool(outcome["replied"]), "positive": bool(outcome["positive_reply"]),
            "booked": bool(outcome["booked"]), "failed": bool(outcome["failed"]),
            "lineage": lineage(snaps),
            "original_ai_available": snapshots.original_ai(snaps or []) is not None,
            "sent_snapshot_id": sent_snap["snapshot_id"] if sent_snap else None,
        })
    return rows


def _rate(n: int, total: int) -> Optional[float]:
    return round(100.0 * n / total, 1) if total else None


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts for the Dashboard. Rates are over MATURE sent emails only; everything else is shown as a count."""
    mature = [r for r in rows if r["mature"]]

    def block(group: list[dict[str, Any]]) -> dict[str, Any]:
        return {"n": len(group), "replied": sum(r["replied"] for r in group), "positive": sum(r["positive"] for r in group),
                "booked": sum(r["booked"] for r in group), "declined": sum(r["failed"] for r in group),
                "reply_rate": _rate(sum(r["replied"] for r in group), len(group)),
                "positive_rate": _rate(sum(r["positive"] for r in group), len(group))}

    return {
        "sent": len(rows), "mature": len(mature), "waiting_to_mature": len(rows) - len(mature),
        "maturity_days": learning_db.MATURITY_DAYS,
        "replied_so_far": sum(r["replied"] for r in rows), "positive_so_far": sum(r["positive"] for r in rows),
        "booked_so_far": sum(r["booked"] for r in rows), "declined_so_far": sum(r["failed"] for r in rows),
        "mature_overall": block(mature),
        "mature_by_lineage": {k: block([r for r in mature if r["lineage"] == k]) for k in (EDITED, UNEDITED, UNKNOWN)},
    }
