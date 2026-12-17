"""Migration 017 and the lineage policy against a real, disposable PostgreSQL
and PostgREST, driving the application code over HTTP.

Skipped unless both are named:

    CSG_TEST_PG_BIN     directory holding initdb, pg_ctl and psql
    CSG_TEST_POSTGREST  path to a postgrest executable

The cluster is created for the test session and destroyed afterwards (see
pg_harness.py). No database URL or key is read from anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

import pg_harness
from csg import api, db, discover, export, pipeline, qualify, re_research, rescore, snapshots
from csg.config import load_config
from csg.discovery.base import CompanyCandidate
from csg.jobs_discovery import JobDiscoveryResult
from csg.models import Company, JobPosting
from csg.scoring import evaluate

PG_BIN = os.environ.get("CSG_TEST_PG_BIN")
POSTGREST = os.environ.get("CSG_TEST_POSTGREST")
pytestmark = pytest.mark.skipif(
    not (PG_BIN and POSTGREST), reason="set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST to run")

ROOT = pg_harness.ROOT
MIGRATION = ROOT / "migrations" / "017_company_research_snapshots.sql"
PROTECTION = ROOT / "migrations" / "018_research_history_protection.sql"
VERIFY = ROOT / "docs" / "research_snapshots" / "verify_017_018_readonly.sql"
TABLES = (
    "research_snapshots", "research_posting_versions", "research_snapshot_postings",
    "research_snapshot_associations", "research_scoring_configs", "research_score_records",
    "research_score_inputs", "research_history_purges",
)
EXISTING = ("companies", "job_postings", "scores", "runs", "company_research_assessments",
            "company_evidence", "contacts", "qualifications", "agent_jobs")
RECORD_SNAPSHOT = "record_research_snapshot(jsonb, jsonb, jsonb)"
RECORD_SCORE = "record_research_score(jsonb, text[])"


def _schema_before_017(directory: Path) -> Path:
    text = (ROOT / "schema.sql").read_text(encoding="utf-8")
    path = directory / "schema_before_017.sql"
    path.write_text(text[:text.index("-- 017:")], encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    base = tmp_path_factory.mktemp("pg")
    with pg_harness.disposable_cluster(
        base, Path(PG_BIN), postgrest=Path(POSTGREST), sql_files=(_schema_before_017(base),),
    ) as made:
        made.apply_file(MIGRATION)   # onto a pre-017 database, as in production
        made.apply_file(MIGRATION)   # and again: it must be safe to repeat
        yield made


def _connect(cluster) -> db.SupabaseConn:
    conn = db.SupabaseConn(cluster.rest_url, cluster.service_key)
    conn._client = httpx.Client(
        base_url=cluster.rest_url, headers=db._supabase_headers(cluster.service_key), timeout=30)
    return conn


@pytest.fixture
def conn(cluster, monkeypatch):
    _wipe(cluster)
    made = _connect(cluster)
    # Anything in the code under test that opens its own connection gets this
    # cluster, never whatever .env points at.
    monkeypatch.setattr(db, "connect", lambda *a, **k: _connect(cluster))
    yield made
    made.close()


def _wipe(cluster) -> None:
    present = [t for t in EXISTING + TABLES]
    cluster.sql(
        "SET session_replication_role = replica;\n"
        + "".join(f"DELETE FROM {t};\n" for t in present),
        user="postgres")


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@contextmanager
def broken(cluster, *functions: str):
    """Make lineage fail the way a missing grant or a dropped function would."""
    for name in functions:
        cluster.sql(f"REVOKE EXECUTE ON FUNCTION {name} FROM service_role;")
    try:
        yield
    finally:
        for name in functions:
            cluster.sql(f"GRANT EXECUTE ON FUNCTION {name} TO service_role;")


def count(cluster, table: str, where: str = "TRUE") -> int:
    return int(cluster.sql(f"SELECT COUNT(*) FROM {table} WHERE {where};"))


def rejected(cluster, sql: str, expect: str, **kw: Any) -> None:
    done = cluster.run_sql(sql, **kw)
    assert done.returncode != 0, f"was allowed: {sql}"
    assert expect.lower() in done.stderr.lower(), done.stderr


def company(domain: str = "acme.example", **extra: Any) -> Company:
    base: dict[str, Any] = dict(
        domain=domain, name="Acme Data", employee_count=400, industry="Software",
        description="Builds data platforms. Urgently hiring.",
        research_outcomes={"_summary": {"status": "complete", "counts": {"verified": 3}},
                           "_metrics": {"finished_at": "2026-03-01T10:00:00+00:00"}},
        research_evidence=[{"field": "industry", "source_url": f"https://{domain}/about",
                            "claim": "write to press.office@acme.example"}],
    )
    base.update(extra)
    return Company(**base)


def read_now() -> dict[str, str]:
    """The employer's board, read just now."""
    stamp = datetime.now(timezone.utc).isoformat()
    return {"retrieved_at": stamp, "listing_fetched_at": stamp,
            "board_identity": "linked_from_company_site"}


