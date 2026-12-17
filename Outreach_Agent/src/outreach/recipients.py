"""Who a company's email can go to, and whether it may go without a person looking first.

* ``missing``     no usable address (none, malformed, ``invalid`` or ``disposable``): the company
  is not imported, gets no campaign item and can never be approved.
* ``unverified``  an address Hunter did not confirm (``accept_all``, unknown, webmail, no status):
  its draft waits in ``needs_review`` for a person's approval.
* ``valid``       Hunter confirmed the address.

One place for the rule, so import, campaign creation, approval and redrafting cannot disagree.
Addresses are only ever taken from Research; nothing here builds or guesses one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from .models import ImportedProspect

VALID, UNVERIFIED, MISSING = "valid", "unverified", "missing"
UNUSABLE_VERIFICATIONS = frozenset({"invalid", "disposable"})
# Why a recipient holds a draft back, told apart so a person sees what is actually wrong.
NEEDS_CONTACT, INVALID_RECIPIENT = "needs_contact", "invalid_recipient"
ACCEPT_ALL_RECIPIENT, UNKNOWN_RECIPIENT = "accept_all_recipient", "unknown_recipient"
# The synthetic test campaign (``ingest.create_test_campaign``) writes only to the owner's own mailboxes,
# on domains that can never be a real company's.
TEST_DOMAIN_SUFFIX = ".csg-internal.invalid"
_ADDRESS = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")

# What CSG sells is staffing, so the people who buy it come first: whoever runs hiring, then the
# engineering leaders who need the hires, then whoever runs the company or buys services.
_RELEVANCE: tuple[tuple[int, re.Pattern[str], frozenset[str]], ...] = (
    (3, re.compile(r"\b(talent|recruit\w*|staffing|workforce|people|human resources|hr|chro)\b"),
     frozenset({"hr"})),
    (2, re.compile(r"\b(engineer\w*|technology|technical|software|it|cto|cio|developers?|data)\b"),
     frozenset({"it"})),
    (1, re.compile(r"\b(ceo|coo|founder|co-founder|president|owner|chief executive|chief operating|"
                   r"operations|procurement|sourcing|managing director)\b"),
     frozenset({"executive", "management", "operations"})),
)
_SENIOR = {"executive": 2, "senior": 1}


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def usable(email: Any, verification: Any = None) -> bool:
    if not isinstance(email, str) or not _ADDRESS.match(email.strip()):
        return False
    return _norm(verification) not in UNUSABLE_VERIFICATIONS


def usable_contacts(contacts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [c for c in contacts if usable(c.get("email"), c.get("verification"))]


def relevance(contact: dict[str, Any]) -> int:
    title, department = _norm(contact.get("position")), _norm(contact.get("department"))
    for rank, words, departments in _RELEVANCE:
        if words.search(title) or department in departments:
            return rank
    return 0


def rank_key(contact: dict[str, Any]) -> tuple[int, int, int, int, float]:
    """Senior decision-makers first; then the most relevant function; then a confirmed address,
    the higher seniority and Hunter's confidence."""
    seniority = _SENIOR.get(_norm(contact.get("seniority")), 0)
    confidence = contact.get("confidence")
    return (
        int(seniority > 0),
        relevance(contact),
        int(_norm(contact.get("verification")) == VALID),
        seniority,
        float(confidence) if isinstance(confidence, (int, float)) else 0.0,
    )


