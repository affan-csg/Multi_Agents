"""What research already found about a company's open roles, made usable by job discovery.

Research asks the model for the company's open roles and for the address of the page
where it takes applications. That answer used to stop at the research record: job
discovery never read it, so a company whose job board the detector did not know
(or whose own site refused to be read) was scored as having no job data while
research held fifteen of its openings.

Nothing here makes a role verified. A claim is *evidence to check*:

* its source address is a lead for ATS detection (a Workday or UKG board named
  there is verified by its own API like any other board);
* a title is confirmed only when a page of the employer's own, read now, shows it;
* a title nothing confirmed is kept as an unverified posting with its provenance,
  which is stored and shown but never counted by scoring.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from .models import Company

ACCEPTED = {"accepted_and_mapped", "carried_forward"}
DISCOVERED_VIA = "research_stage"
# Research fields whose sources may name the page where the company takes applications.
_LEAD_FIELDS = ("open_roles", "hiring_trends", "careers_page", "careers_url")
MAX_CLAIMS = 60


@dataclass(frozen=True)
class Claim:
    title: str
    source_url: Optional[str] = None
    confidence: Optional[str] = None
    verification: Optional[str] = None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[\n;]+", value) if p.strip()]
    if isinstance(value, dict):
        value = value.get("roles") or value.get("titles") or value.get("value") or []
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item.strip())
        elif isinstance(item, dict):
            title = item.get("title") or item.get("role") or item.get("name")
            if isinstance(title, str):
                out.append(title.strip())
    return [t for t in out if t]


def claims(company: Company) -> list[Claim]:
    """The open roles accepted research reported, with where and how it found them."""
    outcome = (company.research_outcomes or {}).get("open_roles")
    if not isinstance(outcome, dict) or outcome.get("status") not in ACCEPTED:
        return []
    source = outcome.get("source_url") or outcome.get("open_roles_source_url")
    seen: set[str] = set()
    found: list[Claim] = []
    for title in _strings(outcome.get("value")):
        key = title_key(title)
        if key and key not in seen:
            seen.add(key)
            found.append(Claim(title, source if isinstance(source, str) else None,
                               outcome.get("confidence"), outcome.get("verification")))
    return found[:MAX_CLAIMS]


def lead_urls(company: Company) -> list[str]:
    """Addresses research cited for hiring: where a job board may be named."""
    outcomes = company.research_outcomes or {}
    urls: list[str] = [company.careers_url or ""]
    for field in _LEAD_FIELDS:
        outcome = outcomes.get(field)
        if isinstance(outcome, dict):
            urls += [outcome.get("source_url"), outcome.get("open_roles_source_url")]
    for item in company.research_evidence or []:
        if isinstance(item, dict) and item.get("field") in _LEAD_FIELDS:
            urls.append(item.get("source_url"))
    return [u for u in dict.fromkeys(str(u) for u in urls if isinstance(u, str) and u.startswith("http"))]


# --------------------------------------------------------------------------
# titles
# --------------------------------------------------------------------------

_LOCATION_TAIL = re.compile(r"\s+[-–—|@]\s+.*$|\s*\([^)]*\)\s*$")
# A trailing seniority level: "Software Engineer II", "Analyst 3".
_LEVEL = re.compile(r"\s(I{1,3}|IV|V|VI|[1-9])$", re.I)


def title_key(title: str) -> str:
    """A title as one comparable string: case, punctuation and spacing ignored."""
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower().replace("&", "and"))


def _tail(title: str) -> str:
    """The location or team a title adds after its name ("Sales Manager - NY" -> "ny")."""
    match = _LOCATION_TAIL.search(title or "")
    return title_key(match.group(0)) if match else ""


_WORD = re.compile(r"[a-z0-9]+")


def _only_spelling_differs(a: str, b: str) -> bool:
    """Titles that read alike differ only by a misspelling, never by a whole word.

    A long title can score 0.95 with one word changed ("Account Executive, East" and "..., West"),
    and those are two jobs. The same number of words is required, and a word that differs must be a
    close spelling of the other ("Sofware" for "Software"), not another word."""
    wa, wb = _WORD.findall(a.lower()), _WORD.findall(b.lower())
    if len(wa) != len(wb):
        return False
    return all(x == y or (min(len(x), len(y)) >= 5 and difflib.SequenceMatcher(None, x, y).ratio() >= 0.85)
               for x, y in zip(wa, wb))


def same_title(a: str, b: str) -> bool:
    """The same job named twice, allowing for a location or team added to ONE of them.

    ``Backend Engineer`` and ``Backend Engineer - Remote`` are one job; ``Sales Manager - NY``
    and ``Sales Manager - LA`` are two."""
    ka, kb = title_key(a), title_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ba, bb = title_key(_LOCATION_TAIL.sub("", a)), title_key(_LOCATION_TAIL.sub("", b))
    if ba and ba == bb:
        ta, tb = _tail(a), _tail(b)
        return not ta or not tb or ta == tb
    # "Engineer II" and "Engineer III" are different jobs however alike they read.
    la, lb = _LEVEL.search(a.strip()), _LEVEL.search(b.strip())
    if (la.group(1).upper() if la else None) != (lb.group(1).upper() if lb else None):
        return False
    if difflib.SequenceMatcher(None, ka, kb).ratio() < 0.95:
        return False
    return _only_spelling_differs(a, b)


def find_title(title: str, shown: Iterable[str]) -> Optional[str]:
    """The page's own spelling of this title, if the page shows it."""
    for candidate in shown:
        if same_title(title, candidate):
            return candidate
    return None


def external_id(domain: str, title: str) -> str:
    digest = hashlib.sha256(f"{domain}|{title_key(title)}".encode("utf-8")).hexdigest()[:16]
    return f"research:{digest}"
