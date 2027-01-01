"""Rebrand aliases: a company's own domain redirecting to its new one.

``abnormalsecurity.com`` redirecting to ``abnormal.ai`` is the same company
publishing under a new name, so the new host's careers pages are first-party.
A redirect to an unrelated name (an acquirer, a parking page, a reseller) is
not: either the new name visibly continues the old one and the page says it, or
the old domain permanently redirects to the new site's front page and that site
states the change ("Optro, formerly AuditBoard"). A page that says the other
organisation acquired this one is never an alias: that is a different company.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any, Optional
from .urls import safe_urlparse as urlparse

_SECOND_LEVEL = {"co", "com", "org", "net", "ac"}
_MIN_LABEL = 4
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_SITE_NAME = re.compile(
    r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)["\']', re.I)


def bare_host(url: str | None) -> str:
    return (urlparse(url or "").hostname or "").lower().removeprefix("www.")


def _registrable(host: str) -> str:
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _squash(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def rebrand_alias(domain: str, name: Optional[str], final_url: str, body: str) -> Optional[str]:
    """The alias domain, if ``final_url`` is the same company under a new one."""
    domain = domain.lower().removeprefix("www.")
    host = bare_host(final_url)
    if not host or host == domain or host.endswith(f".{domain}"):
        return None
    alias = _registrable(host)
    label, root = _squash(alias.split(".")[0]), _squash(domain.split(".")[0])
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    names = {"".join(words), words[0] if words else ""} - {""}
    if len(label) < _MIN_LABEL or not (
            root.startswith(label) or label.startswith(root) or label in names):
        return None
    shown = " ".join(m.group(1) for pattern in (_TITLE, _SITE_NAME) for m in pattern.finditer(body or ""))
    shown = _squash(shown)
    if not any(token in shown for token in {label, *names} if len(token) >= _MIN_LABEL):
        return None
    return alias


# --- a new name, stated by the new site ------------------------------------------------

_PERMANENT = {301, 308}
_FRONT_PAGE = re.compile(r"^/?(?:[a-z]{2}(?:[-_][a-z]{2})?/?)?$", re.I)
_STATEMENT_PAGES = ("/about", "/about-us", "/company")
_SUFFIXES = re.compile(r"[,\s]+(?:inc|llc|ltd|limited|corp|corporation|gmbh)\.?$", re.I)
_TAGS = re.compile(r"(?s)<[^>]+>")


def _flexible(name: str) -> str:
    """The name as a pattern that tolerates spacing and hyphens."""
    words = re.findall(r"[A-Za-z0-9&]+", name)
    return r"[\s\-.]*".join(re.escape(word) for word in words)


def _old_names(domain: str, name: Optional[str]) -> list[str]:
    names = [_SUFFIXES.sub("", (name or "").strip()), domain.split(".")[0]]
    return [n for n in dict.fromkeys(names) if len(_squash(n)) >= _MIN_LABEL]


def rename_statement(domain: str, name: Optional[str], new_label: str, body: str) -> Optional[tuple[str, str]]:
    """(new name as written, the sentence) if the page says this company became it."""
    text = " ".join(unescape(_TAGS.sub(" ", body or "")).split())
    new = _flexible(new_label)
    if not new or not text:
        return None
    for old_name in _old_names(domain, name):
        old = _flexible(old_name)
        start, end = r"(?<![A-Za-z0-9])", r"(?![A-Za-z0-9])"
        bought = (
            rf"{start}{old}{end}[^.]{{0,40}}?(?:acquired\s+by|part\s+of|has\s+joined|joins|is\s+joining)\s+(?:the\s+)?{new}{end}"
            rf"|{start}{new}{end}[^.]{{0,30}}?\b(?:acquired|acquires|to\s+acquire)\s+{old}{end}")
        if re.search(bought, text, re.I):
            return None
        patterns = (
            rf"{start}(?P<new>{new}){end}.{{0,60}}?(?:formerly|previously)(?:\s+known\s+as)?\s+{old}{end}",
            rf"{start}{old}\s+(?:is\s+now|is\s+becoming|has\s+become|became|(?:has\s+)?rebranded\s+(?:as|to)"
            rf"|(?:is\s+|has\s+been\s+|was\s+)?renamed(?:\s+(?:to|as))?|(?:has\s+)?changed\s+(?:its|our)\s+name\s+to)"
            rf"\s+(?:called\s+|known\s+as\s+)?(?P<new>{new}){end}",
            rf"{start}from\s+{old}\s+to\s+(?P<new>{new}){end}",
            rf"{start}renamed\s+{old}\s+(?:to|as)\s+(?P<new>{new}){end}",
        )
        for pattern in patterns:
            found = re.search(pattern, text, re.I)
            if found:
                excerpt = text[max(0, found.start() - 40):found.end() + 40].strip()
                return found.group("new"), excerpt
    return None


def moved_permanently_to_front_page(domain: str, page: Any) -> Optional[str]:
    """The other domain this one has permanently moved to, if it has."""
    host = bare_host(getattr(page, "url", ""))
    domain = domain.lower().removeprefix("www.")
    if not host or host == domain or host.endswith(f".{domain}"):
        return None
    target = _registrable(host)
    if host != target or not _FRONT_PAGE.match(urlparse(page.url).path or "/"):
        return None      # a page inside a bigger organisation's site, not a new front door
    crossings = [status for status, before, after in getattr(page, "redirects", ()) or ()
                 if _registrable(bare_host(before)) != _registrable(bare_host(after))]
    if not crossings or any(status not in _PERMANENT for status in crossings):
        return None
    return target


# A page that only points to other sites has little text of its own; a real front page has more.
_SIGNPOST_CHARS = 2000


def signposted(domain: str, page: Any) -> Optional[str]:
    """The other site a front page sends its visitors to under a longer form of the same name, without redirecting:
    "Northwind Retail and Northwind Money" on northwind.com, linking to northwindretail.com. Only a short page that
    names the other site's company in its title counts. It is a hint to recognise a stored company by, no more."""
    from .job_links import anchors

    own = domain.lower().removeprefix("www.")
    body = getattr(page, "body", "") or ""
    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    if getattr(page, "status", None) != 200 or bare_host(getattr(page, "url", "")) != own or title is None:
        return None
    text = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>|<[^>]+>", " ", body)
    if len(re.sub(r"\s+", " ", text)) > _SIGNPOST_CHARS:
        return None
    label, named = _squash(own.split(".")[0]), _squash(unescape(title[1]))
    places: dict[str, int] = {}
    for anchor in anchors(page.url, body):
        target = _registrable(bare_host(anchor.url))
        other = _squash(target.split(".")[0])
        if target != own and len(label) >= 3 and other.startswith(label) and other != label and other in named:
            places.setdefault(target, named.index(other))
    return min(places, key=lambda t: places[t], default=None)


