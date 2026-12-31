"""AI usage monitoring tests (Outreach): the tracker records every physical
generate() attempt with the new columns, retries/repairs share a request_id,
tracking never changes generate()'s result, cost is computed from metadata
without a provider call, and dropped records are counted.
"""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest

from outreach import cost, llm, usage_tracker


@pytest.fixture(autouse=True)
def pricing_file(tmp_path, monkeypatch):
    p = tmp_path / "pricing.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-out"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    yield
    cost.reset_pricing_cache()


@pytest.fixture
def captured_rows(monkeypatch):
    rows: list[dict] = []
    monkeypatch.setattr(usage_tracker, "_write_row", rows.append)
    return rows


def _settle():
    assert usage_tracker.flush(2.0) is True


def _fake_response(text="Subject: Hi\n\nBody here", **meta):
    base = dict(prompt_token_count=500, candidates_token_count=100, total_token_count=640,
                thoughts_token_count=40, cached_content_token_count=0, tool_use_prompt_token_count=0)
    base.update(meta)
    return SimpleNamespace(text=text, model_version="gemini-3.8-flash-001",
                           usage_metadata=SimpleNamespace(**base), candidates=[])


def _install_client(monkeypatch, response_or_exc, *, key="k"):
    """Make generate() see an API key and a fake client that returns/raises."""
    monkeypatch.setattr(llm, "api_key", lambda: key)

    class FakeModels:
        def generate_content(self, **kw):
            if isinstance(response_or_exc, Exception):
                raise response_or_exc
            return response_or_exc

    monkeypatch.setattr(llm, "make_gemini_client", lambda k: SimpleNamespace(models=FakeModels()))
    monkeypatch.setattr(llm, "_sleep", lambda s: None)


def test_generate_records_success_row(captured_rows, monkeypatch):
    _install_client(monkeypatch, _fake_response())
    res = llm.generate("write an email", purpose="draft_message", domain="acme.com",
                       stage="drafting", campaign_id="camp1")
    assert res.ok  # tracking did not change the result
    _settle()
    assert len(captured_rows) == 1
    row = captured_rows[0]
    assert row["agent"] == "outreach"
    assert row["provider"] == "gemini"
    assert row["model"] == "gemini-3.8-flash"
    assert row["stage"] == "drafting"
    assert row["campaign_id"] == "camp1"
    assert row["domain"] == "acme.com"
    assert row["prompt_tokens"] == 500
    assert row["thinking_tokens"] == 40
    assert row["attempt_no"] == 1
    assert row["success"] is True
    # cost: input (500-0)=500@1/M=0.0005 + output (100+40)=140@10/M=0.0014 = 0.0019
    assert row["est_cost_usd"] == pytest.approx(0.0019, abs=1e-9)


def test_no_key_makes_no_attempt_row(captured_rows, monkeypatch):
    monkeypatch.setattr(llm, "api_key", lambda: "")
    res = llm.generate("x", purpose="draft_message")
    assert not res.ok and res.failure.code == "no_key"
    _settle()
    assert captured_rows == []  # no provider call attempted -> no row


