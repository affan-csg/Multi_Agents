"""What changed recently, and what is current.

Research collects facts of different ages: a funding round from 2018 next to an
acquisition from 2024, or two people each named as chief financial officer.
This module

* checks the dated changes the gap question returns (appointments, departures,
  acquisitions, investments, layoffs, renames) and records them with how far
  each one is verified;
* works out, from what is already stored, who owns the company now, what the
  newest funding event is, and which of two holders of one office is current.

It changes no value that scoring reads. Ownership and newest funding are kept
beside the stored fields; a replaced officer moves to the field's history, with
the evidence intact. Nothing is inferred: every entry points at its source.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Optional

from . import claim_quality, titles

CHANGES_KEY = "_recent_changes"
OWNERSHIP_KEY = "_ownership"
FUNDING_KEY = "_latest_funding"
RECENT_DAYS = 365

TYPES = ("executive", "departure", "acquisition", "investment", "funding", "rename", "layoffs", "hiring")
_ACCEPTED = {"accepted_and_mapped", "carried_forward"}
_MAX_CHANGES = 20
_MAX_TEXT = 300
_SITE = "official_site_fetch"
_GROUNDED = "gemini_grounded_search"
_MODEL = "model_reported"
_PAGE = "page_verified"

_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_ISO = re.compile(r"\b((?:19|20)\d\d)-(\d{1,2})(?:-(\d{1,2}))?\b")
_WRITTEN = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:\d{1,2}(?:st|nd|rd|th)?,?\s+)?((?:19|20)\d\d)\b",
    re.I)
_YEAR = re.compile(r"(?<![\d$€£.,])\b((?:19|20)\d\d)\b(?![\d,]*\s*(?:employees|customers|people))")


def today_date(today: Optional[date] = None) -> date:
    return today or datetime.now(timezone.utc).date()


def date_in(text: Any, today: Optional[date] = None) -> Optional[date]:
    """The latest date a piece of text states; a bare year counts as 1 January."""
    value = str(text or "")
    now = today_date(today)
    found: list[date] = []

    def add(year: int, month: int = 1, day: int = 1) -> None:
        try:
            when = date(year, month, day)
        except ValueError:
            return
        if when <= now:
            found.append(when)

    for match in _ISO.finditer(value):
        add(int(match.group(1)), int(match.group(2)), int(match.group(3) or 1))
    for match in _WRITTEN.finditer(value):
        add(int(match.group(2)), _MONTHS[match.group(1).lower()[:3]])
    if not found:
        for match in _YEAR.finditer(value):
            add(int(match.group(1)))
    return max(found) if found else None


def is_recent(when: Optional[date], today: Optional[date] = None) -> bool:
    return when is not None and (today_date(today) - when).days <= RECENT_DAYS


def _squash(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def changes(company: Any) -> list[dict[str, Any]]:
    """The recorded changes. Every research_outcomes entry is an object, so the
    list is kept under ``items``."""
    held = (company.research_outcomes or {}).get(CHANGES_KEY)
    return list(held.get("items") or []) if isinstance(held, dict) else []


def company_names(company: Any) -> list[str]:
    """What the company is called: its name, domain, and any proven new brand."""
    identity = (company.research_outcomes or {}).get("_identity") or {}
    rebrand = identity.get("rebrand") or {}
    names = [company.name, rebrand.get("new_name"), str(company.domain or "").split(".")[0]]
    trading = (company.research_outcomes or {}).get("trading_name")
    if isinstance(trading, dict) and trading.get("status") in _ACCEPTED:
        names.append(trading.get("value"))
    seen: dict[str, str] = {}
    for name in names:
        if isinstance(name, str) and len(_squash(name)) >= 3:
            seen.setdefault(_squash(name), name.strip())
    return list(seen.values())


def _names_company(text: str, company: Any) -> bool:
    squashed = _squash(text)
    return any(_squash(name) in squashed for name in company_names(company))


# --- offices only one person holds --------------------------------------------------------

_OFFICES = (
    ("CEO", r"\bceo\b|chief executive officer"),
    ("CFO", r"\bcfo\b|chief financial officer"),
    ("COO", r"\bcoo\b|chief operating officer"),
    ("CTO", r"\bcto\b|chief technology officer|chief (?:product (?:and|&) technology|technology (?:and|&) product) officer"),
    ("CISO", r"\bciso\b|chief information security officer"),
    ("CMO", r"\bcmo\b|chief marketing officer"),
    ("CRO", r"\bcro\b|chief revenue officer"),
    ("CHRO", r"\bchro\b|chief (?:people|human resources) officer"),
)
# Titles that name the office without holding it, or share it.
_NOT_THE_OFFICE = re.compile(
    r"\b(?:former|ex|deputy|associate|assistant|field|regional|co|interim|to the|office of|emeritus|advisor"
    r"|" + titles.REGION + r"|federal|public sector)\b|co-(?!founder)|, (?!and\b|co)\w+ (?:division|region)",
    re.I)


def offices_of(title: Any) -> list[str]:
    text = str(title or "")
    # "Co-Founder and CEO" holds the office; "Co-CEO" shares it.
    cleaned = re.sub(r"\bco[- ]?founder\b", "founder", text, flags=re.I)
    if _NOT_THE_OFFICE.search(cleaned):
        return []
    return [office for office, pattern in _OFFICES if re.search(pattern, cleaned, re.I)]


def _claim_of(item: dict[str, Any]) -> dict[str, Any]:
    claim = item.get("claim") or {}
    if isinstance(claim.get("leadership"), dict):
        claim = claim["leadership"]
    return claim if isinstance(claim, dict) else {}


def leaders(company: Any) -> list[dict[str, Any]]:
    return [item for item in company.research_evidence or []
            if isinstance(item, dict) and item.get("field") == "leadership" and _claim_of(item).get("name")]


def _retire(company: Any, item: dict[str, Any], reason: str) -> None:
    outcome = company.research_outcomes.get("leadership")
    if not isinstance(outcome, dict):
        outcome = {"status": "accepted_and_mapped", "criterion": "company_leadership"}
    outcome["superseded_people"] = [*(outcome.get("superseded_people") or []), {**item, "superseded_reason": reason}]
    if outcome.get("evidence_keys"):
        outcome["evidence_keys"] = [k for k in outcome["evidence_keys"] if k != item.get("evidence_key")]
    company.research_outcomes["leadership"] = outcome
    company.research_evidence.remove(item)


_STARTING = re.compile(
    r"\b(?:effective|starting|starts|start date|will (?:join|take|assume|become|begin|start|succeed|serve)"
    r"|joining|beginning|takes? (?:up|over)|from)\b", re.I)
_MONTH_NAME = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY_FIRST = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MONTH_NAME},?\s+(20\d\d)\b", re.I)
_MONTH_FIRST = re.compile(rf"\b{_MONTH_NAME}\s+(?:(\d{{1,2}})(?:st|nd|rd|th)?,?\s+)?(20\d\d)\b", re.I)
_MAX_DAYS_AHEAD = 550


def start_ahead(text: Any, today: Optional[date] = None) -> Optional[date]:
    """The date a sentence says someone starts, when that date has not arrived."""
    now = today_date(today)
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", str(text or "")):
        if not _STARTING.search(sentence):
            continue
        found: list[tuple[int, int, int]] = [
            (int(m.group(3)), _MONTHS[m.group(2).lower()[:3]], int(m.group(1))) for m in _DAY_FIRST.finditer(sentence)]
        found += [(int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2) or 1))
                  for m in _MONTH_FIRST.finditer(sentence)]
        found += [(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)) for m in _ISO.finditer(sentence)]
        for year, month, day in found:
            try:
                when = date(year, month, day)
            except ValueError:
                continue
            if 0 < (when - now).days <= _MAX_DAYS_AHEAD:
                return when
    return None


def mark_incoming(company: Any, today: Optional[date] = None) -> list[str]:
    """Note on each leader a start date that is still ahead. Recomputed each time."""
    statements: dict[str, list[str]] = {}
    for change in changes(company):
        if change.get("type") == "executive" and change.get("person"):
            statements.setdefault(titles.person_key(change["person"]), []).append(
                f"{change.get('statement', '')}")
    waiting = (company.research_outcomes.get("leadership") or {}).get("unconfirmed_people") or []
    for item in waiting:
        statements.setdefault(titles.person_key(_claim_of(item).get("name")), []).append(str(item.get("excerpt")))
    held = leaders(company)
    for item in held:
        statements.setdefault(titles.person_key(_claim_of(item).get("name")), []).append(str(item.get("excerpt")))
    incoming: list[str] = []
    for item in held:
        texts = statements.get(titles.person_key(_claim_of(item).get("name"))) or []
        ahead = [d for d in (start_ahead(t, today) for t in texts) if d]
        if ahead:
            item["starts"] = min(ahead).isoformat()
            incoming.append(str(_claim_of(item).get("name")))
        else:
            item.pop("starts", None)
    return incoming


def has_started(item: dict[str, Any], today: Optional[date] = None) -> bool:
    starts = item.get("starts")
    try:
        return not starts or date.fromisoformat(str(starts)) <= today_date(today)
    except ValueError:
        return True


def _identities(items: list[dict[str, Any]]) -> dict[int, str]:
    """A key for the person each item names, shared by every spelling of one person."""
    people: list[tuple[str, dict[str, Any]]] = []
    found: dict[int, str] = {}
    for item in items:
        claim = _claim_of(item)
        key = next((k for k, other in people if titles.same_person(
            claim.get("name"), claim.get("title"), other.get("name"), other.get("title"))), None)
        if key is None:
            key = titles.person_key(claim.get("name"))
            people.append((key, claim))
        found[id(item)] = key
    return found


def resolve_offices(company: Any) -> list[dict[str, Any]]:
    """Where two people are named for one office, keep the current one if a
    source settles it; otherwise keep both and record the conflict."""
    from . import recovery

    holders: dict[str, list[dict[str, Any]]] = {}
    # Someone who has not started yet holds no office and displaces nobody.
    for item in (i for i in leaders(company) if has_started(i)):
        for office in offices_of(_claim_of(item).get("title")):
            holders.setdefault(office, []).append(item)
    conflicts: list[dict[str, Any]] = []
    for office, items in holders.items():
        # "Saji" and "Sajith" both named as chief executive are one holder, not two.
        who = _identities(items)
        if len(set(who.values())) < 2:
            continue
        on_site = {who[id(i)] for i in items if i.get("verification_method") == _SITE}
        appointed = {
            who[id(i)]: when for i in items
            if i.get("verification_method") in (_GROUNDED, _PAGE) and (when := date_in(i.get("appointed")))
        }
        current, reason = None, ""
        if len(on_site) == 1:
            current, reason = next(iter(on_site)), f"the company's own page names another {office}"
        elif not on_site and appointed:
            newest = max(appointed.values())
            latest = [name for name, when in appointed.items() if when == newest]
            if len(latest) == 1 and is_recent(newest):
                current, reason = latest[0], f"a newer {office} appointment is dated {newest.isoformat()}"
            elif len(latest) == 1 and recovery.keep_every_leader() and all(
                    (seen := date_in(i.get("source_published"))) and seen < newest
                    for i in items if who[id(i)] != latest[0]):
                # An older appointment still settles it when nothing published since names anybody else.
                current, reason = latest[0], f"every source for another {office} is older than {newest.isoformat()}"
        if current is None:
            conflicts.append({"office": office, "people": sorted({_claim_of(i).get("name") for i in items})})
            continue
        for item in items:
            if (who[id(item)] != current and item.get("verification_method") != _SITE
                    and item in company.research_evidence):
                _retire(company, item, reason)
    outcome = company.research_outcomes.get("leadership")
    if isinstance(outcome, dict):
        if conflicts:
            outcome["office_conflicts"] = conflicts
        else:
            outcome.pop("office_conflicts", None)
    return conflicts


# --- checking what the gap question returned ----------------------------------------------

def _segments_by_url(supports: Optional[dict], redirects: Optional[dict], normalize) -> dict[str, list[str]]:
    by_url: dict[str, list[str]] = {}
    for url, segments in (supports or {}).items():
        for key in {url, (redirects or {}).get(url, url)}:
            by_url.setdefault(normalize(key) or key, []).extend(segments)
    return by_url


def _key_facts(change: dict[str, Any]) -> list[str]:
    """What a source sentence must contain to be saying this change."""
    kind = change["type"]
    if kind in ("executive", "departure"):
        return [change.get("person", "")]
    if kind == "acquisition":
        return [change.get("acquirer", "")]
    if kind in ("investment", "funding"):
        figure = re.search(r"\d+(?:[.,]\d+)?", change.get("amount", ""))
        return [figure.group(0) if figure else change.get("investor", "")]
    if kind == "rename":
        return [change.get("new_name", "")]
    return []


def _grounded(change: dict[str, Any], segments: list[str], company: Any) -> bool:
    wanted = [titles.canonical(titles.without_nicknames(w)) for w in _key_facts(change) if w]
    for segment in segments:
        flat = titles.canonical(titles.without_nicknames(segment))
        if wanted:
            if all(w in flat for w in wanted):
                if change["type"] in ("executive", "departure"):
                    # The sentence must give the office too, not only the name.
                    offices = offices_of(change.get("role"))
                    role = change.get("role")
                    stated = bool(role) and all(part in flat for part in titles.parts(role))
                    if not stated and not set(offices) & set(_offices_mentioned(flat)):
                        continue
                return True
        elif _names_company(segment, company) and re.search(r"lay[- ]?off|hir|job cuts|workforce|headcount", flat):
            return True
    return False


def _offices_mentioned(text: str) -> list[str]:
    return [office for office, pattern in _OFFICES if re.search(pattern, text, re.I)]


def apply_changes(
    company: Any, raw: Any, *, supports: Optional[dict] = None, redirects: Optional[dict] = None,
    today: Optional[date] = None,
) -> list[dict[str, Any]]:
    """Check each reported change and record the usable ones; return them.

    A change needs a type, a sentence that names the company, a real source URL
    and, except for "who holds the office now", a date. It is ``grounded`` only
    when the provider's own segment for that URL states it; otherwise it is
    ``model_reported``, exactly as for any other field.
    """
    from . import recovery
    from .discovery import research

    if not isinstance(raw, list):
        return []
    normalize = research._normalize_grounding_url
    by_url = _segments_by_url(supports, redirects, normalize)
    checked_at = datetime.now(timezone.utc).isoformat()
    accepted: list[dict[str, Any]] = []
    for item in raw[:_MAX_CHANGES]:
        if not isinstance(item, dict) or item.get("type") not in TYPES:
            continue
        change = {k: " ".join(str(v).split()) for k, v in item.items()
                  if k in ("type", "statement", "date", "person", "role", "acquirer", "investor", "amount",
                           "new_name", "source_url") and v not in (None, "", [], {})}
        # Text is bounded; a link is never cut -- a shortened link opens nothing,
        # and Google's are routinely several hundred characters long.
        change = {k: v if k == "source_url" else v[:_MAX_TEXT] for k, v in change.items()}
        statement = change.get("statement", "")
        url = (redirects or {}).get(change.get("source_url", ""), change.get("source_url", ""))
        if (not statement or research._text_is_malformed(statement) or not str(url).startswith(("http://", "https://"))
                or research._is_grounding_redirect(url) or not _names_company(statement, company)):
            continue
        when = date_in(change.get("date"), today)
        if when is None and change["type"] != "executive":
            continue
        if change["type"] in ("executive", "departure") and not (change.get("person") and change.get("role")):
            continue
        change["source_url"] = url
        change["verification"] = _GROUNDED if _grounded(change, by_url.get(normalize(url) or url, []), company) else _MODEL
        change["checked_at"] = checked_at
        change["recent"] = is_recent(when, today)
        accepted.append(change)
    if not accepted:
        return []

    held = changes(company)
    known = {(c.get("type"), _squash(c.get("statement"))) for c in held}
    company.research_outcomes[CHANGES_KEY] = {"items": [
        *held, *(c for c in accepted if (c["type"], _squash(c["statement"])) not in known)]}

    had_leaders = bool(leaders(company))
    for change in accepted:
        if change["type"] == "executive":
            _record_officer(company, change, had_leaders=had_leaders, enabled=recovery.MODEL_REPORTED_ENABLED)
        elif change["type"] == "departure" and change["verification"] == _GROUNDED:
            for item in leaders(company):
                claim = _claim_of(item)
                if (item.get("verification_method") != _SITE and (
                        _squash(claim.get("name")) == _squash(change["person"]) or recovery.keep_every_leader()
                        and titles.same_person(claim.get("name"), claim.get("title"), change["person"], change["role"]))):
                    _retire(company, item, f"reported to have left ({change.get('date')})")
    return accepted


def _record_officer(company: Any, change: dict[str, Any], *, had_leaders: bool, enabled: bool) -> None:
    from .discovery import research

    person = research._normalize_leadership_person({"name": change["person"], "title": change["role"]})
    if person is None:
        return
    name = titles.person_key(person["name"])
    existing = next((i for i in leaders(company) if titles.same_person(
        _claim_of(i).get("name"), _claim_of(i).get("title"), person["name"], person["title"])), None)
    grounded = change["verification"] == _GROUNDED
    if existing is not None:
        if grounded and change.get("date") and not existing.get("appointed"):
            existing["appointed"] = change["date"]
        return
    claim = {"name": person["name"], "title": person["title"]}
    evidence = {
        "evidence_key": research._evidence_key(
            "leadership", "company_leadership", claim, change["source_url"], change["statement"]),
        "field": "leadership", "criterion": "company_leadership", "claim": claim,
        "source_url": change["source_url"], "excerpt": change["statement"],
        "evidence_type": "direct", "confidence": "medium" if grounded else "low",
        "source_tier": research._source_quality_tier(
            change["source_url"], company.domain, set(research.stored_aliases(company))),
        "verification_method": change["verification"], "retrieved_at": change["checked_at"],
        **({"appointed": change["date"]} if change.get("date") else {}),
        **({} if grounded else {"model_reported": True}),
    }
    outcome = company.research_outcomes.get("leadership")
    outcome = dict(outcome) if isinstance(outcome, dict) else {}
    # The model's word alone does not add a name beside leaders already found:
    # it waits for the company's own page, like any other such name.
    if not grounded and (had_leaders or not enabled):
        waiting = outcome.get("unconfirmed_people") or []
        if all(titles.person_key(_claim_of(i).get("name")) != name for i in waiting):
            outcome["unconfirmed_people"] = [*waiting, evidence]
            company.research_outcomes["leadership"] = outcome
        return
    company.research_evidence.append(evidence)
    if outcome.get("status") not in _ACCEPTED:
        outcome.update({"status": "accepted_and_mapped", "criterion": "company_leadership",
                        "checked_at": change["checked_at"], "verification": change["verification"]})
        outcome.pop("reason", None)
        outcome.pop("reason_code", None)
    outcome["evidence_keys"] = [*(outcome.get("evidence_keys") or []), evidence["evidence_key"]]
    company.research_outcomes["leadership"] = outcome


# --- what is current ----------------------------------------------------------------------

def _accepted_value(company: Any, field: str) -> tuple[Any, str]:
    """An accepted field's value and the URL it came from."""
    outcome = (company.research_outcomes or {}).get(field)
    outcome = outcome if isinstance(outcome, dict) else {}
    stored = getattr(company, field, None)
    value = getattr(stored, "value", None) or (outcome.get("value") if outcome.get("status") in _ACCEPTED else None)
    url = getattr(stored, "url", None) or outcome.get("source_url") or ""
    if not url:
        url = next((str(i.get("source_url") or "") for i in company.research_evidence or []
                    if isinstance(i, dict) and i.get("field") == field), "")
    return value, str(url or "")


