"""Script-drawn careers pages are read in a browser, only where that is allowed, and read like any other page.

The stand-in browser below hands back the page a real one would end up with. The last test starts a real
headless Chromium against a page served from this machine and is skipped where Playwright or its browser
is not installed. Nothing here reaches a company's website.
"""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from csg import ats, js_render
from csg.ats import diagnostics
from csg.jobs_discovery import discover_jobs
from jobweb import Web, company, job_page

SHELL = '<html><head><script src="/static/app.js"></script></head><body><div id="root"></div></body></html>'
LONG_PAGE = "<html><body><script>1</script>" + "<p>We build things and we like people. </p>" * 30 + "</body></html>"
DRAWN = ('<html><body><div id="root"><a href="https://boards.greenhouse.io/acme-hiring">See our open roles</a></div>'
         "</body></html>")
# A board whose token the company's name alone would not guess: only a link (drawn or called) can name it.
GREENHOUSE = {"https://boards-api.greenhouse.io/v1/boards/acme-hiring/jobs": (200, {"jobs": []}),
              "https://boards-api.greenhouse.io/v1/boards/acme-hiring": (200, {"name": "Acme"})}


def run(coro):
    return asyncio.run(coro)


class Browser:
    """A stand-in for ``js_render.Renderer``: what each address renders to, and what was asked for."""

    def __init__(self, drawn: dict[str, js_render.Rendered] | None = None, default: js_render.Rendered | None = None):
        self.drawn = drawn or {}
        self.default = default or js_render.Rendered(js_render.RENDERED, html=DRAWN, status=200)
        self.asked: list[str] = []

    async def render(self, url: str) -> js_render.Rendered:
        self.asked.append(url)
        found = self.drawn.get(url, self.default)
        return found if found.final_url else js_render.Rendered(
            found.state, html=found.html, final_url=url, status=found.status, requests=found.requests, detail=found.detail)


def using(browser, monkeypatch):
    monkeypatch.setenv("RESEARCH_JS_RENDER", "true")
    token = js_render._RENDERER.set(browser)
    return token


@pytest.fixture
def browser(monkeypatch):
    stand_in = Browser()
    token = using(stand_in, monkeypatch)
    yield stand_in
    js_render._RENDERER.reset(token)


# --------------------------------------------------------------------------
# when rendering is wanted at all
# --------------------------------------------------------------------------

def test_the_switch_and_the_default(monkeypatch):
    monkeypatch.setenv("RESEARCH_JS_RENDER", "true")
    assert js_render.enabled() is True
    monkeypatch.setenv("RESEARCH_JS_RENDER", "false")
    assert js_render.enabled() is False
    monkeypatch.delenv("RESEARCH_JS_RENDER")
    monkeypatch.setattr(js_render, "importable", lambda: True)
    assert js_render.enabled() is True
    monkeypatch.setattr(js_render, "importable", lambda: False)
    assert js_render.enabled() is False


@pytest.mark.parametrize("url,allowed", [
    ("https://acme.com/careers", True), ("http://careers.acme.com", True),
    ("https://127.0.0.1/careers", False), ("http://localhost:8000/x", False), ("https://10.0.0.5/jobs", False),
    ("https://intranet/jobs", False), ("https://host.internal/jobs", False), ("ftp://acme.com/careers", False),
    ("file:///etc/passwd", False), ("", False),
])
def test_only_a_named_public_web_address_is_ever_opened(url, allowed):
    assert js_render.allowed_address(url) is allowed


def test_a_script_drawn_page_is_told_from_a_page_with_text_and_from_a_bot_wall():
    assert diagnostics.script_drawn(200, SHELL) is True
    assert diagnostics.script_drawn(200, LONG_PAGE) is False
    assert diagnostics.script_drawn(403, SHELL) is False and diagnostics.script_drawn(200, "") is False
    wall = '<html><script>x</script><body>Just a moment... verify you are human</body></html>'
    assert diagnostics.script_drawn(200, wall) is False


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------

def test_a_board_the_script_draws_is_found_in_the_rendered_page_and_still_has_to_answer(browser):
    web = Web(pages={"https://acme.com/careers": (200, SHELL)}, jsons=GREENHOUSE)
    with diagnostics.recording() as log:
        found = run(ats.detect(web, "acme.com", "Acme"))
    assert found and found[:3] == ("greenhouse", "acme-hiring", "careers_page")
    assert browser.asked == ["https://acme.com/careers"]
    assert [(r["url"], r["state"], r["why"]) for r in log.renders] == [("https://acme.com/careers", "rendered", "script_drawn")]
    # the board still has to answer: a drawn link to a board that does not exist is not a board
    nothing = Web(pages={"https://acme.com/careers": (200, SHELL)})
    assert run(ats.detect(nothing, "acme.com", "Acme")) is None