def test_retry_shares_request_id_and_increments_attempt(captured_rows, monkeypatch):
    # First call raises a retryable error, second (same client) succeeds.
    calls = {"n": 0}

    class Unavailable(Exception):
        status_code = 503  # -> "unavailable", a retryable transient failure

    class FlakyModels:
        def generate_content(self, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise Unavailable("service temporarily unavailable")
            return _fake_response()

    monkeypatch.setattr(llm, "api_key", lambda: "k")
    monkeypatch.setattr(llm, "make_gemini_client", lambda k: SimpleNamespace(models=FlakyModels()))
    monkeypatch.setattr(llm, "_sleep", lambda s: None)
    # classify_exception must treat this as retryable; rely on real classifier.

    res = llm.generate("x", purpose="draft_message")
    _settle()
    # Two physical attempts -> two rows, one request_id, attempts 1 and 2.
    assert len(captured_rows) == 2
    assert len({r["request_id"] for r in captured_rows}) == 1
    assert sorted(r["attempt_no"] for r in captured_rows) == [1, 2]
    assert captured_rows[0]["success"] is False  # the first attempt failed
    assert res.ok


def test_empty_response_recorded_as_failure(captured_rows, monkeypatch):
    _install_client(monkeypatch, _fake_response(text="   "))
    res = llm.generate("x", purpose="draft_message")
    assert not res.ok and res.failure.code == "empty_response"
    _settle()
    assert captured_rows[0]["error_kind"] == "empty_response"
    assert captured_rows[0]["success"] is False


def test_explicit_request_id_threads_through(captured_rows, monkeypatch):
    _install_client(monkeypatch, _fake_response())
    llm.generate("x", purpose="revision", request_id="shared-op")
    _settle()
    assert captured_rows[0]["request_id"] == "shared-op"


def test_ambient_context_attributes_company_and_campaign(captured_rows, monkeypatch):
    _install_client(monkeypatch, _fake_response())
    with llm.context(domain="acme.com", campaign_id="camp-9"):
        with llm.purpose("drafting"):
            llm.generate("write")
    _settle()
    row = captured_rows[0]
    assert row["domain"] == "acme.com"
    assert row["campaign_id"] == "camp-9"
    assert row["stage"] == "drafting"


def test_explicit_args_override_ambient_context(captured_rows, monkeypatch):
    _install_client(monkeypatch, _fake_response())
    with llm.context(domain="ambient.com"):
        llm.generate("x", purpose="drafting", domain="explicit.com")
    _settle()
    assert captured_rows[0]["domain"] == "explicit.com"


def test_dropped_records_counted(monkeypatch):
    import queue as _q
    monkeypatch.setattr(usage_tracker, "_queue_obj", _q.Queue(maxsize=1))
    monkeypatch.setattr(usage_tracker, "_ensure_worker", lambda: usage_tracker._queue_obj)
    before = usage_tracker.dropped_records()
    usage_tracker._enqueue({"provider": "gemini", "call_kind": "x"})
    usage_tracker._enqueue({"provider": "gemini", "call_kind": "y"})
    assert usage_tracker.dropped_records() == before + 1


# --- research run attribution ------------------------------------------------------------------------

def test_every_attempt_of_a_campaign_draft_carries_its_campaign_and_run(captured_rows, monkeypatch):
    from outreach import db
    monkeypatch.setattr(db, "get_campaign", lambda conn, cid: SimpleNamespace(research_run_id="disc-1"))
    class Unavailable(Exception):
        status_code = 503

    _install_client(monkeypatch, Unavailable("service temporarily unavailable"))
    monkeypatch.setattr(llm, "_sleep", lambda s: None)
    with llm.campaign_context(None, "camp-1"):
        with llm.context(domain="acme.example"):
            llm.generate("hello")
    _settle()
    assert len(captured_rows) == 2                                        # the call and its retry
    assert {(r["run_id"], r["campaign_id"], r["domain"]) for r in captured_rows} == {
        ("disc-1", "camp-1", "acme.example")}


@pytest.mark.parametrize("imported,latest,expected", [
    (["disc-1", "disc-2"], "disc-2", "disc-1"),     # in the campaign's run, though imported again since
    (["disc-9"], "disc-9", "disc-9"),               # added from another run: that run, not the campaign's
])
def test_the_run_is_the_companys_own(captured_rows, monkeypatch, imported, latest, expected):
    from outreach import db, personalize
    monkeypatch.setattr(db, "get_campaign", lambda conn, cid: SimpleNamespace(research_run_id="disc-1"))
    _install_client(monkeypatch, _fake_response())
    prospect = SimpleNamespace(research_domain="acme.example", research_run_id=latest, research_run_ids=imported)
    with llm.campaign_context(None, "camp-1"), personalize._attributed(prospect):
        llm.generate("hello")
    _settle()
    assert captured_rows[0]["run_id"] == expected and captured_rows[0]["campaign_id"] == "camp-1"


def test_an_unreadable_campaign_never_stops_the_call(captured_rows, monkeypatch):
    from outreach import db

    def broken(conn, cid):
        raise RuntimeError("database down")

    monkeypatch.setattr(db, "get_campaign", broken)
    _install_client(monkeypatch, _fake_response())
    with llm.campaign_context(None, "camp-1"):
        assert llm.generate("hello").text
    _settle()
    assert captured_rows[0]["campaign_id"] == "camp-1" and captured_rows[0].get("run_id") is None


@pytest.mark.parametrize("traffic, share, mark", [
    ("ON_DEMAND_FLEX", 0.5, "test-out+flex"), ("ON_DEMAND", 1.0, "test-out"), (None, 1.0, "test-out")])
def test_a_draft_flex_served_is_recorded_and_limited_at_half_price(monkeypatch, captured_rows, traffic, share, mark):
    """The reply says which service answered; a request sent as Flex but served at the standard rate costs full price."""
    from outreach import spend_limit

    full = (500 * 1.0 + 140 * 10.0) / 1_000_000
    monkeypatch.setenv(spend_limit.ENV_LIMIT, "1")
    monkeypatch.setattr(spend_limit, "_recorded", lambda day: 0.0)
    spend_limit.reset()
    monkeypatch.setenv(llm.FLEX_ENV, "true")
    _install_client(monkeypatch, _fake_response(traffic_type=traffic))
    try:
        with llm.background():
            assert llm.generate("p", purpose="drafting").ok
        _settle()
        assert spend_limit._SPENT == pytest.approx(full * share)
    finally:
        spend_limit.reset()
    row = captured_rows[-1]
    assert row["est_cost_usd"] == pytest.approx(full * share) and row["pricing_version"] == mark
