"""Website research and job-board discovery: rebrands, page selection,
extraction, careers boards and blocked sites. Offline; every name is made up."""

import asyncio

import pytest

from csg import aliases, ats, parent_board, recovery
from csg.discovery import page_selection, site_extractors, site_profile
from csg.jobs_discovery import discover_jobs
from csg.models import Company


def run(coro):
    return asyncio.run(coro)


def people(html, *, team_page=False):
    return [(n, t) for n, t, _ in site_extractors.people_in_sections(html, team_page=team_page)]


# --- leadership ---------------------------------------------------------------------------

ABOUT_WITH_LEADERS = """<html><body>
<div class="quote">"We could not work without it."</div><div>Pat Quote</div><div>CEO</div>
<h2>Our <span>leadership</span></h2>
<img alt="x"><h4>Maria Van Dorn</h4><p>General Manager and Cofounder</p>
<h4>Raul Ortega Jr.</h4><p>CEO</p>
<h4>Haibei (Happy) Chen</h4><p>Chief Product &amp; Technology Officer</p>
<h4>Yan-David Erlind</h4><div>VP of Product</div>
<h4>Paaras Nair</h4><p>Chief Human Resources Officer</p>
<h2>Widgets Advisors</h2>
<h4>Richard Adviser</h4><p>Senior Advisor, Risk</p>
<h4>Dana Outside</h4><p>Managing Partner</p>
</body></html>"""


def test_every_leader_under_a_leadership_heading_is_read():
    assert people(ABOUT_WITH_LEADERS) == [
        ("Maria Van Dorn", "General Manager and Cofounder"),
        ("Raul Ortega Jr.", "CEO"),
        ("Haibei (Happy) Chen", "Chief Product & Technology Officer"),
        ("Yan-David Erlind", "VP of Product"),
        ("Paaras Nair", "Chief Human Resources Officer"),
    ]


def test_quoted_customers_and_advisors_are_not_leaders():
    names = [name for name, _ in people(ABOUT_WITH_LEADERS)]
    assert not {"Pat Quote", "Richard Adviser", "Dana Outside"} & set(names)


def test_without_a_leadership_heading_an_ordinary_page_yields_nobody():
    html = "<html><body><h2>What customers say</h2><div>Sam Buyer</div><div>CEO</div></body></html>"
    assert people(html) == []


def test_a_job_title_is_never_read_as_a_name():
    html = "<html><body><h1>Our team</h1><div>Senior Designer</div><div>Principal Product Designer</div></body></html>"
    assert people(html, team_page=True) == []
    assert not site_profile._is_person_name("Senior Designer")


def test_name_and_title_on_one_line():
    html = "<html><body><h2>Leadership team</h2><li>Jo Rivera, Chief Financial Officer</li></body></html>"
    assert people(html) == [("Jo Rivera", "Chief Financial Officer")]


@pytest.mark.parametrize("title", [
    "Principal Product Designer",
    "A Fractional CTO from our team will lead your product's technical direction and help you",
])
def test_individual_jobs_and_sentences_are_not_leadership_titles(title):
    assert site_profile._leadership_title_is_invalid(title, Company(domain="acme.com", name="Acme"))
    assert not site_profile._is_person_name("Fractional CTO")


def test_a_page_that_prints_titles_above_names_pairs_them_correctly():
    html = ("<html><body><h2>Meet our leadership team</h2>"
            "<p>CEO and Cofounder</p><h3>Sam Okafor</h3><button>Learn more</button>"
            "<p>Cofounder</p><h3>Ash Partnerson</h3><button>Learn more</button></body></html>")
    assert people(html, team_page=True) == [("Sam Okafor", "CEO and Cofounder"), ("Ash Partnerson", "Cofounder")]
    company = Company(domain="acme.com", name="Acme")
    page_ = site_profile.FetchedPage(url="https://acme.com/leadership", status=200, body=html)
    found = {f.value["name"]: f.value["title"]
             for f in site_profile.extract_facts(company, "acme.com", [page_], has_home=False)
             if f.field == "leadership"}
    assert found == {"Sam Okafor": "CEO and Cofounder", "Ash Partnerson": "Cofounder"}


