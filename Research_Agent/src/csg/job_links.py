"""Telling individual job links apart from the rest of a careers site.

A careers page links to menus, culture stories and category filters as well
as jobs. Only a URL that identifies one job (an id, or a slug naming a role)
is a candidate, and a candidate is not a verified opening until its own page
has been read.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import parse_qs
from .urls import safe_urljoin as urljoin

from .http import safe_urlparse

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
            try:
                url = urljoin(self.base_url, html.unescape(self._href.strip()))
            except ValueError:
                # A malformed href (e.g. an unbalanced "[" that urljoin reads as
                # an IPv6 authority) must not crash a whole careers-page read:
                # it is not a usable job link, so drop it.
                url = ""
            if url:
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
    path = safe_urlparse(anchor.url).path.rstrip("/")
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
    parts = safe_urlparse(anchor.url)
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
    if _LISTING_HREF.search(safe_urlparse(anchor.url).path):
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
    location: Optional[str] = None     # only when the page states it plainly next to the title (see detail_location)


def read_detail_page(body: str, listed_title: str) -> DetailPage:
    """What a job's own page shows. 'open' needs a matching heading and a way to apply."""
    visible = _plain(_DROP.sub(" ", body or ""))
    heading_match = next((m for m in _H1.finditer(body or "") if _plain(m.group(1))), None)
    heading = _plain(heading_match.group(1)) if heading_match else ""
    if _CLOSED.search(visible):
        return DetailPage("closed", heading)
    wanted, shown = normalize_label(listed_title), normalize_label(heading)
    same = bool(shown) and not is_navigation_label(heading) and (
        not wanted or shown in wanted or wanted.startswith(shown))
    if same and _APPLY.search(body or "") and (wanted or _ROLE_NOUN.search(heading)):
        return DetailPage("open", heading, visible[:6000], detail_location(body, heading_match.end()))
    return DetailPage("unconfirmed", heading)


# --------------------------------------------------------------------------
# where a job is, when its own page says so plainly
# --------------------------------------------------------------------------

_EMPLOYMENT = re.compile(
    r"^(?:full[- ]?time|part[- ]?time|contract(?:or)?|temporary|temp|permanent|freelance|internship|intern|"
    r"seasonal|per diem)(?:\s+(?:employee|position|role))?$", re.I)
_WORK_MODES = frozenset({"remote", "hybrid", "on-site", "onsite", "on site", "in office", "in-office"})
_LOCATION_LABEL = re.compile(r"^(?:job |work |office )?locations?\s*:?\s*(.*)$", re.I)
_SEPARATOR = re.compile(r"\s*[·•|‧⋅]\s*")
_NOT_A_PLACE = re.compile(
    r"\b(?:posted|apply|ago|salary|benefits?|responsibilit|requirements?|about|description|overview|"
    r"experience|equal opportunity|http|www)\b|[@$]|\d{5,}", re.I)
_ABBREVIATED = re.compile(r"(?:\b[A-Z]\.){2,}$")
_TAG_SPLIT = re.compile(r"<[^>]+>")
_SKIPPED_BLOCKS = re.compile(r"<(script|style|noscript|svg)\b[^>]*>.*?</\1>", re.I | re.S)
_NODES_AFTER_HEADING = 14
_CHARS_AFTER_HEADING = 2500


def _clean_place(text: str) -> Optional[str]:
    """A phrase that reads as a place or a work mode, else None. Short, no sentence, no job words."""
    text = re.sub(r"\s+", " ", text or "").strip(" \t,;:-–—")
    words = text.split()
    if not text or len(text) > 80 or len(words) > 8:
        return None
    if text.endswith((".", "!", "?")) and not _ABBREVIATED.search(text):
        return None
    if (_NOT_A_PLACE.search(text) or _EMPLOYMENT.match(text) or _TITLE_NOUN.search(text)
            or is_navigation_label(text) or _GENERIC_TEXT.match(text)):
        return None
    return text


