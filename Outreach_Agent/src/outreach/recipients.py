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
# A usable address whose owner has no part in hiring (benefits, payroll, an engineer ...): a person must look.
UNSUITABLE_RECIPIENT = "unsuitable_recipient"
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


# --- who is worth writing to for a recruiting partnership -----------------------------------------------------
#
# CSG sells staffing, so the person who matters is whoever owns recruiting, not whoever is senior. A title is
# scored 0-100 (higher = closer to the recruiting decision); a score of SUITABLE_MIN or more is "suitable".
# Benefits, compensation, payroll and the like are HR but have no part in hiring partnerships, so they score
# near zero whatever their seniority. The same rules live in Research_Agent/src/csg/contact_relevance.py (it
# stops a Hunter search once a suitable person is found); Server/tests/test_contact_rules_parity.py keeps the two
# identical. Outreach is the source of truth for who actually receives an email.

SUITABLE_MIN = 50

_TA = re.compile(r"\b(talent acquisition|talent partner|talent sourc\w*|recruit\w*|sourcer|head of talent|"
                 r"chief talent|ta lead|ta partner|ta manager)\b")
_TALENT_PEOPLE = re.compile(r"\b(talent and culture|culture and talent|people and culture|talent and people)\b")
_COORD = re.compile(r"\b(coordinator|assistant|associate|intern|administrator|scheduler|trainee|apprentice)\b")
_HEAD = re.compile(r"\b(chief|head)\b")
_VP_DIR = re.compile(r"\b(vp|svp|evp|avp|vice president|director|president)\b")
_MANAGER = re.compile(r"\b(manager|mgr)\b")
_LEAD = re.compile(r"\b(lead|principal|staff|senior|sr)\b")
_OPS = re.compile(r"\b(operations|ops|systems|analytics|enablement|technology|tools|brand|marketing|programs?)\b")
_NOT_HIRING_HR = re.compile(
    r"\b(benefits?|compensation|payroll|total rewards|rewards|hris|people analytics|learning|training|"
    r"diversity|inclusion|dei|belonging|employee relations|employee experience|employee engagement|"
    r"immigration|mobility|wellness|well being|culture|talent management|talent development)\b")
_HR = re.compile(r"\b(human resources|hr|people|hrbp|workforce)\b")
_HR_TOP = re.compile(r"\b(chief people|chief human|chro)\b")
_HR_PARTNER = re.compile(r"\b(hr business partner|hrbp|people partner|people business partner)\b")
_HR_STAFF = re.compile(r"\b(specialist|generalist|analyst|partner|programs?)\b")
_ENG = re.compile(r"\b(engineering|engineer|technology|software|it|information technology|devops|platform|"
                  r"infrastructure|data|technical|cto|cio)\b")
_TECH_CHIEF = re.compile(r"\b(cto|cio|chief technology|chief technical|chief information)\b")
_LEADER = re.compile(r"\b(chief|vp|svp|evp|vice president|head|director|cto|cio)\b")
_COMPANY_HEAD = re.compile(r"(\bceo\b|chief executive|\bfounder\b|co founder|cofounder|\bowner\b|managing director|"
                           r"\bcoo\b|chief operating|(?<!vice )\bpresident\b)")
_PROCUREMENT = re.compile(r"\b(procurement|vendor management|strategic sourcing|supplier)\b")
# Addresses that belong to an inbox rather than a person. Hunter lists them with no name and no title.
_HIRING_INBOXES = frozenset({"careers", "career", "jobs", "job", "recruiting", "recruitment", "talent", "hiring", "hr"})
_SHARED_INBOXES = frozenset({
    "info", "sales", "support", "hello", "hi", "contact", "contactus", "press", "media", "legal", "compliance",
    "privacy", "security", "billing", "accounts", "finance", "marketing", "admin", "office", "help", "helpdesk",
    "team", "partners", "partnerships", "abuse", "webmaster", "noreply", "no-reply", "feedback", "enquiries",
    "inquiries", "investors"})


def _inbox(contact: dict[str, Any]) -> str:
    """The mailbox name, only for a contact with no person behind it (no name, no title); else empty."""
    if any(str(contact.get(k) or "").strip() for k in ("position", "first_name", "last_name")):
        return ""
    return str(contact.get("email") or "").strip().lower().partition("@")[0]


@dataclass(frozen=True)
class Relevance:
    score: int           # 0-100
    category: str
    suitable: bool
    why: str


