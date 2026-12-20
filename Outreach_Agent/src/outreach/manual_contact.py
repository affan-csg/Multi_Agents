"""The company's contacts: the people Research found and the people a person types in, who is the company's
default, and who one campaign's email is written to.

Research may find no address for a qualified company; that never stops the company (it waits in Manual Review as
"Contact needed"). This module lets a person supply contacts and, in the same step, write the email:

* **Contacts** are kept on the existing prospect (``raw_prospect["manual_contacts"]``) and shown beside the contacts
  Research stored (``raw_prospect["contacts"]``), so ranking, Change Recipient, the approval record and the send-time
  check treat them alike. A re-import merges them back in (``merge_into_detail``): Research never erases a contact a
  person typed. A person gives name, title, work email, and optionally a LinkedIn address, where the contact came from
  (``source_detail``) and notes.
* **Duplicates** are refused by address (case-insensitive) across everything the company holds, Research's and the
  person's alike; adding the same address again adds nothing (and only refreshes what a person typed).
* **Unverified**: ``verification`` is None and ``source`` is ``manual``. Nothing here marks an address ``valid``: an
  unconfirmed address is only ever sent with a person's recorded approval of that exact address
  (``recipients.send_block``).
* **Default and campaign recipient are separate.** The company's default contact (``prospect.contact_*``, what the
  Prospects page shows) is what a new item starts with; each campaign item has its own recipient (``item.to_email``,
  read through ``recipients.for_item``). Choosing someone for one campaign also makes them the company's default, but
  never changes who another campaign's item is written to. Every change of default or recipient is kept in
  ``raw_prospect["contact_history"]`` (and the item's audit trail); nothing is overwritten without a record.
* **Never approves, never sends**: adding a contact or saving a draft leaves the item in (or returns it to)
  ``needs_review``. Saving the email text is the same save every draft goes through (``api.save_draft``).
* Nothing is created apart from the contact: the same prospect and the same campaign item are updated in place, so
  there are no duplicate items.

Addresses are exactly what the person typed. Nothing here builds, guesses or looks one up.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from . import db, recipient_change, recipients
from .models import ImportedProspect, OutreachEvent, OutreachItem

EVENT = "manual_contact_added"
SOURCE = "manual"
KEY = "manual_contacts"
HISTORY = recipient_change.HISTORY
_ADDRESS = re.compile(r"^[^@\s,;<>()\[\]\\\"]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$")
_LINKEDIN = re.compile(r"^https?://([a-z0-9-]+\.)?linkedin\.com/\S+$", re.IGNORECASE)
MAX_TEXT = 200
MAX_NOTES = 1000


class ManualContactError(Exception):
    """The contact was refused; ``status`` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --- reading ---------------------------------------------------------------------------------------------

def split_name(name: str) -> tuple[Optional[str], Optional[str]]:
    parts = name.split()
    if not parts:
        return None, None
    return parts[0], (" ".join(parts[1:]) or None)


def _full_name(contact: dict[str, Any]) -> Optional[str]:
    return " ".join(x for x in (contact.get("first_name"), contact.get("last_name")) if x) or None


def manual_contacts(prospect: Optional[ImportedProspect]) -> list[dict[str, Any]]:
    return [c for c in ((prospect.raw_prospect or {}).get(KEY) or []) if isinstance(c, dict) and c.get("email")] if prospect else []


def history(prospect: Optional[ImportedProspect]) -> list[dict[str, Any]]:
    return [h for h in ((prospect.raw_prospect or {}).get(HISTORY) or []) if isinstance(h, dict)] if prospect else []


def merge_into_detail(detail: dict[str, Any], previous: Optional[ImportedProspect]) -> dict[str, Any]:
    """``detail`` (what Research says now) with the contacts a person typed added to its ``contacts``, so a
    re-import keeps them. An address Research also stores keeps Research's record (its own verification wins)."""
    typed = manual_contacts(previous)
    if not typed:
        return detail
    stored = [c for c in (detail.get("contacts") or []) if isinstance(c, dict)]
    extra = [c for c in typed if not any(recipients.same_address(c.get("email"), s.get("email")) for s in stored)]
    return {**detail, "contacts": stored + extra}


