"""ATS detection and req fetching.

Nineteen providers: greenhouse, lever, ashby, workday, smartrecruiters,
workable, bamboohr, rippling, oracle, ukg, recruitee, breezy, adp, gem, jazzhr, trinet, pinpoint, applicantpro, paylocity. Adding a new one means: a provider module with
verify()/fetch(), an entry in ADAPTERS, a BOARD_LINK_PATTERNS regex (if it
has a stable board URL to recognize in HTML), and PROBEABLE_PROVIDERS only
if a guessed token can be verified with a trustworthy "not found" signal
(see smartrecruiters.py for why it is deliberately excluded from probing
despite having an adapter).

Detection runs three-pronged, highest precision first:
  1. careers_page -- fetch the site (apex domain, common /careers-style
     paths) and look for a real ATS board link. Reliable because the token
     is read, not guessed.
       1a. Some sites' top-level careers page is only a landing page (e.g. a
           big "Explore open positions" button) with the actual board link
           one click deeper -- when no board link is found directly,
           same-domain links out of the page whose path looks like a
           listing ("open-positions", "current-openings", ...) are followed
           one hop and scanned the same way (see _candidate_subpages).
       1c. If nothing on the apex domain (or its one-hop subpages) has a
           board link, a few common careers subdomains (careers.{domain},
           jobs.{domain}) are tried the same way -- some companies host
           their whole careers site there instead of under an apex-domain
           path, which 1/1a never reaches (see CAREERS_SUBDOMAINS).
  2. token_probe  -- derive candidate tokens from the domain/name and probe each
     provider API. Lower hit rate, catches sites that render careers via JS.
     Not applicable to Workday (its shard, e.g. wd1/wd3, cannot be guessed
     from the domain/name, only read off an actual career-site link) or
     SmartRecruiters (its API has no reliable "not found" response -- see
     smartrecruiters.py).

Expect roughly 30-40% of an arbitrary company list to resolve on GH/Lever/
Ashby/Workable/BambooHR alone; Workday and SmartRecruiters add coverage for
larger enterprises but only via a real board link (careers_page), never a
guess. Some sites render careers entirely via client-side JS with no static
link to find anywhere -- those are undetectable to the plain fetcher (http.py);
an optional headless browser (js_render.py) opens such a page where one is
installed, and a page it cannot open is reported as "JavaScript required".
This is why several other major providers remain unsupported despite being common:
  - iCIMS, Taleo, Jobvite: no reliable public, unauthenticated API found on
    research, and (for Taleo) no confirmable live tenant to even validate a
    URL pattern against. Jobvite: a live tenant's public list page
    (jobs.jobvite.com/<tenant>/jobs) was seen server-rendered in December
    2026, but Jobvite documents no public feed for it (its documented API
    needs the customer's key), and the careers site seen names only Jobvite's
    host, not the tenant, so the tenant would have to come from a cited link
    or a guess. It stays detection-only (``diagnostics.UNSUPPORTED_VENDORS``).
  - Phenom (a large, growing share of enterprise career sites, e.g. CVS
    Health, United Airlines): entirely client-side JS-rendered with no
    static HTML or API signal, confirmed by inspecting a real live tenant.
  - Paycom: same "no stable public job API" conclusion as the others (see
    the ats-adapter research note in project history).

NOTE ON TERMS OF SERVICE: Workday's Site Terms explicitly prohibit automated
scraping of Workday-hosted sites. This adapter is included as a deliberate
scope decision, not an oversight -- see workday.py's module docstring.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from html import unescape as html_unescape
from contextvars import ContextVar
from typing import Iterable, Optional
from ..urls import safe_urlparse as urlparse

from .. import js_render
from ..aliases import official_aliases, stored_aliases
from ..http import Fetcher
from ..models import AtsProvider, Company, JobPosting
from . import (
    adp, applicantpro, ashby, bamboohr, breezy, diagnostics, gem, greenhouse, jazzhr, lever, oracle, ownership,
    paylocity, pinpoint, recruitee, rippling, smartrecruiters, trinet, ukg, workable, workday,
)

ADAPTERS = {
    "greenhouse": greenhouse,
    "lever": lever,
    "ashby": ashby,
    "workday": workday,
    "smartrecruiters": smartrecruiters,
    "workable": workable,
    "bamboohr": bamboohr,
    "rippling": rippling,
    "oracle": oracle,
    "ukg": ukg,
    "recruitee": recruitee,
    "breezy": breezy,
    "adp": adp,
    "gem": gem,
    "jazzhr": jazzhr,
    "trinet": trinet,
    "pinpoint": pinpoint,
    "applicantpro": applicantpro,
    "paylocity": paylocity,
}

# Providers whose board address the vendor provisions for a paying customer (a Workday
# tenant, a UKG sub-domain). Anyone can register a Greenhouse, Lever or Workable slug
# called whatever they like, so on those a name alone proves nothing.
TENANT_ASSIGNED = ("workday", "ukg")

# How a board was found when no page of the company's own linked it: its address
# was cited by research or by a grounded search, and then checked (see detect, 1f).
CITED_BY = "cited_source"

# Providers whose token can be guessed from the domain/name and probed
# directly against the provider's API. Excluded:
#   - workday: its shard (wd1, wd3, ...) has no derivable relationship to the
#     domain/company name.
#   - smartrecruiters: its API returns 200 for ANY token, real or not (see
#     smartrecruiters.py's module docstring) -- there is no reliable
#     "not found" signal to probe against, so it is only ever detected via a
#     board link actually found on the company's own site (careers_page).
#   - oracle: its host is a code Oracle assigns. It is read from a link on the
#     company's own site, or from a research source and then checked by name.
PROBEABLE_PROVIDERS = ("greenhouse", "lever", "ashby", "workable", "bamboohr", "rippling")

# Providers whose board token is an opaque vendor-assigned id (a Paylocity company
# GUID) rather than a company-derived slug. Such a token can never resemble the
# domain/name, so a link on the company's OWN page is the attribution (the adapter
# still verifies the API). Like TENANT_ASSIGNED, never guessed (not PROBEABLE).
OPAQUE_TOKEN_PROVIDERS = ("paylocity",)
_OPAQUE_TOKEN = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# A tenant's sub-domain, tried only from its first character. Tried from every character, one unbroken run of text
# (an embedded picture or font in a page a browser drew) took minutes, and a pattern stops the whole worker while it runs.
_TENANT = r"(?<![a-zA-Z0-9_-])([a-zA-Z0-9_-]+)"
# Board links as they appear in page HTML. Single capture group = token.
BOARD_LINK_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "greenhouse": [
        re.compile(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([a-zA-Z0-9_-]+)", re.I),
        re.compile(r"boards\.eu\.greenhouse\.io/([a-zA-Z0-9_-]+)", re.I),
        # Boards embedded by script, or read by the page from the public API.
        re.compile(r"greenhouse\.io/embed/job_(?:board|app)(?:/js)?\?(?:[^\"'<>\s]*?&(?:amp;)?)?for=([a-zA-Z0-9_-]+)", re.I),
        re.compile(r"boards-api\.greenhouse\.io/v1/boards/([a-zA-Z0-9_-]+)", re.I),
    ],
    "lever": [
        re.compile(r"jobs\.(?:eu\.)?lever\.co/([a-zA-Z0-9_-]+)", re.I),
        re.compile(r"api\.(?:eu\.)?lever\.co/v0/postings/([a-zA-Z0-9_-]+)", re.I),
    ],
    "ashby": [
        re.compile(r"jobs\.ashbyhq\.com/([a-zA-Z0-9_.-]+)", re.I),
        re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([a-zA-Z0-9_.-]+)", re.I),
    ],
    "smartrecruiters": [
        re.compile(r"careers\.smartrecruiters\.com/([a-zA-Z0-9_-]+)", re.I),
        re.compile(r"jobs\.smartrecruiters\.com/([a-zA-Z0-9_-]+)", re.I),
    ],
    "workable": [
        re.compile(r"apply\.workable\.com/([a-zA-Z0-9_-]+)", re.I),
        re.compile(_TENANT + r"\.workable\.com", re.I),
    ],
    "bamboohr": [re.compile(_TENANT + r"\.bamboohr\.com", re.I)],
    "rippling": [
        re.compile(r"ats\.rippling\.com/([a-zA-Z0-9_-]+)/jobs", re.I),
        # The same board under a language prefix: ats.rippling.com/en-GB/<token>/jobs.
        re.compile(r"ats\.rippling\.com/[a-z]{2}(?:-[A-Za-z]{2})?/([a-zA-Z0-9_-]+)/jobs", re.I),
    ],
    "recruitee": [re.compile(_TENANT + r"\.recruitee\.com", re.I)],
    "breezy": [re.compile(_TENANT + r"\.breezy\.hr", re.I)],
    # Pinpoint board, one sub-domain per tenant (eptura.pinpointhq.com). Read only off a link a
    # page carries -- the token is never guessed (not in PROBEABLE_PROVIDERS), like SmartRecruiters.
    "pinpoint": [re.compile(_TENANT + r"\.pinpointhq\.com", re.I)],
    # ApplicantPro board, one sub-domain per tenant (carnow.applicantpro.com/jobs/...). Link-only.
    "applicantpro": [re.compile(_TENANT + r"\.applicantpro\.com", re.I)],
    # Paylocity Recruiting board: the token is the company GUID in the path
    # (recruiting.paylocity.com/recruiting/jobs/All/<guid>[/<slug>]). Link-only.
    "paylocity": [re.compile(
        r"recruiting\.paylocity\.com/[Rr]ecruiting/[Jj]obs/All/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", re.I)],
    # Read only from a link a page carries: none of these three can be probed (see their modules).
    "gem": gem.LINK_PATTERNS,
    "jazzhr": jazzhr.LINK_PATTERNS,
    "trinet": trinet.LINK_PATTERNS,
}

CAREERS_PATHS = ["", "/careers", "/careers/", "/jobs", "/about/careers", "/company/careers", "/join-us"]

# Some companies host their entire careers site off the apex domain rather
# than under a path on it (e.g. careers.acme.com instead of acme.com/careers)
# -- CAREERS_PATHS alone never reaches these. Tried only as a fallback (see
# detect()) since most companies use a path, not a subdomain, and this adds
# extra requests per miss.
CAREERS_SUBDOMAINS = ["careers", "jobs"]

# Tokens that show up in board URLs but are never a company board.
TOKEN_BLOCKLIST = {"embed", "job_board", "for", "www", "api", "jobs", "careers"}

# Some sites' top-level careers page is just a landing page with a button to a
# *second* page (e.g. datarobot.com/careers -> /careers/open-positions/) where
# the actual ATS link/postings live -- the board is never linked from the
# landing page itself. Rather than hardcode every such second-hop path per
# company, follow same-domain links out of an already-fetched careers page
# whose own path/text looks like it leads to a listing, and scan those pages
# too. Generic (any company with this landing-page-then-listing pattern
# benefits, not just Workday sites), one hop deep to keep this bounded.
_SUBPAGE_LINK_RE = re.compile(r'href=["\']([^"\']+)["\']', re.I)
_SUBPAGE_HINT_RE = re.compile(r"(open[-_]?positions|job[-_]?listings?|current[-_]?openings|all[-_]?jobs|view[-_]?jobs)", re.I)
# Other names careers sites give the page that holds the board ("/job-postings/", "/open-roles").
# Tried after the names above, so a page that uses both is followed the way it always was.
_SUBPAGE_EXTRA_HINT_RE = re.compile(
    r"(job[-_]?postings?|job[-_]?openings?|open[-_]?roles?|current[-_]?jobs|search[-_]?jobs|career[-_]?opportunities"
    r"|(?:^|/)(?:jobs|openings|positions)/?(?:[?#].*)?$)", re.I)
# A page of the company's own that research cited for its hiring is read for a board link too.
_JOBS_PAGE_PATH_RE = re.compile(
    r"/(?:careers?|jobs?|job[-_]?postings?|job[-_]?openings?|openings?|open[-_]?(?:roles?|positions?)"
    r"|join(?:[-_]us)?|work[-_]with[-_]us)(?:[-_/]|$)", re.I)
MAX_CITED_PAGES = 3
MAX_SUBPAGES = 3
# Cited board addresses checked per company; each is one verification request.
MAX_LEAD_BOARDS = 6

# An Oracle careers site served under a company's own address ("apply.acme.com/en/sites/Acme/jobs").
_ORACLE_SITE_PATH = re.compile(r"/(?:sites/[A-Za-z0-9_-]+/(?:jobs?|requisitions)|hcmUI/CandidateExperience)(?:[/?#]|$)")


def _is_own_jobs_page(url: str, own_hosts: tuple[str, ...]) -> bool:
    """An address on one of the company's own hosts whose path says it is about jobs."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if parsed.scheme not in ("http", "https") or not host:
        return False
    if not any(host == d or host.endswith(f".{d}") for d in own_hosts):
        return False
    return bool(_JOBS_PAGE_PATH_RE.search(parsed.path or ""))


