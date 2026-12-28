"""Draw the company pages a plain fetch could not read (``RESEARCH_PIPELINE=v2``).

A page whose content is drawn by script answers 200 with its menu and nothing
else, so it looks read and says nothing. Such a page is one whose own lines --
the lines most other pages do not also carry -- add up to almost nothing. It is
drawn once in the headless browser of ``csg/js_render.py`` (same address rules,
same egress proxy, never another site) and the drawn HTML replaces the plain one,
so prompts, quote checks and the site profile all read the same page.

Only pages the crawl already fetched with status 200 are drawn: a site that
refused or challenged us is never opened in a browser here. With no browser
available the page is recorded as incomplete and nothing else changes.
"""

from __future__ import annotations

import dataclasses
import os
from collections import Counter
from typing import Any, Optional

from .. import claim_matching, js_render
from ..diagnostics import log_event
from ..urls import safe_urlparse as urlparse

# Under this much text of its own a page has not been read.
MIN_OWN_CHARS = 200
# With too few pages to know what the menu is, the whole text is measured instead.
MIN_TOTAL_CHARS = 600
MAX_DRAWN = 5
# Most useful first; a page matching none of these is drawn last.
_WANTED = ("", "leadership", "team", "management", "about", "company", "contact", "career", "job",
           "news", "press", "client", "customer", "partner", "product", "service", "solution")
_NEVER = ("privacy", "terms", "cookie", "legal", "accessibility", "login", "sign-in", "portal", "search",
          "demo", "sales", "signup", "sign-up")


def max_drawn() -> int:
    try:
        return max(0, int(os.environ.get("RESEARCH_V2_RENDERS", "") or MAX_DRAWN))
    except ValueError:
        return MAX_DRAWN


def _lines(url: str, html: str) -> list[str]:
    return [line.casefold() for line in claim_matching.read_document(url, html).blocks]


def _menu(pages: list[list[str]]) -> frozenset[str]:
    """Lines carried by at least half the pages (and at least three): menus and footers."""
    counts = Counter(line for lines in pages for line in set(lines))
    needed = max(3, (len(pages) + 1) // 2)
    return frozenset(line for line, count in counts.items() if count >= needed)


def _incomplete(lines: list[str], menu: frozenset[str], known_menu: bool) -> bool:
    if not known_menu:
        return sum(map(len, lines)) < MIN_TOTAL_CHARS
    return sum(len(line) for line in lines if line not in menu) < MIN_OWN_CHARS


def _rank(url: str) -> Optional[int]:
    path = urlparse(url).path.lower().strip("/")
    if any(word in path for word in _NEVER):
        return None
    if not path:
        return 0
    return next((i for i, word in enumerate(_WANTED) if word and word in path), len(_WANTED))


async def complete(read: Any, *, renderer: Any = None) -> dict[str, list[str]]:
    """Replace the script-drawn pages of ``read`` with their drawn HTML, in place.

    Returns ``{"rendered": [...], "incomplete": [...]}``: what was drawn, and the
    pages that still say nothing of their own.
    """
    report: dict[str, list[str]] = {"rendered": [], "incomplete": []}
    pages = [p for p in read.pages if p.body]
    lines = {p.url: _lines(p.url, p.body) for p in pages}
    known_menu = len(pages) >= 3
    menu = _menu(list(lines.values())) if known_menu else frozenset()
    thin = [p for p in pages if "<script" in p.body.lower() and _incomplete(lines[p.url], menu, known_menu)]
    if not thin:
        return report
    by_url = {p.url: p for p in thin if _rank(p.url) is not None}        # one drawing per address
    wanted = sorted(by_url.values(), key=lambda p: _rank(p.url))[:max_drawn()]

    async def draw(browser: Any) -> None:
        for page in wanted:
            if browser is None or not js_render.allowed_address(page.url):
                return
            result = await browser.render(page.url)
            if not result.ok:
                continue
            drawn = _lines(page.url, result.html)
            if _incomplete(drawn, menu, known_menu):
                continue
            index = next(i for i, p in enumerate(read.pages) if p is page)
            replacement = dataclasses.replace(page, body=result.html)
            read.pages[index] = replacement
            if read.home is page:
                read.home = replacement
            report["rendered"].append(page.url)

    if renderer is not None:
        await draw(renderer)
    else:
        async with js_render.session() as browser:
            await draw(browser)
    report["incomplete"] = [url for url in by_url if url not in report["rendered"]]
    log_event("research_pages_rendered", domain=read.crawl_domain,
              rendered=len(report["rendered"]), incomplete=len(report["incomplete"]))
    return report
