"""Backfill: keep the emails a person already wrote by hand (and the unedited AI emails sent beside them) as
lifecycle snapshots -- WITHOUT inventing anything the database does not hold.

The situation this exists for: a number of campaign emails were typed or corrected by hand BEFORE the lifecycle was
captured. Their original AI drafts were overwritten and no table kept them (``draft_edited`` events record only that
an edit happened and what still held the card, not the text). So:

* the text each item holds today is recorded as a ``backfilled`` snapshot of the kind its ``personalized_from``
  says (``manual_edit`` -> ``human_edit``, ``revision`` -> ``revision``), with ``original_ai_available = false``;
  no ``ai_draft`` is made up for it;
* ``approved`` and ``sent`` snapshots are added only where the audit trail proves them (a person's stage change to
  pending; ``sent_at``) AND no later edit could have changed the text;
* an unedited AI email that was sent is kept as an ``ai_draft`` + ``sent`` pair (backfilled): it is the comparison
  group for "edited vs unedited", and nothing about it is guessed;
* unsent AI drafts are left alone: capture keeps them from now on.

Outcomes are never written here. A snapshot has no outcome; reply attribution joins the item's CURRENT stage and
inbound messages at analysis time, so a pending email is a style example only and a sent email is only as
"successful" as its recorded replies say.

``plan`` only reads. ``apply`` writes ONLY new rows into ``draft_snapshots`` (deterministic ids, so running it twice
changes nothing) and never touches ``outreach_items``, events, campaigns or recipients. It refuses to run until
migration 017 is applied.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from .. import draft_review
from ..db import SupabaseConn, utcnow
from . import db as learning_db
from . import snapshots

log = logging.getLogger("outreach.learning")

BACKFILL_SOURCE = "backfill"
_ORDER = {snapshots.AI_DRAFT: 0, snapshots.HUMAN_EDIT: 1, snapshots.REVISION: 1, snapshots.APPROVED: 2, snapshots.SENT: 3}


@dataclass
class BackfillPlan:
    rows: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    already_present: int = 0
    table_available: bool = False

    def summary(self) -> dict[str, Any]:
        kinds: dict[str, int] = {}
        for r in self.rows:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        items = {r["item_id"] for r in self.rows}
        typed = {r["item_id"] for r in self.rows if r["kind"] == snapshots.HUMAN_EDIT}
        return {"snapshots_to_write": len(self.rows), "by_kind": kinds, "items": len(items),
                "human_written_items": len(typed),
                "human_written_sent": sum(1 for r in self.rows if r["kind"] == snapshots.SENT and r["item_id"] in typed),
                "human_written_not_sent": sum(1 for i in typed if not any(
                    r["kind"] == snapshots.SENT and r["item_id"] == i for r in self.rows)),
                "unedited_ai_sent_items": len({r["item_id"] for r in self.rows if r["kind"] == snapshots.AI_DRAFT}),
                "already_present": self.already_present, "skipped": len(self.skipped),
                "original_ai_drafts_invented": 0, "table_available": self.table_available}


def _events_by_item(conn: SupabaseConn) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for e in conn.select("outreach_events", event_type="in.(draft_edited,stage_change)", order="created_at.asc"):
        out.setdefault(e["item_id"], []).append(e)
    return out


def _latest(events: list[dict[str, Any]], pred) -> Optional[dict[str, Any]]:
    hits = [e for e in events if pred(e)]
    return hits[-1] if hits else None


def plan(conn: SupabaseConn) -> BackfillPlan:
    """What would be written. Reads outreach_items, prospects, outreach_events and (if present) draft_snapshots."""
    result = BackfillPlan(table_available=snapshots.table_available(conn))
    have: set[str] = set()
    if result.table_available:
        have = {r["snapshot_id"] for r in conn.select(snapshots.TABLE, select="snapshot_id")}
    events = _events_by_item(conn)
    prospects = {p["research_domain"]: p for p in conn.select("prospects")}
    base = utcnow().timestamp()
    seq0 = int(base * 1_000_000)

    for item in conn.select("outreach_items"):
        item_id, domain = item["item_id"], item["research_domain"]
        subject, body = (item.get("subject") or "").strip(), (item.get("body") or "").strip()

        def skip(reason: str) -> None:
            result.skipped.append({"item_id": item_id, "research_domain": domain, "reason": reason})

        if snapshots.is_synthetic(domain):
            skip("built-in test fixture")
            continue
        if not subject or not body:
            skip("no stored subject and body")
            continue
        source = item.get("personalized_from")
        typed = source == draft_review.MANUAL
        directed = source == draft_review.REVISION
        sent = bool(item.get("sent_at"))
        if not (typed or directed or sent):
            skip("an unsent AI draft: captured live from now on")
            continue
        evs = events.get(item_id, [])
        edits = [e for e in evs if e["event_type"] == "draft_edited"]
        last_edit = edits[-1]["created_at"] if edits else None
        contact = (prospects.get(domain) or {}).get("contact_name")
        common = {
            "item_id": item_id, "campaign_id": item["campaign_id"], "research_domain": domain,
            "to_email": item.get("to_email"), "contact_name": contact, "personalized_from": source,
            "subject": item.get("subject"), "body": item.get("body"), "backfilled": True,
            "source": BACKFILL_SOURCE,
        }
        basis = {"basis": "text the item holds at backfill time", "current_stage": item.get("stage")}
        planned: list[dict[str, Any]] = []

        if typed or directed:
            kind = snapshots.HUMAN_EDIT if typed else snapshots.REVISION
            planned.append({**common, "kind": kind, "actor": "user", "original_ai_available": False,
                            "detail": {**basis, "original_ai_available": False,
                                       "why": "the original AI draft was overwritten before drafts were kept",
                                       "edit_event_times": [e["created_at"] for e in edits],
                                       "edit_event_count": len(edits)}})
        else:
            planned.append({**common, "kind": snapshots.AI_DRAFT, "actor": "system", "original_ai_available": False,
                            "detail": {**basis, "original_ai_available": False,
                                       "why": "never edited by a person; its first version is not separately recorded"}})

        approval = _latest(evs, lambda e: e["event_type"] == "stage_change" and e.get("to_stage") == "pending"
                           and e.get("actor") == "user")
        if approval is not None:
            if last_edit is not None and str(last_edit) > str(approval["created_at"]):
                skip("approval predates the last edit: the approved text cannot be proven")
            else:
                planned.append({**common, "kind": snapshots.APPROVED, "actor": "user", "original_ai_available": None,
                                "detail": {**basis, "approved_at": approval["created_at"],
                                           "recipient": (approval.get("detail") or {}).get("recipient")}})
        if sent:
            if last_edit is not None and str(last_edit) > str(item["sent_at"]):
                skip("an edit is recorded after the send: the sent text cannot be proven")
            else:
                planned.append({**common, "kind": snapshots.SENT, "actor": "system", "original_ai_available": None,
                                "detail": {**basis, "sent_at": item["sent_at"],
                                           "has_provider_message_id": bool(item.get("provider_message_id")),
                                           "sender": item.get("sender_email")}})
        for n, row in enumerate(sorted(planned, key=lambda r: _ORDER[r["kind"]])):
            row["snapshot_id"] = f"legacy-{item_id}-{row['kind']}"
            row["seq"] = seq0 + n
            if row["snapshot_id"] in have:
                result.already_present += 1
            else:
                result.rows.append(row)
    return result


def apply(conn: SupabaseConn, backfill_plan: BackfillPlan) -> dict[str, Any]:
    """Write the planned rows (only ones not already there). Refuses before migration 017."""
    if not snapshots.table_available(conn):
        raise RuntimeError("draft_snapshots does not exist: apply Outreach_Agent/migrations/017_draft_snapshots.sql first")
    written = 0
    stamp = utcnow().isoformat()
    for row in backfill_plan.rows:
        conn.insert(snapshots.TABLE, [{
            **row, "prev_snapshot_id": None, "instruction": None, "created_at": stamp}])
        written += 1
    log.info("learning: backfill wrote %d snapshot(s)", written)
    return {"written": written, "already_present": backfill_plan.already_present}
