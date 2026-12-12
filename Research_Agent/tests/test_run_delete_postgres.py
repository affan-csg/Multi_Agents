"""Run deletion and paged reads against a real, disposable PostgreSQL (and, where
available, a real PostgREST).

Skipped unless CSG_TEST_PG_BIN names the directory holding initdb, pg_ctl and psql.
Set CSG_TEST_POSTGREST to a postgrest executable as well to also run every test
through real PostgREST over HTTP (the "rest" backend), with `db-max-rows` set
below the page size the code asks for.

Two backends run the same tests:

  sql   the PostgREST-style calls the code makes are translated to SQL and run on
        the disposable cluster. This proves the DATABASE behaviour: foreign keys,
        cascades, the history triggers, ordering and keyset comparison. It does not
        prove PostgREST's own query syntax, which is what "rest" is for.
  rest  real PostgREST over HTTP.

The cluster lives under pytest's temp directory, listens on loopback only, takes no
URL, DSN or key from the environment and is destroyed afterwards (see pg_harness.py).
It can never reach a real project.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

import pg_harness
from csg import db
from csg.dedupe import ExistingCompanies

PG_BIN = os.environ.get("CSG_TEST_PG_BIN")
POSTGREST = os.environ.get("CSG_TEST_POSTGREST")
pytestmark = pytest.mark.skipif(not PG_BIN, reason="set CSG_TEST_PG_BIN to run (and CSG_TEST_POSTGREST for REST)")

MAX_ROWS = 100            # PostgREST's per-request cap in these tests: below the 1000 the code asks for

TABLES = (
    "companies", "runs", "scores", "qualifications", "qualification_attempts", "suppression",
    "saved_companies", "contacts", "job_postings", "discovery_sources", "run_company_matches",
    "company_research_assessments", "company_evidence", "agent_jobs", "agent_job_checkpoints",
    "research_snapshot_associations", "research_score_records", "research_snapshots",
)
HISTORY = ("research_snapshots", "research_snapshot_associations", "research_score_records")


# ------------------------------------------------------------------ the sql backend

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def _ident(name: str) -> str:
    assert _IDENT.match(name), name
    return f'"{name}"'


def _lit(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        return "'" + json.dumps(value).replace("'", "''") + "'::jsonb"
    return "'" + str(value).replace("'", "''") + "'"


class SqlConn:
    """The few PostgREST calls delete_run and select_all make, run as SQL by the
    service role on the disposable cluster. Not PostgREST: see the module docstring."""

    def __init__(self, cluster: pg_harness.Cluster) -> None:
        self.cluster = cluster

    def _where(self, params: dict[str, str]) -> str:
        parts = []
        for column, expr in params.items():
            op, _, value = expr.partition(".")
            col = _ident(column)
            if op == "eq":
                parts.append(f"{col} = {_lit(value)}")
            elif op == "neq":
                parts.append(f"{col} <> {_lit(value)}")
            elif op == "gt":
                parts.append(f"{col} > {_lit(value)}")
            elif op == "in":
                items = value[1:-1].split(",") if value.startswith("(") else []
                parts.append(f"{col} IN ({','.join(_lit(i) for i in items)})")
            else:
                raise AssertionError(f"SqlConn: unsupported filter {column}={expr}")
        return (" WHERE " + " AND ".join(parts)) if parts else ""

    def _run(self, sql: str) -> str:
        done = self.cluster.run_sql(sql, role="service_role")
        if done.returncode != 0:
            raise db.SupabaseError(done.stderr.strip())
        return done.stdout.strip()

    def select(self, table: str, **params: Any) -> list[dict[str, Any]]:
        columns = params.pop("select", "*")
        order, limit, offset = params.pop("order", None), params.pop("limit", None), params.pop("offset", None)
        cols = "*" if columns == "*" else ",".join(_ident(c.strip()) for c in columns.split(","))
        sql = f"SELECT {cols} FROM {_ident(table)}{self._where(params)}"
        if order:
            sql += " ORDER BY " + ", ".join(
                f"{_ident(spec.partition('.')[0])} {'DESC' if spec.endswith('.desc') else 'ASC'}"
                for spec in order.split(","))
        if limit:
            sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
        out = self._run(f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({sql}) t;")
        return json.loads(out)

    def delete(self, table: str, **filters: str) -> None:
        self._run(f"DELETE FROM {_ident(table)}{self._where(filters)};")

    def close(self) -> None:
        pass


# ------------------------------------------------------------------ fixtures

@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    base = tmp_path_factory.mktemp("pgdel")
    with pg_harness.disposable_cluster(
        base, Path(PG_BIN), postgrest=Path(POSTGREST) if POSTGREST else None, max_rows=MAX_ROWS,
    ) as made:
        yield made


@pytest.fixture(params=["sql", "rest"])
def conn(request, cluster):
    if request.param == "rest" and not cluster.rest_url:
        pytest.skip("set CSG_TEST_POSTGREST to also run through real PostgREST")
    cluster.sql(
        "SET session_replication_role = replica;\n"
        + "".join(f"DELETE FROM {t};\n" for t in TABLES) + "DROP TRIGGER IF EXISTS boom ON companies;",
        user="postgres")
    if request.param == "sql":
        yield SqlConn(cluster)
        return
    made = db.SupabaseConn(cluster.rest_url, cluster.service_key)
    made._client = httpx.Client(
        base_url=cluster.rest_url, headers=db._supabase_headers(cluster.service_key), timeout=30)
    yield made
    made.close()


# ------------------------------------------------------------------ seeding (as the owner)

def put(cluster, table: str, **row: Any) -> None:
    cols = ",".join(_ident(c) for c in row)
    cluster.sql(f"INSERT INTO {_ident(table)} ({cols}) VALUES ({','.join(_lit(v) for v in row.values())});",
                user="postgres")


JOB_START = "2026-06-01T10:00:00+00:00"
BEFORE, DURING = "2026-05-01T00:00:00+00:00", "2026-06-01T10:05:00+00:00"
SCORE = dict(score=80.0, tier="A", dimensions={}, explanation=[], metrics={}, scored_at="2026-06-01T10:06:00+00:00")


def company(cluster, domain, first_seen=DURING, status="scored"):
    put(cluster, "companies", domain=domain, name=domain, first_seen=first_seen, status=status)


def run(cluster, run_id, *, enriched=(), job_at=JOB_START, status="done", job=True):
    put(cluster, "runs", run_id=run_id, started_at=job_at)
    if job:
        put(cluster, "agent_jobs", job_id=f"{run_id}-j", kind="discover", run_id=run_id, status=status,
            created_at=job_at, updated_at=job_at)
        put(cluster, "agent_job_checkpoints", job_id=f"{run_id}-j", checkpoint_key="discovery",
            status="done", worker_id="w", updated_at=job_at)
        for domain in enriched:
            put(cluster, "agent_job_checkpoints", job_id=f"{run_id}-j", checkpoint_key=f"enrich:{domain}",
                status="done", worker_id="w", updated_at=job_at)


def score(cluster, domain, run_id):
    put(cluster, "scores", domain=domain, run_id=run_id, **SCORE)


def qualification(cluster, domain, run_id):
    put(cluster, "qualifications", domain=domain, run_id=run_id, pain_summary="p", recommended_angle="a",
        model="m", qualified_at=DURING)


def count(cluster, table, where="TRUE") -> int:
    return int(cluster.sql(f"SELECT count(*) FROM {table} WHERE {where};", user="postgres"))


def domains(cluster) -> list[str]:
    return cluster.sql("SELECT domain FROM companies ORDER BY domain;", user="postgres").split()


def history_ids(cluster) -> set[str]:
    out = set()
    for table, key in (("research_snapshots", "snapshot_id"), ("research_snapshot_associations", "association_id"),
                       ("research_score_records", "score_record_id")):
        out |= {f"{table}:{v}" for v in cluster.sql(f"SELECT {key} FROM {table};", user="postgres").split()}
    return out


def history(cluster, domain, run_id):
    """One snapshot, its association with the run, and a recorded score for it."""
    put(cluster, "research_snapshots", domain=domain, snapshot_seq=1, content_sha256="a" * 64,
        company={"domain": domain}, posting_count=0, capture_code_version="t")
    snapshot = cluster.sql(f"SELECT snapshot_id FROM research_snapshots WHERE domain = {_lit(domain)};", user="postgres")
    put(cluster, "research_snapshot_associations", snapshot_id=snapshot, domain=domain, reason="scoring",
        run_id=run_id, code_version="t")
    if not count(cluster, "research_scoring_configs"):
        put(cluster, "research_scoring_configs", config_sha256="b" * 64, config={})
    put(cluster, "research_score_records", domain=domain, score_run_id=run_id, kind="discovery",
        snapshot_id=snapshot, as_of=SCORE["scored_at"], scoring_config_sha256="b" * 64, code_version="t",
        score=80.0, tier="A", dimensions={}, explanation=[], metrics={}, scored_at=SCORE["scored_at"])


# ------------------------------------------------------------------ deleting a run

def test_a_company_only_this_run_owned_goes_with_everything_under_it(cluster, conn):
    run(cluster, "A", enriched=["a.com"])
    company(cluster, "a.com")
    score(cluster, "a.com", "A")
    qualification(cluster, "a.com", "A")
    put(cluster, "qualification_attempts", domain="a.com", run_id="A", status="succeeded", last_attempted_at=DURING)
    put(cluster, "contacts", domain="a.com", email="x@a.com", source="hunter", found_at=DURING)
    put(cluster, "saved_companies", domain="a.com", saved_at=DURING)
    put(cluster, "discovery_sources", domain="a.com", provider_name="p", discovered_at=DURING, url="u")
    put(cluster, "job_postings", domain="a.com", ats_provider="x", external_id="1", first_seen=DURING, last_seen=DURING)
    put(cluster, "run_company_matches", run_id="B", domain="a.com", matched_by="domain", matched_at=DURING)
    assert db.delete_run(conn, "A") == 1
    for table in ("companies", "scores", "qualifications", "qualification_attempts", "contacts", "saved_companies",
                  "discovery_sources", "job_postings", "run_company_matches", "runs"):
        assert count(cluster, table) == 0, table
    assert count(cluster, "agent_jobs") == 1          # job records are history of the run, not deleted


def test_a_company_other_runs_also_own_survives_with_all_its_research(cluster, conn):
    run(cluster, "A")
    run(cluster, "B")
    company(cluster, "shared.com")
    score(cluster, "shared.com", "A")
    score(cluster, "shared.com", "B")
    qualification(cluster, "shared.com", "B")
    put(cluster, "contacts", domain="shared.com", email="x@shared.com", source="hunter", found_at=DURING)
    assert db.delete_run(conn, "A") == 0
    assert domains(cluster) == ["shared.com"]
    assert count(cluster, "scores", "run_id = 'B'") == 1 and count(cluster, "scores", "run_id = 'A'") == 0
    assert count(cluster, "qualifications") == 1 and count(cluster, "contacts") == 1
    assert count(cluster, "runs", "run_id = 'B'") == 1
    assert db.delete_run(conn, "B") == 1 and domains(cluster) == []


def test_a_company_scored_elsewhere_is_never_taken_even_when_this_run_created_it(cluster, conn):
    run(cluster, "A", enriched=["x.com"])
    run(cluster, "B")
    company(cluster, "x.com", status="discovered")
    score(cluster, "x.com", "B")
    assert db.delete_run(conn, "A") == 0
    assert domains(cluster) == ["x.com"] and count(cluster, "scores") == 1


def test_a_suppression_listed_company_and_its_restriction_survive_its_runs_deletion(cluster, conn):
    run(cluster, "A", enriched=["dnc.com", "lost.com"])
    for d in ("dnc.com", "lost.com"):
        company(cluster, d)
        put(cluster, "suppression", domain=d, reason="client", added_at=DURING)
    score(cluster, "dnc.com", "A")
    assert db.delete_run(conn, "A") == 0
    assert domains(cluster) == ["dnc.com", "lost.com"]
    assert count(cluster, "suppression") == 2
    assert count(cluster, "scores") == 0 and count(cluster, "runs") == 0


def test_research_history_is_intact_and_only_grows(cluster, conn):
    run(cluster, "A")
    company(cluster, "a.com")
    score(cluster, "a.com", "A")
    history(cluster, "a.com", "A")
    run(cluster, "B")
    company(cluster, "b.com")
    put(cluster, "scores", domain="b.com", run_id="B", **{**SCORE, "scored_at": "2026-06-02T00:00:00+00:00"})   # no ledger record yet
    before = history_ids(cluster)
    db.delete_run(conn, "A")
    db.delete_run(conn, "B")
    after = history_ids(cluster)
    assert before <= after                                    # nothing recorded was lost
    assert count(cluster, "research_snapshots") == 1 and count(cluster, "research_snapshot_associations") == 1
    # 018: a score that was not in the ledger is copied there before it is deleted.
    assert count(cluster, "research_score_records", "kind = 'preserved_prior' AND domain = 'b.com'") == 1
    assert domains(cluster) == []


def test_the_service_role_still_cannot_rewrite_history(cluster, conn):
    run(cluster, "A")
    company(cluster, "a.com")
    history(cluster, "a.com", "A")
    done = cluster.run_sql("DELETE FROM research_snapshots;", role="service_role")
    assert done.returncode != 0 and count(cluster, "research_snapshots") == 1


# ------------------------------------------------------------------ unscored companies

def test_unscored_company_ownership_on_real_rows(cluster, conn):
    run(cluster, "A", enriched=["mine.com", "old.com", "other.com", "shared.com", "qual.com", "ghost.com", "early.com"],
        job_at="2026-06-01T12:00:00+02:00")                       # 10:00 UTC
    run(cluster, "B", enriched=["shared.com"], job_at="2026-06-01T11:00:00+00:00")
    put(cluster, "agent_jobs", job_id="Z-j", kind="discover", run_id="Z-deleted", status="done",
        created_at=JOB_START, updated_at=JOB_START)               # a deleted run's leftover job
    put(cluster, "agent_job_checkpoints", job_id="Z-j", checkpoint_key="enrich:mine.com", status="done",
        worker_id="w", updated_at=JOB_START)
    put(cluster, "agent_jobs", job_id="E-j", kind="discover", run_id="Enriching", status="running",
        created_at=JOB_START, updated_at=JOB_START)               # still enriching: no runs row yet
    put(cluster, "agent_job_checkpoints", job_id="E-j", checkpoint_key="enrich:early.com", status="started",
        worker_id="w", updated_at=JOB_START)
    company(cluster, "mine.com", status="discovered")
    company(cluster, "old.com", first_seen=BEFORE, status="discovered")
    company(cluster, "other.com", status="discovered")
    score(cluster, "other.com", "B")
    company(cluster, "shared.com", status="discovered")
    company(cluster, "qual.com", status="discovered")
    qualification(cluster, "qual.com", "B")
    company(cluster, "early.com", status="discovered")
    plan = db.plan_run_delete(conn, "A")
    assert plan.unscored == ["mine.com"]
    assert plan.kept == {"old.com": "existed_before_run", "other.com": "scored_by_another_run",
                         "shared.com": "touched_by_another_run", "qual.com": "qualified_by_another_run",
                         "early.com": "touched_by_another_run"}
    assert db.delete_run(conn, "A") == 1
    assert domains(cluster) == ["early.com", "old.com", "other.com", "qual.com", "shared.com"]


@pytest.mark.parametrize("status", ["pending", "running", "quota_blocked"])
def test_a_run_that_can_still_work_keeps_the_companies_it_has_claimed(cluster, conn, status):
    run(cluster, "A", enriched=["inflight.com"], status=status)
    company(cluster, "inflight.com", status="discovered")
    assert db.plan_run_delete(conn, "A").kept == {"inflight.com": "run_active"}
    with pytest.raises(db.RunActiveError):                      # refused outright; see the guard tests below
        db.delete_run(conn, "A")
    assert domains(cluster) == ["inflight.com"] and count(cluster, "runs", "run_id = 'A'") == 1


def test_a_command_line_run_with_no_job_leaves_its_unscored_companies(cluster, conn):
    run(cluster, "CLI", job=False)
    company(cluster, "x.com", status="discovered")
    assert db.delete_run(conn, "CLI") == 0 and domains(cluster) == ["x.com"]


def test_a_score_or_suppression_arriving_after_the_plan_is_honored(cluster, conn, monkeypatch):
    run(cluster, "A", enriched=["lost.com"])
    company(cluster, "a.com")
    score(cluster, "a.com", "A")
    company(cluster, "lost.com", status="discovered")
    real = db.plan_run_delete

    def plan_then_change(c, run_id):
        plan = real(c, run_id)
        score(cluster, "lost.com", "B")
        put(cluster, "suppression", domain="a.com", reason="client", added_at=DURING)
        return plan

    monkeypatch.setattr(db, "plan_run_delete", plan_then_change)
    assert db.delete_run(conn, "A") == 0
    assert domains(cluster) == ["a.com", "lost.com"] and count(cluster, "suppression") == 1


# ------------------------------------------------------------------ refusing an active run

GUARDED = TABLES + ("research_scoring_configs",)


def _fingerprint(cluster) -> dict[str, str]:
    """Every row of every table involved, as text, read straight from the database."""
    return {t: cluster.sql(f"SELECT coalesce(string_agg(x::text, E'\\n' ORDER BY x::text), '') FROM {t} x;",
                           user="postgres") for t in GUARDED}


class _Keep:
    """The route closes its connection; the test's connection must outlive a request."""
    def __init__(self, inner): self._inner = inner
    def close(self): pass
    def __getattr__(self, name): return getattr(self._inner, name)


