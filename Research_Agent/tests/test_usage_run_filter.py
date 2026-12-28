"""The usage panel's research-run filter (Research): totals, stages, charts, log and exports of one run,
alone or with a date range, including requests made long after the run."""

from __future__ import annotations

import csv
import io

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from csg import api, cost, db


def _row(rid, run_id, stage, created_at, queries=0, usd=0.01, provider="gemini"):
    return {
        "id": rid, "provider": provider, "call_kind": stage, "run_id": run_id, "domain": f"c{rid}.com",
        "success": True, "status_code": None, "error_kind": None, "retry_count": 0, "latency_ms": 100,
        "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100, "created_at": created_at,
        "agent": "research", "model": "gemini-3.8-flash", "response_model": "gemini-3.8-flash", "stage": stage,
        "campaign_id": None, "request_id": f"r{rid}", "attempt_no": 1, "thinking_tokens": 5, "cached_tokens": 0,
        "tool_tokens": 0, "grounding_requests": queries, "est_input_tokens": 20, "est_cost_usd": usd,
        "pricing_version": "t",
    }


ROWS = [
    # Made BEFORE the run's recorded start: a date cut-off at that start lost all of these.
    _row(1, "run-a", "discovery", "2026-12-28T14:43:00+00:00", queries=20),
    _row(2, "run-a", "enrich_search", "2026-12-28T14:46:00+00:00", queries=30, usd=0.02),
    # Qualification of the same run, weeks later.
    _row(3, "run-a", "qualify", "2027-01-04T09:00:00+00:00", usd=0.04),
    _row(4, "run-b", "enrich_search", "2026-12-28T15:30:00+00:00", queries=7, usd=0.5),
    _row(5, None, "enrich_search", "2026-12-28T15:31:00+00:00", usd=0.9),
]


class Conn:
    """Enough of the PostgREST client for the usage reads; it has no way to write."""

    def select(self, table, **params):
        if table == "runs":
            return [{"run_id": "run-a", "label": "A", "started_at": "2026-12-28T15:05:00+00:00"},
                    {"run_id": "run-b", "label": "B", "started_at": "2026-12-28T16:00:00+00:00"}
                    ] if "gt." not in str(params.get("run_id", "")) else []
        rows = [r for r in ROWS if r["provider"] == "gemini"]
        for column in ("run_id", "provider", "stage"):
            if column in params:
                wanted = params[column].removeprefix("eq.")
                rows = [r for r in rows if r[column] == wanted]
        both = str(params.get("and", "")).strip("()")
        for cond in filter(None, both.split(",")):
            column, op, value = cond.split(".", 2)
            value = int(value) if column == "id" else value
            keep = {"gte": lambda a: a >= value, "lt": lambda a: a < value, "gt": lambda a: a > value}[op]
            rows = [r for r in rows if keep(r[column])]
        for column in ("created_at", "id"):
            if column in params:
                op, value = str(params[column]).split(".", 1)
                value = int(value) if column == "id" else value
                rows = [r for r in rows if (r[column] >= value if op == "gte" else
                                            r[column] > value if op == "gt" else r[column] < value)]
        rows = sorted(rows, key=lambda r: r["id"], reverse=str(params.get("order", "")).endswith("desc"))
        return rows[: int(params.get("limit", 1000))]

    def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: Conn())
    cost.reset_pricing_cache()
    return TestClient(api.app)


def _stages(body):
    return {b["group"]: b["requests"] for b in body["breakdown"]}


def test_run_filter_keeps_every_request_of_the_run(client):
    body = client.get("/settings/usage?run_id=run-a&group_by=stage").json()
    gemini = body["providers"]["gemini"]
    assert gemini["requests"] == 3
    assert gemini["total_tokens"] == 300
    assert gemini["est_cost_usd"] == pytest.approx(0.07)
    assert _stages(body) == {"discovery": 1, "enrich_search": 1, "qualify": 1}
    assert [d["date"] for d in gemini["daily"]] == ["2026-12-28", "2027-01-04"]
    assert body["units"]["qualified_prospects"] == 1


