"""Removing one prospect, and everything that hangs off it, from the active Outreach system.

A prospect (``prospects.research_domain``) is the root of one company's Outreach records: its campaign items,
each item's drafts, conversation and follow-up ledger, and the audit events of its stage moves. Deleting it takes
all of those with it, so nothing is left that the Dashboard could still list (an item without a prospect, a draft
without an item). It is used by two doors that must behave identically: the Prospects page's Delete button, and
the Research Agent's "Delete company" (which asks Outreach to forget the company before it removes its own
record).

What is removed, in this order (so a failure part-way leaves the prospect listed and deletable again, never an
item whose prospect is gone):

1. the item's follow-up ledger, draft versions, conversation messages and audit events;
2. the item itself;
3. the prospect row.

What is kept, on purpose:

* Calendly bookings. A booking is a real meeting, not a draft; it is only un-linked from the item and prospect
  (``item_id`` / ``research_domain`` set to NULL, the same thing the database's ``ON DELETE SET NULL`` does) and
  stays on the Bookings page as an unmatched entry.
* Campaigns, even one left with no items, and every other company's prospect, item, draft or event. All filters
  are exact matches on the one domain.
* Research's own append-only history (it lives in another database and is never touched from here).

Items a person has already acted on (sent, waiting, replied, booked, not_interested, bounced) carry real
conversation history -- a message went out, including a bounced one whose bounce notice is on the thread. They are
never deleted by accident: the caller has to say it knows (``acknowledge_engaged``).

Nothing here sends an email, changes a stage, or touches auto-send.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from . import db

logger = logging.getLogger(__name__)

# Items past "draft": a message went out (incl. one that bounced), or a person
# answered, or a meeting exists. `bounced` belongs here -- the email was sent
# and its bounce notice is real conversation history; `failed` does not -- that
# send errored and never left, so there is nothing to lose.
ENGAGED_STAGES = ("sent", "waiting", "replied", "booked", "not_interested", "bounced")

_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9._-]*[a-z0-9])?$")
_BATCH = 40


class ProspectDeleteRefused(Exception):
    """The delete was refused before anything was written; ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def normalize(domain: str) -> str:
    """The domain as prospects are keyed (a bare lower-case host), or ProspectDeleteRefused(400).

    Strict on purpose: the value goes into database filters, and a delete must never match more than the one
    company it names."""
    text = (domain or "").strip().lower()
    if text.startswith("www."):
        text = text[4:]
    if not text or not _DOMAIN.match(text):
        raise ProspectDeleteRefused(f"{domain!r} is not a valid company domain", status=400)
    return text


def _chunks(values: list[str]):
    for start in range(0, len(values), _BATCH):
        yield values[start:start + _BATCH]


def _rows(conn: Any, table: str, item_ids: list[str], column: str = "item_id") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for part in _chunks(item_ids):
        out.extend(conn.select(table, **{column: f"in.({','.join(part)})"}))
    return out


def _stored(conn: Any, domain: str) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
    prospects = conn.select("prospects", research_domain=f"eq.{domain}", limit=1)
    items = conn.select("outreach_items", research_domain=f"eq.{domain}")
    return (prospects[0] if prospects else None), items


