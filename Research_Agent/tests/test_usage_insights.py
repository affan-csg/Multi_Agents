"""Unit costs, filters and alerts on the Usage page, and the columns they are read from."""

from __future__ import annotations

import pytest

from csg import api, db, usage_export, usage_insights


def row(n, **fields):
    return {"id": n, "created_at": "2026-12-20T10:00:00", "provider": "gemini", "agent": "research",
            "success": True, "call_kind": "enrich_firmographics", "stage": "enrich_search",
            "domain": "a.example", "run_id": "r1", "campaign_id": None, "model": "gemini-3.8-flash",
            "est_cost_usd": 0.10, "grounding_requests": 0, "thinking_tokens": 0, "attempt_no": 1,
            **fields}


class Projecting:
    """A database that returns only the columns asked for, as the real one does."""

    def __init__(self, rows):
        self.rows = rows

    def select(self, table, **params):
        rows = sorted(self.rows, key=lambda r: r["id"], reverse=str(params.get("order", "")).endswith("desc"))
        conditions = str(params.get("and", "")).strip("()")
        for condition in filter(None, conditions.split(",")):
            column, op, value = condition.split(".", 2)
            if column == "id":
                rows = [r for r in rows if (r["id"] > int(value) if op == "gt" else r["id"] < int(value))]
        for column in ("success", "domain", "stage", "run_id"):
            wanted = params.get(column)
            if wanted:
                op, value = wanted.split(".", 1)
                if op == "is":
                    value = value == "true"
                rows = [r for r in rows if r.get(column) == value]
        rows = rows[:int(params.get("limit", 1000))]
        return [{k: r.get(k) for k in params["select"].split(",")} for r in rows]

    def close(self):
        pass


ROWS = [
    row(1, call_kind="discovery_search", stage="discovery", domain=None, est_cost_usd=0.20,
        grounding_requests=50),
    row(2),
    row(3, stage="enrich_extract"),                       # the same company again
    row(4, domain="b.example", success=False),            # nothing bought
    row(5, call_kind="qualify", stage="qualify", est_cost_usd=0.02),
]


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: Projecting(ROWS))
    monkeypatch.setattr(db, "select_all",
                        lambda conn, table, key="id", **params: conn.select(table, **params))


def test_units_count_companies_once_and_include_searches_at_list_price():
    units = usage_insights.units(ROWS, 0.014)
    assert units["researched_companies"] == 1 and units["qualified_prospects"] == 1
    assert units["total_usd"] == pytest.approx(0.52 + 50 * 0.014)


def test_a_draft_counts_once_however_many_attempts_it_took():
    drafting = [row(1, agent="outreach", call_kind="drafting", stage="drafting", campaign_id="c1"),
                row(2, agent="outreach", call_kind="drafting", stage="drafting", campaign_id="c1"),
                row(3, agent="outreach", call_kind="revision", stage="revision", campaign_id="c1")]
    units = usage_insights.units(drafting, 0.014)
    assert units["drafts"] == 1 and units["drafting_usd"] == pytest.approx(0.30)


def test_alerts_name_what_is_unusual_and_nothing_else():
    assert usage_insights.alerts([row(1)], 0.014) == []
    kinds = {a["kind"] for a in usage_insights.alerts(
        [row(1, est_cost_usd=3.0, grounding_requests=90, thinking_tokens=80_000)], 0.014)}
    assert kinds == {"request_cost", "request_searches", "request_thinking", "company_cost"}
    failing = [row(n, success=n % 2 == 0, est_cost_usd=0.001, domain=None) for n in range(30)]
    assert [a["kind"] for a in usage_insights.alerts(failing, 0.014)] == ["failures"]


def test_the_summary_reads_the_company_and_run_from_the_database(fake):
    for group, expected in (("company", "a.example"), ("run", "r1")):
        body = api.get_usage(group_by=group)
        assert expected in {b["group"] for b in body["breakdown"]}
    assert body["units"]["researched_companies"] == 1
    assert "a.example" in body["filter_options"]["companies"]


def test_the_log_and_both_exports_filter_by_status(fake):
    assert [r["id"] for r in api.get_usage_log(success=False)["rows"]] == [4]
    text = api.export_usage(format="csv", kind="log", success=False).body.decode()
    assert "b.example" in text and "a.example" not in text
    summary = api.export_usage(format="csv", kind="summary", group_by="company", success=False).body.decode()
    assert "b.example" in summary and "a.example" not in summary


def test_an_export_that_fails_part_way_is_not_handed_out_as_complete(monkeypatch):
    pages = iter([[{"id": n} for n in range(600, 100, -1)]])

    def page(conn, **kwargs):
        try:
            return next(pages)
        except StopIteration:
            raise db.SupabaseError("gone")

    monkeypatch.setattr(db, "connect", lambda: Projecting([]))
    monkeypatch.setattr(db, "api_usage_log_page", page)
    with pytest.raises(db.SupabaseError):
        usage_export.log_csv(since=None, until=None)
