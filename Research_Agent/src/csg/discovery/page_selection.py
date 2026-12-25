"""Which of a site's pages are worth one of the crawl's limited fetches.

A large site offers thousands of URLs. Without limits one section fills the
whole budget: store locations, legal documents, case studies, individual job
adverts, or the same page in five languages. Pages are therefore grouped by
kind, each kind has a cap, and every kind gets its best page before any kind
gets a second one.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional
from ..urls import safe_urlparse as urlparse

# Most useful first: who runs the company, what it is, whether it is hiring,
# where it is, what changed recently, then what it sells.
KIND_ORDER = (
    "team", "about", "careers", "contact", "news", "legal", "customers", "products",
    "services", "investors", "partners", "case_studies", "pricing",
)
KIND_CAP = {
    "team": 4, "about": 4, "careers": 2, "contact": 2, "news": 5, "legal": 2, "customers": 2,
    "products": 3, "services": 3, "investors": 2, "partners": 1, "case_studies": 1, "pricing": 1,
}
# Used only to fill budget left over once every kind has had its share.
OVERFLOW_CAP = 2

_LANGUAGES = frozenset(
    "ar bg br cn cs da de dk el es et fi fr he hr hu id it ja jp ko kr lt lv mx nb nl no pl pt ro ru se sk sl sr "
    "sv th tr tw uk vi zh latam".split())
_LOCALE = re.compile(r"^([a-z]{2})(?:[-_]([a-z]{2,4}))?$", re.I)

# A headline that says people, money or ownership changed.
_NOTABLE = re.compile(
    r"appoint|names?-|-joins?-|welcom|hires|new-(?:ceo|cfo|cto|coo|cmo|cro|chief|president)|chief-|-ceo|-cfo"
    r"|acqui|raises|series-[a-k]\b|funding|investment|rebrand|is-now|becom|merger|layoff|restructur|headquarters",
    re.I)
_NEWS_ROOTS = frozenset({"news", "newsroom", "press", "press-releases", "blog", "media", "announcements",
                         "company-news", "resources", "stories", "updates"})
_JOB_ROOTS = frozenset({"careers", "career", "jobs", "job", "openings", "positions", "roles", "vacancies",
                        "opportunities"})
_JOB_DETAIL = re.compile(
    r"\d{4,}|[0-9a-f]{8}-[0-9a-f]{4}|(?:engineer|developer|manager|director|analyst|designer|specialist|"
    r"representative|recruiter|coordinator|associate|intern|consultant|scientist|architect)", re.I)


def segments(url: str) -> list[str]:
    return [s.lower() for s in (urlparse(url).path or "/").split("/") if s]


def locale_of(url: str) -> Optional[str]:
    """The language or country prefix in a URL's path, if it has one."""
    for segment in segments(url)[:2]:
        match = _LOCALE.match(segment)
        if match and (match.group(2) or match.group(1).lower() in _LANGUAGES | {"en"}):
            return segment
    return None


def without_locale(url: str) -> str:
    locale = locale_of(url)
    return "/" + "/".join(s for s in segments(url) if s != locale)


def is_foreign_copy(url: str, home_url: str) -> bool:
    """A translation of the site, other than the one the home page is in."""
    locale = locale_of(url)
    if locale is None or locale == locale_of(home_url):
        return False
    return not locale.lower().startswith("en")


def is_job_detail(url: str) -> bool:
    parts = segments(url)
    if re.search(r"(?:^|&)(?:gh_jid|jobid|job_id|jid|ashby_jid|lever_id)=", urlparse(url).query, re.I):
        return True
    for index, segment in enumerate(parts[:-1]):
        if segment in _JOB_ROOTS:
            tail = parts[index + 1:]
            return len(tail) >= 3 or bool(_JOB_DETAIL.search(tail[-1]))
    return False


def is_notable_news(url: str) -> bool:
    parts = segments(url)
    return len(parts) >= 2 and any(s in _NEWS_ROOTS for s in parts[:-1]) and bool(_NOTABLE.search(parts[-1]))


