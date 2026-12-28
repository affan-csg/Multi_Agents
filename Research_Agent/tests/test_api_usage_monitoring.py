"""Tests for the AI Usage panel endpoints (Research): group_by breakdown,
estimated-cost aggregation, the paginated log, and CSV/Excel export. Same
TestClient + monkeypatch style as test_api_usage.py; no real Supabase.
"""

from __future__ import annotations

import io
import textwrap

import pytest
from fastapi.testclient import TestClient

from csg import api, cost, db


class _FakeConn:
    def close(self):
        pass


@pytest.fixture
def client():
    return TestClient(api.app)


@pytest.fixture(autouse=True)
def pricing_file(tmp_path, monkeypatch):
    p = tmp_path / "pricing.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-api"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    yield
    cost.reset_pricing_cache()


def _row(stage="enrich", model="gemini-3.8-flash", domain="a.com", provider="gemini",
         attempt_no=1, est_cost_usd=0.001, total_tokens=100, thinking_tokens=10,
         grounding_requests=1, success=True, created_at="2026-12-20T10:00:00+00:00", rid=1):
    return {
        "id": rid, "provider": provider, "call_kind": stage, "run_id": "run1", "domain": domain,
        "success": success, "status_code": None, "error_kind": None, "retry_count": 0,
        "latency_ms": 500, "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": total_tokens,
        "created_at": created_at, "agent": "research", "model": model, "response_model": model,
        "stage": stage, "campaign_id": None, "request_id": "op1", "attempt_no": attempt_no,
        "thinking_tokens": thinking_tokens, "cached_tokens": 0, "tool_tokens": 0,
        "grounding_requests": grounding_requests, "est_input_tokens": 20,
        "est_cost_usd": est_cost_usd, "pricing_version": "test-api",
    }


def test_summary_totals_cost_and_new_tokens(client, monkeypatch):
    rows = [_row(est_cost_usd=0.002, thinking_tokens=10, grounding_requests=1, rid=1),
            _row(est_cost_usd=0.003, thinking_tokens=20, grounding_requests=2, rid=2, attempt_no=2)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: rows)

    body = client.get("/settings/usage").json()
    g = body["providers"]["gemini"]
    assert g["requests"] == 2
    assert g["thinking_tokens"] == 30
    assert g["grounding_requests"] == 3
    assert g["est_cost_usd"] == pytest.approx(0.005, abs=1e-9)
    assert g["retry_attempts"] == 1  # one row had attempt_no > 1
    assert body["cost_is_estimate"] is True
    assert body["pricing_version"] == "test-api"
    assert "dropped_records" in body


def test_grounding_absent_when_no_grounding_pricing(client, monkeypatch):
    # The autouse fixture has no grounding block -> grounding is null (not $0).
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: [_row(grounding_requests=5)])
    assert client.get("/settings/usage").json()["grounding"] is None


def test_grounding_block_estimates_monthly_cost(client, monkeypatch, tmp_path):
    p = tmp_path / "pricing_g.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-g"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
        grounding: {free_requests_per_month: 10, per_thousand_after: 14.0}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    # Both rows in Dec 2026 (one month): 6,000 + 6,010 = 12,010 queries; 10 free
    # that month -> 12,000 billable @ $14/1k = $168.00
    rows = [_row(grounding_requests=6000, rid=1), _row(grounding_requests=6010, rid=2)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: rows)
    g = client.get("/settings/usage").json()["grounding"]
    assert g is not None
    assert g["requests"] == 12010
    assert g["free_requests_per_month"] == 10
    assert g["months_covered"] == 1
    assert g["free_allowance_total"] == 10
    assert g["billable_requests"] == 12000
    assert g["after_allowance_usd"] == pytest.approx(168.0, abs=1e-6)
    assert g["est_cost_usd"] == pytest.approx(12010 * 14 / 1000, abs=1e-6)   # list price
    assert g["by_month"] == [{"month": "2026-12", "requests": 12010, "billable": 12000}]
    # "All Time" window (no since/until) is not a full calendar month.
    assert g["full_month_window"] is False