# The words a site puts on the link that leads to its careers page ("Careers", "Join our team").
_CAREERS_LINK_TEXT = re.compile(
    r"^(?:careers?|jobs?|join(?:\s+(?:us|our\s+team|the\s+team))?|work\s+(?:with|for)\s+us|we(?:'|’)?re\s+hiring"
    r"|open\s+(?:roles|positions|jobs)|career\s+opportunities|current\s+openings)$", re.I)
_ANCHOR = re.compile(r"<a\b[^>]*?\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_FRAME_OR_CANONICAL = re.compile(r"<(?:iframe\b[^>]*|link\b(?=[^>]*\brel\s*=\s*[\"']canonical[\"'])[^>]*)>", re.I)
_SRC_OR_HREF = re.compile(r"\b(?:src|href)\s*=\s*[\"']([^\"']+)[\"']", re.I)


def _same_page(url: str, other: str) -> bool:
    """One page at two spellings of its address (``www.`` or not, a trailing slash, http or https)."""
    def key(u: str) -> tuple[str, str, str]:
        parsed = urlparse(u)
        return ((parsed.hostname or "").lower().removeprefix("www."), parsed.path.rstrip("/") or "/", parsed.query)
    return key(url) == key(other)


def _candidate_subpages(base_url: str, body: str) -> list[str]:
    """Same-domain links out of `body` whose path looks like a job listing
    page, not the board link itself (that's what BOARD_LINK_PATTERNS/
    workday.LINK_RE already catch) -- e.g. "/careers/open-positions/".

    After those, the link the page itself labels as its careers page (a footer "Careers" or "Join our
    team" at any path the guessed ones missed, on the company's own site or a sub-domain of it), so a
    careers page that is not at "/careers" is still found from a page already read."""
    domain = urlparse(base_url).netloc
    root = domain.lower().removeprefix("www.")
    strong: list[str] = []
    extra: list[str] = []
    seen: set[str] = {base_url}
    for href in _SUBPAGE_LINK_RE.findall(body):
        named = bool(_SUBPAGE_HINT_RE.search(href))
        if not named and not _SUBPAGE_EXTRA_HINT_RE.search(href):
            continue
        url = href if "://" in href else f"https://{domain}{href if href.startswith('/') else '/' + href}"
        if urlparse(url).netloc != domain:
            continue  # off-domain link (e.g. straight to the ATS already) -- nothing to follow
        if url in seen:
            continue
        seen.add(url)
        (strong if named else extra).append(url)
    labelled: list[str] = []
    for href, inner in _ANCHOR.findall(body):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)).strip()
        if not (_CAREERS_LINK_TEXT.match(text) or _is_own_jobs_page(href, (root,))):
            continue
        href = href.strip()
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = urlparse(href)._replace(fragment="").geturl() if "://" in href else             f"https://{domain}{href if href.startswith('/') else '/' + href}"
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if urlparse(url).scheme not in ("http", "https") or not (host == root or host.endswith(f".{root}")):
            continue  # not the company's own site
        if url in seen or url.rstrip("/") in {u.rstrip("/") for u in seen}:
            continue
        parsed = urlparse(url)
        if (parsed.hostname or "").lower().removeprefix("www.") == root and not parsed.query                 and parsed.path.rstrip("/") in {p.rstrip("/") for p in CAREERS_PATHS if p}:
            continue  # a path every company is already tried at: scanned once, not twice
        seen.add(url)
        labelled.append(url)
    # A careers page that frames its listing from another page of the company's own (``<iframe src="/jobs-embed">``,
    # a careers sub-domain), or names another address of its own as the canonical one, holds the board there.
    framed: list[str] = []
    for tag in _FRAME_OR_CANONICAL.findall(body):
        match = _SRC_OR_HREF.search(tag)
        if not match:
            continue
        href = html_unescape(match.group(1).strip())
        if href.startswith(("#", "about:", "data:", "javascript:")):
            continue
        url = href if "://" in href else (f"https:{href}" if href.startswith("//") else
                                          f"https://{domain}{href if href.startswith('/') else '/' + href}")
        url = urlparse(url)._replace(fragment="").geturl()
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if urlparse(url).scheme not in ("http", "https") or not (host == root or host.endswith(f".{root}")):
            continue
        if url in seen or url.rstrip("/") in {u.rstrip("/") for u in seen} or _same_page(url, base_url):
            continue
        seen.add(url)
        framed.append(url)
    return (strong + framed + extra + labelled)[:MAX_SUBPAGES]


def normalize_domain(raw: str) -> str:
    """Single implementation lives in csg.dedupe (global company identity)."""
    from ..dedupe import normalize_domain as _normalize
    return _normalize(raw)


def candidate_tokens(domain: str, name: Optional[str]) -> list[str]:
    """Plausible board tokens, most likely first."""
    root = domain.split(".")[0] if domain else ""
    out: list[str] = []
    if root:
        out += [root, root.replace("-", "")]
    if name:
        slug = re.sub(r"[^a-z0-9]+", "", name.lower())
        hyph = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        # Drop common corporate suffixes before slugging.
        stripped = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|group|holdings)\b", "", name.lower())
        stripped_slug = re.sub(r"[^a-z0-9]+", "", stripped)
        out += [slug, hyph, stripped_slug]
    seen: set[str] = set()
    result: list[str] = []
    for t in out:
        if t and t not in seen and t not in TOKEN_BLOCKLIST:
            seen.add(t)
            result.append(t)
    return result


