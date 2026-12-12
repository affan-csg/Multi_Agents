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
# Identifiers other systems use, trusted only on a path that is itself about jobs.
_PATH_ID_QUERY = ("id", "job", "jobid", "position", "positionid", "req", "reqid", "requisition",
                  "requisitionid", "opening", "posting", "postingid", "vacancy", "vacancyid", "opportunityid")
# Pages that search or list jobs: an identifier in their query filters, it does not name one job.
_SEARCH_PAGES = {"search", "search-jobs", "job-search", "all-jobs", "view-jobs", "listings", "all", "results"}
# One page that describes every job, each reached by its own fragment.
_DESCRIPTION_PAGES = {"job-descriptions", "job-description", "job-details", "job-detail", "job-posting",
                      "job-postings", "position-descriptions", "position-description", "role-descriptions",
                      "vacancy-details", "jobdescriptions", "job_descriptions"}
# A system's own page for one job (Taleo's "jobdetail.ftl?job=123", "viewjob.aspx?id=9").
_DETAIL_PAGE = re.compile(
    r"^(?:job|opportunity|position|posting|requisition|opening|vacancy)[-_]?(?:detail|details|view|description)s?"
    r"(?:\.\w+)?$|^view[-_]?(?:job|position|opening)(?:\.\w+)?$", re.I)
# What a posted job title ends in. Broader than _ROLE_NOUN: it is applied to text a
# careers page shows under an "open positions" heading, not to a bare URL slug.
_TITLE_NOUN = re.compile(
    r"\b(engineer|developer|manager|director|analyst|scientist|architect|designer|specialist|consultant|"
    r"representative|executive|lead|recruiter|coordinator|administrator|associate|intern|internship|officer|"
    r"technician|writer|counsel|accountant|strategist|researcher|programmer|president|controller|advocate|"
    r"assistant|supervisor|operator|driver|clerk|teller|advisor|adviser|agent|producer|planner|buyer|"
    r"estimator|inspector|mechanic|pharmacist|therapist|physician|nurse|attorney|paralegal|instructor|"
    r"teacher|professor|tester|vp|practitioner|counselor|"
    r"trainer|auditor|underwriter|adjuster|broker|dispatcher|editor|marketer|generalist|"
    r"evangelist|sdr|bdr|sre|devops|technologist|machinist|welder|electrician|cashier|barista|chef|cook)\b",
    re.I)
# Text that names a page or a programme, not a job: "Become a Partner", "Staff Directory",
# "Partner With Us", "Chief Executive Officer" (a leader, shown on a team page).
_NOT_A_JOB = re.compile(
    r"^(?:become|meet|our|about|why|learn|how|contact|life|culture|benefits)\b|"
    r"\b(?:directory|partner with|partner programs?|partners|become a partner|about us|stories)\b|"
    r"^chief executive officer$", re.I)
# A heading over a list of open jobs.
_POSITIONS_HEADING = re.compile(
    r"^(?:our |all |current |latest |featured |view )?(?:available |open |current |latest |featured |all )?"
    r"(?:job |career )?(?:positions?|openings?|roles?|jobs?|vacancies|opportunities)(?: at \w.*)?$"
    r"|^we(?:'|’)?re hiring\b|^now hiring\b|^career opportunities\b", re.I)
# A page saying, in so many words, that there is nothing open.
_NO_OPENINGS = re.compile(
    r"\b(?:no (?:current |open |available )?(?:job )?(?:openings|positions|vacancies|jobs|roles)|"
    r"(?:there are )?no open (?:jobs|positions|roles)|not (?:currently )?(?:hiring|accepting applications)|"
    r"don'?t have any open)\b", re.I)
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
    # One page may hold several jobs, each reached by its own "#section" link
    # ("/job-descriptions/#spm"). The page is fetched without it, but the fragment
    # is part of which job the link is.
    fragment: str = ""

    @property
    def text(self) -> str:
        return " ".join(self.texts)

    @property
    def key(self) -> str:
        return f"{self.url}#{self.fragment}" if self.fragment else self.url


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
            base, _, fragment = url.partition("#")
            self.found.append(Anchor(base, tuple(self._texts), fragment))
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


def looks_like_job_title(text: str) -> bool:
    """Text that reads as the name of a job: a short phrase ending in a role noun.

    Used for what a careers page shows under an "open positions" heading, where
    the link itself may carry no id and no conventional path."""
    text = re.sub(r"\s+", " ", text or "").strip()
    words = text.split()
    if not 1 <= len(words) <= 12 or len(text) > 120 or text.endswith((".", "!", "?", ":")):
        return False
    if _GENERIC_TEXT.match(text) or is_navigation_label(text) or _NOT_A_JOB.search(text):
        return False
    return bool(_TITLE_NOUN.search(text))


