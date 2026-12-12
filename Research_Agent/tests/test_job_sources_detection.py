"""ATS detection no longer depends on one HTML link format or on the company's own site.

Regression patterns from the "8 concurrency test" run, written as general rules:

* UKG Pro Recruiting (NetSPI) -- an ATS the detector did not know.
* Workday (Tempus AI) -- research cited the board, the company's site refused us, and
  the detector ignored what research had found.
* Hosted boards reached by a redirect, and boards cited by research or a search.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import ats
from csg.ats import ukg
from csg.jobs_discovery import discover_jobs
from jobweb import (
    UKG_BOARD, UKG_HOST, UKG_LINK, UKG_SEARCH, UKG_TOKEN, WORKDAY_BOARD, WORKDAY_LIST, WORKDAY_TOKEN,
    Web, company, ukg_response, with_open_roles, workday_response,
)


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------
# UKG Pro Recruiting
# --------------------------------------------------------------------------

def test_ukg_board_links_are_read_from_any_page_in_either_host_form():
    page = (f'<a href="{UKG_LINK}">Open roles</a> '
            '<a href="https://recruiting.ultipro.com/ABC1000ACME/JobBoard/'
            '0a1b2c3d-0000-1111-2222-333344445555/OpportunityDetail?opportunityId=9">x</a>')
    found = dict((t, p) for p, t in ats.board_links(page))
    assert UKG_TOKEN in found and found[UKG_TOKEN] == "ukg"
    assert "recruiting.ultipro.com/ABC1000ACME/0a1b2c3d-0000-1111-2222-333344445555" in found


def test_ukg_token_round_trips_and_names_the_company_by_its_subdomain():
    assert ukg.decode_token(UKG_TOKEN) == (UKG_HOST, "NET1500NSPI", UKG_BOARD)
    assert ukg.owner_labels(UKG_TOKEN) == ["netspi", "NET1500NSPI"]
    # The shared host names no one; only the tenant code can.
    assert ukg.owner_labels(f"recruiting.ultipro.com/ABC1000ACME/{UKG_BOARD}") == ["ABC1000ACME"]
    assert ats._board_matches_company("ukg", UKG_TOKEN, "netspi.com", "NetSPI")
    assert not ats._board_matches_company("ukg", UKG_TOKEN, "someoneelse.com", "Someone Else")


def test_ukg_board_is_detected_from_the_careers_page_link_and_its_jobs_are_read():
    titles = ["Senior DevOps & Platform Engineer", "Payroll and Benefits Specialist",
              "Senior Security Consultant (Kubernetes)"]
    web = Web(pages={"https://netspi.com/careers": (200, f'<a href="{UKG_LINK}">View all open roles</a>')},
              posts={UKG_SEARCH: ukg_response(titles)})
    co = company("netspi.com", "NetSPI")

    found = run(ats.detect_for_company(web, co))
    assert found == ("ukg", UKG_TOKEN, "careers_page", "https://netspi.com/careers")

    result = run(discover_jobs(web, co, found))
    assert result.outcome == "verified_ats" and result.hiring_signal == "confirmed"
    assert result.method == "ats" and result.ats_provider == "ukg"
    assert sorted(p.title for p in result.postings) == sorted(titles)
    posting = result.postings[0]
    assert posting.ats_provider == "ukg" and posting.source == "ats"
    assert posting.url.startswith(f"https://{UKG_HOST}/NET1500NSPI/JobBoard/") and "opportunityId=" in posting.url
    assert posting.location == "Remote - US (Minneapolis, MN, United States)"
    assert posting.department == "Engineering" and posting.posted_at is not None


def test_a_ukg_board_that_does_not_answer_is_not_a_board():
    web = Web(pages={"https://netspi.com/careers": (200, f'<a href="{UKG_LINK}">roles</a>')})
    assert run(ats.detect_for_company(web, company("netspi.com", "NetSPI"))) is None
    assert run(ukg.verify(web, UKG_TOKEN)) is False


def test_a_ukg_board_is_read_page_by_page_to_its_reported_total():
    def page(body: dict):
        skip = body["opportunitySearch"]["Skip"]
        total = 120
        count = max(0, min(ukg.PAGE_LIMIT, total - skip))
        _, data = ukg_response([f"Role {skip + i}" for i in range(count)])
        data["totalCount"] = total
        return 200, data

    web = Web(posts={UKG_SEARCH: page})
    postings = run(ukg.fetch(web, "netspi.com", UKG_TOKEN))
    assert len(postings) == 120 and postings.complete


# --------------------------------------------------------------------------
# Workday (and any board) named by research, when the company's own site is unreadable
# --------------------------------------------------------------------------

def _tempus(titles=("Software Engineer II", "Director, Translational Science", "Clinical Account Executive")):
    return with_open_roles(company("tempus.com", "Tempus AI"), list(titles), WORKDAY_BOARD)


def _blocked_site(**kwargs):
    """tempus.com answered every request with 429 (a bot challenge)."""
    return Web(default=(429, ""), posts={WORKDAY_LIST: workday_response(
        ["Software Engineer II", "Director, Translational Science", "Clinical Account Executive"])}, **kwargs)


def test_workday_board_research_cited_is_detected_although_the_site_refuses_us():
    web = _blocked_site()
    found = run(ats.detect_for_company(web, _tempus()))
    assert found == ("workday", WORKDAY_TOKEN, ats.CITED_BY, WORKDAY_BOARD)


def test_the_cited_workday_board_reaches_scoring_as_verified_openings():
    web = _blocked_site()
    co = _tempus()
    found = run(ats.detect_for_company(web, co))
    result = run(discover_jobs(web, co, found))

    assert result.outcome == "verified_ats" and result.hiring_signal == "confirmed"
    assert len(result.postings) == 3 and result.unverified == 0
    assert result.ats_provider == "workday" and result.ats_detected_by == ats.CITED_BY
    validation = result.postings[0].raw["_csg_validation"]
    assert validation["board_identity"] == "board_name_matches_company"
    assert validation["ownership_proof"] == "cited_address_names_company"
    assert validation["discovered_via"] == "ats" and validation["active_source"] == "live_ats_board"


def test_a_workday_board_cited_by_research_that_is_another_employers_is_not_used():
    web = Web(default=(429, ""), posts={
        "https://acmecorp.wd1.myworkdayjobs.com/wday/cxs/acmecorp/External/jobs": workday_response(["Engineer"])})
    co = with_open_roles(company("tempus.com", "Tempus AI"), ["Engineer"],
                         "https://acmecorp.wd1.myworkdayjobs.com/External")
    assert run(ats.detect_for_company(web, co)) is None


def test_a_cited_board_that_only_looks_related_must_prove_it_is_the_companys():
    # "tempusholdings" contains the company's name but nothing says whose it is.
    url = "https://tempusholdings.wd5.myworkdayjobs.com/Careers"
    web = Web(default=(429, ""), posts={
        "https://tempusholdings.wd5.myworkdayjobs.com/wday/cxs/tempusholdings/Careers/jobs": workday_response(["Engineer"])})
    co = with_open_roles(company("tempus.com", "Tempus AI"), ["Engineer"], url)
    assert run(ats.detect_for_company(web, co)) is None


def test_boards_are_found_among_every_address_research_cited_not_only_the_roles_answer():
    web = _blocked_site()
    co = company("tempus.com", "Tempus AI")
    co.research_evidence = [{"field": "hiring_trends", "source_url": WORKDAY_BOARD, "claim": "hiring"}]
    assert run(ats.detect_for_company(web, co))[:2] == ("workday", WORKDAY_TOKEN)
    # ...and addresses found later, while discovering jobs, can be handed in.
    assert run(ats.detect_for_company(_blocked_site(), company("tempus.com", "Tempus AI"),
                                      lead_urls=[WORKDAY_BOARD]))[:2] == ("workday", WORKDAY_TOKEN)


def test_a_careers_address_that_redirects_to_a_hosted_board_still_names_the_board():
    web = Web(pages={"https://acme.com/careers": (200, "<html>Redirecting...</html>")},
              redirects={"https://acme.com/careers": "https://jobs.lever.co/acme"},
              jsons={"https://api.lever.co/v0/postings/acme?mode=json": (200, [])})
    found = run(ats.detect(web, "acme.com", "Acme"))
    assert found and found[:3] == ("lever", "acme", "careers_page")


@pytest.mark.parametrize("link,provider,token", [
    ("https://acme.recruitee.com/o/backend-engineer", "recruitee", "acme"),
    ("https://acme.breezy.hr/p/abc123-backend-engineer", "breezy", "acme"),
])
def test_recruitee_and_breezy_boards_are_detected_and_read(link, provider, token):
    web = Web(pages={"https://acme.com/careers": (200, f'<a href="{link}">Apply</a>')},
              jsons={
                  "https://acme.recruitee.com/api/offers/": (200, {"offers": [
                      {"id": 7, "title": "Backend Engineer", "status": "published", "city": "Berlin",
                       "country": "Germany", "department": "Eng", "careers_url": "https://acme.recruitee.com/o/be",
                       "created_at": "2026-12-01T00:00:00Z", "description": "<p>Build</p>"},
                      {"id": 8, "title": "Draft Role", "status": "draft"}]}),
                  "https://acme.breezy.hr/json": (200, [
                      {"id": "abc", "name": "Backend Engineer", "url": "https://acme.breezy.hr/p/abc",
                       "published_date": "2026-12-01T00:00:00Z", "location": {"name": "Remote"},
                       "type": {"name": "Full-Time"}, "department": "Eng"}])})
    found = run(ats.detect(web, "acme.com", "Acme"))
    assert found[:3] == (provider, token, "careers_page")
    postings = run(ats.fetch_postings(web, "acme.com", provider, token))
    assert [p.title for p in postings] == ["Backend Engineer"] and postings[0].ats_provider == provider


# --------------------------------------------------------------------------
# records written with the new providers stay loadable
# --------------------------------------------------------------------------

@pytest.mark.parametrize("provider,token", [("ukg", UKG_TOKEN), ("recruitee", "acme"), ("breezy", "acme"),
                                            ("workday", WORKDAY_TOKEN)])
def test_a_company_and_its_postings_saved_with_a_new_provider_load_back(provider, token):
    from csg import db

    seen = "2026-12-12T00:00:00+00:00"

    class Rows:
        def select(self, table, **_params):
            return [{"companies": {"domain": "x.com", "name": "X", "first_seen": seen, "ats_provider": provider,
                                   "ats_token": token, "ats_detected_by": "cited_source"},
                     "job_postings": {"domain": "x.com", "ats_provider": provider, "source": "ats", "external_id": "1",
                                      "title": "Engineer", "first_seen": seen, "last_seen": seen}}[table]]

    assert db.get_company(Rows(), "x.com").ats_provider == provider
    assert [p.ats_provider for p in db.get_postings(Rows(), "x.com")] == [provider]