def _clean_title(value: Any) -> str:
    text = str(value or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def classify(contact: dict[str, Any]) -> Relevance:
    """How close this person is to deciding on a recruiting partner, from their title (department is the
    fallback when there is no title). The address is read only to tell a shared inbox from a person: relevance and deliverability stay separate."""
    raw = str(contact.get("position") or "").strip()
    title = _clean_title(raw)
    shown = f" ({raw})" if raw else ""

    def done(score: int, category: str, why: str) -> Relevance:
        return Relevance(score, category, score >= SUITABLE_MIN, why + shown)

    inbox = _inbox(contact)
    if inbox in _HIRING_INBOXES:
        return done(25, "hiring_inbox", "A shared hiring inbox, not a person")
    if inbox in _SHARED_INBOXES:
        return done(2, "shared_mailbox", "A shared company inbox, not a person who hires")
    if not title:
        department = str(contact.get("department") or "").strip().lower()
        if department == "hr":
            return done(30, "hr_staff", "HR, but no job title on record")
        return done(10, "unknown", "No job title on record, so the role is unconfirmed")

    if _TA.search(title):
        if _COORD.search(title):
            return done(28, "recruiting_support", "Recruiting support role (coordination), not the hiring owner")
        if _HEAD.search(title):
            score, category, why = 100, "talent_leader", "Leads talent acquisition"
        elif _VP_DIR.search(title):
            score, category, why = 90, "talent_director", "Runs recruiting at director level or above"
        elif _MANAGER.search(title):
            score, category, why = 80, "recruiting_manager", "Manages recruiting"
        elif re.search(r"\blead\b", title):
            score, category, why = 72, "recruiting_lead", "Leads a recruiting team"
        elif _LEAD.search(title):
            score, category, why = 70, "senior_recruiter", "Senior recruiter: hands-on owner of hiring"
        else:
            score, category, why = 58, "recruiter", "Recruiter"
        if _OPS.search(title) and score >= 58:
            return done(min(score, 55), "recruiting_ops", "Runs recruiting operations or tooling, not the hiring itself")
        return done(score, category, why)

    if _TALENT_PEOPLE.search(title) and not _COORD.search(title):
        if _HEAD.search(title) or _VP_DIR.search(title):
            return done(85, "talent_people_leader", "Senior talent and people leader (recruiting usually reports here)")
        if _MANAGER.search(title):
            return done(62, "hr_leader", "Manages talent and people work")
    if _NOT_HIRING_HR.search(title):
        return done(5, "hr_specialty", "HR specialty with no part in recruiting partnerships (benefits, pay, learning, ...)")
    if _HR_TOP.search(title) or (_HR.search(title) and _HEAD.search(title)) \
            or (_HR.search(title) and re.search(r"\b(vp|svp|evp|vice president)\b", title)):
        if _OPS.search(title):
            return done(45, "hr_ops", "HR operations, not hiring")
        return done(62, "hr_leader", "Senior HR leader who oversees hiring")
    if _HR.search(title) and re.search(r"\bdirector\b", title):
        if _OPS.search(title):
            return done(45, "hr_ops", "HR operations, not hiring")
        return done(58, "hr_director", "HR director involved in hiring")
    if _HR_PARTNER.search(title):
        return done(54 if _LEAD.search(title) else 52, "hr_partner", "HR business partner to the hiring managers")
    if _HR.search(title) and _MANAGER.search(title):
        return done(52, "hr_manager", "HR manager involved in hiring")
    if _HR.search(title):
        return done(30, "hr_staff", "HR generalist or specialist, rarely owns vendor decisions")
    if _TECH_CHIEF.search(title) or (_ENG.search(title) and _LEADER.search(title)):
        return done(42, "hiring_manager", "Engineering/technology leader who hires, but not the recruiting owner")
    if _PROCUREMENT.search(title):
        return done(42, "procurement", "Buys outside services, but not the recruiting owner")
    if _ENG.search(title) and _MANAGER.search(title):
        return done(35, "hiring_manager", "Engineering manager who hires, but not the recruiting owner")
    if _COMPANY_HEAD.search(title):
        return done(38, "executive", "Runs the company, but not the recruiting owner")
    if _ENG.search(title):
        return done(20, "other", "Engineering role without hiring responsibility")
    return done(15, "other", "Role is not connected to hiring")


def authority(contact: dict[str, Any]) -> int:
    """Decision-making weight Hunter reports (executive 2, senior 1)."""
    return _SENIOR.get(_norm(contact.get("seniority")), 0)


def rank_key(contact: dict[str, Any]) -> tuple[int, int, int, int, int, float]:
    """Best recipient first: someone suitable for recruiting, then the closest to the recruiting decision
    (in bands of ten points, so a Director of Talent Acquisition beats a Chief People Officer), then a
    confirmed address within the band, then the exact title score, Hunter's authority and its confidence."""
    r = classify(contact)
    confidence = contact.get("confidence")
    return (
        int(r.suitable),
        r.score // 10,
        int(_norm(contact.get("verification")) == VALID),
        r.score,
        authority(contact),
        float(confidence) if isinstance(confidence, (int, float)) else 0.0,
    )


def best_contact(contacts: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """The one person to write to, among those with a usable address: a company never gets more
    than one email. Empty when nobody has a usable address."""
    candidates = usable_contacts(contacts)
    return max(candidates, key=rank_key) if candidates else {}


def known_contacts(prospect: Optional[ImportedProspect]) -> list[dict[str, Any]]:
    """Every contact cached with the company: what Research stored plus the people typed in by hand."""
    if prospect is None:
        return []
    return [c for c in (prospect.raw_prospect or {}).get("contacts") or [] if isinstance(c, dict) and c.get("email")]


def for_item(prospect: Optional[ImportedProspect], item: Any) -> Optional[ImportedProspect]:
    """The company as ONE campaign item sees it: the item's own recipient in place of the company's default.

    A company has a default contact (what the Prospects page shows) and each campaign item has the person its email
    is written to. They start the same and a person can make them differ, so choosing a recipient in one campaign
    never changes who another campaign writes to. The item's own address counts only while it is still one of the
    company's usable contacts; an item with none, or whose person is gone, follows the company default as before
    (and the send-time check holds it if that is not who the draft was prepared for)."""
    own = getattr(item, "to_email", None)
    if prospect is None or not own or same_address(own, prospect.contact_email):
        return prospect
    contact = next((c for c in known_contacts(prospect) if same_address(c.get("email"), own)), None)
    if contact is None or not usable(contact.get("email"), contact.get("verification")):
        return prospect
    name = " ".join(x for x in (contact.get("first_name"), contact.get("last_name")) if x) or None
    return prospect.model_copy(update={
        "contact_email": contact["email"], "contact_name": name, "contact_position": contact.get("position"),
        "contact_linkedin_url": contact.get("linkedin_url")})


def prospect_contact(prospect: Optional[ImportedProspect]) -> dict[str, Any]:
    """The cached contact the prospect is written to: the one with its address when Research sent it with the
    prospect (it carries department and seniority), else what the prospect itself records."""
    if prospect is None:
        return {}
    for contact in (prospect.raw_prospect or {}).get("contacts") or []:
        if isinstance(contact, dict) and same_address(contact.get("email"), prospect.contact_email):
            return contact
    return {"email": prospect.contact_email, "position": prospect.contact_position,
            "first_name": prospect.contact_name}


def suitability(prospect: Optional[ImportedProspect]) -> Optional[Relevance]:
    """How suitable the current recipient is for a recruiting email; None when there is no recipient."""
    contact = prospect_contact(prospect)
    return classify(contact) if contact.get("email") else None


def recipient_unsuitable(prospect: Optional[ImportedProspect]) -> bool:
    """True only when the recipient's role is known and has no part in recruiting. A person with no title on
    record is unconfirmed, not unsuitable: that never holds an item by itself."""
    relevance_ = suitability(prospect)
    return relevance_ is not None and not relevance_.suitable and relevance_.category != "unknown"


def _verification_note(verification: Any, usable_: bool) -> str:
    state = _norm(verification).replace("-", "_")
    if not usable_:
        return "address cannot be used (" + (state or "invalid") + ")"
    if state == VALID:
        return "Hunter confirmed this address"
    if state == "accept_all":
        return "accept-all address: a person must approve it before it is sent"
    return "address not confirmed: a person must approve it before it is sent"


def describe_contacts(contacts: Iterable[dict[str, Any]], current_email: Optional[str] = None,
                      default_email: Optional[str] = None) -> list[dict[str, Any]]:
    """Every contact of a company, best recipient first, each with why it ranks where it does.

    ``recommended`` marks the person the ranking would pick on its own; ``current`` the one now on the item.
    Addresses are only ever the ones Research stored; nothing is built or guessed."""
    items = [c for c in contacts if isinstance(c, dict) and c.get("email")]
    ordered = sorted(items, key=rank_key, reverse=True)
    top = best_contact(items)
    # Only a person who is actually suitable is *recommended*; when nobody is, the ranking still orders the list
    # (so a person can see the closest fits) but recommends no one, and the company needs contact discovery.
    best = top.get("email") if top and (classify(top).suitable or classify(top).category == "unknown") else None
    out: list[dict[str, Any]] = []
    for contact in ordered:
        r = classify(contact)
        ok = usable(contact.get("email"), contact.get("verification"))
        name = " ".join(x for x in (contact.get("first_name"), contact.get("last_name")) if x) or None
        out.append({
            "name": name,
            "first_name": contact.get("first_name"),
            "position": contact.get("position"),
            "email": contact.get("email"),
            "verification": contact.get("verification"),
            "linkedin_url": contact.get("linkedin_url"),
            "seniority": contact.get("seniority"),
            "department": contact.get("department"),
            "confidence": contact.get("confidence"),
            "source": contact.get("source") or "hunter",
            "found_at": contact.get("found_at"),
            "manual": contact.get("source") == "manual",
            "source_detail": contact.get("source_detail"),
            "notes": contact.get("notes"),
            "added_at": contact.get("added_at"),
            "added_by": contact.get("added_by"),
            "default": same_address(contact.get("email"), default_email) if default_email else False,
            "usable": ok,
            "send_ready": ok and _norm(contact.get("verification")) == VALID,
            "relevance": r.score,
            "category": r.category,
            "suitable": r.suitable,
            "why": r.why + "; " + _verification_note(contact.get("verification"), ok),
            "recommended": bool(best) and same_address(contact.get("email"), best),
            "current": same_address(contact.get("email"), current_email),
        })
    return out


def is_confirmed(verification: Any) -> bool:
    """Hunter itself confirmed the address (``valid``). Nothing a person types is ever this."""
    return _norm(verification) == VALID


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