def test_titles_above_names_without_anything_between_them():
    html = ("<html><body><h1>Leadership</h1><p>Chief Executive Officer</p><h3>Ann Lee</h3>"
            "<p>Chief Financial Officer</p><h3>Bo Chan</h3><p>Chief Technology Officer</p><h3>Cy Diaz</h3></body></html>")
    assert people(html, team_page=True) == [
        ("Ann Lee", "Chief Executive Officer"), ("Bo Chan", "Chief Financial Officer"),
        ("Cy Diaz", "Chief Technology Officer")]


def test_one_title_followed_by_a_name_is_not_a_page_layout():
    html = ("<html><body><h1>Our team</h1><p>Scientific Director</p><h3>Martin Example</h3>"
            "<p>A researcher who advises the company.</p></body></html>")
    assert people(html, team_page=True) == []


def test_a_product_directory_is_not_a_leadership_page():
    html = ("<html><head><title>Contact Management apps</title></head><body><h1>Contact Management</h1>"
            "<div>Acme Tools</div><h2>Partner Offers</h2><span>Acme Partner Deals</span></body></html>")
    company = Company(domain="acme.com", name="Acme")
    page_ = site_profile.FetchedPage(url="https://acme.com/apps/categories/contacts", status=200, body=html)
    facts = site_profile.extract_facts(company, "acme.com", [page_], has_home=False)
    assert [f for f in facts if f.field == "leadership"] == []


def test_a_blog_about_founders_is_not_the_team_page():
    company = Company(domain="acme.com", name="Acme")
    page = site_profile.FetchedPage(
        url="https://acme.com/blog/topics/founders", status=200,
        body="<html><body><h1>Founders</h1><div>Some Guest</div><div>Founder</div></body></html>")
    assert site_profile._people_from_sections([page], company) == []
    assert site_profile._page_kind(page.url) != "team"


# --- places, owner, founding year ---------------------------------------------------------

def test_a_labelled_headquarters_is_read():
    value, _ = site_extractors.headquarters_statement("<p>Headquarters: San Francisco, CA</p>", ("Acme",))
    assert value == {"city": "San Francisco", "state": "CA"}
    value, _ = site_extractors.headquarters_statement("<p>We are headquartered in Dublin, Ireland.</p>", ("Acme",))
    assert value == {"city": "Dublin", "country": "Ireland"}


def test_a_regional_office_is_not_the_headquarters():
    html = "<p>In 2022, Acme expanded with its first overseas headquarters in London, England.</p>"
    assert site_extractors.headquarters_statement(html, ("Acme",)) is None


def test_a_store_page_address_is_not_the_headquarters():
    store = "<html><body><address>12 Main St, Bentonville, AR</address></body></html>"
    structured = ('<script type="application/ld+json">{"@type": "Organization", "address": '
                  '{"addressLocality": "Bentonville", "addressRegion": "AR"}}</script>')
    pages = [site_profile.FetchedPage(url=f"https://acme.com{path}", status=200, body=body)
             for path in ("/locations", "/locations/12th-street") for body in (store, structured)]
    assert site_profile._extract_headquarters(pages) is None


def test_offices_listed_under_a_heading():
    html = ("<p>We're remote-first with offices in:</p><h3>San Francisco, USA</h3><h3>Sydney, Australia</h3>"
            "<h3>London, England</h3><div>Explore open roles</div>")
    places, _ = site_extractors.office_list(html)
    assert [p["addressLocality"] for p in places] == ["San Francisco", "Sydney", "London"]


def test_the_owner_and_founding_year_are_read_from_the_companys_words():
    html = ("<p>In May 2025, <a>Acme Labs was acquired by BigCloud</a>.</p>"
            "<p>Acme Labs was founded by Ann Lee and Bo Chan in 2017.</p>")
    assert site_extractors.parent_statement(html, ("Acme Labs",))[0] == "BigCloud"
    assert site_extractors.founded_statement(html, ("Acme Labs",))[0] == 2017


