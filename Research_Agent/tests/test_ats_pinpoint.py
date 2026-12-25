"""Tests for the Pinpoint adapter.

Field shapes taken from a real tenant feed read live 2026-12-24 (``eptura``):
``GET https://eptura.pinpointhq.com/postings.json`` -> ``{"data": [ {id, title,
url, location, employment_type_text, workplace_type_text, description, ...} ]}``.
"""

from __future__ import annotations

import asyncio

from csg.ats import pinpoint


class FakeFetcher:
    def __init__(self, gets: dict[str, tuple[int, object]]):
        self.gets = gets

    async def get_json(self, url: str):
        return self.gets.get(url, (404, None))


def test_verify_true_for_real_tenant():
    fetcher = FakeFetcher({pinpoint.board_url("eptura"): (200, {"data": []})})
    assert asyncio.run(pinpoint.verify(fetcher, "eptura")) is True


def test_verify_false_for_unknown_tenant():
    # A sub-domain with no board 404s (confirmed live against a bogus token), so
    # Pinpoint is safe to detect from a link without being probed blindly.
    fetcher = FakeFetcher({pinpoint.board_url("eptura"): (404, None)})
    assert asyncio.run(pinpoint.verify(fetcher, "eptura")) is False


def test_verify_false_when_shape_is_not_the_feed():
    fetcher = FakeFetcher({pinpoint.board_url("eptura"): (200, {"error": "nope"})})
    assert asyncio.run(pinpoint.verify(fetcher, "eptura")) is False


def test_fetch_builds_postings_and_counts_them():
    job = {
        "id": "605913",
        "title": "Enterprise Account Executive",
        "url": "https://eptura.pinpointhq.com/en/postings/abc",
        "location": "London - UK",
        "employment_type_text": "Full Time",
        "workplace_type_text": "Hybrid",
        "description": "<p>Sell <b>things</b>.</p>",
        "created_at": "2026-11-01",
    }
    fetcher = FakeFetcher({pinpoint.board_url("eptura"): (200, {"data": [job]})})
    postings = asyncio.run(pinpoint.fetch(fetcher, "eptura.com", "eptura"))
    assert len(postings) == 1
    assert postings.reported_total == 1 and postings.complete
    p = postings[0]
    assert p.external_id == "605913"
    assert p.title == "Enterprise Account Executive"
    assert p.location == "London - UK"
    assert p.employment_type == "Full Time"
    assert p.url == "https://eptura.pinpointhq.com/en/postings/abc"
    assert p.ats_provider == "pinpoint"
    assert "Sell things" in p.description and "<" not in p.description


def test_fetch_reads_object_location_and_remote_fallback():
    jobs = [
        {"id": "1", "title": "A", "location": {"name": "Atlanta", "country": "USA"}},
        {"id": "2", "title": "B", "workplace_type_text": "Remote"},
    ]
    fetcher = FakeFetcher({pinpoint.board_url("acme"): (200, {"data": jobs})})
    postings = asyncio.run(pinpoint.fetch(fetcher, "acme.com", "acme"))
    locs = {p.title: p.location for p in postings}
    assert locs["A"] == "Atlanta, USA"
    assert locs["B"] == "Remote"


def test_fetch_skips_jobs_with_no_id_or_title():
    jobs = [{"title": "No id"}, {"id": "9"}, {"id": "10", "title": "Keep"}]
    fetcher = FakeFetcher({pinpoint.board_url("acme"): (200, {"data": jobs})})
    postings = asyncio.run(pinpoint.fetch(fetcher, "acme.com", "acme"))
    assert [p.title for p in postings] == ["Keep"]


def test_fetch_marks_unreadable_on_refusal():
    # A 403/outage is an empty read that was NOT performed -- never "board has no openings".
    fetcher = FakeFetcher({pinpoint.board_url("acme"): (403, None)})
    postings = asyncio.run(pinpoint.fetch(fetcher, "acme.com", "acme"))
    assert list(postings) == [] and postings.unreadable is True