def _owner_tokens(domain: str, name: Optional[str]) -> set[str]:
    tokens = {re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())}
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    ignored = {"a", "an", "the", "and", "of", "inc", "llc", "ltd", "corp", "corporation", "company", "co", "group", "holdings"}
    meaningful = [word for word in words if word not in ignored]
    if meaningful:
        tokens.add("".join(meaningful))
        acronym = "".join(word[0] for word in meaningful)
        if len(acronym) >= 3:
            tokens.add(acronym)
    return {token for token in tokens if token}


def _token_parts(provider: str, token: str) -> list[str]:
    """The parts of a board token a company could have chosen to name itself.

    Workday's token is tenant/shard/site and UKG's host/code/board-id: the shard
    and the board's GUID name no one, so they are never compared."""
    if provider == "workday":
        return token.split("/")
    if provider == "ukg":
        return ukg.owner_labels(token)
    if provider == "trinet":
        # TriNet's token is the company's numeric id and its slug; only the slug names anyone.
        return [trinet.slug(token)] if trinet.slug(token) else []
    return [token]


def _board_matches_company(provider: str, token: str, domain: str, name: Optional[str]) -> bool:
    owners = _owner_tokens(domain, name)
    normalized_parts = [re.sub(r"[^a-z0-9]", "", part.lower()) for part in _token_parts(provider, token)]
    return any(part in owners for part in normalized_parts)