# What counts as a place. A location is stored only when the text is a country, a US state or a work mode
# on its own, or a comma-separated place that ends in one ("Austin, TX", "São Paulo, Brazil"). Anything
# else printed beside a title (a department, a team, a level, a city with nothing to place it) is left out.
_COUNTRIES = frozenset("""
afghanistan albania algeria andorra angola argentina armenia aruba australia austria azerbaijan bahamas bahrain
bangladesh barbados belarus belgium belize benin bermuda bhutan bolivia bosnia botswana brazil brunei bulgaria
burundi cambodia cameroon canada chad chile china colombia comoros congo croatia cuba curacao cyprus
czechia denmark djibouti dominica ecuador egypt eritrea estonia eswatini ethiopia fiji finland france gabon gambia
georgia germany ghana greece greenland grenada guam guatemala guinea guyana haiti honduras hungary iceland india
indonesia iran iraq ireland israel italy jamaica japan jordan kazakhstan kenya kiribati kosovo kuwait kyrgyzstan
laos latvia lebanon lesotho liberia libya liechtenstein lithuania luxembourg macau macedonia madagascar malawi
malaysia maldives mali malta mauritania mauritius mexico moldova monaco mongolia montenegro morocco mozambique
myanmar namibia nepal netherlands nicaragua niger nigeria norway oman pakistan palestine panama paraguay peru
philippines poland portugal qatar romania russia rwanda samoa senegal serbia seychelles singapore slovakia
slovenia somalia spain sudan suriname sweden switzerland syria taiwan tajikistan tanzania thailand togo tonga
tunisia turkey turkiye turkmenistan uganda ukraine uruguay uzbekistan vanuatu venezuela vietnam yemen zambia
zimbabwe
""".split()) | {
    "united states", "united states of america", "usa", "us", "u.s.", "u.s.a.", "united kingdom", "uk", "u.k.",
    "great britain", "england", "scotland", "wales", "northern ireland", "united arab emirates", "uae",
    "saudi arabia", "south africa", "south korea", "korea", "north macedonia", "new zealand", "costa rica",
    "el salvador", "dominican republic", "puerto rico", "burkina faso", "sri lanka", "hong kong", "czech republic", "ivory coast",
    "cote d'ivoire", "cape verde", "trinidad and tobago", "bosnia and herzegovina", "papua new guinea",
    "sierra leone", "south sudan", "saint lucia", "democratic republic of the congo",
}
_US_STATE_NAMES = frozenset("""
alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois
indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri
montana nebraska nevada ohio oklahoma oregon pennsylvania tennessee texas utah vermont virginia washington
wisconsin wyoming
""".split()) | {"new york", "new jersey", "new hampshire", "new mexico", "north carolina", "north dakota",
                "south carolina", "south dakota", "rhode island", "west virginia", "district of columbia"}
# Regions that end a comma-separated place ("Toronto, Ontario") but are not enough alone.
_REGION_NAMES = frozenset({
    "ontario", "quebec", "british columbia", "alberta", "manitoba", "saskatchewan", "nova scotia",
    "new brunswick", "newfoundland and labrador", "prince edward island", "new south wales", "victoria",
    "queensland", "tasmania", "western australia", "south australia", "northern territory",
    "australian capital territory"})
# Two letters (or three) as printed in capitals: a US state, a Canadian province, an Australian state.
_REGION_CODES = frozenset("""
AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA
RI SC SD TN TX UT VT VA WA WV WI WY DC PR ON QC BC AB MB SK NS NB NL PE NSW VIC QLD TAS ACT
""".split())
# Words that name a department, a team, a level or a kind of job, never a place.
_NON_PLACE_WORDS = re.compile(
    r"\b(?:engineering|sales|marketing|product|design|data|finance|operations?|support|legal|people|hr|"
    r"human resources|talent|recruiting|recruitment|customer|security|platform|infrastructure|growth|"
    r"revenue|business|development|research|science|analytics|quality|qa|it|devops|team|teams|department|"
    r"group|division|level|senior|junior|staff|principal|head|chief|intern|graduate|entry|mid|executive|"
    r"technology|software|hardware|general|administration|procurement|accounting|partnerships?|"
    r"communications|brand|content|strategy|enablement|services|solutions|series)\b", re.I)
_PLACE_PART = re.compile(r"^[^\W\d_][\w.'’\- ]{0,28}$", re.U)
_MODE_PLUS_PLACE = re.compile(
    r"^(?P<mode>remote|hybrid|on-?site)\s*(?:[-–—:/,]|\()\s*(?P<place>[^()]+?)\s*\)?$", re.I)