def best_contact(contacts: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """The one person to write to, among those with a usable address: a company never gets more
    than one email. Empty when nobody has a usable address."""
    candidates = usable_contacts(contacts)
    return max(candidates, key=rank_key) if candidates else {}


def same_address(a: Optional[str], b: Optional[str]) -> bool:
    return _norm(a) == _norm(b)


def verification_of(prospect: ImportedProspect, email: Optional[str]) -> Optional[str]:
    """Hunter's status for this address, from the contacts cached with the prospect."""
    for contact in (prospect.raw_prospect or {}).get("contacts") or []:
        if isinstance(contact, dict) and same_address(contact.get("email"), email):
            return contact.get("verification")
    return None


def status(prospect: Optional[ImportedProspect]) -> str:
    """``valid``, ``unverified`` or ``missing`` for the address the company would be written to."""
    if prospect is None:
        return MISSING
    verification = verification_of(prospect, prospect.contact_email)
    if not usable(prospect.contact_email, verification):
        return MISSING
    return VALID if _norm(verification) == VALID else UNVERIFIED


def address(prospect: Optional[ImportedProspect]) -> Optional[str]:
    return prospect.contact_email if prospect and status(prospect) != MISSING else None


def recipient_reason(prospect: Optional[ImportedProspect]) -> Optional[str]:
    """What is wrong with the recipient, or None when it is ``valid``: ``needs_contact`` (no address at
    all), ``invalid_recipient`` (an address Hunter rejected or that is malformed), ``accept_all_recipient``
    or ``unknown_recipient`` (an address Hunter could not confirm)."""
    state = status(prospect)
    if state == VALID:
        return None
    email = prospect.contact_email if prospect is not None else None
    if state == MISSING:
        return INVALID_RECIPIENT if email else NEEDS_CONTACT
    verification = _norm(verification_of(prospect, email)).replace("-", "_")
    return ACCEPT_ALL_RECIPIENT if verification == "accept_all" else UNKNOWN_RECIPIENT


# --- the final check before an email leaves ---------------------------------------------------------

def approved_address(events: Iterable[Any]) -> Optional[str]:
    """The address a person approved, from the item's audit trail: the latest move into ``pending`` counts
    only when a person made it and named the address. A move by the system, or an approval from before the
    address was recorded, proves nothing about who the person agreed to write to."""
    moves = [e for e in events if getattr(e, "event_type", None) == "stage_change"
             and getattr(e, "to_stage", None) == "pending"]
    if not moves or moves[-1].actor != "user":
        return None
    recipient = (moves[-1].detail or {}).get("recipient")
    return recipient if isinstance(recipient, str) and recipient.strip() else None


@dataclass(frozen=True)
class SendBlock:
    code: str          # no_usable_recipient | recipient_changed | approval_required
    message: str       # said to a person


def send_block(prospect: Optional[ImportedProspect], item: Any, events: Iterable[Any]) -> Optional[SendBlock]:
    """Why Send must not email this ``pending`` item now, or None when it may go.

    Checked immediately before each email, whatever put the item in ``pending``:
    * the address must be usable (never missing, invalid or disposable);
    * it must be the one the draft was prepared for (``item.to_email``) -- a different person is a
      different email;
    * an address Hunter has not confirmed (accept-all, unknown) goes only with a person's recorded
      approval of that very address. A ``valid`` address needs no approval.
    """
    if str(getattr(item, "research_domain", "")).endswith(TEST_DOMAIN_SUFFIX):
        return None
    reason = recipient_reason(prospect)
    if reason in (NEEDS_CONTACT, INVALID_RECIPIENT):
        return SendBlock("no_usable_recipient", "no contact email that can be used"
                         + (" (the stored address is invalid)" if reason == INVALID_RECIPIENT else ""))
    address_now = prospect.contact_email  # type: ignore[union-attr]
    if getattr(item, "to_email", None) and not same_address(item.to_email, address_now):
        return SendBlock("recipient_changed", f"the recipient changed to {address_now}; check the draft and approve it again")
    if reason in (ACCEPT_ALL_RECIPIENT, UNKNOWN_RECIPIENT) and not same_address(approved_address(events), address_now):
        kind = "accept-all" if reason == ACCEPT_ALL_RECIPIENT else "unverified"
        return SendBlock("approval_required", f"{address_now} is an {kind} address: a person must approve it before it is sent")
    return None
