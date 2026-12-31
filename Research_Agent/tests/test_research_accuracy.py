"""Regression tests for the accuracy problems the eight-company live test found.

Each rule is tried on companies from different industries, not only the ones the
problem was first seen on. No network, model or database is used.
"""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from csg import ats, claim_quality, consistency, dossier, found_values, recency, source_links, titles
from csg.ats import oracle
from csg.discovery import research, site_profile
from csg.models import Company, ProvenanceValue

TODAY = date(2026, 12, 10)
ACCEPTED = "accepted_and_mapped"


def company(domain="northwind.com", name="Northwind", **outcomes) -> Company:
    held = {field: {"status": ACCEPTED, "value": value} for field, value in outcomes.items()}
    return Company(domain=domain, name=name, research_outcomes=held)


def with_changes(subject: Company, *changes: dict) -> Company:
    subject.research_outcomes[recency.CHANGES_KEY] = {"items": [
        {"verification": "model_reported", "source_url": "https://news.example/a", **c} for c in changes]}
    return subject


def person(name, title, url="https://northwind.com/team", tier=1, **extra) -> dict:
    return {"field": "leadership", "claim": {"name": name, "title": title}, "source_url": url,
            "source_tier": tier, "excerpt": f"{name}, {title}", **extra}


# --- 1. an acquisition is not funding -----------------------------------------------------

@pytest.mark.parametrize("name,change", [
    ("Northwind", {"type": "acquisition", "acquirer": "Northwind", "date": "2025-02-12",
                   "statement": "Northwind has acquired SafeCo for $250 million."}),
    ("Helix Labs", {"type": "acquisition", "acquirer": "Helix Labs", "date": "2025-08-20",
                    "statement": "Helix Labs has acquired the teams at two startups."}),
    ("Cargo Loop", {"type": "funding", "date": "2025-03-01",
                    "statement": "Cargo Loop bought RouteWorks for $40 million."}),
    ("Fresh Table", {"type": "investment", "investor": "Fresh Table", "date": "2025-05-01",
                     "statement": "Fresh Table invested $5 million in a farm software company."}),
    ("Fresh Table", {"type": "acquisition", "date": "2025-06-01",
                     "statement": "Kitchen Robotics was acquired by Fresh Table."}),
])
def test_money_the_company_spent_is_never_its_latest_funding(name, change):
    subject = with_changes(company(name=name, domain="example.com", funding="$40 million Series B in August 2018"),
                           change)
    assert recency.latest_funding(subject, TODAY) is None


@pytest.mark.parametrize("statement,side", [
    ("Northwind has acquired SafeCo for $250 million.", "purchase"),
    ("Northwind, a compliance platform, announced it has acquired SafeCo.", "purchase"),
    ("Northwind Inc. today announced the acquisition of SafeCo.", "purchase"),
    ("Northwind announced a definitive agreement to acquire SafeCo.", "purchase"),
    ("Northwind bought SafeCo on 6 May 2026.", "purchase"),
    ("Northwind's recent acquisition of SafeCo closed in June.", "purchase"),
    ("Northwind has reached an agreement to be acquired by Summit Partners.", "acquired"),
    ("In March 2025, Northwind was acquired by Globex.", "acquired"),
    ("Northwind announced that Globex acquired a 49% stake.", None),
    ("Northwind raised $90 million and later acquired SafeCo.", None),
    ("Globex invested $75 million in Northwind.", None),
])
def test_which_side_of_a_deal_the_company_is_on(statement, side):
    assert recency.deal_side(statement, company()) == side


def test_being_bought_is_shown_but_worded_as_an_acquisition_not_funding():
    subject = with_changes(company(funding="$40 million Series B in August 2018"), {
        "type": "funding", "date": "2024-05-23",
        "statement": "Northwind has agreed to be acquired by Summit Partners in a $3 billion deal."})
    recency.reconcile(subject, TODAY)
    shown = recency.display_note(subject, "funding", "$40 million Series B")
    assert "the company was later acquired (2024-05)" in shown and "· newer" not in shown


def test_a_new_round_is_still_reported_even_when_it_pays_for_an_acquisition():
    subject = with_changes(company(funding="$40 million Series B in August 2018"), {
        "type": "funding", "amount": "$90 million", "date": "2025-07-01",
        "statement": "Northwind raised a $90 million Series C to acquire smaller rivals."})
    assert recency.latest_funding(subject, TODAY)["date"] == "2025-07-01"


