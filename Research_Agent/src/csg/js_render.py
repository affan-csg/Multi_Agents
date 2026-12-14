"""Read a careers page that draws its content in the browser, with a real browser.

Detection and job discovery read pages as text. A page that is nearly all script says almost nothing to
that reader (``diagnostics.script_drawn``), and a careers page whose board is injected by script shows no
board link at all. Where one of those two things is true, and only then, the page is opened once in a
headless browser and what the browser ends up with is read the way the plain page is: the same board links,
the same job links, the same ownership checks. Nothing about what counts as an opening changes.

Safety, because a browser is a bigger hammer than a GET:

* off unless a browser can actually start: the switch is ``RESEARCH_JS_RENDER`` (``true`` | ``false`` |
  unset = on when Playwright is importable), and a worker that cannot start one says so in the record;
* only an address a caller already holds as the company's own (the callers check ownership before they
  ask), only ``http(s)``, never a bare IP address or a local name, never a host that has refused or
  throttled us this run, and never a path the site's robots.txt disallows for us;
* the browser identifies itself as this agent (the fetcher's user agent), not as a person's browser, and
  never tries again after a refusal: a rendered page that answers 401/403/429 is recorded as a refusal and
  the host is noted exactly as a plain read would note it;
* images, media and fonts are not loaded; at most ``MAX_RENDERS`` pages per company record, one browser
  per run, ``RENDER_CONCURRENCY`` pages at a time, each bounded by a timeout.

The address of a rendered page stays the address that was asked for. Every result says what happened
(``rendered``, ``disabled``, ``unavailable``, ``robots_disallow``, ``host_blocked``, ``refused``, ``timeout``,
``error``) and is kept in the detection record (``renders``), so "JavaScript required" can be told apart
from "rendered, and still nothing there".
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_RENDERS = 3            # pages rendered for one company record (one detection log)
RENDER_CONCURRENCY = 2     # browser pages open at once
MAX_HTML_BYTES = 2_000_000
MAX_REQUESTS = 300
_USER_AGENT = "CSG-Research-Agent/0.1 (B2B staffing prospect research)"
_BLOCKED_TYPES = ("image", "media", "font")
# Request types whose address says where a board lives (an injected script, a frame, a data call).
_KEPT_TYPES = ("document", "script", "xhr", "fetch", "other")

DISABLED, UNAVAILABLE, RENDERED = "disabled", "unavailable", "rendered"
ROBOTS, HOST_BLOCKED, REFUSED = "robots_disallow", "host_blocked", "refused"
TIMEOUT, ERROR, REFUSED_HOST, NOT_ASKED = "timeout", "error", "not_allowed_host", "not_asked"
OFFSITE = "offsite_redirect"

# Tests of the real browser serve a page from this machine; nothing else may ask for one.
_ALLOW_LOCAL = False


@dataclass
class Rendered:
    """What one render came to. ``html`` is set only when the page was rendered."""
    state: str
    html: str = ""
    final_url: str = ""
    status: int = 0
    requests: list[str] = field(default_factory=list)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.state == RENDERED and bool(self.html)

    def augmented(self) -> str:
        """The rendered page, with the addresses it called as links, so a board a script loaded without
        writing a link is found by the same readers that find a linked one."""
        calls = "".join(f'<a href="{u}"></a>' for u in self.requests)
        return f"{self.html}\n<!-- rendered: addresses the page called -->{calls}" if calls else self.html


def _configured() -> Optional[bool]:
    value = os.environ.get("RESEARCH_JS_RENDER", "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return None


def importable() -> bool:
    try:
        import playwright.async_api  # noqa: F401
        return True
    except Exception:
        return False


def enabled() -> bool:
    """Whether rendering is wanted at all: off when switched off, otherwise on when Playwright is installed."""
    configured = _configured()
    return importable() if configured is None else configured


def _timeout() -> float:
    try:
        value = float(os.environ.get("RESEARCH_JS_RENDER_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def allowed_address(url: str) -> bool:
    """http(s) to a named public host: never a bare IP address, ``localhost`` or an internal name."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    if _ALLOW_LOCAL:
        return True
    if host == "localhost" or "." not in host or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def _same_site(asked: str, got: str) -> bool:
    a = (urlparse(asked).hostname or "").lower().removeprefix("www.")
    b = (urlparse(got).hostname or "").lower().removeprefix("www.")
    return bool(a) and bool(b) and (a == b or a.endswith(f".{b}") or b.endswith(f".{a}"))


_INLINE_SCHEMES = ("data", "blob", "about")


def admit_request(url: str, kind: str) -> bool:
    """Whether the browser may make a request a page script asked for: never an image, media or font (not needed),
    and never an address that is not a named public website, so a page cannot steer the browser at an internal
    service or this machine."""
    if kind in _BLOCKED_TYPES:
        return False
    return url.split(":", 1)[0].lower() in _INLINE_SCHEMES or allowed_address(url)


