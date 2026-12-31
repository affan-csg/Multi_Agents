"""Flex for first drafts written by a background import job (OUTREACH_GEMINI_FLEX, off by default)."""

from __future__ import annotations

import httpx
import pytest

from outreach import api, ingest, llm

from test_llm import FakeResponse, api_error, install, sleeps  # noqa: F401


@pytest.fixture(autouse=True)
def switched_on(monkeypatch):
    monkeypatch.setenv(llm.FLEX_ENV, "true")
    monkeypatch.delenv(llm.FLEX_TIMEOUT_ENV, raising=False)


def services(client):
    """Which service each request asked for."""
    return ["flex" if (c["config"].http_options.headers or {}).get("X-Vertex-AI-LLM-Shared-Request-Type") == "flex"
            else "standard" for c in client.calls]


def test_a_background_draft_is_the_same_request_asked_as_flex(install):
    client, _keys = install([FakeResponse("hi"), FakeResponse("hi")])
    with llm.background():
        assert llm.generate("p", purpose="drafting").ok
    llm.generate("p", purpose="drafting")
    flex, standard = client.calls
    assert services(client) == ["flex", "standard"]
    assert (flex["model"], flex["contents"]) == (standard["model"], standard["contents"])
    assert flex["config"].http_options.timeout == 90_000 and standard["config"].http_options.timeout == 45_000
    drop = lambda c: c["config"].model_dump(exclude={"http_options"})
    assert drop(flex) == drop(standard)


def test_off_by_default(install, monkeypatch):
    monkeypatch.delenv(llm.FLEX_ENV)
    client, _keys = install([FakeResponse("hi")])
    with llm.background():
        llm.generate("p", purpose="drafting")
    assert services(client) == ["standard"]


@pytest.mark.parametrize("label", ["revision", "classification", "reply", "llm"])
def test_only_first_drafts_use_it(install, label):
    client, _keys = install([FakeResponse("hi")])
    with llm.background():
        llm.generate("p", purpose=label)
    assert services(client) == ["standard"]


@pytest.mark.parametrize("problem", [
    lambda: api_error(503, "UNAVAILABLE"), lambda: api_error(429, "RESOURCE_EXHAUSTED"),
    lambda: api_error(504, "DEADLINE_EXCEEDED"), lambda: api_error(400, "INVALID_ARGUMENT"),
    lambda: httpx.ReadTimeout("slow")])
def test_whatever_ends_a_flex_request_the_standard_service_is_asked_and_the_job_stays_there(install, sleeps, problem):
    client, _keys = install([problem(), FakeResponse("one"), FakeResponse("two")])
    with llm.background():
        assert llm.generate("p", purpose="drafting").text == "one"
        assert llm.generate("q", purpose="drafting").text == "two"
    assert services(client) == ["flex", "standard", "standard"] and sleeps == []


def test_the_standard_request_keeps_its_own_retry(install, sleeps):
    client, _keys = install([api_error(503, "UNAVAILABLE"), api_error(503, "UNAVAILABLE"), FakeResponse("ok")])
    with llm.background():
        assert llm.generate("p", purpose="drafting").ok
    assert services(client) == ["flex", "standard", "standard"] and len(sleeps) == 1


def test_a_rejected_key_is_not_tried_again(install):
    client, _keys = install([api_error(401, "UNAUTHENTICATED")])
    with llm.background():
        assert llm.generate("p", purpose="drafting").failure.code == "auth"
    assert services(client) == ["flex"]


def test_after_a_slow_flex_answer_the_job_goes_on_as_standard(install, monkeypatch):
    clock = iter([0.0, 60.0])
    real = llm.time.monotonic
    client, _keys = install([FakeResponse("slow"), FakeResponse("fast")])
    with llm.background():
        monkeypatch.setattr(llm.time, "monotonic", lambda: next(clock, 60.0))
        assert llm.generate("p", purpose="drafting").text == "slow"
        monkeypatch.setattr(llm.time, "monotonic", real)
        llm.generate("q", purpose="drafting")
    assert services(client) == ["flex", "standard"]


@pytest.mark.parametrize("raw, seconds", [("", 90.0), ("60", 60.0), ("900", 90.0), ("0", 90.0), ("soon", 90.0)])
def test_the_wait_stays_below_what_research_waits_for_an_import(monkeypatch, raw, seconds):
    monkeypatch.setenv(llm.FLEX_TIMEOUT_ENV, raw)
    assert llm.flex_timeout_seconds() == seconds and seconds * 3 < 300


def test_a_part_that_must_stay_quick_is_standard_and_the_block_ends(install):
    client, _keys = install([FakeResponse("a"), FakeResponse("b"), FakeResponse("c")])
    with llm.background():
        with llm.background(False):
            llm.generate("p", purpose="drafting")
        llm.generate("p", purpose="drafting")
    llm.generate("p", purpose="drafting")
    assert services(client) == ["standard", "flex", "standard"]


def test_only_the_import_job_is_background(monkeypatch):
    """A person who creates a campaign or adds prospects waits for the answer: never Flex."""
    import inspect

    assert "llm.background()" in inspect.getsource(api._run_import_job)
    assert inspect.getsource(api).count("llm.background()") == 1
    assert "llm.background(False)" in inspect.getsource(ingest._create_items)
