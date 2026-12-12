"""DELETE /runs/{id} refuses a run that can still do work.

A run with a pending, running or quota-blocked job may still claim, score,
qualify or resume, so deleting it would take companies it is working on. The
route answers 409 before anything is deleted (here or in Outreach); terminal
runs delete as before. Every refusal is checked against the whole in-memory
database, table by table, not against a return value.

The same rules run on a real PostgreSQL (and PostgREST) in test_run_delete_postgres.py.
"""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from csg import api, db
from pg_fake import FakeConn

JOB_START = "2026-06-01T10:00:00+00:00"
DURING = "2026-06-01T10:05:00"


def seed(conn, run_id="A", statuses=("done",)):
    """A run with one job per status, a scored company, an unscored one it claimed,
    a suppressed scored one, a qualification, a match, checkpoints and history."""
    conn.add("runs", {"run_id": run_id})
    for n, status in enumerate(statuses):
        conn.add("agent_jobs", {"job_id": f"{run_id}-j{n}", "run_id": run_id, "kind": "discover",
                                "created_at": JOB_START, "status": status})
    conn.add("agent_job_checkpoints",
             {"job_id": f"{run_id}-j0", "checkpoint_key": "discovery", "status": "done"},
             {"job_id": f"{run_id}-j0", "checkpoint_key": "enrich:scored.com", "status": "done"},
             {"job_id": f"{run_id}-j0", "checkpoint_key": "enrich:lost.com", "status": "done"},
             {"job_id": f"{run_id}-j0", "checkpoint_key": "enrich:dnc.com", "status": "done"})
    for domain, status in (("scored.com", "scored"), ("lost.com", "discovered"), ("dnc.com", "scored")):
        conn.add("companies", {"domain": domain, "name": domain, "first_seen": DURING, "status": status})
    for domain in ("scored.com", "dnc.com"):
        conn.add("scores", {"domain": domain, "run_id": run_id, "score": 80.0, "tier": "A"})
    conn.add("qualifications", {"domain": "scored.com", "run_id": run_id, "pain_summary": "p"})
    conn.add("run_company_matches", {"run_id": run_id, "domain": "scored.com", "matched_by": "domain"})
    conn.add("suppression", {"domain": "dnc.com", "reason": "client"})
    conn.add("research_snapshots", {"snapshot_id": "s1", "domain": "scored.com"})
    conn.add("research_snapshot_associations", {"association_id": "x1", "snapshot_id": "s1", "run_id": run_id})
    conn.add("research_score_records", {"score_record_id": "r1", "domain": "scored.com", "score_run_id": run_id})


def state(conn):
    return copy.deepcopy(conn.tables)


@pytest.fixture
def conn():
    return FakeConn(row_cap=7)