@pytest.mark.parametrize("value", [
    "acquired by Summit Partners for $3B on 23 May 2024",
    "$250 million acquisition of SafeCo",
    "bought RouteWorks for $40 million",
])
def test_an_acquisition_cannot_be_stored_as_funding(value):
    valid, reason = research._financial_value_is_valid("funding", value)
    assert not valid and "acquisition" in reason
    assert research._rejection_code(reason) not in research._HARD_REJECTION_CODES


@pytest.mark.parametrize("value", [
    "$40 million Series B", "$200M Series C to fund acquisitions", "$25M seed round", "$260 million convertible note",
])
def test_real_funding_is_still_accepted(value):
    assert research._financial_value_is_valid("funding", value)[0]


# --- 2. contract wording is not a product or service ---------------------------------------

@pytest.mark.parametrize("text", [
    "Northwind will control the method and manner of performing all work necessary for Professional Services",
    "“Helix Services” means the Application Services, the Installed Software and the Documentation.",
    "Carrier shall transport the goods pursuant to this Agreement.",
    "Support services are provided as set forth in the applicable Order Form.",
    "You agree that the clinic may reschedule appointments.",
])
def test_contract_wording_is_not_a_service(text):
    assert claim_quality.offering_problem("services", text)


@pytest.mark.parametrize("text", [
    "Contract review, indemnification advice and terms-of-service drafting for startups",
    "Freight forwarding, customs brokerage and cargo insurance",
    "Comprehensive eye exams and prescriptions for glasses and contacts",
    "Our customers agree it is the fastest way to close the books",
    "Implementation, configuration assistance and custom training",
])
def test_real_descriptions_of_services_are_kept(text):
    assert claim_quality.offering_problem("services", text) is None


@pytest.mark.parametrize("url,legal", [
    ("https://a.com/terms-of-service", True), ("https://a.com/en-us/privacy-policy", True),
    ("https://a.com/legal/proserv-terms", True), ("https://a.com/eula", True),
    ("https://a.com/products/privacy", False), ("https://a.com/terms-management", False),
    ("https://a.com/legal/services", False), ("https://a.com/services", False),
])
def test_only_contract_pages_are_treated_as_legal_pages(url, legal):
    assert claim_quality.is_legal_page(url) is legal


def test_marketing_copy_is_not_an_industry():
    blurb = "Catering For the little things and the big milestones alike, we're here to bring the party."
    assert claim_quality.usable_items("target_industries", ["Healthcare", blurb, "Financial Services"]) == [
        "Healthcare", "Financial Services"]


def test_a_contract_sentence_is_not_shown_even_as_an_unconfirmed_value():
    from csg import recovery

    found = recovery._candidate_for("services", {
        "services": "“Helix Services” means the Application Services and the Documentation.",
        "services_source_url": "https://helix.com/terms-of-service"}, {})
    assert found_values.candidate({"status": "found_but_rejected", "candidate": found}) is None


def test_the_company_site_pass_ignores_contract_wording():
    assert site_profile._fact(
        "description", "Carrier shall transport the goods pursuant to this Agreement.",
        "https://a.com/about", "Carrier shall transport the goods pursuant to this Agreement.",
        structured=True) is None


# --- 3. headcount and old figures ---------------------------------------------------------

@pytest.mark.parametrize("value,text", [
    (300, "ARR: $300 million"),
    (300, "The team raised $300 million."),
    (500, "More than 500 customers trust our team."),
    (40, "Revenue grew 40% as the team expanded."),
])
def test_a_figure_about_something_else_does_not_support_a_headcount(value, text):
    assert not research._claim_matches_excerpt({"employee_count": value}, text)


@pytest.mark.parametrize("value,text", [
    (300, "Employee count: 300"),
    ("251-1,000 employees", "Company size: 251-1,000 employees."),
    (4036, "As of December 31, 2025, we had a total of 4,036 employees."),
    (87, "The studio has 87 people."),
    (500, "The company employs 500."),
])
def test_ordinary_headcount_wording_is_still_accepted(value, text):
    assert research._claim_matches_excerpt({"employee_count": value}, text)


