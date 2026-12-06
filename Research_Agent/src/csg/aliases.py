"""Rebrand aliases: a company's own domain redirecting to its new one.

``abnormalsecurity.com`` redirecting to ``abnormal.ai`` is the same company
publishing under a new name, so the new host's careers pages are first-party.
A redirect to an unrelated name (an acquirer, a parking page, a reseller) is
not: the new name must visibly continue the old one and the page must say it.
"""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlparse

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
    redirect lands on names the company (``rebrand_alias``). A failed read
    records nothing, so it is tried again next time.
    """
    import asyncio
    from datetime import datetime, timezone

    existing = stored_aliases(company)
    if (company.research_outcomes.get(IDENTITY_KEY) or {}).get("checked_at"):
        return existing
    own = fetcher is None
    try:
        if own:
            from .discovery import site_profile
            fetcher = site_profile.SafeSiteFetcher()
        page = await asyncio.wait_for(fetcher.fetch(f"https://{company.domain}"), _RESOLVE_SECONDS)
    except Exception:
        return existing
    finally:
        if own and fetcher is not None:
            try:
                await fetcher.__aexit__(None, None, None)
            except Exception:
                pass
    if getattr(page, "error", None) or getattr(page, "status", None) != 200 or not getattr(page, "body", ""):
        return existing
    alias = rebrand_alias(company.domain, company.name, page.url, page.body)
    aliases = sorted({*existing, *([alias] if alias else [])})
    outcomes = dict(company.research_outcomes or {})
    outcomes[IDENTITY_KEY] = {
        "aliases": aliases,
        "proof": (f"{company.domain} redirects to {bare_host(page.url)}, which names the company"
                  if alias else "home page does not redirect to another brand"),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    company.research_outcomes = outcomes
    return aliases


def host_is_company(url: Any, domain: str, aliases: Any) -> bool:
    """The URL is on the company's domain or a proven alias of it."""
    host = bare_host(str(url or ""))
    return bool(host) and any(host == d or host.endswith(f".{d}") for d in (domain, *aliases) if d)