def posting(domain: str = "acme.example", ident: str = "1", **extra: Any) -> JobPosting:
    now = db.utcnow()
    base: dict[str, Any] = dict(
        domain=domain, ats_provider="greenhouse", source="ats", external_id=ident,
        title="Senior Machine Learning Engineer", department="Engineering",
        location="Austin, TX", employment_type="Full-time", url=f"https://{domain}/jobs/{ident}",
        posted_at=now - timedelta(days=3),
        description="Urgent contract role. Questions: talent.team@acme.example",
        raw={"requisition_id": "R-9", "_csg_validation": {
            "ownership": "verified", "current": "verified",
            "active_source": "live_ats_board", "run_id": "run-1", **read_now()}},
        delivery_fit="US", practice_area="ai_ml", practice_areas=["ai_ml"],
    )
    base.update(extra)
    return JobPosting(**base)


def seed(conn, c: Company, postings: list[JobPosting]) -> None:
    db.upsert_company(conn, c)
    db.upsert_postings(conn, postings)


def history_text(cluster) -> str:
    return "\n".join(cluster.sql(f"SELECT COALESCE(json_agg(t)::text, '') FROM {name} t;")
                     for name in TABLES)


# --- the schema itself -----------------------------------------------------

def _differences(cluster) -> list[str]:
    out = cluster.sql(VERIFY.read_text(encoding="utf-8"))
    return [line for line in out.splitlines() if not line.startswith("info|")]


def test_verification_query_reports_no_difference_and_detects_them(cluster, protected):
    assert _differences(cluster) == []
    purge = "FUNCTION purge_research_history(text, text, boolean)"
    for role, expected in (("service_role", {"service_role"}),
                           ("PUBLIC", {"service_role", "anon", "authenticated", "PUBLIC"})):
        cluster.sql(f"GRANT EXECUTE ON {purge} TO {role};")
        try:
            found = _differences(cluster)
        finally:
            cluster.sql(f"REVOKE EXECUTE ON {purge} FROM {role};")
        assert {line.split("|")[1].rsplit(" ", 1)[1] for line in found} == expected, found
    cluster.sql("ALTER TABLE scores DISABLE TRIGGER scores_preserve_history;")
    try:
        found = _differences(cluster)
    finally:
        cluster.sql("ALTER TABLE scores ENABLE TRIGGER scores_preserve_history;")
    assert len(found) == 1 and found[0].startswith("trigger|scores.scores_preserve_history")


def test_verification_query_reports_a_database_without_018(cluster):
    found = _differences(cluster)
    assert any("scores_preserve_history" in line for line in found)
    assert any("csg_preserve_score" in line for line in found)


def test_verification_query_counts_unrecorded_scores(cluster, conn, cfg, protected):
    c = company()
    seed(conn, c, [])
    db.save_score(conn, "legacy", evaluate(cfg, c, [], db.utcnow()))
    out = cluster.sql(VERIFY.read_text(encoding="utf-8"))
    assert "info|scores not yet in the ledger (copied only when changed or deleted)||1" in out


def test_full_schema_file_matches_the_migrated_database(tmp_path):
    with pg_harness.disposable_cluster(tmp_path, Path(PG_BIN)) as fresh:
        out = fresh.sql(VERIFY.read_text(encoding="utf-8"))
    assert [line for line in out.splitlines() if not line.startswith("info|")] == []


def test_foreign_keys_and_unique_indexes_exist(cluster):
    keys = cluster.sql(
        "SELECT conrelid::regclass || ' -> ' || confrelid::regclass FROM pg_constraint "
        "WHERE contype = 'f' AND conrelid::regclass::text LIKE 'research_%' ORDER BY 1;").splitlines()
    assert keys == [
        "research_score_inputs -> research_score_records",
        "research_score_inputs -> research_snapshot_postings",
        "research_score_records -> research_score_records",
        "research_score_records -> research_scoring_configs",
        "research_score_records -> research_snapshots",
        "research_snapshot_associations -> research_snapshots",
        "research_snapshot_postings -> research_posting_versions",
        "research_snapshot_postings -> research_snapshots",
    ]
    # Nothing in history points at a table that run deletion touches.
    assert not any(k.split(" -> ")[1] in EXISTING for k in keys)
    unique = cluster.sql(
        "SELECT indexname FROM pg_indexes WHERE tablename LIKE 'research_%' "
        "AND indexdef LIKE 'CREATE UNIQUE%' AND indexname NOT LIKE '%pkey' ORDER BY 1;").splitlines()
    assert "uq_research_snapshot_associations" in unique
    assert any("snapshot_seq" in name for name in unique)


