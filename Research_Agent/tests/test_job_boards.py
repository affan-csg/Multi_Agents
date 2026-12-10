"""Job boards: the right site, every opening or an honest count, full details, and
no guessed board counted without proof of whose it is. No network or database."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from csg import ats, consistency, coverage, db, job_intelligence, jobs_discovery, posting_validation
from csg.ats import oracle, ownership, smartrecruiters, workday
from csg.models import Company, JobPosting

HOST = "abcd.fa.us2.oraclecloud.com"
API = f"https://{HOST}/hcmRestApi/resources/latest"
NOW = datetime.now(timezone.utc)
TODAY = NOW.date().isoformat()


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture(autouse=True)
def no_redirect_lookup(monkeypatch):
    async def none(*_args):
        return []

    monkeypatch.setattr(ats, "official_aliases", none)
    monkeypatch.setattr(jobs_discovery, "official_aliases", none)


class Web:
    """Serves the pages and JSON given to it; everything else is not found."""

    def __init__(self, json_by_url=None, pages=None):
        self.json, self.pages, self.asked = json_by_url or {}, pages or {}, []

    async def get(self, url):
        self.asked.append(url)
        if url in self.pages:
            return 200, self.pages[url]
        return (200, json.dumps(self.json[url])) if url in self.json else (404, "")

    async def get_page(self, url):
        status, body = await self.get(url)
        return status, body, url

    async def get_json(self, url):
        self.asked.append(url)
        return (200, self.json[url]) if url in self.json else (404, None)

    async def post_json(self, url, body):
        return 404, None


def job(n, title="Sales Advisor", **extra):
    return {"Id": str(n), "Title": title, "PostedDate": TODAY, "PrimaryLocation": "Austin, TX, United States",
            **extra}


class Oracle(Web):
    """A host with several sites. Like the real service, a search for a site it
    does not know answers with every site's openings."""

    def __init__(self, sites, *, per_page=200, lists_sites=True, details=None, fail_after=None, pages=None):
        super().__init__(pages=pages)
        # code -> (title, name in the web address, openings)
        self.sites, self.per_page, self.lists_sites = sites, per_page, lists_sites
        self.details, self.fail_after = details or {}, fail_after

    async def get_json(self, url):
        self.asked.append(url)
        if not url.startswith(API):
            return 404, None
        if "recruitingCESites?" in url:
            if not self.lists_sites:
                return 404, None
            return 200, {"hasMore": False, "items": [
                {"SiteNumber": code, "SiteName": title, "SiteURLName": web_name}
                for code, (title, web_name, _jobs) in self.sites.items()]}
        if "recruitingCESites/" in url:
            code = url.rsplit("/", 1)[1]
            if code in self.sites:
                return 200, {"SiteNumber": code, "SiteName": self.sites[code][0]}
            return 404, None
        if "RequisitionDetails" in url:
            wanted = url.split("Id=%22")[1].split("%22")[0]
            return (200, {"items": [self.details[wanted]]}) if wanted in self.details else (404, None)
        code = url.split("siteNumber=")[1].split(",")[0]
        offset = int(url.split("offset=")[1].split(",")[0])
        limit = int(url.split("limit=")[1].split(",")[0])
        everything = [j for _t, _w, jobs in self.sites.values() for j in jobs]
        jobs = self.sites[code][2] if code in self.sites else everything
        if self.fail_after is not None and offset >= self.fail_after:
            return 503, None
        return 200, {"items": [{"TotalJobsCount": len(jobs),
                                "requisitionList": jobs[offset:offset + min(limit, self.per_page)]}]}


def two_sites(**options):
    return Oracle({
        "CX_1": ("Coherent Corp. US", None, [job(n) for n in range(30)]),
        "CX_7010": ("Coherent Corp. Singapore", "Singapore-Careers", [job(n) for n in range(100, 104)]),
    }, **options)


# --- the right site ---------------------------------------------------------------------------

@pytest.mark.parametrize("site", ["CX_7010", "cx_7010", "Singapore-Careers", "singapore-careers"])
def test_a_site_is_read_by_its_code_however_the_address_writes_it(site):
    postings = run(oracle.fetch(two_sites(), "coherent.com", f"{HOST}/{site}"))
    assert sorted(p.external_id for p in postings) == ["100", "101", "102", "103"]
    assert postings[0].url.endswith(f"/sites/{site}/job/100")


