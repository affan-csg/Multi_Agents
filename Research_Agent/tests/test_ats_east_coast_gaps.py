"""Regression tests for the ATS and job-source gaps found in the 30-company East Coast run (2026-12-15).

Each test stands for one confirmed defect, in the shape the run's stored evidence and a read of the public pages
showed. The companies here are made up and every page, board and browser is a stand-in: nothing reaches a company's
site or a board, and none of the five companies' pages or boards is used.

* An empty board that names the company's website as its own was called "ownership unconfirmed" (Tresata,
  Clarifai: their Workable accounts declare tresata.com and clarifai.com and list nothing).
* A guessed empty board stopped detection before the careers page was opened in a browser, and an empty guessed
  board that names the company's website did not beat one that names another company's (Wiz).
* A careers page whose job list is fetched by its own script after load was never opened in a browser, because
  its text made it look like an ordinary page (Wiz).
* Workable's embedded job widget (``whr_embed(<account number>)``) was not read as a board link (JupiterOne).
* A page the browser did open was reported as "not opened in a browser" because a later ask for it was refused
  by the render limit, and a vendor address the drawn page carries was not kept (Varonis, on Jobvite).
"""

from __future__ import annotations

import asyncio

import pytest

from csg import ats, js_render, source_access
from csg.ats import diagnostics
from csg.jobs_discovery import BOARD_NO_OPENINGS, BOARD_OWNERSHIP_UNCONFIRMED, discover_jobs
from jobweb import Web, company, job_page, with_open_roles

WORKABLE_WIDGET = "https://apply.workable.com/api/v1/widget/accounts/{}"
WORKABLE_ACCOUNT = "https://apply.workable.com/api/v1/accounts/{}"
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board/{}"
ASHBY_PAGE = "https://jobs.ashbyhq.com/{}"
GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{}/jobs"

# Workable's documented embed snippet, as a careers page carries it (the account number is made up).
EMBED = ("<script src='https://www.workable.com/assets/embed.js' type='text/javascript'></script>"
         "<script type='text/javascript' charset='utf-8'>whr(document).ready(function(){"
         " whr_embed(123456, {detail: 'titles', base: 'jobs', zoom: 'country', grouping: 'none'}); });</script>")
PROSE = "<p>" + "We build things for people who care about data and we are hiring across teams. " * 6 + "</p>"


def run(coro):
    return asyncio.run(coro)


def detect(web, domain="acme.com", name="Acme", **kwargs):
    async def go():
        with diagnostics.recording() as log:
            found = await ats.detect(web, domain, name, **kwargs)
        return found, log
    return run(go())


def discover(web, co, ats_result, log=None):
    async def go():
        with diagnostics.recording(log) as kept:
            result = await discover_jobs(web, co, ats_result)
        return result, kept
    return run(go())


class Browser:
    """A stand-in for ``js_render.Renderer``: what each address draws to, and what was asked for."""

    def __init__(self, drawn: dict[str, str]):
        self.drawn = drawn
        self.asked: list[str] = []

    async def render(self, url: str) -> js_render.Rendered:
        self.asked.append(url)
        html = self.drawn.get(url)
        if html is None:
            return js_render.Rendered(js_render.ERROR, detail="nothing drawn")
        return js_render.Rendered(js_render.RENDERED, html=html, final_url=url, status=200)


@pytest.fixture
def browser(monkeypatch):
    stand_in = Browser({})
    monkeypatch.setenv("RESEARCH_JS_RENDER", "true")
    token = js_render._RENDERER.set(stand_in)
    yield stand_in
    js_render._RENDERER.reset(token)


def empty_workable(token, website):
    return {WORKABLE_WIDGET.format(token): (200, {"name": token, "jobs": []}),
            WORKABLE_ACCOUNT.format(token): (200, {"id": 1, "subdomain": token, "url": website})}


# --------------------------------------------------------------------------
# JupiterOne: the embedded Workable widget is the careers page's board link
# --------------------------------------------------------------------------