def test_a_headcount_is_cited_to_the_page_that_states_it_not_the_revenue_release():
    release, database = "https://www.prnewswire.com/arr", "https://tracxn.com/northwind"
    subject = Company(domain="northwind.com", name="Northwind")
    research._apply_firmographics(
        subject, {"employee_count": 300, "employee_count_source_url": database},
        "gemini_grounded_search", allowed_source_urls={release, database},
        searched_fields={"employee_range"}, grounding_available=True,
        grounding_supports={release: ["ARR: $300 million"], database: ["Employee count: 300"]})
    assert subject.employee_count.url == database


def figure(field, value, url="https://news.example/story", excerpt="", **outcomes) -> Company:
    subject = company(**outcomes)
    subject.research_outcomes[field] = {"status": ACCEPTED, "value": value}
    subject.research_evidence = [{"field": field, "claim": {field: value}, "source_url": url, "excerpt": excerpt}]
    return subject


def test_an_old_figure_says_so_and_points_to_a_larger_newer_mention():
    subject = figure("arr", "$50 million", "https://www.forbes.com/sites/x/2021/04/14/story/",
                     growth_signals=["Crossed $200M in annualized revenue"])
    note = consistency.age_note(subject, "arr", TODAY)
    assert "as of 2021-04 (may be out of date)" in note and "$200M in annualized revenue" in note


@pytest.mark.parametrize("field,excerpt,expected", [
    ("revenue", "Revenue for fiscal year 2023 was $12 million.", "as of 2023-12 (may be out of date)"),
    ("arr", "ARR as of October 2025 was $12 million.", "as of 2025-10"),
    ("employee_range", "As of December 28, 2025, we had 6,486 employees.", ""),
    ("revenue", "Net revenue rose to $12 million. Founded in 2012.", ""),
])
def test_a_figure_is_dated_by_its_own_wording(field, excerpt, expected):
    note = consistency.age_note(figure(field, "$12 million", excerpt=excerpt), field, TODAY)
    assert (expected in note) if expected else note == ""


def test_disagreeing_headcounts_show_when_each_was_true():
    this_year = recency.today_date().year      # the code's own clock (UTC), not the computer's
    subject = company(hiring_trends=f"The studio had 48 employees as of January {this_year}.")
    subject.employee_count = ProvenanceValue(value=87, source="model_reported", url="https://db.example/x")
    consistency.review(subject)
    shown = consistency.display_note(subject, "employee_range", "87 employees")
    assert f"48 employees (as of {this_year}-01)" in shown


# --- 4. one person, listed once -----------------------------------------------------------

@pytest.mark.parametrize("first,second", [
    (("Sajith Wickramasekara", "CEO and Cofounder"), ("Saji Wickramasekara", "CEO / President")),
    (("Raul Villar Jr.", "CEO"), ("Raul Villar", "Chief Executive Officer")),
    (("Robert Lee", "Chief Financial Officer"), ("Bob Lee", "CFO")),
    (("José Álvarez", "COO"), ("Jose Alvarez", "Chief Operating Officer")),
    (("Dr. Priya N. Rao", "Chief Medical Officer"), ("Priya Rao", "CMO")),
    (("Katherine Wu", "General Counsel"), ("Kate Wu", "General Counsel")),
])
def test_spellings_of_one_person_are_one_person(first, second):
    assert titles.same_person(*first, *second)


@pytest.mark.parametrize("first,second", [
    (("Dan Smith", "CTO"), ("Daniela Smith", "CMO")),
    (("John Collison", "President"), ("Patrick Collison", "CEO")),
    (("John Smith Jr.", "CEO"), ("John Smith Sr.", "Chairman")),
    (("Alex Chen", "CTO"), ("Alexis Chen", "Head of Sales")),
    (("Mary Jones", "CFO"), ("Mary Johnson", "CFO")),
    (("James Earl Carter", "Director"), ("James Michael Carter", "Director")),
])
def test_different_people_stay_different(first, second):
    assert not titles.same_person(*first, *second)


def test_a_person_named_twice_is_listed_once_with_both_roles():
    subject = Company(domain="northwind.com", name="Northwind", research_evidence=[
        person("Saji Wickramasekara", "CEO / President", "https://db.example/x", tier=4),
        person("Sajith Wickramasekara", "CEO and Cofounder"),
    ])
    people = dossier._people(subject)
    assert [(p["name"], p["title"]) for p in people] == [
        ("Sajith Wickramasekara", "CEO and Cofounder; President")]
    assert people[0]["source_url"] == "https://northwind.com/team"