def test_one_run_is_priced_without_the_free_allowance(client):
    g = client.get("/settings/usage?run_id=run-a").json()["grounding"]
    rate = g["per_thousand_after"]
    assert g["after_allowance_usd"] is None
    assert (g["requests"], g["billable_requests"], g["free_requests_per_month"]) == (50, 50, 0)
    assert g["est_cost_usd"] == pytest.approx(50 * rate / 1000)
    unfiltered = client.get("/settings/usage").json()["grounding"]
    assert unfiltered["after_allowance_usd"] == 0 and unfiltered["billable_requests"] == 0
    assert unfiltered["est_cost_usd"] > 0   # list price, whatever the allowance


def test_run_and_dates_apply_together(client):
    body = client.get("/settings/usage?run_id=run-a&since=2027-01-01T00:00:00Z").json()
    assert body["providers"]["gemini"]["requests"] == 1
    body = client.get("/settings/usage?run_id=run-a&since=2026-12-28T00:00:00Z&until=2026-12-29T00:00:00Z").json()
    assert body["providers"]["gemini"]["requests"] == 2
    body = client.get("/settings/usage?since=2026-12-28T00:00:00Z&until=2026-12-29T00:00:00Z").json()
    assert body["providers"]["gemini"]["requests"] == 4


def test_log_returns_only_the_run(client):
    rows = client.get("/settings/usage/log?run_id=run-a").json()["rows"]
    assert [r["id"] for r in rows] == [3, 2, 1]


def _csv_rows(response):
    text = response.text.split("\n", 1)[1]
    return list(csv.DictReader(io.StringIO(text)))


@pytest.mark.parametrize("kind", ["log", "summary"])
def test_exports_hold_exactly_the_run(client, kind):
    rows = _csv_rows(client.get(f"/settings/usage/export?kind={kind}&run_id=run-a&group_by=stage"))
    assert len(rows) == 3
    assert sum(float(r["est_cost_usd"]) for r in rows) == pytest.approx(0.07)
    shown = client.get("/settings/usage?run_id=run-a").json()["units"]["total_usd"]
    assert sum(float(r["total_cost_usd"]) for r in rows) == pytest.approx(shown)
    if kind == "log":
        assert {r["run_id"] for r in rows} == {"run-a"}

    book = load_workbook(io.BytesIO(client.get(
        f"/settings/usage/export?format=xlsx&kind={kind}&run_id=run-a&group_by=stage").content))
    values = list(book.active.iter_rows(values_only=True))
    assert len(values) == 2 + 3
    total = values[1].index("total_cost_usd")
    assert sum(v[total] for v in values[2:]) == pytest.approx(shown)


def test_run_list_is_newest_first(client):
    assert [r["run_id"] for r in client.get("/settings/usage/runs").json()] == ["run-b", "run-a"]


def test_days_follow_the_viewers_time_zone():
    from csg import usage_insights
    rows = [{"created_at": "2026-12-28T19:45:00+00:00"}, {"created_at": "not a time"}]
    local = usage_insights.to_local(rows, 300)
    assert local[0]["created_at"] == "2026-12-29T00:45:00+05:00" and local[1] == rows[1]
    assert usage_insights.to_local(rows, None) == rows


def test_requests_from_before_monitoring_are_priced_on_reading_and_marked():
    from csg import usage_insights
    old = {"provider": "gemini", "success": True, "prompt_tokens": 1_000_000, "completion_tokens": 100,
           "total_tokens": 1_200_000, "est_cost_usd": None, "domain": "old.com", "call_kind": "enrich_firmographics"}
    new = {**old, "est_cost_usd": 0.5, "domain": "new.com", "grounding_requests": 10}
    rows = usage_insights.fill_costs([old, new, {"provider": "gemini", "success": False, "est_cost_usd": None},
                                      {"provider": "hunter"}])
    assert rows[0]["est_cost_usd"] == pytest.approx(1.5 + 0.2 * 7.5)   # prompt in, everything else out
    assert [r.get("cost_basis") for r in rows] == ["estimated_from_totals", "recorded", "no_token_counts", None]
    assert old["est_cost_usd"] is None                                 # the stored row is untouched
    assert usage_insights.history(rows)["estimated_requests"] == 1
    units = usage_insights.units(rows, 0.014)
    assert units["total_usd"] == pytest.approx(3.0 + 0.5 + 0.14)
    assert units["researched_companies"] == 1 and units["measured_usd"] == pytest.approx(0.64)