def test_a_site_the_host_does_not_have_is_refused_not_answered_with_every_site():
    web = two_sites()
    assert run(oracle.verify(web, f"{HOST}/Germany-Careers")) is False
    assert run(oracle.fetch(web, "coherent.com", f"{HOST}/Germany-Careers")) == []
    assert not any("recruitingCEJobRequisitions?" in url for url in web.asked)


def test_without_a_site_list_only_a_code_the_host_confirms_is_read():
    web = two_sites(lists_sites=False)
    assert run(oracle.verify(web, f"{HOST}/CX_7010"))
    assert not run(oracle.verify(web, f"{HOST}/Singapore-Careers"))


def test_the_ownership_check_reads_the_title_of_a_site_named_in_the_web_address():
    web = Oracle({"CX_1": ("Warby Parker", "WarbyParkerCareers", [job(1)])})
    assert run(oracle.names_company(web, f"{HOST}/WarbyParkerCareers", ["Warby Parker"]))
    assert not run(oracle.names_company(web, f"{HOST}/WarbyParkerCareers", ["Zenni Optical"]))


def test_of_several_linked_sites_the_one_naming_the_company_is_taken():
    web = Oracle({
        "CX_1002": ("Bloomingdale's", None, [job(1)]),
        "CX_1001": ("Macy's", None, [job(2)]),
    }, pages={"https://macys.com/careers":
              f'<a href="https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_1002">Bloomingdale\'s</a>'
              f'<a href="https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_1001">Macy\'s</a>'})
    assert run(ats.detect(web, "macys.com", "Macy's"))[:2] == ("oracle", f"{HOST}/CX_1001")


# --- every opening, or an honest count ---------------------------------------------------------

def big_board(count, **options):
    return Oracle({"CX_1": ("Northwind", None, [job(n) for n in range(count)])}, **options)


@pytest.mark.parametrize("count", [999, 1000, 1001, 6348])
def test_a_board_larger_than_a_thousand_is_read_in_full(count, monkeypatch):
    monkeypatch.setattr(oracle, "DETAIL_LIMIT", 0)
    postings = run(oracle.fetch(big_board(count), "northwind.com", f"{HOST}/CX_1"))
    assert len(postings) == count and postings.complete and postings.reported_total == count


@pytest.mark.parametrize("options", [{"fail_after": 400}, {}])
def test_a_board_that_cannot_be_read_to_the_end_is_reported_incomplete(options, monkeypatch):
    monkeypatch.setattr(oracle, "DETAIL_LIMIT", 0)
    if not options:
        monkeypatch.setattr(oracle, "MAX_PAGES", 2)
    company = Company(domain="northwind.com", name="Northwind")
    board = ("oracle", f"{HOST}/CX_1", "careers_page", "https://northwind.com/careers")
    result = run(jobs_discovery.discover_jobs(big_board(900, **options), company, board))
    assert len(result.postings) == 400 and "incomplete" in result.notes and "900" in result.notes
    summary = job_intelligence.build(result.postings, db.utcnow())
    assert summary["incomplete"] and summary["board_total"] == 900
    company.research_outcomes["_job_intelligence"] = summary
    shown = consistency.display_note(company, "open_roles", "Sales Advisor")
    assert shown.startswith("at least 400 open") and "the board lists 900" in shown


def test_a_complete_board_is_not_called_incomplete(monkeypatch):
    monkeypatch.setattr(oracle, "DETAIL_LIMIT", 0)
    company = Company(domain="northwind.com", name="Northwind")
    board = ("oracle", f"{HOST}/CX_1", "careers_page", None)
    result = run(jobs_discovery.discover_jobs(big_board(30), company, board))
    assert "incomplete" not in (result.notes or "")
    assert "incomplete" not in job_intelligence.build(result.postings, db.utcnow())