def test_the_companys_own_acquisitions_do_not_make_it_a_subsidiary():
    html = "<p>Last year Acme acquired Tinyco to expand its platform.</p>"
    assert site_extractors.parent_statement(html, ("Acme",)) is None


# --- page selection -----------------------------------------------------------------------

def choose(urls, home="https://acme.com/"):
    candidates = [(site_profile._page_kind(u), u) for u in urls if site_profile._page_kind(u)]
    return [u for _, u in page_selection.choose(
        candidates, home_url=home, kind_segments=site_profile._PAGE_KIND_SEGMENTS)]


def test_translated_copies_are_not_fetched():
    urls = ["https://acme.com/about", "https://acme.com/de/about", "https://acme.com/ja/about",
            "https://acme.com/ko/contact", "https://acme.com/contact"]
    assert sorted(choose(urls)) == ["https://acme.com/about", "https://acme.com/contact"]


def test_a_site_that_is_in_another_language_is_still_read():
    assert choose(["https://acme.com/de/about"], home="https://acme.com/de/") == ["https://acme.com/de/about"]


def test_job_adverts_are_left_to_job_discovery():
    urls = ["https://acme.com/careers", "https://acme.com/careers/4282118005",
            "https://acme.com/careers/senior-data-engineer"]
    assert choose(urls) == ["https://acme.com/careers"]


def test_one_section_cannot_fill_the_crawl():
    stores = [f"https://acme.com/locations/store-{n}th-main" for n in range(40)]
    legal = [f"https://acme.com/legal/agreement-{c}" for c in "abcdefghij"]
    chosen = choose([*stores, *legal, "https://acme.com/about", "https://acme.com/about/leadership"])
    assert len([u for u in chosen if "/locations/" in u]) <= 4
    assert len([u for u in chosen if "/legal/" in u]) <= 4
    assert chosen[0] == "https://acme.com/about/leadership"      # who runs it comes first


def test_appointment_announcements_are_chosen_as_news():
    url = "https://acme.com/blog/acme-appoints-new-chief-financial-officer"
    assert site_profile._page_kind(url) == "news"
    assert site_profile._page_kind("https://acme.com/blog/ten-tips-for-teams") is None


def test_translated_parts_of_a_sitemap_are_skipped():
    parts = ["https://acme.com/post-sitemap.xml", "https://acme.com/de/page-sitemap.xml",
             "https://acme.com/page-sitemap.xml", "https://acme.com/sitemap-ja.xml"]
    assert page_selection.order_child_sitemaps(parts) == [
        "https://acme.com/page-sitemap.xml", "https://acme.com/post-sitemap.xml"]


# --- rebrands -----------------------------------------------------------------------------

def page(url, body, *, redirects=()):
    return site_profile.FetchedPage(url=url, status=200, body=body, redirects=redirects)


def moved(status=301, target="https://newbrand.ai/"):
    return ((status, "https://oldname.com", target),)


class Sites:
    """The identity check's fetcher: a URL answers with the page given for it."""

    def __init__(self, pages):
        self.pages = pages

    async def fetch(self, url, **kw):
        return self.pages.get(url, site_profile.FetchedPage(url=url, status=404))


def resolve(home, extra=None):
    company = Company(domain="oldname.com", name="Oldname")
    found = run(aliases.resolve_identity(company, Sites({"https://oldname.com": home, **(extra or {})})))
    return company, found


def test_a_permanent_move_that_states_the_new_name_is_followed(enable_identity_resolution):
    body = "<title>Newbrand</title><p>Newbrand (formerly Oldname) is a risk platform.</p>"
    company, found = resolve(page("https://newbrand.ai/", body, redirects=moved()))
    assert found == ["newbrand.ai"]
    record = company.research_outcomes["_identity"]
    assert record["rebrand"]["new_name"] == "Newbrand" and "formerly Oldname" in record["rebrand"]["statement"]


