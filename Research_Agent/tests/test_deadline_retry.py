"""Google ending a request at its own deadline (504 DEADLINE_EXCEEDED): one repeat, one result,
every attempt on record. No network or model."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from google.genai import errors, types

from csg import claim_matching, discover, gemini_queue, qualify, usage_tracker
from csg.config import load_config
from csg.discovery import pipeline_v2, research, web_search
from csg.models import Company

ABOUT = "https://northwind.com/about"
FILLER = " ".join(f"Northwind workflow module {n} helps operations teams plan their week." for n in range(40))
HQ = {"headquarters": {"city": "Austin", "country": "United States"}, "headquarters_source_url": ABOUT,
      "headquarters_excerpt": "Northwind is headquartered in Austin, United States."}
NEWS = "https://news.example.com/northwind"
FOUND = {"revenue": "$40 million", "revenue_source_url": NEWS,
         "revenue_excerpt": "Northwind reported revenue of $40 million in 2026.",
         "leadership": [
             {"name": "Ana Ruiz", "title": "CEO", "source_url": NEWS, "excerpt": "Ana Ruiz is the CEO of Northwind"},
             {"name": "Tom Hale", "title": "CTO", "source_url": NEWS, "excerpt": "Tom Hale is the CTO of Northwind"}]}


def deadline() -> errors.ServerError:
    return errors.ServerError(504, {"error": {
        "code": 504, "message": "Deadline expired before operation could complete.", "status": "DEADLINE_EXCEEDED"}})


def refused() -> errors.ClientError:
    return errors.ClientError(400, {"error": {"code": 400, "message": "bad", "status": "INVALID_ARGUMENT"}})


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ("RESEARCH_MAX_USD_PER_COMPANY", "RESEARCH_V2_MAX_REQUESTS", "RESEARCH_GEMINI_FLEX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(research, "STAGE_RETRIES", 1)


@pytest.fixture
def rows(monkeypatch):
    recorded: list[dict] = []
    monkeypatch.setattr(usage_tracker, "_record_async", _recorder(recorded, usage_tracker._meter))
    return recorded


def _recorder(recorded, meter):
    def record(usage, latency_ms):
        meter(usage)
        recorded.append(usage_tracker._row_from_usage(usage, latency_ms))
    return record


def run(monkeypatch, script, *, readable=True, queries=3, company=None):
    """Research one company. ``script(kind, n)`` gives the exception to raise for the n-th
    request of that kind ("read" or "search"), or None to answer."""
    asked: list[str] = []

    class Models:
        @staticmethod
        def generate_content(**kwargs):
            kind = "search" if (kwargs.get("config") or {}).get("tools") else "read"
            asked.append(kind)
            failure = script(kind, asked.count(kind))
            if failure:
                raise failure
            candidate = {"content": {"role": "model", "parts": [
                {"text": json.dumps(FOUND if kind == "search" else HQ)}]}, "finish_reason": "STOP"}
            if kind == "search":
                candidate["grounding_metadata"] = {"web_search_queries": ["q"] * queries}
            return types.GenerateContentResponse.model_validate({"candidates": [candidate], "usage_metadata": {
                "prompt_token_count": 1000, "candidates_token_count": 1000}})

    class Client:
        models = Models()

        def close(self):
            pass

    page = claim_matching.read_document(
        ABOUT, f"<html><body><p>{HQ['headquarters_excerpt']}</p><p>{FILLER}</p></body></html>")

    async def own_site(_company):
        return [page] if readable else []

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: Client())
    monkeypatch.setattr(research, "_read_own_site", own_site)
    company = company or Company(domain="northwind.com", name="Northwind")
    failure = asyncio.run(research.enrich_company_firmographics(company))
    return company, asked, failure


def nothing_fails(_kind, _n):
    return None


def content(company) -> dict:
    """What research holds, without the times it was found at."""
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items()
                    if not k.endswith("_at") and k not in {"_v2", "_metrics", "_grounding", "id"}}
        return [strip(v) for v in value] if isinstance(value, list) else value
    return strip(company.model_dump(mode="json"))


# --- what counts as Google's deadline ------------------------------------------------------------

def test_the_error_google_sent_is_a_timeout():
    assert usage_tracker.is_deadline_exceeded(deadline())
    assert usage_tracker.classify_error(deadline()) == "timeout"
    assert usage_tracker.is_deadline_exceeded(errors.ServerError(504, {"message": "upstream", "status": "Gateway Timeout"}))


@pytest.mark.parametrize("other", [
    refused(), errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}}),
    errors.ServerError(500, {"error": {"code": 500, "status": "INTERNAL", "message": "x"}}),
    TimeoutError("Gemini request exceeded 300s"), ValueError("504"), None,
    httpx.HTTPStatusError("Server error '504 Gateway Timeout'", request=httpx.Request("GET", "https://x.com"),
                          response=httpx.Response(504)),
])
def test_other_failures_are_not_googles_deadline(other):
    assert not usage_tracker.is_deadline_exceeded(other)


def test_the_queue_does_not_repeat_it_itself(monkeypatch):
    sent = []

    async def request():
        sent.append(1)
        raise deadline()

    with pytest.raises(errors.ServerError):
        asyncio.run(gemini_queue.generate_content_async(request, call_kind="enrich_firmographics"))
    assert len(sent) == 1


# --- one repeat, and nothing lost ----------------------------------------------------------------

@pytest.mark.parametrize("kind, order", [
    ("read", ["read", "read", "search"]), ("search", ["read", "search", "search"])])
def test_research_after_a_deadline_equals_research_without_one(monkeypatch, kind, order):
    untouched, _asked, _failure = run(monkeypatch, nothing_fails)
    company, asked, failure = run(monkeypatch, lambda k, n: deadline() if (k, n) == (kind, 1) else None)
    assert failure is None and asked[:3] == order
    assert content(company) == content(untouched)          # same values, same evidence, nothing twice
    assert company.research_outcomes["_v2"]["done"] == untouched.research_outcomes["_v2"]["done"]
    assert company.research_outcomes["revenue"]["status"] == "accepted_and_mapped"
    evidence = company.model_dump(mode="json")["research_evidence"]
    assert [e["field"] for e in evidence].count("revenue") == 1
    assert sorted(e["claim"]["name"] for e in evidence if e["field"] == "leadership") == ["Ana Ruiz", "Tom Hale"]


def test_a_second_deadline_is_final_and_stays_visible(monkeypatch):
    # The search is ended twice; recovery then asks for the scoring inputs it lost.
    company, asked, failure = run(monkeypatch, lambda k, n: deadline() if k == "search" and n <= 2 else None)
    assert asked == ["read", "search", "search", "search"] and failure == "timeout"
    v2 = company.research_outcomes["_v2"]
    assert v2["done"] == ["extract", "recover"] and v2["unpriced_requests"] == 2
    # The run records it as failed with the reason, so a later pass finishes the company.
    assert not research.stored_enrichment_is_terminal(discover._operational_enrichment_summary(failure, company))
    assert company.headquarters.value["city"] == "Austin"   # what was already found is kept


def test_recovery_is_repeated_once_for_a_deadline(monkeypatch):
    # Search refused outright (not repeated), recovery ended by Google, then answered.
    def script(kind, n):
        return None if kind == "read" else {1: refused(), 2: deadline()}.get(n)
    company, asked, _failure = run(monkeypatch, script)
    assert asked == ["read", "search", "search", "search"]
    assert "recover" in company.research_outcomes["_v2"]["done"]


@pytest.mark.parametrize("failure", [refused(), TimeoutError("Gemini request exceeded 300s")])
def test_recovery_is_still_not_repeated_for_other_failures(monkeypatch, failure):
    script = lambda kind, n: None if kind == "read" else refused() if n == 1 else failure
    _company, asked, _failure = run(monkeypatch, script)
    assert asked == ["read", "search", "search"]


def test_more_configured_retries_do_not_repeat_a_deadline_more_than_once(monkeypatch):
    monkeypatch.setattr(research, "STAGE_RETRIES", 3)
    _company, asked, _failure = run(monkeypatch, lambda k, n: deadline() if k == "read" else None)
    assert asked.count("read") == 2


def test_the_retry_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(research, "STAGE_RETRIES", 0)
    _company, asked, _failure = run(monkeypatch, lambda k, n: deadline() if k == "read" else None)
    assert asked.count("read") == 1


@pytest.mark.parametrize("readable", [True, False])
def test_every_request_ended_by_google_stays_within_the_request_cap(monkeypatch, readable):
    company, asked, failure = run(monkeypatch, lambda _k, _n: deadline(), readable=readable)
    assert len(asked) == 6 == pipeline_v2.limits()["requests"] and failure == "timeout"


def test_a_repeat_respects_the_request_cap(monkeypatch):
    monkeypatch.setenv("RESEARCH_V2_MAX_REQUESTS", "2")
    company, asked, _failure = run(monkeypatch, lambda k, n: deadline() if k == "search" else None)
    assert asked == ["read", "search"]
    assert {"stage": "search", "why": "request_cap"} in company.research_outcomes["_v2"]["skipped"]


# --- what is recorded ----------------------------------------------------------------------------

def test_both_attempts_are_recorded_and_only_reported_usage_is_priced(monkeypatch, rows):
    untouched, _asked, _failure = run(monkeypatch, nothing_fails)
    clean = len(rows)
    company, _asked, _failure = run(monkeypatch, lambda k, n: deadline() if (k, n) == ("search", 1) else None)
    first, second = [r for r in rows[clean:] if r["stage"] == "enrich_search"]
    assert (first["success"], first["status_code"], first["error_kind"], first["attempt_no"]) == (False, 504, "timeout", 1)
    assert first["est_cost_usd"] is None and first["grounding_requests"] is None
    assert first["error_details"]["cost_unknown"] is True
    assert (second["success"], second["attempt_no"], second["grounding_requests"]) == (True, 2, 3)
    assert second["est_cost_usd"] > 0 and second["error_details"]["retry_reason"] == "deadline_exceeded"
    assert first["request_id"] == second["request_id"]

    v2, before = company.research_outcomes["_v2"], untouched.research_outcomes["_v2"]
    assert v2["spent_usd"] == before["spent_usd"] and v2["search_queries"] == before["search_queries"]
    assert (v2["requests"], v2["unpriced_requests"]) == (before["requests"] + 1, 1)
    assert "unpriced_requests" not in before
    stage = next(m for m in company.research_outcomes["_metrics"]["stage_metrics"] if m["stage"] == "search")
    assert (stage["calls"], stage["reason"]) == (2, None)


# --- the other Gemini callers --------------------------------------------------------------------

def _qualify(monkeypatch, failures):
    async def no_wait(_seconds):
        pass

    monkeypatch.setattr(qualify.asyncio, "sleep", no_wait)
    asked = []

    class Backend:
        model = "m"

        async def complete(self, _prompt):
            asked.append(1)
            if len(asked) <= len(failures):
                raise failures[len(asked) - 1]
            return "answer"

        def is_retryable(self, exc):
            return isinstance(exc, errors.APIError)

    try:
        return asyncio.run(qualify._complete_with_retry(Backend(), "p")), len(asked)
    except errors.APIError as exc:
        return exc.code, len(asked)


def test_qualification_repeats_a_deadline_once(monkeypatch):
    busy = errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}})
    assert _qualify(monkeypatch, [deadline()]) == ("answer", 2)
    assert _qualify(monkeypatch, [deadline(), deadline()]) == (504, 2)
    assert _qualify(monkeypatch, [busy, busy, busy]) == ("answer", 4)      # unchanged


@pytest.mark.parametrize("ended, sent", [(1, 2), (5, 2)])
def test_discovery_repeats_a_deadline_once(monkeypatch, rows, ended, sent):
    asked = []

    def answer(*_args, **_kwargs):
        asked.append(1)
        if len(asked) <= ended:
            raise deadline()
        return types.GenerateContentResponse.model_validate({"candidates": [{"content": {"parts": [{"text": "[]"}]}}]})

    monkeypatch.setattr(web_search, "generate_content", answer)
    provider = web_search.WebSearchProvider(fetcher=None, api_key="k", cfg=load_config())
    if ended == 1:
        assert provider._generate("prompt").text == "[]"
    else:
        with pytest.raises(errors.ServerError):
            provider._generate("prompt")
    assert len(asked) == sent
    assert [r["attempt_no"] for r in rows] == [1, 2] and len({r["request_id"] for r in rows}) == 1