def _quality(kind: str, url: str, kind_segments: Iterable[str], recency: str) -> tuple:
    """Sorts a kind's pages best first."""
    parts = [s for s in segments(url) if s != locale_of(url)]
    wanted = set(kind_segments)
    # "/about" and "/company/leadership" are the section itself; "/team/a-day-in-the-life"
    # is something filed under it.
    is_section = bool(parts) and parts[-1] in wanted
    if kind == "news":
        notable = is_notable_news(url)
        # Newest appointments and deals first; then the newsroom's front page.
        return (0 if notable else 1 if is_section else 2, _reverse(recency), len(parts), url)
    return (0 if is_section else 1, 1 if locale_of(url) else 0, len(parts), url)


def _reverse(date: str) -> tuple:
    """Newer ISO dates sort first; a missing date sorts last."""
    return (0, tuple(-ord(c) for c in date[:10])) if date else (1, ())


def choose(
    candidates: Iterable[tuple[str, str]], *, home_url: str, kind_segments: dict[str, tuple[str, ...]],
    recency: Optional[dict[str, str]] = None, budget: int = 40,
) -> list[tuple[str, str]]:
    """Order (kind, url) candidates for fetching.

    Translations and job adverts are dropped; the same page in two forms is
    fetched once; each kind is capped; kinds take turns in order of usefulness.
    """
    recency = recency or {}
    by_kind: dict[str, dict[str, str]] = {}
    for kind, url in candidates:
        if kind not in KIND_CAP or is_foreign_copy(url, home_url) or is_job_detail(url):
            continue
        key = without_locale(url).rstrip("/") or "/"
        if key == (without_locale(home_url).rstrip("/") or "/"):
            continue
        held = by_kind.setdefault(kind, {}).get(key)
        if held is None or (locale_of(held) and not locale_of(url)):
            by_kind[kind][key] = url
    ranked = {
        kind: sorted(urls.values(),
                     key=lambda u: _quality(kind, u, kind_segments.get(kind, ()), recency.get(u, "")))
        for kind, urls in by_kind.items()
    }
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()

    def take(kind: str, url: str) -> None:
        key = without_locale(url).rstrip("/")
        if key not in seen and len(ordered) < budget:
            seen.add(key)
            ordered.append((kind, url))

    for round_number in range(max(KIND_CAP.values())):
        for kind in KIND_ORDER:
            urls = ranked.get(kind, [])
            if round_number < min(KIND_CAP[kind], len(urls)):
                take(kind, urls[round_number])
    for kind in KIND_ORDER:
        for url in ranked.get(kind, [])[KIND_CAP[kind]:KIND_CAP[kind] + OVERFLOW_CAP]:
            take(kind, url)
    return ordered


_CHILD_FIRST = re.compile(r"page|main|company|about|team|static|general|root", re.I)
_CHILD_NEXT = re.compile(r"press|news|announc|career", re.I)
_CHILD_LATE = re.compile(r"blog|post|article|resource", re.I)
_CHILD_LAST = re.compile(r"video|image|event|webinar|glossary|tag|author|customer|case|store|location|product|job",
                         re.I)


def order_child_sitemaps(urls: list[str]) -> list[str]:
    """A large site splits its map; read the parts that list company pages
    first and never the translated ones."""
    def rank(url: str) -> int:
        name = urlparse(url).path.rsplit("/", 1)[-1]
        if _CHILD_FIRST.search(name) and not _CHILD_LAST.search(name):
            return 0
        if _CHILD_NEXT.search(name):
            return 1
        if _CHILD_LATE.search(name):
            return 2
        return 3 if not _CHILD_LAST.search(name) else 4

    def translated(url: str) -> bool:
        path = urlparse(url).path
        if locale_of(url) and not locale_of(url).lower().startswith("en"):
            return True
        tag = re.search(r"[-_/]([a-z]{2})(?:-[a-z]{2})?\.xml$", path, re.I)
        return bool(tag and tag.group(1).lower() in _LANGUAGES)

    return sorted((u for u in urls if not translated(u)), key=rank)
