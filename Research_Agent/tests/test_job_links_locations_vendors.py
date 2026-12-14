"""Four pipeline-level rules, each shown on more than one company, site shape and job format.

1. A job confirmed from a company-owned careers page keeps its own address when the page links one,
   and is the listing entry it always was when it does not. One opening is one posting however it was found.
2. Careers sites off the apex (``careers.acme.com``) and the careers pages ATS detection already read are
   used by job discovery, without crawling anything that is not the company's and without counting a
   host that does not exist as a source that could not be read.
3. A location is stored when a job's own page or structured data states it plainly, and is never guessed.
4. Comeet and Paycor Recruiting are recognised the way every other hosted board is: as a vendor, never
   as a verified board or as openings.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import ats, db, job_display, research_assessment_generation as assessment
from csg.ats import diagnostics
from csg.job_links import (
    Anchor, board_scope, detail_location, is_external_board_host, page_jobs, page_titles, read_detail_page,
)
from csg.jobs_discovery import (
    OUTCOME_CAREERS, OUTCOME_INCOMPLETE, _Owner, _jsonld_location, discover_jobs, is_scoring_eligible,
)
from csg.models import JobPosting
from csg.posting_validation import identity_key
from jobweb import Conn, Web, company, job_page, with_open_roles

pytestmark = pytest.mark.usefixtures("lineage_ok")


def run(coro):
    return asyncio.run(coro)


def counted(result):
    return [p for p in result.postings if is_scoring_eligible(p)]


# --------------------------------------------------------------------------
# 1. the job's own address
# --------------------------------------------------------------------------

LINK_SHAPES = [
    # (company domain, the job's address as the page writes it, title)
    ("acme.com", "/careers/job/8484113", "Backend Engineer"),
    ("globex.io", "/jobs/3f2b8c1e-1a2b-4c3d-8e9f-0123456789ab", "Data Platform Engineer"),
    ("initech.co.uk", "/careers/senior-data-engineer", "Senior Data Engineer"),
    ("umbrella.org", "/jobs?gh_jid=4412345", "Site Reliability Engineer"),
]


@pytest.mark.parametrize("domain,href,title", LINK_SHAPES)
def test_a_role_confirmed_from_a_careers_page_keeps_the_jobs_own_address(domain, href, title):
    # The page is one job discovery does not try itself: research cited it.
    page = f'<html><body><h2>Current openings</h2><ul><li><a href="{href}">{title}</a></li></ul></body></html>'
    cited = f"https://{domain}/team/join"
    co = with_open_roles(company(domain, domain.split(".")[0].title()), [title], cited)
    result = run(discover_jobs(Web(pages={cited: (200, page)}), co, None))

    [posting] = counted(result)
    assert posting.url == f"https://{domain}{href}"
    assert posting.external_id.startswith("link:")
    assert job_display.describe_posting(posting) == {"source_label": "Careers page", "url_kind": "job"}
    validation = posting.raw["_csg_validation"]
    assert validation["discovered_via"] == "research_stage" and validation["ownership"] == "verified"
    assert validation["listing_url"] == cited and validation["research_source_url"] == cited


def test_a_title_the_page_shows_without_a_link_stays_a_listing_entry_on_that_page():
    page = "<html><h2>Current openings</h2><ul><li>Staff Data Engineer</li><li>Support Specialist</li></ul></html>"
    web = Web(pages={"https://acme.com/team/join": (200, page)})
    co = with_open_roles(company(), ["Staff Data Engineer", "Support Specialist"], "https://acme.com/team/join")
    result = run(discover_jobs(web, co, None))

    assert sorted(p.title for p in counted(result)) == ["Staff Data Engineer", "Support Specialist"]
    for posting in counted(result):
        assert posting.url == "https://acme.com/team/join" and posting.external_id.startswith("entry:")
        assert job_display.posting_url_kind(posting) == job_display.URL_LISTING


def test_only_a_link_to_a_job_on_a_company_host_replaces_the_listing_address():
    page = """<html><h2>Current openings</h2><ul>
      <li><a href="https://boards.elsewhere.com/jobs/991122-backend-engineer">Backend Engineer</a></li>
      <li><a href="/careers/culture">Product Designer</a></li>
      <li><a href="/team/join">Support Specialist</a></li></ul></html>"""
    web = Web(pages={"https://acme.com/team/join": (200, page)})
    co = with_open_roles(company(), ["Backend Engineer", "Product Designer", "Support Specialist"],
                         "https://acme.com/team/join")
    result = run(discover_jobs(web, co, None))

    assert sorted(p.title for p in counted(result)) == ["Backend Engineer", "Product Designer", "Support Specialist"]
    for posting in counted(result):
        # another site's job link, a page that is no job, and the listing page itself: none is the job's address
        assert posting.url == "https://acme.com/team/join" and posting.external_id.startswith("entry:")


def test_two_jobs_with_one_title_and_two_links_stay_two_and_a_repeat_is_one():
    body = """<html><h2>Open positions</h2>
      <a href="/jobs/1001-account-executive">Account Executive</a>
      <a href="/jobs/1002-account-executive">Account Executive</a>
      <a href="/jobs/1001-account-executive">Account Executive</a></html>"""
    jobs = page_jobs("https://acme.com/careers", body)
    assert [j.anchor.url for j in jobs] == ["https://acme.com/jobs/1001-account-executive",
                                            "https://acme.com/jobs/1002-account-executive"]
    assert page_titles("https://acme.com/careers", body) == ["Account Executive"]


def test_a_title_seen_bare_and_then_with_its_link_is_one_job_that_keeps_the_link():
    body = """<html><h2>Open positions</h2><ul><li>Backend Engineer</li></ul>
      <a href="/careers/job/8484113">Backend Engineer</a></html>"""
    [job] = page_jobs("https://acme.com/careers", body)
    assert job.anchor is not None and job.anchor.url == "https://acme.com/careers/job/8484113"


def test_one_opening_found_as_a_listing_link_and_as_a_research_role_is_one_posting():
    page = """<html><body><h2>Available Positions</h2>
      <a href="/careers/job/8484113">Backend Engineer</a></body></html>"""
    web = Web(pages={"https://acme.com/careers": (200, page), "https://acme.com/careers/job/8484113": job_page("Backend Engineer")})
    co = with_open_roles(company(), ["Backend Engineer"], "https://acme.com/careers")
    result = run(discover_jobs(web, co, None))

    assert [p.title for p in result.postings] == ["Backend Engineer"]
    assert result.postings[0].url == "https://acme.com/careers/job/8484113"


def test_a_structured_job_with_its_own_address_and_place_keeps_both():
    ld = """<script type="application/ld+json">{"@type":"JobPosting","title":"Platform Engineer",
      "url":"https://acme.com/careers/job/7001","hiringOrganization":{"name":"Acme"},
      "jobLocation":{"address":{"addressLocality":"Austin","addressRegion":"TX","addressCountry":"US"}}}</script>"""
    cited = "https://acme.com/team/join"
    co = with_open_roles(company(), ["Platform Engineer"], cited)
    result = run(discover_jobs(Web(pages={cited: (200, f"<html><body>{ld}</body></html>")}), co, None))

    [posting] = counted(result)
    assert posting.url == "https://acme.com/careers/job/7001" and posting.external_id.startswith("link:")
    assert posting.location == "Austin, TX, United States"


def _structured(title: str, url: str | None = None) -> str:
    link = f'"url":"{url}",' if url else ""
    return ('<script type="application/ld+json">{"@type":"JobPosting","title":"%s",%s'
            '"hiringOrganization":{"name":"Acme"}}</script>' % (title, link))


def _confirm(body: str, titles: list[str], domain: str = "acme.com"):
    cited = f"https://{domain}/team/join"
    co = with_open_roles(company(domain, domain.split(".")[0].title()), titles, cited)
    return counted(run(discover_jobs(Web(pages={cited: (200, f"<html><body>{body}</body></html>")}), co, None)))


@pytest.mark.parametrize("domain,generic", [
    ("acme.com", "https://acme.com/careers"),
    ("globex.io", "https://globex.io/jobs"),
    ("initech.co.uk", "https://www.initech.co.uk/careers/open-positions"),
    ("umbrella.org", "https://umbrella.org/"),
])
def test_jobs_sharing_one_generic_structured_address_stay_separate_listing_entries(domain, generic):
    body = _structured("Backend Engineer", generic) + _structured("Product Designer", generic)
    postings = _confirm(body, ["Backend Engineer", "Product Designer"], domain=domain)

    assert sorted(p.title for p in postings) == ["Backend Engineer", "Product Designer"]
    assert len({p.external_id for p in postings}) == 2
    for posting in postings:
        assert posting.external_id.startswith("entry:") and posting.url == f"https://{domain}/team/join"
        assert job_display.posting_url_kind(posting) == job_display.URL_LISTING
    # and the rule that counts openings still sees two
    assert len({identity_key(p) for p in postings}) == 2


def test_one_generic_structured_address_is_not_a_job_address_even_when_only_one_job_uses_it():
    [posting] = _confirm(_structured("Backend Engineer", "https://acme.com/careers"), ["Backend Engineer"])
    assert posting.external_id.startswith("entry:") and posting.url == "https://acme.com/team/join"


def test_distinct_structured_job_addresses_each_keep_their_own():
    body = (_structured("Backend Engineer", "https://acme.com/careers/job/7001")
            + _structured("Product Designer", "https://acme.com/careers/job/7002"))
    postings = _confirm(body, ["Backend Engineer", "Product Designer"])
    assert {p.title: p.url for p in postings} == {"Backend Engineer": "https://acme.com/careers/job/7001",
                                                  "Product Designer": "https://acme.com/careers/job/7002"}
    assert all(p.external_id.startswith("link:") for p in postings)
    assert len({identity_key(p) for p in postings}) == 2


def test_a_structured_address_another_job_on_the_page_already_links_names_neither_job():
    body = ('<h2>Current openings</h2><a href="/careers/job/7001">Backend Engineer</a>'
            + _structured("Product Designer", "https://acme.com/careers/job/7001"))
    postings = _confirm(body, ["Backend Engineer", "Product Designer"])

    assert sorted(p.title for p in postings) == ["Backend Engineer", "Product Designer"]
    assert len({identity_key(p) for p in postings}) == 2
    assert all(p.external_id.startswith("entry:") for p in postings)


@pytest.mark.parametrize("url", [
    "https://boards.elsewhere.com/jobs/991122-backend-engineer",      # another site
    "https://acme.com.evil.io/careers/job/7001",                        # a look-alike host
    "https://www.greenhouse.io/rival/jobs/4001",                        # a hosted board nothing of the company's links
    "mailto:jobs@acme.com",
    "javascript:void(0)",
])
def test_a_structured_address_that_is_not_the_companys_job_page_is_never_used(url):
    [posting] = _confirm(_structured("Backend Engineer", url), ["Backend Engineer"])
    assert posting.url == "https://acme.com/team/join" and posting.external_id.startswith("entry:")


@pytest.mark.parametrize("url", [
    "https://acme.com/careers/engineering",         # a department page
    "https://acme.com/jobs/engineering",
    "https://acme.com/careers/austin",              # a location page
    "https://acme.com/careers/remote",
    "https://acme.com/careers/teams/data",
])
def test_a_structured_address_that_is_a_department_or_location_page_is_not_a_job_address(url):
    # the job's own title must not make the page read as a job: only the shape of the address decides
    [posting] = _confirm(_structured("Backend Engineer", url), ["Backend Engineer"])
    assert posting.external_id.startswith("entry:") and posting.url == "https://acme.com/team/join"


def test_two_jobs_pointing_at_two_different_department_pages_each_keep_the_listing_entry():
    body = (_structured("Backend Engineer", "https://acme.com/careers/engineering")
            + _structured("Account Executive", "https://acme.com/careers/sales"))
    postings = _confirm(body, ["Backend Engineer", "Account Executive"])
    assert all(p.external_id.startswith("entry:") and p.url == "https://acme.com/team/join" for p in postings)
    assert len({identity_key(p) for p in postings}) == 2


@pytest.mark.parametrize("url", [
    "https://acme.com/careers/job/7001",
    "https://acme.com/careers/senior-backend-engineer",
    "https://acme.com/jobs/backend-engineer",
    "https://acme.com/careers?gh_jid=4412345",
    "https://acme.com/careers/positions/4412",
])
def test_a_structured_address_whose_shape_names_one_job_is_still_used(url):
    [posting] = _confirm(_structured("Backend Engineer", url), ["Backend Engineer"])
    assert posting.url == url and posting.external_id.startswith("link:")


def test_one_job_linked_twice_under_wordings_that_name_the_same_opening_keeps_its_address():
    body = ('<h2>Current openings</h2><a href="/careers/job/7001">Backend Engineer</a>'
            '<a href="/careers/job/7001">Backend Engineer (Remote)</a>')
    [posting] = _confirm(body, ["Backend Engineer"])
    assert posting.url == "https://acme.com/careers/job/7001" and posting.external_id.startswith("link:")


def test_distinct_openings_given_one_address_still_lose_it_whatever_their_wording():
    body = ('<h2>Current openings</h2><a href="/careers/job/7001">Backend Engineer</a>'
            '<a href="/careers/job/7001">Backend Engineer II</a>')
    postings = _confirm(body, ["Backend Engineer", "Backend Engineer II"])
    assert sorted(p.title for p in postings) == ["Backend Engineer", "Backend Engineer II"]
    assert all(p.external_id.startswith("entry:") for p in postings)
    assert len({identity_key(p) for p in postings}) == 2


def test_a_job_shown_with_and_without_its_wording_variant_beside_another_job_keeps_both_addresses():
    body = ('<h2>Current openings</h2><a href="/careers/job/7001">Backend Engineer</a>'
            '<a href="/careers/job/7001">Backend Engineer - Remote</a><a href="/careers/job/7002">Account Executive</a>')
    postings = _confirm(body, ["Backend Engineer", "Account Executive"])
    assert {p.title: p.url for p in postings} == {"Backend Engineer": "https://acme.com/careers/job/7001",
                                                  "Account Executive": "https://acme.com/careers/job/7002"}


def test_a_structured_job_without_an_address_keeps_its_place_and_the_listing_entry():
    ld = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Backend Engineer",'
          '"hiringOrganization":{"name":"Acme"},"jobLocation":{"address":{"addressLocality":"Lisbon","addressCountry":"PT"}}}</script>')
    [posting] = _confirm(ld, ["Backend Engineer"])
    assert posting.external_id.startswith("entry:") and posting.url == "https://acme.com/team/join"
    assert posting.location and posting.location.startswith("Lisbon")


def test_a_structured_record_of_another_employer_lends_no_address():
    ld = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Backend Engineer",'
          '"url":"https://acme.com/careers/job/7001","hiringOrganization":{"name":"Rival Staffing"}}</script>')
    [posting] = _confirm(ld, ["Backend Engineer"])
    # the company's own page still shows the role research reported, as the listing entry it always was
    assert posting.external_id.startswith("entry:") and posting.url == "https://acme.com/team/join"


# --------------------------------------------------------------------------
# 2. careers pages off the apex and pages detection already read
# --------------------------------------------------------------------------

SUBDOMAIN_PAGE = ('<html><h2>Open positions</h2>'
                  '<a href="https://careers.acme.com/jobs/1234-backend-engineer">Backend Engineer</a></html>')


def test_a_careers_site_on_a_careers_subdomain_is_read_when_the_apex_has_none():
    web = Web(pages={"https://careers.acme.com": (200, SUBDOMAIN_PAGE),
                     "https://careers.acme.com/jobs/1234-backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company(), None))

    [posting] = counted(result)
    assert posting.url == "https://careers.acme.com/jobs/1234-backend-engineer"
    assert result.outcome == OUTCOME_CAREERS and result.hiring_signal == "confirmed"


def test_a_jobs_subdomain_works_the_same_for_another_company():
    web = Web(pages={"https://jobs.globex.io": (200, SUBDOMAIN_PAGE.replace("careers.acme.com", "jobs.globex.io")),
                     "https://jobs.globex.io/jobs/1234-backend-engineer": job_page("Backend Engineer")})
    result = run(discover_jobs(web, company("globex.io", "Globex"), None))
    assert [p.url for p in counted(result)] == ["https://jobs.globex.io/jobs/1234-backend-engineer"]


def test_a_company_whose_usual_pages_answer_never_has_the_subdomains_asked():
    page = '<html><h2>Open positions</h2><a href="/careers/job/8484113">Backend Engineer</a></html>'
    web = Web(pages={"https://acme.com/careers": (200, page), "https://acme.com/careers/job/8484113": job_page("Backend Engineer")})
    run(discover_jobs(web, company(), None))
    assert not any("careers.acme.com" in url or "jobs.acme.com" in url for url in web.requested)


def test_a_guessed_subdomain_that_does_not_answer_is_not_a_source_that_could_not_be_read():
    for status in (0, 403, 404, 503):
        web = Web(pages={"https://careers.acme.com": (status, ""), "https://jobs.acme.com": (status, "")})
        result = run(discover_jobs(web, company(), None))
        assert result.ledger["inaccessible"] == 0, status
        assert "source_unreadable" not in result.ledger["causes"], status


def test_a_catch_all_subdomain_changes_no_outcome_signal_or_count():
    """A host that answers for any name (a parked page, the home page with another nonce) is no source
    that says the company has no jobs."""
    def outcome(web):
        result = run(discover_jobs(web, company(), None))
        return result.outcome, result.hiring_signal, len(counted(result)), result.ledger["inaccessible"]

    nothing = outcome(Web())
    catch_all = outcome(Web(pages={"https://careers.acme.com": (200, "<html><body><h1>Acme</h1><p>Welcome 7f3a</p></body></html>"),
                                   "https://jobs.acme.com": (200, "<html><body><h1>Acme</h1><p>Welcome 91bc</p></body></html>")}))
    assert catch_all == nothing
    assert catch_all[1] != "none" and catch_all[0] == OUTCOME_INCOMPLETE


def test_a_guessed_subdomain_of_another_company_is_never_read_for_this_one():
    web = Web(pages={"https://careers.rival.com": (200, SUBDOMAIN_PAGE)})
    run(discover_jobs(web, company("acme.com", "Acme"), None))
    assert not any("rival.com" in url for url in web.requested)
    assert not any(url.startswith("https://careers.acme.com.") for url in web.requested)


def test_a_page_detection_read_is_read_again_for_its_jobs():
    pages = {"https://hiring.acme.com/openings": (200, SUBDOMAIN_PAGE.replace("careers.acme.com", "hiring.acme.com")),
             "https://hiring.acme.com/jobs/1234-backend-engineer": job_page("Backend Engineer")}
    log = diagnostics.Log(pages=[{"step": "careers_scan", "url": "https://hiring.acme.com/openings", "status": 200}])
    with diagnostics.recording(log):
        result = run(discover_jobs(Web(pages=pages), company(), None))
    assert [p.url for p in counted(result)] == ["https://hiring.acme.com/jobs/1234-backend-engineer"]


def test_a_stored_detection_record_is_used_the_same_way():
    pages = {"https://careers.initech.co.uk/jobs": (200, SUBDOMAIN_PAGE.replace("careers.acme.com", "careers.initech.co.uk")),
             "https://careers.initech.co.uk/jobs/1234-backend-engineer": job_page("Backend Engineer")}
    co = company("initech.co.uk", "Initech")
    co.research_outcomes = {"_ats_detection": {"pages": [
        {"url": "https://careers.initech.co.uk/jobs", "status": 200},
        {"url": "https://initech.co.uk/careers", "status": 404}]}}
    result = run(discover_jobs(Web(pages=pages), co, None))
    assert len(counted(result)) == 1


def test_a_page_that_is_not_the_companys_is_never_fetched_even_when_detection_listed_it():
    web = Web(pages={"https://careers.rival.com/jobs": (200, SUBDOMAIN_PAGE)})
    log = diagnostics.Log(pages=[{"step": "careers_scan", "url": "https://careers.rival.com/jobs", "status": 200},
                                 {"step": "careers_scan", "url": "https://acme.com.evil.io/jobs", "status": 200}])
    with diagnostics.recording(log):
        result = run(discover_jobs(web, company(), None))
    assert "https://careers.rival.com/jobs" not in web.requested
    assert "https://acme.com.evil.io/jobs" not in web.requested
    assert counted(result) == []


def test_pages_detection_read_are_capped_and_repeats_are_left_out():
    log = diagnostics.Log(pages=[
        {"url": f"https://careers.acme.com/p{i}", "status": 200} for i in range(8)
    ] + [{"url": "https://careers.acme.com/dup", "status": 200, "same_as": "https://careers.acme.com/p0"},
         {"url": "https://careers.acme.com/gone", "status": 404}])
    with diagnostics.recording(log):
        assert diagnostics.read_pages(None)[:2] == ["https://careers.acme.com/p0", "https://careers.acme.com/p1"]
        assert "https://careers.acme.com/dup" not in diagnostics.read_pages(None)
        assert "https://careers.acme.com/gone" not in diagnostics.read_pages(None)
    web = Web()
    with diagnostics.recording(log):
        run(discover_jobs(web, company(), None))
    assert sum(1 for url in web.requested if url.startswith("https://careers.acme.com/p")) == 3


# --------------------------------------------------------------------------
# 3. where a job is
# --------------------------------------------------------------------------

def _page(after_title: str, title: str = "Backend Engineer") -> str:
    return f"<html><body><nav>Home</nav><h1>{title}</h1>{after_title}<p>What you will do.</p><a href='#a'>Apply now</a></body></html>"


@pytest.mark.parametrize("after,expected", [
    ("<div><span>Vietnam</span> · <span>Full-time</span> · Posted this week</div>", "Vietnam"),
    ("<p>United States · Full-time</p>", "United States"),
    ("<p>Remote | Contract</p>", "Remote"),
    ("<p>São Paulo, Brazil • Part-time</p>", "São Paulo, Brazil"),
    ("<p>Austin, TX · Hybrid · Full-time</p>", "Austin, TX (Hybrid)"),
    ("<p>Remote · Lisbon, Portugal · Full-time</p>", "Lisbon, Portugal (Remote)"),
    ("<ul><li>Location: Berlin, Germany</li><li>Team: Platform</li></ul>", "Berlin, Germany"),
    ("<dl><dt>Location</dt><dd>Toronto, Canada</dd></dl>", "Toronto, Canada"),
    ("<p>Location: Austin, TX</p><p>Austin, TX · Full-time</p>", "Austin, TX"),
    ("<p>Location: London, UK</p><p>Location: Dublin, Ireland</p>", "London, UK; Dublin, Ireland"),
])
def test_a_location_the_page_states_next_to_the_title_is_read(after, expected):
    assert read_detail_page(_page(after), "Backend Engineer").location == expected


@pytest.mark.parametrize("after", [
    "<p>Engineering · Austin · Full-time</p>",                       # a department beside the place: which is it?
    "<p>Posted this week · Full-time</p>",
    "<p>We are a fast growing company that builds tools. Full-time</p>",
    "<p>Location: Austin, TX</p><p>Denver, CO · Full-time</p>",     # two readings that disagree
    "<p>Competitive salary · Full-time</p>",
    "<p>Software Engineer · Full-time</p>",                          # a job title, not a place
    "<p>Our offices are in many cities and we are hiring in all of them.</p>",
    "",
])
def test_an_ambiguous_or_missing_location_is_never_guessed(after):
    assert read_detail_page(_page(after), "Backend Engineer").location is None


@pytest.mark.parametrize("after", [
    # a department, a team, a level or a stage printed where a place would be
    "<p>Engineering · Full-time</p>",
    "<p>Sales | Full-time</p>",
    "<p>Customer Success · Contract</p>",
    "<p>Platform Team · Full-time</p>",
    "<p>Series B · Full-time</p>",
    "<p>Data · Full-time</p>",
    "<p>Level 5 · Full-time</p>",
    "<p>Senior · Full-time</p>",
    "<p>Staff · Full-time</p>",
    "<p>Marketing · Part-time</p>",
    "<p>People Operations · Full-time</p>",
    "<p>Team Alpha · Full-time</p>",
    "<p>Product · Remote · Full-time</p>",            # a department beside a work mode: which is the place?
    # a label with something that is no place under it
    "<dl><dt>Location</dt><dd>Engineering</dd></dl>",
    "<p>Location: Senior Platform Team</p>",
    "<p>Location: Level 3</p>",
    # a city or region with nothing to place it, and regions that are not a country or state
    "<p>Austin · Full-time</p>",
    "<p>Americas · Full-time</p>",
    "<p>EMEA · Full-time</p>",
    "<p>Worldwide · Full-time</p>",
    "<p>Engineering, Sales · Full-time</p>",           # a comma list that ends in no country or state
    "<p>Engineering, TX · Full-time</p>",              # ends in a state, but names a department
    "<p>Burkina · Full-time</p>",                       # half of a two-word country is no country
    "<p>Faso · Full-time</p>",
])
def test_a_department_team_level_or_unplaced_name_is_never_stored_as_a_location(after):
    assert read_detail_page(_page(after), "Backend Engineer").location is None


@pytest.mark.parametrize("after,expected", [
    ("<p>Vietnam · Full-time</p>", "Vietnam"),
    ("<p>India | Contract</p>", "India"),
    ("<p>Texas · Full-time</p>", "Texas"),
    ("<p>New Zealand · Full-time</p>", "New Zealand"),
    ("<p>Türkiye · Full-time</p>", "Türkiye"),
    ("<p>Remote · Full-time</p>", "Remote"),
    ("<p>Austin, TX · Full-time</p>", "Austin, TX"),
    ("<p>Toronto, Ontario · Full-time</p>", "Toronto, Ontario"),
    ("<p>Ho Chi Minh City, Vietnam · Full-time</p>", "Ho Chi Minh City, Vietnam"),
    ("<p>Remote, US · Full-time</p>", "Remote, US"),
    ("<p>Location: Remote - US</p>", "Remote - US"),
    ("<p>Location: Remote (Canada)</p>", "Remote (Canada)"),
    ("<p>Location: Poland</p>", "Poland"),
    ("<p>Location: Austin, TX; Lisbon, Portugal</p>", "Austin, TX; Lisbon, Portugal"),
    ("<dl><dt>Location</dt><dd>Medellín, Colombia</dd></dl>", "Medellín, Colombia"),    ("<p>Burkina Faso · Full-time</p>", "Burkina Faso"),
    ("<p>Ouagadougou, Burkina Faso · Full-time</p>", "Ouagadougou, Burkina Faso"),
])
def test_a_country_state_work_mode_or_clearly_formed_place_is_still_read(after, expected):
    assert read_detail_page(_page(after), "Backend Engineer").location == expected


def test_only_the_text_right_after_the_title_is_read_not_the_rest_of_the_page():
    page = _page("<p>Join a team that ships.</p>") + "<h3>More roles</h3><p>India · Full-time</p>"
    assert read_detail_page(page, "Backend Engineer").location is None
    assert detail_location("<p>Vietnam · Full-time</p>", 0) == "Vietnam"


def test_a_location_read_from_the_jobs_page_reaches_the_stored_posting():
    careers = '<html><h2>Open positions</h2><a href="/careers/job/8484113">Backend Engineer</a></html>'
    job = _page("<div>Vietnam · Full-time</div>")
    result = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, careers),
                                          "https://acme.com/careers/job/8484113": (200, job)}), company(), None))
    [posting] = counted(result)
    assert posting.location == "Vietnam"

    conn = Conn()
    db.upsert_postings(conn, [posting])
    [row] = conn.tables["job_postings"]
    assert row["location"] == "Vietnam"
    assert db._row_to_posting(row).location == "Vietnam"


def test_a_stated_location_feeds_regional_hiring_only_through_the_rules_it_always_had():
    def posting(location):
        return JobPosting(domain="acme.com", external_id="link:1", title="Backend Engineer", location=location,
                          source="careers_page")
    assert assessment._regions_for_posting(posting("United States")) == {"onshore"}
    assert assessment._regions_for_posting(posting("Remote - United States")) == {"onshore"}
    assert assessment._regions_for_posting(posting("Brazil")) == {"nearshore"}
    assert assessment._regions_for_posting(posting("Vietnam")) == set()           # the taxonomy is unchanged
    assert assessment._regions_for_posting(posting("Remote")) == set()
    assert assessment._regions_for_posting(posting(None)) == set()


@pytest.mark.parametrize("item,expected", [
    ({"jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}}},
     "Austin, TX, United States"),
    ({"jobLocation": [{"address": {"addressLocality": "Austin", "addressRegion": "TX"}},
                      {"address": {"addressLocality": "Lisbon", "addressCountry": "PT"}}]},
     "Austin, TX; Lisbon, PT"),
    ({"jobLocation": [{"address": {"addressLocality": "Austin"}}, {"address": {"addressLocality": "Austin"}}]}, "Austin"),
    ({"jobLocation": {"address": "Dublin, Ireland"}}, "Dublin, Ireland"),
    ({"jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": {"@type": "Country", "name": "USA"},
      "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX"}}}, "Remote - United States"),
    ({"jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": [{"name": "Canada"}, {"name": "USA"}]},
     "Remote - Canada, United States"),
    ({"jobLocationType": "TELECOMMUTE", "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX"}}},
     "Remote"),
    ({"jobLocation": {}}, None),
    ({}, None),
])
def test_structured_locations_are_kept_whole_and_a_remote_jobs_office_is_not_its_location(item, expected):
    assert _jsonld_location(item) == expected


# --------------------------------------------------------------------------
# 4. Comeet and Paycor Recruiting
# --------------------------------------------------------------------------

@pytest.mark.parametrize("html,vendor,host", [
    ('<a href="https://www.comeet.com/jobs/acme/1A.007">Jobs</a>', "Comeet", "www.comeet.com"),
    ('<iframe src="https://comeet.co/jobs/acme/2B.0C1"></iframe>', "Comeet", "comeet.co"),
    ('<script src="https://recruitingbypaycor.com/career/embed.js"></script>', "Paycor Recruiting", "recruitingbypaycor.com"),
    ('<a href="https://recruitingbypaycor.com/career/CareerHome.action?clientId=abc123">Jobs</a>',
     "Paycor Recruiting", "recruitingbypaycor.com"),
])
def test_comeet_and_paycor_recruiting_are_recognised_by_an_address_the_page_carries(html, vendor, host):
    assert diagnostics.vendor_hints(html) == [{"vendor": vendor, "host": host}]


@pytest.mark.parametrize("html", [
    "<p>We hire through Comeet and Paycor Recruiting. See recruitingbypaycor.com or comeet.com</p>",
    '<a href="https://notcomeet.com/jobs">x</a>',
    '<a href="https://comeet.com.evil.io/jobs/acme">x</a>',
])
def test_a_vendor_named_in_prose_or_a_lookalike_address_is_not_a_hint(html):
    assert diagnostics.vendor_hints(html) == []


@pytest.mark.parametrize("url,scope", [
    ("https://www.comeet.com/jobs/acme/1A.007", "www.comeet.com/acme"),
    ("https://www.comeet.com/jobs/globex/9Z.100", "www.comeet.com/globex"),
    ("https://recruitingbypaycor.com/career/CareerHome.action?clientId=abc123", "recruitingbypaycor.com?abc123"),
    ("https://recruitingbypaycor.com/career/JobIntroduction.action?clientId=xyz9&id=55&source=", "recruitingbypaycor.com?xyz9"),
])
def test_each_tenant_of_a_hosted_board_is_its_own_scope(url, scope):
    assert is_external_board_host(url) and board_scope(url) == scope


@pytest.mark.parametrize("url", [
    "https://www.comeet.com/", "https://www.comeet.com/pricing", "https://www.comeet.com/jobs",
    "https://recruitingbypaycor.com/", "https://www.paycor.com/products",
])
def test_a_vendors_own_pages_name_no_company(url):
    assert not is_external_board_host(url)


def test_linking_one_tenant_does_not_make_another_tenant_the_companys():
    owner = _Owner("acme.com")
    owner.linked.add(board_scope("https://www.comeet.com/jobs/acme/1A.007"))
    assert owner.owns("https://www.comeet.com/jobs/acme/2B.222")
    assert not owner.owns("https://www.comeet.com/jobs/globex/1A.007")
    owner.linked.add(board_scope("https://recruitingbypaycor.com/career/CareerHome.action?clientId=abc"))
    assert owner.owns("https://recruitingbypaycor.com/career/JobIntroduction.action?clientId=abc&id=7")
    assert not owner.owns("https://recruitingbypaycor.com/career/JobIntroduction.action?clientId=other&id=7")


def test_seeing_a_vendor_makes_no_ats_no_candidate_and_no_openings():
    for link in ("https://recruitingbypaycor.com/career/CareerHome.action?clientId=abc",
                 "https://www.comeet.com/jobs/acme/1A.007"):
        pages = {"https://acme.com/careers": (200, f'<html><a href="{link}">Open roles</a></html>')}
        with diagnostics.recording() as log:
            found = run(ats.detect(Web(pages=pages), "acme.com", name="Acme"))
        assert found is None                                            # no adapter: nothing is detected
        record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
        assert record["ats_vendor_hint"]["vendor"] in ("Comeet", "Paycor Recruiting")
        assert "ats_candidate" not in record and record["board_detected"] is False


def test_a_linked_vendor_board_that_shows_no_openings_is_not_a_confirmed_empty_board_or_a_count():
    link = "https://recruitingbypaycor.com/career/CareerHome.action?clientId=abc"
    pages = {"https://acme.com/careers": (200, f'<html><h1>Careers</h1><a href="{link}">See openings</a></html>'),
             link: (200, "<html><div id='app'></div><script src='/bundle.js'></script></html>")}
    co = with_open_roles(company(), ["Backend Engineer"], "https://www.indeed.com/cmp/Acme")
    result = run(discover_jobs(Web(pages=pages), co, None))

    assert counted(result) == []
    assert result.ats_provider is None and result.hiring_signal == "unknown"
    assert result.outcome == OUTCOME_INCOMPLETE and result.verified_by == {}


def test_a_vendor_board_the_company_links_counts_openings_only_through_the_rules_every_hosted_board_has():
    link = "https://www.comeet.com/jobs/acme/1A.007"
    ld = """<script type="application/ld+json">{"@type":"JobPosting","title":"Backend Engineer",
      "hiringOrganization":{"name":"Acme"},"url":"https://www.comeet.com/jobs/acme/1A.007/backend-engineer/11.222"}</script>"""
    other = ld.replace("Acme", "Globex").replace("/acme/", "/globex/")
    pages = {"https://acme.com/careers": (200, f'<html><h1>Careers</h1><a href="{link}">Our openings</a></html>'),
             link: (200, f"<html>{ld}</html>")}
    result = run(discover_jobs(Web(pages=pages), company(), None))
    assert [p.title for p in counted(result)] == ["Backend Engineer"]
    assert counted(result)[0].ats_provider is None and counted(result)[0].source == "careers_page"

    # The same board's page naming another employer is not this company's opening.
    pages[link] = (200, f"<html>{other}</html>")
    assert counted(run(discover_jobs(Web(pages=pages), company(), None))) == []
