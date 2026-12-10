"""Rehearsal mode of ``scripts/live_validation_final_test.py`` must be genuinely network-isolated.

The script is standalone (never imported by product code), so it is loaded the way the other script
tests load theirs. Nothing here contacts any host: every attempt is expected to be refused locally, and the
tests fail loudly if one is not. The patches the script installs are undone after each test.
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import httpx
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "live_validation_final_test.py"
_INPUTS = _ROOT / "data" / "live_validation" / "inputs.json"


def _load():
    spec = importlib.util.spec_from_file_location("live_validation_isolation_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _patched_names():
    return [
        (httpx.HTTPTransport, "handle_request"), (httpx.AsyncHTTPTransport, "handle_async_request"),
        (socket, "socketpair"), (socket, "getaddrinfo"),
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "sendto"),
    ]


@pytest.fixture
def lv():
    return _load()


@pytest.fixture
def rehearsal(lv, monkeypatch):
    """The two rehearsal guards, installed for one test only (monkeypatch restores every attribute)."""
    for owner, name in _patched_names():
        monkeypatch.setattr(owner, name, getattr(owner, name))
    lv.BLOCKED_ATTEMPTS.clear()
    lv._offline_transport()
    lv._block_network()
    return lv


# -- live mode is separate and unchanged -----------------------------------------------------------

def test_loading_the_script_changes_no_transport_or_socket(monkeypatch):
    before = [getattr(owner, name) for owner, name in _patched_names()]
    _load()
    assert [getattr(owner, name) for owner, name in _patched_names()] == before


def test_the_guards_are_installed_only_in_the_rehearse_branch(lv):
    source = inspect.getsource(lv.main).replace("\r\n", "\n")
    assert "    if args.rehearse:\n        _offline_transport()\n        _block_network()\n" in source
    assert source.count("_offline_transport()") == 1 and source.count("_block_network()") == 1
    whole = _SCRIPT.read_text(encoding="utf-8")
    assert whole.count("_offline_transport(") == 2 and whole.count("_block_network(") == 2   # def + one call


# -- nothing outside the process is reachable -------------------------------------------------------

def test_the_model_host_is_answered_locally_without_touching_a_socket(rehearsal):
    with httpx.Client() as client:
        response = client.post("https://generativelanguage.googleapis.com/v1beta/models/m:generateContent", json={})
    assert response.status_code == 200
    assert response.json()["candidates"][0]["content"]["parts"][0]["text"] == "{}"
    assert rehearsal.BLOCKED_ATTEMPTS == []          # no lookup, no connect: it never left the process


@pytest.mark.parametrize("url", [
    "https://www.onetrust.com/", "https://onetrust.com/careers",                    # a company's website
    "https://abcdefgh.supabase.co/rest/v1/runs", "https://x.supabase.in/rest/v1/runs",   # Supabase
    "https://api.hunter.io/v2/domain-search?domain=a.com",                          # Hunter
    "http://127.0.0.1:8000/outreach/import", "http://localhost:8001/campaigns",     # Outreach / Server
    "https://api.groq.com/openai/v1/chat", "https://api.tavily.com/search",         # alternate providers
    "https://api.anthropic.com/v1/messages", "https://example.org/",               # anything else
])
def test_every_other_host_is_refused_by_the_http_layer(rehearsal, url):
    host = httpx.URL(url).host
    with pytest.raises(httpx.ConnectError):
        with httpx.Client() as client:
            client.get(url)

    async def go():
        async with httpx.AsyncClient() as client:
            await client.get(url)

    with pytest.raises(httpx.ConnectError):
        asyncio.run(go())
    assert rehearsal.BLOCKED_ATTEMPTS == [f"http {host}", f"http {host}"]


def test_libraries_that_bypass_httpx_are_stopped_at_the_socket(rehearsal):
    with pytest.raises(OSError):
        socket.getaddrinfo("api.hunter.io", 443)
    with pytest.raises(OSError):
        socket.create_connection(("93.184.216.34", 80), timeout=1)          # a numeric address, no lookup
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 8000), timeout=1)            # the Outreach/Server port
    raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        assert raw.connect_ex(("93.184.216.34", 443)) == 10061
        with pytest.raises(OSError):
            raw.connect(("93.184.216.34", 443))                                  # no name lookup involved
    finally:
        raw.close()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(OSError):
            udp.sendto(b"x", ("8.8.8.8", 53))
    finally:
        udp.close()
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen("http://example.com/", timeout=1)
    requests = pytest.importorskip("requests")
    with pytest.raises(requests.exceptions.RequestException):
        requests.get("https://api.hunter.io/v2/domain-search", timeout=1)
    kinds = {entry.split(" ", 1)[0] for entry in rehearsal.BLOCKED_ATTEMPTS}
    assert {"lookup", "connect", "connect_ex", "sendto"} <= kinds


def test_the_event_loop_still_works_inside_the_isolation(rehearsal):
    async def go():
        await asyncio.sleep(0)
        return await asyncio.to_thread(lambda: 7)

    assert asyncio.run(go()) == 7
    assert rehearsal.BLOCKED_ATTEMPTS == []


# -- the call budget still sits above the isolation -------------------------------------------------

def test_budgets_and_forbidden_hosts_still_apply_under_the_isolation(rehearsal, tmp_path):
    import call_budget

    ledger = call_budget.Ledger(tmp_path / "ledger.sqlite", create=True, cap=2, per_company=2)
    model = "https://generativelanguage.googleapis.com/v1beta/models/m:generateContent"
    with call_budget.enforced(ledger), call_budget.for_company("a.example"):
        with httpx.Client() as client:
            assert client.post(model, json={}).status_code == 200
            assert client.post(model, json={}).status_code == 200
            with pytest.raises(call_budget.BudgetExhausted):
                client.post(model, json={})                                   # the third request is never sent
            for url in ("https://abc.supabase.co/rest/v1/runs", "https://api.hunter.io/v2/domain-search"):
                with pytest.raises(call_budget.ForbiddenHost):
                    client.get(url)
    assert ledger.used() == 2 and ledger.refused("a.example") == 1
    assert rehearsal.BLOCKED_ATTEMPTS == []


# -- the whole rehearsal, end to end ---------------------------------------------------------------

@pytest.mark.skipif(not _INPUTS.exists(), reason="data/live_validation/inputs.json (gitignored) is not present")
def test_a_full_rehearsal_stays_isolated_enforces_budgets_and_writes_the_report():
    tag = f"_pytest_{uuid.uuid4().hex[:8]}"
    folder = _ROOT / "data" / "live_validation" / f"rehearsal{tag}"
    try:
        done = subprocess.run(
            [sys.executable, str(_SCRIPT), "--rehearse", "--cap", "10", "--per-company", "2",
             "--domains", "pindrop.com", "--tag", tag],
            cwd=_ROOT, capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace")
        assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
        assert "rehearsal: 1 companies" in done.stdout and "LIVE" not in done.stdout
        report = json.loads((folder / "results.json").read_text(encoding="utf-8"))
        # budgets: the per-company ceiling stopped the third request before it was sent
        assert report["live"] is False and report["partial"] is False
        assert report["ledger"]["requests"] == 2 and report["ledger"]["refused"] == 1
        assert report["ledger"]["by_company"] == {"pindrop.com": 2}
        assert report["ledger"]["outcomes"] == {"http 200": 2}
        assert report["results"][0]["hard_stop"]
        # the report: all four classes present, the model-reported block present and labelled
        result = report["results"][0]
        assert set(result["accepted_by_path"]) == {"page_verified", "own_site", "grounded", "model_reported"}
        assert result["model_reported"]["count"] == 0
        assert result["model_reported"]["label"] == "reported by the model — not verified"
        # isolation: the website was asked for and refused locally; nothing else was attempted
        refused = report["network_refused"]
        assert refused and all(key.startswith(("http pindrop.com", "http www.pindrop.com", "lookup ")) for key in refused)
        assert "network attempts refused" in done.stdout
        assert (folder / "events.jsonl").exists()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