def ownership(company: Any, today: Optional[date] = None) -> Optional[dict[str, Any]]:
    """Who owns the company, when a source says someone does."""
    own = {_squash(n) for n in company_names(company)}
    deals = [c for c in changes(company)
             if c.get("type") == "acquisition" and c.get("acquirer") and _squash(c["acquirer"]) not in own]
    deal = max(deals, key=lambda c: date_in(c.get("date"), today) or date.min, default=None)
    parent, url = _accepted_value(company, "parent_company")
    found: dict[str, Any] = {}
    # A dated deal is newer information than an undated parent field.
    if deal and (deal["verification"] == _GROUNDED or not parent):
        found = {"parent": deal["acquirer"], "as_of": deal.get("date"), "source_url": deal["source_url"],
                 "verification": deal["verification"], "basis": "dated acquisition"}
    elif isinstance(parent, str) and parent.strip() and _squash(parent) not in own:
        found = {"parent": parent.strip(), "as_of": None, "source_url": url, "basis": "parent company field"}
    if not found:
        return None
    kind, _ = _accepted_value(company, "company_type")
    if isinstance(kind, str) and re.search(r"private|startup|public|independent", kind, re.I):
        found["stored_company_type"] = kind
    return found


_BOUGHT_BY = re.compile(r"\b(?:acquired|bought|purchased|taken private)\s+by\s+(?:the\s+)?(?P<buyer>[^,.;]{2,60})", re.I)
_WAS_BOUGHT = re.compile(
    r"\b(?:to be acquired|(?:was|been|being|is|are|were|got|be) (?:acquired|bought|purchased)|acquisition by"
    r"|acquired in a|now (?:\w+ )?owned by)\b", re.I)