def test_the_workable_widget_embedded_on_the_careers_page_is_the_companys_board():
    job = {"shortcode": "AB12", "title": "Backend Engineer", "city": "Boston", "country": "United States",
           "url": "https://apply.workable.com/acme-security/j/AB12/"}
    web = Web(pages={"https://acme.com/careers": (200, "<html><body><h1>Careers</h1>" + EMBED + "</body></html>")},
              jsons={WORKABLE_WIDGET.format("123456"): (200, {"name": "Acme", "jobs": [job]})})
    found, _ = detect(web)
    assert found == ("workable", "123456", "careers_page", "https://acme.com/careers")
    postings = run(ats.fetch_postings(web, "acme.com", "workable", "123456"))
    assert [p.title for p in postings] == ["Backend Engineer"]
    assert postings[0].url == "https://apply.workable.com/acme-security/j/AB12/"


def test_a_whr_embed_call_without_workables_script_is_not_taken():
    page = "<html><body><script>whr_embed(123456, {});</script></body></html>"
    web = Web(pages={"https://acme.com/careers": (200, page)},
              jsons={WORKABLE_WIDGET.format("123456"): (200, {"name": "Acme", "jobs": []})})
    found, _ = detect(web)
    assert found is None or found[1] != "123456"


def test_a_page_that_embeds_two_workable_accounts_proves_neither():
    page = EMBED + EMBED.replace("123456", "654321")
    web = Web(pages={"https://acme.com/careers": (200, page)},
              jsons={WORKABLE_WIDGET.format("123456"): (200, {"name": "Acme", "jobs": []}),
                     WORKABLE_WIDGET.format("654321"): (200, {"name": "Globex", "jobs": []})})
    found, log = detect(web)
    assert found is None or found[1] not in ("123456", "654321")
    assert log.ambiguous and log.ambiguous[0]["provider"] == "workable"


def test_an_embedded_account_that_is_not_a_workable_board_is_not_taken():
    web = Web(pages={"https://acme.com/careers": (200, EMBED)},
              jsons={WORKABLE_WIDGET.format("123456"): (404, None)})
    found, _ = detect(web)
    assert found is None or found[1] != "123456"


# --------------------------------------------------------------------------
# Wiz: an empty guess does not stop the careers page from being opened, and the empty board that names the
# company's website beats one that names another company's
# --------------------------------------------------------------------------

def test_an_empty_guessed_board_naming_the_companys_website_beats_one_naming_another():
    # Ashby is guessed before Workable: before the fix the first empty board answered won, whoever's it was.
    web = Web(pages={"https://acme.com/careers": (200, "<html><body>" + PROSE + "</body></html>"),
                     ASHBY_PAGE.format("acme"): (200, '{"publicWebsite":"https://www.globex-security.com/"}')},
              jsons={ASHBY_API.format("acme"): (200, {"jobs": []}),
                     **empty_workable("acme", "http://www.acme.com")})
    found, _ = detect(web)
    assert found[:3] == ("workable", "acme", "token_probe")


def test_an_empty_guessed_board_does_not_stop_the_careers_page_being_opened_in_a_browser(browser):
    browser.drawn["https://acme.com/careers"] = (
        '<html><body><a href="https://boards.greenhouse.io/acmehiring">Open roles</a></body></html>')
    web = Web(pages={"https://acme.com/careers": (200, "<html><body>" + PROSE + "</body></html>")},
              jsons={**empty_workable("acme", "http://www.globex-security.com"),
                     GREENHOUSE_API.format("acmehiring"): (200, {"jobs": []}),
                     "https://boards-api.greenhouse.io/v1/boards/acmehiring": (200, {"name": "Acme"})})
    found, _ = detect(web)
    assert found[:3] == ("greenhouse", "acmehiring", "careers_page")
    assert browser.asked == ["https://acme.com/careers"]


def test_with_no_browser_the_empty_guess_is_still_what_detection_saw():
    web = Web(pages={"https://acme.com/careers": (200, "<html><body>" + PROSE + "</body></html>")},
              jsons=empty_workable("acme", "http://www.globex-security.com"))
    found, _ = detect(web)
    assert found[:3] == ("workable", "acme", "token_probe")


