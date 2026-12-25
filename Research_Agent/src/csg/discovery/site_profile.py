"""Deterministic, first-party company profiling.

This module reads a company's own public pages over HTTP and extracts facts
without asking a model. It exists because grounded model calls can return a
usable answer with no grounding metadata at all -- in that case strict
validation correctly rejects every claim, and the company ends up with no
research even though its own website states most of what we need.

Design boundaries:

* No model, no queue, no provider: this is a separate, additive evidence
  source. Gemini enrichment still runs first; this module only fills fields
  the model did not accept, and records how each fact was verified
  (``official_site_fetch``) beside the model's provenance.
* A fact is accepted only when the retrieved source states that exact value:
  a verbatim page line, a structured JSON-LD node, or the page's own canonical
  URL/meta text. The same whole-phrase, non-negated check the model path uses
  is applied to prose (``research._text_supports_value``), and malformed/CTA
  text is rejected here too, so an official page cannot smuggle in a weaker
  claim.
* Persistence reuses the existing ``companies`` JSONB columns
  (``research_evidence`` and ``research_outcomes``). No new table or column is
  required: evidence carries source, excerpt, retrieval time and method, and
  ``research_outcomes["_site_profile"]`` carries per-stage retrieval status.
* Fetching is deliberately conservative: only public IPs, http/https on
  standard ports, redirects re-validated hop by hop, response-size caps,
  per-host serialization with a delay, and robots.txt enforcement.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from typing import Any, Optional
from urllib.parse import urlunparse
from ..urls import safe_urljoin as urljoin, safe_urlparse as urlparse

import httpx

from .. import geo_scope, recency, titles
from ..claim_quality import customer_name_problem, is_legal_page, offering_problem, usable_items
from ..models import Company, ProvenanceValue
from ..nav_labels import is_navigation_label
from . import page_selection, site_extractors
from .research import (
    _rejection_code,
    _FIELD_CRITERIA, _claim_is_call_to_action, _evidence_key, _has_malformed_text,
    _text_is_malformed, _text_supports_value, _utc_now_iso,
)

EXTRACTOR_VERSION = "official_site_v4"
SOURCE_NAME = "official_site_fetch"

USER_AGENT = (
    "CSGResearchBot/1.0 (company research; contact: research@csg.example)"
)
MAX_BYTES = 1_500_000
MAX_ROBOTS_BYTES = 256_000
MAX_REDIRECTS = 4
REQUEST_TIMEOUT_SECONDS = 12.0
PER_HOST_DELAY_SECONDS = 1.0
# Bounded but deeper: the crawl only ever visits same-host HTML, honours
# robots.txt and per-host delays, and stops at MAX_RESPONSE_SECONDS.
MAX_PAGES = 24
MAX_SITEMAP_BYTES = 2_000_000
MAX_SITEMAP_DOCS = 10
MAX_SITEMAP_URLS = 3000
# Links to leadership and appointment pages found on the pages just read.
MAX_FOLLOWED_LINKS = 6
MAX_PEOPLE = 20
_SITEMAP_PATHS = ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml")

# Page types worth visiting, most informative first. A page is classified
# from its path segments and then its title, so a nav label that says
# "Who we are" still lands as an About page.
_PAGE_KIND_ORDER = page_selection.KIND_ORDER
_PAGE_KIND_SEGMENTS: dict[str, tuple[str, ...]] = {
    "team": ("team", "leadership", "people", "our-team", "management", "founders", "our-leadership",
             "leadership-team", "executive-team", "executives", "company-leadership"),
    "contact": ("contact", "contact-us", "locations", "offices"),
    "about": ("about", "about-us", "company", "who-we-are", "our-story", "story", "our-company"),
    "customers": ("customers", "clients", "trusted-by", "who-we-serve"),
    "case_studies": ("case-studies", "case-study", "success-stories", "work"),
    "products": ("products", "platform", "solutions", "product"),
    "services": ("services", "what-we-do", "capabilities", "offerings"),
    "pricing": ("pricing", "plans"),
    "careers": ("careers", "jobs", "join-us", "work-with-us", "open-positions"),
    # The legal pages name the legal entity and its registered address; the
    # partner, newsroom and investor pages are where alliances, announcements
    # and ownership are stated by the company itself.
    "legal": ("legal", "terms", "terms-of-use", "terms-of-service", "privacy", "privacy-policy",
              "imprint", "impressum"),
    "partners": ("partners", "partnerships", "technology-partners", "alliances", "ecosystem",
                 "integrations", "marketplace"),
    "news": ("newsroom", "news", "press", "press-releases", "media", "announcements"),
    "investors": ("investors", "investor-relations", "ir", "shareholders"),
}
_PAGE_KIND_TITLE_WORDS: dict[str, tuple[str, ...]] = {
    "team": ("leadership", "our team", "team", "management"),
    "contact": ("contact", "locations", "offices"),
    "about": ("about us", "about", "our story", "who we are"),
    "customers": ("customers", "clients", "trusted by"),
    "case_studies": ("case studies", "success stories"),
    "products": ("products", "platform", "solutions"),
    "services": ("services", "what we do", "capabilities"),
    "pricing": ("pricing", "plans"),
    "careers": ("careers", "jobs", "join us"),
    "legal": ("terms of use", "terms of service", "privacy policy", "legal notice", "imprint"),
    "partners": ("partners", "partnerships", "alliances"),
    "news": ("newsroom", "press releases", "in the news", "press"),
    "investors": ("investor relations", "investors"),
}

# Fields the official site can establish that the model prompt does not
# ask for. They are stored in the same evidence ledger and outcome map, so
# no schema change is needed to carry them.
SITE_FIELD_CRITERIA: dict[str, str] = {
    "legal_name": "company_legal_name",
    "trading_name": "company_trading_name",
    "founded_year": "company_founded_year",
    "parent_company": "company_parent",
    "locations": "company_locations",
    "products": "company_products",
    "customers": "company_customers",
    "technology_stack": "company_technology_stack",
    "linkedin_url": "company_linkedin_url",
    "github_url": "company_github_url",
    "pricing_url": "company_pricing_url",
}
MAX_RESPONSE_SECONDS = 90.0
# A rejection for one of these reasons means the claim could not be tied to a
# source, not that it was wrong. A generic or unknown rejection is not among them.
_UNGROUNDED_CODES = frozenset({
    "grounding_unavailable", "url_not_in_grounding", "segment_does_not_state_claim",
    "claim_not_in_excerpt",
})
# Conventional pages tried when only the home page is walled off.
_FALLBACK_PATHS = ("/about", "/about-us", "/company", "/contact", "/contact-us", "/team",
                   "/leadership", "/legal", "/terms", "/privacy")
_FALLBACK_MAX_FAILURES = 3
# Parts of a company's own site often served separately from a walled home page.
_FALLBACK_SUBDOMAINS = ("about", "careers", "newsroom", "news", "press", "blog", "investors")
# Paths whose pages are about other things, however they are named inside.
_EDITORIAL_ROOTS = frozenset({"blog", "resources", "news", "newsroom", "press", "stories", "collection",
                              "resourcetype", "articles", "podcast", "events", "webinars", "library", "learn",
                              "customers", "case-studies", "customer-stories"})

_HTML_CONTENT_TYPES = (
    "text/html", "application/xhtml+xml", "application/xml", "text/xml", "text/plain",
)

_TECHNOLOGIES: dict[str, tuple[str, ...]] = {
    "WordPress": (r"wp-content/", r'name=["\']generator["\'][^>]*wordpress'),
    "Shopify": (r"cdn\.shopify\.com", r"shopify\.theme"),
    "Webflow": (r"webflow\.(?:js|com)", r'content=["\']Webflow'),
    "Wix": (r"wixstatic\.com", r"wix\.com"),
    "Squarespace": (r"squarespace\.com", r"static1\.squarespace"),
    "HubSpot": (r"hs-scripts\.com", r"hubspot\.com"),
    "Marketo": (r"marketo\.(?:com|net)", r"munchkin\.js"),
    "Salesforce": (r"salesforce\.com", r"pardot"),
    "Segment": (r"cdn\.segment\.(?:com|io)",),
    "Google Analytics": (r"googletagmanager\.com/gtag", r"google-analytics\.com/analytics\.js"),
    "Google Tag Manager": (r"googletagmanager\.com/gtm",),
    "Intercom": (r"widget\.intercom\.io",),
    "Drift": (r"js\.driftt\.com",),
    "Zendesk": (r"zdassets\.com", r"zendesk\.com"),
    "HubSpot Forms": (r"forms\.hsforms\.net",),
    "React": (r"react(?:\.production)?(?:\.min)?\.js", r"data-reactroot"),
    "Next.js": (r"__NEXT_DATA__", r"/_next/static/"),
    "Vue.js": (r"vue(?:\.min)?\.js", r"data-v-[0-9a-f]{6}"),
    "Cloudflare": (r"cdnjs\.cloudflare\.com", r"cloudflare\.com"),
}

_ROLE_PATTERNS = (
    r"chief\s+[a-z]+\s+officer",
    r"ceo", r"cto", r"cfo", r"coo", r"cro", r"cpo", r"ciso",
    r"co[- ]?founder", r"founder", r"owner", r"president",
    r"vice\s+president", r"vp\b", r"head\s+of\s+[a-z ]{2,30}",
    r"managing\s+director", r"general\s+manager", r"director",
    r"principal", r"partner",
)
_ROLE_RE = re.compile(r"\b(?:" + "|".join(_ROLE_PATTERNS) + r")\b", re.I)

_NON_NAME_WORDS = frozenset({
    "team", "our", "about", "leadership", "contact", "services", "solutions",
    "company", "careers", "products", "customers", "partners", "news", "blog",
    "privacy", "terms", "home", "menu", "search", "login", "support", "sales",
    "marketing", "operations", "engineering", "security", "platform", "data",
    "cloud", "digital", "global", "group", "inc", "llc", "ltd", "corp",
    "read", "more", "learn", "view", "click", "submit", "download", "watch",
    "request", "book", "schedule",
})

_LEADERSHIP_FALSE_POSITIVE = re.compile(
    r"\b(?:former|formerly|previous|retired|testimonial|customer story|case study|"
    r"reviewed by|read more|learn more|all rights reserved|privacy policy|"
    r"terms of service)\b",
    re.I,
)
_DEPARTMENT_WORDS = frozenset({
    "engineering", "product", "sales", "marketing", "operations", "finance",
    "people", "human resources", "hr", "legal", "security", "data", "design",
    "technology", "customer success", "revenue", "research", "strategy",
})
_ORG_SCHEMA_TYPES = frozenset({
    "organization", "corporation", "localbusiness", "ngo", "governmentorganization",
    "educationalorganization", "medicalorganization", "sportsorganization",
    "professionalservice", "store", "restaurant",
})
_LEADERSHIP_RELATION_KEYS = frozenset({
    "employee", "employees", "founder", "founders", "member", "members",
})

_HEADING_SERVICES = re.compile(
    r"^(?:our\s+)?(?:services|what we do|solutions|capabilities|offerings)"
    r"(?:\s+(?:we offer|we provide|overview|include))?\s*:?\s*$",
    re.I,
)

_TEAM_SEGMENTS = _PAGE_KIND_SEGMENTS["team"]
_ABOUT_SEGMENTS = _PAGE_KIND_SEGMENTS["about"]
_CONTACT_SEGMENTS = ("contact", "contact-us", "locations", "offices")
_CAREERS_SEGMENTS = ("careers", "jobs", "join-us", "work-with-us", "open-positions")

_STANDARD_PATHS = {
    "about": ("/about", "/about-us", "/company", "/who-we-are"),
    "team": ("/team", "/leadership", "/about/team", "/people", "/our-team"),
    "contact": ("/contact", "/contact-us", "/locations"),
    "careers": ("/careers", "/jobs", "/join-us"),
}

_JOB_LINK_RE = re.compile(
    r'href=["\']([^"\']*/(?:careers?|jobs?|openings?|positions?)/[a-zA-Z0-9][a-zA-Z0-9_-]{2,}/?)["\']',
    re.I,
)
_NAV_LINK_RE = re.compile(r'(?is)<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>')


class UnsafeURLError(RuntimeError):
    """The target is not a public HTTP(S) destination."""


@dataclass
class FetchedPage:
    url: str
    status: int = 0
    body: str = ""
    content_type: str = ""
    error: str = ""
    # A body larger than the byte cap is kept, not discarded: the prefix is the
    # part of the page that carries navigation and structured data, and the cap
    # already bounds what was downloaded. `truncated` says so explicitly.
    truncated: bool = False
    # Every redirect followed to get here, as (status, from, to).
    redirects: tuple = ()


@dataclass
class SiteFact:
    field: str
    value: Any
    url: str
    excerpt: str
    confidence: str = "high"
    method: str = "reported"
    basis: str = ""  # how the value was established, where a rule must be named


@dataclass
class SiteProfile:
    status: str = "unreachable"
    base_url: str = ""
    facts: list[SiteFact] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def normalize_domain(value: str) -> str:
    """Bare lowercase host, without scheme, path or leading www."""
    raw = (value or "").strip().lower()
    if "://" in raw:
        raw = urlparse(raw).hostname or ""
    raw = raw.split("/")[0].split(":")[0]
    return raw[4:] if raw.startswith("www.") else raw


def _host_allowed(host: str, domain: str) -> bool:
    host = (host or "").lower().removeprefix("www.")
    return bool(host and (host == domain or host.endswith("." + domain)))


def _ip_is_public(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if address.is_private or address.is_loopback or address.is_link_local:
        return False
    if address.is_multicast or address.is_reserved or address.is_unspecified:
        return False
    return address.is_global


def _url_with_ip(parsed: Any, ip: str) -> str:
    """The same URL, with its host replaced by the validated connection IP."""
    host = f"[{ip}]" if ":" in ip else ip
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=host))


def _resolve_public_ips_sync(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeURLError(f"dns_error: {host}") from exc
    ips = sorted({info[4][0] for info in infos}, key=lambda ip: (":" in ip, ip))
    if not ips or not all(_ip_is_public(ip) for ip in ips):
        raise UnsafeURLError(f"non_public_address: {host}")
    return ips


def _validated_target(url: str, domain: str = "") -> tuple[str, str, list[str]]:
    """Validate one target and return its normalized URL, host, and public IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"unsupported_scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise UnsafeURLError("credentials_in_url")
    if parsed.fragment:
        parsed = parsed._replace(fragment="")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURLError("invalid_port") from exc
    if port not in (None, 80, 443):
        raise UnsafeURLError(f"unsupported_port: {port}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        raise UnsafeURLError(f"invalid_host: {host!r}")
    # IP literals are decided directly: a resolver cannot make 127.0.0.1 or
    # 169.254.169.254 public, and no request may target them.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        # IPv4-mapped IPv6 addresses inherit the safety classification
        # of their embedded IPv4 address.
        mapped = literal.ipv4_mapped if isinstance(literal, ipaddress.IPv6Address) else None
        checked_ip = mapped if mapped is not None else literal
        if not _ip_is_public(str(checked_ip)):
            raise UnsafeURLError(f"non_public_address: {host}")
        ips = [str(literal)]
    else:
        ips = _resolve_public_ips_sync(host)
    if domain and not _host_allowed(host, domain):
        raise UnsafeURLError(f"host_outside_domain: {host}")
    return urlunparse(parsed), host, ips


def validate_url(url: str, *, domain: str = "") -> str:
    """Validate one request target; returns the normalized URL.

    Rejects credentials, non-HTTP schemes, non-standard ports, hosts outside
    ``domain`` (when given), and any hostname that resolves to a non-public
    address. Every redirect hop goes through this again.
    """
    return _validated_target(url, domain)[0]


def _robots_rules(text: str, user_agent: str = "csgresearchbot") -> list[tuple[str, bool]]:
    """Retain the Allow/Disallow rules that apply to this agent."""
    rules: list[tuple[str, bool]] = []
    agents: list[str] = []
    in_rules = False
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(value.lower())
        elif key in {"allow", "disallow"}:
            in_rules = True
            if not any(agent == "*" or agent in user_agent for agent in agents):
                continue
            if value:
                rules.append((value, key == "allow"))
    return rules


def _robots_allows(rules: list[tuple[str, bool]], path: str) -> bool:
    best_len = -1
    allowed = True
    for pattern, is_allow in rules:
        if path.startswith(pattern) and len(pattern) > best_len:
            best_len = len(pattern)
            allowed = is_allow
    return allowed


def parse_robots(text: str, path: str = "/", user_agent: str = "csgresearchbot") -> bool:
    """True when ``path`` is allowed for our agent (conservative rule set)."""
    return _robots_allows(_robots_rules(text, user_agent), path)


def _strip_noncontent(html: str) -> str:
    return re.sub(
        r"(?is)<(script|style|noscript|svg|template|blockquote|figure)\b[^>]*>.*?</\1>",
        " ", html or "",
    )


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"(?s)<[^>]+>", " ", html or "")).split())