def keep_in(prospect: ImportedProspect, previous: Optional[ImportedProspect]) -> ImportedProspect:
    """Carry what a person typed (and the record of who was chosen when) onto a prospect rebuilt from Research."""
    carried: dict[str, Any] = {}
    if manual_contacts(previous):
        carried[KEY] = manual_contacts(previous)
    if history(previous):
        carried[HISTORY] = history(previous)
    if carried:
        prospect.raw_prospect = {**(prospect.raw_prospect or {}), **carried}
    return prospect


def contacts_view(conn: Any, domain: str, item_id: Optional[str] = None) -> dict[str, Any]:
    """Everyone the company holds (Research's and the person's), best recipient first, each with why and how sure
    the address is; who the company default is, and, for an item, who its email is written to now."""
    prospect = db.get_prospect(conn, domain)
    if prospect is None:
        raise ManualContactError(f"no cached prospect for {domain}", 404)
    item: Optional[OutreachItem] = None
    if item_id:
        item = db.get_item(conn, item_id)
        if item is None or item.research_domain != domain:
            raise ManualContactError(f"{item_id} not found", 404)
    seen = recipients.for_item(prospect, item) if item else prospect
    current = seen.contact_email if item else None
    described = recipients.describe_contacts(recipient_change.cached_contacts(prospect), current, prospect.contact_email)
    recommended = next((c for c in described if c["recommended"]), None)
    override = (prospect.raw_prospect or {}).get("recipient_override")
    return {
        "domain": domain, "name": prospect.name, "item_id": item_id,
        "stage": item.stage if item else None,
        "research_run_id": prospect.research_run_id,
        "default_email": prospect.contact_email,
        "current_email": current,
        "recommended_email": recommended["email"] if recommended else None,
        "can_change": bool(item and item.stage in recipient_change.UNSENT and item.sent_at is None),
        "chosen_by_person": bool(isinstance(override, dict) and recipients.same_address(
            override.get("email"), current if item else prospect.contact_email)),
        "any_suitable": any(c["suitable"] and c["usable"] for c in described),
        "contacts": described,
        "history": list(reversed(history(prospect)))[:50],
    }


# --- checking what was typed ------------------------------------------------------------------------------

def _clean(value: Optional[str], limit: int = MAX_TEXT) -> Optional[str]:
    text = " ".join((value or "").split())
    return text[:limit] or None


def validate(name: Optional[str], position: Optional[str], email: Optional[str], linkedin_url: Optional[str],
             source_detail: Optional[str] = None, notes: Optional[str] = None) -> dict[str, Any]:
    """The contact as it will be stored, or a ManualContactError saying what is wrong."""
    full_name, title, address = _clean(name), _clean(position), (email or "").strip()
    if not full_name:
        raise ManualContactError("the contact's full name is needed")
    if not title:
        raise ManualContactError("the contact's job title is needed")
    if not address or not _ADDRESS.match(address):
        raise ManualContactError("that does not look like an email address")
    if len(address) > 254:
        raise ManualContactError("that email address is too long")
    link = (linkedin_url or "").strip() or None
    if link and not _LINKEDIN.match(link):
        raise ManualContactError("the LinkedIn address must be a linkedin.com link")
    first, last = split_name(full_name)
    note = " ".join((notes or "").split())[:MAX_NOTES] or None
    return {"email": address, "first_name": first, "last_name": last, "position": title,
            "linkedin_url": link, "verification": None, "source": SOURCE,
            "source_detail": _clean(source_detail), "notes": note}


def _same_domain(address: str, domain: str) -> bool:
    host = address.rsplit("@", 1)[-1].lower()
    company = domain.lower()
    return host == company or host.endswith("." + company) or company.endswith("." + host)


def _same_link(a: Optional[str], b: Optional[str]) -> bool:
    norm = lambda v: (v or "").strip().lower().rstrip("/")   # noqa: E731
    return bool(norm(a)) and norm(a) == norm(b)


# --- changing the company's contacts (no database writes here: they work on a copy) -----------------------------

