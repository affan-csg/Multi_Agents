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
* every connection the browser makes (the page, each redirect hop, every script and data call) goes through
  ``egress.EgressProxy``, which resolves the host itself and connects only to public addresses, so neither a
  redirect nor a name that resolves to an internal address can reach this machine or the cloud network;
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
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional
from .urls import safe_urlparse as urlparse

from .egress import REFUSED_HEADER, EgressProxy, host_key

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_LAUNCH_TIMEOUT_SECONDS = 30.0   # starting Playwright and Chromium; Playwright's own default is 3 minutes
# Chromium flags for a container: /dev/shm is small on Cloud Run, and there is no GPU. Playwright already starts
# Chromium without its own sandbox, so nothing here loosens what a page may do (see ``admit_request``).
LAUNCH_ARGS = ("--disable-dev-shm-usage", "--disable-gpu",
               # WebRTC may not open its own UDP connections around the proxy.
               "--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
# Loopback addresses go through the proxy too (Chromium otherwise sends them direct), where they are refused.
_PROXY_BYPASS = "<-loopback>"
_EGRESS_REFUSED = "the address, or a redirect from it, leads to a non-public network address"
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
# Why a browser did not start (the first words of ``Renderer.failure``).
STARTUP_NOT_INSTALLED = "playwright not installed"
STARTUP_DRIVER = "playwright driver failed to start"
STARTUP_NO_BROWSER = "browser not installed"
STARTUP_MISSING_LIBRARIES = "browser system libraries missing"
STARTUP_TIMEOUT = "browser start timed out"
STARTUP_ERROR = "browser failed to start"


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


def _launch_timeout() -> float:
    try:
        value = float(os.environ.get("RESEARCH_JS_RENDER_LAUNCH_TIMEOUT_SECONDS", DEFAULT_LAUNCH_TIMEOUT_SECONDS))
    except ValueError:
        return DEFAULT_LAUNCH_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_LAUNCH_TIMEOUT_SECONDS


def _first_line(exc: BaseException) -> str:
    text = str(exc)
    return text.splitlines()[0][:160] if text else ""


def startup_failure(exc: BaseException, budget: float = DEFAULT_LAUNCH_TIMEOUT_SECONDS) -> str:
    """Why the browser did not start, in words a person can act on, then the error itself.

    The kinds are the ways a worker image goes wrong: Playwright is not installed, its driver cannot run, its
    Chromium was never downloaded, the system libraries Chromium needs are missing, or the start took too long."""
    text = str(exc)
    if isinstance(exc, ImportError):
        kind = STARTUP_NOT_INSTALLED
    elif isinstance(exc, asyncio.TimeoutError) or type(exc).__name__ == "TimeoutError":   # asyncio's or Playwright's
        return f"{STARTUP_TIMEOUT}: browser did not start within {int(budget)}s"
    elif "reading from the driver" in text or "driver" in text.lower() and "closed" in text.lower():
        kind = STARTUP_DRIVER              # Playwright's bundled Node exited, e.g. libatomic1 missing on a slim image
    elif "Executable doesn't exist" in text or "executable does not exist" in text.lower() or "playwright install" in text:
        kind = STARTUP_NO_BROWSER
    elif ("missing dependencies" in text.lower() or "error while loading shared libraries" in text
          or "install-deps" in text):
        kind = STARTUP_MISSING_LIBRARIES
    else:
        kind = STARTUP_ERROR
    return f"{kind}: {type(exc).__name__}: {_first_line(exc)}"


def allowed_address(url: str) -> bool:
    """http(s) to a named public host: never a bare IP address, ``localhost`` or an internal name."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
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

    def __init__(self, egress: Optional[EgressProxy] = None) -> None:
        # Tests and the image check pass a proxy with their own name lookup; a run makes its own.
        self._egress = egress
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
            budget = _launch_timeout()
            try:
                if self._egress is None:
                    self._egress = EgressProxy()
                await self._egress.start()
                from playwright.async_api import async_playwright
                self._playwright = await asyncio.wait_for(async_playwright().start(), timeout=budget)
                self._browser = await asyncio.wait_for(
                    self._playwright.chromium.launch(
                        headless=True, args=list(LAUNCH_ARGS), timeout=budget * 1000,
                        proxy={"server": self._egress.url, "bypass": _PROXY_BYPASS}),
                    timeout=budget + 5)
                return True
            except asyncio.CancelledError:
                await self._close_quietly()
                raise
            except Exception as exc:       # not installed, no browser downloaded, missing libraries, no memory, slow
                self._failure = startup_failure(exc, budget)
                logger.warning("browser rendering is unavailable: %s", self._failure)
                await self._close_quietly()
                return False

    async def _close_quietly(self) -> None:
        try:
            await self.close()
        except Exception:
            logger.debug("closing a browser that did not start failed", exc_info=True)

    async def close(self) -> None:
        browser, playwright = self._browser, self._playwright
        self._browser = self._playwright = None
        try:
            if browser is not None:
                await browser.close()
        finally:
            try:
                if playwright is not None:
                    await playwright.stop()
            finally:
                if self._egress is not None:
                    await self._egress.close()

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
            # Hosts of this page's own navigation that the gate below stopped before any connection was made.
            gated: set[str] = set()

            def own_navigation(request: Any) -> bool:
                try:
                    return bool(request.is_navigation_request() and request.frame == page.main_frame)
                except Exception:
                    return False

            async def gate(route: Any) -> None:
                kind = route.request.resource_type
                if not admit_request(route.request.url, kind):
                    if own_navigation(route.request):
                        host = host_key(urlparse(route.request.url).hostname or "")
                        navigated.add(host)
                        gated.add(host)
                    await route.abort()
                    return
                if kind in _KEPT_TYPES and len(called) < MAX_REQUESTS and route.request.url not in called:
                    called.append(route.request.url)
                await route.continue_()

            # The hosts this page's own navigation asked for (the address and each redirect hop). A refusal counts
            # for this page only if it was for one of them: other pages share the proxy and may be refused at the
            # same moment for their own requests.
            navigated: set[str] = {host_key(urlparse(url).hostname or "")}

            def on_request(request: Any) -> None:
                if own_navigation(request):
                    navigated.add(host_key(urlparse(request.url).hostname or ""))

            page.on("request", on_request)
            await page.route("**/*", gate)
            mark = time.monotonic()
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            except Exception:
                # An https page or hop the proxy refused fails as a navigation error (the tunnel was refused), and so
                # does a page or hop the gate stopped (a bare IP address, localhost or an internal name).
                refused = set(gated)
                if self._egress is not None:
                    refused |= self._egress.refused_hosts(mark)
                if navigated & refused:
                    return Rendered(REFUSED_HOST, final_url=url, detail=_EGRESS_REFUSED)
                raise
            if (response is not None and self._egress is not None
                    and self._egress.is_own_refusal((await response.all_headers()).get(REFUSED_HEADER.lower()))
                    and host_key(urlparse(response.url).hostname or "") in self._egress.refused_hosts(mark)):
                # The page, or a redirect on the way to it, leads to an address the browser may not reach.
                return Rendered(REFUSED_HOST, final_url=response.url, detail=_EGRESS_REFUSED)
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
    # A page this record already had drawn (detection opens a script-drawn careers page, then job discovery reads
    # the same page) is read from that drawing: asking again would only meet the render limit.
    earlier = diagnostics.drawn_before(url)
    if earlier is not None:
        return earlier
    result = await _render(fetcher, url)
    try:
        if result.ok:
            diagnostics.remember_drawn(url, result)
        hints = diagnostics.vendor_hints(result.html, with_url=True) if result.ok else None
        diagnostics.note_render(url, result.state, why=why, status=result.status or None,
                                detail=result.detail or None, chars=len(result.html) if result.html else None,
                                hints=hints or None)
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


# A check that the browser in this environment starts and draws a page, without touching the network: the page
# is handed to the browser as text and every request it might make is refused. The worker image runs it at build
# time (``python -m csg.js_render``), so an image whose browser cannot start never ships.
_CHECK_PAGE = ("<html><body><div id=out></div><script>"
               "document.getElementById('out').textContent='rendered-by-script';</script></body></html>")


async def self_check() -> tuple[bool, str]:
    renderer = Renderer()
    try:
        if not await renderer._start():
            return False, renderer.failure
        context = await renderer._browser.new_context(user_agent=_USER_AGENT, service_workers="block",
                                                      accept_downloads=False)
        try:
            page = await context.new_page()
            await page.route("**/*", lambda route: route.abort())
            await page.set_content(_CHECK_PAGE, wait_until="load", timeout=_timeout() * 1000)
            drawn = await page.text_content("#out", timeout=_timeout() * 1000)
        finally:
            await context.close()
        version = renderer._browser.version
        if (drawn or "").strip() != "rendered-by-script":
            return False, f"page script did not run (got {drawn!r})"
        return True, f"chromium {version} started and ran a page script"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {_first_line(exc)}"
    finally:
        await renderer.close()


def _main() -> int:
    if not importable():
        print(f"js_render check: FAILED: {STARTUP_NOT_INSTALLED}")
        return 1
    try:
        ok, detail = asyncio.run(asyncio.wait_for(self_check(), timeout=_launch_timeout() + _timeout() * 2 + 15))
    except asyncio.TimeoutError:
        ok, detail = False, "check did not finish in time"
    print(f"js_render check: {'OK' if ok else 'FAILED'}: {detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_main())
