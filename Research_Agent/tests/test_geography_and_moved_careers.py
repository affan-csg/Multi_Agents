"""A company every answer places outside the run gets no second search, and careers pages that moved to another
domain are reported, never counted."""

from __future__ import annotations

import asyncio

import pytest

from csg import jobs_discovery as jd
from csg.discovery import pipeline_v2 as v2
from csg.models import Company

GA = frozenset({"GA"})


@pytest.mark.parametrize("stated, outside", [
    ([{"city": "Wayne", "state": "PA", "country": "USA"}], True),
    ([{"state": "CA"}, {"state": "California"}], True),
    ([{"city": "Dalkey", "state": "Co. Dublin", "country": "Ireland"}], True),
    ([{"state": "Co. Dublin", "country": "Ireland"}, {"state": "Georgia"}], False),   # answers disagree
    ([{"city": "Atlanta", "state": "GA"}], False),
    ([{"city": "Springfield"}], False),                                             # no readable state
    ([None, {}], False),
])
def test_only_an_unanimous_outside_headquarters_stops_research(stated, outside):
    assert v2.placed_outside(GA, stated) is outside


def test_a_run_covering_no_states_excludes_nothing():
    assert v2.placed_outside(frozenset(), [{"state": "CA"}]) is False


@pytest.mark.parametrize("url, expected", [
    ("https://www.akur8.com/career", "akur8.com"),
    ("https://boards.greenhouse.io/acme", None),       # a job system, not another employer
    ("https://www.linkedin.com/jobs", None),
])
def test_other_employer_domain(url, expected):
    assert jd._other_employer_domain(url) == expected


def _page(monkeypatch, status, body, final_url):
    async def page(fetcher, url):
        return status, body, final_url
    monkeypatch.setattr(jd, "_page", page)


def _read(url="https://old.com/careers"):
    company = Company(domain="old.com", name="Old", status="discovered")
    return asyncio.run(jd._read_listing(None, company, url, jd._Owner("old.com")))


def test_a_careers_redirect_to_another_company_is_recorded_and_not_read(monkeypatch):
    _page(monkeypatch, 200, "<html><h2>Open positions</h2></html>", "https://www.newowner.com/career")
    read = _read()
    assert read.moved_to == "newowner.com" and not read.fetched and not read.jobs


def test_a_careers_page_linking_to_another_companys_careers_is_recorded(monkeypatch):
    _page(monkeypatch, 200, '<a href="https://parent.com/careers">See openings</a>', "https://old.com/careers")
    assert _read().moved_to == "parent.com"


def test_an_ordinary_careers_page_has_not_moved(monkeypatch):
    _page(monkeypatch, 200, '<a href="https://linkedin.com/jobs">LinkedIn</a>', "https://old.com/careers")
    assert _read().moved_to is None