# --- capture ----------------------------------------------------------------

def test_capture_is_idempotent_and_sequences_changes(cluster, conn):
    c, p = company(), posting()
    seed(conn, c, [p])
    first = snapshots.capture(conn, c, [p], reason="scoring", run_id="run-1")
    again = snapshots.capture(conn, c, [p], reason="scoring", run_id="run-1")
    other = snapshots.capture(conn, c, [p], reason="scoring", run_id="run-2")
    assert (first.seq, first.reused) == (1, False)
    assert again.reused and other.reused and again.snapshot_id == first.snapshot_id
    assert count(cluster, "research_snapshot_associations") == 2   # the retry added none

    changed = snapshots.capture(conn, c.model_copy(update={"industry": "Fintech"}), [p],
                                reason="research")
    back = snapshots.capture(conn, c, [p], reason="research")
    assert (changed.seq, back.seq, back.reused) == (2, 3, False)
    assert count(cluster, "research_posting_versions") == 1        # unchanged posting stored once


def test_retried_capture_with_no_run_or_job_adds_nothing(cluster, conn):
    c = company()
    for _ in range(3):
        snapshots.capture(conn, c, [], reason="backfill")
    assert count(cluster, "research_snapshot_associations") == 1


def test_concurrent_captures_keep_one_ordered_history(cluster, conn):
    def run(industry: str):
        mine = _connect(cluster)
        try:
            return snapshots.capture(mine, company(industry=industry), [], reason="research",
                                     run_id=industry)
        finally:
            mine.close()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(run, [f"i{n}" for n in range(8)]))
    assert cluster.sql("SELECT string_agg(snapshot_seq::text, ',' ORDER BY snapshot_seq) "
                       "FROM research_snapshots;") == "1,2,3,4,5,6,7,8"
    with ThreadPoolExecutor(8) as pool:
        same = list(pool.map(lambda _: run("same"), range(8)))
    assert len({s.snapshot_id for s in same}) == 1
    assert count(cluster, "research_snapshots") == 9


def test_contact_emails_never_reach_history(cluster, conn):
    c, p = company(), posting(raw={
        "applyUrl": "mailto:recruiter.name%40acme.example",
        "_csg_validation": {"ownership": "verified", "current": "verified",
                            "active_source": "live_ats_board", "note": "x@acme.example"}})
    seed(conn, c, [p])
    cluster.sql(
        "INSERT INTO company_research_assessments (assessment_id, domain, assessment_version, "
        "readiness_status, prospecting_disposition, decision_makers, assessed_at) VALUES "
        "('a1','acme.example',1,'unverified_pipeline','needs_review',"
        "'[{\"name\":\"Invented Person\",\"hunter_email\":\"invented.person@acme.example\"}]', NOW());",
        user="postgres")
    made = snapshots.capture_stored(conn, c, reason="research")
    snapshots.record_score(conn, "run-1", evaluate(load_config(), c, [p], db.utcnow()), made, [p],
                           load_config(), as_of=db.utcnow(), kind="discovery")
    stored = history_text(cluster)
    assert "[email removed]" in stored
    assert not snapshots._EMAIL.search(stored), snapshots._EMAIL.search(stored)


def test_hunter_data_stays_out_and_live_contacts_are_untouched(cluster, conn, cfg):
    c = company(description="Contact Dana Quill about hiring.")
    p = posting(description="Urgent contract. Recruiter Dana Quill, (415) 555-0134.")
    seed(conn, c, [p])
    db.save_contacts(conn, c.domain, [{
        "email": "dana.quill@acme.example", "first_name": "Dana", "last_name": "Quill",
        "position": "Head of Talent", "linkedin_url": "https://www.linkedin.com/in/dana-q"}], "hunter")
    before = conn.select("contacts")
    made = snapshots.capture(conn, c, [p], reason="scoring", run_id="run-1")
    # The score's inputs must address the same redacted posting versions.
    snapshots.record_score(conn, "run-1", evaluate(cfg, c, [p], db.utcnow()), made, [p], cfg,
                           as_of=db.utcnow(), kind="discovery")
    assert count(cluster, "research_score_inputs") == 1
    stored = history_text(cluster).lower()
    for secret in ("quill", "555-0134", "linkedin.com/in", "dana.q"):
        assert secret not in stored, secret
    assert conn.select("contacts") == before
    assert "Dana Quill" in db.get_company(conn, c.domain).description      # live row unchanged


def test_unreadable_contacts_mean_no_snapshot(cluster, conn, cfg, monkeypatch):
    cluster.sql("REVOKE SELECT ON contacts FROM service_role;")
    try:
        stats = _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    finally:
        cluster.sql("GRANT SELECT ON contacts TO service_role;")
    assert stats.lineage_missing == 1 and count(cluster, "research_snapshots") == 0