@pytest.fixture
def api_client(conn, monkeypatch):
    from fastapi.testclient import TestClient
    from csg import api
    calls: list[str] = []
    monkeypatch.setattr(db, "connect", lambda: _Keep(conn))
    monkeypatch.setattr(api, "_delete_from_outreach", lambda run_id: calls.append(run_id) or None)
    with TestClient(api.app) as client:
        client.outreach_calls = calls
        yield client


def _populate(cluster, statuses):
    run(cluster, "A", enriched=["a.com", "lost.com", "dnc.com"], status=statuses[0])
    for n, status in enumerate(statuses[1:], start=1):
        put(cluster, "agent_jobs", job_id=f"A-j{n}", kind="discover", run_id="A", status=status,
            created_at=JOB_START, updated_at=JOB_START)
    for d, s in (("a.com", "scored"), ("lost.com", "discovered"), ("dnc.com", "scored")):
        company(cluster, d, status=s)
    score(cluster, "a.com", "A")
    score(cluster, "dnc.com", "A")
    qualification(cluster, "a.com", "A")
    put(cluster, "qualification_attempts", domain="a.com", run_id="A", status="succeeded", last_attempted_at=DURING)
    put(cluster, "run_company_matches", run_id="A", domain="a.com", matched_by="domain", matched_at=DURING)
    put(cluster, "suppression", domain="dnc.com", reason="client", added_at=DURING)
    put(cluster, "contacts", domain="a.com", email="x@a.com", source="hunter", found_at=DURING)
    history(cluster, "a.com", "A")


