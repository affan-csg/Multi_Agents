"""Old and undated evidence must not confirm what is true now.

Every company, person, page and number here is invented; nothing is fetched
from the network. Dates are relative to today, because evidence lapses against
the real date.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from csg import claim_matching as cm
from csg import evidence_strength, freshness, handoff
from csg.research_assessment_generation import _company_research_evidence

from test_page_confirmation import NOW, SITE, check, company, confirm, evidence, grade, leader, page

TODAY = NOW.date()
OLD = TODAY - timedelta(days=1000)
RECENT = TODAY - timedelta(days=40)
PRESS = "https://techcrunch.com"


def dated(url_date) -> str:
    return f"{PRESS}/{url_date:%Y/%m/%d}/zentrix-news/"


def article(body: str, published=None, modified=None, kind="NewsArticle") -> str:
    data = {"@type": kind}
    if published:
        data["datePublished"] = published.isoformat()
    if modified:
        data["dateModified"] = modified.isoformat()
    return page(f'<script type="application/ld+json">{json.dumps(data)}</script>{body}', "Zentrix news")


HEADCOUNT = "<p>Zentrix has 170 employees.</p>"
CEO = "<p>Mara Quill, Chief Executive Officer of Zentrix, spoke.</p>"
CEO_ON_PRESS = "<p>Zentrix chief Mara Quill, Chief Executive Officer, spoke.</p>"


def row(target, index=0):
    return check(target, index)["values"][0]


# --- present-tense claims ---------------------------------------------------------

@pytest.mark.parametrize("field,item,body", [
    ("employee_range", lambda url: evidence("employee_range", "170", url, tier=3), HEADCOUNT),
    ("leadership", lambda url: leader(url=url, tier=3), CEO_ON_PRESS),
])
def test_an_old_article_does_not_confirm_a_present_claim(field, item, body):
    url = dated(OLD)
    target = company(item(url))
    confirm(target, {url: article(body, published=OLD)})
    record = row(target)
    assert record["result"] == cm.STATED_HISTORICAL, record
    assert (record["currency"], record["claim_kind"]) == ("historical", "current_state")
    assert record["evidence_date"] == OLD.isoformat() and record["date_basis"] == "publication date"
    assert check(target)["page_published"] == OLD.isoformat()
    assert grade(target, field) == "historical_only"
    # The fact is kept and shown as old, not refuted.
    assert evidence_strength.page_refutation(target.model_dump(mode="json"), field) is None
    assert target.research_evidence[0]["claim"]
    rows = _company_research_evidence(target)   # empty where the field is no criterion
    assert all(r.evidence_status == "inferred" for r in rows) and (rows or field != "leadership")


def test_an_old_article_edited_recently_is_still_old():
    url = f"{PRESS}/news/zentrix-grows"
    target = company(evidence("employee_range", "170", url, tier=3))
    confirm(target, {url: article(HEADCOUNT, published=OLD, modified=RECENT)})
    assert row(target)["result"] == cm.STATED_HISTORICAL


def test_a_recent_article_confirms():
    url = dated(RECENT)
    target = company(evidence("employee_range", "170", url, tier=3))
    confirm(target, {url: article(HEADCOUNT, published=RECENT)})
    assert row(target)["result"] == cm.CONFIRMED and row(target)["currency"] == "current"
    assert row(target)["valid_until"] == (RECENT + timedelta(days=365)).isoformat()
    assert grade(target, "employee_range") == "page_confirmed"


def test_the_date_a_statement_gives_outranks_a_fresh_page():
    url = "https://en.wikipedia.org/wiki/Zentrix"
    target = company(evidence("employee_range", "170", url, tier=3))
    body = f"<p>Zentrix had 170 employees as of {OLD.year}.</p>"
    confirm(target, {url: article(body, modified=RECENT, kind="Article")})
    assert row(target)["result"] == cm.STATED_HISTORICAL
    assert row(target)["date_basis"] == "the date the statement gives"


def test_a_third_party_page_without_a_date_leaves_the_date_unknown():
    url = f"{PRESS}/company/zentrix"
    target = company(evidence("employee_range", "170", url, tier=3))
    confirm(target, {url: page(HEADCOUNT, "Zentrix profile")})
    assert row(target)["result"] == cm.STATED_UNDATED and row(target)["currency"] == "date_unknown"
    data = target.model_dump(mode="json")
    outcome = data["research_outcomes"]["employee_range"]
    grades = evidence_strength.claim_grades(data, "employee_range", outcome, data["research_evidence"])
    assert list(grades.values()) == ["date_unknown"]
    assert not grade(target, "employee_range").startswith("page_confirmed")


def test_the_companys_own_standing_page_speaks_for_today():
    target = company(leader(url=f"{SITE}/about"))
    confirm(target, {f"{SITE}/about": page("<h3>Mara Quill</h3><p>Chief Executive Officer</p>")})
    assert row(target)["result"] == cm.CONFIRMED
    assert row(target)["date_basis"] == "the company's own standing page, read now"


def test_the_companys_own_old_announcement_does_not():
    url = f"{SITE}/news/{OLD:%Y/%m}/mara-quill"
    target = company(leader(url=url))
    confirm(target, {url: page(CEO, "Zentrix appoints a leader")})
    assert row(target)["result"] == cm.STATED_HISTORICAL


# --- historical facts stay facts ----------------------------------------------------

@pytest.mark.parametrize("field,value,body", [
    ("funding", "$150 million Series D", "<p>Zentrix raised $150M in its Series D round.</p>"),
    ("parent_company", "Orbital Group", "<p>Zentrix was acquired by Orbital Group.</p>"),
    ("revenue", f"$40 million in {OLD.year}", "<p>Zentrix reported revenue of $40 million.</p>"),
])
def test_an_old_page_still_confirms_a_historical_fact(field, value, body):
    url = dated(OLD)
    target = company(evidence(field, value, url, tier=3))
    confirm(target, {url: article(body, published=OLD)})
    assert row(target)["result"] == cm.CONFIRMED, row(target)
    assert (row(target)["claim_kind"], row(target)["currency"]) == ("historical_fact", "historical")
    assert grade(target, field) == "page_confirmed"


# --- old pages cannot overturn ------------------------------------------------------

def test_an_old_page_cannot_contradict_a_present_headcount():
    url = dated(OLD)
    target = company(evidence("employee_range", "900", url, tier=3))
    confirm(target, {url: article("<p>Zentrix has 120 employees.</p>", published=OLD)})
    assert row(target)["result"] == cm.INCONCLUSIVE and "disagrees" in row(target)["reason"]


def test_a_recent_page_still_contradicts():
    url = dated(RECENT)
    target = company(evidence("employee_range", "900", url, tier=3))
    confirm(target, {url: article("<p>Zentrix has 120 employees.</p>", published=RECENT)})
    assert row(target)["result"] == cm.CONTRADICTED


def test_having_left_a_role_stays_true_however_old_the_page():
    url = dated(OLD)
    target = company(leader(url=url, tier=3))
    body = "<p>Zentrix said Mara Quill, former Chief Executive Officer, now advises.</p>"
    confirm(target, {url: article(body, published=OLD)})
    assert row(target)["result"] == cm.CONTRADICTED


# --- without reading, and as time passes ---------------------------------------------

def test_a_dated_link_that_cannot_be_read_is_not_current_support():
    target = company(evidence("employee_range", "170", dated(OLD), tier=2))
    assert grade(target, "employee_range") == "historical_only"   # before any request
    confirm(target)                                               # every page is a 404
    assert row(target)["result"] == cm.UNAVAILABLE and row(target)["currency"] == "historical"
    assert grade(target, "employee_range") == "historical_only"


def test_an_undated_unread_link_keeps_its_grounded_standing():
    target = company(evidence("employee_range", "170", f"{PRESS}/company/zentrix", tier=2))
    confirm(target)
    assert grade(target, "employee_range") == "grounded_authoritative"


def test_a_confirmation_lapses_when_its_window_ends():
    target = company(leader(url=f"{SITE}/about"))
    confirm(target, {f"{SITE}/about": page("<h3>Mara Quill</h3><p>CEO</p>")},
            now=NOW - timedelta(days=400))
    assert check(target)["result"] == cm.CONFIRMED          # what was recorded then
    assert grade(target, "leadership") == "historical_only"  # what it supports now


def test_old_evidence_does_not_count_towards_the_gate():
    url = dated(OLD)
    target = company(evidence("employee_range", "170", url, tier=2))
    reasons = {r["code"]: r["detail"] for r in handoff.research_reasons(target)}
    assert "out-of-date sources: employee_range" in reasons["research_evidence_weak"]
    assert (handoff.MIN_CORE_COVERAGE, handoff.MIN_SUPPORTED_SHARE) == (0.75, 0.40)


# --- reading dates ---------------------------------------------------------------------

@pytest.mark.parametrize("url,html,expected", [
    (f"{PRESS}/a", '<meta property="article:published_time" content="2024-02-03T10:00:00Z">', "2024-02-03"),
    (f"{PRESS}/a", "<p>Published: March 4, 2024</p>", "2024-03-04"),
    ("https://www.prnewswire.com/news-releases/x", "<p>LEEDS, March 5, 2024 /PRNewswire/ -- Zentrix</p>",
     "2024-03-05"),
    (f"{PRESS}/2024/03/06/x", "<p>text</p>", "2024-03-06"),
    (f"{PRESS}/a", "<p>Founded on 1 May 2012, the firm grew.</p>", None),
])
def test_publication_dates_are_read_where_a_page_gives_them(url, html, expected):
    document = cm.read_document(url, f"<html><body>{html}</body></html>")
    found = freshness.page_dates(url, document.blocks, document.meta, document.structured).published
    assert (found.isoformat() if found else None) == expected


MENU = "".join(f"<li>Menu entry {n}</li>" for n in range(150))


@pytest.mark.parametrize("body,expected", [
    (f"{MENU}<h1>Zentrix announces a new platform</h1><p>April 16, 2025</p><p>Text.</p>", "2025-04-16"),
    (f"{MENU}<p>LEEDS, April 17, 2025 – Zentrix today announced a platform.</p>", "2025-04-17"),
    (f"{MENU}<p>BOSTON, MA — February 18, 2026 — Zentrix surpassed it.</p>", "2026-02-18"),
    (f"<h1>Zentrix announces a new platform</h1>{MENU}<p>May 2, 2021</p>", None),   # a distant list
])
def test_an_announcement_is_dated_below_a_long_menu(body, expected):
    url = f"{SITE}/newsroom/press-releases/zentrix-announces"
    document = cm.read_document(url, f"<html><head><title>x</title></head><body>{body}</body></html>")
    found = freshness.page_dates(url, document.blocks, document.meta, document.structured,
                                 document.heading).published
    assert (found.isoformat() if found else None) == expected


@pytest.mark.parametrize("passage,year", [
    ("Employees: 170 (2023)[1]", 2023),
    ("As of March 2022, Zentrix had 170 employees.", 2022),
    ("Founded in 2016, Zentrix has 170 employees.", None),
])
def test_only_a_dating_phrase_dates_a_statement(passage, year):
    found = freshness.statement_date(passage)
    assert (found.year if found else None) == year