def test_snapshot_keeps_everything_scoring_reads(cluster, conn, cfg):
    c = company()
    offset = posting(ident="2", posted_at="2026-03-01T22:00:00-07:00", first_seen=None,
                     title="DevOps Engineer", practice_areas=["cloud_devops"])
    postings = [posting(), offset]
    now = db.utcnow()
    made = snapshots.capture(conn, c, postings, reason="scoring", as_of=now)
    stored = conn.select("research_snapshots", snapshot_id=f"eq.{made.snapshot_id}")[0]
    links = conn.select("research_snapshot_postings", snapshot_id=f"eq.{made.snapshot_id}")
    versions = {v["posting_version_id"]: v for v in conn.select("research_posting_versions")}
    rebuilt_company, rebuilt = snapshots.reconstruct(
        stored["company"], [{**versions[row["posting_version_id"]], **row} for row in links])
    original = evaluate(cfg, c, postings, now).model_dump(mode="json")
    again = evaluate(cfg, rebuilt_company,
                     sorted(rebuilt, key=lambda p: p.external_id), now).model_dump(mode="json")
    assert again == original
    assert {p.raw.get("requisition_id") for p in rebuilt} == {"R-9"}
    assert stored["source_urls"] == ["https://acme.example/about"]


# --- immutability and access ------------------------------------------------

def _fill_every_table(cluster, conn) -> None:
    c, p = company(), posting()
    seed(conn, c, [p])
    cfg = load_config()
    made = snapshots.capture(conn, c, [p], reason="scoring", run_id="run-1")
    snapshots.record_score(conn, "run-1", evaluate(cfg, c, [p], db.utcnow()), made, [p], cfg,
                           as_of=db.utcnow(), kind="discovery")
    snapshots.capture(conn, company("gone.example"), [], reason="research")
    cluster.sql("SELECT purge_research_history('gone.example', 'test', TRUE);")
    assert all(count(cluster, t) > 0 for t in TABLES)


def test_history_cannot_be_changed_even_by_its_owner(cluster, conn):
    _fill_every_table(cluster, conn)
    for table in TABLES:
        column = cluster.sql(
            f"SELECT attname FROM pg_attribute WHERE attrelid = '{table}'::regclass "
            "AND attnum > 0 AND attidentity = '' ORDER BY attnum DESC LIMIT 1;")
        rejected(cluster, f"UPDATE {table} SET {column} = {column};", "append-only")
        rejected(cluster, f"DELETE FROM {table};", "append-only")
        rejected(cluster, f"TRUNCATE {table} CASCADE;", "append-only")


def test_service_role_can_only_read_and_record(cluster, conn):
    _fill_every_table(cluster, conn)
    for table in TABLES:
        assert cluster.run_sql(f"SELECT 1 FROM {table};", role="service_role").returncode == 0
        for sql in (f"DELETE FROM {table};", f"INSERT INTO {table} DEFAULT VALUES;",
                    f"TRUNCATE {table};"):
            rejected(cluster, sql, "permission denied", role="service_role")
        for role in ("anon", "authenticated"):
            rejected(cluster, f"SELECT 1 FROM {table};", "permission denied", role=role)
    rejected(cluster, "SET csg.history_purge = 'on'; DELETE FROM research_snapshots;",
             "permission denied", role="service_role")
    rejected(cluster, "SELECT purge_research_history('acme.example', 'x', TRUE);",
             "permission denied", role="service_role")
    for role in ("anon", "authenticated"):
        for call in ("record_research_snapshot('{}','[]','{}')", "record_research_score('{}','{}')",
                     "purge_research_history('a','b',TRUE)"):
            rejected(cluster, f"SELECT {call};", "permission denied", role=role)
    with pytest.raises(db.SupabaseError):
        conn.rpc("purge_research_history", {"p_domain": "acme.example", "p_reason": "x"})


def test_purge_is_dry_by_default_scoped_and_audited(cluster, conn):
    _fill_every_table(cluster, conn)
    snapshots.capture(conn, company("keep.example"), [], reason="research")
    out = json.loads(cluster.sql("SELECT purge_research_history('acme.example', 'erasure');"))
    assert out["dry_run"] and count(cluster, "research_snapshots", "domain='acme.example'") == 1
    cluster.sql("SELECT purge_research_history('acme.example', 'erasure', TRUE);")
    for table in ("research_snapshots", "research_posting_versions", "research_score_records"):
        assert count(cluster, table, "domain='acme.example'") == 0
    assert count(cluster, "research_snapshots", "domain='keep.example'") == 1
    assert count(cluster, "research_history_purges", "domain='acme.example'") == 1
    assert count(cluster, "scores") == 1   # purge never touches live tables


# --- score lineage ------------------------------------------------------------

