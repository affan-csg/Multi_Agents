"""The live test's request ceiling: counted before sending, kept across
failures, crashes, restarts and parallel processes. No real request is made.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import call_budget  # noqa: E402

MODEL = "https://aiplatform.googleapis.com/v1/models/x:generateContent"


@pytest.fixture
def sent(monkeypatch):
    """Replaces the network underneath the guard and records what got through."""
    requests: list[str] = []
    behaviour = {"status": 200, "raise": None}

    def respond(request):
        requests.append(str(request.url))
        if behaviour["raise"]:
            raise behaviour["raise"]
        return httpx.Response(behaviour["status"], request=request, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "{}"}]},
                            "finishReason": "STOP"}]})

    async def respond_async(transport, request):
        return respond(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda t, r: respond(r))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond_async)
    return requests, behaviour


def ledger(tmp_path, **options):
    options.setdefault("create", True)
    return call_budget.Ledger(tmp_path / "calls.sqlite", **options)


def post(url=MODEL):
    with httpx.Client(transport=httpx.HTTPTransport()) as client:
        return client.post(url, json={})


def test_the_thirty_sixth_request_is_never_sent(tmp_path, sent):
    requests, _ = sent
    count = ledger(tmp_path, per_company=35)
    with call_budget.enforced(count):
        for _ in range(35):
            post()
        for _ in range(3):
            with pytest.raises(call_budget.BudgetExhausted):
                post()
    assert len(requests) == 35 and count.used() == 35 and count.summary()["refused"] == 3


def test_failures_and_retries_each_use_a_slot(tmp_path, sent):
    requests, behaviour = sent
    count = ledger(tmp_path, cap=4)
    with call_budget.enforced(count):
        behaviour["status"] = 429
        post()
        behaviour["raise"] = httpx.ConnectError("down")
        for _ in range(3):
            with pytest.raises(httpx.ConnectError):
                post()
        with pytest.raises(call_budget.BudgetExhausted):
            post()
    assert count.used() == 4 and count.summary()["outcomes"] == {"http 429": 1, "error ConnectError": 3}


def test_the_real_sdk_and_its_own_retries_are_counted(tmp_path, sent):
    from google.genai import types

    from csg.discovery.gemini_keys import make_gemini_client

    requests, behaviour = sent
    behaviour["status"] = 503
    count = ledger(tmp_path, cap=5)

    async def call():
        client = make_gemini_client("offline-fake")
        await client.aio.models.generate_content(
            model="gemini-2.5-flash", contents="x",
            config={"http_options": types.HttpOptions(retry_options=types.HttpRetryOptions(
                attempts=20, initial_delay=0.001, max_delay=0.002, jitter=0.001))})

    with call_budget.enforced(count):
        with pytest.raises(Exception):
            asyncio.run(call())
    assert len(requests) == 5 == count.used()
    assert all("googleapis.com" in url for url in requests)


def test_a_process_killed_mid_request_has_already_paid_for_it(tmp_path):
    ledger(tmp_path, cap=3)
    child = textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {str(SCRIPTS)!r})
        import httpx, call_budget
        def die(transport, request): os._exit(9)
        httpx.HTTPTransport.handle_request = die
        count = call_budget.Ledger({str(tmp_path / 'calls.sqlite')!r})
        with call_budget.enforced(count):
            httpx.Client(transport=httpx.HTTPTransport()).post({MODEL!r})
    """)
    for _ in range(3):
        assert subprocess.run([sys.executable, "-c", child]).returncode == 9
    resumed = call_budget.Ledger(tmp_path / "calls.sqlite")
    assert resumed.used() == 3
    assert resumed.summary()["outcomes"] == {"sent, no result recorded": 3}
    with pytest.raises(call_budget.BudgetExhausted):
        resumed.reserve("a.example", "aiplatform.googleapis.com")


def test_a_restart_cannot_raise_the_cap_or_start_a_fresh_count(tmp_path):
    ledger(tmp_path, cap=2)
    assert call_budget.Ledger(tmp_path / "calls.sqlite", cap=35).cap == 2
    with pytest.raises(call_budget.LedgerError):
        ledger(tmp_path)                                   # already started
    (tmp_path / "calls.sqlite").unlink()
    with pytest.raises(call_budget.LedgerError):
        call_budget.Ledger(tmp_path / "calls.sqlite")      # resume without the count
    with pytest.raises(call_budget.LedgerError):
        ledger(tmp_path)                                   # and no new count in its place
    with pytest.raises(call_budget.LedgerError):
        call_budget.Ledger(tmp_path / "other.sqlite", create=True, cap=36)


def test_parallel_callers_share_one_total(tmp_path):
    count = ledger(tmp_path, cap=20)

    def take(_):
        try:
            call_budget.Ledger(count.path).reserve("", "aiplatform.googleapis.com")
            return 1
        except call_budget.BudgetExhausted:
            return 0

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(take, range(60))) == 20
    assert count.used() == 20


def test_one_company_cannot_take_the_whole_budget(tmp_path, sent):
    count = ledger(tmp_path)
    with call_budget.enforced(count):
        with call_budget.for_company("a.example"):
            for _ in range(call_budget.PER_COMPANY_CEILING):
                post()
            with pytest.raises(call_budget.BudgetExhausted, match="company"):
                post()
        with call_budget.for_company("b.example"):
            post()
    assert count.used() == call_budget.PER_COMPANY_CEILING + 1


@pytest.mark.parametrize("url", [
    "https://api.hunter.io/v2/domain-search", "https://abc.supabase.co/rest/v1/companies",
    "https://api.tavily.com/search"])
def test_other_providers_and_hosted_databases_are_refused(tmp_path, sent, url):
    requests, _ = sent
    with call_budget.enforced(ledger(tmp_path)):
        with pytest.raises(call_budget.ForbiddenHost):
            post(url)
    assert requests == []