def _store(prospect: ImportedProspect, contact: dict[str, Any], now: Any, actor: str) -> tuple[ImportedProspect, dict[str, Any], dict[str, Any]]:
    """The prospect with ``contact`` among its contacts, and what happened: ``added`` (a new address), ``duplicate``
    (``research`` or ``manual``: the address was already held) and ``similar`` (another address with the same LinkedIn
    profile). A typed address already typed is refreshed with whatever new the person gave; one Research holds is
    left exactly as Research has it."""
    out = prospect.model_copy(deep=True)
    raw = dict(out.raw_prospect or {})
    contacts = [c for c in raw.get("contacts") or [] if isinstance(c, dict)]
    typed = [c for c in raw.get(KEY) or [] if isinstance(c, dict)]
    stored = {**contact, "added_by": actor, "added_at": db._iso(now)}
    outcome: dict[str, Any] = {"added": True, "duplicate": None, "similar": None}

    in_typed = next((c for c in typed if recipients.same_address(c.get("email"), contact["email"])), None)
    in_research = next((c for c in contacts if recipients.same_address(c.get("email"), contact["email"]) and c is not in_typed
                        and c.get("source") != SOURCE), None)
    if in_research is not None and in_typed is None:
        outcome.update(added=False, duplicate="research")
        stored = in_research
    elif in_typed is not None:
        outcome.update(added=False, duplicate="manual")
        stored = {**in_typed, **{k: v for k, v in contact.items() if v and k not in ("verification", "source")}}
        typed = [stored if c is in_typed else c for c in typed]
        contacts = [stored if recipients.same_address(c.get("email"), contact["email"]) else c for c in contacts]
    else:
        typed.append(stored)
        contacts.append(stored)
        for other in contacts:
            if other is not stored and _same_link(other.get("linkedin_url"), contact.get("linkedin_url")):
                outcome["similar"] = other.get("email")
    raw["contacts"], raw[KEY] = contacts, typed
    out.raw_prospect = raw
    return out, stored, outcome


# --- the company-level actions ----------------------------------------------------------------------------

def add_company_contact(conn: Any, domain: str, *, name: Optional[str], position: Optional[str], email: Optional[str],
                        linkedin_url: Optional[str] = None, source_detail: Optional[str] = None,
                        notes: Optional[str] = None, make_default: bool = False, actor: str = "user") -> dict[str, Any]:
    """Add a contact to the company (no campaign needed). ``make_default`` also makes it the company's default
    contact; nothing is approved or sent, and no campaign item changes."""
    prospect = db.get_prospect(conn, domain)
    if prospect is None:
        raise ManualContactError(f"no cached prospect for {domain}", 404)
    contact = validate(name, position, email, linkedin_url, source_detail, notes)
    now = db.utcnow()
    changed, stored, outcome = _store(prospect, contact, now, actor)
    if outcome["added"]:
        raw = dict(changed.raw_prospect)
        raw[HISTORY] = recipient_change.record_history(raw, now, actor, "contact_added", email=contact["email"])
        changed.raw_prospect = raw
    if make_default and not recipients.same_address(changed.contact_email, stored["email"]):
        changed = recipient_change.make_default(changed, stored, now, actor, kind="default_changed")
    db.upsert_prospect(conn, changed)
    return {"domain": domain, "added": outcome["added"], "duplicate_of": outcome["duplicate"],
            "similar_to": outcome["similar"], "email": stored["email"], "unverified": True,
            "default": recipients.same_address(changed.contact_email, stored["email"]),
            "domain_match": _same_domain(contact["email"], domain)}


def set_default_contact(conn: Any, domain: str, email: str, *, actor: str = "user") -> dict[str, Any]:
    """Make one of the company's contacts its default (what the Prospects page shows and a new campaign item starts
    with). No campaign item that already has its own recipient changes, and nothing is approved or sent."""
    prospect = db.get_prospect(conn, domain)
    if prospect is None:
        raise ManualContactError(f"no cached prospect for {domain}", 404)
    chosen = next((c for c in recipient_change.cached_contacts(prospect) if recipients.same_address(c.get("email"), email)), None)
    if chosen is None:
        raise ManualContactError("that address is not one of this company's contacts")
    if not recipients.usable(chosen.get("email"), chosen.get("verification")):
        raise ManualContactError("that address cannot be written to (it is invalid or disposable)")
    if recipients.same_address(prospect.contact_email, chosen["email"]):
        return {"domain": domain, "default": chosen["email"], "changed": False}
    changed = recipient_change.make_default(prospect, chosen, db.utcnow(), actor, kind="default_changed")
    db.upsert_prospect(conn, changed)
    return {"domain": domain, "default": chosen["email"], "changed": True,
            "previous_default": prospect.contact_email}


# --- the campaign-item action ------------------------------------------------------------------------------