def test_score_names_its_exact_snapshot_and_postings(cluster, conn, cfg):
    c, used, unused = company(), posting(), posting(ident="2", raw={})
    seed(conn, c, [used, unused])
    made = snapshots.capture(conn, c, [used, unused], reason="scoring", run_id="run-1")
    result = evaluate(cfg, c, [used], db.utcnow())
    with snapshots.job_scope("job-7"):
        snapshots.record_score(conn, "run-1", result, made, [used], cfg,
                               as_of=db.utcnow(), kind="discovery")
    record = conn.select("research_score_records")[0]
    assert record["snapshot_id"] == made.snapshot_id and record["job_id"] == "job-7"
    assert [r["posting_version_id"] for r in conn.select("research_score_inputs")] == [
        snapshots.posting_version(used)["posting_version_id"]]
    row = conn.select("scores")[0]
    assert row["scored_at"] == record["scored_at"] and row["score"] == pytest.approx(record["score"])
    assert row["metrics"]["lineage"] == {"status": "recorded", "snapshot_id": made.snapshot_id}
    assert conn.select("research_scoring_configs")[0]["config"]["weights"] == cfg.raw["weights"]


def test_inputs_outside_the_snapshot_reject_the_whole_score(cluster, conn, cfg):
    c, p = company(), posting()
    seed(conn, c, [p])
    made = snapshots.capture(conn, c, [], reason="scoring")      # posting not in snapshot
    result = evaluate(cfg, c, [p], db.utcnow())
    with pytest.raises(snapshots.LineageError):
        snapshots.record_score(conn, "run-1", result, made, [p], cfg,
                               as_of=db.utcnow(), kind="discovery")
    assert count(cluster, "scores") == 0 and count(cluster, "research_score_records") == 0
    assert "lineage" not in result.metrics


def test_snapshot_of_another_company_is_rejected(cluster, conn, cfg):
    other = snapshots.capture(conn, company("other.example"), [], reason="scoring")
    c = company()
    seed(conn, c, [])
    with pytest.raises(snapshots.LineageError):
        snapshots.record_score(conn, "run-1", evaluate(cfg, c, [], db.utcnow()), other, [], cfg,
                               as_of=db.utcnow(), kind="discovery")
    assert count(cluster, "scores") == 0


def test_lost_response_after_commit_is_not_recorded_twice(cluster, conn, cfg, monkeypatch):
    c = company()
    seed(conn, c, [])
    made = snapshots.capture(conn, c, [], reason="scoring")
    real = conn.rpc

    def lose_response(name, payload):
        real(name, payload)
        raise httpx.ReadTimeout("response lost")

    monkeypatch.setattr(conn, "rpc", lose_response)
    state = snapshots.save_pipeline_score(
        conn, "run-1", evaluate(cfg, c, [], db.utcnow()), made, [], cfg, as_of=db.utcnow())
    assert state == snapshots.RECORDED
    assert count(cluster, "research_score_records") == 1
    assert conn.select("scores")[0]["metrics"]["lineage"]["status"] == "recorded"


def _plan(domain: str) -> re_research.Plan:
    built = re_research.Plan(max_calls=10)
    built.candidates = [re_research.Candidate(
        domain=domain, reasons=("x",), estimated_calls=1, summary_status=None,
        request_version=None, last_researched_at=None)]
    return built


# --- failure policy through the real pipeline ------------------------------

def _run_pipeline(conn, cfg, monkeypatch, c: Company, run_id: str,
                  postings: list[JobPosting] | None = None) -> pipeline.Stats:
    found = postings if postings is not None else [posting(c.domain)]

    async def no_ats(*_a, **_k):
        return None

    async def jobs(*_a, **_k):
        return JobDiscoveryResult(postings=[p.model_copy(deep=True) for p in found],
                                  method="careers_page", source="careers page",
                                  hiring_signal="confirmed")

    monkeypatch.setattr(pipeline.ats, "detect", no_ats)
    monkeypatch.setattr(pipeline, "discover_jobs", jobs)
    return asyncio.run(pipeline.run(cfg, [c], conn, run_id, use_cache=False))


