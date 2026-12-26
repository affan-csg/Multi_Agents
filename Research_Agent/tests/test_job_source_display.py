"""One opening is one record, whichever source found it, and a person is told where it came from.

DataRobot (careers page only, no job board) is the regression: its job pages say ``validThrough:
1970-02-01`` (a placeholder), so every job read from its own page was thrown away as "closed" and
the page showed only the listing text, each entry linking to the same generic page. These tests pin
the rules that fix it for every source, not for DataRobot:

* a placeholder expiry says nothing; a real past expiry still closes a job;
* a listing entry and the job's own page are one opening, and the richer record is kept;
* two genuinely separate openings stay two;
* every posting says where it was found and whether its link is the job's own page;
* Hiring Models receives each opening, its address and its location.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from csg import db, job_display, jobs_discovery
from csg.jobs_discovery import discover_jobs, is_scoring_eligible
from csg.models import JobPosting
from csg.posting_validation import EARLIEST_REAL_EXPIRY, activity, is_current_validated_posting, merge_listing_entries
from csg.research_assessment_generation import (
    _listing_only, _posting_location_evidence, _role_link_evidence, _service_fit_evidence,
)
from jobweb import Web, company

# Anchored to the real clock, not a fixed calendar date: merge_listing_entries()
# and the stored-view helpers call activity() with the real now(), and a posting
# counts as current only if its source was read within LIVE_BOARD_CONFIRMATION_DAYS
# (14). A hardcoded RECENT silently ages out of that window and breaks these tests
# a fortnight after they were written, so RECENT is "two days ago" and always
# inside the window. NOW matches it (used where a test passes now= to activity()).
NOW = datetime.now(timezone.utc)
RECENT = (NOW - timedelta(days=2)).isoformat()


def run(coro):
    return asyncio.run(coro)


def verified(external_id: str, title: str, url: str | None = None, *, source: str = "careers_page",
             via: str = "careers_page", location: str | None = None, extra: dict | None = None,
             ats_provider: str | None = None) -> JobPosting:
    """A posting confirmed on the employer's own source a moment ago."""
    return JobPosting(
        domain="acme.com", ats_provider=ats_provider, source=source, external_id=external_id, title=title,
        url=url, location=location, raw={**(extra or {}), "_csg_validation": {
            "ownership": "verified", "current": "verified", "active_source": "live_careers_listing",
            "listing_fetched_at": RECENT, "retrieved_at": RECENT, "discovered_via": via}})


def entry(title: str, via: str = "careers_page") -> JobPosting:
    return verified(f"entry:{abs(hash(title)):x}", title, "https://acme.com/careers/open-positions/", via=via)


def page(title: str, number: int, **kwargs) -> JobPosting:
    return verified(f"link:{number}", title, f"https://acme.com/careers/open-positions/job/{number}/", **kwargs)


def titles(postings) -> list[str]:
    return sorted(p.title for p in postings)


# --------------------------------------------------------------------------
# 1. a placeholder expiry is not a closing date
# --------------------------------------------------------------------------

@pytest.mark.parametrize("placeholder", [
    "1970-02-01T00:00:00-05:00", "1970-01-01", "1900-01-01T00:00:00Z", "0001-01-01T00:00:00+05:00"])
def test_a_placeholder_expiry_date_does_not_close_a_job(placeholder):
    job = page("Customer Success Engineer", 7, extra={"validThrough": placeholder})
    assert activity(job, NOW).status == "verified_active"
    assert is_current_validated_posting(job, NOW)


@pytest.mark.parametrize("field", ["validThrough", "expiresAt", "expirationDate", "closedAt"])
def test_a_real_past_expiry_still_closes_a_job(field):
    job = page("Customer Success Engineer", 7, extra={field: "2026-06-30T00:00:00Z"})
    assert activity(job, NOW).status == "closed"


def test_a_future_or_missing_expiry_leaves_a_job_open():
    future_expiry = (NOW + timedelta(days=90)).isoformat()
    assert activity(page("A B", 1, extra={"validThrough": future_expiry}), NOW).status == "verified_active"
    assert activity(page("A B", 2), NOW).status == "verified_active"
    assert EARLIEST_REAL_EXPIRY.year == 2000      # the line between a placeholder and a date


def test_a_closed_status_is_still_closed_whatever_the_expiry_says():
    job = page("Customer Success Engineer", 7, extra={"validThrough": "1970-02-01T00:00:00Z", "status": "closed"})
    assert activity(job, NOW).status == "closed"


# --------------------------------------------------------------------------
# 2. a listing entry and the job's own page are one opening
# --------------------------------------------------------------------------

