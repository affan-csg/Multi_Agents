"""What a company is hiring for, read deterministically from its own postings.

Only a posting that ``posting_validation`` counts as ACTIVE (read on the
employer's own source recently, ownership verified) contributes. Nothing here
calls a model, changes a score or a qualification criterion, and nothing here
says the company *needs* outside staffing: a hiring signal is evidence of
hiring activity. A staffing need is reported only when a posting itself says,
in an affirmative sentence, that the employer uses staffing or contract
partners.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable, Optional

from . import posting_validation

# First match wins, so the narrower functions come before "engineering".
_FUNCTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Security", re.compile(r"\b(security|infosec|appsec|soc analyst|threat|detection (?:and|&) response|grc|compliance engineer)\b", re.I)),
    # A growth or content *engineer* builds software; the marketing word only says what it is for.
    ("Engineering", re.compile(r"\b(?:growth|marketing|content|seo|brand|lifecycle)\s+(?:engineer|developer)\b", re.I)),
    # "Data Platform Engineer", "Data Infrastructure Engineer": up to two words between "data" and the role.
    ("Data & machine learning", re.compile(r"\b(data(?:\s+[\w&/-]+){0,2}?\s+(?:scientist|engineer|analyst|architect|developer)|machine learning|mlops|ml engineer|ai engineer|research scientist|analytics engineer|applied scientist)\b", re.I)),
    ("Sales", re.compile(r"\b(account executive|sales|business development|sdr|bdr|solutions engineer|sales engineer|revenue|partnerships?)\b", re.I)),
    ("Customer success & support", re.compile(r"\b(customer success|customer support|support engineer|technical support|implementation|onboarding|customer experience|account manager)\b", re.I)),
    ("Product & design", re.compile(r"\b(product manager|product management|product design|designer|ux|ui/ux|user research)\b", re.I)),
    ("Marketing", re.compile(r"\b(marketing|growth|content|brand|demand gen|communications|seo)\b", re.I)),
    ("Engineering", re.compile(r"\b(engineer|developer|software|backend|back-end|frontend|front-end|full[- ]?stack|devops|sre|site reliability|platform|infrastructure|qa|quality assurance|architect|mobile|ios|android)\b", re.I)),
    ("People & recruiting", re.compile(r"\b(recruit|talent|people (?:partner|operations|ops)|human resources|hr\b|sourcer)\b", re.I)),
    ("Finance & legal", re.compile(r"\b(finance|accountant|accounting|controller|fp&a|payroll|tax|legal|counsel|paralegal)\b", re.I)),
    ("Operations & IT", re.compile(r"\b(operations|it support|it admin|systems admin|office manager|executive assistant|program manager|procurement|supply chain)\b", re.I)),
)
_EXECUTIVE = re.compile(r"\b(chief|vp|vice president|head of|cto|ceo|cfo|coo)\b", re.I)
# "Associate Director" is a director; "Associate Product Manager" is where a product career starts.
_ASSOCIATE_DIRECTOR = re.compile(r"\bassociate\s+(?:director|vice president|vp)\b", re.I)
_EARLY = re.compile(r"\b(intern|internship|junior|jr\.?|graduate|new grad|associate|apprentice)\b", re.I)
_MANAGER = re.compile(r"\b(director|manager)\b", re.I)
_SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal)\b", re.I)
# "lead" is a level only when it names the person who leads ("Tech Lead", "Lead Engineer"); in
# "Lead Generation Specialist" or "Lead Qualification Analyst" it is the sales term.
_LEAD = re.compile(r"\blead\b(?!s?\s+(?:gen\b|generation|qualif|nurtur|scor|captur|routing|developm|manage|respons|research|op))",
                   re.I)
_CONTRACT = re.compile(r"\b(contract|contractor|temporary|temp|fixed[- ]term|freelance)\b", re.I)

# An employer saying, in so many words, that it uses staffing or contract-workforce partners to
# deliver work. Generic recruiting-agency language ("we partner with recruiting agencies to find
# talent") is how an employer *hires its own staff*; it says nothing about outside delivery staffing
# and never counts, and neither does anything else here say the employer needs CSG's services.
_STAFFING_AFFIRMS = re.compile(
    r"(?:we|our team|company)\s+(?:work|works|partner|partners|engage|engages|use|uses)\s+(?:with\s+)?"
    r"(?:external |outside |third[- ]party )?(?:staffing|contract(?:or)?|contingent|managed[- ]services?) "
    r"(?:agenc|firm|partner|compan|vendor|workforce|talent|resource|staff)\w*"
    r"|(?:this|the) (?:role|position) (?:is|will be) (?:placed|filled|managed|supported) (?:through|by|via) "
    r"(?:a |our )?(?:staffing|contract|contingent) (?:agency|partner|firm|company)"
    r"|(?:augment|extend|supplement) (?:our|the) (?:team|engineering team|workforce) with "
    r"(?:external |outside |contract )\w*",
    re.I)
_STAFFING_NEGATES = re.compile(
    r"\b(?:no|not|without|do not|don't|does not|doesn't|never)\b[^.]{0,60}\b(?:agenc|recruit|staffing|vendor|third[- ]party)",
    re.I)

_RECRUITING_NOTE = ("A posting mentions outside staffing or contract partners. That is the employer's own "
                    "statement about its hiring; it is not evidence that it needs CSG-specific staffing.")
SIGNAL_NOTE = ("Hiring activity only: open roles on the employer's own board. It does not show that "
               "the company needs or uses outside staffing.")


def function_of(title: str, department: Optional[str] = None) -> str:
    """The function a role belongs to. The title is read first; the board's own
    department label only settles a title that names nothing."""
    for text in (title or "", department or ""):
        for name, pattern in _FUNCTIONS:
            if pattern.search(text):
                return name
    return "Other"


def seniority_of(title: str) -> str:
    title = title or ""
    if _EXECUTIVE.search(title):
        return "Executive"
    if _ASSOCIATE_DIRECTOR.search(title):
        return "Director / manager"
    if _SENIOR.search(title) and not _MANAGER.search(title):
        return "Senior / staff"
    if _EARLY.search(title):
        return "Early career"
    if _MANAGER.search(title):
        return "Director / manager"
    if _LEAD.search(title):
        return "Senior / staff"
    return "Not stated"


def staffing_statement(description: str) -> Optional[str]:
    """The sentence in which an employer affirmatively says it uses staffing or
    contract partners. A sentence that refuses agencies never counts."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", description or ""):
        if _STAFFING_AFFIRMS.search(sentence) and not _STAFFING_NEGATES.search(sentence):
            return sentence.strip()[:300]
    return None