def _assert_never_qualified_or_handed_off(conn, run_id: str, domain: str, monkeypatch, tmp_path):
    cluster_contacts = [{"email": "buyer@acme.example", "position": "Head of Talent"}]
    db.save_contacts(conn, domain, cluster_contacts, "test")
    # Force the tier that would otherwise qualify, so only lineage can stop it.
    conn.update("scores", {"tier": "A"}, run_id=f"eq.{run_id}")
    for force in (False, True):
        assert qualify.pending_rows(conn, run_id, force=force) == []
    db.save_qualification_attempt(conn, run_id, domain, status="failed")
    assert qualify.failed_rows(conn, run_id) == []
    assert qualify.blocked_domains(conn, run_id) == [domain]

    async def never(*_a, **_k):
        raise AssertionError("qualification or contact discovery was attempted")

    monkeypatch.setattr(qualify, "_complete_with_retry", never)
    monkeypatch.setattr(discover.qualify_mod, "qualify_run", never)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", never)
    stats = discover.DiscoveryStats(region="x", run_id=run_id)
    asyncio.run(discover._auto_qualify_and_contact(conn, run_id, 10, stats, None))
    assert stats.auto_qualify_top_n == 0 and stats.qualify is None

    for view in (run_id, "all"):
        detail = api.company_detail(view, domain)        # what Outreach imports
        assert detail["outreach_ready"] is False and detail["contacts"] == []
        assert detail["handoff_blocked"]["reason"] == "score_lineage_missing"
    exported = json.loads(export.to_jsonl(conn, run_id, path=tmp_path / "x.jsonl")
                          .read_text(encoding="utf-8").splitlines()[0])
    assert exported["outreach_ready"] is False and exported["contacts"] == []
    assert "buyer@" not in export.to_csv(conn, run_id, path=tmp_path / "x.csv").read_text(
        encoding="utf-8")


def test_healthy_pipeline_records_lineage_and_stays_eligible(cluster, conn, cfg, monkeypatch):
    stats = _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    assert (stats.failed, stats.lineage_missing) == (0, 0)
    row = conn.select("scores")[0]
    assert row["metrics"]["lineage"]["status"] == "recorded"
    assert count(cluster, "research_score_inputs") == 1
    conn.update("scores", {"tier": "A"}, run_id="eq.run-1")
    assert [r["domain"] for r in qualify.pending_rows(conn, "run-1")] == ["acme.example"]
    db.save_contacts(conn, "acme.example", [{"email": "buyer@acme.example"}], "test")
    detail = api.company_detail("run-1", "acme.example")
    # Lineage blocks nothing here. Readiness still needs the rest of the gate
    # (this company is not qualified, and its research is thin), and a held
    # company's contact stays out of the hand-off.
    codes = {r["code"] for r in detail["handoff"]["reasons"]}
    assert "score_lineage_missing" not in codes and "not_qualified_in_run" in codes
    assert detail["handoff_blocked"]["reason"] != "score_lineage_missing"
    assert detail["outreach_ready"] is False and detail["contacts"] == []


@pytest.mark.parametrize("functions", [(RECORD_SNAPSHOT,), (RECORD_SCORE,),
                                       (RECORD_SNAPSHOT, RECORD_SCORE)],
                         ids=["snapshot-fails", "score-record-fails", "both-fail"])
def test_failed_lineage_keeps_the_score_but_blocks_it(
    cluster, conn, cfg, monkeypatch, tmp_path, functions,
):
    with broken(cluster, *functions):
        stats = _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    assert (stats.failed, stats.lineage_missing, stats.scored) == (0, 1, 1)
    assert stats.company_outcomes[0]["lineage"] == "missing"
    row = conn.select("scores")[0]
    assert row["metrics"]["lineage"]["status"] == "missing"
    assert "lineage_missing=1" in conn.select("runs")[0]["notes"]
    assert count(cluster, "research_score_records") == 0
    _assert_never_qualified_or_handed_off(conn, "run-1", "acme.example", monkeypatch, tmp_path)


def test_existing_score_is_never_replaced_without_lineage(cluster, conn, cfg, monkeypatch):
    _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    before = conn.select("scores")
    with broken(cluster, RECORD_SCORE):
        stats = _run_pipeline(conn, cfg, monkeypatch, company(industry="Changed"), "run-1")
    assert stats.failed == 1
    assert stats.company_outcomes[0]["reason"] == "lineage_unavailable"
    assert conn.select("scores") == before
    assert conn.select("companies")[0]["status"] != "error"


def test_rescore_stops_without_lineage(cluster, conn, cfg, monkeypatch):
    _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    before = conn.select("scores")

    async def never(*_a, **_k):
        raise AssertionError("qualified without lineage")

    monkeypatch.setattr(rescore.qualify_mod, "qualify_run", never)
    for function in (RECORD_SNAPSHOT, RECORD_SCORE):
        with broken(cluster, function):
            out = asyncio.run(rescore.rescore_domain(conn, cfg, "acme.example", qualify=True))
        assert out["outcome"] == "lineage_unavailable" and "qualification" not in out
        assert conn.select("scores") == before


def test_rescore_records_baseline_and_leaves_it_untouched(cluster, conn, cfg, monkeypatch):
    _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    baseline = conn.select("scores")[0]
    out = asyncio.run(rescore.rescore_domain(conn, cfg, "acme.example"))
    assert out["outcome"] == "scored"
    assert conn.select("scores", run_id="eq.run-1")[0] == baseline
    record = conn.select("research_score_records", kind="eq.rescore")[0]
    first = conn.select("research_score_records", score_run_id="eq.run-1")[0]
    assert record["baseline_run_id"] == "run-1"
    assert record["baseline_record_id"] == first["score_record_id"]