def test_a_careers_page_whose_jobs_its_own_script_fetches_is_opened_when_research_reported_roles(browser):
    page = "<html><body><h1>Careers at Acme</h1>" + PROSE + "</body></html>"
    drawn = ('<html><body><h1>Careers at Acme</h1><ul>'
             '<li><a href="https://acme.com/careers/job/4621534006/backend-engineer">Backend Engineer</a></li>'
             '</ul></body></html>')
    browser.drawn["https://acme.com/careers"] = drawn
    web = Web(pages={"https://acme.com/careers": (200, page),
                     "https://acme.com/careers/job/4621534006/backend-engineer": job_page("Backend Engineer")})
    co = with_open_roles(company(careers_url="https://acme.com/careers"), ["Backend Engineer"],
                         "https://acme.com/careers")
    result, log = discover(web, co, None)
    assert any(r.get("why") == "no_jobs_found" and r.get("state") == "rendered" for r in log.renders)
    assert "Backend Engineer" in [p.title for p in result.postings]


def test_a_careers_page_is_not_opened_in_a_browser_when_nothing_says_the_company_has_roles(browser):
    browser.drawn["https://acme.com/careers"] = "<html><body>drawn</body></html>"
    web = Web(pages={"https://acme.com/careers": (200, "<html><body><h1>Careers</h1>" + PROSE + "</body></html>")})
    _, log = discover(web, company(careers_url="https://acme.com/careers"), None)
    assert not any(r.get("why") == "no_jobs_found" for r in log.renders)
    assert browser.asked == []


# --------------------------------------------------------------------------
# Tresata, Clarifai: an empty board that names the company's website is the company's board, not "unconfirmed"
# --------------------------------------------------------------------------

def _record(log, ats_result, result, co):
    diagnostics.attach(co, log, ats_result=ats_result, ledger=result.ledger)
    return co.research_outcomes[diagnostics.KEY]


@pytest.mark.parametrize("detected_by", [ats.CITED_BY, "token_probe"])
def test_an_empty_board_that_names_the_companys_website_is_shown_as_the_companys(detected_by):
    web = Web(jsons=empty_workable("acme", "http://www.acme.com"))
    co = company()
    ats_result = ("workable", "acme", detected_by, None)
    result, log = discover(web, co, ats_result)
    stage = result.ledger["stages"]["ats"]
    assert stage["status"] == "empty"
    assert stage["verification"]["state"] == BOARD_NO_OPENINGS
    assert stage["verification"]["ownership_confirmed"] is True
    assert stage["verification"]["ownership_proof"] == ats.ownership.WEBSITE
    # Still unlinked: an empty board nothing of the company's own links says nothing about hiring.
    assert result.hiring_signal != "none" and result.ats_provider is None
    record = _record(log, ats_result, result, co)
    assert record["ats_candidate"]["state"] == "owned_empty"
    reason = source_access.explain(co.research_outcomes, None, result.hiring_signal)["ats"]
    assert reason["code"] == source_access.BOARD_FOUND_NO_OPENINGS
    assert reason["label"] == "Workable board found, no openings listed"
    assert "website" in reason["detail"] and "not hiring" in reason["detail"]
    assert not reason["inaccessible"]


def test_an_empty_cited_board_that_names_another_companys_website_stays_unconfirmed():
    web = Web(jsons=empty_workable("acme", "http://www.globex.com"))
    co = company()
    ats_result = ("workable", "acme", ats.CITED_BY, None)
    result, log = discover(web, co, ats_result)
    verification = result.ledger["stages"]["ats"]["verification"]
    assert verification["state"] == BOARD_OWNERSHIP_UNCONFIRMED and "ownership_proof" not in verification
    record = _record(log, ats_result, result, co)
    assert record["ats_candidate"]["state"] == "cited_empty"
    reason = source_access.explain(co.research_outcomes, None, result.hiring_signal)["ats"]
    assert reason["code"] == source_access.BOARD_UNCONFIRMED


def test_an_empty_board_whose_owner_cannot_be_read_stays_unconfirmed():
    web = Web(jsons={WORKABLE_WIDGET.format("acme"): (200, {"name": "acme", "jobs": []}),
                     WORKABLE_ACCOUNT.format("acme"): (503, None)})
    result, _ = discover(web, company(), ("workable", "acme", "token_probe", None))
    assert result.ledger["stages"]["ats"]["verification"]["state"] == BOARD_OWNERSHIP_UNCONFIRMED


