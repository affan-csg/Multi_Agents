"""The database side of the manual Top N refill, on a real, disposable PostgreSQL.

Skipped unless CSG_TEST_PG_BIN names the directory holding initdb, pg_ctl and psql (see pg_harness.py).

What this proves, and what it does not. The application's own persistence code (``jobs.record_run_checkpoint``,
``jobs.list_run_checkpoints``, ``handoff.refilled_domains``, ``db.hunter_search_count_since``) runs against the
real ``schema.sql`` -- including migration 019's write-once guard on the ``advancement`` selection -- with the
PostgREST-style calls translated to SQL (``SqlConn``). That proves the DATABASE behaviour: that a refill is
never refused by the selection's guard, that the selection stays write-once, that records accumulate and read
back in order, and that the month's Hunter count compares real timestamps. It does NOT prove PostgREST's own
query syntax (``in.(...)``, ``gte.``), which needs a PostgREST executable; the translation below is written from
PostgREST's documented operators and has not been checked against one.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

import pg_harness
from csg import db, handoff, jobs
from test_run_delete_postgres import SqlConn, _ident, _lit

PG_BIN = os.environ.get("CSG_TEST_PG_BIN")
pytestmark = pytest.mark.skipif(not PG_BIN, reason="set CSG_TEST_PG_BIN to run")

RUN = "run-refill"
NOW = "2026-12-17T10:00:00+00:00"


class RefillConn(SqlConn):
    """SqlConn plus what the refill's code adds: ``gte``/``lt`` filters and the inserts a job record needs."""

    _RANGE = {"gte": ">=", "gt": ">", "lte": "<=", "lt": "<"}

    def _where(self, params: dict[str, str]) -> str:
        ranged = {c: e for c, e in params.items() if e.partition(".")[0] in ("gte", "lte", "lt")}
        sql = super()._where({c: e for c, e in params.items() if c not in ranged})
        clauses = [f"{_ident(c)} {self._RANGE[e.partition('.')[0]]} {_lit(e.partition('.')[2])}"
                   for c, e in ranged.items()]
        if clauses:
            sql += (" AND " if sql else " WHERE ") + " AND ".join(clauses)
        return sql

    def _write(self, table: str, rows: list[dict[str, Any]], on_conflict: str, update: bool) -> list[dict[str, Any]]:
        import json
        out: list[dict[str, Any]] = []
        keys = {k.strip() for k in on_conflict.split(",")}
        for row in rows:
            cols = ",".join(_ident(c) for c in row)
            vals = ",".join(_lit(v) for v in row.values())
            action = ("DO UPDATE SET " + ",".join(f"{_ident(c)} = EXCLUDED.{_ident(c)}" for c in row if c not in keys)
                      if update else "DO NOTHING")
            sql = (f"WITH ins AS (INSERT INTO {_ident(table)} ({cols}) VALUES ({vals}) "
                   f"ON CONFLICT ({','.join(_ident(k) for k in keys)}) {action} RETURNING *) "
                   "SELECT coalesce(json_agg(ins), '[]'::json) FROM ins;")
            out.extend(json.loads(self._run(sql)))
        return out

    def insert_if_absent(self, table: str, rows: list[dict[str, Any]], on_conflict: str) -> list[dict[str, Any]]:
        return self._write(table, rows, on_conflict, update=False)

    def upsert(self, table: str, rows: list[dict[str, Any]], on_conflict: str) -> list[dict[str, Any]]:
        return self._write(table, rows, on_conflict, update=True)


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    with pg_harness.disposable_cluster(tmp_path_factory.mktemp("pgrefill"), Path(PG_BIN)) as made:
        yield made


@pytest.fixture
def conn(cluster):
    cluster.sql("SET session_replication_role = replica;\nDELETE FROM agent_job_checkpoints;\nDELETE FROM agent_jobs;\n"
                "DELETE FROM runs;\nDELETE FROM api_usage;", user="postgres")
    cluster.sql(f"INSERT INTO runs (run_id, started_at) VALUES ('{RUN}', '{NOW}');", user="postgres")
    made = RefillConn(cluster)
    yield made
    made.close()