@pytest.mark.parametrize("statuses", [
    ("pending",), ("running",), ("quota_blocked",),
    ("done", "error", "running"), ("pending", "done"), ("cancelled", "quota_blocked", "done"),
])
def test_an_active_run_is_refused_and_not_one_row_changes(cluster, conn, api_client, statuses):
    _populate(cluster, statuses)
    before = _fingerprint(cluster)
    reply = api_client.delete("/runs/A")
    assert reply.status_code == 409 and "not finished" in reply.json()["detail"]
    assert _fingerprint(cluster) == before                     # all tables, as the database holds them
    assert api_client.outreach_calls == []
    assert domains(cluster) == ["a.com", "dnc.com", "lost.com"] and count(cluster, "suppression") == 1
    assert count(cluster, "research_snapshots") == 1 and count(cluster, "research_score_records") == 1
    assert count(cluster, "agent_job_checkpoints", "checkpoint_key LIKE 'enrich:%'") == 3
    with pytest.raises(db.RunActiveError):                     # the database layer refuses it as well
        db.delete_run(conn, "A")
    assert _fingerprint(cluster) == before


@pytest.mark.parametrize("statuses", [("done",), ("error",), ("cancelled",), ("done", "error", "cancelled")])
def test_a_finished_run_deletes_through_the_route_as_before(cluster, conn, api_client, statuses):
    _populate(cluster, statuses)
    before_history = count(cluster, "research_score_records")
    reply = api_client.delete("/runs/A")
    assert reply.status_code == 200 and reply.json() == {"status": "ok", "companies_removed": 2}
    assert domains(cluster) == ["dnc.com"] and count(cluster, "suppression") == 1
    assert count(cluster, "scores") == 0 and count(cluster, "qualifications") == 0 and count(cluster, "runs") == 0
    assert count(cluster, "research_score_records") >= before_history and count(cluster, "research_snapshots") == 1
    assert api_client.outreach_calls == ["A"]


