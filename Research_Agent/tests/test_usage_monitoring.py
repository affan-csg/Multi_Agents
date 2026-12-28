"""AI usage monitoring tests (Research): the new api_usage columns, per-attempt
retry grouping, the bounded background writer, dropped-record counting, graceful
flush, and that record_response_meta captures tokens/cost without a provider call.
"""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest

from csg import cost, usage_tracker
from csg.usage_tracker import track


@pytest.fixture
def pricing_file(tmp_path, monkeypatch):
    p = tmp_path / "pricing.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-mon"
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


def _resp(**meta):
    base = dict(prompt_token_count=1000, candidates_token_count=200, total_token_count=1260,
                thoughts_token_count=50, cached_content_token_count=300, tool_use_prompt_token_count=10)
    base.update(meta)
    return SimpleNamespace(text="answer here", model_version="gemini-3.8-flash-001",
                           usage_metadata=SimpleNamespace(**base), candidates=[])


def test_new_columns_recorded(captured_rows, pricing_file):
    with track("gemini", "enrich_firmographics", run_id="run1", domain="acme.com",
               model="gemini-3.8-flash", stage="enrich_market", prompt="a prompt of words") as u:
        u.record_response_meta(_resp())
    _settle()
    row = captured_rows[0]
    assert row["agent"] == "research"
    assert row["model"] == "gemini-3.8-flash"
    assert row["response_model"] == "gemini-3.8-flash-001"
    assert row["stage"] == "enrich_market"
    assert row["prompt_tokens"] == 1000
    assert row["thinking_tokens"] == 50
    assert row["cached_tokens"] == 300
    assert row["tool_tokens"] == 10
    assert row["attempt_no"] == 1
    assert row["request_id"]
    assert row["prompt_chars"] == len("a prompt of words")
    assert row["est_cost_usd"] == pytest.approx(0.003240, abs=1e-9)
    assert row["pricing_version"] == "test-mon"
    assert row["est_input_tokens"] == (len("a prompt of words") + 3) // 4


def test_retry_attempts_share_request_id(captured_rows, pricing_file):
    rid = "op-123"
    for attempt in (1, 2, 3):
        with track("gemini", "qualify", domain="x.com", model="gemini-3.8-flash",
                   request_id=rid, attempt_no=attempt) as u:
            u.record_response_meta(_resp())
    _settle()
    assert len(captured_rows) == 3
    assert {r["request_id"] for r in captured_rows} == {rid}
    assert sorted(r["attempt_no"] for r in captured_rows) == [1, 2, 3]
    # Overhead = rows beyond attempt 1.
    assert sum(1 for r in captured_rows if r["attempt_no"] > 1) == 2


def test_failure_row_is_recorded_and_exception_reraised(captured_rows):
    class Boom(Exception):
        pass
    with pytest.raises(Boom):
        with track("gemini", "qualify", domain="x.com", model="gemini-3.8-flash"):
            raise Boom()
    _settle()
    assert captured_rows[0]["success"] is False


def test_record_response_meta_makes_no_provider_call(captured_rows, pricing_file):
    # record_response_meta only reads the object given; it must never call out.
    marker = {"called": False}

    class Resp:
        text = "ok"
        model_version = "gemini-3.8-flash"
        usage_metadata = SimpleNamespace(prompt_token_count=10, candidates_token_count=5,
                                         total_token_count=15, thoughts_token_count=None,
                                         cached_content_token_count=None, tool_use_prompt_token_count=None)
        candidates = []

        def generate_content(self, *a, **k):
            marker["called"] = True
    with track("gemini", "qualify", model="gemini-3.8-flash") as u:
        u.record_response_meta(Resp())
    _settle()
    assert marker["called"] is False
    assert captured_rows[0]["total_tokens"] == 15


def test_dropped_records_counted_when_queue_full(monkeypatch):
    # Force a tiny, un-drained queue so put_nowait raises Full and the row is
    # counted as dropped (never silently lost, never raised to the caller).
    import queue as _q
    monkeypatch.setattr(usage_tracker, "_queue_obj", _q.Queue(maxsize=1))
    monkeypatch.setattr(usage_tracker, "_worker", None)
    # Stop the worker from draining: replace ensure_worker to not start one.
    monkeypatch.setattr(usage_tracker, "_ensure_worker", lambda: usage_tracker._queue_obj)
    before = usage_tracker.dropped_records()
    usage_tracker._enqueue({"provider": "gemini", "call_kind": "x"})  # fills the 1 slot
    usage_tracker._enqueue({"provider": "gemini", "call_kind": "y"})  # dropped
    assert usage_tracker.dropped_records() == before + 1


def test_flush_returns_true_when_drained(captured_rows, pricing_file):
    with track("gemini", "qualify", model="gemini-3.8-flash") as u:
        u.record_response_meta(_resp())
    assert usage_tracker.flush(2.0) is True
    assert len(captured_rows) == 1


def test_grounding_requests_recorded(captured_rows, pricing_file):
    resp = SimpleNamespace(
        text="x", model_version="gemini-3.8-flash",
        usage_metadata=SimpleNamespace(prompt_token_count=5, candidates_token_count=1,
                                       total_token_count=6, thoughts_token_count=None,
                                       cached_content_token_count=None, tool_use_prompt_token_count=None),
        candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(web_search_queries=["q1", "q2"]))])
    with track("gemini", "discovery_search", model="gemini-3.8-flash", stage="discovery") as u:
        u.record_response_meta(resp)
    _settle()
    assert captured_rows[0]["grounding_requests"] == 2


# --- every repeat of one question is a later attempt, never a second first --------

def test_re_asks_in_one_operation_share_a_request_and_count_up(captured_rows):
    rows = captured_rows
    with usage_tracker.operation():
        with usage_tracker.track("gemini", "enrich_firmographics", stage="enrich_identity"):
            pass
        usage_tracker.repeating("empty_grounding")
        with usage_tracker.track("gemini", "enrich_firmographics", stage="enrich_identity"):
            pass
    with usage_tracker.track("gemini", "enrich_firmographics", stage="enrich_profile"):
        pass
    _settle()
    assert [r["attempt_no"] for r in rows] == [1, 2, 1]
    assert rows[0]["request_id"] == rows[1]["request_id"] != rows[2]["request_id"]
    assert rows[1]["error_details"] == {"retry_reason": "empty_grounding"}


def test_a_retry_inside_one_call_is_its_own_row(captured_rows):
    rows = captured_rows
    with usage_tracker.track("gemini", "qualify"):
        usage_tracker.retry_in_place(ConnectionError("reset"), "connection_error")
    _settle()
    assert [(r["attempt_no"], r["success"], r["retry_count"]) for r in rows] == [(1, False, 0), (2, True, 1)]
    assert rows[0]["request_id"] == rows[1]["request_id"]


def test_queue_rate_limit_retry_records_both_attempts(captured_rows, monkeypatch):
    from csg import gemini_queue

    rows = captured_rows
    monkeypatch.setattr(gemini_queue, "_reserve", lambda: {"wait_seconds": 0})
    monkeypatch.setattr(gemini_queue, "_record", lambda *a, **k: {})
    monkeypatch.setattr(gemini_queue.time, "sleep", lambda s: None)
    replies = [RuntimeError("429 rate limit"), object()]

    def request():
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("csg.discovery.gemini_keys.classify_gemini_error", lambda exc: "rpm")
    with usage_tracker.track("gemini", "qualify"):
        gemini_queue.generate_content(request, call_kind="qualify")
    _settle()
    assert [(r["attempt_no"], r["success"]) for r in rows] == [(1, False), (2, True)]
