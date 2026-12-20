"""The email lifecycle: append-only snapshots of an item's subject/body (migration 017, ``draft_snapshots``).

Before this module the only history was ``draft_versions`` (a before/after pair written by revise/redraft) and the
item's own subject/body, which every edit overwrote. A typed edit was not stored at all, the first AI draft was
never kept, and nothing recorded the approved or the sent text. This module keeps all of them, side by side, so
analysis can compare the original AI draft, the human-edited draft, the approved text and the text that was sent.

Kinds (see the migration for the exact meaning):

    ai_draft     what the model (or the static template) wrote and the item stored
    revision     the model's rewrite following a person's instruction
    human_edit   text a person typed
    system_edit  code changed only the greeting after a recipient change
    approved     the text a person approved
    sent         the text that left

Rules that hold everywhere here:

* A snapshot is never updated and never deleted by this package. A row identical in kind and text to the item's
  latest snapshot is not written twice.
* A backfilled row (``backfilled=True``) says "this is the text the item holds today". It never claims to be the
  original AI draft: when the first AI text was not kept, ``original_ai_available`` is False and nothing pretends
  otherwise.
* Capture must never block drafting, editing, approving or sending -- but a failure is NEVER silent: it is logged
  with the traceback, kept as a ``learning_capture_failed`` audit event on the item, and counted on the Learning
  page. The one exception is a database that has not had migration 017 applied yet: that is logged once as a
  warning (and retried every few minutes) instead of once per edit.
* Nothing here reads or writes Research, sends mail or calls a model.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Iterable, Optional

from .. import db, recipients
from ..db import SupabaseConn, SupabaseError, utcnow
from ..models import OutreachEvent

log = logging.getLogger("outreach.learning")

TABLE = "draft_snapshots"
FAILURE_EVENT = "learning_capture_failed"

AI_DRAFT, REVISION, HUMAN_EDIT, SYSTEM_EDIT, APPROVED, SENT = (
    "ai_draft", "revision", "human_edit", "system_edit", "approved", "sent")
KINDS = (AI_DRAFT, REVISION, HUMAN_EDIT, SYSTEM_EDIT, APPROVED, SENT)

#: Kinds that carry a person's wording or decision (the model never writes these).
PERSON_KINDS = frozenset({HUMAN_EDIT, APPROVED})

_RETRY_AFTER_SECONDS = 300.0
_state: dict[str, Any] = {"missing_until": 0.0, "warned_missing": False, "failures": 0}


def reset_state() -> None:
    """Forget the "table is missing" memory and the failure counter (tests, and after applying the migration)."""
    _state.update({"missing_until": 0.0, "warned_missing": False, "failures": 0})


def failures_this_process() -> int:
    return int(_state["failures"])


def is_synthetic(domain: Optional[str]) -> bool:
    """The built-in test campaign's fixtures (``*.csg-internal.invalid``) are never learning evidence."""
    return bool(domain) and str(domain).endswith(recipients.TEST_DOMAIN_SUFFIX)


def is_missing_table(exc: BaseException, table: str = TABLE) -> bool:
    """Whether ``exc`` is PostgREST saying ``table`` does not exist (a migration not applied yet)."""
    text = str(exc)
    return table in text and any(
        marker in text for marker in ("PGRST205", "PGRST200", "42P01", "does not exist", "schema cache", " 404"))


# --- writing ----------------------------------------------------------------------------------------------

def _seq_after(previous: Optional[dict[str, Any]]) -> int:
    now = time.time_ns() // 1000
    return max(now, int(previous["seq"]) + 1) if previous and previous.get("seq") is not None else now


def latest(conn: SupabaseConn, item_id: str) -> Optional[dict[str, Any]]:
    rows = conn.select(TABLE, item_id=f"eq.{item_id}", order="seq.desc", limit=1)
    return rows[0] if rows else None