def test_smartrecruiters_reads_past_its_first_page():
    base = f"{smartrecruiters.BASE}/northwind/postings"
    jobs = [{"id": str(n), "name": f"Engineer {n}"} for n in range(230)]
    web = Web({
        f"{base}?limit=100": {"totalFound": 230, "content": jobs[:100]},
        f"{base}?limit=100&offset=100": {"totalFound": 230, "content": jobs[100:200]},
        f"{base}?limit=100&offset=200": {"totalFound": 230, "content": jobs[200:]},
    })
    postings = run(smartrecruiters.fetch(web, "northwind.com", "northwind"))
    assert len(postings) == 230 and postings.complete


def test_workday_says_when_it_stopped_short(monkeypatch):
    monkeypatch.setattr(workday, "MAX_PAGES", 1)
    monkeypatch.setattr(workday, "MAX_DETAIL_FETCHES", 0)

    class Board(Web):
        async def post_json(self, url, body):
            return 200, {"total": 750, "jobPostings": [
                {"externalPath": f"/job/{n}", "title": "Engineer"} for n in range(20)]}

    postings = run(workday.fetch(Board(), "northwind.com", "northwind/wd1/Careers"))
    assert not postings.complete and (postings.listed, postings.reported_total) == (20, 750)


class Table:
    """A job_postings table that, like the database API, returns 1,000 rows at most."""

    def __init__(self, rows=()):
        self.rows = {self.key(r): dict(r) for r in rows}
        self.writes: list[int] = []

    @staticmethod
    def key(row):
        return row["domain"], row["ats_provider"], row["external_id"]

    def select(self, table, order=None, limit=1000, offset=0, **_filters):
        rows = [self.rows[k] for k in sorted(self.rows)]
        return [dict(r) for r in rows[offset:offset + min(limit, 1000)]]

    def upsert(self, table, rows, on_conflict=""):
        self.writes.append(len(rows))
        self.rows.update((self.key(r), dict(r)) for r in rows)
        return rows


def row(n, **extra):
    return {"domain": "northwind.com", "ats_provider": "oracle", "external_id": f"{n:05}", "title": "Engineer",
            "first_seen": "2026-01-01T00:00:00", "posted_at": None, "raw_json": {}, "description": "", **extra}


def posting(n, **extra):
    return JobPosting(domain="northwind.com", ats_provider="oracle", external_id=f"{n:05}", title="Engineer", **extra)


def test_more_than_a_thousand_stored_openings_are_all_read_back():
    assert len(db.get_postings(Table(row(n) for n in range(2500)), "northwind.com")) == 2500


def test_a_large_board_is_saved_in_batches_without_losing_history():
    table = Table(row(n, description="Read last week.") for n in range(1500))
    db.upsert_postings(table, [posting(n) for n in range(1500)])
    assert max(table.writes) <= db.POSTING_WRITE_BATCH and sum(table.writes) == 1500
    stored = table.rows[("northwind.com", "oracle", "01400")]
    assert stored["first_seen"] == "2026-01-01T00:00:00" and stored["description"] == "Read last week."


# --- descriptions and metadata -----------------------------------------------------------------

DETAIL = {
    "Id": "1", "Category": "Optical", "JobSchedule": "Full time", "StudyLevel": "No Formal Education",
    "ExternalDescriptionStr": "<p>Fit glasses &amp; run the lab. Experience with Python helps.</p>",
    "ExternalQualificationsStr": "<ul><li>Licensed optician</li></ul>",
    "requisitionFlexFields": [{"Prompt": "Pay Scale", "Value": "$27 - $32 per hour"}],
}


def test_the_full_description_and_what_the_employer_states_are_kept():
    listed = job(1, "Licensed Optician", WorkplaceType="On-site",
                 secondaryLocations=[{"Name": "Dallas, TX, United States"}])
    web = Oracle({"CX_1": ("Northwind", None, [listed])}, details={"1": DETAIL})
    found = run(oracle.fetch(web, "northwind.com", f"{HOST}/CX_1"))[0]
    assert "Fit glasses & run the lab" in found.description and "Licensed optician" in found.description
    assert (found.department, found.employment_type) == ("Optical", "Full time")
    assert found.raw["other_locations"] == ["Dallas, TX, United States"]
    assert found.raw["employer_fields"] == {"Pay Scale": "$27 - $32 per hour"}
    assert found.raw["WorkplaceType"] == "On-site"