# The company doing the buying: its name, then only the words that can stand
# between a subject and its own verb. "Acme announced that Globex acquired ..."
# is Globex buying, not Acme.
_BETWEEN = (r"(?:,?\s*(?:Inc|LLC|Ltd|Corp)\.?)?(?:\s*,[^,.;]{0,120},)?\s+"
            r"(?:(?:has|have|had|also|today|recently|just|officially|formally|now|then|is|will|plans|intends"
            r"|agreed|agrees|announced|announces|said|confirmed|completed|completes|that|it|signed|reached|entered"
            r"|into|a|an|the|its|definitive|agreement|on|(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day)\s+){0,7}")
_BUYS = r"(?:acquired|acquires|bought|buys|purchased|to acquire|to buy|(?:acquisition|purchase) of)\b"


def deal_side(text: Any, company: Any, acquirer: Any = None) -> Optional[str]:
    """Which side of a deal the company is on.

    ``"purchase"``: the company bought another. ``"acquired"``: the company was
    bought. ``None``: the statement says neither.
    """
    names = company_names(company)
    own = {_squash(n) for n in names}
    if acquirer:
        return "purchase" if _squash(acquirer) in own else "acquired"
    sentence = " ".join(str(text or "").split())
    if found := _BOUGHT_BY.search(sentence):
        buyer = _squash(found.group("buyer"))
        return "purchase" if any(buyer.startswith(o) for o in own) else "acquired"
    named = "|".join(re.escape(n) for n in names)
    if named and re.search(
            rf"(?<![A-Za-z0-9])(?:{named})(?![A-Za-z0-9])"
            rf"(?:['’]s\s+(?:\w+\s+)?(?:acquisition|purchase) of\b|{_BETWEEN}{_BUYS})",
            sentence, re.I):
        return "purchase"
    return "acquired" if _WAS_BOUGHT.search(sentence) else None