def test_pre_017_score_is_copied_before_it_is_replaced(cluster, conn, cfg):
    c = company()
    seed(conn, c, [])
    old = evaluate(cfg, c, [], db.utcnow())
    db.save_score(conn, "legacy", old)
    for _ in range(2):
        made = snapshots.capture(conn, c, [], reason="scoring", run_id="legacy")
        snapshots.record_score(conn, "legacy", evaluate(cfg, c, [], db.utcnow()), made, [], cfg,
                               as_of=db.utcnow(), kind="resume")
    assert count(cluster, "research_score_records", "kind='preserved_prior'") == 1
    assert count(cluster, "research_score_records", "kind='resume'") == 2


def test_research_is_not_overwritten_without_lineage(cluster, conn, monkeypatch):
    seed(conn, company(), [posting()])
    before = conn.select("companies")

    def never(*_a, **_k):
        raise AssertionError("paid research ran without lineage")

    monkeypatch.setattr(discover, "enrich_company_firmographics", never)
    with broken(cluster, RECORD_SNAPSHOT):
        pairs, _skipped, failures = asyncio.run(discover._enrich_all(
            conn, [CompanyCandidate(domain="acme.example", source="test",
                                    discovered_at=db.utcnow())], "US", None))
        assert pairs == [] and failures == {"lineage_unavailable": 1}
        report = re_research.execute(
            _plan("acme.example"), execute=True, load=lambda d: db.get_company(conn, d), enrich=never,
            save=lambda c: db.upsert_company(conn, c),
            snapshot=lambda c, reason: snapshots.capture_stored(conn, c, reason=reason))
        assert report["results"][0]["outcome"] == "lineage_unavailable"
        with pytest.raises(discover.DiscoveryError):
            asyncio.run(discover.resume_stalled(load_config(), "run-1", ["acme.example"], conn=conn))
    assert conn.select("companies") == before


def test_state_before_re_research_is_recoverable(cluster, conn):
    seed(conn, company(industry="Original"), [posting()])

    def enrich(c):
        c.industry = "Rewritten"
        return None

    report = re_research.execute(
        _plan("acme.example"), execute=True, load=lambda d: db.get_company(conn, d), enrich=enrich,
        save=lambda c: db.upsert_company(conn, c),
        snapshot=lambda c, reason: snapshots.capture_stored(conn, c, reason=reason))
    assert report["results"][0]["outcome"] == "enriched"
    kept = conn.select("research_snapshots", order="snapshot_seq.asc")
    assert [s["company"]["industry"] for s in kept] == ["Original", "Rewritten"]


# --- run deletion -------------------------------------------------------------

def test_deleting_a_run_keeps_recorded_history(cluster, conn, cfg, monkeypatch):
    _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    kept = {t: count(cluster, t) for t in TABLES}
    assert db.delete_run(conn, "run-1") == 1
    assert all(count(cluster, t) == 0 for t in ("runs", "scores", "companies", "job_postings"))
    assert {t: count(cluster, t) for t in TABLES} == kept


def test_without_018_deleting_a_run_loses_a_pre_017_score(cluster, conn, cfg):
    """Documents the gap the 018 draft closes."""
    c = company()
    seed(conn, c, [])
    db.save_score(conn, "legacy", evaluate(cfg, c, [], db.utcnow()))
    db.delete_run(conn, "legacy")
    assert count(cluster, "scores") == 0 and count(cluster, "research_score_records") == 0


@pytest.fixture
def protected(cluster):
    cluster.apply_file(PROTECTION)
    cluster.apply_file(PROTECTION)
    try:
        yield
    finally:
        cluster.sql("DROP TRIGGER scores_preserve_history ON scores; DROP FUNCTION csg_preserve_score();")


def test_018_preserves_pre_017_scores(cluster, conn, cfg, protected, monkeypatch):
    c = company()
    seed(conn, c, [])
    # ``save_score`` stamps ``scored_at`` with the clock itself. Two scorings in the same clock tick (the Windows
    # clock ticks every ~15 ms, so back to back they are usually identical) are the very same row, and rewriting a
    # row with itself preserves nothing -- correctly -- so the test fixes the clock instead of racing it.
    start = db.utcnow()
    ticks = iter([start + timedelta(seconds=n) for n in range(10)])
    monkeypatch.setattr(db, "utcnow", lambda: next(ticks))
    db.save_score(conn, "legacy", evaluate(cfg, c, [], db.utcnow()))
    db.save_score(conn, "legacy", evaluate(cfg, c, [], db.utcnow()))   # older code re-scoring, a moment later
    assert count(cluster, "research_score_records", "kind='preserved_prior'") == 1
    db.delete_run(conn, "legacy")                                      # cascade included
    assert count(cluster, "scores") == 0
    assert count(cluster, "research_score_records", "kind='preserved_prior'") == 2