def is_job_link(anchor: Anchor) -> bool:
    """True when the URL, or the link together with its text, identifies one specific job."""
    parts = urlparse(anchor.url)
    segments = [s for s in parts.path.lower().split("/") if s]
    query = {k.lower(): v for k, v in parse_qs(parts.query).items()}
    if any(query.get(key) for key in _ID_QUERY):
        return True
    title = next((t for t in anchor.texts if not _GENERIC_TEXT.match(t)), "")
    # A page that describes the jobs, each reached by its own "#fragment", or a
    # system's own detail page (jobdetail.ftl?job=123).
    if segments and (segments[-1] in _DESCRIPTION_PAGES or _DETAIL_PAGE.match(segments[-1])):
        has_id = any(query.get(key) for key in _PATH_ID_QUERY)
        if anchor.fragment or has_id or looks_like_job_title(title):
            return not is_navigation_label(title) if title else bool(anchor.fragment or has_id)
    # An identifier names one job: it has a digit in it. "?job=remote" filters a list.
    if (any(s in _JOB_SEGMENTS for s in segments) and segments[-1] not in _SEARCH_PAGES
            and any(re.search(r"\d", v) for key in _PATH_ID_QUERY for v in query.get(key, []))):
        return True
    # iCIMS and similar end a job's address with "/job": /jobs/1234/senior-engineer/job
    if len(segments) >= 3 and segments[-1] == "job":
        segments = segments[:-1]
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


def has_apply_control(body: str) -> bool:
    """The page offers a way to apply: an Apply link or button, a CV upload or an application form."""
    return bool(_APPLY.search(body or ""))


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


# --------------------------------------------------------------------------
# what a careers page lists under an "open positions" heading
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SectionEntry:
    title: str
    anchor: Optional[Anchor] = None      # None for a title shown without a link


_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.I | re.S)
_LIST_ITEM = re.compile(r"<li\b[^>]*>(.*?)</li>", re.I | re.S)


def _heading_text(fragment: str) -> str:
    return _plain(fragment)


def section_entries(base_url: str, body: str) -> tuple[list[SectionEntry], bool]:
    """Jobs a page lists under a heading such as "Available Positions", and
    whether that section says in so many words that nothing is open.

    The heading is what makes a bare "Senior Product Manager" button a job and
    not a team page: text outside such a section is judged by its address alone.
    A section runs to the next heading of the same or a higher level."""
    cleaned = _DROP.sub(" ", body or "")
    headings = list(_HEADING.finditer(cleaned))
    entries: list[SectionEntry] = []
    seen: set[str] = set()
    states_none = False
    for index, match in enumerate(headings):
        text = _heading_text(match.group(2))
        if not text or len(text.split()) > 8 or not _POSITIONS_HEADING.match(text):
            continue
        level = int(match.group(1))
        end = len(cleaned)
        for later in headings[index + 1:]:
            if int(later.group(1)) <= level:
                end = later.start()
                break
        section = cleaned[match.end():end]
        if _NO_OPENINGS.search(_plain(section)):
            states_none = True
        for anchor in anchors(base_url, section):
            title = title_from(anchor)
            if looks_like_job_title(title) and anchor.key not in seen:
                seen.add(anchor.key)
                entries.append(SectionEntry(title, anchor))
        # Sub-headings and list items that name a job but are not links.
        names = [_heading_text(h.group(2)) for h in _HEADING.finditer(section)]
        names += [_plain(i.group(1)) for i in _LIST_ITEM.finditer(section)]
        for name in names:
            norm = normalize_label(name)
            if looks_like_job_title(name) and norm not in seen:
                seen.add(norm)
                entries.append(SectionEntry(name))
    # Titles shown both as a link and as text are one job.
    linked = {normalize_label(e.title) for e in entries if e.anchor}
    entries = [e for e in entries if e.anchor or normalize_label(e.title) not in linked]
    return entries, states_none and not entries


# Systems that host a company's careers pages on their own address. A link to one
# from the company's own careers page is the company saying where its jobs are.
EXTERNAL_BOARD_HOSTS = (
    "ukg.net", "ultipro.com", "ultipro.ca", "icims.com", "taleo.net", "jobvite.com", "paylocity.com",
    "paycomonline.net", "paycor.com", "adp.com", "myworkdayjobs.com", "oraclecloud.com",
    "successfactors.com", "successfactors.eu", "smartrecruiters.com", "greenhouse.io", "lever.co",
    "ashbyhq.com", "workable.com", "bamboohr.com", "breezy.hr", "recruitee.com", "applytojob.com",
    "jazz.co", "teamtailor.com", "pinpointhq.com", "rippling.com", "dayforcehcm.com", "ripplehire.com",
    "comeet.co", "personio.com", "personio.de", "join.com", "trakstar.com", "hirebridge.com",
    "applicantpro.com", "isolvedhire.com", "recruiterbox.com", "talentreef.com", "careerplug.com",
    "hrmdirect.com", "peopleadmin.com", "governmentjobs.com", "csod.com", "avature.net", "phenompeople.com",
    "eightfold.ai", "cats.ninja", "catsone.com", "jobs.ashbyhq.com",
)


