"""db.delete_company against a real, disposable PostgreSQL: the cascades, the history
triggers, the write-once selection and the LIKE delete of saved replies.

Skipped unless CSG_TEST_PG_BIN is set; see test_run_delete_postgres.py for the backends.
"""

from __future__ import annotations

from typing import Any

import pytest

from csg import db
from test_run_delete_postgres import (  # noqa: F401 -- `cluster` and `conn` are fixtures
    DURING, SqlConn, _ident, _lit, cluster, company, conn as base_conn, count, domains, history,
    history_ids, pytestmark, put, qualification, run, score,
)


class _Sql(SqlConn):
    """Adds the two PostgREST forms delete_company uses: `like` and a JSON path column."""

    def _where(self, params):
        likes = {c: e[5:] for c, e in params.items() if e.startswith("like.")}
        where = super()._where({c: e for c, e in params.items() if c not in likes})
        for column, pattern in likes.items():
            clause = f"{_ident(column)} LIKE {_lit(pattern.replace('*', '%'))}"
            where = f"{where} AND {clause}" if where else f" WHERE {clause}"
        return where

    def select(self, table: str, **params: Any):
        if "identity:research_outcomes->_identity" not in params.get("select", ""):
            return super().select(table, **params)
        rows = super().select(table, **{**params, "select": "domain,research_outcomes"})
        return [{"domain": r["domain"], "identity": (r["research_outcomes"] or {}).get("_identity")} for r in rows]


@pytest.fixture
def conn(base_conn):  # noqa: F811
    return _Sql(base_conn.cluster) if isinstance(base_conn, SqlConn) else base_conn


CHILDREN = ("scores", "qualifications", "qualification_attempts", "contacts", "saved_companies",
            "discovery_sources", "job_postings", "run_company_matches", "company_research_assessments",
            "company_evidence")


def everything(cluster, domain: str, run_id: str) -> None:
    company(cluster, domain)
    score(cluster, domain, run_id)
    qualification(cluster, domain, run_id)
    put(cluster, "qualification_attempts", domain=domain, run_id=run_id, status="succeeded", last_attempted_at=DURING)
    put(cluster, "contacts", domain=domain, email=f"x@{domain}", source="hunter", found_at=DURING)
    put(cluster, "saved_companies", domain=domain, saved_at=DURING)
    put(cluster, "discovery_sources", domain=domain, provider_name="p", discovered_at=DURING, url="u")
    put(cluster, "job_postings", domain=domain, ats_provider="x", external_id="1", first_seen=DURING,
        last_seen=DURING)
    put(cluster, "run_company_matches", run_id="B", domain=domain, matched_by="domain", matched_at=DURING)
    put(cluster, "company_research_assessments", assessment_id=f"as-{domain}", domain=domain,
        assessment_version=1, readiness_status="rejected", prospecting_disposition="rejected", assessed_at=DURING,
        category_assessments=[], hiring_model_assessments=[], decision_makers=[])
    put(cluster, "company_evidence", evidence_id="e1", assessment_id=f"as-{domain}", domain=domain,
        criterion="c", evidence_status="unavailable", unavailable_reason="r", confidence="high")


def checkpoint(cluster, key: str, payload: Any = None) -> None:
    put(cluster, "agent_job_checkpoints", job_id="A-j", checkpoint_key=key, status="done", worker_id="w",
        payload=payload or {}, updated_at=DURING)


def test_the_company_and_every_record_under_it_go(cluster, conn):
    run(cluster, "A", enriched=["a.com", "b.com"])
    everything(cluster, "a.com", "A")
    everything(cluster, "b.com", "A")
    history(cluster, "a.com", "A")
    for key in ("reply:a.com:identity", "site:a.com", "contacts:a.com", "auto:contacts:a.com",
                "reply:b.com:identity"):
        checkpoint(cluster, key)
    checkpoint(cluster, "advancement", {"domains": ["a.com", "b.com"]})
    recorded = history_ids(cluster)

    assert db.delete_company(conn, "a.com") == {"domain": "a.com", "also_claimed_by": []}

    assert domains(cluster) == ["b.com"]
    for table in CHILDREN:
        assert count(cluster, table, "domain = 'a.com'") == 0, table
        assert count(cluster, table, "domain = 'b.com'") == 1, table
    assert count(cluster, "agent_job_checkpoints", "checkpoint_key LIKE '%a.com%'") == 0
    assert count(cluster, "agent_job_checkpoints", "checkpoint_key LIKE '%b.com%'") == 2
    assert count(cluster, "agent_job_checkpoints", "checkpoint_key = 'advancement'") == 1
    assert count(cluster, "runs") == 1 and count(cluster, "agent_jobs") == 1
    assert recorded <= history_ids(cluster)          # history is append-only: nothing left it


def test_a_score_with_no_history_is_copied_into_it_as_it_is_deleted(cluster, conn):
    run(cluster, "A")
    company(cluster, "a.com")
    score(cluster, "a.com", "A")
    db.delete_company(conn, "a.com")
    assert count(cluster, "research_score_records", "domain = 'a.com' AND kind = 'preserved_prior'") == 1


def test_the_domain_can_be_stored_again_as_new(cluster, conn):
    run(cluster, "A")
    everything(cluster, "a.com", "A")
    db.delete_company(conn, "a.com")
    company(cluster, "a.com")
    assert db.settled_domains(conn, ["a.com"]) == set()


def test_a_suppressed_company_is_refused(cluster, conn):
    run(cluster, "A")
    everything(cluster, "a.com", "A")
    put(cluster, "suppression", domain="a.com", added_at=DURING)
    with pytest.raises(db.CompanyDeleteRefused):
        db.delete_company(conn, "a.com")
    assert domains(cluster) == ["a.com"] and count(cluster, "contacts") == 1


def test_a_running_job_refuses(cluster, conn):
    run(cluster, "A", status="running")
    everything(cluster, "a.com", "A")
    with pytest.raises(db.CompanyDeleteRefused):
        db.delete_company(conn, "a.com")
    assert domains(cluster) == ["a.com"]