def funding_events(company: Any, today: Optional[date] = None) -> list[dict[str, Any]]:
    """Every dated statement of money the company raised, or of the company being bought.

    A purchase the company made, or an investment it made in someone else, is
    money going out: it is never part of the company's funding.
    """
    events: list[dict[str, Any]] = []
    own = {_squash(n) for n in company_names(company)}

    def add(text: Any, url: str, origin: str, when: Optional[date] = None, **extra: Any) -> None:
        when = when or date_in(text, today)
        if when and isinstance(text, str) and text.strip():
            events.append({"text": " ".join(text.split())[:240], "date": when.isoformat(),
                           "source_url": url, "origin": origin, **extra})

    def add_stored(text: Any, url: str, origin: str) -> None:
        side = deal_side(text, company)
        if side == "purchase" or (side is None and claim_quality.acquisition_not_funding(str(text or ""))):
            return
        add(text, url, "acquisition" if side == "acquired" else origin)

    value, url = _accepted_value(company, "funding")
    add_stored(value, url, "funding")
    rounds, url = _accepted_value(company, "funding_rounds")
    for entry in rounds if isinstance(rounds, list) else []:
        add_stored(entry, url, "funding_rounds")
    value, url = _accepted_value(company, "valuation")
    add(value, url, "valuation")
    for change in changes(company):
        kind = change.get("type")
        if kind not in ("funding", "investment", "acquisition"):
            continue
        side = deal_side(change.get("statement"), company, change.get("acquirer") if kind == "acquisition" else None)
        if side == "purchase" or _squash(change.get("investor")) in own:
            continue
        if kind == "acquisition" and side != "acquired":
            continue
        add(change.get("statement"), change.get("source_url", ""), "acquisition" if side == "acquired" else kind,
            date_in(change.get("date"), today), verification=change.get("verification"))
    return sorted(events, key=lambda e: e["date"], reverse=True)


