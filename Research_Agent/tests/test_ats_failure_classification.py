"""What job discovery found, and why it found nothing, said as what actually happened.

An empty board, a board that refused to be read, a page that is not a careers page, and a job-board
vendor Research cannot read are four different facts. None of them may become a count, an ATS Research
did not detect, or a claim that the company has no openings.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import ats, pipeline
from csg.ats import diagnostics
from csg.ats._common import Listing
from csg.config import load_config
from csg.job_outcomes import OUTCOME_LABELS
from csg.jobs_discovery import (
    OUTCOME_ATS, OUTCOME_INCOMPLETE, OUTCOME_NONE, discover_jobs,
)
from jobweb import WORKDAY_BOARD, WORKDAY_LIST, Conn, Web, company, with_open_roles, workday_response

pytestmark = pytest.mark.usefixtures("lineage_ok")

LEVER = "https://api.lever.co/v0/postings/acme?mode=json"
LINKED_LEVER = ("lever", "acme", "careers_page", "https://acme.com/careers")


def run(coro):
    return asyncio.run(coro)


def discover(web, co=None, found=None):
    return run(discover_jobs(web, co or company(), found))


# --- a board that refused is not a board with no openings ---------------------------------------

def test_a_board_that_lists_nothing_is_empty_and_a_linked_one_shows_the_company_has_none():
    result = discover(Web(jsons={LEVER: (200, [])}), found=LINKED_LEVER)
    assert result.ledger["stages"]["ats"]["status"] == "empty"
    assert (result.outcome, result.hiring_signal) == (OUTCOME_NONE, "none")


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_a_board_that_refused_or_was_down_is_unreadable_never_empty_and_never_none(status):
    result = discover(Web(jsons={LEVER: (status, None)}), found=LINKED_LEVER)
    stage = result.ledger["stages"]["ats"]
    assert stage["status"] == "unreachable" and stage["provider"] == "lever"
    assert (result.outcome, result.hiring_signal) == (OUTCOME_INCOMPLETE, "unknown")     # not a confirmed zero
    assert result.ledger["inaccessible"] >= 1 and "source_unreadable" in result.ledger["causes"]
    assert "could not be read" in result.notes and "lists no open postings" not in result.notes
    assert result.postings == []                                                         # no count was invented


def test_a_refusal_never_makes_up_openings_or_hides_that_a_board_exists():
    result = discover(Web(jsons={LEVER: (503, None)}), found=LINKED_LEVER)
    assert (result.ats_provider, result.ats_token) == ("lever", "acme")                  # the linked board is still known
    assert result.verified_by == {} and result.hiring_signal != "confirmed"


def test_a_board_read_in_full_after_the_company_links_it_is_verified_with_no_cause_to_report():
    web = Web(posts={WORKDAY_LIST: workday_response(["Software Engineer II", "Clinical Account Executive"])})
    co = with_open_roles(company("tempus.com", "Tempus AI"), ["Software Engineer II"], WORKDAY_BOARD)
    result = discover(web, co, ("workday", "tempus/wd5/Tempus_Careers", "careers_page", WORKDAY_BOARD))
    assert result.outcome == OUTCOME_ATS and result.ledger["causes"] == []


def test_an_empty_listing_stays_a_plain_list_and_a_refused_one_says_so():
    from jobweb import Web as _Web

    class Refusing:
        async def get_json(self, url): return 403, None
        async def get(self, url): return 403, ""
        async def post_json(self, url, body): return 403, None

    refused = run(ats.fetch_postings(Refusing(), "acme.com", "lever", "acme"))
    empty = run(ats.fetch_postings(_Web(jsons={LEVER: (200, [])}), "acme.com", "lever", "acme"))
    assert list(refused) == [] and isinstance(refused, Listing) and refused.unreadable is True
    assert list(empty) == [] and getattr(empty, "unreadable", False) is False


# --- pages that are not careers pages -----------------------------------------------------------

PAGE = "<html><body><h1>Welcome</h1><p>We build things.</p></body></html>"
CAREERS_PAGE = "<html><body><h1>Careers</h1><p>No openings right now.</p></body></html>"


def test_a_page_that_answers_every_address_is_not_a_careers_page():
    web = Web(pages={url: (200, PAGE) for url in (
        "https://acme.com", "https://acme.com/careers", "https://acme.com/careers/", "https://acme.com/jobs")})
    result = discover(web)
    stage = result.ledger["stages"]["careers_page"]
    assert stage["status"] == "no_careers_page"
    assert "no careers page found" in result.notes and "careers page reachable but no jobs found" not in result.notes
    assert "no_careers_page" in result.ledger["causes"] and "source_unreadable" not in result.ledger["causes"]
    assert result.ledger["inaccessible"] == 0                         # nothing was refused: there was nothing to read


def test_the_home_page_alone_is_not_a_careers_page():
    result = discover(Web(pages={"https://acme.com": (200, PAGE)}))
    assert result.ledger["stages"]["careers_page"]["status"] == "no_careers_page"


def test_a_careers_page_of_its_own_with_no_openings_is_an_empty_careers_page():
    web = Web(pages={"https://acme.com": (200, PAGE), "https://acme.com/careers": (200, CAREERS_PAGE)})
    result = discover(web)
    assert result.ledger["stages"]["careers_page"]["status"] == "empty"
    assert "careers page reachable but no jobs found" in result.notes
    assert "no_careers_page" not in result.ledger["causes"]


def test_a_careers_address_that_lands_on_the_home_page_is_not_a_careers_page():
    web = Web(pages={"https://acme.com": (200, PAGE), "https://acme.com/careers": (200, PAGE)},
              redirects={"https://acme.com/careers": "https://acme.com/"})
    assert discover(web).ledger["stages"]["careers_page"]["status"] == "no_careers_page"


def test_a_company_whose_pages_were_all_refused_is_unreachable_not_missing():
    result = discover(Web(default=(403, "")))
    assert result.ledger["stages"]["careers_page"]["status"] == "unreachable"
    assert "source_unreadable" in result.ledger["causes"]


# --- why nothing was confirmed ------------------------------------------------------------------

def test_the_causes_say_what_happened_and_change_no_outcome_or_count():
    co = with_open_roles(company(), ["Backend Engineer", "Account Executive"], "https://www.indeed.com/cmp/Acme/jobs")
    result = discover(Web(default=(403, "")), co)
    assert result.outcome == OUTCOME_INCOMPLETE and result.hiring_signal == "unknown"
    assert set(result.ledger["causes"]) >= {"source_unreadable", "roles_unconfirmed", "ats_not_detected",
                                            "web_search_not_run"}
    assert result.ledger["counted"] == 0 and result.ledger["unverified"] == 2          # unconfirmed roles stay uncounted


def test_a_company_with_nothing_wrong_but_nothing_found_says_only_that():
    result = discover(Web(pages={"https://acme.com": (200, PAGE), "https://acme.com/careers": (200, CAREERS_PAGE)}))
    assert result.ledger["causes"] == ["ats_not_detected", "web_search_not_run"]
    assert "source_unreadable" not in result.ledger["causes"]


def test_the_outcome_label_does_not_claim_a_source_was_unreadable_when_none_was():
    label = OUTCOME_LABELS["incomplete_sources_inaccessible"]
    assert "no open role was confirmed" in label and "may have been unreadable" in label
    assert not label.startswith("Incomplete: some sources could not be read")


# --- through the real pipeline: counters and records agree ---------------------------------------

def test_a_refused_linked_board_is_recorded_unknown_in_the_company_row_the_counters_and_the_outcome(monkeypatch):
    board_page = "https://acme.wd1.myworkdayjobs.com/Careers"
    listing = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"

    def board(body):                       # verify (limit 1) is answered; the read of the openings is refused
        return (200, {"jobPostings": [], "total": 0}) if body.get("limit") == 1 else (503, None)

    web = Web(pages={"https://acme.com/careers": (200, f'<a href="{board_page}">Jobs</a>')}, posts={listing: board})
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    conn = Conn()
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kw: web)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
    stats = run(pipeline.run(cfg, [company("acme.com", "Acme")], conn, "disc-refused-0001"))

    outcome = stats.company_outcomes[0]
    assert outcome["hiring_signal"] == "unknown" and outcome["job_discovery_outcome"] == OUTCOME_INCOMPLETE
    assert stats.job_discovery_outcomes == {OUTCOME_INCOMPLETE: 1} and stats.hiring_signal_unknown == 1
    assert stats.reqs_fetched == 0 and stats.reqs_verified == 0
    row = conn.select("companies", domain="eq.acme.com")[0]
    assert row["hiring_signal"] == "unknown" and row["ats_provider"] == "workday"       # the board is known, unread
    ledger = row["research_outcomes"]["_job_discovery"]
    assert ledger["stages"]["ats"]["status"] == "unreachable" and "source_unreadable" in ledger["causes"]
    record = row["research_outcomes"]["_ats_detection"]
    assert any(a["step"] == "fetch" and a["result"] == "unreachable" for a in record["attempts"])


# --- an ATS Research cannot read is told apart from no ATS ---------------------------------------

class Pages:
    """A fetcher answering from a table; everything else is a 404."""

    def __init__(self, pages): self.pages = pages
    async def get(self, url): return self.pages.get(url, (404, ""))
    async def get_json(self, url): return 404, None
    async def post_json(self, url, body): return 404, None


ICIMS = '<a href="https://careers-acme.icims.com/jobs/search">Open roles</a>'


def _detect(pages):
    async def go():
        with diagnostics.recording() as log:
            return await ats.detect(Pages(pages), "acme.com", name="Acme Software"), log
    return run(go())


def test_a_job_board_vendor_the_page_links_is_named_as_that_and_never_becomes_an_ats():
    result, log = _detect({"https://acme.com/careers": (200, f"<html>{ICIMS}</html>")})
    assert result is None                                              # not detected: nothing can read it
    record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    assert record["ats_vendor_hint"]["vendor"] == "iCIMS" and record["ats_vendor_hint"]["host"] == "careers-acme.icims.com"
    assert "ats_candidate" not in record


def test_no_vendor_is_named_when_the_page_links_none_and_an_unsupported_one_is_never_read_as_supported():
    result, log = _detect({"https://acme.com/careers": (200, "<html>Join us</html>")})
    assert "ats_vendor_hint" not in diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    assert ats.board_links("https://careers-acme.icims.com/jobs/search") == []      # still no adapter


def test_a_recorded_ats_carries_no_vendor_hint():
    _, log = _detect({"https://acme.com/careers": (200, f"<html>{ICIMS}</html>")})
    assert "ats_vendor_hint" not in diagnostics.summarize(log, ats_result=None, recorded_provider="greenhouse", ledger={})


@pytest.mark.parametrize("html,vendor", [
    # A JazzHR board (``acme.applytojob.com``) is read now; JazzHR's own hosts carry no board and stay a hint.
    ('<script src="https://static.applytojob.com/widget.js"></script>', "JazzHR"),
    # Paylocity has an adapter now (its board link is read, not flagged); see
    # test_ats_discovery_and_verification.test_vendor_hints_skip_only_boards_research_reads.
    ('<a href="https://jobs.jobvite.com/acme/jobs">Jobs</a>', "Jobvite"),
    ('<script src="https://acme.teamtailor.com/embed.js"></script>', "Teamtailor"),
    # codoxo.com's careers page loads this script; it was "ATS unknown" with nothing said about why.
    ('<script src="https://app.trinethire.com/embed/careers.js"></script>', "TriNet Hire"),
])
def test_each_vendor_is_recognised_only_by_an_address_the_page_carries(html, vendor):
    assert [h["vendor"] for h in diagnostics.vendor_hints(html)] == [vendor]


def test_a_vendor_named_only_in_prose_is_not_a_hint():
    assert diagnostics.vendor_hints("<p>We use iCIMS and Jobvite to hire. See icims.com</p>") == []


def test_a_page_served_at_several_addresses_is_scanned_once_and_the_repeats_are_recorded_as_such():
    result, log = _detect({url: (200, "<html>Welcome to Acme</html>") for url in (
        "https://acme.com", "https://acme.com/careers", "https://acme.com/careers/", "https://acme.com/jobs")})
    assert result is None
    repeats = [p for p in log.pages if p.get("same_as")]
    assert repeats and all(p["same_as"] == "https://acme.com" for p in repeats)
    assert next(p for p in log.pages if p["url"] == "https://acme.com").get("same_as") is None


def test_a_page_served_at_several_addresses_has_its_board_links_checked_once():
    class Counting(Pages):
        def __init__(self, pages):
            super().__init__(pages)
            self.asked: list[str] = []

        async def get_json(self, url):
            self.asked.append(url)
            return 404, None

    link = '<html><a href="https://jobs.lever.co/acme">Jobs</a></html>'
    fetcher = Counting({url: (200, link) for url in (
        "https://acme.com", "https://acme.com/careers", "https://acme.com/careers/", "https://acme.com/jobs")})
    assert run(ats.detect(fetcher, "acme.com", name="Acme Software")) is None
    assert fetcher.asked.count("https://api.lever.co/v0/postings/acme?mode=json") <= 2   # once for the page, once for guessing


def test_a_lookalike_of_the_trinet_hire_address_is_not_a_hint():
    assert diagnostics.vendor_hints('<script src="https://app.trinethire.com.evil.io/x.js"></script>') == []
    assert diagnostics.vendor_hints("<p>We hire through TriNet Hire (trinethire.com)</p>") == []