def test_the_addresses_a_page_called_are_read_like_links(browser):
    browser.default = js_render.Rendered(js_render.RENDERED, html="<html></html>", status=200,
                                         requests=["https://boards-api.greenhouse.io/v1/boards/acme-hiring/jobs?content=true"])
    web = Web(pages={"https://acme.com/careers": (200, SHELL)}, jsons=GREENHOUSE)
    found = run(ats.detect(web, "acme.com", "Acme"))
    assert found and found[:2] == ("greenhouse", "acme-hiring")


def test_nothing_is_rendered_when_it_is_off_and_the_record_says_why(monkeypatch):
    web = Web(pages={"https://acme.com/careers": (200, SHELL)}, jsons=GREENHOUSE)
    with diagnostics.recording() as log:
        assert run(ats.detect(web, "acme.com", "Acme")) is None          # the board is only named by what the script draws
    assert {r["state"] for r in log.renders} == {"disabled"}
    record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    assert record["renders"][0]["why"] == "script_drawn"


def test_a_page_with_text_is_not_rendered_for_being_script_heavy(browser):
    web = Web(pages={"https://acme.com/careers": (200, LONG_PAGE)}, jsons=GREENHOUSE)
    run(ats.detect(web, "acme.com", "Acme"))
    # only the "nothing found anywhere" fallback may open it: never for the home page, never more than the cap
    assert "https://acme.com" not in browser.asked and len(browser.asked) <= js_render.MAX_RENDERS


def test_when_no_board_is_found_anywhere_the_careers_page_is_opened_in_a_browser(browser):
    web = Web(pages={"https://acme.com": (200, LONG_PAGE), "https://acme.com/careers": (200, LONG_PAGE + "<h1>Careers</h1>")}, jsons=GREENHOUSE)
    with diagnostics.recording() as log:
        found = run(ats.detect(web, "acme.com", "Acme"))
    assert found and found[:3] == ("greenhouse", "acme-hiring", "careers_page")
    assert browser.asked == ["https://acme.com/careers"]
    assert [r["why"] for r in log.renders] == ["no_board_found"]


def test_the_fallback_never_opens_more_pages_than_the_cap_and_never_one_twice(browser):
    browser.default = js_render.Rendered(js_render.RENDERED, html="<html>nothing here</html>", status=200)
    pages = {f"https://acme.com{p}": (200, LONG_PAGE + p) for p in ("/careers", "/jobs", "/about/careers", "/company/careers", "/join-us")}
    with diagnostics.recording():
        assert run(ats.detect(Web(pages=pages), "acme.com", "Acme")) is None
    assert len(browser.asked) == js_render.MAX_RENDERS == len(set(browser.asked))


def test_robots_txt_that_disallows_the_page_stops_it_being_opened(browser):
    web = Web(pages={"https://acme.com/careers": (200, SHELL),
                     "https://acme.com/robots.txt": (200, "User-agent: *\nDisallow: /careers\n")}, jsons=GREENHOUSE)
    with diagnostics.recording() as log:
        assert run(ats.detect(web, "acme.com", "Acme")) is None
    assert browser.asked == [] and {r["state"] for r in log.renders} == {"robots_disallow"}


def test_a_host_that_has_refused_us_is_never_opened_in_a_browser(browser):
    web = Web(pages={"https://acme.com/robots.txt": (200, "")}, default=(403, ""))
    with diagnostics.recording():
        run(ats.detect(web, "acme.com", "Acme"))
        again = run(js_render.render(web, "https://acme.com/careers", why="script_drawn"))
    assert again.state == js_render.HOST_BLOCKED and browser.asked == []


def test_a_refusal_the_browser_met_is_a_refusal_for_the_host(browser):
    browser.default = js_render.Rendered(js_render.REFUSED, status=403)
    web = Web(pages={"https://acme.com/careers": (200, SHELL)})
    with diagnostics.recording() as log:
        run(ats.detect(web, "acme.com", "Acme"))
    assert log.renders[0]["state"] == "refused" and log.renders[0]["status"] == 403
    assert log.hosts["acme.com"]["refused"] >= 1                 # noted exactly like a plain read's refusal


def test_a_browser_that_cannot_start_is_recorded_not_raised(monkeypatch):
    class Broken(js_render.Renderer):
        async def _start(self):
            self._failure = "BrowserType.launch: executable does not exist"
            return False
    token = using(Broken(), monkeypatch)
    try:
        web = Web(pages={"https://acme.com/careers": (200, SHELL)})
        with diagnostics.recording() as log:
            assert run(ats.detect(web, "acme.com", "Acme")) is None
        assert log.renders[0]["state"] == "unavailable" and "executable" in log.renders[0]["detail"]
    finally:
        js_render._RENDERER.reset(token)


