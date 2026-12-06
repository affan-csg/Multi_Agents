"""Phase 1: job discovery and validation. Companies and pages here are invented."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from csg import ats, db, posting_validation
from csg.aliases import rebrand_alias
from csg.config import load_config
from csg.job_links import Anchor, anchors, is_job_link, is_listing_link, read_detail_page, title_from
from csg.jobs_discovery import discover_jobs
from csg.models import Company, JobPosting
from csg.scoring import compute_metrics
from csg.text_signals import role_text

NOW = datetime(2026, 3, 10, tzinfo=timezone.utc)
UUID = "09ebf898-5ec4-4d22-9bff-1531b75ac481"


class Pages:
    def __init__(self, gets=None, jsons=None, redirects=None):
        self.gets, self.jsons, self.redirects = gets or {}, jsons or {}, redirects or {}

    async def get_page(self, url):
        final = self.redirects.get(url, url)
        status, body = self.gets.get(final, (404, ""))
        return status, body, final

    async def get(self, url):
        status, body, _ = await self.get_page(url)
        return status, body

    async def get_json(self, url):
        return self.jsons.get(url, (404, {}))

    async def post_json(self, url, json_body):
        return 404, {}


def run(coro):
    return asyncio.run(coro)


def page(title, extra=""):
    return 200, f"<h1>{title}</h1><p>Role details.</p><button>Apply Now</button>{extra}"


def greenhouse(token, *titles, content=True):
    jobs = {"jobs": [{"id": i, "title": t, "departments": [], "absolute_url": f"https://x/{token}/{i}"}
                     for i, t in enumerate(titles, 1)]}
    base = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
    return {base: (200, jobs), base + "?content=true": (200, jobs)}


# --- 1a: links --------------------------------------------------------------

@pytest.mark.parametrize("href,text", [
    (f"https://acme.example/careers/jobs/{UUID}", "Customer Success Manager"),
    ("https://acme.example/jobs/4753839005", "Account Executive"),
    ("https://acme.example/careers/senior-data-engineer", "Senior Data Engineer"),
    ("https://acme.example/careers?gh_jid=123456", "Platform Engineer"),
])
def test_individual_job_links_are_recognised(href, text):
    assert is_job_link(Anchor(href, (text,)))


@pytest.mark.parametrize("href,text", [
    ("https://acme.example/careers/open-roles", "Open Roles"),
    ("https://acme.example/careers/stories", "See Employee Stories"),
    ("https://acme.example/careers/open-roles?category=Engineering", "Engineering"),
    ("https://acme.example/careers/life-at-acme", "Life at Acme"),
    ("https://acme.example/careers/engineering-teams", "Engineering Teams"),
    ("https://acme.example/careers/benefits", "Benefits"),
    ("https://acme.example/platform/ai-data-analyst", "AI Data Analyst"),
    ("https://acme.example/careers/2026", "Careers 2026"),
])
def test_navigation_and_category_links_are_not_jobs(href, text):
    assert not is_job_link(Anchor(href, (text,)))


def test_title_comes_from_the_links_own_first_text_block():
    found = anchors("https://acme.example/careers/open-roles",
                    f'<a href="/careers/jobs/{UUID}"><span><span>Data Engineer</span>'
                    "<span>Engineering</span></span><span>Austin</span><span>\u2192</span></a>")
    assert found[0].url == f"https://acme.example/careers/jobs/{UUID}"
    assert title_from(found[0]) == "Data Engineer"
    assert is_listing_link(Anchor("https://acme.example/careers/open-roles", ("All Roles",)))


def test_detail_page_needs_matching_heading_and_a_way_to_apply():
    assert read_detail_page(page("Data Engineer")[1], "Data Engineer").state == "open"
    assert read_detail_page("<h1>Data Engineer</h1><p>text</p>", "Data Engineer").state == "unconfirmed"
    assert read_detail_page(page("Our Culture")[1], "Data Engineer").state == "unconfirmed"
    assert read_detail_page(page("Data Engineer", "<p>This position has been filled</p>")[1],
                            "Data Engineer").state == "closed"


def test_listing_page_is_followed_and_only_confirmed_jobs_score():
    pages = Pages(gets={
        "https://acme.example/careers": (200, '<a href="/careers/open-roles">All Roles</a>'
                                              '<a href="/careers/stories">Stories</a>'),
        "https://acme.example/careers/open-roles": (200, ''.join(
            f'<a href="/careers/jobs/{n}"><span>{t}</span></a>' for n, t in
            ((1001, "Data Engineer"), (1002, "Platform Engineer"), (1003, "Gone Engineer")))),
        "https://acme.example/careers/jobs/1001": page("Data Engineer"),
        "https://acme.example/careers/jobs/1002": (200, "<div>loading</div>"),
    })
    result = run(discover_jobs(pages, Company(domain="acme.example", name="Acme"), None))
    states = {p.title: p.raw["_csg_validation"]["current"] for p in result.postings}
    assert states == {"Data Engineer": "verified", "Platform Engineer": "unverified"}   # 1003 is a 404
    assert result.hiring_signal == "confirmed"
    assert [p.title for p in result.postings if db.is_validated_current_posting(p)] == ["Data Engineer"]


def test_unconfirmed_links_alone_leave_hiring_unknown():
    pages = Pages(gets={
        "https://acme.example/careers": (200, '<a href="/careers/jobs/1002">Platform Engineer</a>'),
        "https://acme.example/careers/jobs/1002": (200, "<div>loading</div>"),
    })
    result = run(discover_jobs(pages, Company(domain="acme.example", name="Acme"), None))
    assert result.hiring_signal == "unknown" and "none confirmed" in result.notes


def test_structured_job_data_keeps_its_date_and_does_not_use_employer_as_department():
    jsonld = {"@type": "JobPosting", "title": "Data Engineer", "datePosted": "2026-03-01",
              "hiringOrganization": {"name": "Acme Security"}, "url": "https://acmesecurity.example/careers/jobs/1"}
    pages = Pages(gets={"https://acmesecurity.example/careers": (
        200, f'<script type="application/ld+json">{json.dumps(jsonld)}</script>')})
    result = run(discover_jobs(pages, Company(domain="acmesecurity.example", name="Acme Security"), None))
    posting = result.postings[0]
    assert posting.department is None and posting.posted_at == datetime(2026, 3, 1)


# --- 1b: boards -------------------------------------------------------------

def test_probe_prefers_the_board_with_openings():
    pages = Pages(jsons={**greenhouse("zenlabsai", "Engineer"),
                         "https://apply.workable.com/api/v1/widget/accounts/zenlabs": (200, {"jobs": []})})
    found = run(ats.detect(pages, "zenlabs.example", "Zenlabs AI"))
    assert found[:3] == ("greenhouse", "zenlabsai", "token_probe")


def test_probe_rejects_a_greenhouse_board_naming_another_employer():
    pages = Pages(jsons={**greenhouse("zenlabs", "Engineer"),
                         "https://boards-api.greenhouse.io/v1/boards/zenlabs": (200, {"name": "Orchard Foods"})})
    assert run(ats.detect(pages, "zenlabs.example", "Zenlabs")) is None


def test_empty_guessed_board_confirms_nothing():
    pages = Pages(jsons={"https://apply.workable.com/api/v1/widget/accounts/acme": (200, {"jobs": []})})
    result = run(discover_jobs(pages, Company(domain="acme.example", name="Acme"),
                               ("workable", "acme", "token_probe", None)))
    assert result.hiring_signal == "unknown" and result.ats_provider is None


def test_empty_linked_board_is_none_unless_other_evidence_says_hiring():
    url = "https://apply.workable.com/api/v1/widget/accounts/acme"
    board = ("workable", "acme", "careers_page", "https://acme.example/careers")
    quiet = run(discover_jobs(Pages(jsons={url: (200, {"jobs": []})}),
                              Company(domain="acme.example", name="Acme"), board))
    assert quiet.hiring_signal == "none"
    hiring = Company(domain="acme.example", name="Acme", research_outcomes={
        "open_roles": {"status": "accepted_and_mapped", "value": ["Data Engineer"]}})
    result = run(discover_jobs(Pages(jsons={url: (200, {"jobs": []})}), hiring, board))
    assert result.hiring_signal == "unknown" and "conflict" in result.notes


# --- 1c: rebrands -----------------------------------------------------------

def test_rebrand_redirect_is_an_alias_but_an_unrelated_redirect_is_not():
    body = "<title>Acme | Email protection</title>"
    assert rebrand_alias("acmesecurity.example", "Acme Security", "https://acme.test/", body) == "acme.test"
    assert rebrand_alias("tinyco.example", "Tinyco", "https://bigbuyer.test/", "<title>BigBuyer</title>") is None
    assert rebrand_alias("acmesecurity.example", "Acme Security", "https://acme.test/",
                         "<title>This domain is for sale</title>") is None
    assert rebrand_alias("acme.example", "Acme", "https://www.acme.example/home", body) is None


def test_jobs_are_found_on_the_new_brand_site():
    pages = Pages(
        redirects={"https://acmesecurity.example": "https://acme.test/",
                   "https://acmesecurity.example/careers": "https://acme.test/careers"},
        gets={"https://acme.test/": (200, "<title>Acme</title>"),
              "https://acme.test/careers": (200, '<a href="/careers/jobs/5001">Data Engineer</a>'),
              "https://acme.test/careers/jobs/5001": page("Data Engineer")})
    result = run(discover_jobs(pages, Company(domain="acmesecurity.example", name="Acme Security"), None))
    assert result.hiring_signal == "confirmed" and "redirects to acme.test" in result.notes


def test_board_linked_from_job_pages_is_used_instead_of_scraping():
    board = "https://api.ashbyhq.com/posting-api/job-board/acme"
    pages = Pages(
        gets={"https://acme.example/careers": (200, '<a href="/careers/jobs/5001">Data Engineer</a>'),
              "https://acme.example/careers/jobs/5001": page(
                  "Data Engineer", '<a href="https://jobs.ashbyhq.com/acme">board</a>')},
        jsons={board: (200, {"jobs": [{"id": "a", "title": "Data Engineer", "department": "Engineering"}]})})
    result = run(discover_jobs(pages, Company(domain="acme.example", name="Acme"), None))
    assert (result.method, result.ats_provider, result.ats_token) == ("ats", "ashby", "acme")


# --- 1d: age ----------------------------------------------------------------

def _posting(source="live_ats_board", posted_days=200, confirmed_days=1, **raw):
    return JobPosting(domain="acme.example", external_id="1", title="Engineer",
                      posted_at=NOW - timedelta(days=posted_days),
                      raw={**raw, "_csg_validation": {
                          "ownership": "verified", "current": "verified", "active_source": source,
                          "retrieved_at": (NOW - timedelta(days=confirmed_days)).isoformat(),
                          "listing_fetched_at": (NOW - timedelta(days=confirmed_days)).isoformat(),
                          "board_identity": posting_validation.LINKED_BOARD}})


@pytest.mark.parametrize("posting,current", [
    (_posting(), True),
    (_posting(confirmed_days=posting_validation.LIVE_BOARD_CONFIRMATION_DAYS + 1), False),
    (_posting(source="live_careers_listing"), False),
    (_posting(isActive=False), False),
    (_posting(posted_days=-5), False),
    (_posting(posted_days=10, confirmed_days=40), False),         # a recent date is not a recent reading
    (_posting(posted_days=10, confirmed_days=10), True),
])
def test_old_postings_are_current_only_while_the_board_still_lists_them(posting, current):
    assert posting_validation.is_current_validated_posting(posting, NOW) is current


def test_a_posting_missing_from_a_full_listing_loses_confirmation():
    rows = [{"domain": "acme.example", "ats_provider": "ashby", "external_id": i, "source": "ats",
             "title": "Engineer", "raw_json": _posting().raw} for i in ("keep", "gone")]

    class Conn:
        saved = []

        def select(self, table, **_):
            return rows

        def upsert(self, table, changed, on_conflict):
            self.saved.extend(changed)

    conn = Conn()
    assert db.mark_delisted_postings(conn, "acme.example", "ashby", ["keep"]) == 1
    assert conn.saved[0]["external_id"] == "gone"
    assert conn.saved[0]["raw_json"]["_csg_validation"]["current"] == "delisted"
    assert db.mark_delisted_postings(conn, "acme.example", "ashby", []) == 0
    assert db.mark_delisted_postings(conn, "acme.example", "workday", ["keep"]) == 0


# --- 1e / 1f: what counts ---------------------------------------------------

def test_practice_areas_ignore_the_description():
    cfg = load_config()
    posting = JobPosting(domain="acme.example", external_id="1", title="Account Executive", department="Sales",
                         description="Sell our AI security, cloud and compliance platform.")
    counts = compute_metrics(cfg, [posting], NOW.replace(tzinfo=None))["practice_area_counts"]
    assert not {"cybersecurity_grc", "cloud", "ai_ml"} & set(counts)
    assert "cloud" in cfg.classify("Solutions Architect") and "cloud" in cfg.classify("GCP Engineer")


def test_benefits_and_eeo_text_never_signals_urgency_or_contracts():
    cfg = load_config()
    boiler = ("401(k) with immediate vesting. Benefits start immediately. We are an equal opportunity "
              "employer; if you need a reasonable accommodation contact us immediately.")
    real = "We need someone immediately for this contract position. We just raised a Series B."
    assert role_text(boiler) == ""
    assert role_text(real) == real
    def metrics(text):
        posting = JobPosting(domain="acme.example", external_id="1", title="Engineer", description=text)
        return compute_metrics(cfg, [posting], NOW.replace(tzinfo=None))
    assert metrics(boiler)["urgency_hits"] == 0 and metrics(boiler)["contract_hits"] == 0
    assert metrics(real)["urgency_hits"] == 1 and metrics(real)["contract_hits"] == 1


def test_unpunctuated_lists_lose_only_the_boilerplate():
    text = ("Urgent hire build data pipelines " + "design reliable systems " * 15
            + "401(k) match " + "own the roadmap with partners " * 12 + "start immediately")
    kept = role_text(text)
    assert "Urgent hire" in kept and "start immediately" in kept and "401(k)" not in kept
