"""Changing who an unsent email is addressed to.

A person looks at a company's contacts, picks another, and this module makes the existing prospect and the
existing campaign item agree on that person, without creating anything new:

* only an unsent item (``needs_review`` or ``pending``) can change; the new address must be one of the contacts
  Research stored for the company, and one that can be written to at all;
* the prospect keeps the choice (``raw_prospect["recipient_override"]``) so a later re-import does not undo it, and it
  becomes the company's default contact (what the Prospects page shows). The record of who was chosen when is kept
  (``raw_prospect["contact_history"]``);
* the item's address and the greeting follow; the draft as it was before is kept in the audit event. No other
  campaign's item changes: each item has its own recipient (``recipients.for_item``);
* an approval belongs to one address, so the new recipient starts unapproved, and the item is always put
  into ``needs_review``. It is never moved to ``pending`` and nothing is sent: a person approves it afterwards,
  exactly as for any other held draft.

Addresses are only ever taken from the stored contacts; nothing here builds or guesses one.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from . import db, recipients
from .models import ImportedProspect, OutreachEvent, OutreachItem

EVENT = "recipient_change"
UNSENT = ("needs_review", "pending")
HISTORY = "contact_history"
HISTORY_LIMIT = 100


class RecipientChangeError(Exception):
    """The change was refused; ``status`` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def cached_contacts(prospect: Optional[ImportedProspect]) -> list[dict[str, Any]]:
    """The company's contacts as cached with the prospect; when none were cached, just the one recipient."""
    if prospect is None:
        return []
    cached = [c for c in (prospect.raw_prospect or {}).get("contacts") or [] if isinstance(c, dict) and c.get("email")]
    if cached:
        return cached
    if prospect.contact_email:
        first, _, last = (prospect.contact_name or "").partition(" ")
        return [{"email": prospect.contact_email, "first_name": first or None, "last_name": last or None,
                 "position": prospect.contact_position, "linkedin_url": prospect.contact_linkedin_url,
                 "verification": None}]
    return []


def record_history(raw: dict[str, Any], now: Any, actor: str, kind: str, **fields: Any) -> list[dict[str, Any]]:
    """The company's record of contact changes with one more entry (nothing is ever removed from it)."""
    entries = [h for h in (raw.get(HISTORY) or []) if isinstance(h, dict)]
    entries.append({"at": db._iso(now), "by": actor, "kind": kind, **{k: v for k, v in fields.items() if v is not None}})
    return entries[-HISTORY_LIMIT:]


def make_default(prospect: ImportedProspect, chosen: dict[str, Any], now: Any, actor: str, *, kind: str,
                 item: Optional[OutreachItem] = None, note: Optional[str] = None) -> ImportedProspect:
    """The prospect with ``chosen`` as the company's default contact, the person's choice remembered so a re-import
    keeps it, and the change recorded. Works on a copy; the caller stores it."""
    out = prospect.model_copy(deep=True)
    previous = out.contact_email
    out.contact_email = chosen["email"]
    out.contact_name = _full_name(chosen)
    out.contact_position = chosen.get("position")
    out.contact_linkedin_url = chosen.get("linkedin_url")
    raw = dict(out.raw_prospect or {})
    raw["recipient_override"] = {"email": chosen["email"], "previous_email": previous, "by": actor,
                                 "at": db._iso(now), **({"note": note} if note else {})}
    raw[HISTORY] = record_history(raw, now, actor, kind, email=chosen["email"], previous_email=previous,
                                  item_id=item.item_id if item else None, campaign_id=item.campaign_id if item else None)
    out.raw_prospect = raw
    return out


def swap_greeting(body: Optional[str], old_first: Optional[str], new_first: Optional[str]) -> tuple[Optional[str], bool]:
    """Address the draft to the new person: only the salutation's name changes. Returns ``(body, changed)``;
    a draft whose opening is not a plain "Hi <first name>," is left exactly as written (changed is False)."""
    if not body or not old_first or not new_first:
        return body, False
    pattern = re.compile(r"^(\s*(?:Hi|Hello|Hey|Dear)\s+)" + re.escape(old_first.strip()) + r"(\s*[,:]?)", re.IGNORECASE)
    swapped, count = pattern.subn(lambda m: m.group(1) + new_first.strip() + m.group(2), body, count=1)
    return (swapped, True) if count else (body, False)