async def renamed_to(fetcher: Any, domain: str, name: Optional[str], page: Any) -> Optional[dict[str, str]]:
    """Proof that the company moved to a new name: the redirect and the statement."""
    target = moved_permanently_to_front_page(domain, page)
    if not target:
        return None
    label = target.split(".")[0]
    candidates = [page]
    for path in (None, *_STATEMENT_PAGES):
        if path is not None:
            try:
                candidates = [await fetcher.fetch(f"https://{target}{path}")]
            except Exception:
                continue
        for read in candidates:
            if getattr(read, "status", None) != 200 or bare_host(read.url) != target:
                continue
            said = rename_statement(domain, name, label, read.body)
            if said:
                return {"domain": target, "new_name": said[0], "statement": said[1], "url": read.url}
    # An announcement is often a post of its own, on neither the front nor the About page.
    for url in await _announcements(fetcher, domain, target):
        try:
            read = await fetcher.fetch(url)
        except Exception:
            continue
        if getattr(read, "status", None) != 200 or bare_host(read.url) != target:
            continue
        said = rename_statement(domain, name, label, read.body)
        if said:
            return {"domain": target, "new_name": said[0], "statement": said[1], "url": read.url}
    return None


_MAX_ANNOUNCEMENTS = 3


async def _announcements(fetcher: Any, domain: str, target: str) -> list[str]:
    """Pages of the new site's sitemap whose address names both names. Never raises."""
    old, new = _squash(domain.split(".")[0]), _squash(target.split(".")[0])
    try:
        from .discovery import site_profile

        listed = await site_profile._sitemap_urls(fetcher, f"https://{target}", target, {})
        found = []
        for url in listed:
            path = _squash(urlparse(url).path)
            if old in path and (new in path.replace(old, "", 1) or "rebrand" in path or "rename" in path):
                found.append(url)
        return found[:_MAX_ANNOUNCEMENTS]
    except Exception:
        return []