DATAROBOT_ENTRIES = [
    "Sales Lead Account Executive Remote Japan | Tokyo, Japan",
    "Professional Services Customer Success Engineer Remote Dubai",
    "Engineering Principal AI Engineer Remote Dubai",
    "Sales Business Development Representative Boston, MA, US | Boston",
]
DATAROBOT_PAGES = ["Lead Account Executive", "Customer Success Engineer", "Principal AI Engineer",
                   "Business Development Representative"]


def test_each_listing_entry_is_merged_into_its_own_job_page_and_the_richer_record_is_kept():
    postings = [entry(t) for t in DATAROBOT_ENTRIES] + [page(t, 100 + i) for i, t in enumerate(DATAROBOT_PAGES)]
    merged = merge_listing_entries(postings)
    assert titles(merged) == sorted(DATAROBOT_PAGES)
    assert all(p.external_id.startswith("link:") and p.url.endswith("/") and "/job/" in p.url for p in merged)


def test_a_listing_entry_with_no_page_of_its_own_stays_and_is_not_mistaken_for_a_job_link():
    merged = merge_listing_entries([entry("Security Staff Product Security Engineer multiple locations"),
                                    entry(DATAROBOT_ENTRIES[0]), page("Lead Account Executive", 1)])
    assert titles(merged) == ["Lead Account Executive", "Security Staff Product Security Engineer multiple locations"]
    lone = next(p for p in merged if p.external_id.startswith("entry:"))
    assert job_display.posting_url_kind(lone) == "listing"


def test_a_research_role_the_listing_confirmed_is_not_counted_beside_the_listing_entry():
    listed = entry("Product Principal Product Manager, AI Infrastructure and Orchestration")
    claimed = entry("Principal Product Manager, AI Infrastructure and Orchestration", via="research_stage")
    assert merge_listing_entries([claimed, listed]) == [listed]      # the company's own listing is kept


def test_two_openings_with_one_title_in_two_places_stay_two():
    two = [page("Customer Success Engineer", 1, location="Boston"), page("Customer Success Engineer", 2, location="Dubai")]
    assert len(merge_listing_entries(two)) == 2
    one_entry = merge_listing_entries(two + [entry("Customer Success Engineer Remote Dubai")])
    assert len(one_entry) == 2                      # one entry accounts for one page, never both
    three = merge_listing_entries(two + [entry("Customer Success Engineer Remote Dubai"),
                                         entry("Customer Success Engineer Boston, MA")])
    assert len(three) == 2


def test_one_job_page_accounts_for_one_listing_entry_not_every_entry_that_resembles_it():
    # Two cities list the same title; only one of them has a page of its own so far.
    merged = merge_listing_entries([page("Customer Success Engineer", 1),
                                    entry("Customer Success Engineer Remote Dubai"),
                                    entry("Customer Success Engineer Boston, MA")])
    assert len(merged) == 2 and sum(p.external_id.startswith("entry:") for p in merged) == 1


def test_a_more_senior_or_higher_level_job_is_another_opening():
    assert len(merge_listing_entries([page("Software Engineer", 1), entry("Senior Software Engineer Remote")])) == 2
    assert len(merge_listing_entries([page("Software Engineer", 1), entry("Software Engineer II Remote")])) == 2
    assert len(merge_listing_entries([page("Software Engineer", 1), entry("Software Engineer Remote")])) == 1


def test_a_one_word_title_never_absorbs_a_longer_one():
    assert len(merge_listing_entries([page("Security", 1), entry("Security Staff Product Security Engineer")])) == 2


def test_a_job_page_that_is_not_confirmed_open_absorbs_nothing():
    closed = page("Customer Success Engineer", 1, extra={"validThrough": "2026-01-01T00:00:00Z"})
    kept = merge_listing_entries([closed, entry("Customer Success Engineer Remote Dubai")])
    assert len(kept) == 2


def test_a_job_board_record_is_never_merged_by_this_rule():
    ats = verified("ats-1", "Customer Success Engineer", "https://boards.greenhouse.io/acme/jobs/1",
                   source="ats", via="ats", ats_provider="greenhouse")
    assert len(merge_listing_entries([ats, entry("Customer Success Engineer Remote Dubai")])) == 2


def test_the_stored_view_applies_the_same_rule_to_rows_stored_before_it_existed(monkeypatch):
    stored = [entry(t) for t in DATAROBOT_ENTRIES[:2]] + [
        page("Lead Account Executive", 1, extra={"validThrough": "1970-02-01T00:00:00-05:00"}),
        page("Customer Success Engineer", 2, extra={"validThrough": "1970-02-01T00:00:00-05:00"}),
    ]
    monkeypatch.setattr(db, "get_postings", lambda conn, domain: stored)
    shown = db.get_validated_postings(None, "acme.com")
    assert titles(shown) == ["Customer Success Engineer", "Lead Account Executive"]
    assert all(job_display.posting_url_kind(p) == "job" for p in shown)