def _full_name(contact: dict[str, Any]) -> Optional[str]:
    return " ".join(x for x in (contact.get("first_name"), contact.get("last_name")) if x) or None


def change_recipient(conn: Any, item_id: str, email: str, *, actor: str = "user",
                     note: Optional[str] = None) -> dict[str, Any]:
    """Make ``email`` the recipient of this unsent item. See the module docstring for what that guarantees."""
    item: Optional[OutreachItem] = db.get_item(conn, item_id)
    if item is None:
        raise RecipientChangeError(f"{item_id} not found", 404)
    if item.stage not in UNSENT or item.sent_at is not None:
        raise RecipientChangeError("only an item that has not been sent can change recipient")
    prospect = db.get_prospect(conn, item.research_domain)
    if prospect is None:
        raise RecipientChangeError(f"no cached prospect for {item.research_domain}", 404)

    contacts = cached_contacts(prospect)
    chosen = next((c for c in contacts if recipients.same_address(c.get("email"), email)), None)
    if chosen is None:
        raise RecipientChangeError("that address is not one of this company's stored contacts")
    if not recipients.usable(chosen.get("email"), chosen.get("verification")):
        raise RecipientChangeError("that address cannot be written to (it is invalid or disposable)")

    # who this campaign's email was written to until now (its own recipient, else the company default)
    seen = recipients.for_item(prospect, item)
    previous_email = seen.contact_email if seen else None
    previous = next((c for c in contacts if recipients.same_address(c.get("email"), previous_email)), None) or {
        "email": previous_email, "position": seen.contact_position if seen else None,
        "first_name": ((seen.contact_name if seen else None) or "").split(" ")[0] or None}
    same = recipients.same_address(previous_email, chosen["email"]) and recipients.same_address(item.to_email, chosen["email"])
    if same:
        return {"changed": False, "item_id": item_id, "recipient": chosen["email"], "stage": item.stage,
                "greeting_updated": False}

    now = db.utcnow()
    # 1. the prospect: the choice becomes the company default too (the Prospects page shows it), kept across
    #    re-imports and recorded; other campaigns' items keep their own recipients
    db.upsert_prospect(conn, make_default(prospect, chosen, now, actor, kind="recipient_changed", item=item, note=note))

    # 2. the item: the address, and the greeting (the draft before is kept in the audit event)
    body, greeting_updated = swap_greeting(item.body, previous.get("first_name"), chosen.get("first_name"))
    db.update_item_fields(conn, item_id, to_email=chosen["email"], **({"body": body} if greeting_updated else {}))
    if greeting_updated:
        from .learning import snapshots as lifecycle
        lifecycle.capture(conn, item_id, lifecycle.SYSTEM_EDIT, source="greeting_update", actor="system")

    # 3. the audit trail: who, when, from whom to whom, and the draft as it was
    db.add_event(conn, OutreachEvent(
        event_id=f"{item_id}-recipient-{int(now.timestamp() * 1000000)}", item_id=item_id, event_type=EVENT,
        from_stage=item.stage, to_stage="needs_review", actor=actor,
        detail={
            "previous_recipient": previous_email, "previous_name": _full_name(previous),
            "previous_position": previous.get("position"), "new_recipient": chosen["email"],
            "new_name": _full_name(chosen), "new_position": chosen.get("position"),
            "verification": chosen.get("verification"), "greeting_updated": greeting_updated,
            "previous_subject": item.subject, "previous_body": item.body,
            **({"note": note} if note else {})}))

    # 4. never pending, never sent: the previous approval was for another address, so a person decides again
    if item.stage != "needs_review":
        db.set_stage(conn, item_id, "needs_review", actor=actor if actor == "user" else "system", detail={
            "reason": "the recipient was changed; check the draft and approve it again",
            "previous_recipient": previous_email, "recipient": chosen["email"]})
    return {"changed": True, "item_id": item_id, "recipient": chosen["email"], "previous_recipient": previous_email,
            "stage": "needs_review", "greeting_updated": greeting_updated}