def _board_token_related(provider: str, token: str, domain: str, name: Optional[str]) -> bool:
    """Broader identity check for a link found on the company's own site.

    A board token may be a legal/product variant rather than an exact slug
    (``pulmicorporation`` beside ``pulumi.com``). Accept a meaningful prefix
    or containment relationship, never an unrelated tenant. This keeps the
    homepage-link attribution test while still reading real embedded boards.
    """
    # An Oracle token is a host and a site code: neither names an employer, and
    # every one of them contains "oracle".
    if provider == "oracle":
        return False
    # Some vendors key the board by an opaque id they assign (a Paylocity
    # company GUID), which can never resemble the company name/domain -- like
    # Workday's shard, which has its own detection path. For these the link
    # being on the company's OWN page is the attribution (the adapter still
    # verifies the API before the board is accepted).
    if provider in OPAQUE_TOKEN_PROVIDERS and _OPAQUE_TOKEN.fullmatch(token or ""):
        return True
    if _board_matches_company(provider, token, domain, name):
        return True
    owners = _owner_tokens(domain, name)
    for part in _token_parts(provider, token):
        normalized = re.sub(r"[^a-z0-9]", "", part.lower())
        if len(normalized) < 4:
            continue
        for owner in owners:
            if len(owner) >= 4 and (owner in normalized or normalized in owner):
                return True
            # Legal suffixes and brand spellings can change one character
            # (Pulumi -> "pulmicorporation"); compare the shared prefix rather
            # than requiring an exact substring. An unrelated tenant (Sophos
            # beside SecureWorks) scores far below this threshold.
            if len(owner) >= 4 and difflib.SequenceMatcher(
                None, owner, normalized[:len(owner) + 4],
            ).ratio() >= 0.6:
                return True
    return False


_ENCODED_ADDRESS = re.compile(r"https?(?::|%3A)(?:/|%2F|&#x2F;|&#47;){2}[^\s\"'<>]{4,400}", re.I)


def unescape_links(body: str) -> str:
    """Links held in a page's script data are written with escaped slashes. A board address can also be written
    percent- or entity-encoded inside another address or attribute (``?url=https%3A%2F%2Fjobs.lever.co%2Facme``,
    ``&#x2F;``): a decoded copy of each such address is added, so it is read like any other link on the page."""
    text = (body or "").replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")
    decoded = []
    for found in _ENCODED_ADDRESS.findall(text):
        if "%" not in found and "&#" not in found:
            continue
        plain = re.sub(r"%2F|&#x2F;|&#47;", "/", re.sub(r"%3A", ":", found, flags=re.I), flags=re.I)
        if plain != found:
            decoded.append(plain)
    return text if not decoded else text + "\n" + "\n".join(f'<a href="{u}"></a>' for u in decoded[:20])


def board_links(body: str) -> list[tuple[str, str]]:
    """Every (provider, token) a page links, whoever the board belongs to."""
    text = unescape_links(body)
    found: list[tuple[str, str]] = []
    for provider, patterns in BOARD_LINK_PATTERNS.items():
        for pattern in patterns:
            for match in pattern.finditer(text):
                token = match.group(1).rstrip(".")
                if token.lower() not in TOKEN_BLOCKLIST and (provider, token) not in found:
                    found.append((provider, token))
    for host, site in oracle.links(text):
        if host.endswith(oracle.ORACLE_HOST):
            found.append(("oracle", oracle.encode_token(host, site)))
    for tenant, shard, site in workday.LINK_RE.findall(text):
        entry = ("workday", workday.encode_token(tenant, shard, site))
        if entry not in found:
            found.append(entry)
    for token in ukg.links(text):
        if ("ukg", token) not in found:
            found.append(("ukg", token))
    return found


# Boards a page of the company's own linked whose address does not resemble the company, in this detection.
_UNMATCHED: ContextVar[Optional[list[tuple[str, str, str]]]] = ContextVar("csg_ats_unmatched_links", default=None)
MAX_UNMATCHED_BOARDS = 2
# Where ``ownership.proof`` can show whose a board is from the board itself (its declared website, its own page
# linking the company, its published name). A board on any other system proves nothing about its owner here.
_PROVABLE = ("greenhouse", "lever", "ashby", "workable", "bamboohr", "rippling")


def _note_unmatched(provider: str, token: str, url: str) -> None:
    diagnostics.note_unmatched_board(provider, token, url)
    found = _UNMATCHED.get()
    if found is not None and (provider, token) not in [entry[:2] for entry in found] and len(found) < 8:
        found.append((provider, token, url))


