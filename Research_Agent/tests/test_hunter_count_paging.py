"""The month's Hunter count cannot be undercounted by a server's row cap (``db.hunter_search_count_since``).

An in-memory PostgREST stand-in that, like Supabase, never returns more than ``cap`` rows to one request whatever
``limit`` asks for. The real-PostgREST twin is ``test_refill_postgrest.py``."""

from __future__ import annotations

import pytest

from csg import db, refill

MONTH = "2026-12-01T00:00:00+00:00"


class CappedUsage:
    def __init__(self, rows, cap):
        self.rows, self.cap, self.requests = rows, cap, 0

    def select(self, table, **params):
        assert table == "api_usage"
        self.requests += 1
        rows = [r for r in self.rows
                if r["provider"] == params["provider"].removeprefix("eq.")
                and r["call_kind"] == params["call_kind"].removeprefix("eq.")
                and r["created_at"] >= params["created_at"].removeprefix("gte.")]
        if "id" in params:
            rows = [r for r in rows if r["id"] > int(params["id"].removeprefix("gt."))]
        rows.sort(key=lambda r: r["id"])
        return [{"id": r["id"]} for r in rows[:min(int(params.get("limit", self.cap)), self.cap)]]


def usage(count, *, provider="hunter", kind="domain_search", at="2026-12-10T00:00:00+00:00", start=1):
    return [{"id": start + i, "provider": provider, "call_kind": kind, "created_at": at} for i in range(count)]


@pytest.mark.parametrize("cap", [1000, 100, 7])
@pytest.mark.parametrize("searches", [0, 1, 6, 7, 8, 999, 1000, 1001, 2350, 10001])
def test_the_count_is_exact_whatever_the_servers_row_cap(cap, searches):
    rows = (usage(searches) + usage(cap + 3, at="2026-11-30T23:59:59+00:00", start=100_000)
            + usage(cap + 3, provider="gemini", start=200_000) + usage(cap + 3, kind="email_verifier", start=300_000))

    assert db.hunter_search_count_since(CappedUsage(rows, cap), MONTH) == searches


def test_a_busy_month_never_reads_as_the_cap():
    conn = CappedUsage(usage(2350), 1000)

    assert db.hunter_search_count_since(conn, MONTH) == 2350 > 1000
    # three full pages, then the empty page that ends the scan of domain searches; plus one empty read for
    # name-based lookups (each also costs a credit, so they are counted too)
    assert conn.requests == 5


def test_the_refill_budget_reports_the_true_remaining_quota_for_a_busy_month(monkeypatch):
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "2500")
    monkeypatch.setattr(refill, "_month_start", lambda: MONTH)

    budget = refill.hunter_budget(CappedUsage(usage(2350), 1000))

    assert budget == {"monthly_limit": 2500, "used_this_month": 2350, "remaining": 150}


def test_a_failed_read_is_unknown_not_zero(monkeypatch):
    class Broken:
        def select(self, *a, **k):
            raise db.SupabaseError("read failed")

    assert refill.hunter_budget(Broken())["used_this_month"] is None