def test_an_opening_past_its_closing_date_is_not_counted():
    ended = (NOW - timedelta(days=1)).isoformat()
    web = Oracle({"CX_1": ("Northwind", None, [job(1)])}, details={"1": {"Id": "1", "ExternalPostedEndDate": ended}})
    found = run(oracle.fetch(web, "northwind.com", f"{HOST}/CX_1"))[0]
    assert posting_validation.activity(found).status == posting_validation.CLOSED


def test_technical_openings_get_the_descriptions_when_not_all_can_be_read(monkeypatch):
    monkeypatch.setattr(oracle, "DETAIL_LIMIT", 1)
    jobs = [job(1, "Sales Advisor"), job(2, "Data Engineer")]
    web = Oracle({"CX_1": ("Northwind", None, jobs)},
                 details={n: {"Id": n, "ExternalDescriptionStr": "Details"} for n in ("1", "2")})
    described = {p.title: bool(p.description) for p in run(oracle.fetch(web, "northwind.com", f"{HOST}/CX_1"))}
    assert described == {"Sales Advisor": False, "Data Engineer": True}


def test_descriptions_that_cannot_be_read_never_cost_the_opening():
    web = Oracle({"CX_1": ("Northwind", None, [job(n) for n in range(40)])})
    postings = run(oracle.fetch(web, "northwind.com", f"{HOST}/CX_1"))
    assert len(postings) == 40 and not any(p.description for p in postings)


# --- a guessed board counts only with proof ----------------------------------------------------

def ashby(token, website=None, description="Join us."):
    pages = {}
    if website:
        pages[f"https://jobs.ashbyhq.com/{token}"] = f'window.__appData = {{"publicWebsite":"{website}"}}'
    return Web({f"https://api.ashbyhq.com/posting-api/job-board/{token}": {"jobs": [
        {"id": "1", "title": "Platform Engineer", "descriptionPlain": description,
         "jobUrl": f"https://jobs.ashbyhq.com/{token}/1", "publishedAt": NOW.isoformat()}]}}, pages)


def bamboo(token, published, *titles):
    return Web({
        f"https://{token}.bamboohr.com/careers/list": {"result": [
            {"id": str(n), "jobOpeningName": t} for n, t in enumerate(titles, 1)]},
        f"https://{token}.bamboohr.com/careers/company-info": {"result": {"name": published}},
    })


def workable(token, published, website):
    return Web({
        f"https://apply.workable.com/api/v1/widget/accounts/{token}": {"name": published, "jobs": [
            {"shortcode": "a", "title": "Buyer", "url": f"https://apply.workable.com/{token}/j/a"}]},
        f"https://apply.workable.com/api/v1/accounts/{token}": {"name": published, "url": website},
    })


def lever(token, page):
    return Web(
        {f"https://api.lever.co/v0/postings/{token}?mode=json": [
            {"id": "1", "text": "Nurse", "hostedUrl": f"https://jobs.lever.co/{token}/1"}]},
        {f"https://jobs.lever.co/{token}": page})


def discover(web, domain, name, provider, token, found_by="token_probe"):
    return run(jobs_discovery.discover_jobs(web, Company(domain=domain, name=name), (provider, token, found_by, None)))


def counted(result):
    return [p for p in result.postings if db.is_validated_current_posting(p)]


@pytest.mark.parametrize("web,domain,name,provider,token", [
    # the board declares the company's website
    (ashby("northwind", "https://www.northwind.com/"), "northwind.com", "Northwind", "ashby", "northwind"),
    (workable("zoopla", "Zoopla", "https://www.zoopla.co.uk/"), "zoopla.co.uk", "Zoopla", "workable", "zoopla"),
    # its openings give the company's address
    (ashby("helix", description="Write to careers@helix.bio."), "helix.bio", "Helix", "ashby", "helix"),
    # its page links to the company
    (lever("fresh", '<a href="https://www.freshtable.com">Fresh Table Home Page</a>'),
     "freshtable.com", "Fresh", "lever", "fresh"),
    # it publishes the company's two-word name
    (bamboo("basdensteel", "Basden Steel", "Welder"), "basdensteel.com", "Basden Steel", "bamboohr", "basdensteel"),
])
def test_a_guessed_board_that_proves_whose_it_is_counts(web, domain, name, provider, token):
    result = discover(web, domain, name, provider, token)
    assert len(counted(result)) == 1 and result.ats_provider == provider and result.hiring_signal == "confirmed"