# Host labels a vendor uses for its shared board service; the customer is named in the path.
_SHARED_LABELS = {"www", "jobs", "job-boards", "boards", "apply", "careers", "recruiting", "recruiting2",
                  "workforcenow", "secure", "hire", "app", "ats", "my", "external", "career", "job"}
# The vendor's own marketing pages: a link to one is not a link to any customer's board.
_VENDOR_PAGES = {"pricing", "product", "products", "solutions", "customers", "customer", "blog", "about",
                 "resources", "demo", "request-demo", "contact", "company", "partners", "careers", "career",
                 "platform", "features", "integrations", "login", "signin", "sign-in", "signup", "legal",
                 "privacy", "terms", "press", "news", "support", "help", "docs", "developers", "embed",
                 "apply"}
# A path segment that holds customers' boards rather than naming one.
_CONTAINER_SEGMENTS = {"careers", "career", "jobs", "job", "companies", "company", "en", "us", "en-us"}
_TENANT_QUERY = ("for", "clientkey", "company", "companyid", "c", "ccid", "org", "tenant")


def board_scope(url: str) -> Optional[str]:
    """Whose board an address on a hosted job system is, or None if it names no one.

    Many companies share one host (``jobs.lever.co/acme``, ``boards.greenhouse.io/globex``):
    the customer is the first path segment, so a link to one company's board says
    nothing about another's. Where the host itself is the customer
    (``acme.bamboohr.com``) the host is the scope. A vendor's own homepage or marketing
    page, which a "Powered by" footer links, names no one."""
    parts = urlparse(url or "")
    host = (parts.hostname or "").lower()
    vendor = next((d for d in EXTERNAL_BOARD_HOSTS if host == d or host.endswith(f".{d}")), None)
    if vendor is None:
        return None
    prefix = [label for label in host[: -len(vendor)].rstrip(".").split(".") if label]
    if any(label not in _SHARED_LABELS for label in prefix):
        return host                        # the customer is in the host name
    query = {k.lower(): v for k, v in parse_qs(parts.query).items()}
    tenant = next((query[k][0] for k in _TENANT_QUERY if query.get(k) and query[k][0]), "")
    segments = [s for s in parts.path.lower().split("/") if s]
    if tenant:
        return f"{host}?{tenant.lower()}"
    # "/careers/acme", "/companies/acme", "/en/acme": the container is not the customer.
    while segments and segments[0] in _CONTAINER_SEGMENTS:
        segments = segments[1:]
    if not segments or segments[0] in _VENDOR_PAGES:
        return None
    return f"{host}/{segments[0]}"


def is_external_board_host(url: str) -> bool:
    """A hosted job board of one particular company (not the vendor's own site)."""
    return board_scope(url) is not None


# --------------------------------------------------------------------------
# structured data
# --------------------------------------------------------------------------

_JSONLD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
_JSONLD_CHILDREN = ("@graph", "itemListElement", "item", "mainEntity", "mainEntityOfPage", "hasPart")


def jsonld_jobs(body: str) -> list[dict]:
    """Every schema.org JobPosting a page declares, wherever it is nested.

    Career sites publish them bare, in a list, under ``@graph`` or as the items of
    an ``ItemList``. A block that is not valid JSON is skipped, never raised."""
    import json

    found: list[dict] = []

    def walk(node: object, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, list):
            for child in node:
                walk(child, depth + 1)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if any(isinstance(k, str) and k.rsplit("/", 1)[-1] == "JobPosting" for k in kinds):
            found.append(node)
        for key in _JSONLD_CHILDREN:
            if key in node:
                walk(node[key], depth + 1)

    for match in _JSONLD_RE.finditer(body or ""):
        try:
            walk(json.loads(html.unescape(match.group(1).strip())))
        except (ValueError, RecursionError):
            continue
    return found


def page_titles(base_url: str, body: str) -> list[str]:
    """Every job title a page shows: structured data, an open-positions section,
    and links, headings and list items whose text reads as a job's name."""
    titles: list[str] = []
    for item in jsonld_jobs(body):
        if item.get("title"):
            titles.append(str(item["title"]))
    entries, _ = section_entries(base_url, body)
    titles += [e.title for e in entries]
    cleaned = _DROP.sub(" ", body or "")
    titles += [t for t in (title_from(a) for a in anchors(base_url, cleaned)) if looks_like_job_title(t)]
    titles += [t for t in (_heading_text(m.group(2)) for m in _HEADING.finditer(cleaned)) if looks_like_job_title(t)]
    titles += [t for t in (_plain(m.group(1)) for m in _LIST_ITEM.finditer(cleaned)) if looks_like_job_title(t)]
    return list(dict.fromkeys(titles))
