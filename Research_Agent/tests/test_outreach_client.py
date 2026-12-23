"""Tests for OutreachClient -- the HTTP client Research uses to hand off
Tier A/B prospects to the Outreach Agent (see discover.py's
_handoff_to_outreach). Uses httpx.MockTransport (part of httpx itself, no
network) so these exercise the real request/response/polling logic, not a
mocked-away version of it.
"""

from __future__ import annotations

import json

import httpx
import pytest

from csg.outreach_client import OutreachClient, OutreachClientError


def _client(handler) -> OutreachClient:
    client = OutreachClient("http://fake-outreach:8001")
    client._client = httpx.Client(
        base_url="http://fake-outreach:8001", transport=httpx.MockTransport(handler),
    )
    return client


def test_import_prospects_polls_until_done():
    calls = {"job_status_hits": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/import":
            return httpx.Response(200, json={"job_id": "job-1"})
        if request.method == "GET" and request.url.path == "/jobs/job-1":
            calls["job_status_hits"] += 1
            if calls["job_status_hits"] < 3:
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(200, json={"status": "done", "result": {"imported": 4, "domains": ["a.com"]}})
        return httpx.Response(404)

    client = _client(handler)
    result = client.import_prospects("run1", tiers=["A", "B"], poll_interval=0)

    assert result == {"imported": 4, "domains": ["a.com"]}
    assert calls["job_status_hits"] == 3


def test_import_prospects_sends_stable_idempotency_key():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            captured["key"] = request.headers.get("Idempotency-Key")
            return httpx.Response(200, json={"job_id": "job-1"})
        return httpx.Response(200, json={"status": "running"})

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="within"):
        client.import_prospects(
            "run-1", tiers=["A", "B"], idempotency_key="research-handoff-import:run-1",
            poll_interval=0, timeout=0,
        )

    assert captured["key"] == "research-handoff-import:run-1"


def test_http_500_outreach_errors_are_retryable_but_4xx_are_not():
    for status_code, retryable in ((503, True), (429, True), (400, False)):
        client = _client(lambda _request: httpx.Response(status_code, text="test"))
        with pytest.raises(OutreachClientError) as error:
            client.create_campaign(research_run_id="run-1", tiers=["A", "B"])
        assert error.value.retryable is retryable


def test_import_prospects_raises_on_job_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/import":
            return httpx.Response(200, json={"job_id": "job-1"})
        return httpx.Response(200, json={"status": "error", "error": "Research API unreachable"})

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="Research API unreachable"):
        client.import_prospects("run1", tiers=["A", "B"], poll_interval=0)


def test_import_prospects_raises_on_missing_job_id():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"oops": "no job_id here"})

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="did not return a job_id"):
        client.import_prospects("run1", tiers=["A", "B"], poll_interval=0)


def test_import_prospects_times_out_if_job_never_finishes():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/import":
            return httpx.Response(200, json={"job_id": "job-1"})
        return httpx.Response(200, json={"status": "running"})

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="did not finish within"):
        client.import_prospects("run1", tiers=["A", "B"], poll_interval=0, timeout=0)


def test_post_raises_on_http_error_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="500"):
        client.create_campaign(research_run_id="run1", tiers=["A", "B"])


def test_post_raises_on_connection_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="unreachable"):
        client.create_campaign(research_run_id="run1", tiers=["A", "B"])


def test_create_campaign_sends_expected_body():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"campaign": {"campaign_id": "camp-1"}, "item_count": 3})

    client = _client(handler)
    result = client.create_campaign(name="My Campaign", research_run_id="run1", tiers=["A", "B"], limit=10)

    assert captured["body"] == {
        "research_run_id": "run1", "tiers": ["A", "B"], "name": "My Campaign", "limit": 10,
    }
    assert result == {"campaign": {"campaign_id": "camp-1"}, "item_count": 3}


def test_create_campaign_omits_optional_fields_when_not_given():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"campaign": {}, "item_count": 0})

    client = _client(handler)
    client.create_campaign(research_run_id="run1", tiers=["A", "B"])

    assert captured["body"] == {"research_run_id": "run1", "tiers": ["A", "B"]}


def test_delete_research_run_calls_expected_path_and_returns_counts():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(200, json={
            "status": "ok", "campaigns_removed": 1, "items_removed": 2, "prospects_removed": 3,
        })

    client = _client(handler)
    result = client.delete_research_run("run1")

    assert captured == {"method": "DELETE", "path": "/research/runs/run1"}
    assert result == {"status": "ok", "campaigns_removed": 1, "items_removed": 2, "prospects_removed": 3}


def test_delete_research_run_raises_on_http_error_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="500"):
        client.delete_research_run("run1")


def test_delete_research_run_raises_on_connection_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = _client(handler)
    with pytest.raises(OutreachClientError, match="unreachable"):
        client.delete_research_run("run1")


# --- the campaign call is slow by design and says so when it is cut short ------------------------

