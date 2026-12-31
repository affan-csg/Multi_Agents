"""Checks across fields that no single reply can make.

A reply can state each fact correctly and the record still mislead: a customer
list taken from an announcement years old, two headcounts that cannot both be
true, a database's share-class label read as a funding round, department names
listed as open jobs, or a third-party job count beside the company's own board.

Nothing here changes a stored value, so scoring reads what it read before. Each
finding is recorded and shown beside the value it qualifies.
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Optional

from . import freshness, recency

KEY = "_consistency"
_ACCEPTED = {"accepted_and_mapped", "carried_forward"}

# Facts that describe the company today: an old source dates them.
PRESENT_TENSE = (
    "products", "customers", "partnerships", "services", "technology_stack", "employee_range", "arr",
    "revenue", "initiatives", "stated_challenges", "target_industries", "target_customers",
    "business_model", "geographic_presence", "operating_locations", "hiring_trends", "hiring_service_fit",
)
_DEFAULT_WINDOW_DAYS = 730
# Reading a cited page costs no model request. RESEARCH_DATE_SOURCES=false skips it.
DATE_SOURCES = os.environ.get("RESEARCH_DATE_SOURCES", "true").lower() not in {"0", "false", "no"}
MAX_DATED_PAGES = 14
_DATE_BUDGET_SECONDS = 30.0


def _outcome(company: Any, field: str) -> dict[str, Any]:
    found = (company.research_outcomes or {}).get(field)
    return found if isinstance(found, dict) else {}


def _accepted(company: Any, field: str) -> Any:
    outcome = _outcome(company, field)
    if outcome.get("status") not in _ACCEPTED:
        return None
    stored = getattr(company, field, None)
    value = getattr(stored, "value", None)
    if value in (None, "", [], {}):
        value = outcome.get("value")
    if value in (None, "", [], {}):
        claims = [e.get("claim") for e in company.research_evidence or []
                  if isinstance(e, dict) and e.get("field") == field]
        value = claims[0].get(field) if claims and isinstance(claims[0], dict) else None
    return value


def _source_of(company: Any, field: str) -> str:
    for item in company.research_evidence or []:
        if isinstance(item, dict) and item.get("field") == field and str(item.get("source_url") or "").startswith("http"):
            return item["source_url"]
    stored = getattr(company, "employee_count" if field == "employee_range" else field, None)
    return str(getattr(stored, "url", "") or _outcome(company, field).get("source_url") or "")


# --- how old the source is ------------------------------------------------------------------

async def date_sources(company: Any, *, reader: Any = None, now: Optional[datetime] = None) -> dict[str, str]:
    """Note, on each present-tense field, when its source was published if that was long ago.

    Only a dated article counts: a company's standing page, read today, is its
    present statement whenever it was first written.
    """
    from . import page_confirmation

    if not DATE_SOURCES:
        return {}
    now = now or datetime.now(timezone.utc)
    wanted = {field: _source_of(company, field) for field in PRESENT_TENSE
              if _outcome(company, field).get("status") in _ACCEPTED}
    wanted = {field: url for field, url in wanted.items() if url.startswith("http")}
    if not wanted:
        return {}
    found: dict[str, str] = {}
    own_reader = reader is None
    reader = reader or page_confirmation.PageReader()
    try:
        urls = list(dict.fromkeys(wanted.values()))
        tasks = {url: reader.read(url) for url in urls if freshness.url_date(url) is None}
        tasks = dict(list(tasks.items())[:MAX_DATED_PAGES])
        if tasks:
            await asyncio.wait(tasks.values(), timeout=_DATE_BUDGET_SECONDS)
        published: dict[str, Any] = {url: freshness.url_date(url) for url in urls}
        for url, task in tasks.items():
            if not task.done() or task.cancelled():
                task.cancel()
                continue
            page = task.result()
            if page.document is None:
                continue
            dates = freshness.page_dates(page.final_url, page.document.blocks, page.document.meta,
                                         page.document.structured, page.document.heading)
            if dates.article:
                published[url] = dates.published
        for field, url in wanted.items():
            when = published.get(url)
            window = max(freshness.WINDOW_DAYS.get(field, _DEFAULT_WINDOW_DAYS), 365)
            if when and (now.date() - when).days > window:
                company.research_outcomes[field]["source_date"] = when.isoformat()
                found[field] = when.isoformat()
    finally:
        if own_reader:
            await reader.__aexit__(None, None, None)
    return found


# --- figures that may be out of date ----------------------------------------------------------

# Figures that are replaced every year, so their age matters to a reader.
FIGURE_FIELDS = ("employee_range", "arr", "revenue", "hiring_trends")
# An annual figure is normally replaced within eighteen months.
OUTDATED_AFTER_DAYS = 548
# Only wording that dates the figure itself: "founded in 2012" dates something else.
_DATED_AS = re.compile(
    r"\b(?:as of|as at|as on|year ended|quarter ended|fiscal(?: year)?|full[- ]year|FY)\s*:?\s*"
    r"(?:the end of\s+)?(?:(?P<month>[A-Za-z]{3,9})\.?\s+)?(?:\d{1,2}(?:st|nd|rd|th)?,?\s+)?(?P<year>20\d\d)\b",
    re.I)


def _stated_date(text: Any, today: date) -> Optional[date]:
    """The latest date the text gives for its figure; a bare year means the end of that year."""
    found: list[date] = []
    for match in _DATED_AS.finditer(str(text or "")):
        year = int(match.group("year"))
        month = recency._MONTHS.get((match.group("month") or "")[:3].lower())
        when = date(year, month or 12, 28 if month else 31)  # late in the stated month or year
        if year <= today.year:
            found.append(min(when, today))
    return max(found) if found else None


def figure_date(company: Any, field: str, today: Optional[date] = None) -> Optional[date]:
    """When the shown figure was true: what its source says, else when it was published."""
    today = recency.today_date(today)
    stored = getattr(company, "employee_count" if field == "employee_range" else field, None)
    url = str(getattr(stored, "url", "") or "") or _source_of(company, field)
    texts = [str(_accepted(company, field) or "")]
    texts += [str(item.get("excerpt") or "") for item in company.research_evidence or []
              if isinstance(item, dict) and item.get("field") == field and item.get("source_url") == url]
    if field == "revenue":
        if period := _accepted(company, "revenue_period"):
            texts.append(f"fiscal {period}" if str(period).strip().isdigit() else str(period))
    stated = [d for d in (_stated_date(text, today) for text in texts) if d]
    if stated:
        return max(stated)
    published = _outcome(company, field).get("source_date")
    if published:
        return date.fromisoformat(str(published)[:10])
    return freshness.url_date(url)


_AMOUNT_OF_MONEY = r"\$\s?(\d+(?:\.\d+)?)\s?(billion|million|bn|b|m)\b"
_REVENUE_LABEL = r"(?:ARR|annual(?:ized|ised)?(?:\s+recurring)?\s+revenue|revenue run[- ]rate)"
_REVENUE_MENTIONS = (
    re.compile(rf"{_AMOUNT_OF_MONEY}\+?\s+(?:in\s+|of\s+)?{_REVENUE_LABEL}\b", re.I),
    re.compile(rf"\b{_REVENUE_LABEL}\b[^$.;]{{0,30}}{_AMOUNT_OF_MONEY}", re.I),
)


def _millions(amount: str, unit: str) -> float:
    return float(amount) * (1000 if unit.lower().startswith("b") else 1)


def larger_revenue_mention(company: Any, field: str) -> Optional[str]:
    """Another statement in the record giving revenue well above the shown figure."""
    shown = re.search(_AMOUNT_OF_MONEY, str(_accepted(company, field) or _stored_text(company, field)), re.I)
    if not shown:
        return None
    floor = _millions(*shown.groups()) * 1.25
    best: Optional[tuple[float, str]] = None
    for other in ("growth_signals", "recent_news", "description", "hiring_trends"):
        value = _accepted(company, other)
        for text in value if isinstance(value, list) else [value]:
            for pattern in _REVENUE_MENTIONS:
                for match in pattern.finditer(str(text or "")):
                    amount = _millions(*match.groups())
                    if amount > floor and (best is None or amount > best[0]):
                        best = (amount, match.group(0))
    return best[1] if best else None


def _stored_text(company: Any, field: str) -> str:
    return str(getattr(getattr(company, field, None), "value", "") or "")


def age_note(company: Any, field: str, today: Optional[date] = None) -> str:
    """What to say beside a yearly figure that is more than a year old."""
    today = recency.today_date(today)
    when = figure_date(company, field, today)
    if not when or (today - when).days <= 365:
        return ""
    note = f" · as of {when:%Y-%m}"
    if (today - when).days <= OUTDATED_AFTER_DAYS:
        return note
    note += " (may be out of date)"
    if field in ("arr", "revenue") and (newer := larger_revenue_mention(company, field)):
        note += f" · another source mentions {newer}"
    return note


# --- headcount ---------------------------------------------------------------------------------

_HEADCOUNT_IN_TEXT = re.compile(
    r"\b(\d{1,3}(?:,\d{3})+|\d{2,7})\+?\s+(?:total\s+|full[- ]time\s+)?(?:employees|staff|people worldwide)\b", re.I)
_BAND = re.compile(r"(\d[\d,]*)\s*(?:-|–|to)\s*(\d[\d,]*)")


def _number(text: str) -> int:
    return int(text.replace(",", ""))


# Headcounts the hybrid search's results state (search_provider.note_headcounts): beside the value, never the value.
HEADCOUNTS_KEY = "_headcounts"
_BAND_OF_PEOPLE = re.compile(_BAND.pattern + r"\s+(?:total\s+|full[- ]time\s+)?(?:employees|staff|people)\b", re.I)


def headcounts_in(text: str) -> list[tuple[int, int, str]]:
    """(lowest, highest, wording) of every present headcount a sentence states."""
    out = [(_number(m[1]), _number(m[2]), m[0]) for m in _BAND_OF_PEOPLE.finditer(text)]
    rest = _BAND_OF_PEOPLE.sub(" ", text)
    out += [(_number(m[1]), _number(m[1]), m[0]) for m in _HEADCOUNT_IN_TEXT.finditer(rest) if not _is_history(rest, m)]
    return [f for f in out if 0 < f[0] <= f[1]]


_STARTING_POINT = re.compile(r"\b(?:from|since)\s+(?:about\s+|around\s+|just\s+)?$", re.I)
_IN_A_YEAR = re.compile(r"\s+(?:\w+\s+)?(?:in|as of|by)\s+(?:[A-Za-z]+\.?\s+)?(20\d\d)\b", re.I)


def _is_history(text: str, match: re.Match[str]) -> bool:
    """"Grew from 500 employees" and "528 employees in 2024" say what was, not what is."""
    if _STARTING_POINT.search(text[:match.start()]):
        return True
    dated = _IN_A_YEAR.match(text, match.end())
    return bool(dated) and int(dated.group(1)) < datetime.now(timezone.utc).year


def headcount_figures(company: Any) -> list[dict[str, Any]]:
    """Every headcount the record holds, as a range (a single figure is a range of one)."""
    figures: list[dict[str, Any]] = []

    def add(low: int, high: int, field: str, text: str, context: str = "") -> None:
        if 0 < low <= high and not any(f["low"] == low and f["high"] == high for f in figures):
            when = _stated_date(context or text, recency.today_date())
            figures.append({"low": low, "high": high, "field": field, "text": text,
                            "source_url": _source_of(company, field),
                            **({"as_of": when.isoformat()} if when else {})})

    stored = getattr(getattr(company, "employee_count", None), "value", None)
    if isinstance(stored, int):
        add(stored, stored, "employee_range", f"{stored:,}")
    for item in company.research_evidence or []:
        if isinstance(item, dict) and item.get("field") == "employee_range":
            claim = item.get("claim") or {}
            text = str(claim.get("employee_range") if isinstance(claim, dict) else claim)
            if band := _BAND.search(text):
                add(_number(band.group(1)), _number(band.group(2)), "employee_range", text,
                    str(item.get("excerpt") or ""))
    for field in ("hiring_trends", "growth_signals", "description"):
        value = _accepted(company, field)
        text = str(value or "")
        for match in _HEADCOUNT_IN_TEXT.finditer(text):
            if _is_history(text, match):
                continue
            count = _number(match.group(1))
            # The rest of the sentence says when: "48 employees as of December 2022".
            add(count, count, field, match.group(0), re.split(r"(?<=\.)\s", text[match.start():])[0])
    seen = (company.research_outcomes or {}).get(HEADCOUNTS_KEY)
    for item in (seen.get("items") or []) if isinstance(seen, dict) else []:
        if not any(f["low"] == item["low"] and f["high"] == item["high"] for f in figures):
            figures.append({**item, "field": HEADCOUNTS_KEY})
    return figures


def headcount_conflict(company: Any) -> Optional[list[dict[str, Any]]]:
    """Two figures that cannot both be right: more than a quarter apart."""
    figures = headcount_figures(company)
    if len(figures) < 2:
        return None
    lowest = min(figures, key=lambda f: f["high"])
    highest = max(figures, key=lambda f: f["low"])
    if highest["low"] > lowest["high"] * 1.25 and highest["low"] - lowest["high"] > 25:
        return [lowest, highest]
    return None


# --- funding wording -----------------------------------------------------------------------------

_SERIES = re.compile(r"\bSeries\s+([A-Z][A-Za-z0-9+-]*)")
_REAL_SERIES = re.compile(r"[A-K]{1,2}(?:-?\d)?\+?|Seed(?:\+|-\d)?|Pre-Seed")
_NOT_A_LABEL = {"Funding", "Round", "Financing", "Investment", "Extension"}


def unannounced_label(text: Any) -> Optional[str]:
    """"Series Junior" is how a database files a share issue; no company announces one."""
    for match in _SERIES.finditer(str(text or "")):
        label = match.group(1)
        if label not in _NOT_A_LABEL and not _REAL_SERIES.fullmatch(label):
            return match.group(0)
    return None


def last_announced_round(company: Any) -> Optional[str]:
    """The latest ordinary round the record names."""
    rounds = _accepted(company, "funding_rounds")
    named = [str(r) for r in rounds if isinstance(r, str)] if isinstance(rounds, list) else []
    named = [r for r in named if recency._round_rank(r) is not None and not unannounced_label(r)]
    return max(named, key=lambda r: (recency._round_rank(r), str(recency.date_in(r) or ""))) if named else None


def _is_public(company: Any) -> bool:
    kind = str(getattr(getattr(company, "company_type", None), "value", "") or "")
    return "public" in kind.lower()


# --- job titles ------------------------------------------------------------------------------------

_JOB_WORD = re.compile(
    r"\b(?:engineer|developer|manager|director|representative|executive|designer|analyst|specialist|lead"
    r"|associate|scientist|consultant|officer|intern|coordinator|recruiter|architect|head|president"
    r"|administrator|technician|nurse|therapist|optician|optometrist|physician|accountant|counsel|writer"
    r"|producer|partner|advisor|adviser|assistant|supervisor|driver|operator|teacher|editor|researcher|agent"
    r"|clerk|cashier|chef|cook|mechanic|electrician|strategist|owner|principal|chief|vp|svp|fellow|trainer"
    r"|planner|buyer|controller|attorney|paralegal|pharmacist|surveyor|estimator|foreman|welder|machinist"
    r"|barista|host|server|stylist|counselor|psychologist|clinician|programmer|marketer|seller|cook|sdr|bdr)s?\b",
    re.I)


def only_departments(roles: Any) -> bool:
    """True when a list of "open roles" names teams ("Engineering", "People") and no job."""
    items = [str(r).strip() for r in roles if str(r).strip()] if isinstance(roles, list) else []
    return bool(items) and not any(_JOB_WORD.search(item) for item in items)


# --- the record and what is shown ----------------------------------------------------------------

def review(company: Any) -> dict[str, Any]:
    """Recompute the checks from what is held and keep them on the record."""
    found: dict[str, Any] = {}
    if conflict := headcount_conflict(company):
        found["headcount"] = conflict
    if label := unannounced_label(_accepted(company, "funding")):
        found["funding_label"] = {"label": label, "last_announced": last_announced_round(company)}
    if only_departments(_accepted(company, "open_roles")):
        found["open_roles_are_departments"] = True
    if found:
        company.research_outcomes[KEY] = found
    else:
        company.research_outcomes.pop(KEY, None)
    return found


def display_note(company: Any, field: str, display: Optional[str]) -> Optional[str]:
    """The shown text of a field, with what qualifies it."""
    if not display:
        return display
    found = (company.research_outcomes or {}).get(KEY) or {}
    jobs = (company.research_outcomes or {}).get("_job_intelligence") or {}
    if field == "funding":
        if label := found.get("funding_label"):
            display = display.replace(label["label"], "share issue") + " (a database filing, not an announced round)"
            if label.get("last_announced"):
                display += f" · last announced round: {label['last_announced']}"
        elif _is_public(company):
            display += " · raised while private; the company is now publicly listed"
    if field == "employee_range" and (pair := found.get("headcount")):
        shown = [f"{f['text']} (as of {f['as_of'][:7]})" if f.get("as_of") else f["text"] for f in pair]
        display += f" · sources disagree: {shown[0]} and {shown[1]}"
    # A board that was only partly read gives a floor, never the number open.
    floor = "at least " if jobs.get("incomplete") else ""
    partly = f" (the board lists {jobs['board_total']}; not all were read)" if jobs.get("incomplete") else ""
    if field == "open_roles":
        if jobs.get("titles"):
            return (f"{floor}{jobs['open_roles']} open on the company's job board{partly}, including: "
                    + "; ".join(jobs["titles"][:8]))
        if found.get("open_roles_are_departments"):
            display = f"Teams hiring (no job titles listed): {display}"
    if field == "hiring_trends" and isinstance(jobs.get("open_roles"), int) and "job board" not in display:
        display += f" · the company's job board lists {floor}{jobs['open_roles']} openings{partly}"
    if field in FIGURE_FIELDS:
        return display + age_note(company, field)
    dated = _outcome(company, field).get("source_date")
    if dated:
        display += f" · as of {dated[:7]}"
    return display
