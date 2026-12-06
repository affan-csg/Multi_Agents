"""Telling individual job links apart from the rest of a careers site.

A careers page links to menus, culture stories and category filters as well
as jobs. Only a URL that identifies one job (an id, or a slug naming a role)
is a candidate, and a candidate is not a verified opening until its own page
has been read.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

from .nav_labels import is_navigation_label, normalize_label

_JOB_SEGMENTS = {"careers", "career", "jobs", "job", "openings", "opening", "positions", "position",
                 "roles", "role", "vacancies", "vacancy", "opportunities", "job-openings", "open-roles",
                 "open-positions"}
_INDEX_SLUGS = _JOB_SEGMENTS | {
    "all-jobs", "view-jobs", "current-openings", "search", "search-jobs", "job-search", "apply", "all",
    "job-listings", "listings", "internships", "students", "university", "early-careers", "benefits",
    "culture", "teams", "team", "life", "about", "locations", "faq", "stories", "values", "perks",
}
_ID_QUERY = ("gh_jid", "jobid", "job_id", "jid", "ashby_jid", "lever_id")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_NUMERIC_ID = re.compile(r"(?<!\d)(?!(?:19|20)\d\d(?!\d))\d{4,}(?!\d)")
_ROLE_NOUN = re.compile(
    r"\b(engineer|developer|manager|director|analyst|scientist|architect|designer|specialist|"
    r"consultant|representative|executive|lead|recruiter|coordinator|administrator|associate|intern|"
    r"officer|technician|writer|counsel|accountant|strategist|researcher|programmer|president|"
    r"controller|partner manager|advocate)\b", re.I)
_GENERIC_TEXT = re.compile(
    r"^(apply( now| here)?|view( job| role| position| details| opening)?|see (job|role|details)|"
    r"learn more|read more|details|more|open|job description)?\W*$", re.I)
_LISTING_HREF = re.compile(
    r"(open[-_]?(roles|positions|jobs)|job[-_]?(listings?|openings?|search)|current[-_]?openings|"
    r"all[-_]?jobs|view[-_]?jobs|search[-_]?jobs|/openings/?$)", re.I)
_LISTING_TEXT = re.compile(
    r"^(view|see|browse|explore|find)?\s*(all\s*)?(our\s*)?(open|current)?\s*(roles|positions|jobs|openings)\b", re.I)


@dataclass(frozen=True)
class Anchor:
    url: str
    texts: tuple[str, ...]

    @property
    def text(self) -> str:
        return " ".join(self.texts)


class _Anchors(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.found: list[Anchor] = []
        self._href: Optional[str] = None
        self._texts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._close()
            self._href = dict(attrs).get("href")

    def handle_data(self, data):
        if self._href is not None and data.strip():
            self._texts.append(re.sub(r"\s+", " ", data).strip())

    def handle_endtag(self, tag):
        if tag == "a":
            self._close()

    def _close(self):
        if self._href and not self._href.startswith(("mailto:", "tel:", "javascript:", "#")):
            url = urljoin(self.base_url, html.unescape(self._href.strip()))
            self.found.append(Anchor(url.split("#")[0], tuple(self._texts)))
        self._href, self._texts = None, []


def anchors(base_url: str, body: str) -> list[Anchor]:
    parser = _Anchors(base_url)
    parser.feed(body or "")
    parser.close()
    parser._close()
    return parser.found


def _slug_words(slug: str) -> str:
    return re.sub(r"[-_+]+", " ", slug).strip()


def title_from(anchor: Anchor) -> str:
    """The job title the page itself shows for this link, if it shows one."""
    for text in anchor.texts:
        if not _GENERIC_TEXT.match(text) and not is_navigation_label(text) and len(text) <= 160:
            return text
    path = urlparse(anchor.url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    slug = _UUID.sub(" ", slug)
    words = re.sub(r"\d{4,}", " ", _slug_words(slug)).strip()
    return words.title() if _ROLE_NOUN.search(words) and len(words.split()) >= 2 else ""


def is_job_link(anchor: Anchor) -> bool:
    """True when the URL identifies one specific job."""
    parts = urlparse(anchor.url)
    segments = [s for s in parts.path.lower().split("/") if s]
    query = {k.lower(): v for k, v in parse_qs(parts.query).items()}
    if any(query.get(key) for key in _ID_QUERY):
        return True
    if len(segments) < 2 or not any(s in _JOB_SEGMENTS for s in segments[:-1]):
        return False
    slug = segments[-1]
    if slug in _INDEX_SLUGS:
        return False
    title = next((t for t in anchor.texts if not _GENERIC_TEXT.match(t)), "")
    if title and is_navigation_label(title):
        return False
    if _UUID.search(slug) or _NUMERIC_ID.search(slug):
        return True
    words = _slug_words(slug)
    if len(words.split()) >= 2 and _ROLE_NOUN.search(words):
        return True
    return bool(len(title.split()) >= 2 and _ROLE_NOUN.search(title))


def is_listing_link(anchor: Anchor) -> bool:
    """A link from a careers landing page to the page that lists the jobs."""
    if is_job_link(anchor):
        return False
    if _LISTING_HREF.search(urlparse(anchor.url).path):
        return True
    return bool(anchor.texts and _LISTING_TEXT.match(normalize_label(anchor.text)))


_CLOSED = re.compile(
    r"no longer (accepting applications|available|open)|"
    r"(position|job|role) (has been |is )?(filled|closed)|job (posting )?(was )?not found", re.I)
_DROP = re.compile(r"<(script|style|noscript|svg|nav|header|footer|aside)\b[^>]*>.*?</\1>", re.I | re.S)
_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.I | re.S)
_TAGS = re.compile(r"<[^>]+>")
_APPLY = re.compile(
    r"<(?:a|button)\b[^>]*>(?:\s|<[^>]+>)*apply\b|<input\b[^>]+type=[\"']file[\"']|"
    r"<form\b[^>]+(?:apply|application)", re.I)


def _plain(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAGS.sub(" ", fragment))).strip()


@dataclass(frozen=True)
class DetailPage:
    state: str            # 'open' | 'closed' | 'unconfirmed'
    title: str = ""
    description: str = ""


def read_detail_page(body: str, listed_title: str) -> DetailPage:
    """What a job's own page shows. 'open' needs a matching heading and a way to apply."""
    visible = _plain(_DROP.sub(" ", body or ""))
    heading = next((_plain(m.group(1)) for m in _H1.finditer(body or "") if _plain(m.group(1))), "")
    if _CLOSED.search(visible):
        return DetailPage("closed", heading)
    wanted, shown = normalize_label(listed_title), normalize_label(heading)
    same = bool(shown) and not is_navigation_label(heading) and (
        not wanted or shown in wanted or wanted.startswith(shown))
    if same and _APPLY.search(body or "") and (wanted or _ROLE_NOUN.search(heading)):
        return DetailPage("open", heading, visible[:6000])
    return DetailPage("unconfirmed", heading)