def summarize(postings: Iterable[Any], now: Optional[datetime] = None) -> dict[str, Any]:
    """The company's hiring picture from its current, verified postings."""
    active: list[Any] = []
    counts = {"active": 0, "uncertain": 0, "closed": 0}
    for posting in postings or []:
        verdict = posting_validation.activity(posting, now)
        key = ("active" if verdict.status == posting_validation.ACTIVE
               else "closed" if verdict.status == posting_validation.CLOSED else "uncertain")
        counts[key] += 1
        if verdict.status == posting_validation.ACTIVE:
            active.append((posting, verdict))

    functions: dict[str, dict[str, Any]] = {}
    seniority: dict[str, int] = {}
    contract_roles = 0
    statements: list[dict[str, Any]] = []
    for posting, verdict in active:
        name = function_of(posting.title, posting.department)
        row = functions.setdefault(name, {"function": name, "open_roles": 0, "roles": []})
        row["open_roles"] += 1
        if len(row["roles"]) < 5:
            row["roles"].append({
                "title": posting.title, "location": posting.location, "url": posting.url,
                "listing_url": verdict.evidence.get("listing_url"),
                "read_at": verdict.evidence.get("observed_at"), "why_current": verdict.reason,
            })
        level = seniority_of(posting.title)
        seniority[level] = seniority.get(level, 0) + 1
        if _CONTRACT.search(posting.title or "") or _CONTRACT.search(posting.employment_type or ""):
            contract_roles += 1
        said = staffing_statement(posting.description)
        if said:
            statements.append({"title": posting.title, "url": posting.url, "sentence": said})

    ordered = sorted(functions.values(), key=lambda r: (-r["open_roles"], r["function"]))
    areas: dict[str, int] = {}
    for posting, _ in active:
        for area in posting.practice_areas or ([posting.practice_area] if posting.practice_area else []):
            if area:
                areas[str(area)] = areas.get(str(area), 0) + 1
    return {
        "postings": counts,
        "open_roles": len(active),
        "functions": ordered,
        "seniority": dict(sorted(seniority.items(), key=lambda kv: -kv[1])),
        "contract_or_temporary_roles": contract_roles,
        # Where a CSG practice area matches a role: an opportunity to look at, not a stated need.
        "potential_practice_areas": [{"area": a, "open_roles": n}
                                     for a, n in sorted(areas.items(), key=lambda kv: (-kv[1], kv[0]))],
        "external_staffing_stated": statements,
        "staffing_need": (_RECRUITING_NOTE.rstrip(".") if statements
                          else "not established: no posting says the company uses outside staffing"),
        "note": SIGNAL_NOTE,
    }
