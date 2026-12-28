"""What Outreach may say about a company: verified facts only.

Research sends ``field_support`` with a company: true for each field whose stored evidence supports it.
Everything that writes or judges wording (drafts, revisions, replies, follow-ups, the template) reads the
company through ``view``, which leaves out whatever is not supported. A prospect cached before Research
sent the flag has nothing supported until it is imported again.

``view`` is for reading only: it is never saved back.

Left out entirely, because nothing records which evidence they were written from: Research's
``pain_summary`` / ``recommended_angle`` and its score explanation. Open roles stay (Research sends only
postings verified active) except search leads no employer page confirmed.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .models import ImportedProspect

# stored company attribute -> the research field whose support it needs
_PROFILE = {"description": "description", "industry": "industry", "business_category": "business_category",
            "headquarters": "headquarters", "employee_count": "employee_range"}
# Draft sources a model wrote (a typed or template email is not one).
MODEL_SOURCES = frozenset({"pain_summary", "recommended_angle", "research_data", "web_search", "revision"})
HOLD_CODE = "unverified_facts"
EVIDENCE_MARK = "verified_only"
# Which confirmed openings qualification chose to approach: titles only, none of its wording.
ROLE_FOCUS = "role_focus"


def supported(prospect: ImportedProspect) -> frozenset[str]:
    flags = (prospect.raw_prospect or {}).get("field_support")
    return frozenset(k for k, v in flags.items() if v is True) if isinstance(flags, dict) else frozenset()


def _confirmed_posting(posting: Any) -> bool:
    return isinstance(posting, dict) and str(posting.get("source") or "").lower() != "web_search"


def view(prospect: ImportedProspect) -> ImportedProspect:
    """``prospect`` with every unsupported company claim removed. Applying it twice changes nothing."""
    ok = supported(prospect)
    raw = dict(prospect.raw_prospect or {})
    if isinstance(raw.get("company"), dict):
        raw["company"] = {k: v for k, v in raw["company"].items() if k not in _PROFILE or _PROFILE[k] in ok}
    if isinstance(raw.get("score"), dict):
        raw["score"] = {k: v for k, v in raw["score"].items() if k != "explanation"}
    raw.pop("qualification", None)
    angle = str(prospect.recommended_angle or "").lower()
    if angle:
        from .context import base_title, posting_pool
        raw[ROLE_FOCUS] = sorted({t for p in posting_pool(prospect) if _confirmed_posting(p)
                                  if " " in (t := base_title(p.get("title"))) and t in angle})
    if isinstance(raw.get("postings"), list):
        raw["postings"] = [p for p in raw["postings"] if _confirmed_posting(p)]
    return prospect.model_copy(update={
        "description": prospect.description if "description" in ok else None,
        "industry": prospect.industry if "industry" in ok else None,
        "region": prospect.region if "headquarters" in ok else None,
        "pain_summary": None,
        "recommended_angle": None,
        "open_reqs": [p for p in (prospect.open_reqs or []) if _confirmed_posting(p)],
        "raw_prospect": raw,
    })


def omitted(prospect: ImportedProspect) -> list[str]:
    """The names of the factual claims ``view`` leaves out that this cached company does hold (the analyst
    notes are not listed: a draft was never allowed to state them)."""
    seen = view(prospect)
    names = [n for n in ("description", "industry", "region") if getattr(prospect, n) and not getattr(seen, n)]
    company = (prospect.raw_prospect or {}).get("company")
    if isinstance(company, dict):
        names += [n for n in _PROFILE if company.get(n) and n not in seen.raw_prospect["company"] and n not in names]
    return names


def _shown(value: Any) -> list[str]:
    """The wordings of a stored value specific enough to recognise in an email."""
    if isinstance(value, dict):
        rng = value.get("range")
        if isinstance(rng, dict):
            return [x for n in (rng.get("min"), rng.get("max")) for x in _shown(n)]
        return _shown(value.get("value", value.get("city")))
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, int):
        return [str(value), f"{value:,}"] if value >= 50 else []
    text = " ".join(str(value).split())
    # One common word ("Software") says nothing about where a sentence got it.
    return [text] if " " in text and len(text) >= 8 else []


def mentions(prospect: Optional[ImportedProspect], text: str) -> list[str]:
    """Unsupported values that ``text`` states word for word. A paraphrase is not detected."""
    if prospect is None or not text:
        return []
    ok = supported(prospect)
    company = (prospect.raw_prospect or {}).get("company")
    company = company if isinstance(company, dict) else {}
    values: list[str] = []
    for attr, field in _PROFILE.items():
        if field in ok or attr == "description":
            continue
        stored = company.get(attr)
        if attr == "headquarters" and isinstance(stored, dict):
            inner = stored.get("value", stored)
            city = inner.get("city") if isinstance(inner, dict) else None
            values += [str(city)] if city else []
            continue
        values += _shown(stored if stored is not None else (prospect.industry if attr == "industry" else None))
    flat = " ".join(text.split()).lower()
    return sorted({v for v in values if re.search(r"(?<!\w)" + re.escape(v.lower()) + r"(?!\w)", flat)})


def predates_rule(prospect: ImportedProspect, personalized_from: Optional[str], events: list[Any]) -> bool:
    """True when a stored model-written email may rest on claims that are now left out: the company holds
    some, nothing records that the email was written from verified facts only, and it has not been
    handed back to a person for this already (their later approval then stands)."""
    if personalized_from not in MODEL_SOURCES or not omitted(prospect):
        return False
    for event in events:
        detail = event.detail or {}
        if detail.get("evidence") == EVIDENCE_MARK or detail.get("send_blocked") == HOLD_CODE:
            return False
    return True