def test_a_run_that_finishes_after_a_refusal_can_then_be_deleted(cluster, conn, api_client):
    _populate(cluster, ("running",))
    assert api_client.delete("/runs/A").status_code == 409
    cluster.sql("UPDATE agent_jobs SET status = 'done' WHERE run_id = 'A';", user="postgres")
    assert api_client.delete("/runs/A").status_code == 200
    assert domains(cluster) == ["dnc.com"]


def test_deleting_a_missing_run_is_unchanged(cluster, conn, api_client):
    _populate(cluster, ("done",))
    before = _fingerprint(cluster)
    reply = api_client.delete("/runs/nope")
    assert reply.status_code == 200 and reply.json() == {"status": "ok", "companies_removed": 0}
    assert _fingerprint(cluster) == before


# ------------------------------------------------------------------ failures and repeats

def _make_deletion_fail(cluster, domain):
    cluster.sql(
        "CREATE OR REPLACE FUNCTION boom() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"IF OLD.domain = '{domain}' THEN RAISE EXCEPTION 'simulated failure'; END IF; RETURN OLD; END $$;"
        "DROP TRIGGER IF EXISTS boom ON companies;"
        "CREATE TRIGGER boom BEFORE DELETE ON companies FOR EACH ROW EXECUTE FUNCTION boom();",
        user="postgres")