def _lines(html: str) -> list[str]:
    return [
        " ".join(unescape(re.sub(r"(?s)<[^>]+>", " ", block)).split())
        for block in re.findall(r"(?is)<(?:h[1-6]|p|li|div|span|td|address)\b[^>]*>.*?</(?:h[1-6]|p|li|div|span|td|address)>", _strip_noncontent(html))
    ]


_CHROME = re.compile(r"(?is)<(nav|footer|aside)\b[^>]*>.*?</\1>")
_HEADER = re.compile(r"(?is)<header\b[^>]*>.*?</header>")
_MENU = re.compile(r"(?is)<(ul|div)\b[^>]*(?:class|id|role)=[\"'][^\"']*(?:\bnav\b|navbar|navigation|\bmenu\b|megamenu|breadcrumb|cookie)[^\"']*[\"'][^>]*>.*?</\1>")
_HEADER_LINKS = 3


def _content_lines(html: str) -> list[str]:
    """Lines of the page body: menus, footers, sidebars and link-heavy headers
    list pages, not what the company offers or who works there."""
    body = _CHROME.sub(" ", html or "")
    body = _HEADER.sub(lambda m: " " if m.group(0).lower().count("<a ") >= _HEADER_LINKS else m.group(0), body)
    body = _MENU.sub(" ", body)
    return _lines(body)


