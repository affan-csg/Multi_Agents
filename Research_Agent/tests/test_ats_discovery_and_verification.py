"""Careers-page discovery and board verification, for the cases the GA and Midwest tests left open.

* Discovery: a board address written encoded, held in script data, behind a same-site frame or canonical page,
  or reached by a redirect; a board whose address does not resemble the company (``m1finance`` beside ``m1.com``),
  which is taken only when the board itself shows it is the company's; boards of another company, never taken.
* Verification: what reading a detected board showed is kept as separate facts (detected, owned, read, openings),
  so a detected board never reads as confirmed openings.

All fake web, no network. The companies are made up; none of the 27 companies' pages or boards is used.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from csg import ats, redetect, source_access
from csg.ats import diagnostics
from csg.jobs_discovery import (
    BOARD_EXTRACTION_FAILED, BOARD_INACCESSIBLE, BOARD_NO_OPENINGS, BOARD_NOT_DETECTED, BOARD_OPENINGS_FOUND,
    BOARD_OWNERSHIP_UNCONFIRMED, board_verification, discover_jobs,
)
from jobweb import Web, company

FIXTURES = Path(__file__).parent / "fixtures" / "ats"
GEM_POSTS = json.loads((FIXTURES / "gem_job_posts.json").read_text())
JAZZ_FEED = (FIXTURES / "jazzhr_feed.xml").read_text()
TRINET_BOARD = (FIXTURES / "trinet_board.html").read_text()

LEVER_API = "https://api.lever.co/v0/postings/{}?mode=json"
GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{}/jobs"


def run(coro):
    return asyncio.run(coro)


def detect(web, domain="acme.com", name="Acme"):
    async def go():
        with diagnostics.recording() as log:
            found = await ats.detect(web, domain, name)
        return found, log
    return run(go())


def lever_job(ident="1", title="Backend Engineer", description="Build things."):
    return {"id": ident, "text": title, "categories": {"location": "Remote", "team": "Engineering"},
            "hostedUrl": f"https://jobs.lever.co/x/{ident}", "descriptionPlain": description}


# --- new vendors found on the company's own page --------------------------------------------------

def test_a_gem_board_linked_from_the_careers_page_is_detected():
    web = Web(pages={"https://acme.com/careers": (200, '<a href="https://jobs.gem.com/acme">Open roles</a>')},
              jsons={"https://api.gem.com/job_board/v0/acme/job_posts/": (200, GEM_POSTS)})
    found, _ = detect(web)
    assert found[:3] == ("gem", "acme", "careers_page")


def test_a_jazzhr_board_in_an_iframe_is_detected():
    page = '<iframe src="https://acme.applytojob.com/apply" title="Jobs"></iframe>'
    web = Web(pages={"https://acme.com/careers": (200, page),
                     "https://app.jazz.co/feeds/export/jobs/acme": (200, JAZZ_FEED)})
    found, _ = detect(web)
    assert found[:3] == ("jazzhr", "acme", "careers_page")


def test_a_trinet_board_is_matched_on_its_name_not_its_number():
    board = TRINET_BOARD.replace("1-trinet-cloud", "42-acme")
    web = Web(pages={"https://acme.com/careers": (200, '<a href="https://app.trinethire.com/companies/42-acme/jobs">Jobs</a>'),
                     "https://app.trinethire.com/companies/42-acme/jobs": (200, board)})
    found, _ = detect(web)
    assert found[:3] == ("trinet", "42-acme", "careers_page")


def test_another_companys_trinet_board_is_never_taken_from_a_link():
    board = TRINET_BOARD.replace("1-trinet-cloud", "7-globex")
    web = Web(pages={"https://acme.com/careers": (200, '<a href="https://app.trinethire.com/companies/7-globex/jobs">Jobs</a>'),
                     "https://app.trinethire.com/companies/7-globex/jobs": (200, board)})
    found, log = detect(web)
    assert found is None
    assert {"provider": "trinet", "token": "7-globex"}.items() <= log.unmatched[0].items()


def test_a_closed_board_the_page_still_links_is_never_detected():
    # JazzHR answers 410 for an account whose career page is inactive: not a board, so nothing is detected.
    web = Web(pages={"https://acme.com/careers": (200, '<a href="https://acme.applytojob.com/apply">Jobs</a>'),
                     "https://app.jazz.co/feeds/export/jobs/acme": (410, "")})
    found, log = detect(web)
    assert found is None
    assert any(a["provider"] == "jazzhr" and a["result"] == diagnostics.NOT_A_BOARD for a in log.attempts)


# --- addresses written in other ways --------------------------------------------------------------

def test_a_percent_encoded_board_address_is_read():
    page = '<a href="/go?to=https%3A%2F%2Fjobs.lever.co%2Facme%2Fapply">See open roles</a>'
    web = Web(pages={"https://acme.com/careers": (200, page)},
              jsons={LEVER_API.format("acme"): (200, [lever_job()])})
    assert detect(web)[0][:3] == ("lever", "acme", "careers_page")


def test_an_entity_encoded_board_address_is_read():
    page = '<div data-href="https:&#x2F;&#x2F;jobs.lever.co&#x2F;acme"></div>'
    web = Web(pages={"https://acme.com/careers": (200, page)},
              jsons={LEVER_API.format("acme"): (200, [lever_job()])})
    assert detect(web)[0][:2] == ("lever", "acme")


def test_a_board_held_only_in_a_script_drawn_pages_data_is_read():
    # A page that draws its job list with JavaScript, the board address only in its script data.
    page = ('<div id="root"></div><script>window.__DATA__={"jobsUrl":"https:\\/\\/jobs.gem.com\\/acme"}</script>'
            '<noscript>You need to enable JavaScript to run this app.</noscript>')
    web = Web(pages={"https://acme.com/careers": (200, page)},
              jsons={"https://api.gem.com/job_board/v0/acme/job_posts/": (200, GEM_POSTS)})
    assert detect(web)[0][:2] == ("gem", "acme")


def test_a_same_site_frame_is_followed_to_its_board():
    landing = '<h1>Join us</h1><iframe src="https://careers.acme.com/embed/openings"></iframe>'
    framed = '<a href="https://boards.greenhouse.io/acme/jobs/1">Engineer</a>'
    web = Web(pages={"https://acme.com/careers": (200, landing), "https://careers.acme.com/embed/openings": (200, framed)},
              jsons={GREENHOUSE_API.format("acme"): (200, {"jobs": []})})
    assert detect(web)[0][:2] == ("greenhouse", "acme")


def test_a_frame_on_another_site_is_not_followed():
    landing = '<iframe src="https://widgets.example.net/acme/openings"></iframe>'
    web = Web(pages={"https://acme.com/careers": (200, landing)})
    detect(web)
    assert "https://widgets.example.net/acme/openings" not in web.requested


def test_the_careers_pages_canonical_address_is_followed():
    landing = '<link rel="canonical" href="https://acme.com/company/life-at-acme"><p>Loading</p>'
    canonical = '<a href="https://jobs.lever.co/acme">Openings</a>'
    web = Web(pages={"https://acme.com/careers": (200, landing), "https://acme.com/company/life-at-acme": (200, canonical)},
              jsons={LEVER_API.format("acme"): (200, [])})
    assert detect(web)[0][:2] == ("lever", "acme")


def test_a_careers_address_that_redirects_to_a_jazzhr_board_names_it():
    web = Web(pages={"https://acme.com/careers": (200, "<html>Redirecting</html>"),
                     "https://app.jazz.co/feeds/export/jobs/acme": (200, JAZZ_FEED)},
              redirects={"https://acme.com/careers": "https://acme.applytojob.com/apply"})
    assert detect(web)[0][:2] == ("jazzhr", "acme")


def test_candidate_subpages_add_frames_and_canonical_pages_once():
    body = ('<iframe src="/careers/list"></iframe><link rel="canonical" href="https://acme.com/careers">'
            '<iframe src="https://evil.example/x"></iframe>')
    assert ats._candidate_subpages("https://acme.com/careers", body) == ["https://acme.com/careers/list"]


# --- a board whose address does not resemble the company ------------------------------------------

def _m1_site(board_page_links: str, postings=None):
    page = '<h1>Careers at M1</h1><a href="https://jobs.lever.co/m1finance">See all openings</a>'
    return Web(pages={"https://m1.com/careers": (200, page),
                      "https://jobs.lever.co/m1finance": (200, f'<a href="{board_page_links}">Company site</a>')},
               jsons={LEVER_API.format("m1finance"): (200, postings if postings is not None else [lever_job()])})


def test_a_linked_board_with_another_name_is_taken_when_the_board_links_back_to_the_company():
    found, log = detect(_m1_site("https://m1.com/"), domain="m1.com", name="M1")
    assert found[:3] == ("lever", "m1finance", "careers_page")
    proof = [a for a in log.attempts if a.get("step") == "careers_page_unmatched_proof"]
    assert proof and proof[-1]["result"] == "proven"


def test_a_linked_board_with_another_name_is_not_taken_on_the_link_alone():
    found, log = detect(_m1_site("https://globex.example/"), domain="m1.com", name="M1")
    assert found is None
    proof = [a for a in log.attempts if a.get("step") == "careers_page_unmatched_proof"]
    assert proof and proof[-1]["result"] == "unproven"
    record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    assert record["unmatched_boards"][0]["token"] == "m1finance"
    reason = source_access.explain({diagnostics.KEY: record})["ats"]
    assert reason["code"] == source_access.BOARD_UNCONFIRMED and "m1finance" in reason["detail"]
    audit = source_access.audit({"research_outcomes": {diagnostics.KEY: record}, "ats_provider": None})
    assert "unproven_board" in (audit["category"], *audit["also"])


def test_an_opening_that_gives_the_companys_address_also_proves_the_board():
    web = _m1_site("https://globex.example/", postings=[lever_job(description="Apply at careers@m1.com")])
    assert detect(web, domain="m1.com", name="M1")[0][:2] == ("lever", "m1finance")


def test_no_more_than_two_unrelated_boards_are_asked():
    page = "".join(f'<a href="https://jobs.lever.co/other{i}">x</a>' for i in range(5))
    web = Web(pages={"https://m1.com/careers": (200, page)},
              jsons={LEVER_API.format(f"other{i}"): (200, []) for i in range(5)})
    detect(web, domain="m1.com", name="M1")
    asked = {u for u in web.requested if u.startswith("https://api.lever.co/v0/postings/other")}
    assert len(asked) <= ats.MAX_UNMATCHED_BOARDS


def test_unrelated_boards_are_not_kept_once_a_board_is_recorded():
    log = diagnostics.Log()
    with diagnostics.recording(log):
        diagnostics.note_unmatched_board("lever", "globex", "https://acme.com/careers")
    record = diagnostics.summarize(log, ats_result=("greenhouse", "acme", "careers_page", None),
                                   recorded_provider="greenhouse", ledger={})
    assert "unmatched_boards" not in record


# --- vendor hints: a board Research reads is not an unsupported vendor ----------------------------

@pytest.mark.parametrize("page,vendor", [
    ('<a href="https://jobs.gem.com/acme">Jobs</a>', None),
    ('<iframe src="https://acme.applytojob.com/apply"></iframe>', None),
    ('<a href="https://app.trinethire.com/companies/42-acme/jobs">Jobs</a>', None),
    ('<script src="https://app.trinethire.com/embed.js"></script>', "TriNet Hire"),
    ('<a href="https://www.applytojob.com/">JazzHR</a>', "JazzHR"),
    # Paylocity has an adapter now, so its board link is read, not flagged as an unsupported vendor.
    ('<a href="https://recruiting.paylocity.com/recruiting/jobs/All/abc/Acme">Jobs</a>', None),
    ('<a href="https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL">Jobs</a>', "Dayforce"),
])
def test_vendor_hints_skip_only_boards_research_reads(page, vendor):
    hints = diagnostics.vendor_hints(page)
    assert [h["vendor"] for h in hints] == ([vendor] if vendor else [])


@pytest.mark.parametrize("hint,readable", [
    ({"vendor": "Gem", "host": "jobs.gem.com"}, True),
    ({"vendor": "JazzHR", "host": "acme.applytojob.com"}, True),
    ({"vendor": "JazzHR", "host": "www.applytojob.com"}, False),
    ({"vendor": "TriNet Hire", "host": "app.trinethire.com"}, True),
    ({"vendor": "TriNet Hire", "host": "app.trinethire.com", "url": "https://app.trinethire.com/embed.js"}, False),
    ({"vendor": "TriNet Hire", "host": "app.trinethire.com",
      "url": "https://app.trinethire.com/companies/42-acme/jobs"}, True),
    # Paylocity has an adapter now: an older hint for it is flagged for a re-detection.
    ({"vendor": "Paylocity", "host": "recruiting.paylocity.com"}, True),
    ({"vendor": "Dayforce", "host": "jobs.dayforcehcm.com"}, False),
])
def test_older_records_of_a_now_readable_vendor_are_flagged_for_a_recheck(hint, readable):
    assert source_access.readable_vendor(hint) is readable


# --- what reading a board showed ------------------------------------------------------------------

@pytest.mark.parametrize("state,detected_by,listed,expected", [
    (BOARD_OPENINGS_FOUND, "careers_page", 3,
     {"ats_detected": True, "ownership_confirmed": True, "board_accessed": True, "openings": 3}),
    (BOARD_NO_OPENINGS, "careers_page", 0,
     {"ats_detected": True, "ownership_confirmed": True, "board_accessed": True, "openings": 0}),
    (BOARD_OWNERSHIP_UNCONFIRMED, "token_probe", 4,
     {"ats_detected": True, "ownership_confirmed": False, "board_accessed": True, "openings": 4}),
    (BOARD_INACCESSIBLE, "careers_page", None,
     {"ats_detected": True, "ownership_confirmed": True, "board_accessed": False, "openings": None}),
    (BOARD_INACCESSIBLE, "token_probe", None,
     {"ats_detected": True, "ownership_confirmed": None, "board_accessed": False, "openings": None}),
    (BOARD_EXTRACTION_FAILED, "careers_page", None,
     {"ats_detected": True, "ownership_confirmed": True, "board_accessed": False, "openings": None}),
    (BOARD_NOT_DETECTED, None, None,
     {"ats_detected": False, "ownership_confirmed": None, "board_accessed": None, "openings": None}),
])
def test_each_board_state_says_its_facts_separately(state, detected_by, listed, expected):
    facts = board_verification(state, detected_by, listed)
    assert facts["state"] == state and expected.items() <= facts.items()


def _verification(result):
    return result.ledger["stages"]["ats"]["verification"]


def test_a_read_board_with_openings_is_open_positions_found():
    co = company()
    web = Web(jsons={"https://api.gem.com/job_board/v0/acme/job_posts/": (200, GEM_POSTS)})
    result = run(discover_jobs(web, co, ("gem", "acme", "careers_page", "https://acme.com/careers")))
    facts = _verification(result)
    assert facts["state"] == BOARD_OPENINGS_FOUND and facts["openings"] == 1 and facts["ownership_confirmed"]


def test_a_linked_empty_board_is_no_open_positions_and_never_a_confirmed_signal():
    web = Web(jsons={"https://api.gem.com/job_board/v0/acme/job_posts/": (200, [])})
    result = run(discover_jobs(web, company(), ("gem", "acme", "careers_page", "https://acme.com/careers")))
    assert _verification(result)["state"] == BOARD_NO_OPENINGS
    assert result.hiring_signal != "confirmed" and not result.postings


def test_a_throttled_board_is_inaccessible_not_empty():
    web = Web(pages={"https://app.jazz.co/feeds/export/jobs/acme": (429, "")})
    result = run(discover_jobs(web, company(), ("jazzhr", "acme", "careers_page", "https://acme.com/careers")))
    facts = _verification(result)
    assert facts["state"] == BOARD_INACCESSIBLE and facts["board_accessed"] is False
    assert result.hiring_signal != "confirmed"


def test_a_board_that_answers_in_another_shape_is_an_extraction_failure():
    web = Web(pages={"https://app.trinethire.com/companies/42-acme/jobs": (200, "<html>Just a moment...</html>")})
    result = run(discover_jobs(web, company(), ("trinet", "42-acme", "careers_page", "https://acme.com/careers")))
    assert _verification(result)["state"] == BOARD_EXTRACTION_FAILED
    assert result.hiring_signal != "confirmed"


def test_no_detected_board_is_not_detected():
    result = run(discover_jobs(Web(), company(), None))
    assert _verification(result) == board_verification(BOARD_NOT_DETECTED)


@pytest.mark.parametrize("stage,state,openings", [
    ({"status": "done", "found": 5}, BOARD_OPENINGS_FOUND, 5),
    ({"status": "empty"}, BOARD_NO_OPENINGS, 0),
    ({"status": "unreachable"}, BOARD_INACCESSIBLE, None),
    ({"status": "failed"}, BOARD_EXTRACTION_FAILED, None),
])
def test_records_from_before_the_facts_were_kept_read_the_same(stage, state, openings):
    check = source_access.board_check({"stages": {"ats": stage}})
    assert check["state"] == state and check["openings"] == openings


def test_roles_research_reported_but_a_read_board_does_not_list_say_the_board_was_read():
    outcomes = {"_job_discovery": {"outcome": "no_jobs_found", "hiring_signal": "unconfirmed",
                                   "research_claims": 2, "unverified": 0, "causes": ["roles_unconfirmed"],
                                   "stages": {"ats": {"status": "empty", "provider": "greenhouse",
                                                      "verification": board_verification(BOARD_NO_OPENINGS,
                                                                                         "careers_page", 0)}}},
                "open_roles": {"value": ["Engineer", "Designer"], "status": "accepted_and_mapped"}}
    reason = source_access.explain(outcomes, "greenhouse", "unconfirmed")["jobs"]
    assert reason["code"] == source_access.LISTINGS_UNVERIFIED
    assert reason["detail"].endswith("The company's Greenhouse board was read and lists no openings.")


# --- re-checking the companies a new reader can now read ------------------------------------------

def test_the_adapter_available_scope_selects_only_companies_a_new_reader_can_read():
    def row(domain, hint):
        page = {"url": f"https://{domain}/careers", "status": 200, "vendor_hints": [hint]}
        return {"domain": domain, "ats_provider": None,
                "research_outcomes": {diagnostics.KEY: {"version": 1, "board_detected": False,
                                                        "attempts": [], "pages": [page]}}}
    rows = [row("gemco.com", {"vendor": "Gem", "host": "jobs.gem.com"}),
            # Dayforce still has no adapter, so this company is not selected for a re-detection.
            row("dayco.com", {"vendor": "Dayforce", "host": "jobs.dayforcehcm.com"})]
    assert redetect.ADAPTER_AVAILABLE in redetect.SCOPES
    kept = [r["domain"] for r in redetect.select(rows, scope=redetect.ADAPTER_AVAILABLE)]
    assert kept == ["gemco.com"]