def add_contact(conn: Any, item_id: str, *, name: Optional[str], position: Optional[str], email: Optional[str],
                linkedin_url: Optional[str] = None, source_detail: Optional[str] = None, notes: Optional[str] = None,
                select: Optional[bool] = None, actor: str = "user") -> dict[str, Any]:
    """Add a typed-in contact to this item's company and, when it is to be the recipient, put it on the item.

    ``select`` None means: it becomes this item's recipient only when the item has none yet. Choosing it also makes
    it the company's default (so the Prospects page shows it) but never touches another campaign's item. Never
    approves, never moves an item to ``pending`` and never sends; an item that was ``pending`` goes back to
    ``needs_review`` when its recipient changes (``recipient_change``)."""
    item: Optional[OutreachItem] = db.get_item(conn, item_id)
    if item is None:
        raise ManualContactError(f"{item_id} not found", 404)
    if item.stage not in recipient_change.UNSENT or item.sent_at is not None:
        raise ManualContactError("a contact can be added only while the email has not been sent")
    prospect = db.get_prospect(conn, item.research_domain)
    if prospect is None:
        raise ManualContactError(f"no cached prospect for {item.research_domain}", 404)
    contact = validate(name, position, email, linkedin_url, source_detail, notes)

    now = db.utcnow()
    seen = recipients.for_item(prospect, item)
    current = seen.contact_email if seen else None            # who this campaign's email is written to now
    changed, stored, outcome = _store(prospect, contact, now, actor)
    if outcome["added"]:
        raw = dict(changed.raw_prospect)
        raw[HISTORY] = recipient_change.record_history(raw, now, actor, "contact_added", email=contact["email"], item_id=item.item_id,
                               campaign_id=item.campaign_id)
        changed.raw_prospect = raw
    choose = (not current) if select is None else bool(select)

    result: dict[str, Any] = {
        "item_id": item_id, "recipient": current, "added": outcome["added"], "duplicate_of": outcome["duplicate"],
        "similar_to": outcome["similar"], "selected": False, "stage": item.stage, "verification": stored.get("verification"),
        "unverified": not recipients.is_confirmed(stored.get("verification")),
        "domain_match": _same_domain(contact["email"], item.research_domain)}
    if not choose or recipients.same_address(current, stored["email"]):
        db.upsert_prospect(conn, changed)
        _audit(conn, item, now, actor, stored, selected=False)
        return {**result, "selected": recipients.same_address(current, stored["email"])}

    if current:
        # Another person is this campaign's recipient now: the ordinary change (drops the earlier approval, keeps
        # the old draft in the audit trail, makes the choice the company default, always lands in needs_review).
        db.upsert_prospect(conn, changed)
        outcome_change = recipient_change.change_recipient(conn, item_id, stored["email"], actor=actor)
        _audit(conn, item, now, actor, stored, selected=True)
        return {**result, "selected": True, "recipient": stored["email"],
                "stage": outcome_change.get("stage", item.stage), "greeting_updated": outcome_change.get("greeting_updated", False)}

    # This item had nobody: the prospect (the company default follows), then the item.
    changed = recipient_change.make_default(changed, stored, now, actor, kind="recipient_chosen", item=item, note="added by hand")
    db.upsert_prospect(conn, changed)
    body, greeted = recipient_change.swap_greeting(item.body, "there", stored.get("first_name"))
    db.update_item_fields(conn, item_id, to_email=stored["email"], **({"body": body} if greeted else {}))
    if greeted:
        from .learning import snapshots as lifecycle
        lifecycle.capture(conn, item_id, lifecycle.SYSTEM_EDIT, source="greeting_update", actor="system")
    if item.stage != "needs_review":
        db.set_stage(conn, item_id, "needs_review", actor="user" if actor == "user" else "system", detail={
            "reason": "a contact was added; check the draft and approve it", "recipient": stored["email"]})
    _audit(conn, item, now, actor, stored, selected=True)
    return {**result, "selected": True, "recipient": stored["email"], "stage": "needs_review", "greeting_updated": greeted}


def _audit(conn: Any, item: OutreachItem, now: Any, actor: str, contact: dict[str, Any], *, selected: bool) -> None:
    db.add_event(conn, OutreachEvent(
        event_id=f"{item.item_id}-contact-{int(now.timestamp() * 1000000)}", item_id=item.item_id, event_type=EVENT,
        from_stage=item.stage, to_stage=item.stage, actor=actor,
        detail={"email": contact["email"], "name": _full_name(contact), "position": contact.get("position"),
                "verification": contact.get("verification"), "source": contact.get("source"),
                "source_detail": contact.get("source_detail"), "selected_as_recipient": selected}))