def _meta_content(html: str, name: str) -> str:
    patterns = (
        rf'(?is)<meta\b[^>]*\bname=["\']{re.escape(name)}["\'][^>]*\bcontent=["\']([^"\']*)["\']',
        rf'(?is)<meta\b[^>]*\bproperty=["\']{re.escape(name)}["\'][^>]*\bcontent=["\']([^"\']*)["\']',
        rf'(?is)<meta\b[^>]*\bcontent=["\']([^"\']*)["\'][^>]*\b(?:name|property)=["\']{re.escape(name)}["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, html or "")
        if match:
            return " ".join(unescape(match.group(1)).split())
    return ""


def _meta_tag(html: str, name: str) -> str:
    """The verbatim meta tag for ``name`` (name or property), unescaped."""
    for match in re.finditer(r"(?is)<meta\b[^>]*>", html or ""):
        tag = match.group(0)
        if not re.search(
            rf'(?i)\b(?:name|property)=["\']{re.escape(name)}["\']', tag,
        ):
            continue
        return unescape(tag)
    return ""


def _link_href(html: str, rel: str) -> str:
    for match in re.finditer(r"(?is)<link\b[^>]*>", html or ""):
        tag = match.group(0)
        rel_match = re.search(r'(?i)\brel=["\']([^"\']+)["\']', tag)
        href_match = re.search(r'(?i)\bhref=["\']([^"\']+)["\']', tag)
        if rel_match and href_match and rel.lower() in rel_match.group(1).lower().split():
            return unescape(href_match.group(1)).strip()
    return ""


def _json_ld(html: str) -> list[Any]:
    blocks: list[Any] = []
    for match in re.finditer(
        r'(?is)<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html or ""
    ):
        try:
            data = json.loads(match.group(1).strip())
        except (json.JSONDecodeError, TypeError):
            continue
        blocks.extend(data if isinstance(data, list) else [data])
    return blocks


def _walk_json(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_json(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_json(value)


def _title(html: str) -> str:
    match = re.search(r"(?is)<title[^>]*>(.*?)</title>", html or "")
    return " ".join(unescape(match.group(1)).split()) if match else ""


def _detect_technologies(html: str) -> list[str]:
    found: list[str] = []
    for name, patterns in _TECHNOLOGIES.items():
        if any(re.search(pattern, html or "", re.I) for pattern in patterns):
            found.append(name)
    return sorted(found)


def _tech_excerpt(html: str, technologies: list[str]) -> str:
    if not technologies:
        return ""
    fragments = []
    for name, patterns in _TECHNOLOGIES.items():
        if name not in technologies:
            continue
        for pattern in patterns:
            match = re.search(pattern, html or "", re.I)
            if match:
                start = max(0, match.start() - 60)
                fragments.append((html or "")[start:match.end() + 60])
                break
    return " ".join(" ".join(fragment.split()) for fragment in fragments)[:500]


def _is_person_name(value: str) -> bool:
    tokens = (value or "").split()
    if any(token.strip(",.").lower() in _NON_NAME_WORDS for token in tokens):
        return False
    return site_extractors.is_person_name(value)


def _clean_title(value: str) -> str:
    title = " ".join((value or "").split()).strip(" ,;|-–—:")
    return title[:90]


def _excerpt_contains(excerpt: str, *values: str) -> bool:
    text = " ".join((excerpt or "").split()).casefold()
    return bool(text) and all(
        " ".join(value.split()).casefold() in text for value in values if value
    )


def _source_states(text: str, value: str) -> bool:
    """Whole-phrase check for a verbatim source line or structured value."""
    haystack = " ".join((text or "").split()).casefold()
    needle = " ".join((value or "").split()).casefold()
    if not haystack or not needle:
        return False
    pattern = rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])"
    return re.search(pattern, haystack) is not None


def _is_leadership_source(page: "FetchedPage") -> bool:
    """True for team/about/leadership pages, never a general blog or home page."""
    segments = [segment.lower() for segment in urlparse(page.url).path.split("/") if segment]
    if any(segment in _TEAM_SEGMENTS or segment in _ABOUT_SEGMENTS for segment in segments):
        return True
    title = _title(page.body).lower()
    return bool(re.search(
        r"\b(?:leadership|our team|meet the team|management|founders)\b", title,
    ))


def _is_leadership_line_source(page: "FetchedPage") -> bool:
    """Line pairs need an explicit team/leadership context, not just /about."""
    segments = [segment.lower() for segment in urlparse(page.url).path.split("/") if segment]
    if any(segment in _TEAM_SEGMENTS for segment in segments):
        return True
    headings = " ".join(_lines(page.body)[:3])
    text = f"{_title(page.body)} {headings}".lower()
    return bool(re.search(
        r"\b(?:leadership|our team|meet the team|management|founders)\b", text,
    ))


_SITE_LIST_SEGMENTS = ("locations", "stores", "store", "restaurants", "branches", "clinics", "offices")


def _is_hq_source(page: "FetchedPage") -> bool:
    path = urlparse(page.url).path.rstrip("/")
    if not path:
        return True
    segments = [segment.lower() for segment in path.split("/") if segment]
    # A single store's or branch's own page gives that branch's address.
    if any(segment in _SITE_LIST_SEGMENTS for segment in segments[:-1]):
        return False
    return any(
        segment in _ABOUT_SEGMENTS or segment in _CONTACT_SEGMENTS
        for segment in segments
    )


def _is_nav_or_cta(text: str) -> bool:
    normalized = " ".join((text or "").split()).strip(" \t\n,;|-–—:").lower()
    if not normalized or _claim_is_call_to_action(normalized):
        return True
    return normalized in {
        "read more", "learn more", "view all", "see all", "get started",
        "contact us", "book a demo", "request a demo", "sign up", "subscribe",
        "about", "about us", "careers", "contact", "team", "leadership",
        "privacy", "privacy policy", "terms", "terms of service",
    }


def _company_tokens(company: Company) -> set[str]:
    name = (company.name or "").casefold()
    domain = normalize_domain(company.domain or "").split(".", 1)[0]
    return {
        token for token in re.findall(r"[a-z0-9]+", f"{name} {domain}")
        if len(token) > 2
    }


_INDIVIDUAL_ROLE = re.compile(
    r"\b(?:principal|staff|senior|lead)\s+(?:[\w&]+\s+)?(?:designer|engineer|developer|consultant|scientist|analyst)\b",
    re.I)
_HOLDS_OFFICE = re.compile(r"\b(?:chief|founder|co-?founder|head|president|vp|director|officer|ceo|cto)\b", re.I)


def _leadership_title_is_invalid(title: str, company: Company) -> bool:
    if not title or _is_nav_or_cta(title) or _LEADERSHIP_FALSE_POSITIVE.search(title):
        return True
    if len(title.split()) > 12:
        return True            # a sentence that mentions a role
    if _INDIVIDUAL_ROLE.search(title) and not _HOLDS_OFFICE.search(title):
        return True
    # "CEO, Northwind Traders" is a testimonial attribution when Northwind is a
    # third party. A department ("Director, Engineering") or another role
    # ("CEO, Co-Founder") remains a normal title.
    attribution = re.match(r"^[^,]{2,60},\s*(.+)$", title)
    if attribution:
        suffix = attribution.group(1).strip()
        suffix_l = suffix.casefold()
        if (
            not _ROLE_RE.search(suffix)
            and suffix_l not in _DEPARTMENT_WORDS
            and not (_company_tokens(company) & set(re.findall(r"[a-z0-9]+", suffix_l)))
        ):
            return True
    return False


def _is_organization_node(node: dict[str, Any]) -> bool:
    types = node.get("@type")
    types = types if isinstance(types, list) else [types]
    return any(str(value or "").casefold() in _ORG_SCHEMA_TYPES for value in types)


def _walk_json_context(node: Any, parent: Any = None, parent_key: str = ""):
    """Yield every JSON node with the dict that contains it."""
    if isinstance(node, dict):
        yield node, parent, parent_key
        for key, value in node.items():
            yield from _walk_json_context(value, node, str(key))
    elif isinstance(node, list):
        for value in node:
            yield from _walk_json_context(value, parent, parent_key)


def _person_has_org_context(
    person: dict[str, Any], parent: Any, parent_key: str,
) -> bool:
    if isinstance(parent, dict) and _is_organization_node(parent) and parent_key in _LEADERSHIP_RELATION_KEYS:
        return True
    for key in ("worksFor", "affiliation", "memberOf"):
        value = person.get(key)
        values = value if isinstance(value, list) else [value]
        if any(isinstance(item, dict) and _is_organization_node(item) for item in values):
            return True
    return False


def _address_parts(address: dict[str, Any]) -> dict[str, str]:
    country = address.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name") or country.get("addressCountry")
    return {
        key: str(address.get(key) or "").strip()
        for key in ("addressLocality", "addressRegion", "addressCountry")
    } | ({"country_name": str(country or "").strip()} if country else {})


def _fact(
    field: str, value: Any, url: str, excerpt: str, *,
    structured: bool = False, **kwargs: Any,
) -> Optional[SiteFact]:
    """Build a fact only when the retrieved source states the value.

    ``structured`` is used for JSON-LD/verbatim line pairs where a legitimate
    short value ("Austin, TX") must still be exact. General prose keeps the
    model path's sentence-length negation-aware check.
    """
    if not url or not excerpt or _text_is_malformed(excerpt):
        return None
    if _has_malformed_text(value):
        return None
    # Contract wording on a company's own site is still not what it sells.
    if isinstance(value, list):
        value = usable_items(field, value, url) if all(isinstance(v, str) for v in value) else value
        if not value:
            return None
    elif isinstance(value, str) and offering_problem(field, value, url):
        return None
    values = value.values() if isinstance(value, dict) else [value]
    if any(
        _claim_is_call_to_action(str(part))
        for part in values if isinstance(part, str) and part
    ):
        return None
    if isinstance(value, str):
        if not value.strip():
            return None
        if structured:
            if not _source_states(excerpt, value):
                return None
        elif not _text_supports_value(value, excerpt):
            return None
    elif isinstance(value, dict):
        if not value:
            return None
        if structured:
            if not all(_source_states(excerpt, str(part)) for part in values if part):
                return None
        elif not all(
            _text_supports_value(str(part), excerpt) for part in values if part
        ):
            return None
    elif isinstance(value, list):
        if not value:
            return None
        # Every element of a list fact (product names, customers, address
        # parts) must be stated by the source, or the list is not evidence.
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                parts.extend(str(part) for part in item.values() if part)
            elif item is not None:
                parts.append(str(item))
        if not all(_source_states(excerpt, part) for part in parts if part):
            return None
    return SiteFact(field=field, value=value, url=url, excerpt=excerpt[:1200], **kwargs)


class SafeSiteFetcher:
    """HTTP client for public company sites.

    Every hop is DNS-validated and the request connects to that exact public
    IP, while HTTP Host and TLS SNI keep the original hostname. This closes the
    validation-to-connect DNS rebinding window. Redirects are followed
    manually so each target is validated; bodies are capped; a host is
    serialized with a delay.
    """

    def __init__(
        self,
        *,
        user_agent: str = USER_AGENT,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        per_host_delay: float = PER_HOST_DELAY_SECONDS,
        max_concurrency: int = 4,
        transport: Any = None,
    ) -> None:
        self.timeout = timeout
        self.per_host_delay = per_host_delay
        self._sem = asyncio.Semaphore(max_concurrency)
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last: dict[str, float] = {}
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            follow_redirects=False,
            transport=transport,
            headers={"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )

    async def __aenter__(self) -> "SafeSiteFetcher":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._client.aclose()

    async def fetch(self, url: str, *, max_bytes: int = MAX_BYTES, domain: str = "") -> FetchedPage:
        current = url
        hops: list[tuple[int, str, str]] = []
        for _ in range(MAX_REDIRECTS + 1):
            try:
                current, hostname, ips = await asyncio.to_thread(
                    _validated_target, current, domain,
                )
            except UnsafeURLError as exc:
                return FetchedPage(url=current, error=str(exc), redirects=tuple(hops))
            host = urlparse(current).netloc.lower()
            parsed = urlparse(current)
            pinned = _url_with_ip(parsed, ips[0])
            lock = self._host_locks.setdefault(host, asyncio.Lock())
            async with self._sem:
                async with lock:
                    gap = time.monotonic() - self._host_last.get(host, 0.0)
                    if gap < self.per_host_delay:
                        await asyncio.sleep(self.per_host_delay - gap)
                    try:
                        extensions = (
                            {"sni_hostname": hostname}
                            if parsed.scheme == "https" else {}
                        )
                        request = self._client.build_request(
                            "GET", pinned, headers={"Host": hostname},
                            extensions=extensions or None,
                        )
                        response = await self._client.send(request, stream=True)
                        try:
                            if response.status_code in (301, 302, 303, 307, 308):
                                location = response.headers.get("location", "")
                                if not location:
                                    return FetchedPage(url=current, status=response.status_code)
                                target = urljoin(current, location)
                                hops.append((response.status_code, current, target))
                                current = target
                                continue
                            content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                            if content_type and not content_type.startswith(_HTML_CONTENT_TYPES):
                                return FetchedPage(url=current, status=response.status_code,
                                                   content_type=content_type, error="invalid_content_type")
                            body = bytearray()
                            truncated = False
                            async for chunk in response.aiter_bytes():
                                body += chunk
                                if len(body) >= max_bytes:
                                    # Stop downloading and keep the bounded
                                    # prefix. Discarding the page here treated
                                    # every large real-world homepage as an
                                    # unreachable site.
                                    del body[max_bytes:]
                                    truncated = True
                                    break
                            encoding = response.charset_encoding or "utf-8"
                            try:
                                text = bytes(body).decode(encoding, errors="replace")
                            except LookupError:
                                text = bytes(body).decode("utf-8", errors="replace")
                            return FetchedPage(url=current, status=response.status_code,
                                               body=text, content_type=content_type,
                                               truncated=truncated, redirects=tuple(hops))
                        finally:
                            await response.aclose()
                    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                        return FetchedPage(url=current, error=f"transport_error: {type(exc).__name__}")
                    finally:
                        self._host_last[host] = time.monotonic()
        return FetchedPage(url=current, error="too_many_redirects")


_CHALLENGE_MARKERS = ("just a moment", "attention required", "cf-chl", "captcha", "access denied", "sgcaptcha")
# A real challenge page is a stub that asks the visitor to prove they are human.
# A normal page that embeds a captcha widget or mentions "access denied" in a
# script is not one, so a marker counts only on a page with almost no text.
_CHALLENGE_MAX_TEXT = 1500
_SCRIPTS_AND_STYLES = re.compile(r"(?is)<(script|style|noscript|svg)\b.*?</\1>")
_TAGS = re.compile(r"(?s)<[^>]+>")


def _visible_text_length(body: str) -> int:
    return len(" ".join(_TAGS.sub(" ", _SCRIPTS_AND_STYLES.sub(" ", body or "")).split()))


def _challenge_marker(page: FetchedPage) -> Optional[str]:
    """What identified this page as a bot challenge, or None if it is a page."""
    if page.status in (401, 403, 429, 503):
        return f"http_{page.status}"
    lowered = (page.body or "").lower()
    marker = next((m for m in _CHALLENGE_MARKERS if m in lowered), None)
    if marker and _visible_text_length(page.body) < _CHALLENGE_MAX_TEXT:
        return marker
    return None


def _challenged(page: FetchedPage) -> bool:
    return _challenge_marker(page) is not None


def _pick_links(html: str, base_url: str, domain: str) -> dict[str, str]:
    """Navigate the site's own menu, returning one link per section."""
    found: dict[str, str] = {}
    for match in _NAV_LINK_RE.finditer(html or ""):
        href, anchor = match.group(1).strip(), _text(match.group(2))
        absolute = urljoin(base_url + "/", href)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https") or not _host_allowed(parsed.hostname or "", domain):
            continue
        segments = [segment.lower() for segment in parsed.path.split("/") if segment]
        anchor_l = anchor.lower()
        if any(segment in _TEAM_SEGMENTS for segment in segments) or anchor_l in {
            "team", "leadership", "our team", "people", "management", "founders",
        }:
            found.setdefault("team", absolute)
        elif any(segment in _CONTACT_SEGMENTS for segment in segments) or anchor_l.startswith("contact"):
            found.setdefault("contact", absolute)
        elif any(segment in _CAREERS_SEGMENTS for segment in segments) or "career" in anchor_l:
            found.setdefault("careers", absolute)
        elif any(segment in _ABOUT_SEGMENTS for segment in segments) or anchor_l in {
            "about", "about us", "company", "who we are", "our story",
        }:
            found.setdefault("about", absolute)
    return found


def _extract_description(home: FetchedPage) -> Optional[SiteFact]:
    for key in ("description", "og:description", "twitter:description"):
        content = _meta_content(home.body, key)
        source = _meta_tag(home.body, key)
        if 40 <= len(content) <= 400 and source:
            fact = _fact("description", content, home.url, source)
            if fact:
                return fact
    return None


def _extract_website(home: FetchedPage, domain: str) -> Optional[SiteFact]:
    canonical = _link_href(home.body, "canonical")
    source = canonical
    if not canonical:
        canonical = _meta_content(home.body, "og:url")
        source = _meta_tag(home.body, "og:url")
    if not canonical or not source:
        return None
    absolute = urljoin(home.url, canonical)
    parsed = urlparse(absolute)
    try:
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username or parsed.password
        or port not in (None, 80, 443)
        or not _host_allowed(parsed.hostname or "", domain)
        or _text_is_malformed(canonical)
    ):
        return None
    value = urlunparse(parsed._replace(fragment=""))
    # The canonical/og:url attribute is the verbatim source; no DNS lookup is
    # needed or wanted for a value that is only stored, not fetched.
    return SiteFact(
        field="official_website", value=value, url=home.url, excerpt=source[:1200],
    )


def _lists_branches(url: str) -> bool:
    return any(s.lower() in _SITE_LIST_SEGMENTS for s in urlparse(url).path.split("/") if s)


def _extract_headquarters(pages: list[FetchedPage], names: tuple[str, ...] = ()) -> Optional[SiteFact]:
    for page in pages:
        if not _is_hq_source(page) or _lists_branches(page.url):
            continue
        for node in _walk_json(_json_ld(page.body)):
            if not _is_organization_node(node):
                continue
            for key in ("address", "location"):
                address = node.get(key)
                if not isinstance(address, dict):
                    continue
                parts = _address_parts(address)
                city, region, country = parts.get("addressLocality", ""), parts.get("addressRegion", ""), parts.get("country_name", "")
                if not city or not region:
                    continue
                value = {"city": city, "state": region}
                if country:
                    value["country"] = country
                excerpt = json.dumps(address, ensure_ascii=False, sort_keys=True, default=str)
                fact = _fact(
                    "headquarters", value, page.url, excerpt, structured=True,
                )
                if fact:
                    return fact
    # What the company says in words: "Headquarters: Austin, TX".
    for page in pages:
        if not _is_hq_source(page):
            continue
        said = site_extractors.headquarters_statement(page.body, names)
        if said:
            fact = _fact("headquarters", said[0], page.url, said[1], structured=True)
            if fact:
                return fact
    for page in pages:
        # An <address> on a locations page, or one of several, is a branch.
        if not _is_hq_source(page) or _lists_branches(page.url):
            continue
        if len({_text(a) for a in re.findall(r"(?is)<address\b[^>]*>(.*?)</address>", page.body)}) > 1:
            continue
        for match in re.finditer(r"(?is)<address\b[^>]*>(.*?)</address>", page.body):
            address_text = _text(match.group(1))
            city_match = re.search(r"([A-Z][A-Za-z .'-]{2,40}),\s*([A-Z]{2})\b", address_text)
            if not city_match:
                continue
            fact = _fact(
                "headquarters",
                {"city": city_match.group(1).strip(), "state": city_match.group(2)},
                page.url,
                address_text,
                structured=True,
            )
            if fact:
                return fact
    return None


def _people_from_schema(pages: list[FetchedPage], company: Company) -> list[SiteFact]:
    facts: list[SiteFact] = []
    seen: set[tuple[str, str]] = set()
    for page in pages:
        if not _is_leadership_source(page):
            continue
        for block in _json_ld(page.body):
            for node, parent, parent_key in _walk_json_context(block):
                types = node.get("@type")
                types = types if isinstance(types, list) else [types]
                if "Person" not in types:
                    continue
                if not _person_has_org_context(node, parent, parent_key):
                    continue
                name = str(node.get("name") or "").strip()
                title = _clean_title(str(node.get("jobTitle") or ""))
                if not _is_person_name(name) or not title or not _ROLE_RE.search(title):
                    continue
                if _leadership_title_is_invalid(title, company):
                    continue
                key = (name.casefold(), title.casefold())
                if key in seen:
                    continue
                seen.add(key)
                claim: dict[str, Any] = {"name": name, "title": title}
                # A bio and a profile link are only usable when the site states
                # them in the same structured node the name came from.
                bio = str(node.get("description") or "").strip()
                if 20 <= len(bio) <= 600 and not _text_is_malformed(bio):
                    claim["bio"] = bio
                profile_url = node.get("url") or node.get("sameAs")
                if isinstance(profile_url, list):
                    profile_url = next(
                        (item for item in profile_url if isinstance(item, str)), "",
                    )
                if isinstance(profile_url, str) and profile_url.startswith(
                    ("http://", "https://")
                ):
                    claim["profile_url"] = profile_url.strip()
                fact = _fact(
                    "leadership", claim, page.url,
                    json.dumps(node, ensure_ascii=False, sort_keys=True, default=str),
                    structured=True, confidence="high",
                )
                if fact:
                    facts.append(fact)
    return facts


def _people_from_lines(pages: list[FetchedPage], company: Company) -> list[SiteFact]:
    facts: list[SiteFact] = []
    seen: set[str] = set()
    for page in pages:
        if not _is_leadership_line_source(page):
            continue
        lines = [line for line in _content_lines(page.body) if line]
        for index, line in enumerate(lines):
            if (
                not _is_person_name(line) or line.casefold() in seen
                or _is_nav_or_cta(line)
            ):
                continue
            for candidate in lines[index + 1:index + 4]:
                # "Learn more" ends one person's card; a title beyond it is
                # someone else's.
                if _is_nav_or_cta(candidate) or (_is_person_name(candidate) and candidate != line):
                    break
                title = _clean_title(candidate)
                if not title or len(title) > 90 or not _ROLE_RE.search(title):
                    continue
                if (
                    re.search(r"\b(?:said|says|testimonial|customer|client)\b", title, re.I)
                    or _leadership_title_is_invalid(title, company)
                ):
                    break
                seen.add(line.casefold())
                fact = _fact(
                    "leadership", {"name": line, "title": title}, page.url,
                    f"{line}\n{title}", structured=True, confidence="medium",
                )
                if fact:
                    facts.append(fact)
                break
    return facts


def _is_editorial(url: str) -> bool:
    """An article, event or customer story: it is about something else."""
    segments = page_selection.segments(page_selection.without_locale(url))
    return bool(segments) and segments[0] in _EDITORIAL_ROOTS


def _is_people_page(url: str) -> bool:
    """The home page, or a team or about page."""
    segments = [s.lower() for s in urlparse(url).path.split("/") if s]
    if _is_editorial(url):
        return False
    return not segments or any(s in _TEAM_SEGMENTS or s in _ABOUT_SEGMENTS for s in segments)


def _people_from_sections(pages: list[FetchedPage], company: Company) -> list[SiteFact]:
    """Name-and-title lists under a leadership heading, or on a team page."""
    facts: list[SiteFact] = []
    own = {_squash(company.name or ""), _squash(company.domain.split(".")[0])}
    for page in pages:
        if _is_editorial(page.url):
            continue
        segments = [s.lower() for s in urlparse(page.url).path.split("/") if s]
        team_page = any(s in _TEAM_SEGMENTS for s in segments)
        if segments and not team_page and not any(s in _ABOUT_SEGMENTS for s in segments):
            continue
        for name, title, excerpt in site_extractors.people_in_sections(page.body, team_page=team_page):
            title = _clean_title(title)
            # "Acme Tools" is a product of Acme, not a person.
            if (not _is_person_name(name) or _squash(name) in own or _squash(name.split()[0]) in own
                    or _is_nav_or_cta(name)
                    or _leadership_title_is_invalid(title, company)):
                continue
            fact = _fact("leadership", {"name": name, "title": title}, page.url, excerpt,
                         structured=True, confidence="medium")
            if fact:
                facts.append(fact)
    return facts


def _statement_names(company: Company) -> tuple[str, ...]:
    """What the company calls itself, including a proven new brand."""
    rebrand = ((company.research_outcomes or {}).get("_identity") or {}).get("rebrand") or {}
    names = [company.name or "", company.domain.split(".")[0], str(rebrand.get("new_name") or "")]
    return tuple(n for n in names if len(n) >= 3)


def _extract_statements(pages: list[FetchedPage], company: Company) -> list[SiteFact]:
    """Founding year, owner, offices and new name, as the company's pages put them."""
    names = _statement_names(company)
    facts: list[SiteFact] = []
    found: set[str] = set()

    def add(field: str, value: Any, url: str, excerpt: str) -> None:
        if field in found:
            return
        fact = _fact(field, value, url, excerpt, structured=True, confidence="medium")
        if fact:
            found.add(field)
            facts.append(fact)

    rebrand = ((company.research_outcomes or {}).get("_identity") or {}).get("rebrand")
    if isinstance(rebrand, dict) and rebrand.get("new_name") and rebrand.get("statement"):
        add("trading_name", rebrand["new_name"], rebrand.get("url") or "", rebrand["statement"])
    for page in pages:
        if _is_editorial(page.url):
            continue
        kind = _page_kind(page.url) if urlparse(page.url).path.strip("/") else "home"
        if kind in {"home", "about", "team"}:
            parent = site_extractors.parent_statement(page.body, names)
            if parent:
                add("parent_company", parent[0], page.url, parent[1])
            founded = site_extractors.founded_statement(page.body, names)
            if founded and founded[0] <= datetime.now(timezone.utc).year:
                add("founded_year", founded[0], page.url, founded[1])
        if kind in {"home", "about", "contact", "careers"}:
            offices = site_extractors.office_list(page.body)
            if offices:
                add("locations", offices[0], page.url, offices[1][:1200])
    for page in pages:
        if _is_editorial(page.url):
            continue
        own_host = normalize_domain(urlparse(page.url).hostname or "")
        products = site_extractors.product_links(
            page.body, page.url, lambda host: _host_allowed(host, own_host))
        if products:
            add("products", products[0], page.url, products[1])
            break
    return facts


def _extract_services(pages: list[FetchedPage]) -> Optional[SiteFact]:
    for page in pages:
        if is_legal_page(page.url):
            continue
        if any(
            segment.lower() in _CAREERS_SEGMENTS
            for segment in urlparse(page.url).path.split("/") if segment
        ):
            continue
        lines = [line for line in _content_lines(page.body) if 2 <= len(line) <= 120]
        for index, line in enumerate(lines):
            if not _HEADING_SERVICES.match(line):
                continue
            items: list[str] = []
            for candidate in lines[index + 1:index + 9]:
                if _HEADING_SERVICES.match(candidate):
                    break
                if (
                    3 <= len(candidate) <= 90
                    and not _ROLE_RE.search(candidate)
                    and not _is_nav_or_cta(candidate)
                    and not is_navigation_label(candidate)
                    and not _text_is_malformed(candidate)
                ):
                    items.append(candidate)
                if len(items) >= 4:
                    break
            if len(items) < 2:
                continue
            value = "; ".join(items[:3])[:240]
            if offering_problem("services", value, page.url):
                continue
            excerpt = "\n".join([line, *items])
            if all(_source_states(excerpt, item) for item in items[:3]):
                return SiteFact(
                    field="services", value=value, url=page.url, excerpt=excerpt[:1200],
                )
    return None


def _extract_careers(html_pages: list[FetchedPage], domain: str) -> dict[str, Any]:
    careers_url = ""
    links = _pick_links(html_pages[0].body if html_pages else "", html_pages[0].url if html_pages else "", domain)
    careers_url = links.get("careers", "")
    job_links: list[str] = []
    for page in html_pages:
        for href in _JOB_LINK_RE.findall(page.body):
            absolute = urljoin(page.url, href)
            if _host_allowed(urlparse(absolute).hostname or "", domain) and absolute not in job_links:
                job_links.append(absolute)
    return {
        "careers_url": careers_url,
        "job_link_count": len(job_links),
        "job_links": job_links[:5],
    }


def extract_facts(
    company: Company, domain: str, pages: list[FetchedPage], *, has_home: bool = True,
) -> list[SiteFact]:
    """Extract every fact the official pages state directly.

    Structured data comes first, so where it and the page text both answer a
    single-valued field, the structured value is the one applied.
    """
    if not pages:
        return []
    home = pages[0] if has_home else None
    facts: list[SiteFact] = []
    for fact in (
        _extract_website(home, domain) if home else None,
        _extract_description(home) if home else None,
        _extract_headquarters(pages, _statement_names(company)),
        _extract_services(pages),
    ):
        if fact:
            facts.append(fact)
    facts.extend(_people_from_schema(pages, company))
    sectioned = _people_from_sections(pages, company)
    facts.extend(sectioned)
    # The looser line reading only covers pages the section reading found
    # nobody on, and only pages that are about the company's people.
    covered = {fact.url for fact in sectioned}
    facts.extend(_people_from_lines(
        [p for p in pages if p.url not in covered and _is_people_page(p.url)], company))
    for extra in (
        _extract_organization(pages),
        _extract_products(pages),
        _extract_customers(pages, company.name or ""),
        _extract_profile_links(home, domain) if home else [],
        _extract_statements(pages, company),
    ):
        facts.extend(extra)
    return facts


def _dedupe_facts(facts: list[SiteFact]) -> list[SiteFact]:
    unique: list[SiteFact] = []
    seen: set[tuple] = set()
    for fact in facts:
        if fact.field == "leadership" and isinstance(fact.value, dict):
            # One person once, with the title from the strongest source.
            key = (fact.field, " ".join(str(fact.value.get("name") or "").split()).casefold())
        else:
            key = (fact.field, json.dumps(fact.value, sort_keys=True, default=str))
        if key in seen:
            continue
        seen.add(key)
        unique.append(fact)
    return unique


async def _resolve_site(
    fetcher: Any, domain: str,
) -> tuple[Optional[FetchedPage], str, list[dict[str, Any]], list[tuple[str, bool]]]:
    attempts: list[dict[str, Any]] = []
    challenged_rules: Optional[list[tuple[str, bool]]] = None
    for base in (f"https://{domain}", f"https://www.{domain}", f"http://{domain}"):
        robots = await fetcher.fetch(base + "/robots.txt", max_bytes=MAX_ROBOTS_BYTES, domain=domain)
        robots_status = "missing" if robots.status == 404 else "error" if robots.error else "present"
        rules = _robots_rules(robots.body) if robots.status == 200 and robots.body else []
        if rules and not _robots_allows(rules, "/"):
            attempts.append({"url": base, "status": "blocked_by_robots"})
            continue
        page = await fetcher.fetch(base, domain=domain)
        attempts.append({"url": base, "status": page.status or page.error or "error"})
        if page.error:
            continue
        marker = _challenge_marker(page)
        if marker:
            # One host being walled off says nothing about the others: the bare
            # domain is often served by a different edge than the www host.
            attempts[-1]["status"] = "challenged"
            attempts[-1]["marker"] = marker
            challenged_rules = challenged_rules if challenged_rules is not None else rules
            continue
        if page.status == 200 and page.body:
            return page, robots_status, attempts, rules
    if challenged_rules is not None:
        return None, "challenged", attempts, challenged_rules
    return None, "unreachable", attempts, []


@dataclass
class SiteRead:
    """What one crawl of the company's own site fetched, before anything is read from it."""

    metadata: dict[str, Any]
    home: Optional[FetchedPage] = None
    pages: list[FetchedPage] = field(default_factory=list)
    crawl_domain: str = ""
    retrieved_at: str = ""


# A crawl read before the model is asked is reused by the profiling pass that
# follows it, so the site is fetched once. Entries are taken, not shared, and
# expire so an abandoned one cannot be served to a later run.
_PREFETCHED: dict[str, tuple[float, SiteRead]] = {}
_PREFETCH_TTL_SECONDS = 1800.0


def stash_read(domain: str, read: SiteRead) -> None:
    now = time.monotonic()
    for key in [k for k, (at, _r) in _PREFETCHED.items() if now - at > _PREFETCH_TTL_SECONDS]:
        _PREFETCHED.pop(key, None)
    _PREFETCHED[normalize_domain(domain)] = (now, read)


def take_read(domain: str) -> Optional[SiteRead]:
    entry = _PREFETCHED.pop(normalize_domain(domain), None)
    if entry is None or time.monotonic() - entry[0] > _PREFETCH_TTL_SECONDS:
        return None
    return entry[1]


def _off_domain_host(attempts: list[dict[str, Any]]) -> Optional[str]:
    """The one other host every attempt to reach the site was sent to, if any."""
    hosts = {
        str(a.get("status", "")).split(":", 1)[1].strip().lower().removeprefix("www.")
        for a in attempts if str(a.get("status", "")).startswith("host_outside_domain:")
    }
    return next(iter(hosts)) if len(hosts) == 1 and len(attempts) == sum(
        1 for a in attempts if str(a.get("status", "")).startswith("host_outside_domain:")) else None


async def _read_fallback_pages(
    fetcher: Any, read: SiteRead, domain: str, rules: list[tuple[str, bool]],
) -> None:
    """A wall in front of the home page does not always cover the rest of the site.

    A few conventional pages are tried, then pages the sitemap lists, then the
    company's other subdomains: each once, only where robots.txt allows, and
    with the same honest user agent. A refusal is not worked around. What is
    read is the company's own page, so facts it states are kept.
    """
    failures = 0
    for path in _FALLBACK_PATHS:
        if failures >= _FALLBACK_MAX_FAILURES:
            break
        if not _robots_allows(rules, path):
            continue
        page = await fetcher.fetch(f"https://{domain}{path}", domain=domain)
        marker = _challenge_marker(page)
        ok = page.status == 200 and bool(page.body) and not marker
        read.metadata["pages"].append({
            "url": page.url or f"https://{domain}{path}", "status": page.status or page.error or "error",
            "kind": _page_kind(path) or "other", "fallback": True, **({"challenge": marker} if marker else {}),
        })
        if ok:
            read.pages.append(page)
            failures = 0
        else:
            failures += 1

    async def keep(url: str, kind: str) -> bool:
        page = await fetcher.fetch(url, domain=domain)
        marker = _challenge_marker(page)
        ok = page.status == 200 and bool(page.body) and not marker
        read.metadata["pages"].append({
            "url": page.url or url, "status": page.status or page.error or "error", "kind": kind,
            "fallback": True, **({"challenge": marker} if marker else {}),
        })
        if ok and page.url not in {p.url for p in read.pages}:
            read.pages.append(page)
        return ok

    started = time.monotonic()
    tried = {(urlparse(p["url"]).path or "/").rstrip("/") for p in read.metadata["pages"]}
    recency: dict[str, str] = {}
    listed = await _sitemap_urls(fetcher, f"https://{domain}", domain, recency)
    read.metadata["sitemap_url_count"] = len(listed)
    candidates = [(kind, url) for url in listed if (kind := _page_kind(url))]
    failures = 0
    for kind, url in page_selection.choose(
            candidates, home_url=f"https://{domain}", kind_segments=_PAGE_KIND_SEGMENTS, recency=recency):
        if (failures >= _FALLBACK_MAX_FAILURES or len(read.pages) >= MAX_PAGES // 2
                or time.monotonic() - started > MAX_RESPONSE_SECONDS / 2):
            break
        path = urlparse(url).path or "/"
        if path.rstrip("/") in tried or not _robots_allows(rules, path):
            continue
        tried.add(path.rstrip("/"))
        failures = 0 if await keep(url, kind) else failures + 1
    for sub in _FALLBACK_SUBDOMAINS:
        if time.monotonic() - started > MAX_RESPONSE_SECONDS:
            break
        host = f"https://{sub}.{domain}"
        robots = await fetcher.fetch(host + "/robots.txt", max_bytes=MAX_ROBOTS_BYTES, domain=domain)
        if robots.error:
            continue            # no such subdomain, or it cannot be reached
        if robots.status == 200 and not _robots_allows(_robots_rules(robots.body), "/"):
            continue
        await keep(host + "/", _page_kind(host + f"/{sub}") or "other")
    read.metadata["fallback_pages_read"] = len(read.pages)


async def read_site(
    company: Company,
    *,
    fetcher: Any = None,
    now: Optional[datetime] = None,
) -> Optional[SiteRead]:
    """Crawl the company's own site and keep the pages. Reads nothing from them.

    Returns ``None`` only when the company has no usable domain. A site that
    cannot be read is still a result: its metadata says why.
    """
    domain = normalize_domain(company.domain)
    if not domain or "." not in domain:
        return None
    now = now or datetime.now(timezone.utc)
    retrieved_at = now.isoformat()
    own_fetcher = fetcher is None
    fetcher = fetcher or SafeSiteFetcher()
    metadata: dict[str, Any] = {
        "status": "unreachable",
        "extractor": EXTRACTOR_VERSION,
        "retrieved_at": retrieved_at,
        "pages": [],
        "fields": {},
    }
    read = SiteRead(metadata=metadata, crawl_domain=domain, retrieved_at=retrieved_at)
    try:
        home, robots_status, attempts, robots_rules = await _resolve_site(fetcher, domain)
        crawl_domain = domain
        if home is None:
            # The company's own domain may redirect to the brand it now uses.
            # That is the same company's site, but only when the redirect was
            # proven (aliases.resolve_identity) rather than assumed.
            from ..aliases import resolve_identity, stored_aliases
            await resolve_identity(company, fetcher)
            for alias in stored_aliases(company):
                home, robots_status, more, robots_rules = await _resolve_site(fetcher, alias)
                attempts = [*attempts, *more]
                if home is not None:
                    crawl_domain = alias
                    metadata["alias"] = alias
                    break
        blocked = bool(attempts) and all(
            attempt.get("status") == "blocked_by_robots" for attempt in attempts
        )
        metadata["robots"] = "disallowed" if blocked else robots_status
        metadata["attempts"] = attempts
        read.crawl_domain = crawl_domain
        if home is None:
            redirected_to = _off_domain_host(attempts)
            metadata["status"] = "challenged" if robots_status == "challenged" else (
                "blocked_by_robots" if blocked else (
                    "redirected_off_domain" if redirected_to else "unreachable")
            )
            if redirected_to:
                # Not an outage: the address now belongs to another organisation,
                # which is the first sign of an acquisition or a rebrand. It is
                # recorded as a signal, never as proof that they are the same company.
                metadata["redirects_to"] = redirected_to
                identity = company.research_outcomes.get("_identity")
                if isinstance(identity, dict):
                    identity["redirects_to"] = redirected_to
                    identity["signal"] = "site_redirects_to_another_organisation"
            for field_name in ("official_website", "description", "headquarters", "leadership", "services"):
                metadata["fields"][field_name] = "site_unreachable"
            if metadata["status"] == "challenged":
                await _read_fallback_pages(fetcher, read, crawl_domain, robots_rules)
            return read

        base_url = home.url
        metadata["base_url"] = base_url
        read.home = home
        links = _pick_links(home.body, base_url, crawl_domain)
        read.pages = [home]
        metadata["pages"].append({"url": home.url, "status": home.status, "kind": "home"})
        recency: dict[str, str] = {}
        sitemap_urls = await _sitemap_urls(fetcher, base_url, crawl_domain, recency)
        metadata["sitemap_url_count"] = len(sitemap_urls)

        crawl_started = time.monotonic()
        fetched_paths: set[str] = {(urlparse(home.url).path or "/").rstrip("/")}
        queue = _prioritized_pages(home, links, sitemap_urls, crawl_domain, recency)
        followed = 0
        while queue:
            kind, url = queue.pop(0)
            if len(read.pages) >= MAX_PAGES:
                break
            if time.monotonic() - crawl_started > MAX_RESPONSE_SECONDS:
                metadata["crawl_stopped"] = "time_budget"
                break
            path = urlparse(url).path or "/"
            if path.rstrip("/") in fetched_paths:
                continue
            fetched_paths.add(path.rstrip("/"))
            if not _robots_allows(robots_rules, path):
                metadata["pages"].append({
                    "url": url, "status": "blocked_by_robots", "kind": kind,
                })
                continue
            page = await fetcher.fetch(url, domain=crawl_domain)
            marker = _challenge_marker(page)
            metadata["pages"].append({
                "url": url, "status": page.status or page.error or "error", "kind": kind,
                "truncated": page.truncated, **({"challenge": marker} if marker else {}),
            })
            # A page that fails costs only itself: earlier pages stay.
            if page.status == 200 and page.body and not marker:
                read.pages.append(page)
                if kind in {"about", "team", "news"} and followed < MAX_FOLLOWED_LINKS:
                    more = [(k, u) for k, u in _linked_from(page, crawl_domain, home.url)
                            if (urlparse(u).path or "/").rstrip("/") not in fetched_paths]
                    more = more[:MAX_FOLLOWED_LINKS - followed]
                    followed += len(more)
                    queue = [*more, *(item for item in queue if item not in more)]
        metadata["careers_pages"] = [
            p["url"] for p in metadata["pages"] if p.get("kind") == "careers" and p.get("status") == 200]
        metadata["status"] = "read"
        return read
    except Exception as exc:  # a site failure must never break enrichment
        metadata["status"] = "error"
        metadata["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return read
    finally:
        if own_fetcher:
            await fetcher.__aexit__(None, None, None)


async def profile_official_site(
    company: Company,
    *,
    fetcher: Any = None,
    now: Optional[datetime] = None,
    site: Optional[SiteRead] = None,
) -> Optional[dict[str, Any]]:
    """Fetch and extract official-site facts, appending evidence to ``company``.

    Returns the retrieval metadata that callers store under
    ``research_outcomes["_site_profile"]``. Returns ``None`` only when the
    company has no usable domain. ``site`` is a crawl already read (see
    ``read_site``); without one, the site is crawled here.
    """
    domain = normalize_domain(company.domain)
    if not domain or "." not in domain:
        return None
    site = site or take_read(domain)
    if site is None:
        site = await read_site(company, fetcher=fetcher, now=now)
    if site is None:
        return None
    metadata = site.metadata
    retrieved_at = site.retrieved_at
    try:
        if metadata.get("status") in ("error",):
            return metadata
        if site.home is None:
            # The home page was refused; other pages of the site were not.
            if site.pages:
                walled = _dedupe_facts(_with_headquarters_check(
                    company, site.pages, extract_facts(company, site.crawl_domain, site.pages, has_home=False), metadata))
                applied = _apply_facts(company, walled, retrieved_at=retrieved_at)
                recency.reconcile(company)
                metadata["fields"].update({field_name: "accepted" for field_name in applied})
            return metadata
        home, pages, crawl_domain = site.home, site.pages, site.crawl_domain
        facts = _dedupe_facts(_with_headquarters_check(
            company, pages, extract_facts(company, crawl_domain, pages), metadata))
        careers = _extract_careers(pages, crawl_domain)
        if careers.get("careers_url") and not company.careers_url:
            # A first-party careers URL discovered on the official site is
            # operational provenance for the ATS/jobs stage, not a researched
            # field; it must never overwrite a link already supplied by a
            # stronger source.
            company.careers_url = careers["careers_url"]
        technologies = _detect_technologies(home.body)
        metadata.update({
            "status": "ok",
            "careers_url": careers["careers_url"],
            "job_link_count": careers["job_link_count"],
            "technologies": technologies,
        })
        applied = _apply_facts(company, facts, retrieved_at=retrieved_at)
        # The company's page may settle who holds an office, or name its owner.
        recency.reconcile(company)
        _append_informational_evidence(
            company, home.url, careers, technologies, home.body, retrieved_at
        )

        metadata["fields"] = {
            fact.field: ("accepted" if fact.field in applied else "already_verified")
            for fact in facts
        }
        for field_name in (
            "official_website", "description", "headquarters", "leadership",
            "services", *SITE_FIELD_CRITERIA,
        ):
            metadata["fields"].setdefault(field_name, "missing_on_site")
        metadata["page_types"] = sorted({
            page["kind"] for page in metadata["pages"] if page.get("kind")
        })
        return metadata
    except Exception as exc:  # a site failure must never break enrichment
        metadata["status"] = "error"
        metadata["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return metadata


def prompt_context(company: Company, read: SiteRead, *, limit: int = 3000) -> str:
    """What the company's own pages just stated, as aiming context for the model.

    It is not a verified claim and the model is told not to cite it: it names
    the people, places and products worth searching for, so the first search is
    aimed instead of generic. Nothing here is stored as a fact.
    """
    if read is None or not read.pages:
        return ""
    try:
        facts = _dedupe_facts(extract_facts(
            company, read.crawl_domain, read.pages, has_home=read.home is not None))
    except Exception:
        return ""
    lines: list[str] = []

    def values(field: str) -> list[Any]:
        return [f.value for f in facts if f.field == field]

    for field, label in (("description", "description"), ("legal_name", "legal name"),
                         ("trading_name", "now trades as"),
                         ("founded_year", "founded"), ("parent_company", "parent company")):
        found = values(field)
        if found:
            lines.append(f"- {label}: {str(found[0])[:200]}")
    hq = values("headquarters")
    if hq:
        lines.append("- headquarters: " + (", ".join(str(v) for v in hq[0].values() if v)
                                           if isinstance(hq[0], dict) else str(hq[0]))[:160])
    people = []
    for person in values("leadership"):
        if isinstance(person, dict) and person.get("name"):
            people.append(f"{person['name']} ({person.get('title') or 'title not stated'})")
    if people:
        lines.append("- people named on its team pages: " + "; ".join(people[:10]))
    for field, label, cap in (("products", "products", 8), ("customers", "customers named", 8),
                              ("locations", "locations", 6)):
        found = values(field)
        flat = [str(x) for v in found for x in (v if isinstance(v, list) else [v])][:cap]
        if flat:
            lines.append(f"- {label}: " + ", ".join(flat)[:240])
    kinds = sorted({p.get("kind") for p in read.metadata.get("pages", []) if p.get("kind") and p.get("status") == 200})
    if read.metadata.get("redirects_to"):
        lines.append(f"- its web address now redirects to {read.metadata['redirects_to']} "
                     "(check for an acquisition or a rebrand)")
    if not lines:
        return ""
    text = ("READ FROM THE COMPANY'S OWN WEBSITE JUST NOW (use it to aim your searches; it is not yet a"
            " verified claim, so do not cite it as your source):\n" + "\n".join(lines))
    return text[:limit]


def _outcome_is_accepted(company: Company, field_name: str) -> bool:
    outcome = company.research_outcomes.get(field_name)
    return isinstance(outcome, dict) and outcome.get("status") == "accepted_and_mapped"


def _value_present(company: Company, field_name: str) -> bool:
    if field_name == "official_website":
        return bool(company.website and company.website.value)
    if field_name == "headquarters":
        return bool(company.headquarters and company.headquarters.value)
    if field_name == "description":
        return bool((company.description or "").strip())
    # leadership and services are stored as evidence only, so an accepted
    # outcome (checked by the caller) is the only thing that reserves them.
    return False


def _person_key(claim: Any) -> str:
    """The name in a leadership claim, however the claim is wrapped."""
    if isinstance(claim, dict) and isinstance(claim.get("leadership"), dict):
        claim = claim["leadership"]
    if not isinstance(claim, dict):
        return ""
    return " ".join(str(claim.get("name") or "").split()).casefold()


def _name_and_title(claim: Any) -> tuple[str, str]:
    if isinstance(claim, dict) and isinstance(claim.get("leadership"), dict):
        claim = claim["leadership"]
    claim = claim if isinstance(claim, dict) else {}
    return str(claim.get("name") or ""), str(claim.get("title") or "")


def _leaders_held(company: Company) -> dict[str, dict[str, Any]]:
    return {
        _person_key(item.get("claim")): item for item in company.research_evidence
        if isinstance(item, dict) and item.get("field") == "leadership" and _person_key(item.get("claim"))
    }


def _settle_person(company: Company, fact: SiteFact) -> bool:
    """Whether this person from the company's page should be added.

    Several leaders are several facts: one being known never hides the rest.
    Where another source already named this person with a different title, the
    company's own page is current and replaces it; the earlier record is kept
    on the field's history.
    """
    held = _leaders_held(company)
    name = _person_key(fact.value)
    existing = held.get(name) or next((
        item for item in held.values()
        if titles.same_person(*_name_and_title(item.get("claim")), *_name_and_title(fact.value))), None)
    if existing is None:
        return len(held) < MAX_PEOPLE
    if existing.get("verification_method") == SOURCE_NAME:
        return False
    claim = existing.get("claim") or {}
    claim = claim.get("leadership") if isinstance(claim.get("leadership"), dict) else claim
    old = " ".join(str(claim.get("title") or "").split()).casefold()
    new = " ".join(str(fact.value.get("title") or "").split()).casefold()
    if not new or old == new:
        return False
    outcome = company.research_outcomes.get("leadership")
    if isinstance(outcome, dict):
        outcome["superseded_people"] = [*(outcome.get("superseded_people") or []), existing]
        outcome["evidence_keys"] = [k for k in outcome.get("evidence_keys") or []
                                    if k != existing.get("evidence_key")]
    company.research_evidence.remove(existing)
    return True


def _same_website(stored: Any, stated: Any) -> bool:
    """The company's own page names the same web address (host) as the accepted value."""
    a, b = normalize_domain(str(stored or "")), normalize_domain(str(stated or ""))
    return bool(a) and a == b


def _place(value: Any) -> tuple[str, str]:
    if not isinstance(value, dict):
        return "", ""
    clean = lambda v: re.sub(r"[^a-z0-9 ]", "", str(v or "").casefold()).strip()  # noqa: E731
    state = geo_scope.normalize_state(value.get("state"))
    return clean(value.get("city")), (state or clean(value.get("state")))


def _state_agrees(a: str, b: str) -> bool:
    """Two states named on both sides are one state: ``Georgia`` and ``GA`` agree, so do ``Mich.`` and ``MI``
    (a traditional abbreviation agrees with the one state it begins); ``OH`` and ``GA`` never do."""
    clean = lambda v: re.sub(r"[^a-z0-9 ]", "", str(v or "").casefold()).strip()  # noqa: E731
    code_a, code_b = geo_scope.normalize_state(a), geo_scope.normalize_state(b)
    if code_a and code_b:
        return code_a == code_b
    for code, other in ((code_a, clean(b)), (code_b, clean(a))):
        name = clean(geo_scope.US_STATES.get(code or "", ""))
        if code and len(other) >= 3 and name.startswith(other):
            return True
    return clean(a) == clean(b)


def _same_headquarters(stored: Any, stated: Any) -> bool:
    """The company's own page names the same city and state as the accepted headquarters. A state that is
    stated on both sides must agree (``Georgia`` and ``GA`` are one state); a city that is missing never
    agrees."""
    (city_a, state_a), (city_b, state_b) = _place(stored), _place(stated)
    agree = not state_a or not state_b or state_a == state_b or _state_agrees(
        str((stored or {}).get("state") or ""), str((stated or {}).get("state") or ""))
    return bool(city_a) and city_a == city_b and agree


# --- confirming an accepted headquarters on the company's own pages ------------------------
#
# What the company says about where its headquarters is takes more shapes than the one labelled line the
# new-value extraction reads: a sentence in an About page, a careers FAQ or a press-release boilerplate, a
# labelled address on a contact page or in a footer, an Organization address in structured data, a page's
# location metadata. They are used here only to CHECK a headquarters the research already accepted:
#
# * a statement that names the accepted city (and the same state, when both say one) is stored as a
#   first-party source of that value, as the web address is (``_support_accepted_value``);
# * nothing accepted is changed, and a different place is never written over it;
# * when the company's own pages state a different place as THE headquarters, nothing is added (the pages
#   disagree with the value, or with each other): the disagreement is recorded in the site metadata for a
#   person, and counted by ``scripts/replay_evidence.py``.

_CITY_ALIASES = {"new york city": "new york", "nyc": "new york", "washington dc": "washington",
                 "washington d c": "washington", "saint louis": "st louis", "saint paul": "st paul"}


def _city_key(city: Any) -> str:
    key = re.sub(r"[^a-z0-9 ]", " ", str(city or "").casefold().replace(".", ""))
    key = re.sub(r"\bsaint\b", "st", " ".join(key.split()))
    return _CITY_ALIASES.get(key, key)


def _statement_matches(accepted: dict[str, Any], statement: "site_extractors.HqStatement") -> bool:
    """The page's headquarters is the accepted city (a street that ran into a labelled address block is
    allowed before it) and, where both name a state, the same state."""
    wanted, stated = _city_key(accepted.get("city")), _city_key(statement.city)
    if not wanted or not stated:
        return False
    if stated != wanted and not (statement.kind in ("label", "markup") and stated.endswith(" " + wanted)):
        return False
    state_a, state_b = str(accepted.get("state") or "").strip(), (statement.state or "").strip()
    return not state_a or not state_b or _state_agrees(state_a, state_b)


def _markup_places(page: "FetchedPage") -> list["site_extractors.HqStatement"]:
    """The one address an Organization's structured data gives, or its location metadata. Several addresses
    are branches, not a headquarters, and are not read."""
    found: list[site_extractors.HqStatement] = []
    for node in _walk_json(_json_ld(page.body)):
        if not _is_organization_node(node):
            continue
        addresses: list[Any] = []
        for key in ("address", "location"):
            value = node.get(key)
            if isinstance(value, dict) and isinstance(value.get("address"), (dict, str)):
                value = value["address"]
            addresses.extend(value if isinstance(value, list) else [value])
        addresses = [a for a in addresses if a]
        if len(addresses) != 1:
            continue
        address = addresses[0]
        if isinstance(address, dict):
            parts = _address_parts(address)
            city, region = parts.get("addressLocality", ""), parts.get("addressRegion", "")
        elif isinstance(address, str):
            tail = site_extractors._ADDRESS_TAIL.search(address)
            city, region = (tail.group("city").strip(), tail.group("state").strip()) if tail else ("", "")
        else:
            continue
        if city:
            found.append(site_extractors.HqStatement(
                city, region, json.dumps(address, ensure_ascii=False, sort_keys=True, default=str)[:400], "markup"))
    locality = _meta_content(page.body, "business:contact_data:locality") or _meta_content(page.body, "og:locality")
    region = _meta_content(page.body, "business:contact_data:region") or _meta_content(page.body, "og:region")
    if locality:
        found.append(site_extractors.HqStatement(
            locality, region, _meta_tag(page.body, "business:contact_data:locality")
            or _meta_tag(page.body, "og:locality") or locality, "markup"))
    return found


def _confirm_headquarters(company: Company, pages: list[FetchedPage]) -> tuple[Optional[SiteFact], dict[str, Any]]:
    """The company's own statement of the headquarters the research already accepted, and what its pages say
    when they say something else. ``({}``-metadata and no fact when no headquarters was accepted."""
    outcome = company.research_outcomes.get("headquarters")
    accepted = company.headquarters.value if company.headquarters else None
    if (not isinstance(outcome, dict) or outcome.get("status") != "accepted_and_mapped"
            or not isinstance(accepted, dict) or not accepted.get("city")):
        return None, {}
    names = _statement_names(company)
    groups: dict[tuple[str, str, str], list[tuple[FetchedPage, Any]]] = {}
    for page in pages:
        for statement in [*site_extractors.hq_statements(page.body, names), *_markup_places(page)]:
            groups.setdefault((page.url, statement.kind, statement.excerpt), []).append((page, statement))
    supporting: list[tuple[FetchedPage, Any]] = []
    contradicting: list[dict[str, Any]] = []
    for (url, kind, excerpt), members in groups.items():
        hit = next(((p, st) for p, st in members if _statement_matches(accepted, st)), None)
        if hit:
            supporting.append(hit)
        elif kind == "prose":
            # A sentence naming other places as the headquarters and not the accepted one. A labelled address
            # block ("Belgium (Global HQ)") is one of several offices and is not a contradiction.
            contradicting.append({"url": url, "excerpt": excerpt[:240],
                                  "places": [{"city": st.city, "state": st.state} for _, st in members]})
    check: dict[str, Any] = {"accepted": {k: accepted.get(k) for k in ("city", "state") if accepted.get(k)}}
    if contradicting:
        check.update(status="conflict", statements=contradicting[:3], supporting=len(supporting))
        return None, check
    if not supporting:
        check["status"] = "not_stated"
        return None, check
    supporting.sort(key=lambda hit: (not _is_hq_source(hit[0]), hit[0].url))
    page, statement = supporting[0]
    if _text_is_malformed(statement.excerpt):
        check["status"] = "not_stated"
        return None, check
    basis = f"stated_headquarters:{statement.kind}" + ("" if statement.state else ":state_not_stated")
    check.update(status="supported", source_url=page.url, excerpt=statement.excerpt[:240], basis=basis)
    return SiteFact(field="headquarters", value=dict(accepted), url=page.url, excerpt=statement.excerpt[:1200],
                    basis=basis), check


def _with_headquarters_check(company: Company, pages: list[FetchedPage], facts: list[SiteFact],
                             metadata: dict[str, Any]) -> list[SiteFact]:
    """Add the confirmation of the accepted headquarters to ``facts`` and record what the pages said."""
    fact, check = _confirm_headquarters(company, pages)
    if check:
        metadata["headquarters_check"] = check
    return [*facts, fact] if fact else facts


# Accepted fields whose value the company's own page can state word for word, and how "the same" is judged.
# Only single-valued facts: a list (services) or free text (description) is never "the same" as a page's, and
# those fields are also the ones compared for conflict, which a first-party line must never cause.
_FIRST_PARTY_SUPPORT = {
    "official_website": (lambda company: company.website.value if company.website else None, _same_website),
    "headquarters": (lambda company: company.headquarters.value if company.headquarters else None,
                     _same_headquarters),
}


def _site_evidence_item(company: Company, fact: SiteFact, criterion: str, evidence_key: str,
                        retrieved_at: str) -> dict[str, Any]:
    return {
        "evidence_key": evidence_key,
        "field": fact.field,
        "criterion": criterion,
        "claim": {fact.field: fact.value},
        "source_name": f"{company.name or company.domain} — official website",
        "source_url": fact.url,
        "excerpt": fact.excerpt,
        "evidence_type": "direct",
        "confidence": fact.confidence,
        "source_tier": 1,
        "verification_method": SOURCE_NAME,
        "retrieved_at": retrieved_at,
        **({"extraction": fact.basis} if fact.basis else {}),
    }


def _support_accepted_value(company: Company, fact: SiteFact, criterion: str, *, retrieved_at: str) -> bool:
    """The model already settled this field; the company's own page, read just now, states the same value.

    The page's statement is stored beside the model's as a first-party source of the field (it is the same
    evidence item an unsettled field would have been given). The accepted value, its status, its verification
    and every other source are untouched, and a page that states a different value adds nothing: it is neither
    a source for the accepted value nor a correction of it. Returns whether a source was added."""
    rule = _FIRST_PARTY_SUPPORT.get(fact.field)
    outcome = company.research_outcomes.get(fact.field)
    if rule is None or not isinstance(outcome, dict) or outcome.get("status") != "accepted_and_mapped":
        return False
    read, same = rule
    if not same(read(company), fact.value):
        return False
    evidence_key = _evidence_key(fact.field, criterion, {fact.field: fact.value}, fact.url, fact.excerpt)
    if any(isinstance(item, dict) and item.get("evidence_key") == evidence_key for item in company.research_evidence):
        return False
    company.research_evidence.append(_site_evidence_item(company, fact, criterion, evidence_key, retrieved_at))
    keys = list(outcome.get("evidence_keys") or [])
    if keys and evidence_key not in keys:  # no keys means the field is read from every item of the field
        outcome["evidence_keys"] = [*keys, evidence_key]
    return True


def _apply_facts(company: Company, facts: list[SiteFact], *, retrieved_at: str) -> set[str]:
    applied: set[str] = set()
    for fact in facts:
        criterion = (
            _FIELD_CRITERIA.get(fact.field)
            or SITE_FIELD_CRITERIA.get(fact.field)
        )
        if criterion is None:
            continue
        if fact.field == "leadership" and isinstance(fact.value, dict):
            if not _settle_person(company, fact):
                continue
        elif _outcome_is_accepted(company, fact.field) or _value_present(company, fact.field):
            _support_accepted_value(company, fact, criterion, retrieved_at=retrieved_at)
            continue
        rejected = company.research_outcomes.get(fact.field)
        if isinstance(rejected, dict) and rejected.get("status") == "found_but_rejected":
            code = rejected.get("reason_code") or _rejection_code(rejected.get("reason"))
            if code not in _UNGROUNDED_CODES:
                # The claim was refused on its merits (a conflict, a mismatched
                # financial concept, a host that is not the company's). What the
                # site says is shown to a reviewer; it never overturns that.
                company.research_outcomes[fact.field] = {**rejected, "site_candidate": {
                    "value": fact.value, "source_url": fact.url, "excerpt": fact.excerpt[:400],
                    "verification": SOURCE_NAME, "checked_at": retrieved_at}}
                continue
            # The claim could not be tied to a source; it was not found wrong.
            # The company's own page, read just now, states a value: that is
            # the strongest source there is, so it is accepted on its own.
            company.research_outcomes[fact.field] = {
                k: v for k, v in rejected.items()
                if k not in ("candidate", "reason", "reason_code", "site_candidate")}
        claim = {fact.field: fact.value}
        evidence_key = _evidence_key(fact.field, criterion, claim, fact.url, fact.excerpt)
        if not any(
            isinstance(item, dict) and item.get("evidence_key") == evidence_key
            for item in company.research_evidence
        ):
            company.research_evidence.append(
                _site_evidence_item(company, fact, criterion, evidence_key, retrieved_at))
        acceptance = {
            "status": "accepted_and_mapped",
            "criterion": criterion,
            "checked_at": retrieved_at,
            "reason": "stated on the company's own official page",
            "verification": SOURCE_NAME,
        }
        if fact.field not in _FIELD_CRITERIA:
            # Fields the model prompt does not request have no Company
            # attribute; the ledger itself is their storage (same JSONB
            # column, no schema change).
            acceptance["value"] = fact.value
        previous = company.research_outcomes.get(fact.field)
        if isinstance(previous, dict):
            if previous.get("status") == "accepted_and_mapped":
                # Another source settled the field first; adding a person does
                # not change how the field was established.
                acceptance = {}
            acceptance = {**previous, **acceptance}
            previous_keys = previous.get("evidence_keys")
            keys = list(previous_keys) if isinstance(previous_keys, list) else []
            if evidence_key not in keys:
                keys.append(evidence_key)
            acceptance["evidence_keys"] = keys
        company.research_outcomes[fact.field] = acceptance
        if fact.field == "official_website" and not company.website:
            company.website = ProvenanceValue(
                value=fact.value, source=SOURCE_NAME, url=fact.url,
                fetched_at=retrieved_at, method="reported", confidence="high",
            )
        elif fact.field == "headquarters" and not company.headquarters:
            company.headquarters = ProvenanceValue(
                value=fact.value, source=SOURCE_NAME, url=fact.url,
                fetched_at=retrieved_at, method="reported", confidence="high",
            )
        elif fact.field == "description" and not (company.description or "").strip():
            company.description = str(fact.value)
        applied.add(fact.field)
    if "leadership" in applied:
        from .. import recovery
        recovery.drop_confirmed_unconfirmed(company)
    if applied:
        from .. import recovery
        recovery.attach(company)
    return applied


def _append_informational_evidence(
    company: Company,
    home_url: str,
    careers: dict[str, Any],
    technologies: list[str],
    home_html: str,
    retrieved_at: str,
) -> None:
    """Store non-criteria facts (careers, tech) without claiming an outcome."""
    additions = []
    if careers.get("careers_url"):
        additions.append({
            "field": "careers_page",
            "claim": {"careers_page": careers["careers_url"]},
            "source_url": careers["careers_url"],
            "excerpt": careers["careers_url"],
        })
    if careers.get("job_link_count"):
        additions.append({
            "field": "job_links",
            "claim": {"job_link_count": careers["job_link_count"]},
            "source_url": careers.get("careers_url") or home_url,
            "excerpt": "; ".join(careers.get("job_links") or [])[:500],
        })
    if technologies:
        excerpt = _tech_excerpt(home_html, technologies)
        if excerpt:
            additions.append({
                # What the marketing site is built with, not what the company
                # builds on: kept apart so it is never shown or handed off as
                # its technology stack.
                "field": "website_technology",
                "claim": {"technologies": technologies},
                "source_url": home_url,
                "excerpt": excerpt,
            })
    for addition in additions:
        if any(
            isinstance(item, dict)
            and item.get("field") == addition["field"]
            and item.get("claim") == addition["claim"]
            for item in company.research_evidence
        ):
            continue
        company.research_evidence.append({
            **addition,
            "evidence_key": _evidence_key(
                addition["field"], "informational", addition["claim"],
                addition["source_url"], addition["excerpt"],
            ),
            "criterion": "informational",
            "source_name": f"{company.name or company.domain} — official website",
            "evidence_type": "direct",
            "confidence": "high",
            "source_tier": 1,
            "verification_method": SOURCE_NAME,
            "informational": True,
            "retrieved_at": retrieved_at,
        })



def _sitemap_locations(body: str) -> list[str]:
    return [
        unescape(loc).strip()
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body or "", re.I)
    ]


def _sitemap_dates(body: str) -> dict[str, str]:
    dates: dict[str, str] = {}
    for entry in re.findall(r"(?is)<url>(.*?)</url>", body or ""):
        loc = re.search(r"(?i)<loc>\s*([^<\s]+)\s*</loc>", entry)
        changed = re.search(r"(?i)<lastmod>\s*(\d{4}-\d{2}-\d{2})", entry)
        if loc and changed:
            dates[unescape(loc.group(1)).strip()] = changed.group(1)
    return dates


async def _sitemap_urls(
    fetcher: Any, base_url: str, domain: str, recency: Optional[dict[str, str]] = None,
) -> list[str]:
    """Page URLs listed by the site's sitemap, bounded and same-host only.

    robots.txt ``Sitemap:`` lines are honoured first (that is where a site
    declares the real index), then the conventional paths. A sitemap index is
    followed exactly one level. Nothing here bypasses the fetcher's guards:
    every request is a normal validated fetch with a size cap and robots is
    already enforced by the caller for the pages themselves.
    """
    roots: list[str] = []
    parsed_base = urlparse(base_url)
    host = parsed_base.netloc or domain
    # The bare domain and the www host are often served differently, and only
    # one of them may carry the map.
    other = host[4:] if host.startswith("www.") else f"www.{host}" if host == domain else ""
    origins = [f"{parsed_base.scheme or 'https'}://{h}" for h in (host, other) if h]
    for origin in origins:
        robots = await fetcher.fetch(origin + "/robots.txt", max_bytes=MAX_ROBOTS_BYTES, domain=domain)
        if robots.status == 200 and robots.body:
            roots.extend(line.split(":", 1)[1].strip() for line in robots.body.splitlines()
                         if line.lower().startswith("sitemap:"))
        if roots:
            break
    for origin in origins:
        roots.extend(origin + path for path in _SITEMAP_PATHS)

    urls: list[str] = []
    documents_fetched = 0
    seen_documents: set[str] = set()
    for root in roots:
        if documents_fetched >= MAX_SITEMAP_DOCS or len(urls) >= MAX_SITEMAP_URLS:
            break
        if root in seen_documents:
            continue
        seen_documents.add(root)
        page = await fetcher.fetch(root, max_bytes=MAX_SITEMAP_BYTES, domain=domain)
        documents_fetched += 1
        if page.status != 200 or not page.body:
            continue
        locations = _sitemap_locations(page.body)
        is_index = "sitemapindex" in page.body.lower()
        if recency is not None:
            recency.update(_sitemap_dates(page.body))
        if is_index:
            locations = page_selection.order_child_sitemaps(locations)
        for loc in locations:
            if len(urls) >= MAX_SITEMAP_URLS or (is_index and documents_fetched >= MAX_SITEMAP_DOCS):
                break
            parsed = urlparse(loc)
            if parsed.scheme not in ("http", "https") or not _host_allowed(
                parsed.hostname or "", domain,
            ):
                continue
            if is_index:
                # One level only: fetch the child sitemap and take its pages.
                if loc in seen_documents:
                    continue
                seen_documents.add(loc)
                child = await fetcher.fetch(loc, max_bytes=MAX_SITEMAP_BYTES, domain=domain)
                documents_fetched += 1
                if child.status == 200 and child.body:
                    if recency is not None:
                        recency.update(_sitemap_dates(child.body))
                    # No one part may crowd out the others.
                    urls.extend(_sitemap_locations(child.body)[:MAX_SITEMAP_URLS // 3])
                continue
            urls.append(loc)
    # Dedupe preserving order; the crawler re-checks robots per page.
    unique: list[str] = []
    seen: set[str] = set()
    for url in urls:
        key = urlparse(url).path or "/"
        if key in seen:
            continue
        seen.add(key)
        unique.append(url)
    return unique[:MAX_SITEMAP_URLS]


def _page_kind(url: str, title: str = "") -> Optional[str]:
    """Which page archetype a URL (and its title) belongs to."""
    segments = [segment.lower() for segment in urlparse(url).path.split("/") if segment]
    if page_selection.is_notable_news(url):
        return "news"
    plain = page_selection.segments(page_selection.without_locale(url))
    if len(plain) > 1 and plain[0] in _EDITORIAL_ROOTS - {"customers", "case-studies"}:
        # "/blog/topics/founders" is an article, not the team page.
        return "news" if plain[0] in _PAGE_KIND_SEGMENTS["news"] else None
    for kind in _PAGE_KIND_ORDER:
        if any(segment in _PAGE_KIND_SEGMENTS[kind] for segment in segments):
            return kind
    lowered = (title or "").lower()
    for kind in _PAGE_KIND_ORDER:
        if any(word in lowered for word in _PAGE_KIND_TITLE_WORDS[kind]):
            return kind
    return None


def _internal_links(html: str, base_url: str, domain: str) -> list[tuple[str, str]]:
    """Same-host links with their anchor text, in document order."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in _NAV_LINK_RE.finditer(html or ""):
        href = match.group(1).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        absolute = urljoin(base_url + "/", href)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https") or not _host_allowed(
            parsed.hostname or "", domain,
        ):
            continue
        path = (parsed.path or "/").rstrip("/") or "/"
        if path in seen:
            continue
        if re.search(r"\.(?:png|jpe?g|gif|svg|webp|pdf|zip|mp4|css|js)$", path, re.I):
            continue
        seen.add(path)
        found.append((absolute, _text(match.group(2))))
    return found


def _prioritized_pages(
    home: FetchedPage,
    nav_links: dict[str, str],
    sitemap_urls: list[str],
    domain: str,
    recency: Optional[dict[str, str]] = None,
) -> list[tuple[str, str]]:
    """Candidate pages for this crawl, best evidence first (see page_selection)."""
    candidates: list[tuple[str, str]] = [(kind, url) for kind, url in nav_links.items()]
    present_kinds = set(nav_links)
    for url, anchor in _internal_links(home.body, home.url, domain):
        kind = _page_kind(url, anchor)
        if kind:
            present_kinds.add(kind)
            candidates.append((kind, url))
    for url in sitemap_urls:
        kind = _page_kind(url)
        if kind:
            candidates.append((kind, url))
    for kind in ("about", "team", "contact"):
        if kind in present_kinds or any(k == kind for k, _u in candidates):
            continue
        # One conventional path per missing kind: a guess is worth a single
        # request, not five that all 404.
        candidates.append((kind, home.url.rstrip("/") + _STANDARD_PATHS[kind][0]))
    return page_selection.choose(
        candidates, home_url=home.url, kind_segments=_PAGE_KIND_SEGMENTS, recency=recency)


def _linked_from(page: FetchedPage, domain: str, home_url: str) -> list[tuple[str, str]]:
    """Leadership and appointment pages linked from a page just read."""
    found: list[tuple[str, str]] = []
    for url, anchor in _internal_links(page.body, page.url, domain):
        kind = _page_kind(url, anchor)
        if page_selection.is_foreign_copy(url, home_url):
            continue
        if kind == "team" or (kind == "news" and page_selection.is_notable_news(url)):
            found.append((kind, url))
    return sorted(found, key=lambda item: item[0] != "team")


def _organization_nodes(pages: list[FetchedPage]):
    for page in pages:
        for block in _json_ld(page.body):
            for node, _parent, _key in _walk_json_context(block):
                if isinstance(node, dict) and _is_organization_node(node):
                    yield page, node


def _extract_organization(pages: list[FetchedPage]) -> list[SiteFact]:
    """Legal name, founding year and parent from the site's own JSON-LD."""
    facts: list[SiteFact] = []
    seen: set[tuple[str, str]] = set()
    for page, node in _organization_nodes(pages):
        excerpt = json.dumps(node, ensure_ascii=False, sort_keys=True, default=str)
        legal_name = str(node.get("legalName") or "").strip()
        if legal_name and (("legal_name", legal_name.casefold()) not in seen):
            fact = _fact("legal_name", legal_name, page.url, excerpt, structured=True)
            if fact:
                seen.add(("legal_name", legal_name.casefold()))
                facts.append(fact)
        founded = str(node.get("foundingDate") or "").strip()
        year = re.match(r"(1[89]\d{2}|20\d{2})", founded)
        if year and (("founded_year", year.group(1)) not in seen):
            fact = _fact("founded_year", int(year.group(1)), page.url, excerpt, structured=True)
            if fact:
                seen.add(("founded_year", year.group(1)))
                facts.append(fact)
        parent = node.get("parentOrganization")
        parent_name = ""
        if isinstance(parent, dict):
            parent_name = str(parent.get("name") or "").strip()
        elif isinstance(parent, str):
            parent_name = parent.strip()
        if parent_name and (("parent_company", parent_name.casefold()) not in seen):
            fact = _fact("parent_company", parent_name, page.url, excerpt, structured=True)
            if fact:
                seen.add(("parent_company", parent_name.casefold()))
                facts.append(fact)
        locations: list[dict[str, str]] = []
        addresses = node.get("address")
        if isinstance(addresses, dict):
            addresses = [addresses]
        for address in addresses if isinstance(addresses, list) else []:
            if not isinstance(address, dict):
                continue
            parts = _address_parts(address)
            if parts and parts not in locations:
                locations.append(parts)
            if len(locations) >= 5:
                break
        if locations:
            fact = _fact("locations", locations, page.url, excerpt, structured=True)
            if fact:
                facts.append(fact)
    return facts


def _offer_names(node: dict[str, Any]) -> list[str]:
    offers = node.get("makesOffer")
    if isinstance(offers, dict):
        offers = [offers]
    names: list[str] = []
    for offer in offers if isinstance(offers, list) else []:
        if isinstance(offer, dict):
            offered = offer.get("itemOffered")
            name = ""
            if isinstance(offered, dict):
                name = str(offered.get("name") or "").strip()
            elif isinstance(offered, str):
                name = offered.strip()
            if name:
                names.append(name)
    return names


def _extract_products(pages: list[FetchedPage]) -> list[SiteFact]:
    """Named products/services from Product, Service and makesOffer nodes."""
    names: list[str] = []
    excerpt = ""
    url = ""
    for page in pages:
        for block in _json_ld(page.body):
            for node, _parent, _key in _walk_json_context(block):
                if not isinstance(node, dict):
                    continue
                types = node.get("@type")
                types = types if isinstance(types, list) else [types]
                candidates: list[str] = []
                if "Product" in types or "Service" in types:
                    name = str(node.get("name") or "").strip()
                    if name:
                        candidates.append(name)
                candidates.extend(_offer_names(node))
                for name in candidates:
                    if (
                        3 <= len(name) <= 90
                        and name.casefold() not in {existing.casefold() for existing in names}
                        and not _is_nav_or_cta(name)
                    ):
                        names.append(name)
                        excerpt = excerpt or json.dumps(
                            node, ensure_ascii=False, sort_keys=True, default=str,
                        )
                        url = url or page.url
    if not names:
        return []
    fact = _fact("products", names[:8], url, excerpt, structured=True)
    return [fact] if fact else []


_CASE_STUDY_PATH = re.compile(
    r"/(?:customers?|customer-stor(?:y|ies)|case-stud(?:y|ies)|success-stor(?:y|ies))/([a-z0-9][a-z0-9-]*)/?$", re.I)
_LOGO_WORD = re.compile(r"\s*[-_|:]*\s*\b(?:logo|logotype|wordmark|icon)\b.*$", re.I | re.S)
_LINK_TARGET = re.compile(r"""(?is)<a\b[^>]*?\bhref\s*=\s*["']([^"'#?]+)""")
_IMAGE_CAPTION = re.compile(r"""(?is)<img\b[^>]*?\balt\s*=\s*(["'])(.*?)\1""")
# Evidence made by the rule below. Stored customer lists without it were read
# as any short line under a heading and are not treated as verified.
CUSTOMER_BASIS = "case_study_link_and_image"


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _named_by_case_study(name: str, slug: str) -> bool:
    """The slug is the name, or the name followed by a topic."""
    wanted, words = _squash(name), slug.lower().split("-")
    return len(wanted) >= 3 and any(wanted == "".join(words[:n]) for n in range(1, len(words) + 1))


def _extract_customers(pages: list[FetchedPage], company_name: str = "") -> list[SiteFact]:
    """Organisations the site itself presents as customers.

    Two independent signals on one page are required: an image naming the
    organisation (its logo or photograph caption) and a link to that
    organisation's own case study. Text under a "Customers" heading is not
    enough: headings, slogans, figures and quoted people read the same way.
    """
    for page in pages:
        if _page_kind(page.url) not in {"customers", "case_studies", "about", "home", None}:
            continue
        body = _CHROME.sub(" ", page.body or "")
        links: dict[str, str] = {}
        for match in _LINK_TARGET.finditer(body):
            href = unescape(match.group(1)).strip()
            found = _CASE_STUDY_PATH.search(urlparse(urljoin(page.url, href)).path)
            if found:
                links.setdefault(found.group(1).lower(), href)
        if not links:
            continue
        names: list[str] = []
        proof: list[str] = []
        for match in _IMAGE_CAPTION.finditer(body):
            if len(names) >= 8:
                break
            alt = " ".join(unescape(match.group(2)).split())
            name = _LOGO_WORD.sub("", alt).strip(" .,;:-|")
            if customer_name_problem(name, company_name) or _squash(name) in [_squash(n) for n in names]:
                continue
            slug = next((s for s in links if _named_by_case_study(name, s)), None)
            if slug:
                names.append(name)
                proof.append(f'{name}: image captioned "{alt}", case study {links[slug]}')
        if not names:
            continue
        fact = _fact("customers", names, page.url, "\n".join(proof)[:1200], structured=True,
                     basis=CUSTOMER_BASIS)
        if fact:
            return [fact]
    return []


def _extract_profile_links(home: FetchedPage, domain: str) -> list[SiteFact]:
    """Company profile URLs (LinkedIn/GitHub) linked from the site itself."""
    facts: list[SiteFact] = []
    seen: set[str] = set()
    for match in _NAV_LINK_RE.finditer(home.body or ""):
        href = match.group(1).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        absolute = urljoin(home.url + "/", href)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https"):
            continue
        host = (parsed.hostname or "").lower()
        field = ""
        if host.endswith("linkedin.com") and "/company/" in parsed.path:
            field = "linkedin_url"
        elif host in {"github.com", "www.github.com"} and parsed.path.strip("/"):
            field = "github_url"
        if not field or absolute in seen:
            continue
        # The excerpt is the anchor tag itself: it carries the href verbatim,
        # which is what makes the URL a stated fact rather than a guess.
        excerpt = " ".join(match.group(0).split())[:300]
        fact = _fact(field, absolute, home.url, excerpt, structured=True)
        if fact:
            seen.add(absolute)
            facts.append(fact)
    return facts