def test_a_page_the_browser_was_sent_away_from_is_not_used():
    assert js_render._same_site("https://acme.com/careers", "https://www.acme.com/careers/") is True
    assert js_render._same_site("https://acme.com/careers", "https://careers.acme.com/") is True
    assert js_render._same_site("https://acme.com/careers", "https://evil.example/careers") is False


# --------------------------------------------------------------------------
# job discovery
# --------------------------------------------------------------------------

def test_jobs_a_script_drawn_careers_page_lists_are_read_and_confirmed_on_their_own_pages(browser):
    drawn = '<html><body><a href="/careers/senior-data-engineer">Senior Data Engineer</a></body></html>'
    browser.default = js_render.Rendered(js_render.RENDERED, html=drawn, status=200)
    web = Web(pages={"https://acme.com/careers": (200, SHELL),
                     "https://acme.com/careers/senior-data-engineer": job_page("Senior Data Engineer")})
    result = run(discover_jobs(web, company("acme.com", "Acme"), None))
    assert result.outcome == "verified_careers_page" and result.hiring_signal == "confirmed"
    assert [p.title for p in result.postings] == ["Senior Data Engineer"]
    assert result.postings[0].url == "https://acme.com/careers/senior-data-engineer"      # the job's own address
    assert "read in a browser" in result.notes


def test_a_rendered_page_that_left_the_companys_site_is_not_used(browser):
    browser.default = js_render.Rendered(
        js_render.RENDERED, html='<a href="https://other.example/jobs/ceo">CEO</a>', final_url="https://other.example/x", status=200)
    web = Web(pages={"https://acme.com/careers": (200, SHELL)})
    result = run(discover_jobs(web, company("acme.com", "Acme"), None))
    assert result.postings == []


def test_without_a_browser_a_script_drawn_page_finds_nothing_and_invents_nothing():
    web = Web(pages={"https://acme.com/careers": (200, SHELL)})
    result = run(discover_jobs(web, company("acme.com", "Acme"), None))
    assert result.postings == [] and result.hiring_signal != "none"


# --------------------------------------------------------------------------
# a real browser, against a page served from this machine
# --------------------------------------------------------------------------

PAGE = """<html><head><script>
window.addEventListener('load', function () {
  var a = document.createElement('a'); a.href = 'https://boards.greenhouse.io/acme'; a.textContent = 'Open roles';
  document.body.appendChild(a);
  fetch('/api/jobs').then(function (r) { return r.text(); });
});
</script></head><body></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self):                                          # noqa: N802 (http.server's name)
        _Handler.seen.append(self.path)
        body = PAGE.encode() if self.path.startswith("/careers") else b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if self.path.startswith("/careers") else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def _real_browser_available() -> bool:
    if not js_render.importable():
        return False

    async def probe() -> bool:
        renderer = js_render.Renderer()
        try:
            return await renderer._start()
        finally:
            await renderer.close()
    try:
        return asyncio.run(probe())
    except Exception:
        return False


@pytest.mark.skipif(not _real_browser_available(), reason="Playwright and its Chromium are not installed")
def test_a_real_browser_returns_what_the_script_drew_and_the_addresses_it_called(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    from csg.egress import EgressProxy

    # The browser may not reach this machine, so the proxy is told that the test name is a public address and
    # that this address is answered by the local test server.
    async def resolver(host, port):
        return ["8.8.8.8"] if host == "careers.acme-test.com" else []

    async def opener(ip, port):
        return await asyncio.open_connection("127.0.0.1", server.server_port)

    async def go():
        renderer = js_render.Renderer(egress=EgressProxy(resolver=resolver, opener=opener))
        try:
            return await renderer.render("http://careers.acme-test.com/careers")
        finally:
            await renderer.close()
    try:
        result = asyncio.run(go())
    finally:
        server.shutdown()
    assert result.ok and result.status == 200
    assert "https://boards.greenhouse.io/acme" in result.html                     # drawn by the script, absent from the page source
    assert any(u.endswith("/api/jobs") for u in result.requests)                  # the data call it made
    assert "https://boards.greenhouse.io/acme" not in PAGE.replace("'https://boards.greenhouse.io/acme'", "")


@pytest.mark.parametrize("url,kind,admitted", [
    ("https://acme.com/app.js", "script", True), ("https://api.greenhouse.io/v1/boards/acme/jobs", "xhr", True),
    ("data:text/plain;base64,AAAA", "script", True), ("https://acme.com/logo.png", "image", False),
    ("https://acme.com/f.woff2", "font", False),
    ("http://169.254.169.254/latest/meta-data/", "xhr", False), ("http://127.0.0.1:8000/admin", "fetch", False),
    ("http://localhost/x", "document", False), ("http://intranet/x", "xhr", False), ("file:///etc/passwd", "document", False),
])
def test_a_page_script_cannot_steer_the_browser_at_an_internal_address(url, kind, admitted):
    assert js_render.admit_request(url, kind) is admitted