def _record_selection(conn, domains) -> None:
    jobs.record_run_checkpoint(conn, RUN, handoff.ADVANCEMENT_KEY, {"domains": domains, "n": len(domains)})


def _refill(conn, domains, *, approved=0) -> None:
    jobs.record_run_checkpoint(conn, RUN, handoff.REFILL_KEY, {
        "run_id": RUN, "source": "manual", "domains": domains, "approved_searches": approved})


def test_a_refill_is_never_refused_by_the_selections_write_once_guard(conn):
    _record_selection(conn, ["a.example", "b.example"])

    _refill(conn, ["c.example"], approved=3)
    _refill(conn, ["d.example"])

    assert handoff.refilled_domains(conn, RUN, strict=True) == ["c.example", "d.example"]


def test_the_selection_itself_stays_write_once_beside_refills(conn):
    _record_selection(conn, ["a.example", "b.example"])
    _refill(conn, ["c.example"])
    original = handoff.recorded_checkpoint(conn, RUN, strict=True)

    with pytest.raises(db.SupabaseError, match="already has a recorded advancement selection"):
        _record_selection(conn, ["z.example"])

    assert handoff.recorded_checkpoint(conn, RUN, strict=True) == original
    assert original["payload"]["domains"] == ["a.example", "b.example"]
    # the refused attempt left no empty job record behind, and the refill is still there
    assert handoff.refilled_domains(conn, RUN, strict=True) == ["c.example"]
    assert len(conn.select("agent_jobs", run_id=f"eq.{RUN}")) == 2


def test_refills_accumulate_one_record_each_and_read_back_oldest_first(conn):
    _record_selection(conn, ["a.example"])
    for domains in (["b.example"], ["c.example", "d.example"], ["e.example"]):
        _refill(conn, domains)

    found = jobs.list_run_checkpoints(conn, RUN, handoff.REFILL_KEY)

    assert [c["payload"]["domains"] for c in found] == [["b.example"], ["c.example", "d.example"], ["e.example"]]
    assert len({c["job_id"] for c in found}) == 3          # one finished record each, none overwritten
    assert handoff.refilled_domains(conn, RUN, strict=True) == ["b.example", "c.example", "d.example", "e.example"]
    assert jobs.list_run_checkpoints(conn, "another-run", handoff.REFILL_KEY) == []


def test_a_refill_is_a_finished_record_no_worker_can_claim(conn):
    _record_selection(conn, ["a.example"])
    _refill(conn, ["b.example"])

    rows = conn.select("agent_jobs", run_id=f"eq.{RUN}", kind=f"eq.{jobs.RECORD_KIND}")

    assert rows and {r["status"] for r in rows} == {"done"}


def test_the_months_hunter_count_compares_real_timestamps(conn, cluster):
    def usage(provider: str, kind: str, at: str) -> None:
        cluster.sql(f"INSERT INTO api_usage (provider, call_kind, success, created_at) "
                    f"VALUES ('{provider}', '{kind}', true, '{at}');", user="postgres")

    usage("hunter", "domain_search", "2026-11-30T23:59:59+00:00")      # last month
    usage("hunter", "domain_search", "2026-12-01T00:00:00+00:00")      # the first instant of this month
    usage("hunter", "domain_search", "2026-12-16T09:30:00.123456+00:00")
    usage("hunter", "email_verifier", "2026-12-10T00:00:00+00:00")     # not a search
    usage("gemini", "domain_search", "2026-12-10T00:00:00+00:00")      # not Hunter

    assert db.hunter_search_count_since(conn, "2026-12-01T00:00:00+00:00") == 2
    assert db.hunter_search_count_since(conn, "2026-12-17T00:00:00+00:00") == 0