def test_the_campaign_request_gets_its_own_longer_timeout_than_other_calls(monkeypatch):
    monkeypatch.delenv("OUTREACH_CAMPAIGN_TIMEOUT_SECONDS", raising=False)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.path] = request.extensions["timeout"]
        return httpx.Response(200, json={"campaign": {"campaign_id": "c"}, "item_count": 1})

    client = _client(handler)
    client.create_campaign(research_run_id="run-1", tiers=["A", "B"])
    client._post("/import", {"run_id": "run-1"})

    assert seen["/campaigns"]["read"] == 300.0                # drafting is synchronous: about ten seconds a prospect
    assert seen["/import"]["read"] != 300.0                   # everything else keeps the client's own timeout


def test_the_campaign_timeout_can_be_set_and_a_bad_value_falls_back(monkeypatch):
    monkeypatch.setenv("OUTREACH_CAMPAIGN_TIMEOUT_SECONDS", "45")
    assert OutreachClient("http://fake-outreach:8001").campaign_timeout == 45.0
    for bad in ("soon", "0", "-5"):
        monkeypatch.setenv("OUTREACH_CAMPAIGN_TIMEOUT_SECONDS", bad)
        assert OutreachClient("http://fake-outreach:8001").campaign_timeout == 300.0


def test_a_read_timeout_is_a_retryable_client_error_not_a_stray_httpx_exception():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("The read operation timed out", request=request)

    with pytest.raises(OutreachClientError, match="timed out") as error:
        _client(handler).create_campaign(research_run_id="run-1", tiers=["A", "B"])
    assert error.value.retryable is True


def test_a_200_answer_that_is_not_json_is_a_retryable_client_error():
    client = _client(lambda _request: httpx.Response(200, text="<html>502 from the proxy</html>"))
    with pytest.raises(OutreachClientError, match="not JSON") as error:
        client.create_campaign(research_run_id="run-1", tiers=["A", "B"])
    assert error.value.retryable is True


def test_import_prospects_sends_campaign_id_and_domains_in_the_body():
    """The hand-off imports straight into its campaign now: the body carries both
    the selection (``domains``) and the ``campaign_id`` so Outreach imports AND cards
    in one idempotent job."""
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/import":
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"job_id": "job-1"})
        return httpx.Response(200, json={"status": "done", "result": {"imported": 2}})

    _client(handler).import_prospects(
        "run-1", tiers=["A", "B"], domains=["a.com", "b.com"], campaign_id="camp-9", poll_interval=0)

    assert captured["body"]["campaign_id"] == "camp-9"
    assert captured["body"]["domains"] == ["a.com", "b.com"]
    assert captured["body"]["run_id"] == "run-1"


def test_import_prospects_omits_campaign_id_when_not_given():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/import":
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"job_id": "job-1"})
        return httpx.Response(200, json={"status": "done", "result": {"imported": 1}})

    _client(handler).import_prospects("run-1", tiers=["A"], poll_interval=0)
    assert "campaign_id" not in captured["body"]


def test_the_import_poll_timeout_defaults_to_300_and_can_be_set(monkeypatch):
    """The old hard-coded 120s was too short for a dozen-company import that drafts a
    card each; the default now matches the campaign ceiling and is overridable."""
    from csg import outreach_client as oc
    monkeypatch.delenv("OUTREACH_IMPORT_TIMEOUT_SECONDS", raising=False)
    assert oc._import_timeout() == 300.0
    monkeypatch.setenv("OUTREACH_IMPORT_TIMEOUT_SECONDS", "600")
    assert oc._import_timeout() == 600.0
    for bad in ("soon", "0", "-5"):
        monkeypatch.setenv("OUTREACH_IMPORT_TIMEOUT_SECONDS", bad)
        assert oc._import_timeout() == 300.0


def test_run_campaign_id_returns_the_runs_existing_campaign():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/runs/run-7/campaign":
            return httpx.Response(200, json={"run_id": "run-7", "campaign_id": "manual-live",
                                             "campaign_name": "GA", "item_count": 12, "candidates": []})
        return httpx.Response(404)

    assert _client(handler).run_campaign_id("run-7") == "manual-live"


def test_run_campaign_id_is_none_when_the_run_has_no_campaign():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"run_id": "run-7", "campaign_id": None,
                                         "campaign_name": None, "item_count": 0, "candidates": []})

    assert _client(handler).run_campaign_id("run-7") is None


def test_run_campaign_id_is_none_on_an_older_outreach_without_the_route():
    """A 404 means the route does not exist yet: fall back to the deterministic id,
    never raise -- a missing lookup must not stop a hand-off that can still proceed."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    assert _client(handler).run_campaign_id("run-7") is None


def test_run_campaign_id_raises_on_a_transport_or_server_error():
    """A genuine 5xx is retryable and must surface, so the hand-off does not silently
    proceed on the deterministic id and split the run's cards."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down"})

    with pytest.raises(OutreachClientError) as exc:
        _client(handler).run_campaign_id("run-7")
    assert exc.value.retryable is True
