"""Who the leaders are: held names are confirmed by evidence, and nobody is current before they start.

Offline: pages come from a fake reader.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from csg import claim_matching as cm
from csg import dossier, page_confirmation, recency, recovery
from csg.models import Company

WIRE = "https://www.prnewswire.com/news-releases/harbor-health-names-finance-chief.html"
NEWS = "https://regionalbusinessjournal.example/harbor-health-finance-chief"
BLOG = "https://some-blog.example/people-moves"


class Reader:
    def __init__(self, pages):
        self.pages = pages

    def read(self, url):
        async def go():
            if url in self.pages:
                return page_confirmation.PageRead(url, 200, cm.read_document(url, self.pages[url]))
            return page_confirmation.PageRead(url, 403, None, "http 403")

        return asyncio.ensure_future(go())

    async def __aexit__(self, *_exc):
        return None


def person(name, title, url, **extra):
    return {"field": "leadership", "criterion": "company_leadership", "claim": {"name": name, "title": title},
            "source_url": url, "excerpt": f"{name} is {title} of Harbor Health.", **extra}


def company(held, *, changes=(), shown=()):
    c = Company(domain="harborhealth.org", name="Harbor Health")
    c.research_evidence = list(shown) or [person("Lee Okafor", "Chief Executive Officer",
                                                 "https://harborhealth.org/team")]
    c.research_outcomes = {"leadership": {"status": "accepted_and_mapped", "unconfirmed_people": list(held)}}
    if changes:
        c.research_outcomes[recency.CHANGES_KEY] = {"items": list(changes)}
    return c


def confirm(c, pages):
    return asyncio.run(recovery.confirm_held_people(c, reader=Reader(pages)))


def shown(c):
    return {i["claim"]["name"] for i in recency.leaders(c)}


def page(sentence, days_old: int | None = 30):
    published = "" if days_old is None else (
        f'<meta property="article:published_time" content="{(date.today() - timedelta(days=days_old)).isoformat()}">')
    return (f"<html><head><title>Harbor Health appointment</title>{published}</head>"
            f"<body><article><p>{sentence}</p></article></body></html>")


STATES_IT = "Harbor Health today announced that Dana Ruiz is its Chief Financial Officer."


def test_a_held_name_is_shown_when_the_page_it_cites_states_it():
    c = company([person("Dana Ruiz", "Chief Financial Officer", WIRE, model_reported=True)])
    assert confirm(c, {WIRE: page(STATES_IT)}) == ["Dana Ruiz"]
    item = next(i for i in recency.leaders(c) if i["claim"]["name"] == "Dana Ruiz")
    assert item["verification_method"] == "page_verified" and "model_reported" not in item
    assert "unconfirmed_people" not in c.research_outcomes["leadership"]


@pytest.mark.parametrize("sentence", [
    "Harbor Health opened a new clinic on Tuesday.",
    "Harbor Health said Dana Ruiz, its former Chief Financial Officer, has retired.",
    "Harbor Health announced that Dana Ruiz is its Chief Nursing Officer.",
])
def test_a_page_that_does_not_state_it_leaves_the_name_held(sentence):
    c = company([person("Dana Ruiz", "Chief Financial Officer", WIRE)])
    assert confirm(c, {WIRE: page(sentence)}) == []
    assert "Dana Ruiz" not in shown(c)


@pytest.mark.parametrize("days_old", [None, 1500], ids=["undated", "years old"])
def test_a_page_that_cannot_show_the_claim_is_current_leaves_the_name_held(days_old):
    c = company([person("Dana Ruiz", "Chief Financial Officer", WIRE)])
    assert confirm(c, {WIRE: page(STATES_IT, days_old)}) == []


def appointment(url, name="Dana Ruiz", role="Chief Financial Officer", kind="executive"):
    return {"type": kind, "person": name, "role": role, "statement": f"Harbor Health: {name}, {role}.",
            "source_url": url, "date": "2026-04"}


def test_two_publishers_one_of_them_authoritative_confirm_a_name_when_pages_are_blocked():
    c = company([person("Dana Ruiz", "CFO", WIRE)], changes=[appointment(NEWS)])
    assert confirm(c, {}) == ["Dana Ruiz"]
    item = next(i for i in recency.leaders(c) if i["claim"]["name"] == "Dana Ruiz")
    assert item["verification_method"] == "model_reported" and item["corroborated_by"] == [NEWS]


@pytest.mark.parametrize("first,second", [
    (BLOG, NEWS),                                   # neither is authoritative
    (WIRE, WIRE + "?ref=feed"),                     # one publisher twice
])
def test_weak_corroboration_is_not_enough(first, second):
    c = company([person("Dana Ruiz", "CFO", first)], changes=[appointment(second)])
    assert confirm(c, {}) == []


def test_corroboration_must_be_for_the_same_office():
    c = company([person("Dana Ruiz", "CFO", WIRE)], changes=[appointment(NEWS, role="Chief Nursing Officer")])
    assert confirm(c, {}) == []


def test_someone_reported_to_have_left_stays_held():
    c = company([person("Dana Ruiz", "CFO", WIRE)], changes=[appointment(NEWS, kind="departure")])
    assert confirm(c, {WIRE: page(STATES_IT)}) == []


# --- the company's own leadership page -------------------------------------------------------

TEAM = ["Lee Okafor", "Mina Park", "Theo Brandt", "Asha Verma", "Luis Ortega"]


def with_team_page(held, appointed_days_ago=None):
    people = [person(n, "Director", "https://harborhealth.org/team") for n in TEAM]
    if appointed_days_ago is not None:
        held = {**held, "appointed": (date.today() - timedelta(days=appointed_days_ago)).isoformat()}
    c = company([held], shown=people)
    team = cm.read_document("https://harborhealth.org/team",
                            "<html><body>" + "".join(f"<h3>{n}</h3>" for n in TEAM) + "</body></html>")
    return asyncio.run(recovery.confirm_held_people(c, reader=Reader({WIRE: page(STATES_IT)}), documents=[team]))


@pytest.mark.parametrize("days_ago", [300, None], ids=["appointed long ago", "no date"])
def test_an_executive_the_leadership_page_omits_stays_held(days_ago):
    assert with_team_page(person("Dana Ruiz", "Chief Financial Officer", WIRE), days_ago) == []


def test_a_recent_appointment_the_page_has_not_caught_up_with_is_shown():
    assert with_team_page(person("Dana Ruiz", "Chief Financial Officer", WIRE), 20) == ["Dana Ruiz"]


def test_confirming_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(recovery, "CONFIRM_PEOPLE", False)
    c = company([person("Dana Ruiz", "CFO", WIRE)], changes=[appointment(NEWS)])
    assert confirm(c, {}) == []


# --- announced but not started ------------------------------------------------------------

TODAY = date(2026, 3, 1)


@pytest.mark.parametrize("sentence,expected", [
    ("She will join the company as CFO effective April 13, 2026.", date(2026, 4, 13)),
    ("He will take up the role on 3 May 2026.", date(2026, 5, 3)),
    ("The appointment is effective as of 2026-06-01.", date(2026, 6, 1)),
    ("Starting in July 2026, Ruiz will serve as CEO.", date(2026, 7, 1)),
    ("Ruiz was appointed CFO effective January 5, 2026.", None),
    ("Ruiz was named CFO, effective immediately.", None),
    ("The company expects record revenue in April 2026.", None),
    ("She joined in March 2019.", None),
])
def test_a_start_date_ahead_is_recognised(sentence, expected):
    assert recency.start_ahead(sentence, TODAY) == expected


def with_incoming(days):
    start = date.today() + timedelta(days=days)
    written = start.strftime("%B %d, %Y")
    current = person("Sam Idowu", "Chief Financial Officer", "https://harborhealth.org/team",
                     verification_method="official_site_fetch")
    coming = person("Dana Ruiz", "Chief Financial Officer", WIRE)
    coming["excerpt"] = f"Dana Ruiz will join Harbor Health as Chief Financial Officer effective {written}."
    c = company([], shown=[current, coming])
    recency.reconcile(c)
    return c, start


def test_someone_who_has_not_started_is_labelled_and_displaces_nobody():
    c, start = with_incoming(40)
    assert shown(c) == {"Sam Idowu", "Dana Ruiz"}
    assert not c.research_outcomes["leadership"].get("office_conflicts")
    listed = {p["name"]: p for p in dossier._people(c)}
    assert listed["Dana Ruiz"]["status"] == "incoming"
    assert start.isoformat() in listed["Dana Ruiz"]["title"]
    assert "status" not in listed["Sam Idowu"]


def test_once_the_date_has_passed_the_label_goes():
    c, start = with_incoming(40)
    recency.mark_incoming(c, start + timedelta(days=1))
    assert all("starts" not in i for i in recency.leaders(c))


def test_one_person_is_listed_once_however_the_name_and_title_are_written():
    c = company([], shown=[
        person('Dana "Dee" Ruiz', "CEO & Co-Founder", WIRE),
        person("Dana Ruiz", "Co-Founder and Chief Executive Officer", NEWS),
    ])
    assert len(dossier._people(c)) == 1
