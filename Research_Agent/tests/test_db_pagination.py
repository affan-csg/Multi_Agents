"""Paged reads: no table is ever read with a single unpaged select.

The fake enforces a server row cap and honours order/limit/gt., so a read that
assumes "one select returns everything", or that a short page is the last page,
fails here the way it would against a project whose `db-max-rows` is small.
"""

from __future__ import annotations

import pytest

from csg import db
from csg.dedupe import ExistingCompanies
from pg_fake import FakeConn


def _companies(conn: FakeConn, n: int) -> None:
    conn.add("companies", *({"domain": f"c{i:05d}.com", "name": f"Company Number {i}"} for i in range(n)))


@pytest.mark.parametrize("cap", [None, 1000, 400, 37])
def test_select_all_returns_every_row_whatever_the_server_cap(cap):
    conn = FakeConn(row_cap=cap)
    _companies(conn, 2500)
    rows = db.select_all(conn, "companies", key="domain", select="domain")
    assert [r["domain"] for r in rows] == [f"c{i:05d}.com" for i in range(2500)]


def test_select_all_works_even_one_row_at_a_time():
    conn = FakeConn(row_cap=1)
    _companies(conn, 25)
    assert len(db.select_all(conn, "companies", key="domain")) == 25


def test_select_all_stops_on_an_empty_page_not_a_short_one():
    conn = FakeConn(row_cap=300)          # every page is short of the 1000 asked for
    _companies(conn, 1000)
    assert len(db.select_all(conn, "companies", key="domain")) == 1000
    assert all(params["limit"] == 1000 for _, params in conn.selects)
    assert len(conn.selects) == 5          # 300 + 300 + 300 + 100, then the empty page


def test_select_all_pages_by_key_not_by_offset():
    conn = FakeConn(row_cap=100)
    _companies(conn, 250)
    db.select_all(conn, "companies", key="domain")
    assert all(params["offset"] == 0 for _, params in conn.selects)
    assert [params.get("domain") for _, params in conn.selects][1:] == ["gt.c00099.com", "gt.c00199.com", "gt.c00249.com"]


def test_rows_added_or_removed_while_scanning_are_neither_skipped_nor_repeated():
    conn = FakeConn(row_cap=100)
    _companies(conn, 300)
    real = conn.select
    state = {"n": 0}

    def churn(table, **params):
        state["n"] += 1
        if state["n"] == 2:                                   # between page 1 and page 2
            conn.tables["companies"] = [r for r in conn.tables["companies"] if r["domain"] > "c00010.com"]
            conn.add("companies", {"domain": "c00150a.com"})   # lands inside a later page
        return real(table, **params)

    conn.select = churn
    seen = [r["domain"] for r in db.select_all(conn, "companies", key="domain")]
    assert len(seen) == len(set(seen))                         # nothing repeated
    assert "c00150a.com" in seen and "c00299.com" in seen and "c00110.com" in seen


def test_select_all_applies_the_caller_filters_to_every_page():
    conn = FakeConn(row_cap=2)
    for i in range(5):
        conn.add("scores", {"domain": f"d{i}.com", "run_id": "r1"}, {"domain": f"d{i}.com", "run_id": "r2"})
    rows = db.select_all(conn, "scores", key="domain", select="domain", run_id="eq.r1")
    assert [r["domain"] for r in rows] == [f"d{i}.com" for i in range(5)]


def test_select_all_refuses_a_filtered_or_unselected_key():
    conn = FakeConn()
    with pytest.raises(ValueError):
        db.select_all(conn, "companies", key="domain", domain="in.(a.com)")
    with pytest.raises(ValueError):
        db.select_all(conn, "companies", key="domain", select="name")


def test_a_source_that_ignores_the_cursor_fails_instead_of_looping():
    class Stuck:
        def select(self, table, **params):
            return [{"domain": "a.com"}]

    with pytest.raises(db.SupabaseError):
        db.select_all(Stuck(), "companies", key="domain")


def test_every_read_of_the_company_table_is_paged():
    conn = FakeConn(row_cap=400)
    _companies(conn, 2500)
    conn.add("suppression", *({"domain": f"c{i:05d}.com", "reason": "x"} for i in range(1500)))
    assert len(db.all_companies(conn)) == 2500
    assert len(db.load_suppression(conn)) == 1500
    assert len(ExistingCompanies.load(conn)._by_domain) == 2500


def test_settled_domains_looks_up_in_bounded_batches_and_sees_all_of_them():
    conn = FakeConn(row_cap=30)
    domains = [f"c{i:05d}.com" for i in range(200)]
    _companies(conn, 200)
    for i in range(0, 200, 2):
        conn.add("qualifications", {"domain": domains[i], "run_id": "r1"})
    conn.add("suppression", {"domain": domains[1], "reason": "x"})
    conn.tables["companies"][3]["status"] = "disqualified"
    settled = db.settled_domains(conn, domains)
    assert settled == {domains[i] for i in range(0, 200, 2)} | {domains[1], domains[3]}
    assert max(len(p["domain"].split(",")) for t, p in conn.selects if t == "qualifications") <= 50
