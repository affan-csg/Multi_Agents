"""Deleting a run: which companies go with it, and which are never touched.

A company goes only when no other run owns its research -- including a company
that was claimed but never scored, when (and only when) the run is shown to have
created it. Anything unclear is kept. Suppression-listed companies always stay.
Offline, on the paging-faithful in-memory fake.
"""

from __future__ import annotations

import pytest

from csg import db
from pg_fake import FakeConn

JOB_START = "2026-06-01T10:00:00+00:00"
BEFORE = "2026-05-01T00:00:00"          # a company that existed before the run began
DURING = "2026-06-01T10:05:00"          # one created while the run was working


def company(conn, domain, first_seen=DURING, status="scored"):
    conn.add("companies", {"domain": domain, "name": domain.split(".")[0], "first_seen": first_seen, "status": status})


def score(conn, domain, run_id):
    conn.add("scores", {"domain": domain, "run_id": run_id, "score": 80.0, "tier": "A"})


def run(conn, run_id, jobs=(JOB_START,), enriched=(), status="done"):
    """A run row, its job(s) and `enrich:<domain>` checkpoints on the first job."""
    conn.add("runs", {"run_id": run_id})
    for n, created in enumerate(jobs):
        conn.add("agent_jobs", {"job_id": f"{run_id}-job{n}", "run_id": run_id, "kind": "discover",
                                "created_at": created, "status": status})
    for domain in enriched:
        conn.add("agent_job_checkpoints", {"job_id": f"{run_id}-job0", "checkpoint_key": f"enrich:{domain}", "status": "done"})
    conn.add("agent_job_checkpoints", {"job_id": f"{run_id}-job0", "checkpoint_key": "discovery", "status": "done"})


def domains(conn):
    return sorted(r["domain"] for r in conn.tables.get("companies", []))


@pytest.fixture
def conn():
    return FakeConn(row_cap=7)           # a server cap well under every table here


# -- scored companies (the original rule) -----------------------------------------------

def test_a_company_only_this_run_scored_goes_with_it(conn):
    run(conn, "A", enriched=["a.com"])
    company(conn, "a.com")
    score(conn, "a.com", "A")
    assert db.delete_run(conn, "A") == 1
    assert domains(conn) == [] and conn.tables["scores"] == [] and conn.tables["runs"] == []


def test_a_company_another_run_also_scored_stays_with_all_its_research(conn):
    run(conn, "A")
    run(conn, "B")
    company(conn, "shared.com")
    score(conn, "shared.com", "A")
    score(conn, "shared.com", "B")
    conn.add("qualifications", {"domain": "shared.com", "run_id": "B"})
    conn.add("contacts", {"domain": "shared.com", "email": "x@shared.com"})
    assert db.delete_run(conn, "A") == 0
    assert domains(conn) == ["shared.com"]
    assert [(s["domain"], s["run_id"]) for s in conn.tables["scores"]] == [("shared.com", "B")]
    assert conn.tables["qualifications"] == [{"domain": "shared.com", "run_id": "B"}]
    assert len(conn.tables["contacts"]) == 1
    assert db.delete_run(conn, "B") == 1                       # now nothing else owns it
    assert domains(conn) == []


def test_a_match_never_keeps_a_company_alive(conn):
    run(conn, "A")
    company(conn, "a.com")
    score(conn, "a.com", "A")
    conn.add("run_company_matches", {"run_id": "B", "domain": "a.com", "matched_by": "domain"})
    assert db.delete_run(conn, "A") == 1 and domains(conn) == []


def test_a_run_with_more_scores_than_the_server_cap_is_fully_removed(conn):
    run(conn, "A")
    for i in range(40):
        company(conn, f"c{i:02d}.com")
        score(conn, f"c{i:02d}.com", "A")
    assert db.delete_run(conn, "A") == 40
    assert domains(conn) == [] and conn.tables["scores"] == []


# -- companies that were claimed but never scored --------------------------------------------

def test_an_unscored_company_this_run_created_goes_with_it_and_can_be_found_again(conn):
    run(conn, "A", enriched=["lost.com", "scored.com"])
    company(conn, "lost.com", status="discovered")           # claimed, then the pipeline never scored it
    company(conn, "scored.com")
    score(conn, "scored.com", "A")
    plan = db.plan_run_delete(conn, "A")
    assert (plan.scored, plan.unscored, plan.kept) == (["scored.com"], ["lost.com"], {})
    assert db.delete_run(conn, "A") == 2
    assert domains(conn) == []                               # nothing left to exclude it by


def test_an_unscored_company_that_existed_before_the_run_is_kept(conn):
    run(conn, "A", enriched=["old.com"])
    company(conn, "old.com", first_seen=BEFORE, status="discovered")
    assert db.plan_run_delete(conn, "A").kept == {"old.com": "existed_before_run"}
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["old.com"]


def test_an_unscored_company_another_run_scored_is_kept(conn):
    run(conn, "A", enriched=["x.com"])
    run(conn, "B")
    company(conn, "x.com", status="discovered")
    score(conn, "x.com", "B")
    assert db.plan_run_delete(conn, "A").kept == {"x.com": "scored_by_another_run"}
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["x.com"]
    assert [s["run_id"] for s in conn.tables["scores"]] == ["B"]


