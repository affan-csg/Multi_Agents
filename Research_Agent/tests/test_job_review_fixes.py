"""Regression tests for the final review of multi-source job discovery (2026-12-12).

Each test pins one defect the review reproduced:

H1  the stored view collapsed openings the pipeline counted (a rescore scored different jobs)
H2  ``hiring_signal="none"`` was given on evidence that shows nothing
H3  links and titles that are not jobs were counted as verified openings
H4  a resumed job repeated the paid search (the ledger was overwritten before it was read)
H5  one opening counted twice, or two openings counted as one, across sources and claims
H6  a hosted board's whole host (or the vendor's own site) was taken as the company's
M7  the search timeout, the switch's default, the per-run cap, a malformed reply

No test reaches Gemini: the search is a stand-in handed to job discovery.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from csg import ats, db, job_search, jobs_discovery, pipeline, research_jobs, scoring
from csg.config import load_config
from csg.job_links import Anchor, board_scope, is_external_board_host, looks_like_job_title, section_entries
from csg.jobs_discovery import LEDGER_KEY, discover_jobs, is_scoring_eligible
from csg.models import JobPosting
from csg.posting_validation import identity_key
from jobweb import (
    UKG_LINK, UKG_SEARCH, WORKDAY_BOARD, WORKDAY_LIST, Conn, Web, company, job_page, ukg_response, with_open_roles,
)

RUN = "review-0001"


def run(coro):
    return asyncio.run(coro)


def counted(result):
    return sorted(p.title for p in result.postings if is_scoring_eligible(p))


class Search:
    """A grounded searcher stand-in that records how often it is asked."""

    def __init__(self, result):
        self.result, self.calls = result, 0

    async def __call__(self, co, **kwargs):
        self.calls += 1
        return self.result


def found(*leads, boards=(), grounded_boards=None, status=job_search.STATUS_DONE):
    return job_search.SearchResult(status, leads=list(leads), boards=list(boards), calls=1,
                                   grounded_boards=list(boards if grounded_boards is None else grounded_boards))


def _pipeline(monkeypatch, web, companies, searcher=None, conn=None, run_id=RUN):
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    conn = conn or Conn()
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kwargs: web)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
    stats = run(pipeline.run(cfg, companies, conn, run_id, job_searcher=searcher))
    return stats, conn, cfg


# --------------------------------------------------------------------------
# H1: the pipeline and a rescore count the same openings
# --------------------------------------------------------------------------

def _shapes():
    """Web + company pairs whose openings share an address, or differ only by a query or a fragment."""
    ukg = Web(pages={"https://netspi.com/careers": (200, f'<a href="{UKG_LINK}">Open roles</a>')},
              posts={UKG_SEARCH: ukg_response(["Backend Engineer", "Data Engineer", "Security Analyst"])})
    shared = Web(pages={"https://acme.com/team/join": (200, "<html><h2>Current openings</h2><ul><li>Staff Data Engineer"
                                                          "</li><li>Support Specialist</li></ul></html>")})
    fragments = Web(pages={"https://acme.com/careers": (200, (
        '<html><h2>Open Positions</h2><a href="/job-descriptions/#spm">Senior Product Manager</a>'
        '<a href="/job-descriptions/#sda">Staff Data Analyst</a></html>')),
        "https://acme.com/job-descriptions/": (200, "<html><h1>Job descriptions</h1></html>")})
    ids = Web(pages={"https://acme.com/careers": (200, (
        '<html><a href="/careers?gh_jid=11">Backend Engineer</a><a href="/careers?gh_jid=12">Data Engineer</a></html>')),
        "https://acme.com/careers?gh_jid=11": job_page("Backend Engineer"),
        "https://acme.com/careers?gh_jid=12": job_page("Data Engineer")})
    return [
        pytest.param(ukg, company("netspi.com", "NetSPI"), 3, id="ukg-openings-differ-only-by-query"),
        pytest.param(shared, with_open_roles(company(), ["Staff Data Engineer", "Support Specialist"],
                                             "https://acme.com/team/join"), 2, id="research-roles-share-one-page"),
        pytest.param(fragments, company(), 2, id="jobs-reached-by-fragment"),
        pytest.param(ids, company(), 2, id="jobs-told-apart-by-job-id-query"),
    ]


@pytest.mark.parametrize("web,co,expected", _shapes())
def test_the_stored_view_scores_the_same_openings_the_pipeline_scored(monkeypatch, web, co, expected):
    stats, conn, cfg = _pipeline(monkeypatch, web, [co])
    stored = db.get_validated_postings(conn, co.domain, run_id=RUN)
    scored = conn.select("scores", domain=f"eq.{co.domain}", run_id=f"eq.{RUN}")[0]

    assert len(stored) == expected and scored["metrics"]["req_count"] == expected
    # A rescore reads the stored view: it must reach the score the run saved.
    rescored = scoring.evaluate(cfg, db.get_company(conn, co.domain), stored, db.utcnow())
    assert rescored.metrics["req_count"] == scored["metrics"]["req_count"]
    assert rescored.dimensions["Hiring Need"] == pytest.approx(scored["dimensions"]["Hiring Need"], abs=0.05)


def _posting(source, external_id, url=None, provider=None, title="Role"):
    return JobPosting(domain="acme.com", ats_provider=provider, source=source, external_id=external_id,
                      title=title, url=url, description="")


def test_what_makes_two_postings_one_opening():
    ukg = [_posting("ats", f"id{n}", f"https://x.ukg.net/B/OpportunityDetail?opportunityId={n}", "ukg") for n in (1, 2)]
    assert len({identity_key(p) for p in ukg}) == 2
    entries = [_posting("careers_page", f"entry:{n}", "https://acme.com/join") for n in (1, 2)]
    assert len({identity_key(p) for p in entries}) == 2
    claims = [_posting("web_search", f"research:{n}", "https://acme.com/join") for n in (1, 2)]
    assert len({identity_key(p) for p in claims}) == 2
    # The same job reached by two spellings of one address is still one.
    same = [_posting("careers_page", "link:a", "https://acme.com/careers/x/"),
            _posting("careers_page", "link:a", "HTTPS://ACME.com/careers/x")]
    assert len({identity_key(p) for p in same}) == 1
    # A fragment or a job-id query names a different job.
    other = [_posting("careers_page", "link:a", "https://acme.com/jd/#a"), _posting("careers_page", "link:b", "https://acme.com/jd/#b"),
             _posting("careers_page", "link:c", "https://acme.com/c?gh_jid=1"), _posting("careers_page", "link:d", "https://acme.com/c?gh_jid=2")]
    assert len({identity_key(p) for p in other}) == 4


# --------------------------------------------------------------------------
# H2: "none" only when a source of the company's own shows nothing is left to check
# --------------------------------------------------------------------------

EMPTY_WORKDAY = {WORKDAY_LIST: (200, {"total": 0, "jobPostings": []})}
EMPTY_BAMBOO = {"https://acme.bamboohr.com/careers/list": (200, {"meta": {"totalCount": 0}, "result": []})}
BAMBOO = ("bamboohr", "acme", "careers_page", None)
CITED_WORKDAY = ("workday", "tempus/wd5/Tempus_Careers", ats.CITED_BY, WORKDAY_BOARD)
GUESSED_BAMBOO = ("bamboohr", "acme", "token_probe", None)
CAREERS = "https://acme.com/careers"


def _signal(web, co, ats_result, searcher=None):
    result = run(discover_jobs(web, co, ats_result, searcher=searcher))
    return result.hiring_signal, result.outcome, result


@pytest.mark.parametrize("name,web,co,ats_result,signal,outcome", [
    ("linked empty board, empty careers page",
     Web(pages={CAREERS: (200, "<html><p>Welcome</p></html>")}, jsons=EMPTY_BAMBOO), company(), BAMBOO,
     "none", "no_open_jobs_found"),
    ("careers page says nothing is open",
     Web(pages={CAREERS: (200, "<html><h2>Open Positions</h2><p>There are no open positions right now.</p></html>")}),
     company(), None, "none", "no_open_jobs_found"),
    ("empty board only CITED by a source",
     Web(default=(429, ""), posts=EMPTY_WORKDAY), company("tempus.com", "Tempus AI"), CITED_WORKDAY,
     "unknown", "incomplete_sources_inaccessible"),
    ("empty board only GUESSED from the name",
     Web(pages={CAREERS: (200, "<html></html>")}, jsons=EMPTY_BAMBOO), company(), GUESSED_BAMBOO,
     "unknown", "incomplete_sources_inaccessible"),
    ("linked empty board but a job link its own page did not confirm",
     Web(pages={CAREERS: (200, '<html><a href="/careers/backend-engineer">Backend Engineer</a></html>'),
                "https://acme.com/careers/backend-engineer": (200, "<h1>Careers at Acme</h1><p>generic</p>")},
         jsons=EMPTY_BAMBOO), company(), BAMBOO, "unknown", "incomplete_sources_inaccessible"),
    ("linked empty board but research reported roles",
     Web(pages={CAREERS: (200, "<html></html>")}, jsons=EMPTY_BAMBOO),
     with_open_roles(company(), ["Backend Engineer"]), BAMBOO, "unknown", "incomplete_sources_inaccessible"),
])
def test_none_means_a_source_of_the_companys_own_was_read_and_nothing_is_left_to_check(
        name, web, co, ats_result, signal, outcome):
    got_signal, got_outcome, result = _signal(web, co, ats_result)
    assert (got_signal, got_outcome) == (signal, outcome), (name, result.notes)
    assert counted(result) == []


def test_a_cited_empty_board_is_noted_as_cited_and_still_asks_the_search():
    searcher = Search(found())
    signal, outcome, result = _signal(Web(default=(429, ""), posts=EMPTY_WORKDAY), company("tempus.com", "Tempus AI"),
                                      CITED_WORKDAY, searcher)
    assert searcher.calls == 1 and signal == "unknown"
    assert "cited workday board" in result.notes and "linked workday board" not in result.notes


def test_a_confirmed_opening_beats_an_empty_cited_board():
    web = Web(posts=EMPTY_WORKDAY, pages={CAREERS: (200, '<html><a href="/careers/backend-engineer">Backend Engineer</a></html>'),
                                          "https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    signal, outcome, result = _signal(web, company(), ("workday", "tempus/wd5/Tempus_Careers", ats.CITED_BY, WORKDAY_BOARD))
    assert (signal, outcome) == ("confirmed", "verified_careers_page") and counted(result) == ["Backend Engineer"]


def test_a_company_whose_only_evidence_is_a_cited_empty_board_is_saved_and_scored_as_unknown(monkeypatch):
    # Missing data, not zero openings: Hiring Need is not scored as a real zero.
    tempus = company("tempus.com", "Tempus AI")
    tempus.research_evidence = [{"field": "hiring_trends", "source_url": WORKDAY_BOARD}]
    stats, conn, _ = _pipeline(monkeypatch, Web(default=(429, ""), posts=EMPTY_WORKDAY), [tempus])
    saved = db.get_company(conn, "tempus.com")
    assert saved.hiring_signal == "unknown" and "cited workday board" in saved.job_discovery_notes
    assert stats.hiring_signal_unknown == 1 and stats.job_discovery_outcomes == {"incomplete_sources_inaccessible": 1}
    assert next(o for o in stats.company_outcomes if o["domain"] == "tempus.com")["job_data_reason"] == "no_confirmed_job_signal"


# --------------------------------------------------------------------------
# H3: what is not a job is not counted
# --------------------------------------------------------------------------

@pytest.mark.parametrize("heading,text,href", [
    ("Join our team", "Become a Partner", "/partners"),
    ("Join our team", "Staff Directory", "/about/staff"),
    ("Open Roles", "Partner With Us", "/partner-program"),
    ("Current Openings", "Chief Executive Officer", "/about/leadership/ceo"),
    ("Open Positions", "Meet the Engineering Team", "/about/team"),
    ("Careers", "Program Partners", "/programs"),
])
def test_a_page_under_a_positions_heading_that_is_no_job_is_not_a_verified_opening(heading, text, href):
    page = f'<html><h2>{heading}</h2><a href="{href}">{text}</a></html>'
    web = Web(pages={CAREERS: (200, page), f"https://acme.com{href}": (200, "<h1>About us</h1><p>text</p>")})
    result = run(discover_jobs(web, company(), None))
    assert counted(result) == [] and result.hiring_signal != "confirmed"


def test_a_link_that_reads_like_a_job_but_leads_to_an_ordinary_page_is_not_a_verified_opening():
    # The title passes as a job's and the heading is a positions heading; the page is a blog post.
    page = '<html><h2>Open Positions</h2><a href="/blog/spotlight">Engineering Manager Spotlight</a></html>'
    web = Web(pages={CAREERS: (200, page), "https://acme.com/blog/spotlight": (200, "<h1>Spotlight</h1><p>A profile.</p>")})
    result = run(discover_jobs(web, company(), None))
    assert counted(result) == [] and result.hiring_signal != "confirmed"
    assert [p.title for p in result.postings if not is_scoring_eligible(p)] == ["Engineering Manager Spotlight"]


def test_a_job_under_a_positions_heading_is_counted_when_its_page_offers_a_way_to_apply():
    page = '<html><h2>Open Positions</h2><a href="/apply/spm-1">Senior Product Manager</a></html>'
    web = Web(pages={CAREERS: (200, page),
                     "https://acme.com/apply/spm-1": (200, "<h1>Join Acme</h1><a href='/form'>Apply now</a>")})
    assert counted(run(discover_jobs(web, company(), None))) == ["Senior Product Manager"]


def test_a_job_link_whose_own_page_is_gone_is_not_counted_even_under_the_heading():
    page = '<html><h2>Open Positions</h2><a href="/careers/backend-engineer">Backend Engineer</a></html>'
    assert counted(run(discover_jobs(Web(pages={CAREERS: (200, page)}), company(), None))) == []


@pytest.mark.parametrize("text", ["Become a Partner", "Staff Directory", "Partner With Us", "Chief Executive Officer",
                                  "Our Partners", "About Us"])
def test_text_that_names_a_page_or_a_programme_does_not_read_as_a_job(text):
    assert looks_like_job_title(text) is False


@pytest.mark.parametrize("text", ["Program Manager", "Partner Success Manager", "Staff Accountant", "Senior Product Manager",
                                  "Data Engineer II", "Account Executive"])
def test_real_titles_still_read_as_jobs(text):
    assert looks_like_job_title(text) is True


def test_a_generic_join_our_team_heading_does_not_start_a_positions_section():
    entries, _ = section_entries("https://acme.com/about", "<html><h2>Join our team</h2><ul><li>Software Engineer</li></ul></html>")
    assert entries == []


# --------------------------------------------------------------------------
# H4: an interrupted or resumed job does not repeat the paid search
# --------------------------------------------------------------------------

def _paid_answer():
    calls = []

    async def searcher(co, **kwargs):
        calls.append(co.domain)
        return job_search.SearchResult(job_search.STATUS_DONE, calls=1, leads=[
            job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer", grounded=True)])

    searcher.calls = calls
    return searcher


def _acme_with_research():
    co = company()
    co.research_outcomes = {"industry": {"status": "accepted_and_mapped", "value": "software"}}
    return co


WEB = lambda: Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})  # noqa: E731


def test_a_resumed_job_whose_company_has_research_outcomes_does_not_search_again(monkeypatch):
    searcher = _paid_answer()
    _, conn, _ = _pipeline(monkeypatch, WEB(), [_acme_with_research()], searcher)
    assert searcher.calls == ["acme.com"] and LEDGER_KEY in db.get_company(conn, "acme.com").research_outcomes
    # The resumed job's company comes from the enrichment checkpoint: research outcomes, no ledger.
    _pipeline(monkeypatch, WEB(), [_acme_with_research()], searcher, conn=conn, run_id="review-0002")
    assert searcher.calls == ["acme.com"]
    assert LEDGER_KEY in db.get_company(conn, "acme.com").research_outcomes


def test_a_job_that_dies_after_the_paid_answer_is_saved_resumes_without_paying_again(monkeypatch):
    searcher = _paid_answer()
    conn = Conn()
    real = db.upsert_postings

    def crash(*_a, **_k):
        raise RuntimeError("worker stopped")

    monkeypatch.setattr(db, "upsert_postings", crash)
    stats, _, _ = _pipeline(monkeypatch, WEB(), [_acme_with_research()], searcher, conn=conn)
    assert stats.failed == 1 and searcher.calls == ["acme.com"]
    assert LEDGER_KEY in (db.get_company(conn, "acme.com").research_outcomes or {})

    monkeypatch.setattr(db, "upsert_postings", real)
    stats, _, _ = _pipeline(monkeypatch, WEB(), [_acme_with_research()], searcher, conn=conn, run_id="review-0002")
    assert searcher.calls == ["acme.com"] and stats.scored == 1


def test_a_later_run_that_never_reaches_the_search_keeps_the_answer_already_paid_for():
    co = company()
    co.research_outcomes = {LEDGER_KEY: {"stages": {"grounded": {
        "status": "done", "at": jobs_discovery.datetime.now(jobs_discovery.timezone.utc).isoformat(), "leads": []}}}}
    web = Web(pages={CAREERS: (200, '<html><a href="/careers/backend-engineer">Backend Engineer</a></html>'),
                     "https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, co, None))
    assert counted(result) == ["Backend Engineer"]
    assert result.ledger["stages"]["grounded"]["status"] == "done"
    assert co.research_outcomes[LEDGER_KEY]["stages"]["grounded"]["status"] == "done"


# --------------------------------------------------------------------------
# H5: one opening is one, two openings are two
# --------------------------------------------------------------------------

@pytest.mark.parametrize("a,b,same", [
    ("Sales Manager - NY", "Sales Manager - LA", False),
    ("Sales Manager (Chicago)", "Sales Manager (Austin)", False),
    ("Backend Engineer", "Backend Engineer - Remote", True),
    ("Backend Engineer - Remote", "Backend Engineer", True),
    ("Engineer (Remote)", "Engineer - Remote", True),
    ("Software Engineer II", "Software Engineer III", False),
    ("Data  Engineer", "data engineer", True),
])
def test_titles_differing_by_a_location_are_two_jobs_unless_only_one_names_it(a, b, same):
    assert research_jobs.same_title(a, b) is same


def test_two_research_claims_are_not_both_confirmed_by_one_listing():
    page = "<html><h2>Current openings</h2><ul><li>Sales Manager - NY</li></ul></html>"
    co = with_open_roles(company(), ["Sales Manager - NY", "Sales Manager - LA"], "https://acme.com/team/join")
    result = run(discover_jobs(Web(pages={"https://acme.com/team/join": (200, page)}), co, None))
    assert counted(result) == ["Sales Manager - NY"]
    assert [p.title for p in result.postings if not is_scoring_eligible(p)] == ["Sales Manager - LA"]


def test_one_title_shown_on_two_pages_confirms_one_claim():
    page = "<html><h2>Open Positions</h2><ul><li>Backend Engineer</li></ul></html>"
    co = with_open_roles(company(), ["Backend Engineer", "Backend Engineer - Remote"], "https://acme.com/careers")
    result = run(discover_jobs(Web(pages={CAREERS: (200, page), "https://acme.com/careers/": (200, page)}), co, None))
    assert len(counted(result)) == 1


def test_an_opening_the_board_and_the_careers_page_title_differently_is_counted_once():
    gh = {"jobs": [{"id": 1, "title": "Backend Engineer", "absolute_url": "https://acme.com/careers/1"}]}
    careers = '<html><h2>Open Positions</h2><ul><li>Backend Engineer - Remote</li><li>Platform Engineer</li></ul></html>'
    web = Web(jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, gh)},
              pages={CAREERS: (200, careers)})
    co = with_open_roles(company(), ["Backend Engineer", "Platform Engineer"], CAREERS)
    result = run(discover_jobs(web, co, ("greenhouse", "acme", "careers_page", None)))
    assert counted(result) == ["Backend Engineer", "Platform Engineer"]


def test_two_real_openings_with_one_title_in_different_places_stay_two():
    gh = {"jobs": [{"id": 1, "title": "Account Executive - NY", "absolute_url": "https://acme.com/careers/1"},
                   {"id": 2, "title": "Account Executive - LA", "absolute_url": "https://acme.com/careers/2"}]}
    web = Web(jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, gh)})
    result = run(discover_jobs(web, company(), ("greenhouse", "acme", "careers_page", None)))
    assert len(counted(result)) == 2


# --------------------------------------------------------------------------
# H6: a board's tenant is the company's, not the host and not the vendor
# --------------------------------------------------------------------------

@pytest.mark.parametrize("url,scope", [
    ("https://jobs.lever.co/acme", "jobs.lever.co/acme"),
    ("https://jobs.lever.co/acme/123e4567-e89b-12d3-a456-426614174000", "jobs.lever.co/acme"),
    ("https://boards.greenhouse.io/globex/jobs/456", "boards.greenhouse.io/globex"),
    ("https://job-boards.greenhouse.io/embed/job_board?for=Acme", "job-boards.greenhouse.io?acme"),
    ("https://acme.bamboohr.com/careers", "acme.bamboohr.com"),
    ("https://tempus.wd5.myworkdayjobs.com/Tempus_Careers", "tempus.wd5.myworkdayjobs.com"),
    ("https://netspi.rec.pro.ukg.net/NET1500NSPI/JobBoard/x", "netspi.rec.pro.ukg.net"),
    ("https://www.governmentjobs.com/careers/acme", "www.governmentjobs.com/acme"),
    ("https://recruiting.ultipro.com/NET1002/JobBoard/abc", "recruiting.ultipro.com/net1002"),
])
def test_a_hosted_board_is_scoped_to_its_own_tenant(url, scope):
    assert board_scope(url) == scope and is_external_board_host(url)


@pytest.mark.parametrize("url", [
    "https://www.lever.co/", "https://lever.co", "https://www.lever.co/pricing", "https://www.greenhouse.io/customers/acme",
    "https://jobs.lever.co/", "https://www.workable.com/careers", "https://acme.com/careers", "https://example.org/x",
])
def test_a_vendors_own_site_or_an_unrelated_address_names_no_company(url):
    assert board_scope(url) is None and not is_external_board_host(url)


def test_a_powered_by_link_to_the_vendors_homepage_is_not_read_as_the_companys_board():
    careers = '<html><footer><a href="https://www.lever.co/">Powered by Lever</a></footer><h2>Open Positions</h2></html>'
    vendor = ('<html><script type="application/ld+json">{"@type":"JobPosting","title":"Sales Engineer",'
              '"identifier":"V-1","url":"https://www.lever.co/careers/sales-engineer"}</script></html>')
    web = Web(pages={CAREERS: (200, careers), "https://www.lever.co/": (200, vendor)})
    result = run(discover_jobs(web, company(), None))
    assert counted(result) == [] and "https://www.lever.co/" not in web.requested


def test_another_companys_job_on_a_shared_board_host_is_not_the_companys():
    careers = '<html><a href="https://boards.greenhouse.io/acme">Open jobs</a></html>'
    board = '<html><a href="/globex/jobs/456">Account Manager</a><a href="/acme/jobs/123">Data Engineer</a></html>'
    web = Web(pages={CAREERS: (200, careers), "https://boards.greenhouse.io/acme": (200, board),
                     "https://boards.greenhouse.io/globex/jobs/456": job_page("Account Manager"),
                     "https://boards.greenhouse.io/acme/jobs/123": job_page("Data Engineer")})
    result = run(discover_jobs(web, company(), None))
    assert counted(result) == ["Data Engineer"]
    assert "https://boards.greenhouse.io/globex/jobs/456" not in web.requested


def test_a_board_whose_tenant_is_in_its_host_still_counts_when_the_company_links_it():
    careers = '<html><a href="https://acme.bamboohr.com/careers">Open jobs</a></html>'
    board = '<html><a href="/careers/12">Data Engineer</a></html>'
    web = Web(pages={CAREERS: (200, careers), "https://acme.bamboohr.com/careers": (200, board),
                     "https://acme.bamboohr.com/careers/12": job_page("Data Engineer")})
    assert counted(run(discover_jobs(web, company(), None))) == ["Data Engineer"]


def test_a_cited_self_service_board_needs_proof_it_is_the_companys_but_a_named_tenant_does_not():
    gh = {"jobs": [{"id": 1, "title": "Backend Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"}]}
    web = Web(jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, gh)})
    result = run(discover_jobs(web, company(), ("greenhouse", "acme", ats.CITED_BY, "https://boards.greenhouse.io/acme")))
    assert counted(result) == [] and "none were counted" in result.notes

    workday = Web(posts={"https://tempus.wd5.myworkdayjobs.com/wday/cxs/tempus/Tempus_Careers/jobs": (200, {
        "total": 1, "jobPostings": [{"title": "Data Engineer", "externalPath": "/job/Chicago/Data-Engineer_R-1",
                                     "locationsText": "Chicago, IL"}]})})
    named = run(discover_jobs(workday, company("tempus.com", "Tempus AI"), CITED_WORKDAY))
    assert counted(named) == ["Data Engineer"]


# --------------------------------------------------------------------------
# grounded search: leads must come from the search's own sources
# --------------------------------------------------------------------------

def test_an_ungrounded_lead_on_the_companys_own_site_is_not_counted_though_its_page_shows_the_job():
    lead = job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer", grounded=False)
    web = Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company(), None, searcher=Search(found(lead))))
    assert counted(result) == [] and "not among the search sources" in result.notes


def test_a_grounded_lead_on_the_companys_own_site_is_counted_once_its_page_confirms_it():
    lead = job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer", grounded=True)
    web = Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company(), None, searcher=Search(found(lead))))
    assert counted(result) == ["Backend Engineer"] and result.outcome == "verified_grounded_search"


def test_a_third_party_board_the_search_named_but_never_returned_is_not_read():
    gh = {"jobs": [{"id": 1, "title": "Backend Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"}]}
    web = Web(jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, gh),
                     "https://boards-api.greenhouse.io/v1/boards/acme": (200, {"name": "Acme"})})
    searcher = Search(found(boards=["https://boards.greenhouse.io/acme"], grounded_boards=[]))
    result = run(discover_jobs(web, company(), None, searcher=searcher))
    assert counted(result) == [] and not any("boards-api" in u for u in web.requested)


def test_the_companys_own_careers_page_a_search_named_is_inspected_directly_even_if_not_grounded():
    board = "https://acme.com/open-roles"
    page = '<html><a href="/careers/backend-engineer">Backend Engineer</a></html>'
    web = Web(pages={board: (200, page), "https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company(), None, searcher=Search(found(boards=[board], grounded_boards=[]))))
    assert counted(result) == ["Backend Engineer"]
    assert result.outcome == "verified_careers_page"          # found by our own reading, not credited to the search
    assert result.postings[0].raw["_csg_validation"]["search_grounded"] is False


# --------------------------------------------------------------------------
# M7 and the search's own defaults
# --------------------------------------------------------------------------

def test_the_search_is_off_unless_switched_on_and_capped_at_ten_calls(monkeypatch):
    monkeypatch.delenv("RESEARCH_JOB_SEARCH", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "the-one-key")
    assert job_search.enabled() is False and job_search.make_searcher("r") is None
    for value in ("false", "0", "off", "", "nonsense"):
        monkeypatch.setenv("RESEARCH_JOB_SEARCH", value)
        assert job_search.enabled() is False
    for value in ("true", "1", "yes", "ON"):
        monkeypatch.setenv("RESEARCH_JOB_SEARCH", value)
        assert job_search.enabled() is True

    monkeypatch.delenv("RESEARCH_JOB_SEARCH_MAX_CALLS", raising=False)
    asked = []

    async def fake_search(co, **kwargs):
        asked.append(co.domain)
        return job_search.SearchResult(job_search.STATUS_EMPTY, calls=1)

    monkeypatch.setattr(job_search, "search", fake_search)
    searcher = job_search.make_searcher("r")

    async def hundred():
        return await asyncio.gather(*(searcher(company(f"c{n}.com")) for n in range(100)))

    results = run(hundred())
    assert job_search.DEFAULT_MAX_CALLS == 10 and len(asked) == 10
    assert sum(r.status == job_search.STATUS_BLOCKED for r in results) == 90
    monkeypatch.setenv("RESEARCH_JOB_SEARCH_MAX_CALLS", "3")
    asked.clear()
    searcher = job_search.make_searcher("r")

    async def eight():
        return await asyncio.gather(*(searcher(company(f"d{n}.com")) for n in range(8)))

    run(eight())
    assert len(asked) == 3


def test_the_search_may_take_as_long_as_the_research_stages():
    assert job_search.TIMEOUT_SECONDS == 300.0


def _reply(payload):
    return SimpleNamespace(text=json.dumps(payload), candidates=[], usage_metadata=None)


@pytest.mark.parametrize("payload", [
    {"openings": {"title": "x"}}, {"openings": "text"}, {"openings": [None, 3, "x", ["y"]]},
    {"job_board_urls": "https://a.example/jobs"}, {"job_board_urls": {"a": 1}, "careers_page_url": 5},
    {"openings": [{"title": "T", "url": 5}, {"title": 7, "url": "https://a.example/j"},
                  {"title": "T", "url": "https://a.example/j", "location": 3, "employer": ["x"]}]},
])
def test_a_reply_shaped_wrongly_never_raises(monkeypatch, payload):
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "true")

    async def generate(co, prompt, run_id):
        return _reply(payload)

    result = run(job_search.search(company(), generate=generate))
    assert result.status in (job_search.STATUS_EMPTY, job_search.STATUS_DONE)       # read, not failed
    assert all(isinstance(lead.title, str) and isinstance(lead.url, str) for lead in result.leads)
    assert all(lead.location is None or isinstance(lead.location, str) for lead in result.leads)
    # And the parser alone, which a caller may use without the wrapper that catches errors.
    leads, boards = job_search.parse_reply(payload, set(), company())
    assert all(isinstance(lead, job_search.Lead) for lead in leads) and all(isinstance(b, str) for b in boards)


def test_boards_a_reply_names_are_split_into_those_the_search_returned_and_the_rest(monkeypatch):
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "true")
    chunks = [SimpleNamespace(web=SimpleNamespace(uri="https://jobs.lever.co/acme", title="x"))]
    reply = SimpleNamespace(
        text=json.dumps({"openings": [], "job_board_urls": ["https://jobs.lever.co/acme", "https://boards.greenhouse.io/acme"]}),
        candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(grounding_chunks=chunks, grounding_supports=[]))],
        usage_metadata=None)

    async def generate(co, prompt, run_id):
        return reply

    result = run(job_search.search(company(), generate=generate))
    assert result.boards == ["https://jobs.lever.co/acme", "https://boards.greenhouse.io/acme"]
    assert result.grounded_boards == ["https://jobs.lever.co/acme"]


@pytest.mark.parametrize("text", ['["a", "list"]', '"just text"', "no json here"])
def test_a_reply_that_is_not_a_json_object_is_a_failed_search_never_an_exception(monkeypatch, text):
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "true")

    async def generate(co, prompt, run_id):
        return SimpleNamespace(text=text, candidates=[], usage_metadata=None)

    assert run(job_search.search(company(), generate=generate)).status == job_search.STATUS_ERROR