_PLACE_PLUS_MODE = re.compile(r"^(?P<place>[^()]+?)\s*\(\s*(?P<mode>remote|hybrid|on-?site)\s*\)$", re.I)


def _fold(text: str) -> str:
    """Lower case without accents, so "Türkiye" and "México" are found."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().strip(" .") if text else ""


def _is_country_or_state(token: str) -> bool:
    folded = _fold(token)
    return folded in _COUNTRIES or folded in _US_STATE_NAMES or token.strip().lower() in _COUNTRIES


def _ends_a_place(token: str) -> bool:
    """A country, a state or province, or a two or three letter code printed in capitals."""
    token = token.strip()
    return (_is_country_or_state(token) or _fold(token) in _REGION_NAMES or token in _REGION_CODES)


def _comma_place(text: str) -> bool:
    parts = [part.strip() for part in text.split(",")]
    if not 2 <= len(parts) <= 4 or not all(parts):
        return False
    if not all(_PLACE_PART.match(part) and len(part.split()) <= 4 for part in parts):
        return False
    if any(_NON_PLACE_WORDS.search(part) for part in parts):
        return False
    if parts[0].lower() in _WORK_MODES:             # "Remote, US"
        return all(_ends_a_place(part) for part in parts[1:])
    return _ends_a_place(parts[-1])


def _stated_place(text: str) -> Optional[str]:
    """The text if it is plainly a place or a work mode, else None (a location is never guessed).

    Accepted: a work mode ("Remote"); a single country or US state ("Vietnam", "Texas"); a work mode
    with a place ("Remote - US", "Remote (Canada)", "Austin, TX (Hybrid)"); and a comma-separated place
    that ends in a country, state or province ("Austin, TX", "São Paulo, Brazil"). A department, a team,
    a level, a job title or a bare city is refused."""
    cleaned = _clean_place(text)
    if cleaned is None:
        return None
    if cleaned.lower() in _WORK_MODES:
        return cleaned
    if _NON_PLACE_WORDS.search(cleaned):
        return None
    if "," not in cleaned and _is_country_or_state(cleaned):
        return cleaned
    mode = _MODE_PLUS_PLACE.match(cleaned) or _PLACE_PLUS_MODE.match(cleaned)
    if mode:
        inner = mode.group("place").strip()
        if _is_country_or_state(inner) or _comma_place(inner):
            return cleaned
        return None
    return cleaned if _comma_place(cleaned) else None


def detail_location(body: str, heading_end: int) -> Optional[str]:
    """The location a job's own page states next to its title, or None.

    Two plain forms are read, both only just after the page's heading: a labelled field
    ("Location: Austin, TX") and the line most careers pages print under the title, a place
    followed by the kind of employment ("Vietnam · Full-time", "Remote | Contract"). A place
    printed with a department ("Engineering · Austin · Full-time"), prose, a salary or a date is
    not read, and two forms that disagree give nothing: a location is never guessed."""
    chunk = _SKIPPED_BLOCKS.sub(" ", (body or "")[heading_end:heading_end + _CHARS_AFTER_HEADING * 2])
    nodes = [re.sub(r"\s+", " ", html.unescape(t)).strip() for t in _TAG_SPLIT.split(chunk[:_CHARS_AFTER_HEADING * 2])]
    nodes = [n for n in nodes if n][:_NODES_AFTER_HEADING]
    found: list[str] = []
    labels: set[int] = set()            # nodes that are a location field (its label, or the value under it)

    for index, node in enumerate(nodes):
        label = _LOCATION_LABEL.match(node) if len(node) <= 100 else None
        if label:
            labels.add(index)
            value = label.group(1).strip()
            if not value and index + 1 < len(nodes):
                value = nodes[index + 1]
                labels.add(index + 1)
            for part in (v for v in value.split(";") if v.strip()):
                place = _stated_place(part)          # the same test as a place printed under the title
                if place and place.lower() not in (p.lower() for p in found):
                    found.append(place)
    labelled = "; ".join(found[:4]) or None

    tokens = [part for index, node in enumerate(nodes[:6]) if index not in labels
              for part in _SEPARATOR.split(node) if part.strip()][:8]
    printed: Optional[str] = None
    for k in range(1, min(4, len(tokens))):
        if not _EMPLOYMENT.match(tokens[k]):
            continue
        if k == 1:
            printed = _stated_place(tokens[0])
        elif k == 2 and tokens[1].lower() in _WORK_MODES:
            place = _stated_place(tokens[0])
            printed = f"{place} ({tokens[1]})" if place and place.lower() not in _WORK_MODES else place
        elif k == 2 and tokens[0].lower() in _WORK_MODES:
            place = _stated_place(tokens[1])
            printed = f"{place} ({tokens[0]})" if place and place.lower() not in _WORK_MODES else place
        break

    if labelled and printed and labelled.lower() != printed.lower() and printed.lower() not in labelled.lower():
        return None            # two readings that disagree: say nothing
    return labelled or printed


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
    "comeet.co", "comeet.com", "recruitingbypaycor.com", "personio.com", "personio.de", "join.com",
    "trakstar.com", "hirebridge.com",
    "applicantpro.com", "isolvedhire.com", "recruiterbox.com", "talentreef.com", "careerplug.com",
    "hrmdirect.com", "peopleadmin.com", "governmentjobs.com", "csod.com", "avature.net", "phenompeople.com",
    "eightfold.ai", "cats.ninja", "catsone.com", "jobs.ashbyhq.com", "trinethire.com", "jobs.gem.com",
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
_TENANT_QUERY = ("for", "clientkey", "clientid", "company", "companyid", "c", "ccid", "org", "tenant")


def board_scope(url: str) -> Optional[str]:
    """Whose board an address on a hosted job system is, or None if it names no one.

    Many companies share one host (``jobs.lever.co/acme``, ``boards.greenhouse.io/globex``):
    the customer is the first path segment, so a link to one company's board says
    nothing about another's. Where the host itself is the customer
    (``acme.bamboohr.com``) the host is the scope. A vendor's own homepage or marketing
    page, which a "Powered by" footer links, names no one."""
    parts = safe_urlparse(url or "")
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


@dataclass(frozen=True)
class PageJob:
    """A job a page shows. ``anchor`` is its own link when the page links one that identifies one job;
    ``structured`` is the page's JSON-LD record of it."""
    title: str
    anchor: Optional[Anchor] = None
    structured: Optional[dict] = None