def test_grounding_allowance_applied_per_calendar_month(client, monkeypatch, tmp_path):
    # The key fix: a two-month window frees the allowance TWICE, so the same total
    # query count costs less than if it were charged against one month's allowance.
    p = tmp_path / "pricing_gm.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-gm"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
        grounding: {free_requests_per_month: 5000, per_thousand_after: 14.0}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    # Nov: 40,000 queries; Dec: 45,880 -> each month 5,000 free -> 75,880 billable
    # -> $1,062.32 (reproduces the real Nov-Dec Vertex bill).
    rows = [
        _row(grounding_requests=40000, rid=1, created_at="2026-11-15T10:00:00+00:00"),
        _row(grounding_requests=45880, rid=2, created_at="2026-12-20T10:00:00+00:00"),
    ]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: rows)
    g = client.get("/settings/usage").json()["grounding"]
    assert g["requests"] == 85880
    assert g["months_covered"] == 2
    assert g["free_allowance_total"] == 10000       # 5,000 x 2 months
    assert g["billable_requests"] == 75880
    assert g["after_allowance_usd"] == pytest.approx(1062.32, abs=0.01)
    assert g["est_cost_usd"] == pytest.approx(85880 * 14 / 1000, abs=1e-6)   # list price
    assert len(g["by_month"]) == 2


def test_grounding_full_month_window_flag(client, monkeypatch, tmp_path):
    p = tmp_path / "pricing_g2.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-g2"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
        grounding: {free_requests_per_month: 0, per_thousand_after: 14.0}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, since, until: [_row(grounding_requests=1000)])
    # A full calendar month: since = month start 00:00, until in the same month.
    body = client.get(
        "/settings/usage?since=2026-12-01T00:00:00%2B00:00&until=2026-12-31T23:59:59%2B00:00").json()
    assert body["grounding"]["full_month_window"] is True
    # A non-month-aligned window is flagged approximate.
    body2 = client.get(
        "/settings/usage?since=2026-12-05T00:00:00%2B00:00&until=2026-12-20T00:00:00%2B00:00").json()
    assert body2["grounding"]["full_month_window"] is False


def test_breakdown_by_stage_sorted_by_cost(client, monkeypatch):
    rows = [
        _row(stage="enrich", est_cost_usd=0.001, rid=1),
        _row(stage="qualify", est_cost_usd=0.010, rid=2),
        _row(stage="qualify", est_cost_usd=0.005, rid=3),
    ]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: rows)

    body = client.get("/settings/usage?group_by=stage").json()
    bd = body["breakdown"]
    assert body["group_by"] == "stage"
    assert bd[0]["group"] == "qualify"  # most expensive first
    assert bd[0]["est_cost_usd"] == pytest.approx(0.015, abs=1e-9)
    assert bd[0]["requests"] == 2
    assert bd[1]["group"] == "enrich"


def test_breakdown_none_without_group_by(client, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: [_row()])
    assert client.get("/settings/usage").json()["breakdown"] is None


def test_log_endpoint_paginates(client, monkeypatch):
    page = [_row(rid=5), _row(rid=4), _row(rid=3)]
    captured = {}

    def fake_page(conn, **kw):
        captured.update(kw)
        return page
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_log_page", fake_page)

    body = client.get("/settings/usage/log?limit=3&stage=enrich").json()
    assert len(body["rows"]) == 3
    assert body["next_before_id"] == 3  # smallest id of the page
    assert captured["stage"] == "enrich"
    assert captured["limit"] == 3


def test_log_degrades_when_table_missing(client, monkeypatch):
    def boom(conn, **kw):
        raise db.SupabaseError("no api_usage")
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_log_page", boom)
    body = client.get("/settings/usage/log").json()
    assert body["rows"] == []


def test_export_csv_log(client, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_log_page", lambda conn, **kw: [_row(rid=1)] if not kw.get("before_id") else [])
    r = client.get("/settings/usage/export?format=csv&kind=log")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8")
    assert "ESTIMATE" in text  # disclaimer row present
    assert "est_cost_usd" in text
    assert "a.com" in text


def test_export_xlsx_summary(client, monkeypatch):
    rows = [_row(stage="qualify", est_cost_usd=0.01, rid=1), _row(stage="enrich", est_cost_usd=0.002, rid=2)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: rows)
    r = client.get("/settings/usage/export?format=xlsx&kind=summary&group_by=stage")
    assert r.status_code == 200
    assert "spreadsheet" in r.headers["content-type"]
    # It is a real xlsx (zip) we can open.
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(r.content))
    ws = wb.active
    assert ws.max_row >= 3  # disclaimer + header + 2 groups


def test_export_rejects_bad_format(client):
    assert client.get("/settings/usage/export?format=pdf").status_code == 400


def test_get_never_writes(client, monkeypatch):
    """A GET on the usage endpoints must never insert a row."""
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_all", lambda conn: [])
    monkeypatch.setattr(db, "api_usage_log_page", lambda conn, **kw: [])

    def fail_insert(conn, rows):
        raise AssertionError("usage GET must not write to api_usage")
    monkeypatch.setattr(db, "insert_api_usage", fail_insert)

    assert client.get("/settings/usage").status_code == 200
    assert client.get("/settings/usage/log").status_code == 200
    assert client.get("/settings/usage/export?format=csv").status_code == 200