def test_the_statement_may_be_on_the_new_sites_about_page(enable_identity_resolution):
    home = page("https://newbrand.ai/", "<title>Newbrand</title>", redirects=moved())
    about = page("https://newbrand.ai/about", "<p>In March 2026, Oldname became Newbrand.</p>")
    assert resolve(home, {"https://newbrand.ai/about": about})[1] == ["newbrand.ai"]


@pytest.mark.parametrize("body, redirects, final", [
    # a temporary redirect
    ("Newbrand, formerly Oldname", ((302, "https://oldname.com", "https://newbrand.ai/"),), "https://newbrand.ai/"),
    # a page inside a bigger organisation's site
    ("Newbrand, formerly Oldname", moved(), "https://newbrand.ai/products/oldname"),
    # an acquisition, however it is worded
    ("Oldname is now part of Newbrand", moved(), "https://newbrand.ai/"),
    ("Newbrand acquired Oldname. Newbrand (formerly Oldname teams)", moved(), "https://newbrand.ai/"),
    # nothing says the two are the same company
    ("Welcome to Newbrand", moved(), "https://newbrand.ai/"),
])
def test_other_redirects_are_not_the_same_company(enable_identity_resolution, body, redirects, final):
    assert resolve(page(final, f"<p>{body}</p>", redirects=redirects))[1] == []


def test_a_company_checked_under_the_older_rule_is_checked_again(enable_identity_resolution):
    company = Company(domain="oldname.com", name="Oldname", research_outcomes={
        "_identity": {"aliases": [], "checked_at": "2026-12-01T00:00:00+00:00"}})
    home = page("https://newbrand.ai/", "<p>Newbrand, formerly Oldname</p>", redirects=moved())
    assert run(aliases.resolve_identity(company, Sites({"https://oldname.com": home}))) == ["newbrand.ai"]


# --- applying what the site says ----------------------------------------------------------

def site_fact(name, title):
    return site_profile.SiteFact(field="leadership", value={"name": name, "title": title},
                                 url="https://acme.com/team", excerpt=f"{name}\n{title}")


def model_person(name, title):
    return {"field": "leadership", "claim": {"name": name, "title": title}, "evidence_key": f"m-{name}",
            "source_url": "https://news.example/x", "verification_method": "model_reported"}


def shown(company):
    found = {}
    for item in company.research_evidence:
        if item.get("field") == "leadership":
            claim = item["claim"].get("leadership", item["claim"])
            found[claim["name"]] = claim["title"]
    return found


def test_the_companys_page_adds_leaders_to_those_research_already_found():
    company = Company(domain="acme.com", name="Acme", research_evidence=[model_person("Ann Lee", "CEO")])
    company.research_outcomes["leadership"] = {"status": "accepted_and_mapped", "verification": "grounded",
                                               "evidence_keys": ["m-Ann Lee"]}
    site_profile._apply_facts(company, [site_fact("Bo Chan", "CFO"), site_fact("Cy Diaz", "CTO")],
                              retrieved_at="2026-12-10T00:00:00+00:00")
    assert shown(company) == {"Ann Lee": "CEO", "Bo Chan": "CFO", "Cy Diaz": "CTO"}
    outcome = company.research_outcomes["leadership"]
    assert outcome["verification"] == "grounded" and len(outcome["evidence_keys"]) == 3


def test_a_current_title_on_the_companys_page_replaces_an_old_one_and_keeps_the_history():
    company = Company(domain="acme.com", name="Acme", research_evidence=[model_person("Ann Lee", "CEO")])
    company.research_outcomes["leadership"] = {"status": "accepted_and_mapped", "evidence_keys": ["m-Ann Lee"]}
    site_profile._apply_facts(company, [site_fact("Ann Lee", "General Manager")],
                              retrieved_at="2026-12-10T00:00:00+00:00")
    assert shown(company) == {"Ann Lee": "General Manager"}
    assert company.research_outcomes["leadership"]["superseded_people"][0]["claim"]["title"] == "CEO"


