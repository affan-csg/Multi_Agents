"""Repository functions for the Feedback Learning Agent's own three tables,
plus read-only outcome lookups over the existing outreach_items /
conversation_messages tables. Same SupabaseConn/PostgREST conventions as
../db.py -- no ORM, no business logic beyond simple filters.

This module never writes outreach_items, outreach_events, or
conversation_messages -- only reads them, to compute the denormalized
outcome_* cache columns on draft_versions and to power performance.py's
metrics.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..db import SupabaseConn, utcnow
from . import diffing
from .models import DraftVersion, LearningEvent, LearningInsight

log = logging.getLogger("outreach.learning")

#: A sent email only enters a reply-rate comparison once it has had this long to be answered (the first follow-up is
#: due on day 7). Before that, "no reply yet" says nothing about the email, so counting it as a non-reply would
#: understate every group by whatever share was sent recently.
MATURITY_DAYS = 7

#: Stages that mean a person answered (the stage is set by the Conversation Agent or by a person moving the card, so it
#: counts even when the reply itself was never read into ``conversation_messages``).
_REPLY_STAGES = frozenset({"replied", "booked", "not_interested"})


def _iso(dt: Optional[Any]) -> Optional[str]:
    return dt.isoformat() if dt else None

_POSITIVE_INTENTS = {"interested", "booked"}


def parse_ts(value: Any) -> Optional[datetime]:
    """An ISO timestamp from PostgREST (or a test) as an aware UTC datetime; None when absent or unreadable."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_mature(sent_at: Any, *, now: Optional[datetime] = None) -> bool:
    sent = parse_ts(sent_at)
    if sent is None:
        return False
    reference = parse_ts(now) if now is not None else parse_ts(utcnow())
    return sent <= reference - timedelta(days=MATURITY_DAYS)


# --- draft_versions ----------------------------------------------------------

def insert_draft_version(conn: SupabaseConn, dv: DraftVersion) -> None:
    row = dv.model_dump(mode="json")
    row["created_at"] = _iso(dv.created_at or utcnow())
    conn.insert("draft_versions", [row])


def record_draft_edit(
    conn: SupabaseConn,
    *,
    item_id: str,
    campaign_id: str,
    source: str,
    before_subject: Optional[str],
    before_body: Optional[str],
    after_subject: Optional[str],
    after_body: Optional[str],
    instruction: Optional[str] = None,
    message_id: Optional[str] = None,
    prospect: Optional[dict[str, Any]] = None,
) -> None:
    """Composes diffing.compute_diff + insert_draft_version -- the single
    call every revise/redraft hook point makes. Callers are expected to wrap
    this in try/except (see api.py and conversation/routes.py): a failure
    here must never block the actual revise/redraft response, per
    rl_prompt.md section 12."""
    flags = diffing.compute_diff(before_subject, before_body, after_subject, after_body, prospect)
    version_id = f"{item_id}-{int(utcnow().timestamp() * 1000)}"
    insert_draft_version(conn, DraftVersion(
        version_id=version_id, item_id=item_id, campaign_id=campaign_id, source=source,
        message_id=message_id, before_subject=before_subject, before_body=before_body,
        after_subject=after_subject, after_body=after_body, instruction=instruction,
        **flags,
    ))


def safe_record_draft_edit(conn: SupabaseConn, **kwargs: Any) -> bool:
    """``record_draft_edit`` for the request paths: a failure never breaks the edit that triggered it, but it is
    never silent either -- the traceback is logged and the failure is kept as an audit event on the item (the same
    ``learning_capture_failed`` event and Learning-page counter the lifecycle snapshots use). Returns whether the
    version was stored."""
    try:
        record_draft_edit(conn, **kwargs)
        return True
    except Exception as exc:                        # noqa: BLE001 - logged below; must not block the user's action
        from . import snapshots
        snapshots._note_failure(conn, str(kwargs.get("item_id")), "draft_version", str(kwargs.get("source")), exc)
        return False


def get_draft_version(conn: SupabaseConn, version_id: str) -> Optional[DraftVersion]:
    rows = conn.select("draft_versions", version_id=f"eq.{version_id}", limit=1)
    return DraftVersion(**rows[0]) if rows else None