def test_a_failure_part_way_can_be_retried_and_repeating_it_is_harmless(cluster, conn):
    run(cluster, "A", enriched=["lost.com"])
    run(cluster, "Other")
    for d in ("a.com", "boom.com", "c.com"):
        company(cluster, d)
        score(cluster, d, "A")
    company(cluster, "lost.com", status="discovered")
    company(cluster, "keep.com")
    score(cluster, "keep.com", "Other")
    _make_deletion_fail(cluster, "boom.com")

    with pytest.raises((db.SupabaseError, httpx.HTTPError)):
        db.delete_run(conn, "A")
    # a.com is gone; the run, and what still needs deleting, are intact; nothing else was touched
    assert domains(cluster) == ["boom.com", "c.com", "keep.com", "lost.com"]
    assert count(cluster, "runs", "run_id = 'A'") == 1
    assert count(cluster, "scores", "run_id = 'A' AND domain IN ('boom.com','c.com')") == 2
    assert count(cluster, "scores", "run_id = 'Other'") == 1

    cluster.sql("DROP TRIGGER boom ON companies;", user="postgres")
    db.delete_run(conn, "A")
    assert domains(cluster) == ["keep.com"] and count(cluster, "runs", "run_id = 'A'") == 0
    assert db.delete_run(conn, "A") == 0                          # again: nothing to do, nothing damaged
    assert db.delete_run(conn, "A") == 0
    assert domains(cluster) == ["keep.com"] and count(cluster, "scores", "run_id = 'Other'") == 1