_ROUND_NAME = re.compile(r"\b(pre-seed|seed|series\s+[a-k])\b", re.I)
_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)\s*(billion|bn|b|million|mn|m)\b", re.I)


def _rounds_and_amounts(text: Any) -> tuple[set[str], set[float]]:
    value = str(text or "").replace(",", "")
    rounds = {" ".join(r.lower().split()) for r in _ROUND_NAME.findall(value)}
    amounts = {round(float(n) * (1000 if unit.lower().startswith("b") else 1), 1)
               for n, unit in _AMOUNT.findall(value)}
    return rounds, amounts


def _same_event(stored: Any, other: str) -> bool:
    """"$150 million Series D" and "Series D, $150M, July 2025" are one round."""
    rounds, amounts = _rounds_and_amounts(stored)
    other_rounds, other_amounts = _rounds_and_amounts(other)
    if rounds and other_rounds:
        return bool(rounds & other_rounds)
    return bool(amounts & other_amounts)


def _round_rank(text: Any) -> Optional[int]:
    """Where a named round falls: pre-seed, seed, then Series A, B, C..."""
    ranks = [{"pre-seed": 0, "seed": 1}.get(r, ord(r[-1]) - ord("a") + 2) for r in _rounds_and_amounts(text)[0]]
    return max(ranks) if ranks else None


