"""Job discovery is multi-source: an ATS board is one source, never a prerequisite.

Each regression pattern from the "8 concurrency test" run is covered as a general rule
(research found openings but detection failed; a careers link without a job id; a
board the detector did not know) together with the failure modes around it: a site
that refuses us, an empty board, a search that returns other companies' or closed jobs,
the same opening on several sources, and an interrupted job.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from csg import job_search, jobs_discovery, research_jobs
from csg.jobs_discovery import (
    OUTCOME_ATS, OUTCOME_CAREERS, OUTCOME_FAILED, OUTCOME_GROUNDED, OUTCOME_INCOMPLETE, OUTCOME_NONE,
    discover_jobs, is_scoring_eligible,
)
from csg.models import JobPosting
from jobweb import Web, company, job_page, with_open_roles


def run(coro):
    return asyncio.run(coro)


def counted(result):
    return sorted(p.title for p in result.postings if is_scoring_eligible(p))


def unverified(result):
    return sorted(p.title for p in result.postings if not is_scoring_eligible(p))


class Search:
    """A grounded searcher stand-in that records how often it is asked."""

    def __init__(self, result: job_search.SearchResult):
        self.result, self.calls = result, []

    async def __call__(self, company, **kwargs):
        self.calls.append(kwargs)
        return self.result


def found(*leads, boards=(), status=job_search.STATUS_DONE, grounded_boards=None):
    """A search result. Its boards are among the grounding sources unless a test says otherwise."""
    return job_search.SearchResult(
        status, leads=list(leads), boards=list(boards), calls=1,
        grounded_boards=list(boards if grounded_boards is None else grounded_boards))


# --------------------------------------------------------------------------
# 1. research found the openings, ATS detection found nothing
# --------------------------------------------------------------------------

AWARE_CAREERS = """
<html><body><header><nav><a href="/careers/">Careers</a><a href="/company/">Company</a></nav></header>
<h1>Being Aware</h1>
<div><h2 class="title">Available Positions</h2></div>
<div><a class="button" href="https://www.aware.com/job-descriptions/#spm"><span><span>Senior Product Manager</span></span></a></div>
<h3>Intentional</h3><p>We move with focus and courage.</p>
<h2>Why Aware?</h2><p>Work with world-class scientists.</p>
</body></html>"""


def aware_web(**kwargs):
    return Web(pages={
        "https://aware.com/careers": (200, AWARE_CAREERS),
        "https://www.aware.com/job-descriptions/": (200, "<h1>Job Descriptions</h1><h3 id='spm'>Senior Product Manager</h3>"
                                                         "<p>Own the roadmap.</p>"),
    }, redirects={"https://aware.com/careers": "https://www.aware.com/careers/"}, **kwargs)


def test_aware_pattern_a_job_link_without_an_id_is_found_under_its_open_positions_heading():
    result = run(discover_jobs(aware_web(), company("aware.com", "Aware"), None))

    assert counted(result) == ["Senior Product Manager"]
    assert result.outcome == OUTCOME_CAREERS and result.hiring_signal == "confirmed" and result.method == "careers_page"
    posting = result.postings[0]
    assert posting.url == "https://www.aware.com/job-descriptions/#spm"
    validation = posting.raw["_csg_validation"]
    assert validation["listing_section"] is True and validation["active_source"] == "live_careers_listing"
    assert validation["ownership"] == "verified" and validation["current"] == "verified"


def test_research_reporting_the_same_role_does_not_count_it_twice():
    co = with_open_roles(company("aware.com", "Aware"), ["Senior Product Manager"], "https://www.aware.com/careers/")
    result = run(discover_jobs(aware_web(), co, None))
    assert counted(result) == ["Senior Product Manager"] and len(result.postings) == 1


def test_a_closed_job_page_removes_a_role_the_listing_still_shows():
    web = aware_web()
    web.pages["https://www.aware.com/job-descriptions/"] = (200, "<h1>Senior Product Manager</h1>"
                                                                 "<p>This position has been filled.</p>")
    result = run(discover_jobs(web, company("aware.com", "Aware"), None))
    assert counted(result) == []


def test_research_roles_are_confirmed_by_the_page_research_cited_when_job_discovery_did_not_read_it():
    # The careers page is at an address job discovery does not try; research cited it.
    page = "<html><h2>Current openings</h2><ul><li>Staff Data Engineer</li><li>Support Specialist</li></ul></html>"
    web = Web(pages={"https://acme.com/team/join": (200, page)})
    co = with_open_roles(company(), ["Staff Data Engineer", "Support Specialist", "Chief Wizard"],
                         "https://acme.com/team/join")
    result = run(discover_jobs(web, co, None))

    assert counted(result) == ["Staff Data Engineer", "Support Specialist"]
    assert unverified(result) == ["Chief Wizard"]
    chief = next(p for p in result.postings if p.title == "Chief Wizard")
    assert chief.source == "web_search" and chief.raw["_csg_validation"]["discovered_via"] == "research_stage"
    assert chief.raw["_csg_validation"]["ownership"] == "unverified"
    assert "does not show it" in chief.raw["_csg_validation"]["reason"]
    confirmed = next(p for p in result.postings if p.title == "Staff Data Engineer")
    assert confirmed.raw["_csg_validation"]["discovered_via"] == "research_stage"
    assert confirmed.raw["_csg_validation"]["research_source_url"] == "https://acme.com/team/join"
    assert result.verified_by == {"research_stage": 2} and result.unverified == 1


def test_roles_research_found_on_a_job_aggregator_are_kept_unverified_and_never_counted():
    # NetSPI pattern: three roles, all from a third-party site, none readable on the employer's own.
    titles = ["Payroll and Benefits Specialist", "Senior DevOps & Platform Engineer",
              "Senior Security Consultant (Kubernetes)"]
    co = with_open_roles(company("netspi.com", "NetSPI"), titles, "https://www.indeed.com/cmp/Netspi/jobs")
    result = run(discover_jobs(Web(default=(403, "")), co, None))

    assert counted(result) == [] and unverified(result) == sorted(titles)
    assert result.hiring_signal == "unknown" and result.outcome == OUTCOME_INCOMPLETE
    assert all(p.raw["_csg_validation"]["current"] == "unverified" for p in result.postings)
    assert "indeed.com" in result.postings[0].raw["_csg_validation"]["reason"]
    assert "could not be confirmed" in result.notes


def test_unverified_research_roles_leave_the_signal_unknown_not_zero():
    co = with_open_roles(company(), ["Platform Engineer"], "https://www.indeed.com/cmp/Acme/jobs")
    result = run(discover_jobs(Web(), co, None))
    assert result.hiring_signal == "unknown" and result.outcome == OUTCOME_INCOMPLETE
    assert not any(is_scoring_eligible(p) for p in result.postings)


# --------------------------------------------------------------------------
# 2. careers pages: addresses without ids, structured data, hosted boards
# --------------------------------------------------------------------------

@pytest.mark.parametrize("href,title,path", [
    ("/careers/positions?position=4411", "Site Reliability Engineer", "/careers/positions"),
    ("/careers/openings/view.aspx?id=77", "Payroll Specialist", "/careers/openings/view.aspx"),
    ("/careers/jobdetail.ftl?job=123", "Quality Assurance Analyst", "/careers/jobdetail.ftl"),
])
def test_job_links_are_recognised_by_other_identifier_forms(href, title, path):
    page = f'<html><h2>Open Positions</h2><a href="{href}">{title}</a></html>'
    web = Web(pages={"https://acme.com/careers": (200, page),
                     f"https://acme.com{href}": job_page(title),
                     f"https://acme.com{path}": job_page(title)})
    result = run(discover_jobs(web, company(), None))
    assert counted(result) == [title], href


def test_jobs_listed_as_plain_text_under_an_open_positions_heading_are_found():
    page = ("<html><h2>Open Roles</h2><ul><li>Registered Nurse</li><li>Warehouse Supervisor</li>"
            "<li>Why join us</li></ul><h2>Benefits</h2><ul><li>Dental Plan</li></ul></html>")
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), company(), None))
    assert counted(result) == ["Registered Nurse", "Warehouse Supervisor"]


def test_a_page_that_says_nothing_is_open_is_an_empty_first_party_source():
    page = "<html><h2>Open Positions</h2><p>We have no open positions at this time. Check back soon.</p></html>"
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), company(), None))
    assert result.hiring_signal == "none" and result.outcome == OUTCOME_NONE and result.postings == []
    assert "no open jobs" in result.notes


def test_the_same_page_saying_nothing_is_open_does_not_hide_roles_research_reported():
    page = "<html><h2>Open Positions</h2><p>We have no open positions.</p></html>"
    co = with_open_roles(company(), ["Platform Engineer"], "https://www.indeed.com/cmp/Acme/jobs")
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), co, None))
    assert result.hiring_signal == "unknown" and result.outcome == OUTCOME_INCOMPLETE


@pytest.mark.parametrize("payload", [
    {"@context": "https://schema.org", "@graph": [{"@type": "WebPage"},
     {"@type": "JobPosting", "title": "Graph Engineer", "identifier": "G-1", "url": "https://acme.com/careers/g-1"}]},
    [{"@type": "Organization"}, {"@type": ["JobPosting"], "title": "Listed Engineer", "identifier": "L-1",
                                 "url": "https://acme.com/careers/l-1"}],
    {"@type": "ItemList", "itemListElement": [{"@type": "ListItem", "item": {
        "@type": "JobPosting", "title": "Itemised Engineer", "identifier": "I-1", "url": "https://acme.com/careers/i-1"}}]},
])
def test_job_postings_are_read_from_json_ld_however_it_is_nested(payload):
    page = f'<html><script type="application/ld+json">{json.dumps(payload)}</script></html>'
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), company(), None))
    assert len(counted(result)) == 1 and result.outcome == OUTCOME_CAREERS


def test_a_job_board_the_careers_page_links_on_another_host_is_read_because_the_company_linked_it():
    careers = '<html><a href="https://careers-acme.icims.com/jobs/search?ss=1">See our open jobs</a></html>'
    board = ('<html><a href="/jobs/1234/senior-engineer/job">Senior Engineer</a>'
             '<a href="/jobs/1235/account-manager/job">Account Manager</a><a href="/jobs/intro">About</a></html>')
    web = Web(pages={
        "https://acme.com/careers": (200, careers),
        "https://careers-acme.icims.com/jobs/search?ss=1": (200, board),
        "https://careers-acme.icims.com/jobs/1234/senior-engineer/job": job_page("Senior Engineer"),
        "https://careers-acme.icims.com/jobs/1235/account-manager/job": job_page("Account Manager"),
    })
    result = run(discover_jobs(web, company(), None))
    assert counted(result) == ["Account Manager", "Senior Engineer"]
    assert result.outcome == OUTCOME_CAREERS


def test_a_job_link_to_a_host_the_company_never_linked_is_still_refused():
    page = '<html><h2>Open roles</h2><a href="https://jobs.someoneelse.example/jobs/1234/engineer/job">Engineer</a></html>'
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), company(), None))
    assert result.postings == []


# --------------------------------------------------------------------------
# 3. an empty board is not the end; neither is a refused website
# --------------------------------------------------------------------------

def test_an_empty_ats_board_does_not_stop_discovery_when_the_careers_page_lists_jobs():
    jsonld = {"@type": "JobPosting", "title": "Data Analyst", "identifier": "D-1", "url": "https://acme.com/careers/d-1"}
    web = Web(pages={"https://acme.com/careers": (200, f'<script type="application/ld+json">{json.dumps(jsonld)}</script>')},
              jsons={"https://acme.bamboohr.com/careers/list": (200, {"meta": {"totalCount": 0}, "result": []})})
    result = run(discover_jobs(web, company(), ("bamboohr", "acme", "careers_page", "https://acme.com/careers")))
    assert counted(result) == ["Data Analyst"] and result.hiring_signal == "confirmed"
    assert "conflict: the board is empty" in result.notes


def test_an_empty_ats_board_triggers_the_grounded_search_when_research_reported_roles():
    co = with_open_roles(company(), ["Platform Engineer"], "https://www.indeed.com/cmp/Acme/jobs")
    web = Web(jsons={"https://acme.bamboohr.com/careers/list": (200, {"meta": {"totalCount": 0}, "result": []})},
              pages={"https://acme.com/careers/platform-engineer": job_page("Platform Engineer")})
    searcher = Search(found(job_search.Lead("Platform Engineer", "https://acme.com/careers/platform-engineer",
                                            grounded=True)))
    result = run(discover_jobs(web, co, ("bamboohr", "acme", "careers_page", None), searcher=searcher))
    assert len(searcher.calls) == 1 and counted(result) == ["Platform Engineer"]
    assert result.outcome == OUTCOME_GROUNDED


@pytest.mark.parametrize("status", [403, 429, 500, 503, 0])
def test_a_refused_or_failing_site_is_incomplete_not_zero_and_asks_the_search(status):
    searcher = Search(found(job_search.Lead("Backend Engineer", "https://acme.com/jobs/backend-engineer",
                                            grounded=True)))
    web = Web(default=(status, ""), pages={"https://acme.com/jobs/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company(), None, searcher=searcher))
    assert len(searcher.calls) == 1
    assert counted(result) == ["Backend Engineer"] and result.outcome == OUTCOME_GROUNDED


@pytest.mark.parametrize("status", [403, 429, 500, 0])
def test_a_refused_site_without_a_search_is_reported_inaccessible_never_as_zero_jobs(status):
    result = run(discover_jobs(Web(default=(status, "")), company(), None))
    assert result.outcome == OUTCOME_INCOMPLETE and result.hiring_signal == "unknown"
    assert result.postings == [] and "could not be read" in result.notes


def test_a_missing_site_is_not_called_inaccessible():
    result = run(discover_jobs(Web(default=(404, "")), company(), None))
    assert result.outcome == OUTCOME_INCOMPLETE and "could not be read" not in result.notes
    assert "no careers page reachable" in result.notes


def test_a_stage_that_raises_is_recorded_and_the_next_source_still_runs():
    web = Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")},
              raise_on={"https://acme.com/careers": RuntimeError("boom"), "https://acme.com": RuntimeError("boom")})
    searcher = Search(found(job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer",
                                            grounded=True)))
    result = run(discover_jobs(web, company(), None, searcher=searcher))
    assert counted(result) == ["Backend Engineer"] and len(searcher.calls) == 1


def test_only_technical_errors_are_reported_as_a_technical_failure():
    web = Web(default=(404, ""), raise_on={"https://acme.com/careers": RuntimeError("boom")})

    async def broken(company, **kwargs):
        raise RuntimeError("search exploded")

    result = run(discover_jobs(web, company(), None, searcher=broken))
    assert result.outcome == OUTCOME_FAILED and result.hiring_signal == "unknown"
    assert result.ledger["stages"]["grounded"]["status"] == "failed"


# --------------------------------------------------------------------------
# 4. grounded search
# --------------------------------------------------------------------------

def test_grounded_search_openings_are_checked_against_the_employers_own_pages():
    leads = [
        job_search.Lead("Platform Engineer", "https://acme.com/careers/platform-engineer", "Remote", "Acme", True),
        job_search.Lead("Data Engineer", "https://www.indeed.com/viewjob?jk=1", "Austin, TX", "Acme Inc", True),
        job_search.Lead("Ghost Role", "https://www.indeed.com/viewjob?jk=2", None, "Acme", False),
        job_search.Lead("Sales Rep", "https://jobs.globex.example/sales", None, "Globex Corporation", True),
        job_search.Lead("Closed Role", "https://acme.com/careers/closed-role", None, "Acme", True),
    ]
    web = Web(pages={
        "https://acme.com/careers/platform-engineer": job_page("Platform Engineer"),
        "https://acme.com/careers/closed-role": (200, "<h1>Closed Role</h1><p>This position is no longer accepting applications.</p>"),
    })
    searcher = Search(found(*leads))
    result = run(discover_jobs(web, company(), None, searcher=searcher))

    assert len(searcher.calls) == 1
    assert counted(result) == ["Platform Engineer"]
    assert unverified(result) == ["Data Engineer"]      # on a third-party site: kept, never counted
    assert result.outcome == OUTCOME_GROUNDED and result.method == "web_search"
    assert result.verified_by == {"grounded_search": 1}
    # Unrelated employers, closed jobs and results the search never returned are not kept at all.
    assert result.ledger["dropped"] == {"not_among_the_search_sources": 1, "other_employer": 1, "closed_or_missing": 1}
    verified = next(p for p in result.postings if p.title == "Platform Engineer")
    assert verified.raw["_csg_validation"]["discovered_via"] == "grounded_search"
    assert verified.raw["_csg_validation"]["search_address"] == "https://acme.com/careers/platform-engineer"
    third_party = next(p for p in result.postings if p.title == "Data Engineer")
    assert third_party.source == "web_search" and third_party.external_id.startswith("search:")
    assert third_party.raw["_csg_validation"]["grounded"] is True and third_party.location == "Austin, TX"
    assert "indeed.com" in third_party.raw["_csg_validation"]["reason"]


def test_a_board_the_search_named_is_read_and_counted_when_it_proves_it_is_the_companys():
    gh_jobs = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    jobs = {"jobs": [{"id": 1, "title": "Backend Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
                      "location": {"name": "Remote"}, "departments": [{"name": "Eng"}], "content": "<p>x</p>"},
                     {"id": 2, "title": "Designer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
                      "location": {"name": "Remote"}, "departments": [{"name": "Design"}], "content": "<p>y</p>"}]}
    # Greenhouse publishes the employer's name: that is what proves the board is Acme's.
    web = Web(jsons={gh_jobs: (200, jobs), gh_jobs + "?content=true": (200, jobs),
                     "https://boards-api.greenhouse.io/v1/boards/acme": (200, {"name": "Acme"})})
    searcher = Search(found(boards=["https://boards.greenhouse.io/acme"]))
    result = run(discover_jobs(web, company(), None, searcher=searcher))

    assert counted(result) == ["Backend Engineer", "Designer"]
    assert result.ats_provider == "greenhouse" and result.ats_detected_by == "cited_source"
    assert result.postings[0].raw["_csg_validation"]["discovered_via"] == "grounded_search"


def test_a_self_service_board_with_the_right_name_but_no_proof_is_not_counted():
    # Anyone can register a Greenhouse board called "acme"; research or a search naming it is not proof.
    gh = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    jobs = {"jobs": [{"id": 1, "title": "Backend Engineer", "absolute_url": "https://x/1"}]}
    web = Web(jsons={gh: (200, jobs), gh + "?content=true": (200, jobs)})
    result = run(discover_jobs(web, company(), None, searcher=Search(found(boards=["https://boards.greenhouse.io/acme"]))))
    assert counted(result) == [] and result.ats_provider is None
    web = Web(default=(404, ""), jsons={gh: (200, jobs), gh + "?content=true": (200, jobs)})
    co = with_open_roles(company(), ["Backend Engineer"], "https://boards.greenhouse.io/acme")
    from csg import ats
    detected = run(ats.detect_for_company(web, co))
    assert detected is None or detected[2] != ats.CITED_BY       # at most the unproven guess, which is never counted
    assert counted(run(discover_jobs(web, co, detected))) == []


def test_a_board_the_search_named_that_is_someone_elses_is_ignored():
    gh = "https://boards-api.greenhouse.io/v1/boards/globex/jobs"
    web = Web(jsons={gh: (200, {"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://x/1"}]}),
                     gh + "?content=true": (200, {"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://x/1"}]})})
    result = run(discover_jobs(web, company(), None, searcher=Search(found(boards=["https://boards.greenhouse.io/globex"]))))
    assert counted(result) == [] and result.ats_provider is None


def test_a_careers_address_the_search_named_on_the_companys_own_site_is_read():
    page = "<html><h2>Open Positions</h2><ul><li>Field Technician</li></ul></html>"
    web = Web(pages={"https://acme.com/work-with-us": (200, page)})
    searcher = Search(found(boards=["https://acme.com/work-with-us"]))
    result = run(discover_jobs(web, company(), None, searcher=searcher))
    assert counted(result) == ["Field Technician"]
    assert result.postings[0].raw["_csg_validation"]["discovered_via"] == "grounded_search"


def test_the_search_is_not_asked_when_verified_coverage_is_enough():
    titles = [f"Engineer {n}" for n in range(6)]
    jobs = {"jobs": [{"id": n + 1, "title": t, "absolute_url": f"https://x/{n}"} for n, t in enumerate(titles)]}
    web = Web(jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, jobs)})
    co = with_open_roles(company(), ["Engineer 1", "Something Else"], "https://x")
    searcher = Search(found())
    result = run(discover_jobs(web, co, ("greenhouse", "acme", "careers_page", None), searcher=searcher))
    assert len(counted(result)) == 6 and searcher.calls == []


def test_the_search_is_not_asked_when_the_company_states_it_has_no_openings():
    page = "<html><h2>Open Positions</h2><p>There are no open positions.</p></html>"
    searcher = Search(found())
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), company(), None, searcher=searcher))
    assert searcher.calls == [] and result.hiring_signal == "none"


def test_a_small_ats_result_that_research_says_is_larger_tries_the_other_sources_too():
    jobs = {"jobs": [{"id": 1, "title": "Backend Engineer", "absolute_url": "https://acme.com/careers/1"}]}
    web = Web(jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (200, jobs)},
              pages={"https://acme.com/careers": (200, '<h2>Open Positions</h2><ul><li>Platform Engineer</li></ul>')})
    co = with_open_roles(company(), ["Backend Engineer", "Platform Engineer"], "https://acme.com/careers")
    result = run(discover_jobs(web, co, ("greenhouse", "acme", "careers_page", None)))
    assert counted(result) == ["Backend Engineer", "Platform Engineer"]
    assert result.verified_by == {"ats": 1, "careers_page": 1}
    assert "fewer openings than research reported" in result.notes


def test_a_quota_refusal_is_incomplete_with_the_reason_and_costs_nothing_more():
    searcher = Search(job_search.SearchResult(job_search.STATUS_BLOCKED, calls=1, error="GeminiQuotaBlocked: daily"))
    result = run(discover_jobs(Web(), company(), None, searcher=searcher))
    assert result.outcome == OUTCOME_INCOMPLETE and "quota or rate limit" in result.notes
    assert len(searcher.calls) == 1


def test_a_search_that_finds_nothing_after_every_other_source_is_no_open_jobs_found_but_still_unknown():
    page = "<html><h2>Welcome</h2><p>We build things.</p></html>"
    searcher = Search(job_search.SearchResult(job_search.STATUS_EMPTY, calls=1))
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, page)}), company(), None, searcher=searcher))
    assert result.outcome == OUTCOME_NONE and result.hiring_signal == "unknown"
    assert "signal stays unknown" in result.notes


def test_without_a_searcher_no_model_is_ever_called():
    result = run(discover_jobs(Web(), company(), None))
    assert result.ledger["stages"]["grounded"]["status"] == "not_run"


# --------------------------------------------------------------------------
# 5. one opening on several sources is one opening
# --------------------------------------------------------------------------

def _posting(title, source="ats", provider="greenhouse", ident=None, url=None):
    posting = JobPosting(domain="acme.com", ats_provider=provider if source == "ats" else None, source=source,
                         external_id=ident or f"{source}-{title}", title=title, url=url)
    posting.raw = {"_csg_validation": {"ownership": "verified", "current": "verified",
                                       "active_source": "live_ats_board" if source == "ats" else "live_careers_listing",
                                       "retrieved_at": "2099-01-01T00:00:00+00:00",
                                       "listing_fetched_at": "2099-01-01T00:00:00+00:00"}}
    return posting


def _unconfirmed(title, source="web_search"):
    posting = JobPosting(domain="acme.com", source=source, external_id=f"search:{title}", title=title)
    posting.raw = {"_csg_validation": {"ownership": "unverified", "current": "unverified"}}
    return posting


def test_duplicates_across_sources_are_counted_once_but_real_repeats_within_a_source_are_kept(monkeypatch):
    monkeypatch.setattr(jobs_discovery, "is_current_validated_posting",
                        lambda p: p.raw["_csg_validation"]["current"] == "verified")
    run_ = jobs_discovery._Run(company(), "r1", [])
    run_.ats = [_posting("Backend Engineer", ident="1"), _posting("Backend Engineer", ident="2"),
                _posting("Data Engineer", ident="3")]
    run_.careers = [_posting("Data Engineer", "careers_page"), _posting("Product Manager", "careers_page")]
    run_.research = [_posting("Product Manager", "careers_page", ident="entry:x")]
    run_.grounded = [_unconfirmed("Data Engineer"), _unconfirmed("Account Executive")]

    merged = jobs_discovery._merge(run_)
    assert sorted(p.title for p in merged) == ["Account Executive", "Backend Engineer", "Backend Engineer",
                                               "Data Engineer", "Product Manager"]
    assert run_.dropped["duplicate_across_sources"] == 3


def test_an_unconfirmed_listing_never_displaces_a_confirmed_one(monkeypatch):
    monkeypatch.setattr(jobs_discovery, "is_current_validated_posting",
                        lambda p: p.raw["_csg_validation"]["current"] == "verified")
    run_ = jobs_discovery._Run(company(), "r1", [])
    run_.careers = [_unconfirmed("Data Engineer", "careers_page")]       # a link nothing confirmed
    run_.research = [_posting("Data Engineer", "careers_page", ident="entry:y")]
    merged = jobs_discovery._merge(run_)
    assert [(p.title, p.raw["_csg_validation"]["current"]) for p in merged] == [("Data Engineer", "verified")]


def test_the_same_job_on_two_pages_of_one_site_is_one_job_and_two_fragments_are_two():
    twins = [JobPosting(domain="a.com", source="careers_page", external_id=f"link:{i}", title=t, url=u)
             for i, (t, u) in enumerate([("Engineer", "https://a.com/jobs/1?utm=a"), ("Engineer", "https://a.com/jobs/1?utm=b"),
                                         ("PM", "https://a.com/jd/#pm"), ("QA", "https://a.com/jd/#qa")])]
    assert len(jobs_discovery._deduplicate_postings(twins)) == 3


# --------------------------------------------------------------------------
# 6. nothing open
# --------------------------------------------------------------------------

def test_no_open_jobs_is_reported_only_when_a_source_of_the_companys_own_was_read_and_is_empty():
    web = Web(jsons={"https://acme.bamboohr.com/careers/list": (200, {"meta": {"totalCount": 0}, "result": []})})
    result = run(discover_jobs(web, company(), ("bamboohr", "acme", "careers_page", "https://acme.com/careers")))
    assert result.outcome == OUTCOME_NONE and result.hiring_signal == "none" and result.method == "ats"


def test_a_guessed_empty_board_proves_nothing():
    web = Web(jsons={"https://apply.workable.com/api/v1/widget/accounts/acme": (200, {"name": "Acme", "jobs": []})})
    result = run(discover_jobs(web, company(), ("workable", "acme", "token_probe", None)))
    assert result.hiring_signal == "unknown" and result.outcome == OUTCOME_INCOMPLETE and result.ats_provider is None


# --------------------------------------------------------------------------
# 7. interrupted jobs resume without repeating the paid call
# --------------------------------------------------------------------------

def test_an_interrupted_job_resumes_from_the_saved_search_answer_without_a_second_call():
    searcher = Search(found(job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer", grounded=True)))
    saved: dict = {}

    def checkpoint(ledger, postings):
        saved.update(ledger)

    # First attempt: the search answers, the answer is checkpointed, then the job is killed
    # while the answer is being checked (the network call raises a cancellation).
    web = Web(raise_on={"https://acme.com/careers/backend-engineer": asyncio.CancelledError()})
    first = company()
    with pytest.raises(asyncio.CancelledError):
        run(discover_jobs(web, first, None, searcher=searcher, checkpoint=checkpoint))
    assert len(searcher.calls) == 1 and saved["stages"]["grounded"]["status"] == "done"
    assert saved["stages"]["grounded"]["leads"][0]["title"] == "Backend Engineer"

    # The resumed job restores what was saved (pipeline._restore_job_ledger) and does not search again.
    resumed = company()
    resumed.research_outcomes = {jobs_discovery.LEDGER_KEY: dict(saved)}
    again = Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(again, resumed, None, searcher=searcher))
    assert len(searcher.calls) == 1, "the paid search was repeated"
    assert counted(result) == ["Backend Engineer"] and "reused (no new Gemini call)" in result.notes


def test_a_search_answer_older_than_a_week_is_not_reused():
    searcher = Search(found())
    co = company()
    co.research_outcomes = {jobs_discovery.LEDGER_KEY: {"stages": {"grounded": {
        "status": "done", "at": "2020-01-01T00:00:00+00:00", "leads": [], "boards": []}}}}
    run(discover_jobs(Web(), co, None, searcher=searcher))
    assert len(searcher.calls) == 1


def test_a_failed_checkpoint_never_loses_the_discovery():
    def broken(ledger, postings):
        raise OSError("disk full")

    searcher = Search(found(job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer", grounded=True)))
    web = Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company(), None, searcher=searcher, checkpoint=broken))
    assert counted(result) == ["Backend Engineer"] and "checkpoint not saved" in result.notes


def test_the_ledger_records_every_stage_and_how_it_ended():
    web = Web(pages={"https://acme.com/careers": (200, "<h2>Open Positions</h2><ul><li>Nurse Practitioner</li></ul>")})
    result = run(discover_jobs(web, company(), None))
    ledger = result.ledger
    assert ledger["outcome"] == OUTCOME_CAREERS and ledger["counted"] == 1 and ledger["unverified"] == 0
    assert ledger["stages"]["ats"]["status"] == "not_detected" and ledger["stages"]["careers_page"]["status"] == "done"
    assert ledger["verified_by"] == {"careers_page": 1}