def test_a_held_back_name_becomes_a_leader_only_when_the_company_lists_it():
    held = [model_person("Bo Chan", "CFO"), model_person("Gone Person", "CTO")]
    company = Company(domain="acme.com", name="Acme", research_evidence=[model_person("Ann Lee", "CEO")])
    company.research_outcomes["leadership"] = {"status": "accepted_and_mapped", "unconfirmed_people": held}
    site_profile._apply_facts(company, [site_fact("Bo Chan", "Chief Financial Officer")],
                              retrieved_at="2026-12-10T00:00:00+00:00")
    assert set(shown(company)) == {"Ann Lee", "Bo Chan"}
    outcome = company.research_outcomes["leadership"]
    assert outcome["confirmed_by_site"] == ["Bo Chan"]
    assert [i["claim"]["name"] for i in outcome["unconfirmed_people"]] == ["Gone Person"]
    recovery.drop_confirmed_unconfirmed(company)                   # running it again changes nothing
    assert outcome == company.research_outcomes["leadership"]


# --- a walled home page -------------------------------------------------------------------

class Walled:
    def __init__(self, open_pages):
        self.open_pages = open_pages

    async def fetch(self, url, **kw):
        if url in self.open_pages:
            return site_profile.FetchedPage(url=url, status=200, body=self.open_pages[url])
        if url.endswith("/robots.txt") or url.endswith(".xml"):
            return site_profile.FetchedPage(url=url, status=404)
        return site_profile.FetchedPage(url=url, status=403, body="Just a moment...")


def test_pages_the_wall_does_not_cover_are_found_through_the_sitemap_and_read(enable_official_site_profile):
    fetcher = Walled({
        "https://acme.com/sitemap.xml":
            "<urlset><url><loc>https://acme.com/company/leadership</loc></url></urlset>",
        "https://acme.com/company/leadership":
            "<html><body><h1>Leadership</h1><h3>Ann Lee</h3><p>CEO</p></body></html>",
    })
    company = Company(domain="acme.com", name="Acme")
    read = run(site_profile.read_site(company, fetcher=fetcher))
    assert read.metadata["status"] == "challenged"
    assert "https://acme.com/company/leadership" in [p.url for p in read.pages]
    profile = run(site_profile.profile_official_site(company, fetcher=fetcher, site=read))
    assert profile["fields"]["leadership"] == "accepted" and shown(company) == {"Ann Lee": "CEO"}


# --- job boards ---------------------------------------------------------------------------

@pytest.mark.parametrize("html, expected", [
    ('<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>', ("greenhouse", "acme")),
    ('{"url":"https:\\/\\/jobs.ashbyhq.com\\/acme"}', ("ashby", "acme")),
    ('{"url":"https:\\u002F\\u002Fjobs.lever.co\\u002Facme"}', ("lever", "acme")),
    ('fetch("https://boards-api.greenhouse.io/v1/boards/acme/jobs")', ("greenhouse", "acme")),
])
def test_boards_written_into_page_scripts_are_recognised(html, expected):
    assert expected in ats.board_links(html)


class Web:
    """A fetcher for job discovery: pages by URL, board APIs by URL."""

    def __init__(self, pages=None, jsons=None):
        self.pages, self.jsons = pages or {}, jsons or {}

    async def get_page(self, url):
        status, body = self.pages.get(url, (404, ""))
        return status, body, url

    async def get(self, url):
        return (await self.get_page(url))[:2]

    async def get_json(self, url):
        return self.jsons.get(url, (404, None))

    async def post_json(self, url, body):
        return 404, None


