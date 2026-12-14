"""A throttled host that says when to come back is asked once more, never more than once, never for long."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from csg import http


def fetcher(handler, tmp_path, monkeypatch):
    monkeypatch.setattr(http, "CACHE_DIR", tmp_path)
    f = http.Fetcher("test-agent", per_host_delay=0.0, use_cache=False)
    f._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return f


def run_get(f, url="https://acme.com/careers"):
    async def go():
        async with f:
            return await f.get_page(url)
    return asyncio.run(go())


@pytest.fixture(autouse=True)
def no_real_waiting(monkeypatch):
    waited = []

    async def sleep(seconds):
        waited.append(seconds)
    monkeypatch.setattr(http.asyncio, "sleep", sleep)
    return waited


@pytest.mark.parametrize("value,expected", [("3", 3.0), (" 0 ", 0.0), ("2.5", 2.5), ("", None), (None, None),
                                            ("soon", None), ("-4", 0.0)])
def test_the_wait_a_header_asks_for(value, expected):
    assert http.retry_after_seconds(value) == expected


def test_an_http_date_is_a_wait_from_now():
    from email.utils import parsedate_to_datetime
    date = "Wed, 21 Oct 2026 07:28:10 GMT"
    moment = parsedate_to_datetime(date).timestamp()
    assert http.retry_after_seconds(date, now=moment - 7) == pytest.approx(7.0)
    assert http.retry_after_seconds(date, now=moment + 60) == 0.0           # a date in the past is no wait


def test_a_short_stated_wait_is_honoured_once_and_the_second_answer_is_used(tmp_path, monkeypatch, no_real_waiting):
    calls = []

    def handler(request):
        calls.append(request.url)
        return httpx.Response(429, headers={"Retry-After": "4"}) if len(calls) == 1 else httpx.Response(200, text="open roles")
    f = fetcher(handler, tmp_path, monkeypatch)
    status, body, _ = run_get(f)
    assert (status, body) == (200, "open roles") and len(calls) == 2
    assert 4.0 in no_real_waiting and f.stats["retried"] == 1


def test_a_second_refusal_is_the_answer_there_is_no_third_request(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "1"})
    status, _, _ = run_get(fetcher(handler, tmp_path, monkeypatch))
    assert status == 429 and len(calls) == 2


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "600"}, {"Retry-After": "later"}])
def test_no_stated_wait_or_a_long_one_is_never_waited_out(headers, tmp_path, monkeypatch, no_real_waiting):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers=headers)
    status, _, _ = run_get(fetcher(handler, tmp_path, monkeypatch))
    assert status == 429 and len(calls) == 1 and no_real_waiting == []


def test_a_forbidden_page_is_never_asked_again(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(403, headers={"Retry-After": "1"}, text="denied")
    status, _, _ = run_get(fetcher(handler, tmp_path, monkeypatch))
    assert status == 403 and len(calls) == 1


def test_an_unavailable_page_with_a_short_wait_is_asked_once_more(tmp_path, monkeypatch):
    answers = iter([httpx.Response(503, headers={"Retry-After": "2"}), httpx.Response(200, text="ok")])
    status, body, _ = run_get(fetcher(lambda request: next(answers), tmp_path, monkeypatch))
    assert (status, body) == (200, "ok")


def test_a_post_that_is_throttled_with_a_short_stated_wait_is_asked_once_more(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(429, headers={"Retry-After": "2"}) if len(calls) == 1 else httpx.Response(200, json={"jobPostings": []})
    f = fetcher(handler, tmp_path, monkeypatch)

    async def go():
        async with f:
            return await f.post_json("https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/x/jobs", {"limit": 1})
    status, data = asyncio.run(go())
    assert (status, data) == (200, {"jobPostings": []}) and calls == ["POST", "POST"]