# --------------------------------------------------------------------------
# Varonis: a page the browser opened stays opened, and the vendor its drawn page names is kept
# --------------------------------------------------------------------------

SHELL = '<html><head><script src="/static/app.js"></script></head><body><div id="root"></div></body></html>'
JOBVITE_APP = ("<html><body><div id='root'>Current Openings Country All Countries</div>"
               "<script>window.Jobvite = { baseUrl: '//jobs.jobvite.com' };</script></body></html>")


def test_a_page_opened_in_a_browser_is_not_reported_as_not_opened_after_the_render_limit():
    url = "https://careers.acme.com/"
    outcomes = {diagnostics.KEY: {
        "version": 1, "board_detected": False, "attempts": [],
        "pages": [{"step": "careers_scan", "url": url, "status": 200, "bytes": 2048, "text_chars": 40,
                   "js_shell": True}],
        "renders": [{"url": url, "state": "rendered", "why": "script_drawn", "status": 200, "chars": 183199},
                    {"url": url, "state": "not_asked", "why": "script_drawn",
                     "detail": "render limit for this company reached"}]}}
    assert source_access._render_states(outcomes[diagnostics.KEY]["renders"])[url]["state"] == "rendered"
    reason = source_access.explain(outcomes, None, None)["ats"]
    assert reason["code"] != source_access.JS_REQUIRED


def test_a_page_that_was_never_opened_is_still_reported_as_needing_a_browser():
    url = "https://careers.acme.com/jobs"
    outcomes = {diagnostics.KEY: {
        "version": 1, "board_detected": False, "attempts": [],
        "pages": [{"step": "careers_scan", "url": url, "status": 200, "bytes": 2048, "text_chars": 40,
                   "js_shell": True}],
        "renders": [{"url": url, "state": "not_asked", "why": "script_drawn",
                     "detail": "render limit for this company reached"}]}}
    assert source_access.explain(outcomes, None, None)["ats"]["code"] == source_access.JS_REQUIRED


def test_a_vendor_address_written_protocol_relative_in_a_script_is_a_hint():
    hints = diagnostics.vendor_hints(JOBVITE_APP, with_url=True)
    assert [(h["vendor"], h["host"]) for h in hints] == [("Jobvite", "jobs.jobvite.com")]
    assert diagnostics.vendor_hints("<p>We moved off jobvite.com last year // jobs.jobvite.com</p>") == []


def test_the_vendor_a_drawn_careers_app_names_is_kept_and_explains_the_missing_ats(browser):
    browser.drawn["https://careers.acme.com"] = JOBVITE_APP
    web = Web(pages={"https://careers.acme.com": (200, SHELL)})
    found, log = detect(web)
    assert found is None
    drawn = next(r for r in log.renders if r["url"] == "https://careers.acme.com")
    assert drawn["state"] == "rendered" and drawn["vendor_hints"][0]["vendor"] == "Jobvite"
    record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    assert record["ats_vendor_hint"]["vendor"] == "Jobvite" and record["ats_vendor_hint"]["rendered"] is True
    reason = source_access.explain({diagnostics.KEY: record}, None, None)["ats"]
    assert (reason["code"], reason["label"]) == (source_access.UNSUPPORTED_ATS, "Unsupported ATS provider (Jobvite)")


def test_job_discovery_reads_the_page_detection_already_had_drawn_instead_of_asking_again(browser):
    browser.drawn["https://careers.acme.com"] = JOBVITE_APP
    web = Web(pages={"https://careers.acme.com": (200, SHELL)})

    async def go():
        with diagnostics.recording() as log:
            found = await ats.detect(web, "acme.com", "Acme")
            await discover_jobs(web, company(), found)
        return log
    log = run(go())
    assert browser.asked.count("https://careers.acme.com") == 1
    states = [r["state"] for r in log.renders if r["url"] == "https://careers.acme.com"]
    assert states == ["rendered"]
