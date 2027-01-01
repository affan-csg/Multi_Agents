"""Cross-field checks: old sources, disagreeing figures, and words that mislead. All offline."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from csg import claim_matching as cm
from csg import claim_quality, consistency, dossier, job_intelligence, page_confirmation
from csg.models import Company, JobPosting, ProvenanceValue

OLD = "https://fieldstone.example/blog/announcing-our-expansion"


def company(**values) -> Company:
    c = Company(domain="fieldstone.example", name="Fieldstone Manufacturing")
    c.research_outcomes = {name: {"status": "accepted_and_mapped", "value": value} for name, value in values.items()}
    return c


def cite(c, field, url, claim=None):
    c.research_evidence.append({"field": field, "claim": claim or {field: c.research_outcomes[field]["value"]},
                                "source_url": url, "excerpt": "x"})


class Reader:
    def __init__(self, pages):
        self.pages, self.read_urls = pages, []

    def read(self, url):
        async def go():
            self.read_urls.append(url)
            if url in self.pages:
                return page_confirmation.PageRead(url, 200, cm.read_document(url, self.pages[url]))
            return page_confirmation.PageRead(url, 403, None, "http 403")

        return asyncio.ensure_future(go())

    async def __aexit__(self, *_exc):
        return None


def article(days_old):
    when = (date.today() - timedelta(days=days_old)).isoformat()
    return (f'<html><head><meta property="article:published_time" content="{when}"></head>'
            f"<body><article><p>Fieldstone customers include Oak Foods.</p></article></body></html>"), when


# --- how old the source is -------------------------------------------------------------------

def test_a_present_tense_fact_from_an_old_article_is_dated():
    c = company(customers=["Oak Foods"])
    cite(c, "customers", OLD)
    html, when = article(days_old=2900)
    assert asyncio.run(consistency.date_sources(c, reader=Reader({OLD: html}))) == {"customers": when}
    assert c.research_outcomes["customers"]["value"] == ["Oak Foods"], "the value itself is never changed"
    assert f"as of {when[:7]}" in consistency.display_note(c, "customers", "Oak Foods")


@pytest.mark.parametrize("pages", [
    {OLD: article(days_old=60)[0]},                                         # recent
    {},                                                                    # could not be read
    {OLD: "<html><body><p>Fieldstone customers include Oak Foods.</p></body></html>"},  # says no date
])
def test_nothing_is_claimed_about_age_without_an_old_date(pages):
    c = company(customers=["Oak Foods"])
    cite(c, "customers", OLD)
    assert asyncio.run(consistency.date_sources(c, reader=Reader(pages))) == {}


def test_history_is_not_dated_as_stale():
    c = company(founded_year=1987, founders=["R. Field"])
    cite(c, "founded_year", OLD)
    reader = Reader({OLD: article(days_old=3000)[0]})
    assert asyncio.run(consistency.date_sources(c, reader=reader)) == {} and reader.read_urls == []


# --- headcount -----------------------------------------------------------------------------------

def headcount(number, band=None, trend=None):
    c = company(employee_range=band or number, **({"hiring_trends": trend} if trend else {}))
    c.employee_count = ProvenanceValue(value=number, source="gemini_grounded_search", url="https://a.example/x")
    if band:
        cite(c, "employee_range", "https://b.example/y", {"employee_range": band})
    return c


@pytest.mark.parametrize("c", [
    headcount(348, band="501-1000 employees"),
    headcount(4000, trend=f"Fieldstone had 1,200 employees in {datetime.now(timezone.utc).year}."),
])
def test_two_headcounts_that_cannot_both_be_true_are_reported(c):
    assert consistency.review(c).get("headcount")
    assert "sources disagree" in consistency.display_note(c, "employee_range", "about this many")


@pytest.mark.parametrize("c", [
    headcount(938, band="501-1,000 employees"),
    headcount(1972, trend="Headcount grew to 1,695 employees."),
    headcount(40),
])
def test_close_or_single_figures_are_not_a_disagreement(c):
    assert "headcount" not in consistency.review(c)


@pytest.mark.parametrize("sentence", [
    "Fieldstone grew from 500 employees to its present size.",
    "Fieldstone had 528 employees in October 2024.",
    "Fieldstone reported 410 employees as of 2023.",
])
def test_a_past_headcount_is_not_a_disagreement(sentence):
    assert "headcount" not in consistency.review(headcount(1300, trend=sentence))


# --- funding wording -----------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["$12 million Series Junior", "Series Preferred round"])
def test_a_filing_label_is_recognised(text):
    assert consistency.unannounced_label(text)


@pytest.mark.parametrize("text", ["$40M Series B", "Series A-1", "Series Seed", "Series C+ extension",
                                  "closed a Series funding round", "$5M seed round", "Series AA"])
def test_ordinary_round_names_are_left_alone(text):
    assert consistency.unannounced_label(text) is None


def test_a_filing_label_is_not_shown_as_a_round():
    c = company(funding="$8 million Series Junior", funding_rounds=["Mar 2019 Series A", "Jun 2021 Series B"])
    consistency.review(c)
    shown = consistency.display_note(c, "funding", "$8 million Series Junior")
    assert "Series Junior" not in shown and "Jun 2021 Series B" in shown


def test_a_listed_companys_private_round_is_labelled():
    c = company(funding="$90 million")
    c.company_type = ProvenanceValue(value="public_company", source="gemini_grounded_search", url="https://a.example")
    assert "publicly listed" in consistency.display_note(c, "funding", "$90 million")


# --- open roles and hiring fit ----------------------------------------------------------------------

@pytest.mark.parametrize("roles", [
    ["Engineering", "Revenue", "People", "Product Design"],
    ["Corporate", "Retail and Opticianry", "Optometry", "Optical Labs"],
    ["Clinical", "Finance"],
])
def test_team_names_are_not_job_titles(roles):
    assert consistency.only_departments(roles)


@pytest.mark.parametrize("roles", [
    ["Account Executive", "Finance"], ["Registered Nurse"], ["Staff Software Engineer"], ["CNC Machinists"], [],
])
def test_a_list_with_a_job_in_it_is_a_list_of_jobs(roles):
    assert not consistency.only_departments(roles)


def posting(title):
    return JobPosting(domain="fieldstone.example", external_id=title, title=title, source="ats",
                      provider="greenhouse", url=f"https://boards.example/{title.replace(' ', '-')}")


def test_the_companys_own_job_board_is_shown_instead_of_a_guess():
    from datetime import datetime, timezone

    c = company(open_roles=["Engineering"])
    c.research_outcomes["_job_intelligence"] = job_intelligence.build(
        [posting("Controls Engineer"), posting("Plant Manager")], datetime.now(timezone.utc))
    consistency.review(c)
    shown = consistency.display_note(c, "open_roles", "Engineering")
    assert shown.startswith("2 open on the company's job board") and "Controls Engineer" in shown


@pytest.mark.parametrize("line", [
    "Build and lead a team of engineers and contractors through hiring, coaching and feedback",
    "You will manage external contractors across three sites",
    "Recruit and mentor software engineers",
])
def test_a_job_advert_duty_is_not_a_staffing_signal(line):
    assert "job description" in claim_quality.hiring_fit_problem(line)


@pytest.mark.parametrize("statement", [
    "Fieldstone uses contractors for its controls engineering.",
    "Fieldstone is hiring software engineers in Leeds.",
    "Fieldstone works with an outsourcing partner on its data platform.",
])
def test_a_statement_about_the_companys_staffing_still_counts(statement):
    assert claim_quality.hiring_fit_problem(statement) is None


def test_the_dossier_shows_the_qualification_beside_the_value():
    c = company(funding="$8 million Series Junior")
    cite(c, "funding", "https://a.example/filing")
    consistency.review(c)
    entries = [e for s in dossier.build_dossier(c)["sections"] for e in s.get("entries", s.get("fields", []))]
    funding = next(e for e in entries if e.get("field") == "funding")
    assert "database filing" in funding["display"]
