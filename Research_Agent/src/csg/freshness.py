"""When was a claim true, and can evidence of that age establish it today?

A page that states a fact proves it for the time the page speaks about. Some
claims are about the present (who leads the company, how many people work
there); others are events that stay true (a funding round, a founding). Only
evidence recent enough can confirm the first kind. Older evidence is kept and
labelled historical; evidence with no date at all is labelled as such.

Pure functions over dates, URLs and text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from .urls import safe_urlparse as urlparse

CURRENT = "current"
HISTORICAL = "historical"
UNKNOWN = "date_unknown"

CURRENT_STATE = "current_state"
HISTORICAL_FACT = "historical_fact"

# How old the evidence for a present-tense claim may be.
WINDOW_DAYS: dict[str, int] = {
    "leadership": 365,
    "employee_range": 365,
    "revenue": 365,
    "arr": 365,
    "total_funding": 365,
    "funding": 730,
    "headquarters": 730,
    "legal_name": 730,
    "official_website": 730,
    "technology_stack": 730,
    "open_roles": 45,
    "hiring_trends": 180,
    "hiring_service_fit": 180,
    "recent_news": 365,
    "initiatives": 540,
    "stated_challenges": 540,
}
# Claims that describe an event: its age does not make it less true.
_EVENT_FIELDS = frozenset({"founders", "funding_rounds", "parent_company"})

_MONTHS = {m: i for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"), start=1)}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
          r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_WRITTEN = re.compile(
    rf"\b(?:(?P<m1>{_MONTH})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y1>(?:19|20)\d\d)"
    rf"|(?P<d2>\d{{1,2}})\s+(?P<m2>{_MONTH}),?\s+(?P<y2>(?:19|20)\d\d))\b", re.I)
_ISO = re.compile(r"\b((?:19|20)\d\d)-(\d\d)-(\d\d)")

_ARTICLE_SEGMENTS = frozenset({
    "news", "blog", "blogs", "press", "press-release", "press-releases", "pressreleases",
    "newsroom", "announcements", "announcement", "article", "articles", "stories", "news-releases",
})
_PRESS_HOSTS = ("prnewswire.com", "businesswire.com", "globenewswire.com", "accesswire.com",
                "newswire.com", "prweb.com", "einpresswire.com")
_ARTICLE_TYPES = frozenset({"newsarticle", "blogposting", "pressrelease", "reportagenewsarticle"})
_DATE_PATH = re.compile(r"/((?:19|20)\d\d)[/-](0[1-9]|1[0-2])(?:[/-](0[1-9]|[12]\d|3[01]))?(?=[/\-_.]|$)")

_PUBLISHED_META = ("article:published_time", "date", "pubdate", "publish-date", "publishdate",
                   "parsely-pub-date", "dc.date", "dc.date.issued", "datepublished",
                   "sailthru.date", "article.published")
_MODIFIED_META = ("article:modified_time", "og:updated_time", "last-modified", "datemodified",
                  "dc.date.modified", "revised")


def _date(year: int, month: int = 1, day: int = 1) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(value: Any) -> Optional[date]:
    """An ISO or written date. A date in the future is not believed."""
    if isinstance(value, datetime):
        found: Optional[date] = value.date()
    elif isinstance(value, date):
        found = value
    elif not isinstance(value, str):
        return None
    else:
        found = None
        iso = _ISO.search(value)
        if iso:
            found = _date(*map(int, iso.groups()))
        else:
            written = _WRITTEN.search(value)
            if written:
                month = (written.group("m1") or written.group("m2")).lower().rstrip(".")
                day = written.group("d1") or written.group("d2")
                year = written.group("y1") or written.group("y2")
                found = _date(int(year), _MONTHS.get(month, _MONTHS.get(month[:3], 1)), int(day))
    if found and found > datetime.now(timezone.utc).date() + timedelta(days=366):
        return None
    return found


def url_date(url: Any) -> Optional[date]:
    """The date written into a URL path, as news and blog links often carry."""
    match = _DATE_PATH.search(urlparse(str(url or "")).path)
    if not match:
        return None
    return _date(int(match.group(1)), int(match.group(2)), int(match.group(3) or 1))


def is_article_url(url: Any) -> bool:
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if any(host == h or host.endswith(f".{h}") for h in _PRESS_HOSTS):
        return True
    segments = [s for s in parsed.path.lower().split("/") if s]
    # A landing page such as /news is a living index; an item under it is dated.
    return bool(set(segments[:-1]) & _ARTICLE_SEGMENTS) or url_date(url) is not None


# --- a fetched page --------------------------------------------------------------

@dataclass(frozen=True)
class PageDates:
    published: Optional[date] = None
    modified: Optional[date] = None
    article: bool = False
    published_from: str = ""
    modified_from: str = ""


def _nodes(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _nodes(item)


_LABELLED = re.compile(r"^(published|posted|updated|last updated|last modified)\b[^0-9A-Za-z]*(?:on\s+)?(.{0,40})$",
                       re.I)
_WIRE = re.compile(r"/PRNewswire|\(BUSINESS WIRE\)|GLOBE\s?NEWSWIRE|/CNW/", re.I)
# "BOSTON, MA -- February 18, 2026 -- ..." opening an announcement.
_CITY_LINE = re.compile(
    rf"^[A-Z][A-Za-z.' ]{{1,30}}(?:,\s*[A-Za-z. ]{{2,20}})?\s*[,–—-]+\s*"
    rf"(?P<date>{_MONTH}\s+\d{{1,2}},?\s+(?:19|20)\d\d)\s*[,–—(/-]", re.I)
_DATE_ONLY = re.compile(
    rf"^(?:{_MONTH}\s+\d{{1,2}},?\s+(?:19|20)\d\d|\d{{1,2}}\s+{_MONTH},?\s+(?:19|20)\d\d)$", re.I)


def _under_the_title(blocks: list[str], headings: str) -> Optional[date]:
    """A line holding only a date, beside the article's own title. Menus push
    both far down a page, and lists of other articles carry dates of their own."""
    titles = {t.strip().lower() for t in headings.split(" | ") if len(t.strip()) >= 15}
    for index, block in enumerate(blocks[:400]):
        text = block.lower()
        if len(text) >= 15 and any(text == t or t.startswith(text) for t in titles):
            for near in blocks[max(0, index - 4):index + 7]:
                if _DATE_ONLY.match(near):
                    return parse_date(near)
    return None


def page_dates(url: str, blocks: list[str], meta: dict[str, str], structured: list[Any],
               headings: str = "") -> PageDates:
    """Publication and update dates a page declares about itself."""
    published = modified = None
    published_from = modified_from = ""
    article = is_article_url(url)
    for node in _nodes(structured):
        kinds = node.get("@type")
        kinds = {str(k).lower() for k in (kinds if isinstance(kinds, list) else [kinds]) if k}
        if kinds & _ARTICLE_TYPES:
            article = True
        if published is None and (found := parse_date(node.get("datePublished"))):
            published, published_from = found, "structured data"
        if modified is None and (found := parse_date(node.get("dateModified"))):
            modified, modified_from = found, "structured data"
    for names, target in ((_PUBLISHED_META, "published"), (_MODIFIED_META, "modified")):
        for name in names:
            found = parse_date(meta.get(name))
            if not found:
                continue
            if target == "published" and published is None:
                published, published_from = found, f"meta {name}"
            if target == "modified" and modified is None:
                modified, modified_from = found, f"meta {name}"
    # A dateline near the top of the page.
    for block in blocks[:40]:
        labelled = _LABELLED.match(block) if len(block) <= 60 else None
        if labelled and (found := parse_date(labelled.group(2))):
            if labelled.group(1).lower().startswith(("updated", "last")):
                if modified is None:
                    modified, modified_from = found, "dateline"
            elif published is None:
                published, published_from = found, "dateline"
            continue
        if published is None and (_WIRE.search(block[:200]) or (article and len(block) <= 30)):
            if found := parse_date(block[:200]):
                published, published_from = found, "dateline"
                article = article or bool(_WIRE.search(block[:200]))
    if published is None and article:
        for block in blocks[:400]:
            match = _CITY_LINE.match(block)
            if match and (found := parse_date(match.group("date"))):
                published, published_from = found, "dateline"
                break
    if published is None and article and (found := _under_the_title(blocks, headings)):
        published, published_from = found, "date beside the title"
    if published is None and (found := url_date(url)):
        published, published_from = found, "url"
    return PageDates(published, modified, article, published_from, modified_from)


# --- a statement ------------------------------------------------------------------

_AS_OF = re.compile(
    rf"\bas (?:of|at)\s+(?:the end of\s+|early\s+|mid[- ]|late\s+)?"
    rf"(?:(?P<full>{_MONTH}\s+\d{{1,2}},?\s+(?:19|20)\d\d)|(?:(?P<month>{_MONTH})\s+)?(?P<year>(?:19|20)\d\d))",
    re.I)
_BRACKET = re.compile(rf"\((?:as of\s+)?(?:(?P<month>{_MONTH})\s+)?(?P<year>(?:19|20)\d\d)\)", re.I)
_PERIOD = re.compile(
    r"(?:\b(?:at|by) the end of\s+|^\s*in\s+|\b(?:fy|fiscal(?: year)?)\s?)(?P<year>(?:19|20)\d\d)\b", re.I)
_RANGE = re.compile(r"\b((?:19|20)\d\d)\s*(?:-|–|—|to)\s*((?:19|20)\d\d)\b")


def statement_date(passage: str, *, tenure: bool = False) -> Optional[date]:
    """The time a sentence says it speaks about ("as of 2023", "170 (2023)").

    A year alone is read as its first day: it cannot show the fact is newer.
    With ``tenure`` a finished range of years ("2019-2022") dates the role to
    its last year.
    """
    text = " ".join((passage or "").split())
    for pattern in (_AS_OF, _BRACKET, _PERIOD):
        match = pattern.search(text)
        if not match:
            continue
        groups = match.groupdict()
        if groups.get("full"):
            return parse_date(groups["full"])
        month = (groups.get("month") or "").lower().rstrip(".")
        return _date(int(groups["year"]), _MONTHS.get(month, _MONTHS.get(month[:3], 1)) if month else 1)
    if tenure:
        match = _RANGE.search(text)
        if match and int(match.group(2)) < datetime.now(timezone.utc).year:
            return _date(int(match.group(2)), 12, 31)
    return None


# --- the claim --------------------------------------------------------------------

_CLAIM_PERIOD_KEYS = ("as_of", "asOf", "date", "year", "period", "announced", "announced_date",
                      "fiscal_year")
_ROUND = re.compile(r"\b(?:pre-seed|seed|series\s+[a-k])\b", re.I)
_FORMER = re.compile(r"\b(?:former|formerly|previous|past|ex-|emeritus)", re.I)
_CLAIM_YEAR = re.compile(
    r"\b(?:as of|in|during|fy|fiscal(?: year)?)\s?(?:[A-Z][a-z]+\s+)?((?:19|20)\d\d)\b|\(((?:19|20)\d\d)\)", re.I)


def claim_kind(field: str, value: Any) -> str:
    """Whether a claim is about the present or about something that happened."""
    if field in _EVENT_FIELDS:
        return HISTORICAL_FACT
    text = " ".join(str(v) for v in value.values() if v) if isinstance(value, dict) else str(value or "")
    if isinstance(value, dict) and any(value.get(k) for k in _CLAIM_PERIOD_KEYS):
        return HISTORICAL_FACT  # the claim says which time it is about
    if _CLAIM_YEAR.search(text):
        return HISTORICAL_FACT
    if field == "funding" and _ROUND.search(text):
        return HISTORICAL_FACT
    if field in ("leadership",) and _FORMER.search(text):
        return HISTORICAL_FACT
    return CURRENT_STATE if field in WINDOW_DAYS else HISTORICAL_FACT


@dataclass(frozen=True)
class Currency:
    kind: str
    currency: str
    basis: str
    dated: Optional[date] = None
    # The day the evidence stops being recent enough; None when age is irrelevant.
    valid_until: Optional[date] = None

    def payload(self) -> dict[str, Any]:
        return {
            "claim_kind": self.kind, "currency": self.currency, "date_basis": self.basis,
            **({"evidence_date": self.dated.isoformat()} if self.dated else {}),
            **({"valid_until": self.valid_until.isoformat()} if self.valid_until else {}),
        }


def assess(
    field: str, value: Any, *, now: datetime, url: Any, dates: Optional[PageDates] = None,
    passage: str = "", company_controlled: bool = False, current_posting: bool = False,
    window_days: Optional[int] = None,
) -> Currency:
    """How current the evidence on one page is for one claimed value.

    In order: what the sentence itself says it is about; for an article, when it
    was published (a later edit does not restate its facts); for a page kept up
    to date, its update date; and a company's own undated standing page, read
    today, is the company's present statement.
    """
    # ``window_days`` states that the claim describes the present and how old its evidence
    # may be. The page-verification path passes it for descriptive fields (what the company
    # sells, who it serves) that have no window of their own, so an old document cannot
    # establish them; every other caller leaves it out and keeps the field's own rule.
    kind = CURRENT_STATE if window_days is not None else claim_kind(field, value)
    today = now.date()
    window = window_days if window_days is not None else WINDOW_DAYS.get(field, 365)
    dated: Optional[date] = None
    basis = ""
    stated = statement_date(passage, tenure=field == "leadership") if passage else None
    article = dates.article if dates else is_article_url(url)
    published = (dates.published if dates else None) or url_date(url)
    modified = dates.modified if dates else None
    if current_posting:
        dated, basis = today, "current_posting"
    elif stated:
        dated, basis = stated, "the date the statement gives"
    elif article:
        if published:
            dated, basis = published, "publication date"
        elif modified:
            dated, basis = modified, "update date"
    elif company_controlled:
        if dates is not None:
            dated, basis = today, "the company's own standing page, read now"
    elif modified:
        dated, basis = modified, "update date"
    elif published:
        dated, basis = published, "publication date"

    if kind == HISTORICAL_FACT:
        if dated is None:
            return Currency(kind, UNKNOWN, "no date found")
        old = (today - dated).days > window
        return Currency(kind, HISTORICAL if old else CURRENT, basis, dated)
    if dated is None:
        return Currency(kind, UNKNOWN, "no date found")
    if current_posting and field == "open_roles":
        window = 14  # a role is open only as long as its listing stays confirmed
    until = dated + timedelta(days=window)
    return Currency(kind, HISTORICAL if today > until else CURRENT, basis, dated, until)


def url_is_stale(field: str, claim: Any, url: Any, today: Optional[date] = None) -> bool:
    """A present-tense claim cited to a URL that is itself dated too long ago.
    Decidable without reading the page."""
    window = WINDOW_DAYS.get(field)
    found = url_date(url)
    if window is None or found is None or claim_kind(field, claim) != CURRENT_STATE:
        return False
    return ((today or datetime.now(timezone.utc).date()) - found).days > window