def list_draft_versions(
    conn: SupabaseConn,
    *,
    campaign_id: Optional[str] = None,
    item_id: Optional[str] = None,
    source: Optional[str] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> list[DraftVersion]:
    params: dict[str, Any] = {"order": "created_at.desc"}
    if campaign_id:
        params["campaign_id"] = f"eq.{campaign_id}"
    if item_id:
        params["item_id"] = f"eq.{item_id}"
    if source:
        params["source"] = f"eq.{source}"
    rows = conn.select("draft_versions", **params)
    if offset:
        rows = rows[offset:]
    if limit is not None:
        rows = rows[:limit]
    return [DraftVersion(**r) for r in rows]


def outreach_outcome_summary(conn: SupabaseConn, item_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Read-only join over the EXISTING outreach_items/conversation_messages
    tables -- the canonical source of truth for outcomes. Never writes
    either. Returns {item_id: {"stage", "replied", "positive_reply",
    "booked", "failed"}} for each id in `item_ids` that exists."""
    if not item_ids:
        return {}
    item_rows = conn.select("outreach_items", item_id=f"in.({','.join(item_ids)})")
    summary: dict[str, dict[str, Any]] = {}
    for row in item_rows:
        summary[row["item_id"]] = {
            "stage": row.get("stage"),
            "sent": bool(row.get("sent_at")),
            "sent_at": row.get("sent_at"),
            # A card in a reply stage means a person answered, whether or not the reply was read into
            # conversation_messages (an IMAP-less deployment never reads it).
            "replied": row.get("stage") in _REPLY_STAGES,
            "positive_reply": False,
            "booked": row.get("stage") == "booked",
            # Terminal rejection (not_interested stage, "Failed" in the UI) --
            # a negative outcome, kept separate from `replied` which stays
            # true for a rejection too (a human did reply).
            "failed": row.get("stage") == "not_interested",
        }
    msg_rows = conn.select(
        "conversation_messages", item_id=f"in.({','.join(item_ids)})", direction="eq.inbound",
    )
    for row in msg_rows:
        item_id = row.get("item_id")
        if item_id not in summary:
            continue
        intent = row.get("intent")
        if intent in ("interested", "booked", "not_interested", "unclear"):
            summary[item_id]["replied"] = True
        if intent in _POSITIVE_INTENTS:
            summary[item_id]["positive_reply"] = True
    for entry in summary.values():
        if entry["booked"]:
            entry["positive_reply"] = True
    return summary


def refresh_draft_version_outcomes(conn: SupabaseConn, *, campaign_id: Optional[str] = None) -> int:
    """Backfill the denormalized outcome_* columns on draft_versions from
    the current outreach_items/conversation_messages state. Returns how many
    rows were refreshed. Idempotent -- safe to call on every insight
    recompute.

    An email that has not been SENT has no outcome yet: its reply/positive/booked columns are NULL, never False.
    (A False would read as "was sent and nobody answered" and drag every reply rate down by the share of drafts
    still waiting for approval.)"""
    versions = list_draft_versions(conn, campaign_id=campaign_id)
    if not versions:
        return 0
    item_ids = sorted({v.item_id for v in versions})
    outcomes = outreach_outcome_summary(conn, item_ids)
    updated = 0
    for v in versions:
        outcome = outcomes.get(v.item_id)
        if outcome is None:
            continue
        sent = bool(outcome.get("sent"))
        conn.update(
            "draft_versions",
            {
                "outcome_stage": outcome["stage"],
                "outcome_replied": outcome["replied"] if sent else None,
                "outcome_positive_reply": outcome["positive_reply"] if sent else None,
                "outcome_booked": outcome["booked"] if sent else None,
            },
            version_id=f"eq.{v.version_id}",
        )
        updated += 1
    return updated


def comparable_item_ids(conn: SupabaseConn, *, now: Optional[datetime] = None) -> set[str]:
    """Items whose outcome may enter a reply-rate comparison: SENT, at least ``MATURITY_DAYS`` ago, and not one of
    the built-in test campaign's fixtures. Everything else (drafts, pending approvals, last week's sends) is left
    out of every rate -- not counted as a non-reply.

    A ``bounced`` item is excluded too: the delivery failed, so no human ever
    read the email. Counting it as a non-reply would blame the draft for a
    bad address and drag every reply rate down -- the same reasoning that
    keeps unsent drafts out of the denominator."""
    from . import snapshots
    out: set[str] = set()
    for row in conn.select("outreach_items", select="item_id,research_domain,sent_at,stage"):
        if row.get("stage") == "failed" and not row.get("sent_at"):
            continue
        if row.get("stage") == "bounced":
            continue
        if snapshots.is_synthetic(row.get("research_domain")):
            continue
        if is_mature(row.get("sent_at"), now=now):
            out.add(row["item_id"])
    return out


# --- learning_insights ---------------------------------------------------------

def upsert_insight(conn: SupabaseConn, insight: LearningInsight) -> None:
    row = insight.model_dump(mode="json")
    now = _iso(utcnow())
    row["first_observed_at"] = row["first_observed_at"] or now
    row["last_updated_at"] = row["last_updated_at"] or now
    conn.upsert("learning_insights", [row], on_conflict="pattern_key")


def get_insight(conn: SupabaseConn, pattern_key: str) -> Optional[LearningInsight]:
    rows = conn.select("learning_insights", pattern_key=f"eq.{pattern_key}", limit=1)
    return LearningInsight(**rows[0]) if rows else None


def list_insights(
    conn: SupabaseConn, *, status: Optional[str] = None, category: Optional[str] = None,
) -> list[LearningInsight]:
    params: dict[str, Any] = {"order": "evidence_count.desc"}
    if status:
        params["status"] = f"eq.{status}"
    if category:
        params["category"] = f"eq.{category}"
    rows = conn.select("learning_insights", **params)
    return [LearningInsight(**r) for r in rows]


# --- learning_events -----------------------------------------------------------

def add_learning_event(conn: SupabaseConn, e: LearningEvent) -> None:
    row = e.model_dump(mode="json")
    row["created_at"] = _iso(e.created_at or utcnow())
    conn.insert("learning_events", [row])


def list_learning_events(
    conn: SupabaseConn, *, since: Optional[str] = None, limit: int = 100,
) -> list[LearningEvent]:
    params: dict[str, Any] = {"order": "created_at.desc", "limit": limit}
    if since:
        params["created_at"] = f"gt.{since}"
    rows = conn.select("learning_events", **params)
    return [LearningEvent(**r) for r in rows]
