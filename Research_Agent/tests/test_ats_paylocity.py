"""Tests for the Paylocity Recruiting adapter.

Shape taken from a real tenant read live 2026-12-24 (Itential, GUID
``4478a9ea-089f-407e-9279-3cfa84c7b853``): the board page server-renders
``window.pageData = {"Jobs":[{"JobId","JobTitle","LocationName","PublishedDate",
"HiringDepartment","JobLocation":{"City","State","Country",...}}, ...]}``.
"""

from __future__ import annotations

import asyncio

from csg.ats import paylocity

GUID = "4478a9ea-089f-407e-9279-3cfa84c7b853"


class FakeFetcher:
    def __init__(self, pages: dict[str, tuple[int, str]]):
        self.pages = pages

    async def get_page(self, url: str):
        status, body = self.pages.get(url, (404, ""))
        return status, body, url


def _page(jobs_json: str) -> str:
    return (f"<html><head><script>window.pageData = "
            f'{{"Departments":["All"],"Jobs":[{jobs_json}]}};</script></head><body>x</body></html>')


_JOB = ('{"JobId":4719105,"JobTitle":"Business Development Representative",'
        '"LocationName":"Atlanta Office","PublishedDate":"2026-12-09T16:14:52-06:00",'
        '"HiringDepartment":"Sales","Description":"<p>Sell</p>",'
        '"JobLocation":{"City":"Atlanta","State":"GA","Country":"USA"}}')


def test_verify_false_for_non_guid_token():
    f = FakeFetcher({})
    assert asyncio.run(paylocity.verify(f, "not-a-guid")) is False


def test_verify_true_when_board_renders_jobs_list():
    f = FakeFetcher({paylocity.board_url(GUID): (200, _page(_JOB))})
    assert asyncio.run(paylocity.verify(f, GUID)) is True


def test_verify_true_even_with_empty_jobs_list():
    f = FakeFetcher({paylocity.board_url(GUID): (200, _page(""))})
    assert asyncio.run(paylocity.verify(f, GUID)) is True


def test_fetch_parses_embedded_pagedata():
    f = FakeFetcher({paylocity.board_url(GUID): (200, _page(_JOB))})
    listing = asyncio.run(paylocity.fetch(f, "itential.com", GUID))
    assert len(listing) == 1 and listing.reported_total == 1
    p = listing[0]
    assert p.external_id == "4719105"
    assert p.title == "Business Development Representative"
    assert p.location == "Atlanta, GA, USA"
    assert p.department == "Sales"
    assert p.ats_provider == "paylocity"
    assert p.url == f"{paylocity.board_url(GUID)}/4719105"
    assert "Sell" in p.description and "<" not in p.description


def test_fetch_falls_back_to_location_name():
    job = ('{"JobId":1,"JobTitle":"Remote Eng","LocationName":"Remote - US",'
           '"JobLocation":{}}')
    f = FakeFetcher({paylocity.board_url(GUID): (200, _page(job))})
    listing = asyncio.run(paylocity.fetch(f, "x.com", GUID))
    assert listing[0].location == "Remote - US"


def test_fetch_unreadable_on_refusal():
    f = FakeFetcher({paylocity.board_url(GUID): (403, "")})
    listing = asyncio.run(paylocity.fetch(f, "x.com", GUID))
    assert list(listing) == [] and listing.unreadable is True


def test_fetch_malformed_when_no_pagedata():
    f = FakeFetcher({paylocity.board_url(GUID): (200, "<html><body>app shell, no data</body></html>")})
    listing = asyncio.run(paylocity.fetch(f, "x.com", GUID))
    assert list(listing) == [] and listing.malformed is True


def test_a_page_linking_two_different_boards_attributes_neither():
    """A company GUID names nobody, so two of them on one page do not say which is ours."""
    from csg import ats

    other = "11111111-2222-3333-4444-555555555555"
    page = "".join(f'<a href="{paylocity.board_url(g)}">Jobs</a>' for g in (GUID, other))
    f = FakeFetcher({paylocity.board_url(g): (200, _page(_JOB)) for g in (GUID, other)})
    scan = ats._scan_body_for_board(f, "https://itential.com/careers", page, "itential.com", "Itential")
    assert asyncio.run(scan) is None
    one = ats._scan_body_for_board(f, "https://itential.com/careers",
                                   f'<a href="{paylocity.board_url(GUID)}">Jobs</a>', "itential.com", "Itential")
    assert asyncio.run(one)[:2] == ("paylocity", GUID)