def plan(conn: Any, domain: str) -> dict[str, Any]:
    """Everything a delete would remove, counted. Reads only."""
    domain = normalize(domain)
    prospect, items = _stored(conn, domain)
    item_ids = [i["item_id"] for i in items]
    by_stage: dict[str, int] = {}
    for item in items:
        by_stage[item.get("stage") or "unknown"] = by_stage.get(item.get("stage") or "unknown", 0) + 1
    campaign_ids = sorted({i["campaign_id"] for i in items})
    campaigns = []
    for cid in campaign_ids:
        found = conn.select("campaigns", campaign_id=f"eq.{cid}", limit=1)
        left = len(conn.select("outreach_items", campaign_id=f"eq.{cid}", select="item_id")) - sum(
            1 for i in items if i["campaign_id"] == cid)
        campaigns.append({"campaign_id": cid, "name": (found[0].get("name") if found else None) or cid,
                          "items_removed": sum(1 for i in items if i["campaign_id"] == cid),
                          "items_left": max(left, 0)})
    bookings = len(conn.select("calendly_events", research_domain=f"eq.{domain}", select="event_uri"))
    linked = {r["event_uri"] for r in _rows(conn, "calendly_events", item_ids)} if item_ids else set()
    return {
        "domain": domain,
        "found": prospect is not None or bool(items),
        "name": (prospect or {}).get("name"),
        "items": len(items),
        "items_by_stage": by_stage,
        "engaged_items": sum(by_stage.get(s, 0) for s in ENGAGED_STAGES),
        "campaigns": campaigns,
        "drafts": len(_rows(conn, "draft_versions", item_ids)),
        "messages": len(_rows(conn, "conversation_messages", item_ids)),
        "events": len(_rows(conn, "outreach_events", item_ids)),
        # Kept, not deleted: reported so the confirmation can say so.
        "bookings_kept": max(bookings, len(linked)),
    }


def delete(conn: Any, domain: str, *, acknowledge_engaged: bool = False) -> dict[str, Any]:
    """Delete the prospect and its records. Idempotent: a company Outreach has nothing for answers
    ``found: False`` and zeros, so the Research Agent can call it for every company it deletes.

    Raises ProspectDeleteRefused (409, nothing written) when an item has been sent or answered and the caller
    has not acknowledged that its conversation history will go. Any database error propagates; the prospect
    row is removed last, so the same call can simply be repeated."""
    domain = normalize(domain)
    prospect, items = _stored(conn, domain)
    item_ids = [i["item_id"] for i in items]
    engaged = [i for i in items if i.get("stage") in ENGAGED_STAGES]
    if engaged and not acknowledge_engaged:
        raise ProspectDeleteRefused(
            f"{len(engaged)} of this company's {len(items)} campaign item(s) were already sent or answered "
            "(their conversation history would be deleted with them). Confirm the delete knowing that, or "
            "leave the company in place.")

    counts = {"events": 0, "messages": 0, "drafts": 0, "followups": 0}
    # Re-read the engaged count after the guard so the log says what was actually removed.
    for table, key, label in (
        ("followup_attempts", "item_id", "followups"),
        ("draft_versions", "item_id", "drafts"),
        ("conversation_messages", "item_id", "messages"),
        ("outreach_events", "item_id", "events"),
    ):
        for part in _chunks(item_ids):
            filt = f"in.({','.join(part)})"
            counts[label] += len(conn.select(table, **{key: filt}))
            conn.delete(table, **{key: filt})

    # Bookings stay; only the links go (what ON DELETE SET NULL does in the database).
    for part in _chunks(item_ids):
        conn.update("calendly_events", {"item_id": None}, item_id=f"in.({','.join(part)})")
    conn.update("calendly_events", {"research_domain": None}, research_domain=f"eq.{domain}")

    conn.delete("outreach_items", research_domain=f"eq.{domain}")
    conn.delete("prospects", research_domain=f"eq.{domain}")

    campaigns = sorted({i["campaign_id"] for i in items})
    result = {
        "domain": domain,
        "found": prospect is not None or bool(items),
        "prospects_removed": 1 if prospect is not None else 0,
        "items_removed": len(items),
        "engaged_items_removed": len(engaged),
        "campaigns_touched": campaigns,
        **{f"{k}_removed": v for k, v in counts.items()},
    }
    if result["found"]:
        # Identifiers and counts only: no addresses, subjects or message text.
        logger.info("prospect_deleted domain=%s items=%s engaged=%s campaigns=%s item_ids=%s stages=%s",
                    domain, len(items), len(engaged), campaigns, item_ids,
                    sorted({i.get("stage") or "unknown" for i in items}))
    return result