# ------------------------------------------------------------------ paged reads

def _seed_companies(cluster, n):
    cluster.sql("INSERT INTO companies (domain, name, first_seen) SELECT 'c' || lpad(i::text, 5, '0') || '.com', "
                f"'Company', now() FROM generate_series(1, {n}) i;", user="postgres")


@pytest.mark.parametrize("n", [0, 1, 99, 100, 101, 200, 250])
def test_select_all_returns_every_row_exactly_once_whatever_the_page_boundaries(cluster, conn, n):
    _seed_companies(cluster, n)
    expected = [f"c{i:05d}.com" for i in range(1, n + 1)]
    for page_size in (1000, 100, 30, 7):
        rows = db.select_all(conn, "companies", key="domain", select="domain", page_size=page_size)
        assert [r["domain"] for r in rows] == expected, (n, page_size)


def test_one_plain_select_is_capped_which_is_why_every_read_is_paged(cluster, conn):
    if not isinstance(conn, db.SupabaseConn):
        pytest.skip("the cap belongs to PostgREST")
    _seed_companies(cluster, 250)
    assert len(conn.select("companies", select="domain")) == MAX_ROWS
    assert len(db.all_companies(conn)) == 250
    assert len(ExistingCompanies.load(conn)._by_domain) == 250


def test_keyset_order_and_cursor_advance_on_real_data(cluster, conn):
    _seed_companies(cluster, 120)
    first = conn.select("companies", select="domain", order="domain.asc", limit=50)
    assert [r["domain"] for r in first] == [f"c{i:05d}.com" for i in range(1, 51)]
    after = conn.select("companies", select="domain", order="domain.asc", limit=5, domain=f"gt.{first[-1]['domain']}")
    assert [r["domain"] for r in after] == [f"c{i:05d}.com" for i in range(51, 56)]
    assert conn.select("companies", select="domain", order="domain.asc", domain="gt.c99999.com") == []