def record_snapshot(
    conn: SupabaseConn, *, item_id: str, campaign_id: str, research_domain: str, kind: str, source: str,
    subject: Optional[str], body: Optional[str], actor: str = "system", to_email: Optional[str] = None,
    contact_name: Optional[str] = None, personalized_from: Optional[str] = None, instruction: Optional[str] = None,
    detail: Optional[dict[str, Any]] = None, backfilled: bool = False, original_ai_available: Optional[bool] = None,
    snapshot_id: Optional[str] = None, created_at: Optional[str] = None,
) -> Optional[str]:
    """Append one snapshot and return its id (or the id of the identical latest one: nothing is written twice).
    Raises on a database error -- ``capture`` is the never-raises wrapper the request paths use."""
    if kind not in KINDS:
        raise ValueError(f"unknown snapshot kind {kind!r}")
    previous = latest(conn, item_id)
    if previous and previous.get("kind") == kind and (previous.get("subject") or "") == (subject or "") \
            and (previous.get("body") or "") == (body or ""):
        return previous["snapshot_id"]
    now = utcnow()
    row = {
        "snapshot_id": snapshot_id or f"{item_id}-{kind}-{uuid.uuid4().hex[:12]}",
        "item_id": item_id, "campaign_id": campaign_id, "research_domain": research_domain,
        "to_email": to_email, "contact_name": contact_name, "kind": kind, "source": source, "actor": actor,
        "personalized_from": personalized_from, "subject": subject, "body": body, "instruction": instruction,
        "prev_snapshot_id": previous["snapshot_id"] if previous else None, "seq": _seq_after(previous),
        "backfilled": bool(backfilled), "original_ai_available": original_ai_available,
        "detail": detail or {}, "created_at": created_at or now.isoformat(),
    }
    conn.insert(TABLE, [row])
    return row["snapshot_id"]


def capture(
    conn: SupabaseConn, item_id: str, kind: str, *, source: str, actor: str = "system",
    instruction: Optional[str] = None, detail: Optional[dict[str, Any]] = None,
    subject: Optional[str] = None, body: Optional[str] = None, original_ai_available: Optional[bool] = None,
) -> Optional[str]:
    """Snapshot item ``item_id`` as it stands NOW (or with the given text, for a send that must record what left).
    Never raises: a failure is logged, kept as an audit event on the item and counted. Returns the snapshot id,
    or None when nothing was written (synthetic fixture, unknown item, table not migrated yet, or a failure)."""
    try:
        if time.monotonic() < _state["missing_until"]:
            return None
        item = db.get_item(conn, item_id)
        if item is None or is_synthetic(item.research_domain):
            return None
        contact = None
        prospect = db.get_prospect(conn, item.research_domain)
        if prospect is not None:
            try:
                contact = recipients.for_item(prospect, item).contact_name
            except Exception:                       # the recipient view must never stop a snapshot
                contact = prospect.contact_name
        return record_snapshot(
            conn, item_id=item.item_id, campaign_id=item.campaign_id, research_domain=item.research_domain,
            kind=kind, source=source, actor=actor, subject=item.subject if subject is None else subject,
            body=item.body if body is None else body, to_email=item.to_email, contact_name=contact,
            personalized_from=item.personalized_from, instruction=instruction, detail=detail,
            original_ai_available=(original_ai_available if original_ai_available is not None
                                   else True if kind == AI_DRAFT else None))
    except Exception as exc:                        # noqa: BLE001 - see the module docstring: logged, never silent
        _note_failure(conn, item_id, kind, source, exc)
        return None