async def _linked_unmatched_board(
    fetcher: Fetcher, domain: str, name: Optional[str], owned: tuple[str, ...],
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    """A board a page of the company's own links although its address does not resemble the company (a legal or
    product name, ``m1finance`` beside ``m1.com``). The link alone is not enough, as for any board whose name does not
    match: it is the company's only when the board itself shows it, by the same proof a cited board must give
    (``ownership.proof``). One with openings beats an empty one; never more than two are asked in one detection."""
    best: Optional[tuple[tuple[int, int], AtsProvider, str, str]] = None
    seen = _UNMATCHED.get() or []
    asked = sum(1 for c in seen if len(c) == 4)
    candidates = [c for c in seen if c[0] in _PROVABLE and len(c) == 3][:max(0, MAX_UNMATCHED_BOARDS - asked)]
    # Each is asked once in a detection, however many times a page links it.
    for index, entry in enumerate(seen):
        if entry in candidates:
            seen[index] = (*entry, "asked")
    for provider, token, url in candidates:
        try:
            if not await diagnostics.checked_verify(fetcher, ADAPTERS[provider], provider, token,
                                                    step="careers_page_unmatched", address=url):
                continue
            postings = await diagnostics.checked_fetch(fetcher, ADAPTERS[provider], provider, domain, token,
                                                       step="careers_page_unmatched_fetch")
            proof = await ownership.proof(fetcher, provider, token, owned, [name or ""], postings)
        except Exception as exc:
            diagnostics.note_failure("careers_page_unmatched", provider, token, exc, url)
            continue
        diagnostics.note_attempt(step="careers_page_unmatched_proof", provider=provider, token=token,
                                 address=url, result="proven" if proof else "unproven", proof=proof)
        if not proof:
            continue
        rank = (int(bool(postings)), len(postings))
        if best is None or rank > best[0]:
            best = (rank, provider, token, url)
    return (best[1], best[2], "careers_page", best[3]) if best else None


async def _scan_body_for_board(
    fetcher: Fetcher, url: str, body: str, domain: str, name: Optional[str],
    aliases: tuple[str, ...] = (),
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    """Look for a verifiable ATS board link directly in one fetched page's
    HTML. Shared by the top-level careers pages and the one-hop subpages
    found within them (see _candidate_subpages) so both scan identically."""
    body = unescape_links(body)
    for provider, patterns in BOARD_LINK_PATTERNS.items():
        # An opaque token names nobody, so a page linking two different ones does not say
        # which is the company's: neither is taken (the rule ADP has).
        ambiguous = provider in OPAQUE_TOKEN_PROVIDERS and len(
            {m.group(1).lower() for pat in patterns for m in pat.finditer(body)}) > 1
        for pat in patterns:
            for m in pat.finditer(body):
                token = m.group(1).rstrip(".")
                if token.lower() in TOKEN_BLOCKLIST:
                    continue
                if ambiguous:
                    _note_unmatched(provider, token, url)
                    continue
                # A real embedded board link may use a legal/product token
                # rather than the marketing-domain slug. Allow a meaningful
                # prefix/containment relationship, but not an unrelated
                # tenant linked from the page; the adapter still verifies the
                # API before acceptance.
                if not any(_board_token_related(provider, token, d, name) for d in (domain, *aliases)):
                    _note_unmatched(provider, token, url)
                    continue
                if await diagnostics.checked_verify(fetcher, ADAPTERS[provider], provider, token,
                                                    step="careers_page", address=url):
                    return provider, token, "careers_page", url

    # Workable's embed widget names the account by its number, not by a link (``whr_embed(667508, {...})`` after
    # Workable's embed.js). Like an ADP cid it names no company, so the embed on the company's own page is the whole
    # proof: one account, embedded by a page of the company's. A page that embeds several proves none of them.
    embedded = workable.embedded_accounts(body)
    if len(embedded) == 1 and await diagnostics.checked_verify(
            fetcher, workable, "workable", embedded[0], step="careers_page", address=url):
        return "workable", embedded[0], "careers_page", url
    if len(embedded) > 1:
        diagnostics.note_ambiguous_boards("workable", embedded, url)

    for m in workday.LINK_RE.finditer(body):
        tenant, shard, site = m.group(1), m.group(2), m.group(3)
        token = workday.encode_token(tenant, shard, site)
        if not any(_board_token_related("workday", token, d, name) for d in (domain, *aliases)):
            continue
        if await diagnostics.checked_verify(fetcher, workday, "workday", token, step="careers_page", address=url):
            return "workday", token, "careers_page", url

    for token in ukg.links(body):
        if not any(_board_token_related("ukg", token, d, name) for d in (domain, *aliases)):
            continue
        if await diagnostics.checked_verify(fetcher, ukg, "ukg", token, step="careers_page", address=url):
            return "ukg", token, "careers_page", url

    # An ADP Workforce Now cid names no company, so the link on the company's own page is the whole proof: one
    # board, linked from a page of the company's. A page that links several is ambiguous and proves none of them.
    adp_boards = adp.links(body)
    if len(adp_boards) == 1 and await diagnostics.checked_verify(
            fetcher, adp, "adp", adp_boards[0], step="careers_page", address=url):
        return "adp", adp_boards[0], "careers_page", url
    if len(adp_boards) > 1:
        diagnostics.note_ambiguous_boards("adp", adp_boards, url)

    # Oracle's host does not name the company; the link on the company's own page does.
    linked = [oracle.encode_token(host, site) for host, site in oracle.links(body)
              if oracle.allowed_host(host, (domain, *aliases))]
    if len(linked) > 1:
        # One page can link sister brands' sites: the site that names this company comes first.
        wanted = [name or "", *(d.split(".")[0] for d in (domain, *aliases))]
        named = [t for t in linked if await oracle.names_company(fetcher, t, wanted)]
        linked = named + [t for t in linked if t not in named]
    for token in linked:
        if await diagnostics.checked_verify(fetcher, oracle, "oracle", token, step="careers_page", address=url):
            return "oracle", token, "careers_page", url

    return None


async def _scan_urls(
    fetcher: Fetcher, urls: list[str], domain: str, name: Optional[str],
    aliases: tuple[str, ...] = (),
) -> tuple[Optional[tuple[AtsProvider, str, str, Optional[str]]], list[str]]:
    """Fetch and scan each URL for a board link; on a miss, collect
    same-domain listing-shaped subpages found in it. Returns as soon as one
    URL resolves, so a later URL's subpages are never collected once found."""
    subpages: list[str] = []
    get_page = getattr(fetcher, "get_page", None)
    read_before: dict[str, str] = {}      # a page's fingerprint -> the first address that served it
    for url in urls:
        final_url = url
        # A host that has only refused us (403/401 twice) or throttled us (429) is not asked again this
        # run; the address is kept in the record as a source to review by hand.
        blocked = diagnostics.host_blocked(url)
        if blocked is not None:
            diagnostics.note_skipped(url, blocked)
            continue
        if get_page is not None:
            status, body, final_url = await get_page(url)
        else:
            status, body = await fetcher.get(url)
        same_as = None
        if status == 200 and isinstance(body, str) and body:
            fingerprint = hashlib.sha1(body.encode("utf-8", "ignore")).hexdigest()
            same_as = read_before.setdefault(fingerprint, url)
            same_as = None if same_as == url else same_as
        diagnostics.record_page(url, status, body, final_url, same_as)
        if status != 200 or not body:
            continue
        if same_as is not None:
            continue        # the page served at this address was already scanned: nothing new on it
        # A careers address that redirects straight to a hosted board names the
        # board only in its final address, not anywhere in the page it serves.
        if final_url and final_url != url and urlparse(final_url).netloc != urlparse(url).netloc:
            body = f"{body}\n<a href=\"{final_url}\"></a>"
        # A page that is nearly all script draws its content in the browser: opened once in one, what the
        # browser ends up with is scanned exactly like the page itself (same links, same checks).
        if diagnostics.script_drawn(status, body):
            drawn = await js_render.render(fetcher, url, why="script_drawn")
            if drawn.ok:
                body = f"{body}\n{drawn.augmented()}"

        found = await _scan_body_for_board(fetcher, url, body, domain, name, aliases)
        if found:
            return found, subpages

        for sub in _candidate_subpages(url, body):
            if sub not in subpages:
                subpages.append(sub)
    return None, subpages


# Where research_outcomes keeps the company's Oracle board. It is separate from
# careers_url (often the company's own page) and from the ats_* columns, which are
# cleared by a run that cannot read the board.
ORACLE_BOARD_KEY = "_oracle_board"


def remember_oracle_board(company: Company, board: Optional[tuple]) -> None:
    """Keep a (provider, token, detected_by, ...) board, if it is the company's own Oracle one."""
    provider, token, found_by = (tuple(board or ()) + (None, None, None))[:3]
    if provider != "oracle" or found_by not in ("careers_page", "token_probe") or not oracle.decode_token(token):
        return
    company.research_outcomes = {**(company.research_outcomes or {}), ORACLE_BOARD_KEY: {
        "token": token, "url": oracle.board_url(token), "found_by": found_by}}


async def detect_for_company(
    fetcher: Fetcher, company: Company, lead_urls: Iterable[str] = (),
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    """``detect``, aimed by what research already knows about this company:
    its proven new domain, the careers pages the site crawl read, a board found
    before, and board addresses among the research sources. ``lead_urls`` are
    further addresses found while discovering jobs (a grounded search, say)."""
    outcomes = company.research_outcomes or {}
    site = outcomes.get("_site_profile") or {}
    stored = ((company.ats_provider, company.ats_token)
              if company.ats_provider in ADAPTERS and company.ats_token
              and company.ats_detected_by == "careers_page" else None)
    hints: list[str] = []
    oracle_hints: list[str] = []
    # An Oracle address cannot be guessed, and research does not turn it up every
    # time: one found before is tried again, on the terms it was first accepted.
    kept = outcomes.get(ORACLE_BOARD_KEY) or {}
    if not stored and kept.get("found_by") == "careers_page":
        stored = ("oracle", kept["token"])
    if company.ats_provider == "oracle" and company.ats_token and company.ats_detected_by == "token_probe":
        oracle_hints.append(company.ats_token)
    if kept.get("found_by") == "token_probe" and kept.get("token") not in oracle_hints:
        oracle_hints.append(kept["token"])
    cited = [company.careers_url, *(item.get("source_url") for item in company.research_evidence or []
                                    if isinstance(item, dict))]
    cited += [o[key].get("source_url") for o in outcomes.values() if isinstance(o, dict)
              for key in ("candidate", "first_answer") if isinstance(o.get(key), dict)]
    # The page an accepted answer cites is the likeliest place a job board is named
    # (research is asked for the address of the page where this company takes applications).
    cited += [o.get("source_url") for o in outcomes.values() if isinstance(o, dict)]
    cited += [o.get("open_roles_source_url") for o in outcomes.values() if isinstance(o, dict)]
    cited += list(lead_urls)
    # A job board the model's searches opened is often not the page it cited.
    # An address here is only a lead: the board still has to prove whose it is.
    for stage in (outcomes.get("_grounding_trace") or {}).values():
        if isinstance(stage, dict):
            cited += [entry.get("url") for key in ("sources", "findings") for entry in stage.get(key) or []
                      if isinstance(entry, dict)]
    leads: list[tuple[str, str, str]] = []
    for url in cited:
        for provider, token in board_links(str(url or "")):
            if provider == "oracle":
                found = oracle_hints
            elif provider in PROBEABLE_PROVIDERS:
                found = hints
            else:
                found = None
            if found is not None and token not in found:
                found.append(token)
            if provider != "oracle" and (provider, token) not in [(p, t) for p, t, _ in leads]:
                leads.append((provider, token, str(url)))
    # A board an earlier run found only by its address (research or a search cited it) is
    # looked for again. It is a lead like any other: it must still answer, still name the
    # company and still prove it is theirs, so a board once accepted is never trusted blindly.
    if (company.ats_detected_by == CITED_BY and company.ats_provider in ADAPTERS and company.ats_token
            and company.ats_provider != "oracle"
            and (company.ats_provider, company.ats_token) not in [(p, t) for p, t, _ in leads]):
        leads.insert(0, (company.ats_provider, company.ats_token, company.careers_url or ""))
    # Read only if they are on the company's own domain (see detect).
    oracle_pages = list(dict.fromkeys(str(u) for u in cited if u and _ORACLE_SITE_PATH.search(str(u))))
    # The company's own jobs pages that research cited ("/job-postings/") are read for a board
    # link like its careers page is. ``detect`` still reads only addresses on the company's own hosts.
    known_aliases = tuple(stored_aliases(company))
    own_hosts = tuple(d.lower().removeprefix("www.") for d in (company.domain, *known_aliases))
    cited_pages = [
        url for url in dict.fromkeys(str(u) for u in cited if u)
        if _is_own_jobs_page(url, own_hosts) and url not in oracle_pages
    ][:MAX_CITED_PAGES]
    extra = {
        "known_aliases": known_aliases,
        "known_pages": (*(site.get("careers_pages") or ()), *oracle_pages[:MAX_SUBPAGES], *cited_pages),
        "stored_board": stored,
        "hint_tokens": tuple(hints),
        "oracle_hints": tuple(oracle_hints),
        "lead_boards": tuple(leads),
    }
    return await detect(fetcher, company.domain, company.name, careers_url=company.careers_url,
                        **{key: value for key, value in extra.items() if value})


async def detect(
    fetcher: Fetcher, domain: str, name: Optional[str] = None,
    careers_url: Optional[str] = None, *, known_aliases: tuple[str, ...] = (),
    known_pages: tuple[str, ...] = (), stored_board: Optional[tuple[str, str]] = None,
    hint_tokens: tuple[str, ...] = (), oracle_hints: tuple[str, ...] = (),
    lead_boards: tuple[tuple[str, str, str], ...] = (),
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    """Return (provider, token, detected_by, careers_url) or None."""
    unmatched = _UNMATCHED.set([])
    try:
        return await _detect(fetcher, domain, name, careers_url, known_aliases=known_aliases,
                             known_pages=known_pages, stored_board=stored_board, hint_tokens=hint_tokens,
                             oracle_hints=oracle_hints, lead_boards=lead_boards)
    finally:
        _UNMATCHED.reset(unmatched)


async def _detect(
    fetcher: Fetcher, domain: str, name: Optional[str] = None,
    careers_url: Optional[str] = None, *, known_aliases: tuple[str, ...] = (),
    known_pages: tuple[str, ...] = (), stored_board: Optional[tuple[str, str]] = None,
    hint_tokens: tuple[str, ...] = (), oracle_hints: tuple[str, ...] = (),
    lead_boards: tuple[tuple[str, str, str], ...] = (),
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    aliases = tuple(dict.fromkeys([*await official_aliases(fetcher, domain, name), *known_aliases]))
    owned = (domain, *aliases)
    # --- 1. careers page scan, on the company's own domains ---
    apex_urls = [f"https://{d}{path}" for d in owned for path in CAREERS_PATHS]
    # The profiler may already know the official careers page. Scan that
    # exact first-party URL before path guessing; host-check it so a bad or
    # tampered stored URL can never make detection fetch an unrelated site.
    for known in reversed([u for u in (careers_url, *known_pages) if u]):
        host = (urlparse(known).hostname or "").lower().removeprefix("www.")
        if any(host == d or host.endswith(f".{d}") for d in owned):
            apex_urls.insert(0, known)
    apex_urls = list(dict.fromkeys(apex_urls))
    found, subpages = await _scan_urls(fetcher, apex_urls, domain, name, aliases)
    if found:
        return found

    # --- 1b. one hop into whatever open-positions-looking subpages we found ---
    found, _ = await _scan_urls(fetcher, subpages[:MAX_SUBPAGES], domain, name, aliases)
    if found:
        return found

    # --- 1c. some companies host their whole careers site off the apex
    # domain (careers.acme.com, jobs.acme.com) rather than under a path on
    # it -- CAREERS_PATHS alone never reaches these. Only tried once the
    # apex domain has come up empty, since most companies use a path.
    # `domain` here is always the registrable domain a company was
    # discovered under (normalize_domain strips "www."), so prepending is
    # correct even for a multi-label public suffix like "acme.co.uk" --
    # there is no second label to (wrongly) strip off first. ---
    subdomain_urls = [f"https://{sub}.{d}" for d in owned for sub in CAREERS_SUBDOMAINS
                      if not d.startswith(f"{sub}.")]
    found, subdomain_subpages = await _scan_urls(fetcher, subdomain_urls, domain, name, aliases)
    if found:
        return found
    found, _ = await _scan_urls(fetcher, subdomain_subpages[:MAX_SUBPAGES], domain, name, aliases)
    if found:
        return found

    # --- 1d. a board the company's own site linked on an earlier run. A site
    # that is blocked or down today has not stopped using it; it is kept while
    # the board still answers with openings. ---
    if stored_board:
        provider, token = stored_board
        if await diagnostics.checked_verify(fetcher, ADAPTERS[provider], provider, token, step="stored_board"):
            if await diagnostics.checked_fetch(fetcher, ADAPTERS[provider], provider, domain, token,
                                               step="stored_board_fetch"):
                return provider, token, "careers_page", careers_url

    # --- 1e. an Oracle board from an earlier run or among the research sources,
    # if it names the company. This is what finds the board of a company whose
    # own site refuses to be read. Its address is kept as the careers page, so
    # it is not lost if the board cannot be read on some later run. ---
    for token in oracle_hints:
        if await board_name_confirms(fetcher, "oracle", token, owned, name):
            return "oracle", token, "token_probe", oracle.board_url(token)

    # --- 1f. a board whose address research or a grounded search found. The
    # address was read, not guessed, but nothing on the company's own site links
    # it (the site may be down or blocking us), so the board must still show it
    # is this company's before its openings are counted. ---
    found = await _cited_board(fetcher, domain, name, owned, lead_boards)
    if found:
        return found

    # --- 1g. a board the company's own pages link under a name that does not resemble the company's: taken only
    # when the board itself shows it is the company's (see _linked_unmatched_board). ---
    found = await _linked_unmatched_board(fetcher, domain, name, owned)
    if found:
        return found

    # --- 2. token probe (not applicable to Workday -- shard is unguessable) ---
    probed, strong = await _probe_boards_ranked(fetcher, domain, name, aliases, hint_tokens)
    if probed and strong:
        return probed

    # --- 3. nothing static, linked or guessed with openings shown to be the company's: a careers page that was
    # read and showed no board may draw it with script. The one or two likeliest pages are opened in a browser (if
    # one can be) and scanned like any page of the company's own. Never on a refused page, never on a host that
    # has refused us. A guessed board that is empty, or that nothing shows is the company's, does not stop this:
    # the board the company's own page draws is a better answer than a name that happened to answer. ---
    found = await _scan_rendered_pages(fetcher, owned, domain, name, aliases)
    if found:
        return found
    # A page drawn in the browser may have linked a board under another name: it gets the same check as 1g.
    found = await _linked_unmatched_board(fetcher, domain, name, owned)
    return found or probed


def _careers_path(url: str) -> bool:
    path = urlparse(url).path.rstrip("/").lower()
    return bool(path) and (any(path == p.rstrip("/") for p in CAREERS_PATHS if p)
                           or bool(_JOBS_PAGE_PATH_RE.search(path)))


async def _scan_rendered_pages(
    fetcher: Fetcher, owned: tuple[str, ...], domain: str, name: Optional[str], aliases: tuple[str, ...],
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    if not js_render.enabled() or js_render.current() is None:
        return None
    for url in diagnostics.read_pages()[:12]:
        if diagnostics.render_count() >= js_render.MAX_RENDERS or diagnostics.rendered_before(url):
            continue
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not _careers_path(url) or not any(host == d or host.endswith(f".{d}") for d in owned):
            continue
        drawn = await js_render.render(fetcher, url, why="no_board_found")
        if not drawn.ok:
            continue
        found = await _scan_body_for_board(fetcher, url, drawn.augmented(), domain, name, aliases)
        if found:
            return found
    return None


def _exact_owner_names(domain: str, name: Optional[str]) -> set[str]:
    """What a customer would call its own tenant: its domain's first label or its whole
    name. Never an acronym of the name: three initials fit many unrelated companies."""
    names = {re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())}
    ignored = {"a", "an", "the", "and", "of", "inc", "llc", "ltd", "corp", "corporation", "company", "co", "group", "holdings"}
    words = [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w not in ignored]
    if words:
        names.add("".join(words))
    return {n for n in names if n}


def _tenant_names(provider: str, token: str) -> list[str]:
    """The part of a board address that names its customer. A Workday address is
    tenant/shard/site: the shard and the site name no one (a site called "Acme" can
    sit on another company's tenant), so only the tenant is compared. A UKG board is
    its sub-domain and tenant code (``ukg.owner_labels``)."""
    if provider == "workday":
        return token.split("/")[:1]
    if provider == "ukg":
        return ukg.owner_labels(token)
    if provider == "trinet":
        # TriNet's token is the company's numeric id and its slug; only the slug names anyone.
        return [trinet.slug(token)] if trinet.slug(token) else []
    return [token]


def board_is_named_by_token(provider: str, token: str, owned: tuple[str, ...], name: Optional[str]) -> bool:
    """The board's own address names this company (a tenant called "tempus" for tempus.com).
    The tenant must equal the company's domain name or its whole normalised name, not an
    acronym and not the board's shard or site. Exact, not "related": a looser match is a
    lead, never an identity."""
    tenants = {re.sub(r"[^a-z0-9]", "", part.lower()) for part in _tenant_names(provider, token)}
    tenants.discard("")
    return any(tenants & _exact_owner_names(d, name) for d in owned)


async def _cited_board(
    fetcher: Fetcher, domain: str, name: Optional[str], owned: tuple[str, ...],
    leads: tuple[tuple[str, str, str], ...],
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    """The best board among cited addresses that answers and is shown to be ours:
    one with openings beats an empty one."""
    best: Optional[tuple[tuple[int, int], AtsProvider, str, str]] = None
    # Boards that do not even resemble this company are dropped before the cap: a page
    # citing six competitors' boards must not push the company's own out of the list.
    related: list[tuple[str, str, str, bool]] = []
    seen: set[tuple[str, str]] = set()
    for provider, token, url in leads:
        if provider not in ADAPTERS or (provider, token) in seen:
            continue
        seen.add((provider, token))
        named = board_is_named_by_token(provider, token, owned, name)
        if named or any(_board_token_related(provider, token, d, name) for d in owned):
            related.append((provider, token, url, named))
    for provider, token, url, named in related[:MAX_LEAD_BOARDS]:
        try:
            if not await diagnostics.checked_verify(fetcher, ADAPTERS[provider], provider, token,
                                                    step="cited_lead", address=url):
                continue
            postings = await diagnostics.checked_fetch(fetcher, ADAPTERS[provider], provider, domain, token,
                                                       step="cited_lead_fetch")
        except Exception as exc:
            diagnostics.note_failure("cited_lead", provider, token, exc, url)
            continue
        proven = (named and provider in TENANT_ASSIGNED) or await ownership.proof(
            fetcher, provider, token, owned, [name or ""], postings) is not None
        if not proven:
            continue
        rank = (int(bool(postings)), len(postings))
        if best is None or rank > best[0]:
            best = (rank, provider, token, url)
    return (best[1], best[2], CITED_BY, best[3]) if best else None


async def _probed_board_is_foreign(fetcher: Fetcher, provider: str, token: str,
                                   owned: tuple[str, ...], name: Optional[str]) -> bool:
    """A guessed Greenhouse board that names a different employer is not ours."""
    if provider != "greenhouse":
        return False
    status, data = await fetcher.get_json(f"{greenhouse.BASE}/{token}")
    board_name = data.get("name") if status == 200 and isinstance(data, dict) else None
    if not isinstance(board_name, str) or not board_name.strip():
        return False
    squashed = re.sub(r"[^a-z0-9]", "", board_name.lower())
    return not any(_board_token_related(provider, squashed, d, name) for d in owned)


async def board_name_confirms(fetcher: Fetcher, provider: str, token: str,
                              owned: tuple[str, ...], name: Optional[str]) -> bool:
    """The board itself names this employer. Greenhouse publishes a name; an
    Oracle board names its employer in its site name or its openings."""
    if provider == "oracle":
        return await oracle.names_company(fetcher, token, [name or "", *(d.split(".")[0] for d in owned)])
    if provider != "greenhouse":
        return False
    status, data = await fetcher.get_json(f"{greenhouse.BASE}/{token}")
    board_name = data.get("name") if status == 200 and isinstance(data, dict) else None
    if not isinstance(board_name, str) or not board_name.strip():
        return False
    squashed = re.sub(r"[^a-z0-9]", "", board_name.lower())
    return any(_board_token_related(provider, squashed, d, name) for d in owned)


async def _probe_boards(
    fetcher: Fetcher, domain: str, name: Optional[str], aliases: tuple[str, ...] = (),
    hint_tokens: tuple[str, ...] = (),
) -> Optional[tuple[AtsProvider, str, str, Optional[str]]]:
    return (await _probe_boards_ranked(fetcher, domain, name, aliases, hint_tokens))[0]


async def _probe_boards_ranked(
    fetcher: Fetcher, domain: str, name: Optional[str], aliases: tuple[str, ...] = (),
    hint_tokens: tuple[str, ...] = (),
) -> tuple[Optional[tuple[AtsProvider, str, str, Optional[str]]], bool]:
    """Try every guessed token. A board that shows it is this company's (even an
    empty one) beats one that does not; then a board with openings beats an empty one, and among
    those the most specific (longest) token wins: ``scaleai`` over an unused
    ``scale``. A board that proves nothing is still returned, for the caller to
    treat as unconfirmed. Also says whether the board both shows it is the company's
    and lists openings (``strong``): only such a board makes opening the careers page
    in a browser unnecessary."""
    owned = (domain, *aliases)
    tokens: list[str] = []
    for d in owned:
        tokens += [t for t in candidate_tokens(d, name) if t not in tokens]
    # A board address seen among research sources, when it is named like the company.
    tokens += [t for t in hint_tokens if t not in tokens]
    best: Optional[tuple[tuple[int, int, int, int], AtsProvider, str]] = None
    order = 0
    for token in tokens:
        for provider in PROBEABLE_PROVIDERS:
            if not any(_board_matches_company(provider, token, d, name) for d in owned):
                continue
            if not await diagnostics.checked_verify(fetcher, ADAPTERS[provider], provider, token, step="token_probe"):
                continue
            if await _probed_board_is_foreign(fetcher, provider, token, owned, name):
                continue
            try:
                postings = await diagnostics.checked_fetch(fetcher, ADAPTERS[provider], provider, domain, token,
                                                           step="token_probe_fetch")
            except Exception:
                postings = []
            listed = len(postings)
            # An empty board is asked too: one that names the company's website as its own (or whose page links
            # the company) is the company's even with nothing listed, and beats an empty guess that shows nothing,
            # or one that names another company's website.
            proven = await ownership.proof(fetcher, provider, token, owned, [name or ""], postings) is not None
            order += 1
            rank = (int(proven), 1 if listed else 0, len(token) if listed else 0, -order)
            if best is None or rank > best[0]:
                best = (rank, provider, token)
    if not best:
        return None, False
    return (best[1], best[2], "token_probe", None), bool(best[0][0] and best[0][1])


async def fetch_postings(
    fetcher: Fetcher, domain: str, provider: AtsProvider, token: str
) -> list[JobPosting]:
    return await diagnostics.checked_fetch(fetcher, ADAPTERS[provider], provider, domain, token)