def test_two_spellings_of_the_chief_executive_are_not_a_conflict():
    subject = Company(domain="northwind.com", name="Northwind", research_evidence=[
        person("Sajith Wickramasekara", "CEO"), person("Saji Wickramasekara", "CEO", "https://db.example/x")])
    assert recency.resolve_offices(subject) == []


# --- 5. dead source links ------------------------------------------------------------------

# The seven addresses that returned "page not found" after the live test.
DEAD = (
    "https://multiples.vc/companies/auditboard",
    "https://arenamag.com/features/business/ryan-petersen-flexport-interview",
    "https://www.businessinsider.com/flexport-ai-agent-custom-built-training-course-employee-efficiency-2026-6",
    "https://www.morningstar.com/news/business-wire/20260929555627/flexport-launches-technology",
    "https://supersourcing.com/blog/top-web-development-companies-uk/",
    "https://thoughtbot.com/services/web-development",
    "https://tracxn.com/d/companies/thoughtbot/__3kY3GfT9m3n85o5v9Pq5A_u17i87t6y",
)


class Reader:
    """Answers each address with the status given for it."""

    def __init__(self, statuses: dict[str, int]):
        self.statuses = statuses

    def read(self, url):
        async def answer():
            from csg.page_confirmation import PageRead
            return PageRead(url, self.statuses.get(url, 200))

        return asyncio.ensure_future(answer())


def cited(*urls) -> Company:
    subject = company(services="Web and mobile development")
    subject.research_evidence = [
        {"field": "services", "claim": {"services": "Web and mobile development"}, "source_url": url,
         "excerpt": f"from {url}"} for url in urls]
    return subject


@pytest.mark.parametrize("url", DEAD)
def test_a_page_that_is_gone_keeps_the_value_and_says_so(url):
    subject = cited(url)
    asyncio.run(source_links.check(subject, reader=Reader({url: 404})))
    entry = dossier._field_entry(subject, "services")
    assert entry["value"] and entry["source_url"] == url
    assert entry["source_link_broken"] and "the cited page no longer opens" in entry["display"]
    assert subject.research_evidence[0]["source_url"] == url       # nothing is deleted


@pytest.mark.parametrize("status", [0, 401, 403, 429, 500, 503])
def test_a_page_that_only_refuses_us_is_not_called_dead(status):
    subject = cited("https://a.com/page")
    assert asyncio.run(source_links.check(subject, reader=Reader({"https://a.com/page": status}))) == []
    assert not dossier._field_entry(subject, "services")["source_link_broken"]


def test_another_source_for_the_same_fact_is_shown_instead():
    gone, live = "https://a.com/old", "https://b.com/new"
    subject = cited(gone, live)
    asyncio.run(source_links.check(subject, reader=Reader({gone: 410})))
    entry = dossier._field_entry(subject, "services")
    assert entry["source_url"] == live and not entry["source_link_broken"]
    assert "no longer opens" not in entry["display"]


# --- 6. Oracle Recruiting job boards ---------------------------------------------------------

HOST = "abcd.fa.us2.oraclecloud.com"
TOKEN = f"{HOST}/CX_1001"
BOARD_URL = f"https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_1001/jobs"


def requisition(n: int, text="Join Northwind and help patients see.") -> dict:
    return {"Id": str(1000 + n), "Title": f"Optician {n}", "PostedDate": "2026-11-30",
            "PrimaryLocation": "Austin, TX, United States", "ShortDescriptionStr": f"<p>{text}</p>"}