@pytest.mark.parametrize("web,domain,name,provider,token", [
    # one common word proves nothing
    (bamboo("coherent", "Coherent", "Opportunities @ Coherent"), "coherent.com", "Coherent", "bamboohr", "coherent"),
    # the account declares somebody else's website
    (workable("macys", "Macy's", "http://macys1.com"), "macys.com", "Macy's", "workable", "macys"),
    (ashby("scale", "https://scale.dental/"), "scale.com", "Scale AI", "ashby", "scale"),
    # another domain that merely ends the same way
    (ashby("scale", description="See grayscale.com for details."), "scale.com", "Scale AI", "ashby", "scale"),
    # nothing at all
    (lever("fresh", "<p>Jobs</p>"), "freshtable.com", "Fresh", "lever", "fresh"),
])
def test_an_unrelated_or_unproven_board_adds_no_openings(web, domain, name, provider, token):
    result = discover(web, domain, name, provider, token)
    assert result.postings == [] and result.ats_provider is None and result.hiring_signal == "unknown"
    assert "nothing shows it is this company's" in result.notes


def test_a_board_the_company_links_needs_no_other_proof():
    web = bamboo("coherent", "Coherent", "Laser Engineer")
    assert len(counted(discover(web, "coherent.com", "Coherent", "bamboohr", "coherent", "careers_page"))) == 1


def test_an_unproven_board_the_careers_page_then_links_does_count():
    web = bamboo("coherent", "Coherent", "Laser Engineer")
    web.pages["https://coherent.com/careers"] = (
        '<a href="https://coherent.com/careers/jobs/4753839005">Laser Engineer</a>')
    web.pages["https://coherent.com/careers/jobs/4753839005"] = (
        '<h1>Laser Engineer</h1><a href="https://coherent.bamboohr.com/careers/1">Apply</a>')
    result = discover(web, "coherent.com", "Coherent", "bamboohr", "coherent")
    assert result.ats_provider == "bamboohr" and len(counted(result)) == 1


def test_detection_prefers_the_guess_that_proves_whose_it_is():
    web = ashby("northwind", "https://northwind.com")
    web.json.update(bamboo("northwind", "Northwind", "A", "B").json)
    assert run(ats.detect(web, "northwind.com", "Northwind"))[:2] == ("ashby", "northwind")


def test_an_address_only_matches_the_domain_itself():
    gives = ownership.openings_give_address
    assert gives([posting(1, description="Apply at careers.scale.com.")], ("scale.com",))
    assert not gives([posting(1, description="grayscale.com and scale.com.au")], ("scale.com",))


# --- research is asked for the job board ------------------------------------------------------

def test_research_is_told_to_find_the_job_board_address():
    rules = coverage.search_rules(Company(domain="northwind.com", name="Northwind"), "profile", today=date(2026, 12, 10))
    assert "oraclecloud.com" in rules and "open_roles_source_url" in rules
    assert "never write an address you did not find" in rules


# --- a board found once is not forgotten ------------------------------------------------------

def northwind_board(title="Northwind Traders", **options):
    return Oracle({"CX_1": (title, "NorthwindCareers", [job(1), job(2)])}, **options)


def cites(url):
    return {"_grounding_trace": {"profile": {"sources": [{"url": url}]}}}


BOARD = f"{HOST}/NorthwindCareers"
BOARD_PAGE = f"https://{HOST}/hcmUI/CandidateExperience/en/sites/NorthwindCareers"


def next_run(web, company):
    """Detect and read the board, then keep on the company what the pipeline keeps."""
    result = run(jobs_discovery.discover_jobs(web, company, run(ats.detect_for_company(web, company))))
    company.ats_provider, company.ats_token = result.ats_provider, result.ats_token
    company.ats_detected_by, company.careers_url = result.ats_detected_by, result.careers_url
    return result


