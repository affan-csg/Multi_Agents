"""A recorded Top-N selection is never replaced because it could not be read.

A read error is not "nothing recorded": when the run's selection checkpoint cannot be
read, nothing is selected, recomputed, qualified, looked up or handed over, and the
stored selection is left exactly as it is. A write that loses a race to an earlier
recorded selection adopts that one. Offline (an in-memory store); the same behaviour
against a real database is in test_advancement_postgres.py. Nothing is called or sent.
"""

from __future__ import annotations

import asyncio

import pytest

import test_tier_advancement as t
from csg import discover, handoff, jobs

TOP5, TEN = t.TOP5, t._ten


def _flaky(monkeypatch, fail_times):
    """jobs.get_run_checkpoint fails `fail_times` times (a transient 503), then works."""
    real = jobs.get_run_checkpoint
    state = {"left": fail_times, "calls": 0}

    def get(conn, run_id, key):
        state["calls"] += 1
        if state["left"] > 0:
            state["left"] -= 1
            raise RuntimeError("PostgREST 503 (transient)")
        return real(conn, run_id, key)

    monkeypatch.setattr(jobs, "get_run_checkpoint", get)
    return state


@pytest.fixture(autouse=True)
def _no_posting_reads(monkeypatch):
    monkeypatch.setattr(t.db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(t.db, "outside_marks", lambda *a, **k: {})           # nobody is outside the run here


# --- the reported failure ------------------------------------------------------------------

@pytest.mark.parametrize("entry_point", ["dashboard", "cli"])
def test_a_five_company_selection_a_transient_read_error_and_n_3_never_makes_a_three_company_selection(
        monkeypatch, entry_point):
    store = t._Store()
    conn = store.install(monkeypatch)
    load1, save1 = store.dashboard_job("run-78")
    seen, stats = t._stage(monkeypatch, conn, 5, checkpoint_load=load1, checkpoint_save=save1)
    assert stats.advanced_domains == TOP5
    original = dict(store.checkpoints)

    hooks = {}
    if entry_point == "dashboard":
        load2, save2 = store.dashboard_job("run-78", key_prefix="resume")      # a new job for the same run
        hooks = {"checkpoint_load": load2, "checkpoint_save": save2}
    _flaky(monkeypatch, 1)
    seen2, stats2 = t._stage(monkeypatch, conn, 3, **hooks)                    # N has changed to 3

    assert stats2.advancement_recorded is False and stats2.advancement_error   # reported
    assert "SelectionReadError" in stats2.advancement_error
    assert stats2.advanced_domains is None                                     # nobody authorized
    assert seen2 == {"qualify": [], "contacts": []}                            # nothing spent on any company
    assert store.checkpoints == original                                       # the stored selection is untouched
    assert len(store.jobs) == (2 if entry_point == "dashboard" else 1)         # and no new record or run row was made
    assert handoff.advancement(conn, "run-78") == frozenset(TOP5)

    # the store is readable again: the same call keeps the original five, whatever N says
    _, stats3 = t._stage(monkeypatch, conn, 3, **hooks)
    assert stats3.advanced_domains == TOP5 and stats3.advancement_recorded is True


def test_a_read_error_means_no_outreach_handoff(monkeypatch):
    import csg.outreach_client as outreach_client_mod

    calls = []
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", lambda base: calls.append(base))
    store = t._Store()
    conn = store.install(monkeypatch)
    _flaky(monkeypatch, 1)
    _, stats = t._stage(monkeypatch, conn, 5)
    assert stats.advancement_recorded is False
    asyncio.run(discover._handoff_to_outreach(t.load_config(), "run-78", stats, None))
    assert calls == [] and stats.outreach is None


def test_a_genuinely_new_run_still_selects_and_records_normally(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    _, stats = t._stage(monkeypatch, conn, 5)
    assert stats.advanced_domains == TOP5 and stats.advancement_recorded is True
    assert handoff.advancement(conn, "run-78") == frozenset(TOP5)


# --- the reader --------------------------------------------------------------------------------

def test_strict_reads_distinguish_missing_from_unreadable(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    assert handoff.recorded_checkpoint(conn, "run-78", strict=True) is None      # genuinely nothing recorded
    assert handoff.recorded_checkpoint(conn, None, strict=True) is None
    _flaky(monkeypatch, 5)
    with pytest.raises(handoff.SelectionReadError, match="run-78"):
        handoff.recorded_checkpoint(conn, "run-78", strict=True)
    with pytest.raises(handoff.SelectionReadError):
        handoff.advancement(conn, "run-78", strict=True)
    assert handoff.recorded_checkpoint(conn, "run-78") is None                   # consumers still fail closed
    assert handoff.advancement(conn, "run-78") is None


def test_the_checkpoint_load_hook_failing_is_also_a_read_error(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)

    def load(key):
        raise RuntimeError("store down")

    seen, stats = t._stage(monkeypatch, conn, 5, checkpoint_load=load, checkpoint_save=lambda *a: True)
    assert stats.advancement_recorded is False and stats.advanced_domains is None
    assert seen == {"qualify": [], "contacts": []}


# --- losing a race ---------------------------------------------------------------------------------

class _Refused(Exception):
    pass


def _selection(domains, n):
    return handoff.Selection("run-78", n, [{"domain": d} for d in domains], [], {}, False)


def test_a_write_that_loses_the_race_adopts_the_recorded_selection(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    monkeypatch.setattr(t.db, "get_scores", lambda c, run_id: TEN())
    jobs.record_run_checkpoint(conn, "run-78", handoff.ADVANCEMENT_KEY,
                               {"run_id": "run-78", "top_n": 5, "domains": TOP5, "beyond_cap": []})

    def refuse(key, status, payload):
        raise _Refused("409 already recorded")

    final, ok = handoff.record_or_adopt(conn, "run-78", 3, _selection(TOP5[:3], 3), refuse)
    assert ok is True and final.reused is True and final.domains == TOP5 and final.top_n == 5


def test_a_failed_write_with_nothing_recorded_raises_and_adopts_nothing(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)

    def refuse(key, status, payload):
        raise _Refused("boom")

    with pytest.raises(_Refused):
        handoff.record_or_adopt(conn, "run-78", 3, _selection(TOP5[:3], 3), refuse)


def test_a_failed_write_whose_read_back_also_fails_raises_the_original_error(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    _flaky(monkeypatch, 9)

    def refuse(key, status, payload):
        raise _Refused("write failed")

    with pytest.raises(_Refused, match="write failed"):
        handoff.record_or_adopt(conn, "run-78", 3, _selection(TOP5[:3], 3), refuse)


def test_a_lost_lease_is_still_reported_not_adopted(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    final, ok = handoff.record_or_adopt(conn, "run-78", 3, _selection(TOP5[:3], 3), lambda *a: False)
    assert ok is False and final.reused is False


def test_a_refused_run_record_leaves_no_empty_job_row_behind(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    deleted = []
    conn.delete = lambda table, **f: deleted.append((table, f))

    def refuse(table, rows, on_conflict):
        raise _Refused("409")

    conn.upsert = refuse
    with pytest.raises(_Refused):
        jobs.record_run_checkpoint(conn, "run-78", handoff.ADVANCEMENT_KEY, {"domains": TOP5})
    assert deleted == [(jobs.TABLE, {"job_id": f"eq.{store.jobs[0]['job_id']}"})]


# --- the API route and the command line -----------------------------------------------------------------

def test_the_advancement_route_answers_503_not_unrecorded_when_the_store_is_unreadable(monkeypatch):
    from csg import api, db as csg_db

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr(csg_db, "connect", lambda *a, **k: Conn())
    _flaky(monkeypatch, 9)
    for run in ("run-78", "all"):
        monkeypatch.setattr(csg_db, "latest_scores_per_domain", lambda c: [{"domain": "a1.com", "run_id": "run-78"}])
        with pytest.raises(Exception) as err:
            api.run_advancement(run)
        assert getattr(err.value, "status_code", None) == 503, run


def test_select_top_with_an_unreadable_store_records_nothing(monkeypatch):
    from typer.testing import CliRunner
    from csg import cli, db as csg_db

    store = t._Store()
    conn = store.install(monkeypatch)
    conn.close = lambda: None
    monkeypatch.setattr(csg_db, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(csg_db, "get_scores", lambda c, run_id: TEN())
    monkeypatch.setattr(csg_db, "get_company", lambda c, d: t._weak_company())
    _flaky(monkeypatch, 9)

    result = CliRunner().invoke(cli.app, ["select-top", "run-78", "5"])
    assert result.exit_code == 1 and "could not read the recorded selection" in result.output
    assert store.jobs == [] and store.checkpoints == {}


def test_select_top_with_an_unwritable_store_fails_cleanly(monkeypatch):
    from typer.testing import CliRunner
    from csg import cli, db as csg_db

    store = t._Store()
    conn = store.install(monkeypatch)
    conn.close = lambda: None
    monkeypatch.setattr(csg_db, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(csg_db, "get_scores", lambda c, run_id: TEN())
    monkeypatch.setattr(csg_db, "get_company", lambda c, d: t._weak_company())

    def refuse(table, rows, on_conflict):
        raise _Refused("403 permission denied")

    conn.upsert = refuse
    conn.delete = lambda table, **f: None
    result = CliRunner().invoke(cli.app, ["select-top", "run-78", "5"])
    assert result.exit_code == 1 and "could not record the selection" in result.output and "Nothing was recorded" in result.output
    assert store.checkpoints == {}


# --- the migration text -------------------------------------------------------------------------------

def test_migration_019_is_write_once_and_matches_schema_sql():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    migration = (root / "migrations" / "019_advancement_write_once.sql").read_text(encoding="utf-8")
    schema = (root / "schema.sql").read_text(encoding="utf-8")
    body = migration[migration.index("CREATE OR REPLACE FUNCTION guard_advancement_checkpoint"):]
    assert body in schema                                           # one definition, in both places
    assert "BEFORE INSERT OR UPDATE ON agent_job_checkpoints" in body
    assert "pg_advisory_xact_lock" in body and "ERRCODE = '23505'" in body
    assert "DELETE" not in body.split("CREATE TRIGGER")[1]           # deleting a job (and its checkpoints) stays possible
    assert "CREATE TABLE" not in migration and "ALTER TABLE" not in migration     # no table or column change


# =============================================================================================
# An adopted or reused selection is exactly the recorded list
# =============================================================================================

def _recorded(domains, top_n=5, status="done"):
    return {"status": status, "payload": {"run_id": "run-78", "top_n": top_n, "domains": list(domains), "beyond_cap": []}}


def _changed_rows():
    """Today's score rows: a2's is gone, b2 is now Tier C, b3 is now disqualified."""
    rows = []
    for r in TEN():
        if r["domain"] == "a2.com":
            continue
        r = dict(r)
        if r["domain"] == "b2.com":
            r["tier"] = "C"
        if r["domain"] == "b3.com":
            r["metrics"] = {"disqualified": True}
        rows.append(r)
    return rows


def test_a_recorded_selection_is_returned_exactly_whatever_the_score_rows_say_now():
    sel = handoff.select_run(None, "run-78", 3, rows=_changed_rows(), recorded=_recorded(TOP5))
    assert sel.reused is True and sel.top_n == 5
    assert sel.domains == TOP5                                    # not shrunk, not reordered, nobody added
    assert [r["domain"] for r in sel.selected] == [d for d in TOP5 if d != "a2.com"]   # rows that still exist
    assert list(sel.missing) == ["a2.com"] and sel.missing["a2.com"][0]["code"] == "score_record_missing"

    assert handoff.select_run(None, "run-78", 3, rows=[], recorded=_recorded(TOP5)).domains == TOP5      # no rows at all
    assert handoff.select_run(None, "run-78", 3, rows=TEN(), recorded=_recorded([])).domains == []      # nobody, kept
    assert handoff.select_run(None, "run-78", 3, rows=TEN(), recorded=_recorded(TOP5, status="started")).reused is True
    order = ["b3.com", "a1.com", "b1.com"]                        # a stored order is kept as it is
    assert handoff.select_run(None, "run-78", 5, rows=TEN(), recorded=_recorded(order)).domains == order


def test_adopting_a_winner_keeps_its_exact_company_list_when_score_rows_are_missing(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    jobs.record_run_checkpoint(conn, "run-78", handoff.ADVANCEMENT_KEY,
                               {"run_id": "run-78", "top_n": 5, "domains": TOP5, "beyond_cap": []})
    monkeypatch.setattr(t.db, "get_scores", lambda c, run_id: _changed_rows())

    def refuse(key, status, payload):
        raise _Refused("409 already recorded")

    final, ok = handoff.record_or_adopt(conn, "run-78", 3, _selection(TOP5[:3], 3), refuse)
    assert ok is True and final.reused is True and final.domains == TOP5 and final.top_n == 5


def test_the_stage_qualifies_and_looks_up_the_exact_recorded_companies_and_reports_the_missing_one(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    load, save = store.dashboard_job("run-78")
    t._stage(monkeypatch, conn, 5, checkpoint_load=load, checkpoint_save=save)
    before = dict(store.checkpoints)

    monkeypatch.setattr(t, "_ten", _changed_rows)                # the stage now sees different score rows
    load2, save2 = store.dashboard_job("run-78", key_prefix="resume")
    seen, stats = t._stage(monkeypatch, conn, 3, checkpoint_load=load2, checkpoint_save=save2)

    assert stats.advancement_recorded is True
    assert stats.advanced_domains == TOP5 and stats.auto_qualify_top_n == 5
    assert seen["qualify"] == [TOP5] and seen["contacts"] == [TOP5]       # nobody dropped, nobody added
    assert stats.held_for_review["a2.com"][0]["code"] == "score_record_missing"    # reported, not silent
    assert store.checkpoints == before                                    # the record itself is untouched


# =============================================================================================
# Read failure vs. a genuinely missing selection, on the company page and the exports
# =============================================================================================

def test_selection_state_tells_recorded_none_and_unreadable_apart(monkeypatch):
    store = t._Store()
    conn = store.install(monkeypatch)
    none = handoff.selection_state(conn, "run-78")
    assert none.status == "none" and none.error is None and not none.includes("a1.com")
    assert handoff.selection_state(conn, None).status == "none"

    jobs.record_run_checkpoint(conn, "run-78", handoff.ADVANCEMENT_KEY,
                               {"run_id": "run-78", "top_n": 5, "domains": TOP5, "beyond_cap": []})
    rec = handoff.selection_state(conn, "run-78")
    assert rec.status == "recorded" and rec.includes("a1.com") and not rec.includes("b4.com")

    _flaky(monkeypatch, 9)
    bad = handoff.selection_state(conn, "run-78")
    assert bad.status == "unreadable" and "run-78" in bad.error and not bad.includes("a1.com")


def _detail_db(monkeypatch, *, contact=True):
    """The stored rows behind Research's company page, for one Tier A company."""
    from csg import api  # noqa: F401  (imported so the patches below land on the module the route uses)
    row = {"domain": "a1.com", "run_id": "run-78", "tier": "A", "score": 91.0, "metrics": {}, "dimensions": {}, "explanation": []}
    d = t.db
    monkeypatch.setattr(d, "connect", lambda *a, **k: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(jobs, "list_run_checkpoints", lambda c, run_id, key: [])     # nobody was added
    monkeypatch.setattr(d, "get_company", lambda c, dom: t.Company(domain="a1.com", name="A1"))
    monkeypatch.setattr(d, "get_scores", lambda c, run_id: [dict(row)])
    monkeypatch.setattr(d, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(d, "get_qualification", lambda *a: None)
    monkeypatch.setattr(d, "get_qualification_attempt", lambda *a: None)
    monkeypatch.setattr(d, "get_contacts", lambda c, dom: [{"email": "pat@a1.com", "first_name": "Pat"}] if contact else [])
    monkeypatch.setattr(d, "latest_score_for_domain", lambda c, dom: dict(row))
    monkeypatch.setattr(d, "latest_research_assessment", lambda *a: None)
    return row


def test_the_company_page_says_a_selection_could_not_be_read_and_never_calls_that_none(monkeypatch):
    from csg import api

    _detail_db(monkeypatch)
    recorded = {"status": "done", "payload": {"domains": ["a1.com"], "top_n": 1}}

    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda c, run_id, key: recorded)
    ok = api.company_detail("run-78", "a1.com")
    assert ok["handoff"]["selection"] == "recorded" and ok["handoff"]["ready"] is True and ok["handoff"]["advanced"] is True
    assert "selection_error" not in ok["handoff"] and ok["contacts"]

    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda c, run_id, key: None)       # genuinely never recorded
    none = api.company_detail("run-78", "a1.com")
    codes = [r["code"] for r in none["handoff"]["reasons"]]
    assert none["handoff"]["selection"] == "none" and none["handoff"]["ready"] is False
    assert "selection_unreadable" not in codes and "selection_error" not in none["handoff"]

    def broken(c, run_id, key):
        raise RuntimeError("PostgREST 503")

    monkeypatch.setattr(jobs, "get_run_checkpoint", broken)                            # a read error
    bad = api.company_detail("run-78", "a1.com")
    assert bad["handoff"]["selection"] == "unreadable" and bad["handoff"]["ready"] is False
    assert bad["handoff"]["reasons"][0]["code"] == "selection_unreadable"             # named first, distinct
    assert "SelectionReadError" not in bad["handoff"]["selection_error"] and "run-78" in bad["handoff"]["selection_error"]
    assert bad["contacts"] == [] and bad["handoff_blocked"]["reason"] == "selection_unreadable"   # nothing released
    assert "pat@a1.com" not in str(bad)


def test_decide_and_release_carry_the_selection_status():
    kw = dict(run_id="run-78", company=t._strong_company(), score_row=t._score("A"),
              qualification=t.QUALIFICATION, contacts=t.CONTACTS)
    bad = handoff.decide(None, **kw, selected=True, selection_status="unreadable")
    assert bad.ready is False and bad.selection == "unreadable" and bad.advanced is False
    assert bad.reasons[0]["code"] == "selection_unreadable" and bad.payload()["selection"] == "unreadable"
    assert handoff.release(None, **kw, selected=True, selection_status="unreadable").contacts == []

    good = handoff.decide(None, **kw, selected=True, selection_status="recorded")
    assert good.ready and good.advanced and good.selection == "recorded"
    none = handoff.decide(None, **kw)
    assert none.selection == "none" and "selection_unreadable" not in [r["code"] for r in none.reasons]
    outside = handoff.decide(None, **kw, selected=False, selection_status="recorded")
    assert outside.selection == "recorded" and outside.advanced is False


def test_exports_stop_on_an_unreadable_selection_and_write_normally_when_none_is_recorded(monkeypatch, tmp_path):
    from csg import export, export_excel

    store = t._Store()
    conn = store.install(monkeypatch)
    monkeypatch.setattr(export, "_rows", lambda c, run_id, tiers=None: [])
    monkeypatch.setattr(t.db, "get_qualifications", lambda c, run_id: {}, raising=False)
    monkeypatch.setattr(t.db, "contacts_by_domain", lambda c, domains: {})
    monkeypatch.setattr(t.db, "companies_by_domain", lambda c, domains: {})
    monkeypatch.setattr(t.db, "get_scores", lambda c, run_id: [
        {"domain": "a1.com", "run_id": "run-78", "tier": "A", "score": 90, "metrics": {}}])

    # genuinely none recorded: the files are written as before
    assert export.to_csv(conn, "run-78", tmp_path / "a.csv").exists()
    assert export.to_jsonl(conn, "run-78", tmp_path / "a.jsonl").exists()
    assert export_excel._rows_for_run(conn, "run-78")

    _flaky(monkeypatch, 99)                                                   # an unreadable selection
    with pytest.raises(handoff.SelectionReadError):
        export.to_csv(conn, "run-78", tmp_path / "b.csv")
    with pytest.raises(handoff.SelectionReadError):
        export.to_jsonl(conn, "run-78", tmp_path / "b.jsonl")
    with pytest.raises(handoff.SelectionReadError):
        export_excel._rows_for_run(conn, "run-78")
    assert not (tmp_path / "b.csv").exists() and not (tmp_path / "b.jsonl").exists()   # no file that looks like "none"


def test_the_pdf_assembly_stops_on_an_unreadable_selection(monkeypatch):
    from csg import export_pdf

    _detail_db(monkeypatch)
    monkeypatch.setattr(t.db, "get_scores", lambda c, run_id: [
        {"domain": "a1.com", "run_id": "run-78", "tier": "A", "score": 90, "metrics": {}}])
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda c, run_id, key: None)
    assert export_pdf._company_detail(object(), "run-78", "a1.com")["held"] is not None   # none: judged by the full rule

    def broken(c, run_id, key):
        raise RuntimeError("503")

    monkeypatch.setattr(jobs, "get_run_checkpoint", broken)
    with pytest.raises(handoff.SelectionReadError):
        export_pdf._company_detail(object(), "run-78", "a1.com")


def test_export_routes_answer_503_for_an_unreadable_selection(monkeypatch):
    from fastapi.testclient import TestClient
    from csg import api, export_excel

    _detail_db(monkeypatch)
    monkeypatch.setattr(t.db, "contacts_by_domain", lambda c, domains: {})
    monkeypatch.setattr(t.db, "companies_by_domain", lambda c, domains: {})
    monkeypatch.setattr(t.db, "get_scores", lambda c, run_id: [
        {"domain": "a1.com", "run_id": "run-78", "tier": "A", "score": 90, "metrics": {}}])
    client = TestClient(api.app)                              # no lifespan: nothing is started

    def broken(c, run_id, key):
        raise RuntimeError("503")

    monkeypatch.setattr(jobs, "get_run_checkpoint", broken)
    got = client.get("/runs/run-78/export/excel")
    assert got.status_code == 503 and "could not read the recorded selection" in got.json()["detail"]


def test_a_failed_automatic_export_is_recorded_on_the_stats_not_raised(monkeypatch):
    def boom(conn, run_id, *a, **k):
        raise handoff.SelectionReadError("could not read the recorded selection of run run-78")

    monkeypatch.setattr(discover.export, "to_csv", boom)
    assert discover._export_files(None, "run-78") == {"error": "could not read the recorded selection of run run-78"}
    monkeypatch.setattr(discover.export, "to_csv", lambda c, r: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda c, r, tiers=None: "x.jsonl")
    assert discover._export_files(None, "run-78") == {"csv": "x.csv", "jsonl": "x.jsonl"}