def page_jobs(base_url: str, body: str) -> list[PageJob]:
    """Every job a page shows, each with its own link when the page gives one.

    A title is also read from structured data, an open-positions section, and links, headings and
    list items whose text reads as a job's name. The richest record of a job is kept: structured
    data, then a link that identifies one job, then a bare title. Two jobs with one title and two
    different job links stay two."""
    found: list[PageJob] = []

    def add(job: PageJob) -> None:
        key = normalize_label(job.title)
        same = [i for i, old in enumerate(found) if normalize_label(old.title) == key]
        if job.anchor is not None:
            for i in same:
                old = found[i]
                if old.anchor is None:             # a title shown bare, now with its own link
                    found[i] = PageJob(old.title, job.anchor, old.structured or job.structured)
                    return
                if old.anchor.key == job.anchor.key:
                    return
            found.append(job)                      # a different link: another job with the same title
            return
        if same:                                   # a bare repeat adds nothing but structured data
            old = found[same[0]]
            if job.structured is not None and old.structured is None:
                found[same[0]] = PageJob(old.title, old.anchor, job.structured)
            return
        found.append(job)

    for item in jsonld_jobs(body):
        if item.get("title"):
            add(PageJob(str(item["title"]), structured=item))
    entries, _ = section_entries(base_url, body)
    cleaned = _DROP.sub(" ", body or "")
    for entry in entries:
        add(PageJob(entry.title, entry.anchor if entry.anchor is not None and is_job_link(entry.anchor) else None))
    for anchor in anchors(base_url, cleaned):
        title = title_from(anchor)
        if looks_like_job_title(title):
            add(PageJob(title, anchor if is_job_link(anchor) else None))
    for match in _HEADING.finditer(cleaned):
        title = _heading_text(match.group(2))
        if looks_like_job_title(title):
            add(PageJob(title))
    for match in _LIST_ITEM.finditer(cleaned):
        title = _plain(match.group(1))
        if looks_like_job_title(title):
            add(PageJob(title))
    return found


def page_titles(base_url: str, body: str) -> list[str]:
    """Every job title a page shows: structured data, an open-positions section,
    and links, headings and list items whose text reads as a job's name."""
    return list(dict.fromkeys(job.title for job in page_jobs(base_url, body)))