def latest_funding(company: Any, today: Optional[date] = None) -> Optional[dict[str, Any]]:
    """The newest dated event, when it is demonstrably newer than the stored
    funding value. A stored value is dated by its own text or by another record
    of the same round; failing that, only a later round letter shows an event is
    newer (a Series G follows a Series F). Otherwise nothing is claimed."""
    events = funding_events(company, today)
    value, _ = _accepted_value(company, "funding")
    if not events or not value:
        return None
    newest = events[0]
    when = date.fromisoformat(newest["date"])
    # The stored value itself, as against a reported change that is also a funding round.
    is_stored = newest["origin"] == "funding" and "verification" not in newest
    if is_stored or _same_event(value, newest["text"]):
        return None
    dated = [d for d in (date_in(value, today),) if d]
    dated += [date.fromisoformat(e["date"]) for e in events if _same_event(value, e["text"])]
    if dated:
        # A bare year cannot be shown to be later than a month within that year.
        if (when - max(dated)).days < 31:
            return None
    else:
        held, found = _round_rank(value), _round_rank(newest["text"])
        if held is None or found is None or found <= held:
            return None
    return {**newest, "stored_funding": value, "recent": is_recent(when, today)}


def reconcile(company: Any, today: Optional[date] = None) -> dict[str, Any]:
    """Recompute ownership, newest funding and office holders from what is held."""
    from . import decision_makers, recovery

    outcomes = company.research_outcomes
    mark_incoming(company, today)
    if recovery.keep_every_leader():
        decision_makers.set_aside(company)
    conflicts = resolve_offices(company)
    for key, found in ((OWNERSHIP_KEY, ownership(company, today)), (FUNDING_KEY, latest_funding(company, today))):
        if found:
            outcomes[key] = found
        else:
            outcomes.pop(key, None)
    from . import consistency

    consistency.review(company)
    return {"ownership": outcomes.get(OWNERSHIP_KEY), "latest_funding": outcomes.get(FUNDING_KEY),
            "office_conflicts": conflicts}


_COUNT_CLAIM = re.compile(r"\b(\d[\d,]*)\+?\s+(?:open\s+)?(?:jobs|roles|positions|openings)\b", re.I)


def display_note(company: Any, field: str, display: Optional[str]) -> Optional[str]:
    """The shown text of a field, with what is newer or what disagrees beside it."""
    if not display:
        return display
    outcomes = company.research_outcomes or {}
    if field == "company_classification" and (owner := outcomes.get(OWNERSHIP_KEY)):
        return f"{display} · now owned by {owner['parent']}"
    if field == "funding" and (event := outcomes.get(FUNDING_KEY)):
        # Being bought is not a funding round, and is not worded as one.
        label = "the company was later acquired" if event.get("origin") == "acquisition" else "newer"
        return f"{display} · {label} ({event['date'][:7]}): {event['text']}"
    if field in ("hiring_trends", "open_roles") and _COUNT_CLAIM.search(display):
        live = (outcomes.get("_job_intelligence") or {}).get("open_roles")
        if isinstance(live, int):
            return f"{display} · third-party figure; {live} current openings read from the company's job board"
    return display