def test_a_board_research_found_once_is_found_again_when_research_misses_it(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    web = northwind_board()
    company = Company(domain="northwind.com", name="Northwind Traders", research_outcomes=cites(BOARD_PAGE))
    assert len(counted(next_run(web, company))) == 2
    assert company.ats_token == BOARD and company.careers_url == BOARD_PAGE

    company.research_outcomes = cites("https://www.example.org/news")   # this time research never saw it
    assert len(counted(next_run(web, company))) == 2 and company.ats_token == BOARD


def test_a_run_that_cannot_read_the_board_does_not_lose_it(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    company = Company(domain="northwind.com", name="Northwind Traders", research_outcomes=cites(BOARD_PAGE))
    next_run(northwind_board(), company)
    company.research_outcomes = {}

    assert next_run(Web(), company).postings == []        # the board is down today
    assert company.careers_url == BOARD_PAGE
    assert len(counted(next_run(northwind_board(), company))) == 2


OWN_PAGE = "https://northwind.com/careers"


def test_both_links_are_kept_when_the_company_has_its_own_careers_page(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    company = Company(domain="northwind.com", name="Northwind Traders", careers_url=OWN_PAGE,
                      research_outcomes=cites(BOARD_PAGE))
    assert len(counted(next_run(northwind_board(), company))) == 2
    assert company.careers_url == OWN_PAGE
    assert company.research_outcomes[ats.ORACLE_BOARD_KEY]["url"] == BOARD_PAGE

    company.research_outcomes.pop("_grounding_trace")     # research does not see the board again
    assert next_run(Web(), company).postings == []        # and it is down today
    assert company.ats_token is None and company.careers_url == OWN_PAGE

    assert len(counted(next_run(northwind_board(), company))) == 2
    assert company.ats_token == BOARD and company.careers_url == OWN_PAGE


def test_a_board_stored_before_this_record_existed_survives_an_outage(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    company = Company(domain="northwind.com", name="Northwind Traders", careers_url=OWN_PAGE,
                      ats_provider="oracle", ats_token=BOARD, ats_detected_by="token_probe")
    next_run(Web(), company)
    assert len(counted(next_run(northwind_board(), company))) == 2


def test_a_board_the_company_linked_is_reused_without_naming_itself(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    company = Company(domain="northwind.com", name="Northwind Traders", careers_url=OWN_PAGE,
                      ats_provider="oracle", ats_token=BOARD, ats_detected_by="careers_page")
    next_run(Web(), company)
    assert len(counted(next_run(northwind_board("External Careers"), company))) == 2


@pytest.mark.parametrize("found_by,title", [
    ("token_probe", "Contoso"),                    # the board no longer names the company
    ("parent_board", "Northwind Traders"),         # an owner's board is never taken over as its own
])
def test_a_remembered_board_still_has_to_qualify(monkeypatch, found_by, title):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    company = Company(domain="northwind.com", name="Northwind Traders", ats_provider="oracle",
                      ats_token=BOARD, ats_detected_by=found_by)
    assert run(ats.detect_for_company(northwind_board(title), company)) is None


def test_a_cited_careers_site_on_the_companys_own_address_is_read(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    own = "https://apply.northwind.com/en/sites/NorthwindCareers/jobs"
    web = northwind_board(pages={own: f"<script>apiBaseUrl: 'https://{HOST}:443', siteNumber: 'CX_1'</script>"})
    company = Company(domain="northwind.com", name="Northwind Traders", research_outcomes=cites(own))
    assert run(ats.detect_for_company(web, company)) == ("oracle", f"{HOST}/CX_1", "careers_page", own)


def test_a_cited_careers_site_on_someone_elses_address_is_never_opened(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    other = "https://apply.contoso.com/en/sites/NorthwindCareers/jobs"
    web = northwind_board()
    company = Company(domain="northwind.com", name="Northwind Traders", research_outcomes=cites(other))
    assert run(ats.detect_for_company(web, company)) is None and other not in web.asked


def test_a_board_seen_only_among_the_searches_is_still_found(monkeypatch):
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    web = Oracle({"CX_1": ("Warby Parker", "WarbyParkerCareers", [job(1)])})
    company = Company(domain="warbyparker.com", name="Warby Parker", research_outcomes={"_grounding_trace": {
        "profile": {"sources": [{"url": f"https://{HOST}/hcmUI/CandidateExperience/en/sites/WarbyParkerCareers"}]}}})
    assert run(ats.detect_for_company(web, company))[:2] == ("oracle", f"{HOST}/WarbyParkerCareers")