class OracleFetcher:
    """Answers the way Oracle's careers API does: it lists the host's sites, searches
    ``per_page`` openings at a time, and -- like the real one -- answers a site it
    does not know with every site's openings."""

    def __init__(self, jobs, *, pages=None, site_name=None, per_page=25):
        self.jobs, self.pages, self.per_page = jobs, pages or {}, per_page
        self.site_name = site_name or "Candidate Experience site"

    async def get(self, url):
        return (200, self.pages[url]) if url in self.pages else (404, "")

    async def get_page(self, url):
        status, body = await self.get(url)
        return status, body, url

    async def get_json(self, url):
        if not url.startswith(f"https://{HOST}/hcmRestApi/"):
            return 404, None
        if "recruitingCESites?" in url:
            return 200, {"items": [{"SiteNumber": "CX_1001", "SiteName": self.site_name}], "hasMore": False}
        if "RequisitionDetails" in url:
            wanted = url.split("Id=%22")[1].split("%22")[0]
            job = next(j for j in self.jobs if j["Id"] == wanted)
            return 200, {"items": [{"Id": wanted, "ExternalDescriptionStr": job["ShortDescriptionStr"]}]}
        offset = int(url.split("offset=")[1].split(",")[0])
        limit = int(url.split("limit=")[1].split(",")[0])
        page = self.jobs[offset:offset + min(limit, self.per_page)]
        return 200, {"items": [{"TotalJobsCount": len(self.jobs), "requisitionList": page}]}

    async def post_json(self, url, body):
        return 404, None


def test_every_page_of_openings_is_read():
    postings = asyncio.run(oracle.fetch(OracleFetcher([requisition(n) for n in range(60)]), "northwind.com", TOKEN))
    assert len(postings) == 60 and postings.complete
    first = postings[0]
    assert (first.ats_provider, first.title, first.location) == ("oracle", "Optician 0", "Austin, TX, United States")
    assert first.url == f"https://{HOST}/hcmUI/CandidateExperience/en/sites/CX_1001/job/1000"
    assert first.posted_at.date() == date(2026, 11, 30) and "<p>" not in first.description


def test_a_server_that_sends_short_pages_loses_nothing():
    fetcher = OracleFetcher([requisition(n) for n in range(23)], per_page=10)
    assert len(asyncio.run(oracle.fetch(fetcher, "northwind.com", TOKEN))) == 23


@pytest.mark.parametrize("page", [
    f'<a href="{BOARD_URL}">Careers</a>',
    f'<a href="https://{HOST}:443/hcmUI/CandidateExperience/en-US/sites/CX_1001">Jobs</a>',
    f'<script>var CX_CONFIG = {{app: {{apiBaseUrl: "https://{HOST}:443", siteNumber: "CX_1001"}}}};</script>',
])
def test_a_board_the_company_links_is_found(page, monkeypatch):
    async def no_aliases(*_args):
        return []

    monkeypatch.setattr(ats, "official_aliases", no_aliases)
    fetcher = OracleFetcher([requisition(1)], pages={"https://northwind.com/careers": page})
    found = asyncio.run(ats.detect(fetcher, "northwind.com", "Northwind"))
    assert found[:3] == ("oracle", TOKEN, "careers_page")


@pytest.mark.parametrize("board,expected", [
    ({"site_name": "Northwind Careers"}, True),
    ({}, True),                                     # the openings themselves name the company
    ({"text": "Join Contoso today."}, False),       # somebody else's board
])
def test_a_board_from_a_research_source_must_name_the_company(board, expected, monkeypatch):
    async def no_aliases(*_args):
        return []

    monkeypatch.setattr(ats, "official_aliases", no_aliases)
    monkeypatch.setattr(ats, "PROBEABLE_PROVIDERS", ())
    jobs = [requisition(n, board.get("text", "Join Northwind and help patients see.")) for n in range(5)]
    subject = Company(domain="northwind.com", name="Northwind", research_evidence=[
        {"field": "open_roles", "source_url": BOARD_URL}])
    found = asyncio.run(ats.detect_for_company(OracleFetcher(jobs, site_name=board.get("site_name")), subject))
    assert (found[:2] == ("oracle", TOKEN)) if expected else found is None


def test_a_link_to_a_stranger_host_is_not_read():
    assert not oracle.allowed_host("jobs.evil.example", ("northwind.com",))
    assert oracle.allowed_host("careers.northwind.com", ("northwind.com",))


def test_an_oracle_address_never_makes_oracle_the_owner_of_a_board():
    assert not ats._board_token_related("oracle", TOKEN, "oracle.com", "Oracle")


@pytest.mark.parametrize("token", ["", "no-slash", "host/CX 1", "../../x", "a.com/CX_1?x=1"])
def test_a_malformed_stored_board_is_ignored(token):
    assert asyncio.run(oracle.verify(OracleFetcher([]), token)) is False