# --------------------------------------------------------------------------
# 3. the regression itself: a DataRobot-shaped careers page, read end to end
# --------------------------------------------------------------------------

LISTING = "https://datarobot.com/careers/open-positions"


def job_ld(title: str, number: int, locality: str = "Boston", country: str = "US") -> str:
    data = {"@type": "JobPosting", "title": title, "validThrough": "1970-02-01T00:00:00-05:00",
            "identifier": {"@type": "PropertyValue", "name": "DataRobot", "value": str(number)},
            "hiringOrganization": {"@type": "Organization", "name": "DataRobot"},
            "jobLocation": {"@type": "Place", "address": {
                "@type": "PostalAddress", "addressLocality": locality, "addressCountry": country}}}
    return f"<html><h1>{title}</h1><script type='application/ld+json'>{json.dumps(data)}</script></html>"


def datarobot_web() -> Web:
    listing = (
        "<html><h2>Open Positions</h2><ul>"
        "<li>Sales Lead Account Executive Remote Japan | Tokyo, Japan</li>"
        "<li>Professional Services Senior Engagement Director Remote Saudi Arabia</li>"
        "<li>Security Staff Product Security Engineer multiple locations</li></ul>"
        "<div><a href='/careers/open-positions/job/102737/'>Lead Account Executive</a>"
        "<a href='/careers/open-positions/job/102768/'>Senior Engagement Director</a></div></html>")
    return Web(pages={
        LISTING: (200, listing),
        "https://datarobot.com/careers/open-positions/job/102737/": (200, job_ld("Lead Account Executive", 102737)),
        "https://datarobot.com/careers/open-positions/job/102768/": (200, job_ld("Senior Engagement Director", 102768)),
    })


def test_datarobot_counts_each_job_once_with_its_own_link_location_and_identifier():
    result = run(discover_jobs(datarobot_web(), company("datarobot.com", "DataRobot"), (None, None, None, LISTING)))

    counted = [p for p in result.postings if is_scoring_eligible(p)]
    assert titles(counted) == ["Lead Account Executive", "Security Staff Product Security Engineer multiple locations",
                               "Senior Engagement Director"]
    assert result.hiring_signal == "confirmed" and result.method == "careers_page"
    own = {p.title: p for p in counted if p.external_id.startswith("link:")}
    assert set(own) == {"Lead Account Executive", "Senior Engagement Director"}
    lead = own["Lead Account Executive"]
    assert lead.url == "https://datarobot.com/careers/open-positions/job/102737/"
    assert lead.location == "Boston, United States"                 # the page's own country, named in words
    assert lead.raw["source_job_id"] == "102737"                    # the employer's number is kept
    assert lead.raw["_csg_validation"]["discovered_via"] == "careers_page"
    assert result.ledger["dropped"]["listing_entry_merged"] == 2
    # the opening that has no page of its own keeps the listing address, and says so
    lone = next(p for p in counted if p.external_id.startswith("entry:"))
    assert job_display.posting_url_kind(lone) == "listing" and job_display.posting_url_kind(lead) == "job"


def test_a_job_page_with_a_real_past_expiry_is_not_counted_even_when_the_listing_still_shows_it():
    web = datarobot_web()
    expired = json.loads(re.search(r">(\{.*\})<", job_ld("Lead Account Executive", 102737)).group(1))
    expired["validThrough"] = "2026-01-15T00:00:00Z"
    web.pages["https://datarobot.com/careers/open-positions/job/102737/"] = (
        200, f"<html><h1>Lead Account Executive</h1><script type='application/ld+json'>{json.dumps(expired)}</script></html>")
    result = run(discover_jobs(web, company("datarobot.com", "DataRobot"), (None, None, None, LISTING)))
    counted = [p for p in result.postings if is_scoring_eligible(p)]
    assert "Lead Account Executive" not in titles(counted) or all(
        p.external_id.startswith("entry:") for p in counted if p.title == "Lead Account Executive")
    assert not any(p.external_id.startswith("link:") and p.title == "Lead Account Executive" for p in counted)


@pytest.mark.parametrize("country, expected", [("US", "Austin, TX, United States"), ("United States", "Austin, TX, United States"),
                                               ("DE", "Austin, TX, DE"), (None, "Austin, TX")])