@pytest.mark.parametrize("table", ["qualifications", "qualification_attempts"])
def test_an_unscored_company_another_run_qualified_is_kept(conn, table):
    run(conn, "A", enriched=["x.com"])
    company(conn, "x.com", status="discovered")
    conn.add(table, {"domain": "x.com", "run_id": "B"})
    assert db.plan_run_delete(conn, "A").kept == {"x.com": "qualified_by_another_run"}
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["x.com"]


def test_an_unscored_company_another_live_run_also_enriched_is_kept(conn):
    run(conn, "A", enriched=["x.com"])
    run(conn, "B", enriched=["x.com"])
    company(conn, "x.com", status="discovered")
    assert db.plan_run_delete(conn, "A").kept == {"x.com": "touched_by_another_run"}
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["x.com"]


def test_a_run_still_enriching_has_no_runs_row_yet_but_still_counts(conn):
    run(conn, "A", enriched=["x.com"])
    conn.add("agent_jobs", {"job_id": "B-job0", "run_id": "B", "kind": "discover", "created_at": JOB_START,
                            "status": "running"})            # B is enriching: its runs row is not written yet
    conn.add("agent_job_checkpoints", {"job_id": "B-job0", "checkpoint_key": "enrich:x.com", "status": "started"})
    company(conn, "x.com", status="discovered")
    assert db.plan_run_delete(conn, "A").kept == {"x.com": "touched_by_another_run"}
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["x.com"]


def test_a_deleted_runs_leftover_jobs_do_not_block_a_later_delete(conn):
    # Run Z was deleted earlier; its jobs and checkpoints stay behind (no foreign key).
    conn.add("agent_jobs", {"job_id": "Z-job0", "run_id": "Z", "created_at": JOB_START})
    conn.add("agent_job_checkpoints", {"job_id": "Z-job0", "checkpoint_key": "enrich:x.com", "status": "done"})
    run(conn, "A", enriched=["x.com"])
    company(conn, "x.com", status="discovered")
    assert db.delete_run(conn, "A") == 1 and domains(conn) == []


@pytest.mark.parametrize("status", ["pending", "running", "quota_blocked"])
def test_a_run_that_can_still_work_keeps_the_companies_it_has_claimed(conn, status):
    run(conn, "A", enriched=["inflight.com"], status=status)
    company(conn, "inflight.com", status="discovered")          # claimed, not scored yet
    # The plan alone still protects them (defence in depth); deleting the run is refused
    # outright (see test_delete_run_active_guard.py).
    assert db.plan_run_delete(conn, "A").kept == {"inflight.com": "run_active"}
    with pytest.raises(db.RunActiveError):
        db.delete_run(conn, "A")
    assert domains(conn) == ["inflight.com"] and [r["run_id"] for r in conn.tables["runs"]] == ["A"]


@pytest.mark.parametrize("status", ["done", "error", "cancelled"])
def test_a_finished_run_gives_up_its_unscored_companies(conn, status):
    run(conn, "A", enriched=["lost.com"], status=status)
    company(conn, "lost.com", status="discovered")
    assert db.delete_run(conn, "A") == 1 and domains(conn) == []


def test_a_job_started_after_the_plan_still_protects_unscored_companies(conn, monkeypatch):
    run(conn, "A", enriched=["lost.com"])
    company(conn, "lost.com", status="discovered")
    real = db.plan_run_delete

    def plan_then_resume(c, run_id):
        plan = real(c, run_id)
        c.add("agent_jobs", {"job_id": "A-resume", "run_id": "A", "kind": "discover",
                             "created_at": JOB_START, "status": "pending"})
        return plan

    monkeypatch.setattr(db, "plan_run_delete", plan_then_resume)
    with pytest.raises(db.RunActiveError):                      # caught by the re-check before the first write
        db.delete_run(conn, "A")
    assert domains(conn) == ["lost.com"] and [r["run_id"] for r in conn.tables["runs"]] == ["A"]


def test_a_run_with_no_job_leaves_its_unscored_companies_alone(conn):
    run(conn, "CLI", jobs=())
    company(conn, "x.com", status="discovered")
    assert db.delete_run(conn, "CLI") == 0 and domains(conn) == ["x.com"]


def test_another_runs_checkpoints_do_not_make_this_run_the_owner(conn):
    run(conn, "A")
    run(conn, "B", enriched=["x.com"])
    company(conn, "x.com", status="discovered")
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["x.com"]


@pytest.mark.parametrize("job_at, first_seen", [("not a date", DURING), (JOB_START, "garbage"), (JOB_START, None)])
def test_unreadable_timestamps_keep_the_company(conn, job_at, first_seen):
    run(conn, "A", jobs=(job_at,), enriched=["x.com"])
    company(conn, "x.com", first_seen=first_seen, status="discovered")
    assert db.plan_run_delete(conn, "A").kept == {"x.com": "ownership_unclear"}
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["x.com"]


