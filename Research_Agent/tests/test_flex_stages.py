"""Flex for the company search and qualification (RESEARCH_GEMINI_FLEX_STAGES, off by default): only the
first attempt, and whatever ends it the standard service is asked. No network, no model."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from google.genai import errors, types

from csg import flex, gemini_queue, qualify, usage_tracker
from csg.config import load_config
from csg.discovery import web_search


def failure(code, status):
    kind = errors.ServerError if code >= 500 else errors.ClientError
    return kind(code, {"error": {"code": code, "status": status, "message": "no"}})


PROBLEMS = [lambda: failure(504, "DEADLINE_EXCEEDED"), lambda: failure(503, "UNAVAILABLE"),
            lambda: failure(500, "INTERNAL"), lambda: failure(400, "INVALID_ARGUMENT"),
            lambda: httpx.ReadTimeout("slow")]


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in (flex.FLEX_SWITCH, flex.FLEX_STAGES, flex.FLEX_TIMEOUT):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gemini_queue.time, "sleep", lambda _s: None)
    monkeypatch.setattr(qualify, "BASE_RETRY_DELAY", 0.0)


@pytest.fixture
def rows(monkeypatch):
    recorded = []
    monkeypatch.setattr(usage_tracker, "_record_async",
                        lambda usage, ms: recorded.append(usage_tracker._row_from_usage(usage, ms)))
    return recorded


def on(monkeypatch, stages="discovery,qualify"):
    monkeypatch.setenv(flex.FLEX_SWITCH, "true")
    monkeypatch.setenv(flex.FLEX_STAGES, stages)


def client(monkeypatch, script, reply):
    """Answers with ``reply`` after raising what ``script`` holds; returns every request sent."""
    sent, script = [], list(script)

    class Models:
        @staticmethod
        def generate_content(**kwargs):
            sent.append(kwargs)
            if script and (problem := script.pop(0)) is not None:
                raise problem
            return reply

    fake = type("Client", (), {"models": Models()})()
    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: fake)
    return sent


def services(sent):
    out = []
    for request in sent:
        config = types.GenerateContentConfig.model_validate(request["config"])
        headers = (config.http_options.headers if config.http_options else None) or {}
        out.append("flex" if headers.get("X-Vertex-AI-LLM-Shared-Request-Type") == "flex" else "standard")
    return out


def search(monkeypatch, *script):
    sent = client(monkeypatch, script, types.GenerateContentResponse.model_validate(
        {"candidates": [{"content": {"parts": [{"text": "[]"}]}}]}))
    provider = web_search.WebSearchProvider(fetcher=None, api_key="k", cfg=load_config())
    provider._NETWORK_RETRY_DELAY = 0
    try:
        return provider._generate("prompt").text, sent
    except Exception as exc:
        return exc, sent


def qualified(monkeypatch, *script):
    answer = type("Reply", (), {"parsed": "answer", "text": "{}", "usage_metadata": None})()
    sent = client(monkeypatch, script, answer)
    backend = qualify._GeminiBackend("k")
    try:
        return asyncio.run(qualify._complete_with_retry(backend, "p")), sent
    except Exception as exc:
        return exc, sent


@pytest.mark.parametrize("ask", [search, qualified])
@pytest.mark.parametrize("switch, stages", [("", ""), ("true", ""), ("", "discovery,qualify"), ("true", "drafting")])
def test_off_unless_both_settings_name_the_stage(monkeypatch, ask, switch, stages):
    monkeypatch.setenv(flex.FLEX_SWITCH, switch)
    monkeypatch.setenv(flex.FLEX_STAGES, stages)
    _answer, sent = ask(monkeypatch)
    assert services(sent) == ["standard"]


@pytest.mark.parametrize("ask, answer", [(search, "[]"), (qualified, "answer")])
def test_only_how_the_request_is_served_changes(monkeypatch, ask, answer):
    _a, before = ask(monkeypatch)
    on(monkeypatch)
    said, sent = ask(monkeypatch)
    assert said == answer and services(sent) == ["flex"]
    plain = lambda r: {**r, "config": types.GenerateContentConfig.model_validate(r["config"]).model_dump(
        exclude={"http_options"})}
    assert plain(sent[0]) == plain(before[0])
    limit = types.GenerateContentConfig.model_validate(sent[0]["config"]).http_options.timeout
    assert limit > flex.flex_timeout_seconds() * 1000


def test_one_stage_can_be_named_alone(monkeypatch):
    on(monkeypatch, " Qualify ")
    assert services(search(monkeypatch)[1]) == ["standard"] and services(qualified(monkeypatch)[1]) == ["flex"]


@pytest.mark.parametrize("ask, answer", [(search, "[]"), (qualified, "answer")])
@pytest.mark.parametrize("problem", PROBLEMS)
def test_whatever_ends_the_flex_request_the_standard_service_answers(monkeypatch, rows, ask, answer, problem):
    on(monkeypatch)
    said, sent = ask(monkeypatch, problem())
    assert said == answer and services(sent) == ["flex", "standard"]
    assert [r["attempt_no"] for r in rows] == [1, 2] and len({r["request_id"] for r in rows}) == 1


@pytest.mark.parametrize("ask", [search, qualified])
@pytest.mark.parametrize("problem", PROBLEMS)
def test_a_flex_failure_uses_up_none_of_the_standard_attempts(monkeypatch, ask, problem):
    """The standard service fails as it might today: as many tries as before, and the same end."""
    script = [problem() for _ in range(12)]
    before, sent = ask(monkeypatch, *script)
    on(monkeypatch)
    after, again = ask(monkeypatch, *script)
    assert isinstance(before, Exception) and type(after) is type(before)
    if problem is PROBLEMS[1]:      # the queue repeats "busy" itself; its count includes the Flex attempt
        assert services(again)[0] == "flex" and set(services(again)[1:]) == {"standard"}
        return
    assert services(again) == ["flex", *["standard"] * len(sent)]


@pytest.mark.parametrize("ask", [search, qualified])
def test_a_spent_quota_is_not_asked_twice(monkeypatch, ask):
    on(monkeypatch)
    said, sent = ask(monkeypatch, *[failure(429, "RESOURCE_EXHAUSTED: per day") for _ in range(9)])
    assert isinstance(said, Exception)
    assert services(sent)[0] == "flex" and "flex" not in services(sent)[1:]
