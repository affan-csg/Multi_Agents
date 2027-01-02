"""No test reaches a live database (outreach/live_guard.py), whatever fixtures apply to it."""

from __future__ import annotations

import subprocess
import sys

import httpx
import pytest

from outreach import db, live_guard, usage_tracker

LIVE = "https://project.supabase.co"


@pytest.fixture
def sent(monkeypatch):
    """Every request that gets as far as the network; none leaves this computer."""
    made = []

    def answer(_self, request):
        made.append(str(request.url))
        return httpx.Response(200, json=[], request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    return made


def test_a_live_database_is_refused_for_reading_and_writing(sent):
    conn = db.SupabaseConn(LIVE, "key")
    for act in (lambda: conn.select("api_usage"), lambda: conn.insert("api_usage", [{"provider": "gemini"}]),
                lambda: conn.delete("api_usage", id="eq.1")):
        with pytest.raises(live_guard.LiveDatabaseBlocked):
            act()
    assert sent == []


@pytest.mark.parametrize("url", ["http://127.0.0.1:3000", "http://localhost:3000", "http://[::1]:3000"])
def test_a_database_on_this_computer_is_allowed(sent, url):
    assert db.SupabaseConn(url, "key").select("api_usage") == [] and len(sent) == 1


def test_the_real_usage_writer_stores_nothing_even_without_the_fixtures(sent, monkeypatch):
    """What happened: the background writer ran after the fixture that replaces it was gone."""
    monkeypatch.setenv("OUTREACH_SUPABASE_URL", LIVE)
    monkeypatch.setenv("OUTREACH_SUPABASE_SERVICE_KEY", "key")
    usage_tracker._persist_row({"provider": "gemini", "call_kind": "llm", "success": True})
    assert sent == []


def test_outside_tests_nothing_is_refused(monkeypatch):
    monkeypatch.delitem(sys.modules, "pytest")
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    live_guard.refuse_in_tests(httpx.Request("POST", f"{LIVE}/rest/v1/api_usage"))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "a program a test started")
    with pytest.raises(live_guard.LiveDatabaseBlocked):
        live_guard.refuse_in_tests(httpx.Request("POST", f"{LIVE}/rest/v1/api_usage"))


def test_the_services_never_load_pytest():
    """Otherwise the guard would refuse production its own database."""
    code = "import sys, outreach.api, outreach.cli; sys.exit('pytest' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], timeout=120).returncode == 0