@pytest.fixture
def outreach_calls(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(api, "_delete_from_outreach", lambda run_id: calls.append(run_id) or None)
    return calls


@pytest.fixture
def client(conn, outreach_calls, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    with TestClient(api.app) as c:
        yield c


def names(conn, table, key):
    return sorted(r[key] for r in conn.tables.get(table, []))


# -- refused while the run can still work --------------------------------------------------

@pytest.mark.parametrize("status", ["pending", "running", "quota_blocked"])
def test_an_active_run_is_refused_with_409_and_nothing_changes(conn, client, outreach_calls, status):
    seed(conn, statuses=(status,))
    before = state(conn)
    reply = client.delete("/runs/A")
    assert reply.status_code == 409
    assert "not finished" in reply.json()["detail"] and status in reply.json()["detail"]
    assert "cancel" in reply.json()["detail"]
    assert state(conn) == before                      # every table, row for row
    assert outreach_calls == []                       # Outreach was not asked to delete either


@pytest.mark.parametrize("statuses", [
    ("done", "pending"), ("pending", "done"), ("error", "running", "done"),
    ("cancelled", "done", "quota_blocked"), ("done", "done", "done", "running"),
])
def test_any_active_job_among_several_blocks_the_delete(conn, client, outreach_calls, statuses):
    seed(conn, statuses=statuses)
    before = state(conn)
    assert client.delete("/runs/A").status_code == 409
    assert state(conn) == before and outreach_calls == []


def test_a_refused_delete_keeps_every_kind_of_record(conn, client):
    seed(conn, statuses=("running",))
    assert client.delete("/runs/A").status_code == 409
    assert names(conn, "companies", "domain") == ["dnc.com", "lost.com", "scored.com"]
    assert len(conn.tables["scores"]) == 2 and len(conn.tables["qualifications"]) == 1
    assert len(conn.tables["run_company_matches"]) == 1
    assert names(conn, "suppression", "domain") == ["dnc.com"]
    assert len(conn.tables["agent_job_checkpoints"]) == 4
    assert [len(conn.tables[t]) for t in ("research_snapshots", "research_snapshot_associations",
                                           "research_score_records")] == [1, 1, 1]
    assert names(conn, "runs", "run_id") == ["A"]


def test_a_refusal_can_be_retried_and_succeeds_once_the_run_is_finished(conn, client, outreach_calls):
    seed(conn, statuses=("running",))
    assert client.delete("/runs/A").status_code == 409
    assert client.delete("/runs/A").status_code == 409
    for job in conn.tables["agent_jobs"]:
        job["status"] = "done"
    reply = client.delete("/runs/A")
    assert reply.status_code == 200 and reply.json()["companies_removed"] == 2
    assert outreach_calls == ["A"]


def test_a_job_queued_between_the_plan_and_the_first_write_is_refused(conn, client, monkeypatch, outreach_calls):
    seed(conn, statuses=("done",))
    before = state(conn)
    real = db.plan_run_delete

    def plan_then_resume(c, run_id):
        plan = real(c, run_id)
        c.add("agent_jobs", {"job_id": "A-resume", "run_id": "A", "kind": "discover",
                             "created_at": JOB_START, "status": "pending"})
        return plan

    monkeypatch.setattr(db, "plan_run_delete", plan_then_resume)
    assert client.delete("/runs/A").status_code == 409
    after = state(conn)
    assert after.pop("agent_jobs")[-1]["job_id"] == "A-resume"      # the only change is the job queued by the test
    before.pop("agent_jobs")
    assert after == before and outreach_calls == []


def test_the_guard_reads_every_job_even_beyond_the_server_row_cap(conn, client):
    seed(conn, statuses=("done",) * 20 + ("pending",))              # 21 jobs, the cap is 7
    assert client.delete("/runs/A").status_code == 409


def test_deleting_through_the_db_layer_is_refused_too_before_any_read_for_deletion(conn):
    seed(conn, statuses=("quota_blocked",))
    before = state(conn)
    with pytest.raises(db.RunActiveError) as refused:
        db.delete_run(conn, "A")
    assert refused.value.states == ["quota_blocked"] and refused.value.run_id == "A"
    assert state(conn) == before


# -- finished runs and everything else behave as before -----------------------------------

@pytest.mark.parametrize("status", ["done", "error", "cancelled"])
def test_a_finished_run_still_deletes_normally(conn, client, outreach_calls, status):
    seed(conn, statuses=(status,))
    reply = client.delete("/runs/A")
    assert reply.status_code == 200
    assert reply.json() == {"status": "ok", "companies_removed": 2}   # scored.com and the unscored lost.com
    assert names(conn, "companies", "domain") == ["dnc.com"]          # suppression-listed: never removed
    assert names(conn, "suppression", "domain") == ["dnc.com"]
    assert conn.tables["scores"] == [] and conn.tables["qualifications"] == [] and conn.tables["runs"] == []
    assert len(conn.tables["research_score_records"]) == 1            # history untouched
    assert outreach_calls == ["A"]


def test_several_finished_jobs_do_not_block_the_delete(conn, client):
    seed(conn, statuses=("done", "error", "cancelled", "done"))
    assert client.delete("/runs/A").status_code == 200


def test_another_runs_active_job_does_not_block_this_runs_delete(conn, client):
    seed(conn, "A", statuses=("done",))
    conn.add("runs", {"run_id": "B"})
    conn.add("agent_jobs", {"job_id": "B-j0", "run_id": "B", "kind": "discover",
                            "created_at": JOB_START, "status": "running"})
    assert client.delete("/runs/A").status_code == 200
    assert names(conn, "runs", "run_id") == ["B"]


def test_a_missing_run_behaves_as_it_always_did(conn, client, outreach_calls):
    seed(conn, "A", statuses=("done",))
    before = state(conn)
    reply = client.delete("/runs/nope")
    assert reply.status_code == 200 and reply.json() == {"status": "ok", "companies_removed": 0}
    assert state(conn) == before and outreach_calls == ["nope"]


def test_all_is_still_not_a_deletable_run(conn, client):
    assert client.delete("/runs/all").status_code == 400