class Renderer:
    """One headless browser for a run, started on first use and closed at the end of the session."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._browser: Any = None
        self._failure: Optional[str] = None
        self._start_lock = asyncio.Lock()
        self._pages = asyncio.Semaphore(RENDER_CONCURRENCY)

    async def _start(self) -> bool:
        async with self._start_lock:
            if self._browser is not None:
                return True
            if self._failure is not None:
                return False
            try:
                from playwright.async_api import async_playwright
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(headless=True)
                return True
            except Exception as exc:       # not installed, no browser downloaded, no display, no memory
                self._failure = f"{type(exc).__name__}: {str(exc).splitlines()[0][:160] if str(exc) else ''}"
                logger.warning("browser rendering is unavailable: %s", self._failure)
                await self.close()
                return False

    async def close(self) -> None:
        browser, playwright = self._browser, self._playwright
        self._browser = self._playwright = None
        try:
            if browser is not None:
                await browser.close()
        finally:
            if playwright is not None:
                await playwright.stop()

    @property
    def failure(self) -> str:
        return self._failure or ""

    async def render(self, url: str) -> Rendered:
        if not await self._start():
            return Rendered(UNAVAILABLE, detail=self._failure or "")
        timeout = _timeout()
        try:
            async with self._pages:
                return await asyncio.wait_for(self._render(url, timeout), timeout=timeout * 2 + 10)
        except asyncio.TimeoutError:
            return Rendered(TIMEOUT, detail=f"no answer within {int(timeout)}s")
        except Exception as exc:
            return Rendered(ERROR, detail=f"{type(exc).__name__}: {str(exc).splitlines()[0][:160] if str(exc) else ''}")

    async def _render(self, url: str, timeout: float) -> Rendered:
        context = await self._browser.new_context(user_agent=_USER_AGENT, service_workers="block",
                                                  accept_downloads=False)
        try:
            page = await context.new_page()
            called: list[str] = []

            async def gate(route: Any) -> None:
                kind = route.request.resource_type
                if not admit_request(route.request.url, kind):
                    await route.abort()
                    return
                if kind in _KEPT_TYPES and len(called) < MAX_REQUESTS and route.request.url not in called:
                    called.append(route.request.url)
                await route.continue_()

            await page.route("**/*", gate)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            status = response.status if response is not None else 0
            if status in (401, 403, 429):
                return Rendered(REFUSED, final_url=page.url, status=status)
            if not _same_site(url, page.url):
                # The address sent the browser to somebody else's site: that page is not the one asked for.
                return Rendered(OFFSITE, final_url=page.url, status=status)
            try:
                await page.wait_for_load_state("networkidle", timeout=min(timeout, 10) * 1000)
            except Exception:
                pass                         # a page that never goes quiet is read as it stands
            await page.wait_for_timeout(300)
            html = (await page.content())[:MAX_HTML_BYTES]
            return Rendered(RENDERED, html=html, final_url=page.url, status=status or 200, requests=called)
        finally:
            await context.close()


_RENDERER: ContextVar[Optional[Renderer]] = ContextVar("csg_js_renderer", default=None)


@asynccontextmanager
async def session() -> AsyncIterator[Optional[Renderer]]:
    """One browser for everything run inside the block (started only if a page needs it)."""
    if not enabled() or _RENDERER.get() is not None:
        yield _RENDERER.get()
        return
    renderer = Renderer()
    token = _RENDERER.set(renderer)
    try:
        yield renderer
    finally:
        _RENDERER.reset(token)
        try:
            await renderer.close()
        except Exception:
            logger.exception("closing the browser failed")


def current() -> Optional[Renderer]:
    return _RENDERER.get()


async def render(fetcher: Any, url: str, *, why: str) -> Rendered:
    """Ask for one page to be rendered, if every rule above allows it, and record what came of it.
    ``why`` says what asked (``script_drawn`` page, or ``no_board_found``)."""
    from .ats import diagnostics
    result = await _render(fetcher, url)
    try:
        diagnostics.note_render(url, result.state, why=why, status=result.status or None,
                                detail=result.detail or None, chars=len(result.html) if result.html else None)
        if result.state == REFUSED:
            diagnostics.note_host_status(url, result.status)
    except Exception:
        pass
    return result


async def _render(fetcher: Any, url: str) -> Rendered:
    from .ats import diagnostics
    renderer = current()
    if renderer is None:
        return Rendered(DISABLED)
    if not allowed_address(url):
        return Rendered(REFUSED_HOST)
    if diagnostics.host_blocked(url) is not None:
        return Rendered(HOST_BLOCKED)
    if diagnostics.render_count() >= MAX_RENDERS:
        return Rendered(NOT_ASKED, detail="render limit for this company reached")
    parsed = urlparse(url)
    try:
        status, text = await fetcher.get(f"{parsed.scheme}://{parsed.netloc}/robots.txt")
        if status == 200 and text:
            from .discovery.site_profile import parse_robots
            path = parsed.path or "/"
            if not parse_robots(text, path + (f"?{parsed.query}" if parsed.query else ""), "csg-research-agent csgresearchbot"):
                return Rendered(ROBOTS)
    except Exception:
        pass                                   # an unreadable robots.txt is no rule
    return await renderer.render(url)
