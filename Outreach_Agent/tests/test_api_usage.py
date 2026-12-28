"""Tests for the Outreach AI Usage endpoints: summary + cost, group_by
breakdown, paginated log, CSV/Excel export, and graceful degradation when the
api_usage table is absent. TestClient + monkeypatch; no real Supabase.
"""

from __future__ import annotations

import io
import textwrap

import pytest
from fastapi.testclient import TestClient

from outreach import api, cost, db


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
        pricing_version: "test-out-api"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    yield
    cost.reset_pricing_cache()


def _row(stage="drafting", est_cost_usd=0.002, total_tokens=100, attempt_no=1,
         success=True, created_at="2026-12-20T10:00:00+00:00", rid=1, provider="gemini"):
    return {
        "id": rid, "provider": provider, "call_kind": stage, "run_id": None, "domain": "acme.com",
        "success": success, "status_code": None, "error_kind": None, "retry_count": 0, "latency_ms": 400,
        "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": total_tokens,
        "created_at": created_at, "agent": "outreach", "model": "gemini-3.8-flash",
        "response_model": "gemini-3.8-flash", "stage": stage, "campaign_id": "camp1",
        "request_id": "op1", "attempt_no": attempt_no, "thinking_tokens": 10, "cached_tokens": 0,
        "tool_tokens": 0, "grounding_requests": 0, "est_input_tokens": 20,
        "est_cost_usd": est_cost_usd, "pricing_version": "test-out-api",
    }


def test_summary_totals_cost(client, monkeypatch):
    rows = [_row(est_cost_usd=0.002, rid=1), _row(est_cost_usd=0.003, rid=2, attempt_no=2)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: rows)
    body = client.get("/settings/usage").json()
    g = body["providers"]["gemini"]
    assert g["requests"] == 2
    assert g["est_cost_usd"] == pytest.approx(0.005, abs=1e-9)
    assert g["retry_attempts"] == 1
    assert g["thinking_tokens"] == 20
    assert body["cost_is_estimate"] is True


def test_grounding_absent_without_grounding_pricing(client, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: [_row(rid=1)])
    assert client.get("/settings/usage").json()["grounding"] is None


def test_grounding_block_estimates_monthly_cost(client, monkeypatch, tmp_path):
    p = tmp_path / "pricing_g.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-out-g"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
        grounding: {free_requests_per_month: 10, per_thousand_after: 14.0}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    r1 = _row(rid=1); r1["grounding_requests"] = 5000           # both in Dec 2026
    r2 = _row(rid=2); r2["grounding_requests"] = 5010
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: [r1, r2])
    g = client.get("/settings/usage").json()["grounding"]
    assert g is not None
    assert g["requests"] == 10010
    assert g["months_covered"] == 1
    assert g["billable_requests"] == 10000
    assert g["after_allowance_usd"] == pytest.approx(140.0, abs=1e-6)  # 10,000/1k * $14
    assert g["est_cost_usd"] == pytest.approx(g["requests"] * 14 / 1000, abs=1e-6)  # list price


def test_grounding_allowance_per_calendar_month(client, monkeypatch, tmp_path):
    p = tmp_path / "pricing_gm.yaml"
    p.write_text(textwrap.dedent("""
        pricing_version: "test-out-gm"
        default_model: "gemini-3.8-flash"
        models:
          gemini-3.8-flash: {input_per_million: 1.0, output_per_million: 10.0, cached_input_per_million: 0.1}
        grounding: {free_requests_per_month: 5000, per_thousand_after: 14.0}
    """), encoding="utf-8")
    monkeypatch.setenv("CSG_PRICING_FILE", str(p))
    cost.reset_pricing_cache()
    r1 = _row(rid=1, created_at="2026-11-10T10:00:00+00:00"); r1["grounding_requests"] = 9000
    r2 = _row(rid=2, created_at="2026-12-10T10:00:00+00:00"); r2["grounding_requests"] = 9000
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: [r1, r2])
    g = client.get("/settings/usage").json()["grounding"]
    # each month 9,000 - 5,000 = 4,000 billable -> 8,000 total -> $112
    assert g["months_covered"] == 2
    assert g["free_allowance_total"] == 10000
    assert g["billable_requests"] == 8000
    assert g["after_allowance_usd"] == pytest.approx(112.0, abs=1e-6)
    assert g["est_cost_usd"] == pytest.approx(18000 * 14 / 1000, abs=1e-6)   # list price


def test_breakdown_by_stage(client, monkeypatch):
    rows = [_row(stage="drafting", est_cost_usd=0.001, rid=1),
            _row(stage="revision", est_cost_usd=0.009, rid=2)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: rows)
    bd = client.get("/settings/usage?group_by=stage").json()["breakdown"]
    assert bd[0]["group"] == "revision"  # most expensive first
    assert bd[0]["est_cost_usd"] == pytest.approx(0.009, abs=1e-9)


def test_log_paginates(client, monkeypatch):
    captured = {}

    def fake_page(conn, **kw):
        captured.update(kw)
        return [_row(rid=5), _row(rid=4)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_log_page", fake_page)
    body = client.get("/settings/usage/log?limit=2&campaign_id=camp1").json()
    assert body["next_before_id"] == 4
    assert captured["campaign_id"] == "camp1"


def test_degrades_when_table_missing(client, monkeypatch):
    def boom(conn, s, u):
        raise db.SupabaseError("no api_usage")
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", boom)
    assert client.get("/settings/usage").json()["providers"]["gemini"]["requests"] == 0


def test_export_csv(client, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_log_page",
                        lambda conn, **kw: [_row(rid=1)] if not kw.get("before_id") else [])
    r = client.get("/settings/usage/export?format=csv&kind=log")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "ESTIMATE" in r.content.decode("utf-8")


def test_export_xlsx_summary(client, monkeypatch):
    rows = [_row(stage="drafting", est_cost_usd=0.01, rid=1)]
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: rows)
    r = client.get("/settings/usage/export?format=xlsx&kind=summary&group_by=stage")
    assert r.status_code == 200
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.active.max_row >= 3


def test_get_never_writes(client, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "api_usage_between", lambda conn, s, u: [])
    monkeypatch.setattr(db, "api_usage_log_page", lambda conn, **kw: [])

    def fail(conn, rows):
        raise AssertionError("usage GET must not write")
    monkeypatch.setattr(db, "insert_api_usage", fail)
    assert client.get("/settings/usage").status_code == 200
    assert client.get("/settings/usage/log").status_code == 200
    assert client.get("/settings/usage/export?format=csv").status_code == 200