def _note_failure(conn: SupabaseConn, item_id: str, kind: str, source: str, exc: BaseException) -> None:
    if isinstance(exc, SupabaseError) and is_missing_table(exc):
        _state["missing_until"] = time.monotonic() + _RETRY_AFTER_SECONDS
        if not _state["warned_missing"]:
            _state["warned_missing"] = True
            log.warning("learning: draft_snapshots is missing, so the email lifecycle is NOT being recorded. Apply "
                        "Outreach_Agent/migrations/017_draft_snapshots.sql (retrying every %d s). First seen on "
                        "%s/%s for item %s.", int(_RETRY_AFTER_SECONDS), kind, source, item_id)
        return
    _state["failures"] += 1
    log.error("learning: could not record the %s snapshot (%s) for item %s", kind, source, item_id, exc_info=exc)
    try:
        stamp = utcnow()
        db.add_event(conn, OutreachEvent(
            event_id=f"{item_id}-capturefail-{int(stamp.timestamp() * 1000000)}", item_id=item_id,
            event_type=FAILURE_EVENT, actor="system",
            detail={"kind": kind, "source": source, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}))
    except Exception:                               # noqa: BLE001
        log.exception("learning: could not even record the capture failure for item %s", item_id)


# --- reading ----------------------------------------------------------------------------------------------

def list_snapshots(
    conn: SupabaseConn, *, item_id: Optional[str] = None, kind: Optional[str] = None,
    campaign_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"order": "seq.asc"}
    if item_id:
        params["item_id"] = f"eq.{item_id}"
    if kind:
        params["kind"] = f"eq.{kind}"
    if campaign_id:
        params["campaign_id"] = f"eq.{campaign_id}"
    return conn.select(TABLE, **params)


def by_item(snapshots: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for s in snapshots:
        out.setdefault(s["item_id"], []).append(s)
    for rows in out.values():
        rows.sort(key=lambda r: (r.get("seq") or 0))
    return out


def table_available(conn: SupabaseConn) -> bool:
    """Whether migration 017 is applied (a cheap read; never raises)."""
    try:
        conn.select(TABLE, limit=1)
        return True
    except Exception:                               # noqa: BLE001
        return False


def failure_count(conn: SupabaseConn) -> int:
    """Persisted capture failures (audit events), so the count survives a restart and spans every worker."""
    try:
        return len(conn.select("outreach_events", event_type=f"eq.{FAILURE_EVENT}", select="event_id"))
    except Exception:                               # noqa: BLE001
        log.exception("learning: could not count capture failures")
        return 0


def original_ai(snaps: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The first AI draft that was captured WHEN IT WAS WRITTEN (never a backfilled stand-in)."""
    return next((s for s in snaps if s["kind"] == AI_DRAFT and not s.get("backfilled")
                 and s.get("original_ai_available") is not False), None)


def edit_pair(snaps: list[dict[str, Any]]) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
    """(original AI draft, the person's version) for one item, or None when the pair is not real.

    Real means: the first AI draft was captured live, and the LAST person-directed text (typed or instructed) was not
    replaced by a later model draft. Anything else would compare the model with itself or with a stand-in."""
    first = original_ai(snaps)
    if first is None:
        return None
    humans = [s for s in snaps if s["kind"] in (HUMAN_EDIT, REVISION) and (s.get("seq") or 0) > (first.get("seq") or 0)]
    if not humans:
        return None
    final = humans[-1]
    if any(s["kind"] == AI_DRAFT and (s.get("seq") or 0) > (final.get("seq") or 0) for s in snaps):
        return None
    return first, final


def final_text(snaps: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The newest snapshot that is the item's text as a reader would see it (not a mid-way system greeting swap
    unless it is the newest of all)."""
    return snaps[-1] if snaps else None


def lifecycle_summary(snaps: list[dict[str, Any]]) -> dict[str, Any]:
    kinds = [s["kind"] for s in snaps]
    return {
        "kinds": kinds,
        "original_ai_available": original_ai(snaps) is not None,
        "has_human_edit": HUMAN_EDIT in kinds,
        "has_revision": REVISION in kinds,
        "approved": APPROVED in kinds,
        "sent": SENT in kinds,
        "backfilled": any(s.get("backfilled") for s in snaps),
    }
