"""The manual Top N refill's queries against a real, disposable PostgreSQL *and PostgREST*.

Skipped unless both are named (see test_advancement_postgres.py):

    CSG_TEST_PG_BIN     directory holding initdb, pg_ctl and psql
    CSG_TEST_POSTGREST  path to a postgrest executable

``test_refill_postgres.py`` proves the database behaviour with the calls translated to SQL; this file proves
the part that translation could not: that PostgREST itself accepts and answers the refill's query syntax
(``in.(...)`` on ``job_id``/``domain``, ``gte.<timestamp with +00:00>``, ``order``/``limit``) and that the
application's own persistence code (``db.SupabaseConn`` over HTTP) behaves on it. The cluster is created for the
test session, listens on loopback only and is destroyed afterwards; no URL or key is read from anywhere, so it
cannot be pointed at a real project. Nothing is sent and no provider (Hunter, Gemini) is called.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

import pg_harness
from csg import db, handoff, jobs, refill
from csg.models import Company, ScoreResult

PG_BIN = os.environ.get("CSG_TEST_PG_BIN")
POSTGREST = os.environ.get("CSG_TEST_POSTGREST")
pytestmark = pytest.mark.skipif(
    not (PG_BIN and POSTGREST), reason="set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST to run")

RUN = "run-refill-rest"
MONTH = "2026-12-01T00:00:00+00:00"
# Rank order (score, highest first): the first three are the recorded Top 3.
TEN = [("a1.example", "A", 91.0), ("a2.example", "A", 84.0), ("b1.example", "B", 72.0),
       ("b2.example", "B", 70.0), ("b3.example", "B", 66.0), ("b4.example", "B", 61.0),
       ("b5.example", "B", 55.0), ("c1.example", "C", 40.0)]


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    with pg_harness.disposable_cluster(
        tmp_path_factory.mktemp("pgrefillrest"), Path(PG_BIN), postgrest=Path(POSTGREST),
    ) as made:
        assert made.rest_url.startswith("http://127.0.0.1:")      # the target is the disposable cluster
        yield made


def _connect(cluster) -> db.SupabaseConn:
    assert cluster.rest_url.startswith("http://127.0.0.1:")
    conn = db.SupabaseConn(cluster.rest_url, cluster.service_key)
    conn._client = httpx.Client(
        base_url=cluster.rest_url, headers=db._supabase_headers(cluster.service_key), timeout=30)
    return conn


@pytest.fixture
def conn(cluster):
    cluster.sql(
        "SET session_replication_role = replica;\n"
        + "".join(f"DELETE FROM {t};\n" for t in (
            "agent_job_checkpoints", "agent_jobs", "api_usage", "suppression", "scores", "contacts",
            "companies", "runs")), user="postgres")
    made = _connect(cluster)
    yield made
    made.close()


def _seed(conn, specs=TEN) -> None:
    db.start_run(conn, RUN, "test", len(specs))
    for domain, tier, score in specs:
        db.upsert_company(conn, Company(domain=domain, name=domain, region="US"))
        db.save_score(conn, RUN, ScoreResult(domain=domain, score=score, tier=tier, metrics={}))


def _selection(conn, domains) -> None:
    jobs.record_run_checkpoint(conn, RUN, handoff.ADVANCEMENT_KEY, {"domains": domains, "top_n": len(domains)})


def _contact(cluster, domain: str, verification: str = "valid") -> None:
    cluster.sql(f"INSERT INTO contacts (domain, email, first_name, position, seniority, verification, source, found_at) "
                f"VALUES ('{domain}', 'p@{domain}', 'P', 'VP People', 'senior', '{verification}', 'hunter', "
                f"'2026-12-10T00:00:00+00:00');", user="postgres")


def _usage(cluster, domain: str, kind: str, at: str, provider: str = "hunter") -> None:
    cluster.sql(f"INSERT INTO api_usage (provider, call_kind, domain, success, created_at) "
                f"VALUES ('{provider}', '{kind}', '{domain}', true, '{at}');", user="postgres")


def test_hunter_count_sends_a_timestamp_with_an_offset_and_counts_only_this_months_searches(conn, cluster):
    _usage(cluster, "a.example", "domain_search", "2026-11-30T23:59:59+00:00")        # last month
    _usage(cluster, "a.example", "domain_search", "2026-12-01T00:00:00+00:00")        # the first instant
    _usage(cluster, "b.example", "domain_search", "2026-12-16T09:30:00.123456+00:00")
    _usage(cluster, "b.example", "email_verifier", "2026-12-10T00:00:00+00:00")       # not a search
    _usage(cluster, "b.example", "domain_search", "2026-12-10T00:00:00+00:00", provider="gemini")

    assert db.hunter_search_count_since(conn, MONTH) == 2
    assert db.hunter_search_count_since(conn, "2026-12-17T00:00:00+00:00") == 0


def test_the_in_list_filters_on_job_ids_and_domains_are_understood(conn, cluster):
    _seed(conn)
    _selection(conn, ["a1.example", "a2.example", "b1.example"])
    for domains in (["b2.example"], ["b3.example"]):
        jobs.record_run_checkpoint(conn, RUN, handoff.REFILL_KEY, {"run_id": RUN, "domains": domains})
    _contact(cluster, "a1.example")
    _contact(cluster, "b2.example")

    # list_run_checkpoints asks job_id=in.(uuid,uuid,...); contacts_by_domain asks domain=in.(a.example,...)
    found = jobs.list_run_checkpoints(conn, RUN, handoff.REFILL_KEY)
    assert [c["payload"]["domains"] for c in found] == [["b2.example"], ["b3.example"]]
    assert handoff.refilled_domains(conn, RUN, strict=True) == ["b2.example", "b3.example"]
    assert set(db.contacts_by_domain(conn, ["a1.example", "b2.example", "zz.example"])) == {"a1.example", "b2.example"}
    assert jobs.list_run_checkpoints(conn, "another-run", handoff.REFILL_KEY) == []


def test_a_refill_is_not_refused_by_the_selections_guard_and_the_selection_stays_write_once(conn):
    _seed(conn)
    _selection(conn, ["a1.example", "a2.example", "b1.example"])
    jobs.record_run_checkpoint(conn, RUN, handoff.REFILL_KEY, {"run_id": RUN, "domains": ["b2.example"]})
    original = handoff.recorded_checkpoint(conn, RUN, strict=True)

    with pytest.raises(db.SupabaseError):
        _selection(conn, ["z.example"])

    assert handoff.recorded_checkpoint(conn, RUN, strict=True) == original
    assert handoff.refilled_domains(conn, RUN, strict=True) == ["b2.example"]


def test_the_plan_proposes_the_next_ranked_eligible_company_and_reads_nothing_it_should_not(conn, cluster):
    _seed(conn)
    _selection(conn, ["a1.example", "a2.example", "b1.example"])
    _contact(cluster, "a1.example")                       # a2 and b1 have no usable email: two open slots
    db.add_suppression(conn, "b2.example", "asked not to be contacted")
    for _ in range(3):                                     # one search per step: a full lookup, made just now
        _usage(cluster, "b3.example", "domain_search", datetime.now(timezone.utc).isoformat())

    plan = refill.plan(conn, RUN)

    assert plan["eligible"] and plan["open_slots"] == 2
    assert plan["needs_contact"] == ["a2.example", "b1.example"]
    reasons = {s["domain"]: s["reason"] for s in plan["skipped"]}
    assert set(reasons) == {"b2.example", "b3.example"}
    assert "do-not-contact" in reasons["b2.example"] and "searched in full" in reasons["b3.example"]
    assert [(c["domain"], c["max_searches"]) for c in plan["candidates"]] == [("b4.example", 3), ("b5.example", 3)]
    assert plan["max_searches"] == 6                       # the cost is shown before anything is confirmed
    assert "c1.example" not in {c["domain"] for c in plan["candidates"]}      # Tier C is never offered
    assert plan["hunter"]["used_this_month"] == 3


def test_apply_enforces_the_approved_count_and_records_one_append_only_refill(conn, cluster):
    _seed(conn)
    _selection(conn, ["a1.example", "a2.example", "b1.example"])
    _contact(cluster, "a1.example")
    plan = refill.plan(conn, RUN)
    pick = [plan["candidates"][0]["domain"]]
    cost = plan["candidates"][0]["max_searches"]

    with pytest.raises(refill.RefillError):                   # an approval below the worst-case cost is refused
        refill.apply(conn, RUN, pick, cost - 1)
    assert handoff.refilled_domains(conn, RUN, strict=True) == []      # and wrote nothing

    done = refill.apply(conn, RUN, pick, cost)
    assert done["added"] == pick
    assert handoff.refilled_domains(conn, RUN, strict=True) == pick
    with pytest.raises(refill.RefillError):                   # the same company cannot be added twice
        refill.apply(conn, RUN, pick, cost)
    assert handoff.refilled_domains(conn, RUN, strict=True) == pick


@pytest.mark.parametrize("cap, searches", [(5, 12), (1000, 2350)])
def test_a_month_with_more_searches_than_the_servers_row_cap_is_counted_in_full(tmp_path, cap, searches):
    """PostgREST's ``db-max-rows`` is the cap Supabase applies to one response (1,000 by default). The monthly count
    pages past it, so the quota can never read lower than what was recorded; the last page is not short-circuited."""
    with pg_harness.disposable_cluster(tmp_path, Path(PG_BIN), postgrest=Path(POSTGREST), max_rows=cap) as capped:
        made = _connect(capped)
        try:
            capped.sql("INSERT INTO api_usage (provider, call_kind, success, created_at) "
                       f"SELECT 'hunter', 'domain_search', true, '2026-12-10T00:00:00+00:00' FROM generate_series(1, {searches});"
                       "INSERT INTO api_usage (provider, call_kind, success, created_at) "      # rows that must not count
                       f"SELECT 'hunter', 'domain_search', true, '2026-11-10T00:00:00+00:00' FROM generate_series(1, {cap + 1});"
                       "INSERT INTO api_usage (provider, call_kind, success, created_at) "
                       f"SELECT 'gemini', 'enrich', true, '2026-12-10T00:00:00+00:00' FROM generate_series(1, {cap + 1});",
                       user="postgres")
            assert len(made.select("api_usage", provider="eq.hunter", limit=10000)) == cap      # the cap is real here
            counted = db.hunter_search_count_since(made, MONTH)
        finally:
            made.close()
    assert counted == searches