def test_the_pages_country_is_part_of_the_location(country, expected):
    co = company("acme.com", "Acme")
    item = {"title": "Engineer", "identifier": "E-1", "hiringOrganization": {"name": "Acme"},
            "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": country}}}
    posting = jobs_discovery._jsonld_to_posting(co, item, "https://acme.com/careers/e-1")
    assert posting.location == expected and posting.raw["source_job_id"] == "E-1"


# --------------------------------------------------------------------------
# 4. where an opening came from, and what its link is
# --------------------------------------------------------------------------

def test_every_source_has_its_own_label():
    ats = verified("1", "Engineer", "https://boards.greenhouse.io/acme/jobs/1", source="ats", via="ats", ats_provider="greenhouse")
    workday = verified("2", "Engineer", "https://acme.wd5.myworkdayjobs.com/x/job/1", source="ats", via="ats", ats_provider="workday")
    careers = page("Engineer", 3)
    grounded = page("Engineer", 4, via="grounded_search")
    lead = verified("search:5", "Engineer", "https://acme.com/jobs/5", source="web_search", via="grounded_search")
    research = verified("research:6", "Engineer", "https://acme.com/careers", source="web_search", via="research_stage")
    assert [job_display.posting_source_label(p) for p in (ats, workday, careers, grounded, lead, research)] == [
        "Greenhouse", "Workday", "Careers page", "Google Search", "Google Search", "Research lead"]


def test_a_company_is_labelled_by_where_its_roles_were_found_and_never_by_nothing_when_one_is_known():
    label = job_display.discovery_source_label
    assert label("greenhouse", "ats") == "Greenhouse"
    assert label("ukg", "ats") == "UKG Pro Recruiting"
    assert label(None, "careers_page") == "Careers page"
    assert label(None, "web_search") == "Google Search"
    assert label(None, "unknown") is None and label(None, None) is None


def test_a_general_careers_page_is_never_presented_as_a_job_link():
    kind = job_display.posting_url_kind
    assert kind(entry("Customer Success Engineer Remote Dubai")) == "listing"
    assert kind(page("Customer Success Engineer", 1)) == "job"
    assert kind(verified("search:1", "Data Engineer", "https://acme.com/careers", source="web_search")) == "listing"
    assert kind(verified("search:2", "Data Engineer", "https://acme.com/careers/jobs/4821", source="web_search")) == "job"
    assert kind(verified("search:3", "Data Engineer", None, source="web_search")) == "none"
    ats = verified("9", "Engineer", "https://boards.greenhouse.io/acme/jobs/9", source="ats", via="ats", ats_provider="greenhouse")
    assert kind(ats) == "job"


def test_the_python_and_dashboard_wording_agree():
    source = (Path(__file__).resolve().parents[2] / "Dashboard" / "src" / "jobDiscovery.ts").read_text(encoding="utf-8")
    for provider, name in job_display.PROVIDER_NAMES.items():
        assert f'{provider}: "{name}"' in source, provider
    for text in (job_display.CAREERS_PAGE, job_display.GOOGLE_SEARCH, job_display.RESEARCH_LEAD):
        assert f'"{text}"' in source, text


# --------------------------------------------------------------------------
# 5. Hiring Models receives the openings, their addresses and their locations
# --------------------------------------------------------------------------

def test_openings_that_share_a_listing_address_are_each_evidence_not_one():
    rows = [entry("Customer Success Engineer Remote Dubai"), entry("Principal AI Engineer Remote Dubai")]
    first, second = (_role_link_evidence(p) for p in rows)
    assert first and second and first.evidence_id != second.evidence_id
    assert first.claim["url_kind"] == "listing" and all(_listing_only(p) for p in rows)


def test_a_job_pages_evidence_is_unchanged_and_carries_its_location_for_regional_hiring():
    boston = page("Customer Success Engineer", 1, location="Boston, MA, United States")
    link = _role_link_evidence(boston)
    assert link and "url_kind" not in link.claim and link.source_url == boston.url
    located = _posting_location_evidence(boston, "acme.com")
    assert located and located.claim["regions"] == ["onshore"] and located.source_name == "company careers page"
    assert _posting_location_evidence(page("Engineer", 2, location="Boston"), "acme.com") is None   # no region stated


def test_hiring_evidence_is_not_evidence_of_openness_to_external_staffing():
    # The generator reads a posting's place and address; it never reads "we use staffing agencies" from one.
    boston = page("Customer Success Engineer", 1, location="Boston, MA, United States")
    evidence = [_role_link_evidence(boston), _posting_location_evidence(boston, "acme.com"),
                _service_fit_evidence(boston)]
    assert {e.criterion for e in evidence if e} <= {"role_link", "automatic_role_location", "service_fit"}
    assert not any("staffing" in json.dumps(e.claim).lower() for e in evidence if e)