def greenhouse_board(token, *titles):
    jobs = {"jobs": [{"id": n, "title": t, "absolute_url": f"https://boards.greenhouse.io/{token}/jobs/{n}"}
                     for n, t in enumerate(titles, 1)]}
    base = f"https://boards-api.greenhouse.io/v1/boards/{token}"
    return {f"{base}/jobs": (200, jobs), f"{base}/jobs?content=true": (200, jobs),
            base: (200, {"name": token})}


def test_a_board_linked_before_is_kept_when_the_site_cannot_be_read():
    company = Company(domain="acme.com", name="Acme", ats_provider="greenhouse", ats_token="acmehq",
                      ats_detected_by="careers_page")
    web = Web(jsons=greenhouse_board("acmehq", "Data Engineer"))
    assert run(ats.detect_for_company(web, company))[:3] == ("greenhouse", "acmehq", "careers_page")


def test_a_board_linked_before_that_is_now_empty_is_dropped():
    company = Company(domain="acme.com", name="Acme", ats_provider="greenhouse", ats_token="acmehq",
                      ats_detected_by="careers_page")
    assert run(ats.detect_for_company(Web(jsons=greenhouse_board("acmehq")), company)) is None


def test_a_board_linked_on_the_new_domain_of_a_renamed_company_is_found():
    company = Company(domain="oldname.com", name="Oldname",
                      research_outcomes={"_identity": {"aliases": ["newbrand.ai"]}})
    web = Web(pages={"https://newbrand.ai/careers":
                     (200, '<a href="https://boards.greenhouse.io/newbrand">Jobs</a>')},
              jsons=greenhouse_board("newbrand", "Data Engineer"))
    assert run(ats.detect_for_company(web, company))[:2] == ("greenhouse", "newbrand")


def test_a_side_sites_job_page_does_not_replace_the_main_careers_page():
    company = Company(domain="acme.com", name="Acme", careers_url="https://acme.com/careers")
    web = Web(jsons=greenhouse_board("acme", "Data Engineer"))
    found = ("greenhouse", "acme", "careers_page", "https://labs.acme.com/jobs")
    assert run(discover_jobs(web, company, found)).careers_url == "https://acme.com/careers"


def test_a_careers_page_found_on_the_site_survives_a_board_found_by_name():
    company = Company(domain="acme.com", name="Acme", careers_url="https://acme.com/join")
    web = Web(jsons=greenhouse_board("acme", "Data Engineer"))
    result = run(discover_jobs(web, company, ("greenhouse", "acme", "token_probe", None)))
    assert result.careers_url == "https://acme.com/join"


def acquired(parent="BigCloud"):
    return Company(domain="acmelabs.ai", name="Acme Labs", research_outcomes={
        "parent_company": {"status": "accepted_and_mapped", "value": parent}})


def parent_web(link="https://bigcloud.com/careers"):
    return Web(
        pages={"https://acmelabs.ai/careers": (200, f'<a href="{link}">View all roles</a>'),
               "https://bigcloud.com/careers": (200, '<a href="https://boards.greenhouse.io/bigcloud">Open</a>')},
        jsons=greenhouse_board("bigcloud", "Engineer, Acme Labs", "Datacenter Technician", "Recruiter"))


def test_only_openings_that_name_the_company_are_counted_on_its_owners_board():
    result = run(discover_jobs(parent_web(), acquired(), None))
    assert [p.title for p in result.postings] == ["Engineer, Acme Labs"]
    assert result.ats_detected_by == parent_board.DETECTED_BY and result.ats_token == "bigcloud"
    assert "1 of 3 openings name this company" in result.notes
    assert result.postings[0].raw["_csg_validation"]["parent_board_of"] == "BigCloud"


def test_another_organisations_board_is_not_used_without_a_known_parent():
    company = Company(domain="acmelabs.ai", name="Acme Labs")
    result = run(discover_jobs(parent_web(), company, None))
    assert result.postings == [] and result.ats_provider is None


def test_a_link_to_someone_other_than_the_parent_is_not_followed():
    result = run(discover_jobs(parent_web(), acquired(parent="Otherfirm"), None))
    assert result.postings == [] and result.ats_provider is None