async def official_aliases(fetcher: Any, domain: str, name: Optional[str]) -> list[str]:
    """Aliases proven by the company's own home page redirect. Never raises."""
    get_page = getattr(fetcher, "get_page", None)
    if get_page is None:
        return []
    try:
        status, body, final_url = await get_page(f"https://{domain}")
    except Exception:
        return []
    if status != 200:
        return []
    alias = rebrand_alias(domain, name, final_url, body)
    return [alias] if alias else []


# --- identity record -----------------------------------------------------------------
# A company that redirects to another host is one company under two domains. The
# proof is read once, before any source is graded, and stored on the company, so
# the crawl, source tiers, page checks and job discovery all agree on it.

IDENTITY_KEY = "_identity"
# Raised when the proof rules change, so a company checked under older rules and
# found to have no alias is looked at again.
IDENTITY_RULE = 2
_RESOLVE_SECONDS = 20.0


def stored_aliases(company: Any) -> list[str]:
    """Aliases already proven for this company (identity record, then the
    page-confirmation report that older records carried them in)."""
    outcomes = (company.get("research_outcomes") if isinstance(company, dict)
                else getattr(company, "research_outcomes", None)) or {}
    found: list[str] = []
    for source in ((outcomes.get(IDENTITY_KEY) or {}).get("aliases"),
                   (outcomes.get("_page_confirmation") or {}).get("aliases")):
        for alias in source or []:
            if isinstance(alias, str) and alias and alias not in found:
                found.append(alias.lower())
    return found


async def resolve_identity(company: Any, fetcher: Any = None) -> list[str]:
    """Read the company's home page once and record any rebrand it redirects to.

    Never raises and never guesses: no alias is recorded unless the page the
    redirect lands on names the company (``rebrand_alias``) or the new site
    states the change of name (``renamed_to``). A failed read records nothing,
    so it is tried again next time.
    """
    import asyncio
    from datetime import datetime, timezone

    existing = stored_aliases(company)
    record = company.research_outcomes.get(IDENTITY_KEY) or {}
    if record.get("checked_at") and (record.get("rule") == IDENTITY_RULE or existing):
        return existing
    own = fetcher is None
    alias, rename = None, None
    try:
        if own:
            from .discovery import site_profile
            fetcher = site_profile.SafeSiteFetcher()
        page = await asyncio.wait_for(fetcher.fetch(f"https://{company.domain}"), _RESOLVE_SECONDS)
        if getattr(page, "error", None) or getattr(page, "status", None) != 200 or not getattr(page, "body", ""):
            return existing
        alias = rebrand_alias(company.domain, company.name, page.url, page.body)
        rename = await asyncio.wait_for(
            renamed_to(fetcher, company.domain, company.name, page), _RESOLVE_SECONDS)
        if rename:
            alias = rename["domain"]
    except Exception:
        if alias is None:
            return existing
    finally:
        if own and fetcher is not None:
            try:
                await fetcher.__aexit__(None, None, None)
            except Exception:
                pass
    aliases = sorted({*existing, *([alias] if alias else [])})
    if rename:
        proof = f"{company.domain} permanently redirects to {rename['domain']}, which states the change of name"
    elif alias:
        proof = f"{company.domain} redirects to {bare_host(page.url)}, which names the company"
    else:
        proof = "home page does not redirect to another brand"
    outcomes = dict(company.research_outcomes or {})
    outcomes[IDENTITY_KEY] = {
        **record,
        "aliases": aliases,
        "proof": proof,
        "rule": IDENTITY_RULE,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        **({"rebrand": {k: rename[k] for k in ("new_name", "statement", "url")}} if rename else {}),
    }
    company.research_outcomes = outcomes
    return aliases


def host_is_company(url: Any, domain: str, aliases: Any) -> bool:
    """The URL is on the company's domain or a proven alias of it."""
    host = bare_host(str(url or ""))
    return bool(host) and any(host == d or host.endswith(f".{d}") for d in (domain, *aliases) if d)
