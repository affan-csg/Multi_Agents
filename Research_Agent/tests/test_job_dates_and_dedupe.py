"""Posting dates a careers page prints as text, and the title rules that decide "the same job".

DataRobot prints ``"Posting Date: 11/19/2026"`` where schema.org wants an ISO date, so its jobs had no
date at all. The title rules were reviewed against pairs that must stay two jobs and pairs that must
merge; the first list found real false matches ("Account Executive, East" and "..., West" scored 0.95).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from csg import jobs_discovery
from csg.ats._common import parse_listed_date
from csg.jobs_discovery import discover_jobs, is_scoring_eligible
from csg.posting_validation import merge_listing_entries, same_opening
from csg.research_jobs import same_title
from jobweb import Web, company
from test_job_source_display import entry, page, titles

TODAY = datetime(2026, 12, 13, 12, 0)


# --------------------------------------------------------------------------
# 1. dates a page prints as text
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Posting Date: 11/19/2026", datetime(2026, 11, 19)),        # the DataRobot form: 19 is not a month
    ("11/19/2026", datetime(2026, 11, 19)),
    ("Posted on 1/25/2026", datetime(2026, 1, 25)),
    ("Posted: 2026-11-19", datetime(2026, 11, 19)),
    ("2026-11-19T10:30:00Z", datetime(2026, 11, 19, 10, 30)),    # ISO is read exactly as before
    ("19/11/2026", datetime(2026, 11, 19)),                      # 19 is not a month: day first
    ("25/1/2026", datetime(2026, 1, 25)),
    ("12/20/2026", datetime(2026, 12, 20)),                      # certain, so kept even though it is ahead of today
    ("03/03/2026", datetime(2026, 3, 3)),                        # the same either way round
    ("12/12/2026", datetime(2026, 12, 12)),
])
def test_a_printed_posting_date_is_read_when_its_order_is_certain(text, expected):
    assert parse_listed_date(text) == expected


@pytest.mark.parametrize("text", [
    "03/04/2026",                     # 4 March or 3 April
    "Posting Date: 03/04/2026",
    "1/2/2026",
    "12/11/2026",                     # 11 December or 12 November; being in the past either way does not settle it
    "11/12/2026",
    "01/05/2024",
])
def test_an_ambiguous_printed_date_is_no_date_not_a_guess(text):
    assert parse_listed_date(text) is None


@pytest.mark.parametrize("text", [None, "", "Posting Date: soon", "13/13/2026", "02/30/2026", "1/2/1999", "yesterday",
                                  "30/02/2026", "0/5/2026"])
def test_text_with_no_possible_date_is_no_date_never_a_guess(text):
    assert parse_listed_date(text) is None


def test_a_json_ld_job_keeps_its_printed_date_and_the_pages_wording():
    item = {"title": "Engineer", "identifier": "E-1", "hiringOrganization": {"name": "Acme"},
            "datePosted": "Posting Date: 11/19/2026"}
    posting = jobs_discovery._jsonld_to_posting(company("acme.com", "Acme"), item, "https://acme.com/careers/e-1")
    assert posting.posted_at == datetime(2026, 11, 19)
    assert posting.raw["date_posted_text"] == "Posting Date: 11/19/2026"
    iso = jobs_discovery._jsonld_to_posting(company("acme.com", "Acme"), {**item, "datePosted": "2026-11-19"},
                                            "https://acme.com/careers/e-1")
    assert iso.posted_at == datetime(2026, 11, 19) and "date_posted_text" not in iso.raw
    ambiguous = jobs_discovery._jsonld_to_posting(company("acme.com", "Acme"), {**item, "datePosted": "Posting Date: 03/04/2026"},
                                                  "https://acme.com/careers/e-1")
    assert ambiguous.posted_at is None            # 4 March or 3 April: not guessed
    unreadable = jobs_discovery._jsonld_to_posting(company("acme.com", "Acme"), {**item, "datePosted": "Posting Date: soon"},
                                                   "https://acme.com/careers/e-1")
    assert unreadable.posted_at is None and "date_posted_text" not in unreadable.raw


LISTING = "https://datarobot.com/careers/open-positions"


def dated_web(posted: str) -> Web:
    data = {"@type": "JobPosting", "title": "Lead Account Executive", "datePosted": f"Posting Date: {posted}",
            "validThrough": "1970-02-01T00:00:00-05:00", "identifier": {"value": "102737"},
            "hiringOrganization": {"name": "DataRobot"},
            "jobLocation": {"address": {"addressLocality": "Boston", "addressCountry": "US"}}}
    job = f"<html><h1>Lead Account Executive</h1><script type='application/ld+json'>{json.dumps(data)}</script></html>"
    listing = "<html><div><a href='/careers/open-positions/job/102737/'>Lead Account Executive</a></div></html>"
    return Web(pages={LISTING: (200, listing), "https://datarobot.com/careers/open-positions/job/102737/": (200, job)})


def run_datarobot(posted: str):
    return asyncio.run(discover_jobs(dated_web(posted), company("datarobot.com", "DataRobot"), (None, None, None, LISTING)))


def test_a_recent_printed_date_is_on_the_job_and_the_job_counts():
    when = datetime.now() - timedelta(days=10)
    while when.day <= 12:                         # a day above 12 is what makes the printed date certain
        when -= timedelta(days=1)
    recent = when.strftime("%m/%d/%Y")
    result = run_datarobot(recent)
    job = next(p for p in result.postings if p.external_id.startswith("link:"))
    assert is_scoring_eligible(job) and job.posted_at is not None
    assert (datetime.now() - job.posted_at).days <= 23
    assert job.location == "Boston, United States"


def test_a_printed_date_is_judged_by_the_same_freshness_rule_as_an_iso_date():
    # A careers-page job posted long ago is not counted as current (it is not on a board that
    # vouches for it). Before the date was readable it carried no date and was counted.
    old = run_datarobot("01/25/2024")
    job = next(p for p in old.postings if p.external_id.startswith("link:"))
    assert job.posted_at == datetime(2024, 1, 25) and not is_scoring_eligible(job)


def test_an_ambiguous_printed_date_leaves_the_job_undated_so_it_is_not_aged_out_by_a_guess():
    # "01/05/2024" could be 5 January or 1 May 2024; neither is assumed. The job keeps no date, as
    # before dates were read at all, and the page's wording is not turned into a freshness verdict.
    result = run_datarobot("01/05/2024")
    job = next(p for p in result.postings if p.external_id.startswith("link:"))
    assert job.posted_at is None and is_scoring_eligible(job)


# --------------------------------------------------------------------------
# 2. titles that must stay two jobs, and titles that are one
# --------------------------------------------------------------------------

DIFFERENT_JOBS = [
    ("Account Executive, East", "Account Executive, West"),          # found at 0.95 by the old matcher
    ("Account Executive", "Enterprise Account Executive"),
    ("Account Executive", "Strategic Account Executive Remote"),
    ("Account Executive", "Account Executive, Enterprise"),
    ("Account Executive", "Account Executive Manager"),
    ("Customer Success Manager", "Technical Customer Success Manager"),
    ("Software Engineer", "Software Engineer, Infrastructure"),
    ("Software Engineer, Backend", "Software Engineer, Frontend"),
    ("Software Engineer", "Software Engineer II"),
    ("Software Engineer I", "Software Engineer II"),
    ("Software Engineer 2", "Software Engineer 3"),
    ("Software Engineer", "Senior Software Engineer"),
    ("Product Manager", "Technical Product Manager"),
    ("Product Manager", "Group Product Manager"),
    ("Security Engineer", "Application Security Engineer"),
    ("Account Manager", "Key Account Manager"),
    ("Marketing Manager", "Field Marketing Manager"),
    ("Backend Engineer", "Backend Engineer Intern"),
    ("Data Scientist", "Principal Data Scientist"),
    ("Sales Manager - NY", "Sales Manager - LA"),
    ("Senior Software Engineer, Payments Platform Infrastructure Team",
     "Senior Software Engineer, Payments Platform Infrastructure Tools"),
]
THE_SAME_JOB = [
    ("Backend Engineer", "Backend Engineer - Remote"),
    ("Data Engineer", "Data Engineer (Remote)"),
    ("Sofware Engineer", "Software Engineer"),                       # a misspelling is still one job
    ("Customer Succes Engineer", "Customer Success Engineer"),
    ("Lead Account Executive", "Sales Lead Account Executive Remote Japan | Tokyo, Japan"),
    ("Customer Success Engineer", "Professional Services Customer Success Engineer Remote Dubai"),
    ("Principal AI Engineer", "Engineering Principal AI Engineer Remote Dubai"),
    ("Senior Engagement Director", "Professional Services Senior Engagement Director Remote Saudi Arabia"),
    ("Business Development Representative", "Sales Business Development Representative Boston, MA, US | Boston"),
    ("Principal Product Manager, AI Infrastructure and Orchestration",
     "Product Principal Product Manager, AI Infrastructure and Orchestration"),
]


@pytest.mark.parametrize("a, b", DIFFERENT_JOBS)
def test_two_different_jobs_are_never_one(a, b):
    assert not same_opening(a, b) and not same_opening(b, a)
    assert not same_title(a, b) and not same_title(b, a)


@pytest.mark.parametrize("a, b", THE_SAME_JOB)
def test_one_job_named_twice_is_one(a, b):
    assert same_opening(a, b) and same_opening(b, a)


def test_the_fuzzy_match_allows_a_misspelt_word_but_not_another_word():
    assert same_title("Sofware Engineer II", "Software Engineer II")
    assert not same_title("Account Executive, East", "Account Executive, West")
    assert not same_title("Account Executive, North", "Account Executive, South")
    assert not same_title("Account Executive, Central", "Account Executives, Central Region")   # a word count differs


def test_the_closest_wording_pairs_first():
    # "Enterprise Account Executive" has a page of its own: its listing entry is that page's, and the
    # page titled "Account Executive" does not take it.
    both = [page("Account Executive", 1), page("Enterprise Account Executive", 2),
            entry("Enterprise Account Executive Remote US")]
    assert titles(merge_listing_entries(both)) == ["Account Executive", "Enterprise Account Executive"]
    assert [p.external_id for p in merge_listing_entries(both)] == ["link:1", "link:2"]


def test_a_page_its_listing_entry_and_a_research_claim_are_one_opening():
    kept = merge_listing_entries([
        entry("Principal Product Manager, AI Infrastructure and Orchestration", via="research_stage"),
        entry("Product Principal Product Manager, AI Infrastructure and Orchestration"),
        page("Principal Product Manager, AI Infrastructure and Orchestration", 7)])
    assert len(kept) == 1 and kept[0].external_id == "link:7"


def test_a_page_and_its_entry_do_not_swallow_a_second_opening_that_resembles_them():
    kept = merge_listing_entries([page("Customer Success Engineer", 1), entry("Customer Success Engineer Remote Dubai"),
                                  entry("Customer Success Engineer Boston, MA")])
    assert len(kept) == 2


def test_what_a_listing_adds_to_a_title_is_short():
    assert same_opening("Account Executive", "Sales Account Executive Remote")
    assert not same_opening("Account Executive", "Alpha Beta Gamma Delta Account Executive")        # 4 words before
    assert not same_opening("Account Executive",
                            "Sales Account Executive one two three four five six seven eight nine")  # 9 words after


def test_a_page_takes_the_listing_entry_closest_to_its_own_title_and_leaves_the_other_standing():
    far = entry("Data Engineer Remote Boston, MA, US | Boston")
    near = entry("Data Engineer Remote")
    kept = merge_listing_entries([far, near, page("Data Engineer", 1)])      # the far one is listed first
    assert [p.title for p in kept if p.external_id.startswith("entry:")] == ["Data Engineer Remote Boston, MA, US | Boston"]
    assert len(kept) == 2
