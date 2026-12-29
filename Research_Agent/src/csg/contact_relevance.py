"""Is this person worth writing to about a recruiting partnership?

Research uses this to decide when a Hunter search has found someone suitable (so it does not stop at the first
technically usable address) and to show a company's contacts in a sensible order with a reason. Who actually
receives an email is decided in Outreach (``Outreach_Agent/src/outreach/recipients.py``), which holds the same rules;
``Server/tests/test_contact_rules_parity.py`` fails if the two drift apart.

A title is scored 0-100, higher meaning closer to the recruiting decision. Relevance is judged from the title
alone; deliverability (is the address valid?) is a separate question.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

_SENIOR = {"executive": 2, "senior": 1}


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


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


def is_suitable(contact: dict[str, Any]) -> bool:
    return classify(contact).suitable


def has_unrated(contacts: Iterable[dict[str, Any]]) -> bool:
    """Whether the only people with usable addresses are ones whose role is unknown (no title on record)."""
    from .recipients import usable
    return any(usable(c) and classify(c).category == "unknown" for c in contacts)


def has_acceptable(contacts: Iterable[dict[str, Any]]) -> bool:
    """Whether a contact with a usable address is either suitable for recruiting or has no title on record.
    Only a role known to be unrelated (benefits, payroll, an engineer ...) keeps a search going: a missing title
    is not evidence of an unsuitable person, and is not worth another paid search."""
    from .recipients import usable
    return any(usable(c) and (classify(c).suitable or classify(c).category == "unknown") for c in contacts)


def has_suitable(contacts: Iterable[dict[str, Any]]) -> bool:
    """Whether any contact with an address that can be written to is also someone suitable for recruiting."""
    from .recipients import usable
    return any(usable(c) and is_suitable(c) for c in contacts)


def sort_key(contact: dict[str, Any]) -> tuple[int, int, int, int, int, float]:
    """Most suitable first (the same ordering Outreach uses to pick the recipient)."""
    r = classify(contact)
    confidence = contact.get("confidence")
    return (
        int(r.suitable), r.score // 10, int(_norm(contact.get("verification")) == "valid"), r.score,
        authority(contact), float(confidence) if isinstance(confidence, (int, float)) else 0.0,
    )


def annotate(contacts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Contacts best-first, each with ``relevance``, ``suitable`` and a plain reason; stored rows are not changed."""
    ordered = sorted((dict(c) for c in contacts), key=sort_key, reverse=True)
    for c in ordered:
        r = classify(c)
        c["relevance"], c["suitable"], c["category"], c["why"] = r.score, r.suitable, r.category, r.why
    return ordered
