"""The people a staffing conversation is with: who is still missing, disputed or out of date.

A long list of vice presidents is not coverage when nobody on it runs the company, its engineering or its
recruiting. For the hybrid search (``search_provider``, off by default) this module

* reads which of those three offices a first round of searches left open, which one office was given to two
  people, and which head of the company only an old source names (``needs``), so that a few searches can go
  there and nowhere else;
* leaves out somebody a source calls the former holder of an office when another holder is confirmed
  (``leave_out_former``), and people the company's site quotes but does not employ (``set_aside``).

Nothing here accepts a person: everybody found is judged by the same rules as any other leader.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Iterable, Optional

from . import claim_matching as cm
from . import contact_relevance, recency, titles

TOP, RECRUITING, TECHNOLOGY = "top", "recruiting", "technology"
KINDS = (TOP, RECRUITING, TECHNOLOGY)
# A head of the company nobody has named since is asked about again.
OLD_DAYS = 730
_TOP = re.compile(r"\bceo\b|chief executive|(?<!vice )(?<!vice-)\bpresident\b(?! of)|\bmanaging director\b|\bowner\b", re.I)
_TECHNOLOGY = re.compile(
    r"\b(?:cto|cio)\b|chief (?:\w+ (?:and|&) )?(?:technology|technical|information|engineering)(?: (?:and|&) \w+)? officer"
    r"|\b(?:vp|svp|evp|vice president|head|director)\b[^;]*\b(?:engineering|technology|software|r&d|"
    r"research (?:and|&) development|information (?:technology|services|systems)|it)\b", re.I)


def kind_of(title: Any) -> Optional[str]:
    """Which of the three offices a title is, if any. Recruiting counts from a manager or recruiter up:
    in a small company that is who decides. "Founder" alone is none: who runs the company is still asked."""
    text = str(title or "")
    if contact_relevance.classify({"position": text}).suitable:
        return RECRUITING
    if _TECHNOLOGY.search(text) and "security officer" not in text.lower():
        return TECHNOLOGY
    if _TOP.search(text):
        return TOP
    return None


@dataclass(frozen=True)
class Need:
    kind: str                       # one of KINDS
    why: str                        # missing | disputed | old
    office: str = ""                # for a dispute: CEO, CTO ...
    people: tuple[str, ...] = ()


def named(data: Any) -> list[tuple[str, str, str]]:
    """(name, title, address) of everyone an answer names in an office."""
    data = data if isinstance(data, dict) else {}
    out = []
    for key, name, office in (("leadership", "name", "title"), ("recent_changes", "person", "role")):
        for item in data.get(key) if isinstance(data.get(key), list) else ():
            if isinstance(item, dict) and item.get(name) and item.get(office) and item.get("type") != "departure":
                out.append((str(item[name]), str(item[office]), str(item.get("source_url") or "")))
    return out


def held(company: Any) -> list[tuple[str, str, str]]:
    return [(str(c.get("name")), str(c.get("title") or ""), str(i.get("source_url") or ""))
            for i in recency.leaders(company) for c in (recency._claim_of(i),)]


def _distinct(people: Iterable[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for person in people:
        if not any(titles.same_person(person[0], person[1], *other[:2]) for other in out):
            out.append(person)
    return out


def disputes(people: list[tuple[str, str, str]]) -> dict[str, list[tuple[str, str, str]]]:
    """Offices only one person holds, given to more than one."""
    offices: dict[str, list[tuple[str, str, str]]] = {}
    for person in people:
        for office in recency.offices_of(person[1]):
            offices.setdefault(office, []).append(person)
    return {o: who for o, given in offices.items() if len(who := _distinct(given)) > 1}


_DISPUTED = {"CEO": TOP, "CTO": TECHNOLOGY, "CHRO": RECRUITING}


def needs(people: list[tuple[str, str, str]], dated: Callable[[str], Optional[date]] = lambda _url: None,
          today: Optional[date] = None) -> list[Need]:
    """What to look for next, most important first."""
    out = [Need(_DISPUTED[office], "disputed", office, tuple(p[0] for p in who)[:3])
           for office, who in disputes(people).items() if office in _DISPUTED]
    by_kind = {kind: [p for p in people if kind_of(p[1]) == kind] for kind in KINDS}
    for kind in KINDS:
        if any(n.kind == kind for n in out):
            continue
        if not by_kind[kind]:
            out.append(Need(kind, "missing"))
        elif kind == TOP:
            when = [dated(p[2]) for p in by_kind[kind]]
            if all(when) and (recency.today_date(today) - max(d for d in when if d)).days > OLD_DAYS:
                out.append(Need(kind, "old", "CEO", tuple(p[0] for p in _distinct(by_kind[kind]))[:3]))
    return out


# --- what to search for -------------------------------------------------------------------

_PROFILES = "(site:linkedin.com/in OR site:theorg.com)"
_WORDS = {TOP: "CEO OR president OR founder",
          RECRUITING: '"talent acquisition" OR recruiting OR recruiter OR "human resources" OR "chief people officer"',
          TECHNOLOGY: 'CTO OR CIO OR "vice president of engineering" OR "head of engineering" OR "director of engineering"'}


def searches(needed: Iterable[Need], quoted: str, who: str, year: int) -> list[str]:
    """One search for each need, a second one where two people are named for an office."""
    first, second = [], []
    for need in needed:
        if need.why == "missing":
            place = "" if need.kind == TOP else f"{_PROFILES} "
            first.append(f"{place}{quoted if place else who} {_WORDS[need.kind]}")
            continue
        listed = " OR ".join(f'"{name}"' for name in need.people)
        first.append(f"{quoted} {need.office} {listed}")
        second.append(f'{who} new {need.office} appointed OR succeeds OR "steps down" {year}')
    return [*first, *second]


def questions(needed: Iterable[Need], who: str) -> str:
    """What the reading request is told to look for first."""
    asked = {TOP: f"who runs {who} now",
             RECRUITING: f"who leads recruiting, talent or human resources at {who}: the most senior person named, and"
                         " also a manager, partner or recruiter who does the hiring",
             TECHNOLOGY: f"who leads engineering, technology or IT at {who}, down to a director"}
    lines = []
    for need in needed:
        if need.why == "missing":
            lines.append(f"- {asked[need.kind]}.")
        elif need.why == "old":
            lines.append(f"- whether {need.people[0]} still runs {who}: only an old source says so.")
        else:
            lines.append(f"- who is {need.office} of {who} now: {' and '.join(need.people)} are both named. Give only the"
                         " one who holds it, and a \"departure\" for another only if a result says they left or retired.")
    return "Look first for:\n" + "\n".join(lines) + "\n" if lines else ""


# --- who no longer holds an office --------------------------------------------------------

_FORMER_BEFORE = re.compile(r"\b(?:former|ex|retired|outgoing|previous|then)\b[-\s][^.;,]{0,45}$", re.I)
_FORMER_AFTER = re.compile(
    r"^[\s,\-\u2013\u2014|(]*(?:the |our |its )?(?:former|ex-|retired|outgoing|previously)\b"
    r"|^[^.;]{0,70}?(?:\b(?:has |have |who )?(?:stepped down|retired|resigned|departed|left the company)\b"
    r"|\bwas succeeded by\b|[-\u2013\u2014|(]\s*retired\b)", re.I)
_ABOUT_ANOTHER = re.compile(r"\b(?:after|since|when|following|replac\w+|succeed\w+|succeeds|joins?|took over|takes over)\b", re.I)


_NOT_AN_EMPLOYER = re.compile(
    r"\b(?:[CS]\w?[A-Z]?O|[ES]?VP|HR|IT|Co-?Founder|Founder|Chief|Executive|Officer|President|Vice|Chair\w*|Director|Head|"
    r"Manager|Managing|Partner|Owner|Technology|Technical|Financial|Operating|Marketing|Revenue|Product|People|Talent|"
    r"Engineering|Sales|Information|Of|The|And|In|On|Dr|Mr|Ms|Mrs|Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|"
    r"Sep\w*|Oct\w*|Nov\w*|Dec\w*)\b")


def _another_employer(text: str, subject: cm.Subject) -> bool:
    """ "Former Contoso CEO" and "former partner at Acme Capital" say nothing about this company."""
    return not subject.named_in(text) and bool(re.search(r"\b[A-Z][\w&]+", _NOT_AN_EMPLOYER.sub(" ", text)))


def said_to_have_left(name: str, pages: Iterable[tuple[cm.Document, cm.Subject]]) -> bool:
    """A sentence about this company calls this person, and nobody else in it, the former holder."""
    for page, subject in pages:
        for window, paired in cm._windows(page):
            hit = cm._phrase(name, window)
            if not hit or not subject.about(page, window):
                continue
            before, after = cm._around(window, hit, subject)
            if not paired and _FORMER_BEFORE.search(before) and not _another_employer(
                    re.sub(r"\b(?:Former|Ex|Retired|Outgoing|Previous|Then)\b", " ", before), subject):
                return True
            gone = _FORMER_AFTER.search(after)
            if gone and not _ABOUT_ANOTHER.search(gone[0]) and not _another_employer(
                    re.split(r"[,.;|()]", window[hit.end() + gone.end():])[0], subject):
                return True
    return False


def leave_out_former(company: Any, data: dict[str, Any], pages: list[tuple[cm.Document, cm.Subject]]) -> int:
    """Drop from an answer whoever a result calls the former holder of an office, when a result confirms
    somebody else in it. With no such evidence both stay and the conflict is recorded as before."""
    gone: list[str] = []
    for who in disputes([*named(data), *held(company)]).values():
        left = [p for p in who if said_to_have_left(p[0], pages)]
        now = [p for p in who if p not in left and any(
            cm.match_person(page, about, p[0], p[1]).result == cm.CONFIRMED for page, about in pages)]
        if left and now:
            gone += [p[0] for p in left]
    if not gone:
        return 0
    for key, name in (("leadership", "name"), ("recent_changes", "person")):
        if isinstance(data.get(key), list):
            data[key] = [i for i in data[key] if not (
                isinstance(i, dict) and i.get(name) in gone and i.get("type") != "departure")]
    return len(gone)


# --- people the company's site quotes but does not employ ----------------------------------

_OF_ANOTHER = re.compile(
    # Not "president": a company has presidents of its own parts, and "Vice President of Talent" is one title.
    r"\b(?:founder|(?<!product )owner|ceo|chief executive officer|managing (?:director|partner)|(?<!business )partner)\s+"
    r"(?:of|at|@)\s+(?:the\s+)?((?-i:[A-Z])[\w&'.\-]*(?:\s+(?-i:[A-Z])[\w&'.\-]*)*)", re.I)
_PLACE_OR_TEAM = re.compile(
    r"\b(?:sales|marketing|engineering|technology|product|operations|finance|business|commercial|strategy|growth|"
    r"services|solutions|global|international|division|group|retail|enterprise|talent|people|customer|data|" + titles.REGION + r")\b", re.I)
_TEAM_PAGE_PEOPLE = 5


def works_elsewhere(title: Any, company: Any) -> bool:
    """ "Founder of Powerful Accounting" is a customer the site quotes, not a leader of this company."""
    match = _OF_ANOTHER.search(str(title or ""))
    if not match or _PLACE_OR_TEAM.search(match[1]):
        return False
    place = recency._squash(match[1])
    identity = (company.research_outcomes or {}).get("_identity") or {}
    known = [*recency.company_names(company), *(str(a).split(".")[0] for a in identity.get("aliases") or [])]
    owner = recency.ownership(company)
    known += [owner["parent"]] if owner else []
    return not any(recency._squash(n) in place or place in recency._squash(n) for n in known if n)


def _address(url: Any) -> tuple[str, str]:
    """(host, path) of an address."""
    from .urls import safe_urlparse

    parts = safe_urlparse(str(url or ""))
    return (parts.hostname or "").lower(), parts.path.strip("/")


def set_aside(company: Any) -> list[str]:
    """Move to the field's history people only the company's site names, who are not its leaders: their title is at
    another organisation, or the home page alone names them while another page of the site lists the team."""
    own = str(company.domain or "").lower()
    on_site = [(item, path) for item in recency.leaders(company) for host, path in (_address(item.get("source_url")),)
               if own and (host == own or host.endswith("." + own))]
    listed = any(path and sum(other == path for _i, other in on_site) >= _TEAM_PAGE_PEOPLE for _item, path in on_site)
    gone: list[str] = []
    for item, path in on_site:
        if path and sum(other == path for _i, other in on_site) >= _TEAM_PAGE_PEOPLE:
            continue        # the company's own team page: its people stay, whatever part of it they run
        claim = recency._claim_of(item)
        if works_elsewhere(claim.get("title"), company):
            reason = "the title names another organisation"
        elif (listed and not path and item.get("verification_method") == recency._SITE
              and not recency.offices_of(claim.get("title"))):
            reason = "quoted on the home page; the company's team page does not list them"
        else:
            continue
        recency._retire(company, item, reason)
        gone.append(str(claim.get("name")))
    return gone