def test_018_does_not_duplicate_recorded_scores(cluster, conn, cfg, monkeypatch, protected):
    _run_pipeline(conn, cfg, monkeypatch, company(), "run-1")
    _run_pipeline(conn, cfg, monkeypatch, company(industry="Changed"), "run-1")
    db.delete_run(conn, "run-1")
    assert count(cluster, "research_score_records") == 2
    assert count(cluster, "research_score_records", "kind='preserved_prior'") == 0


def test_018_protects_pre_017_scores_from_the_app_role(cluster, conn, cfg, protected):
    c = company()
    seed(conn, c, [])
    db.save_score(conn, "legacy", evaluate(cfg, c, [], db.utcnow()))
    conn.delete("companies", domain="eq.acme.example")      # cascades into scores
    assert count(cluster, "scores") == 0
    assert count(cluster, "research_score_records", "kind='preserved_prior'") == 1
    rejected(cluster, "DELETE FROM research_score_records;", "permission denied", role="service_role")


def test_018_restores_the_purge_restriction(cluster, protected):
    cluster.sql("GRANT EXECUTE ON FUNCTION purge_research_history(text, text, boolean) TO service_role;")
    cluster.apply_file(PROTECTION)
    rejected(cluster, "SELECT purge_research_history('a', 'b', TRUE);", "permission denied",
             role="service_role")


# --- backfill -------------------------------------------------------------------

def _backfill_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("backfill", ROOT / "scripts" / "backfill_snapshots.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _live_tables(cluster) -> str:
    return "\n".join(cluster.sql(
        f"SELECT md5(COALESCE(string_agg(t::text, '|' ORDER BY t::text), '')) FROM {name} t;")
        for name in EXISTING)


def test_backfill_records_baselines_and_changes_nothing_else(cluster, conn, cfg, protected):
    backfill = _backfill_module()
    for n in range(3):
        c = company(f"c{n}.example", description=f"Ask Dana Quill{n}.")
        seed(conn, c, [posting(c.domain)])
        db.save_score(conn, "old-run", evaluate(cfg, c, [], db.utcnow()))
        db.save_contacts(conn, c.domain, [{
            "email": f"dana@c{n}.example", "first_name": "Dana", "last_name": f"Quill{n}"}], "hunter")
    live = _live_tables(cluster)
    reviewed = backfill.plan(conn)
    assert reviewed["company_count"] == 3 and count(cluster, "research_snapshots") == 0
    assert reviewed["privacy_rules"] == snapshots.PRIVACY_RULES
    assert reviewed["contact_records_not_copied"] == 3 and reviewed["contact_leaks"] == 0
    assert reviewed["contact_names_removed_from_text"] == 3
    assert backfill.plan(conn)["manifest"] == reviewed["manifest"]
    with pytest.raises(SystemExit):
        backfill.execute(conn, expect_companies=2, expect_manifest=reviewed["manifest"])
    done = backfill.execute(conn, expect_companies=3, expect_manifest=reviewed["manifest"])
    assert len(done["captured"]) == 3 and done["failed"] == []
    assert _live_tables(cluster) == live
    assert count(cluster, "research_score_records") == 0
    assert count(cluster, "research_snapshot_associations",
                 "reason='backfill' AND run_id IS NULL AND job_id IS NULL "
                 "AND code_version LIKE 'current-state-baseline;%'") == 3
    assert count(cluster, "research_snapshots",
                 "company->'_snapshot_label'->>'kind' = 'current_state_baseline'") == 3
    assert "quill" not in history_text(cluster).lower()
    backfill.execute(conn, expect_companies=3, expect_manifest=reviewed["manifest"])
    assert count(cluster, "research_snapshots") == 3
    assert count(cluster, "research_snapshot_associations") == 3
    assert count(cluster, "research_posting_versions") == 3
    assert _live_tables(cluster) == live
    assert count(cluster, "research_score_records") == 0      # 018 fires only on change


def test_backfill_refuses_changed_state_or_active_jobs(cluster, conn):
    backfill = _backfill_module()
    seed(conn, company(), [])
    reviewed = backfill.plan(conn)
    db.upsert_company(conn, company(industry="Changed since review"))
    with pytest.raises(SystemExit, match="differs"):
        backfill.execute(conn, expect_companies=1, expect_manifest=reviewed["manifest"])
    cluster.sql("INSERT INTO agent_jobs (job_id, kind, status, done, total, created_at, updated_at) "
                "VALUES ('j','discover','running',0,1,NOW(),NOW());", user="postgres")
    with pytest.raises(SystemExit, match="not finished"):
        backfill.execute(conn, expect_companies=1, expect_manifest=backfill.plan(conn)["manifest"])
    assert count(cluster, "research_snapshots") == 0