def test_timestamps_are_compared_in_utc(conn):
    # 12:00 at +02:00 is 10:00 UTC, so a company first seen at 10:30 UTC was created during the run.
    run(conn, "A", jobs=("2026-06-01T12:00:00+02:00",), enriched=["in.com", "out.com"])
    company(conn, "in.com", first_seen="2026-06-01T10:30:00", status="discovered")
    company(conn, "out.com", first_seen="2026-06-01T09:30:00", status="discovered")
    plan = db.plan_run_delete(conn, "A")
    assert plan.unscored == ["in.com"] and plan.kept == {"out.com": "existed_before_run"}


def test_the_earliest_of_several_jobs_marks_the_start_of_the_run(conn):
    run(conn, "A", jobs=("2026-06-01T11:00:00+00:00", JOB_START), enriched=["x.com"])    # a resume came later
    company(conn, "x.com", first_seen="2026-06-01T10:20:00", status="discovered")
    assert db.plan_run_delete(conn, "A").unscored == ["x.com"]


def test_an_enrichment_checkpoint_without_a_company_is_ignored(conn):
    run(conn, "A", enriched=["never-saved.com"])
    assert db.plan_run_delete(conn, "A").unscored == [] and db.delete_run(conn, "A") == 0


# -- suppression ------------------------------------------------------------------------------

def test_a_suppression_listed_company_is_never_removed_with_its_run(conn):
    run(conn, "A", enriched=["dnc.com", "lost.com"])
    for d in ("dnc.com", "lost.com"):
        company(conn, d)
    score(conn, "dnc.com", "A")
    conn.add("suppression", {"domain": "dnc.com", "reason": "client"}, {"domain": "lost.com", "reason": "client"})
    plan = db.plan_run_delete(conn, "A")
    assert plan.kept == {"dnc.com": "suppression_listed", "lost.com": "suppression_listed"}
    assert db.delete_run(conn, "A") == 0
    assert domains(conn) == ["dnc.com", "lost.com"]
    assert {r["domain"] for r in conn.tables["suppression"]} == {"dnc.com", "lost.com"}   # restriction intact
    assert conn.tables["scores"] == [] and conn.tables["runs"] == []                      # but the run is gone


def test_a_suppression_added_after_the_plan_is_still_honored(conn, monkeypatch):
    run(conn, "A")
    company(conn, "a.com")
    score(conn, "a.com", "A")
    real = db.plan_run_delete

    def plan_then_suppress(c, run_id):
        plan = real(c, run_id)
        c.add("suppression", {"domain": "a.com", "reason": "client"})
        return plan

    monkeypatch.setattr(db, "plan_run_delete", plan_then_suppress)
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["a.com"]


def test_a_score_added_after_the_plan_is_still_honored(conn, monkeypatch):
    run(conn, "A", enriched=["lost.com"])
    company(conn, "a.com")
    score(conn, "a.com", "A")
    company(conn, "lost.com", status="discovered")
    real = db.plan_run_delete

    def plan_then_score(c, run_id):
        plan = real(c, run_id)
        score(c, "a.com", "B")
        score(c, "lost.com", "B")
        return plan

    monkeypatch.setattr(db, "plan_run_delete", plan_then_score)
    assert db.delete_run(conn, "A") == 0 and domains(conn) == ["a.com", "lost.com"]


# -- history and retries -------------------------------------------------------------------------

def test_research_history_tables_are_never_touched(conn):
    run(conn, "A")
    company(conn, "a.com")
    score(conn, "a.com", "A")
    history = {t: [{"domain": "a.com", "n": 1}] for t in (
        "research_snapshots", "research_snapshot_associations", "research_score_records",
        "research_posting_versions", "research_history_purges")}
    for table, rows in history.items():
        conn.add(table, *rows)
    db.delete_run(conn, "A")
    assert {t: conn.tables[t] for t in history} == history


def test_a_failure_part_way_leaves_the_run_so_a_retry_finishes_the_job(conn):
    run(conn, "A", enriched=["lost.com"])
    for d in ("a.com", "b.com", "c.com"):
        company(conn, d)
        score(conn, d, "A")
    company(conn, "lost.com", status="discovered")
    real_delete = conn.delete
    state = {"companies": 0}

    def flaky(table, **filters):
        if table == "companies":
            state["companies"] += 1
            if state["companies"] == 3:
                raise db.SupabaseError("connection reset")
        return real_delete(table, **filters)

    conn.delete = flaky
    with pytest.raises(db.SupabaseError):
        db.delete_run(conn, "A")
    assert conn.tables["runs"] and conn.tables["scores"]       # the run and its scores are still there
    conn.delete = real_delete
    db.delete_run(conn, "A")
    assert domains(conn) == [] and conn.tables["runs"] == []


def test_companies_go_before_the_runs_row(conn):
    run(conn, "A")
    company(conn, "a.com")
    score(conn, "a.com", "A")
    order = []
    real_delete = conn.delete
    conn.delete = lambda table, **f: (order.append(table), real_delete(table, **f))[1]
    db.delete_run(conn, "A")
    assert order.index("companies") < order.index("runs") == len(order) - 1
