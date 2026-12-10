"""Nothing research finds is lost on the way to the record.

Links are kept whole, a link the model wrote wrongly is repaired or removed, and
a stage that got no usable answer is asked once more. All offline.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import recency, recovery
from csg.discovery import grounding_trace, research
from csg.models import Company

REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"
LONG_LINK = REDIRECT + "AUZIYQ" + "q" * 420
PAGE = "https://www.prnewswire.com/news-releases/northwind-appoints-new-chief-financial-officer.html"


def company() -> Company:
    return Company(domain="northwindfreight.com", name="Northwind Freight")


def appointment(url: str) -> dict:
    return {"type": "executive", "person": "Priya Raman", "role": "Chief Financial Officer", "date": "2026-05",
            "statement": "Northwind Freight appointed Priya Raman as Chief Financial Officer.", "source_url": url}


@pytest.mark.parametrize("length", [301, 450, 900])
def test_a_finding_with_a_long_link_is_kept_whole(length):
    link = (REDIRECT + "A" * length)[:length]
    kept = recency.apply_changes(company(), [appointment(link)], redirects={link: PAGE})
    assert [c["source_url"] for c in kept] == [PAGE]


def test_a_long_page_address_is_stored_exactly():
    page = "https://www.example-wire.com/releases/" + "a-very-long-headline-" * 25
    kept = recency.apply_changes(company(), [appointment(page)])
    assert kept[0]["source_url"] == page


def test_long_text_is_still_bounded():
    item = appointment(PAGE)
    item["statement"] += " More detail." * 100
    assert len(recency.apply_changes(company(), [item])[0]["statement"]) == 300


def test_candidates_and_the_trace_keep_long_links_whole():
    link = "https://example-wire.com/" + "x" * 1000
    assert recovery._clip({"people": [{"source_url": link, "excerpt": "y" * 900}]}) == {
        "people": [{"source_url": link, "excerpt": "y" * 700}]}
    response = {"candidates": [{"grounding_metadata": {"grounding_chunks": [{"web": {"uri": LONG_LINK}}]}}]}
    assert grounding_trace.build(response, f"Leadership: Priya Raman is CFO ({LONG_LINK}).")["sources"] == [
        {"url": LONG_LINK}]


# --- links the model wrote wrongly ------------------------------------------------------

def test_a_cut_off_link_is_mapped_to_the_page_the_whole_one_opens():
    cut = LONG_LINK[:200]
    redirects = {LONG_LINK: PAGE}
    data = research._repair_cited_links({"revenue_source_url": cut, "leadership": [{"source_url": cut}]}, redirects)
    assert data["leadership"][0]["source_url"] == cut and redirects[cut] == PAGE


def test_a_cut_off_link_that_matches_two_pages_is_not_guessed(monkeypatch):
    shared = REDIRECT + "AUZIYQ" + "z" * 150
    monkeypatch.setattr(research, "_DEAD_REDIRECTS", {shared})
    redirects = {shared + "one": PAGE, shared + "two": "https://other.example/page"}
    assert research._repair_cited_links({"source_url": shared}, redirects)["source_url"] is None


def test_a_link_that_does_not_exist_is_removed(monkeypatch):
    broken = REDIRECT + "AUZIYQ" + "b" * 180
    monkeypatch.setattr(research, "_DEAD_REDIRECTS", {broken})
    assert research._repair_cited_links({"funding_source_url": broken}, {}) == {"funding_source_url": None}


def test_a_link_that_only_failed_to_resolve_for_now_is_left_alone(monkeypatch):
    monkeypatch.setattr(research, "_DEAD_REDIRECTS", set())
    link = REDIRECT + "AUZIYQ" + "c" * 180
    assert research._repair_cited_links({"source_url": link}, {})["source_url"] == link
    assert research._repair_cited_links({"source_url": PAGE}, {})["source_url"] == PAGE


@pytest.mark.parametrize("status,dead", [(404, True), (410, True), (503, False), (429, False)])
def test_only_a_not_found_answer_marks_a_link_dead(monkeypatch, status, dead):
    monkeypatch.setattr(research, "_DEAD_REDIRECTS", set())
    link = REDIRECT + "AUZIYQ" + "d" * 180

    class Answer:
        status_code, headers = status, {}

    class Client:
        def head(self, url):
            return Answer()

        get = head

    assert research._resolve_grounding_redirect(Client(), link) is None
    assert bool(research._DEAD_REDIRECTS) is dead


# --- a stage that got no usable answer ---------------------------------------------------

def run_with(monkeypatch, outcomes_by_call):
    asked: list[str] = []

    async def stage(company, stage_name, fields, prompt, **_kwargs):
        asked.append(stage_name)
        queue = outcomes_by_call.get(stage_name) or []
        reason = queue.pop(0) if queue else None
        return {"reason": reason, "calls": 1, "rejected": set()}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "STAGE_RETRIES", 1)
    monkeypatch.setattr(research, "_enrich_stage", stage)
    monkeypatch.setattr(research, "RESEARCH_GAP_CALL_BUDGET", 0)
    target = company()
    result = asyncio.run(research.enrich_company_firmographics(target))
    return asked, result, target


@pytest.mark.parametrize("reason", ["timeout", "connection_error", "parse_error"])
def test_a_failed_stage_is_asked_once_more_before_the_next_one(monkeypatch, reason):
    asked, result, target = run_with(monkeypatch, {"identity": [reason]})
    assert asked[:3] == ["identity", "identity", "financials"]
    assert result is None
    identity = target.research_outcomes["_metrics"]["stage_metrics"][0]
    assert (identity["stage"], identity["reason"], identity["calls"]) == ("identity", None, 2)


def test_a_stage_that_fails_twice_stays_failed(monkeypatch):
    asked, result, target = run_with(monkeypatch, {"identity": ["timeout", "timeout"]})
    assert asked.count("identity") == 2 and result == "timeout"


@pytest.mark.parametrize("reason", ["rate_limited", "quota_exhausted", "request_error"])
def test_limits_and_refused_requests_are_not_retried_here(monkeypatch, reason):
    asked, _result, _target = run_with(monkeypatch, {"identity": [reason]})
    assert asked.count("identity") == 1


def test_a_research_request_is_given_enough_time():
    from csg import discover

    assert discover.ENRICH_TIMEOUT_SECONDS >= 300