def test_paging_by_a_key_with_colons_and_dots(cluster, conn):
    """The checkpoint table pages on keys like `enrich:acme.com`."""
    put(cluster, "agent_jobs", job_id="j", kind="discover", status="done", created_at=JOB_START, updated_at=JOB_START)
    keys = ["discovery"] + [f"enrich:c{i:03d}.example-co.com" for i in range(65)]
    for key in keys:
        put(cluster, "agent_job_checkpoints", job_id="j", checkpoint_key=key, status="done", worker_id="w",
            updated_at=JOB_START)
    rows = db.select_all(conn, "agent_job_checkpoints", key="checkpoint_key", select="checkpoint_key",
                         job_id="eq.j", page_size=10)
    assert [r["checkpoint_key"] for r in rows] == sorted(keys)


def test_batched_in_lookups_see_every_settled_domain(cluster, conn):
    _seed_companies(cluster, 130)
    domains_ = [f"c{i:05d}.com" for i in range(1, 131)]
    for d in domains_[::2]:
        qualification(cluster, d, "R")
    put(cluster, "suppression", domain=domains_[1], reason="x", added_at=DURING)
    cluster.sql(f"UPDATE companies SET status = 'disqualified' WHERE domain = '{domains_[3]}';", user="postgres")
    assert db.settled_domains(conn, domains_) == set(domains_[::2]) | {domains_[1], domains_[3]}
    assert db.load_suppression(conn) == {domains_[1]}


# ------------------------------------------------------------------ discovery checkpoint

def test_a_partial_discovery_checkpoint_round_trips_through_the_real_function(cluster, conn):
    """What the top-up loop saves each round, written by the real
    save_agent_job_checkpoint and read back, is exactly what a restart restores."""
    from datetime import datetime, timezone

    from csg import discover
    from csg.discovery.base import CompanyCandidate

    now = datetime.now(timezone.utc)
    candidates = [CompanyCandidate(domain="new1.com", name="New One", source="s", discovered_at=now)]
    payload = {"partial": True, "rounds": 1, "stalled": 0, "seen": ["new1.com", "old.com"],
               "candidates": [c.model_dump(mode="json") for c in candidates],
               "rejected": [["Old Co", "old.com"]],
               "counts": {"researched_in_state": 1, "same_search_unlocated": 0, "settled": 0, "unlocated_matches": 0}}
    cluster.sql("INSERT INTO agent_jobs (job_id, kind, run_id, status, worker_id, lease_until, created_at, updated_at) "
                "VALUES ('J', 'discover', 'R', 'running', 'w', now() + interval '1 hour', now(), now());", user="postgres")
    saved = cluster.sql(
        f"SELECT save_agent_job_checkpoint('J', 'discovery', 'w', 'started', {_lit(payload)});", user="postgres")
    assert saved == "t"
    stored = json.loads(cluster.sql("SELECT payload FROM agent_job_checkpoints WHERE job_id = 'J';", user="postgres"))
    restored = discover._restore_discovery_partial({"status": "started", "payload": stored})
    assert restored["rounds"] == 1 and restored["seen"] == ["new1.com", "old.com"]
    assert [CompanyCandidate.model_validate(c).domain for c in restored["candidates"]] == ["new1.com"]
    # a later, finished save replaces it, and a finished discovery is no longer "partial"
    done = {"provider_name": "gemini_grounded_search", "candidates": payload["candidates"],
            "discovery_stats": {"discovery_rounds": 2}}
    cluster.sql(f"SELECT save_agent_job_checkpoint('J', 'discovery', 'w', 'done', {_lit(done)});", user="postgres")
    row = json.loads(cluster.sql("SELECT row_to_json(c) FROM agent_job_checkpoints c WHERE job_id = 'J';", user="postgres"))
    assert discover._restore_discovery_partial(row) is None
    assert discover._restore_discovery_manifest(row)[0] == "gemini_grounded_search"
