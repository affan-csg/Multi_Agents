"""A run that selected Tier A/B only (or a count) can still hand its Tier C companies to Outreach.

``csg.tier_c`` adds a run's Tier C companies to its recorded selection as a separate, append-only record
(``handoff.TIER_C_KEY``). The tests pin: who may be added (and who may not, and why); that the original selection
is never edited; that every reader (selection, company page rule, API route) sees the addition; that Tier D is
never added; that nothing is researched, rescored, qualified or searched; and that the CLI writes only with
``--apply``. Invented data, no network, no provider.
"""

from __future__ import annotations

import copy

import pytest
from typer.testing import CliRunner

import pg_fake

from csg import api, cli, contacts as contacts_mod, db, handoff, jobs, qualify as qualify_mod, snapshots, tier_c
from csg.models import Company

RUN = "run-ga"
CONTACT = [{"email": "pat@x.example", "first_name": "Pat", "last_name": "Lee", "verification": "valid"}]


def _row(domain, tier, score, *, dq=False, lineage=True):
    metrics = {} if lineage else {"lineage": {"status": snapshots.MISSING}}
    return {"domain": domain, "run_id": RUN, "tier": tier, "score": score, "metrics": {**metrics, **(
        {"disqualified": True} if dq else {})}, **({"disqualified": True} if dq else {})}


# Rank order (score, highest first), as db.get_scores returns it.
ROWS = [
    _row("a1.com", "A", 91.0), _row("b1.com", "B", 62.0), _row("b2.com", "B", 55.0),
    _row("c-ok1.com", "C", 49.9), _row("c-ok2.com", "C", 44.3), _row("c-dq.com", "C", 43.0, dq=True),
    _row("c-nolineage.com", "C", 42.0, lineage=False), _row("c-suppressed.com", "C", 41.0),
    _row("c-nocompany.com", "C", 40.0), _row("c-selected.com", "C", 39.0), _row("c-low.com", "C", 36.5),
    _row("d-edge.com", "D", 34.9), _row("d1.com", "D", 12.0),
]
SELECTED = ["a1.com", "b1.com", "b2.com", "c-selected.com"]      # a company already selected stays as it was


class Store:
    """The run's records as Research keeps them: one recorded selection, and append-only records beside it."""

    def __init__(self, selection=None, tiers=None):
        payload = None if selection is None else {"run_id": RUN, "top_n": len(selection), "domains": list(selection),
                                                  "beyond_cap": [], **({"tiers": tiers} if tiers else {})}
        self.selection = None if payload is None else {"status": "done", "payload": payload}
        self.original = None if payload is None else dict(payload)
        self.records: list[tuple[str, dict]] = []

    def install(self, monkeypatch, *, suppressed=("c-suppressed.com",), no_company=("c-nocompany.com",)):
        monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: (
            self.selection if run_id == RUN and key == handoff.ADVANCEMENT_KEY else None))
        monkeypatch.setattr(jobs, "list_run_checkpoints", lambda conn, run_id, key: [
            {"payload": p} for k, p in self.records if run_id == RUN and k == key])
        monkeypatch.setattr(jobs, "record_run_checkpoint", lambda conn, run_id, key, payload, **kw: (
            self.records.append((key, payload)), {"job_id": "job-1"})[1])
        monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [dict(r) for r in ROWS] if run_id == RUN else [])
        monkeypatch.setattr(db, "get_company", lambda conn, d: None if d in no_company else Company(domain=d, name=d))
        monkeypatch.setattr(db, "load_suppression", lambda conn: set(suppressed))
        monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
        return self

    def of(self, key):
        return [p for k, p in self.records if k == key]


@pytest.fixture
def no_provider(monkeypatch):
    """Anything that would research, qualify or search for a contact fails the test that reaches it."""
    def boom(*args, **kwargs):
        raise AssertionError("a provider or a qualification step was reached")
    monkeypatch.setattr(qualify_mod, "qualify_run", boom)
    monkeypatch.setattr(contacts_mod, "discover_run", boom)
    monkeypatch.setattr(contacts_mod, "find_contacts", boom, raising=False)


@pytest.fixture(autouse=True)
def no_processing_after_recording(monkeypatch):
    """`extend-tier-c --apply` goes on to qualify and search (`tier_c_process`, tested in test_tier_c_process.py);
    these tests are about the record, so that step is replaced by one that fails if a test reaches it unplanned."""
    reached: list[tuple] = []
    monkeypatch.setattr(cli, "_process_tier_c", lambda *a, **k: reached.append((a, k)))
    return reached


@pytest.fixture
def store(monkeypatch, no_provider):
    return Store(SELECTED, tiers="AB").install(monkeypatch)


# --- who may be added ---------------------------------------------------------------------------------------------

def test_the_plan_offers_every_eligible_tier_c_company_in_rank_order_and_says_why_the_rest_may_not_be_added(store):
    plan = tier_c.plan(None, RUN)

    assert plan["eligible"] is True
    assert [c["domain"] for c in plan["candidates"]] == ["c-ok1.com", "c-ok2.com", "c-low.com"]
    assert {c["domain"]: c["reason"] for c in plan["skipped"]} == {
        "c-dq.com": "disqualified", "c-nolineage.com": "score_lineage_missing", "c-suppressed.com": "suppressed",
        "c-nocompany.com": "company_missing", "c-selected.com": "already_selected"}
    assert store.records == []                                            # a plan reads only


def test_tier_d_is_never_offered_whatever_its_score(store):
    offered = {c["domain"] for c in tier_c.plan(None, RUN)["candidates"]}
    assert not {"d-edge.com", "d1.com"} & offered                         # 34.9 is above the Outreach cutoff of 34
    assert all(c["tier"] == "C" for c in tier_c.plan(None, RUN)["candidates"])


def test_a_run_with_no_recorded_selection_has_nothing_to_extend(monkeypatch, no_provider):
    Store(None).install(monkeypatch)
    plan = tier_c.plan(None, RUN)
    assert plan["eligible"] is False and "no recorded selection" in plan["reason"]
    with pytest.raises(tier_c.TierCError):
        tier_c.apply(None, RUN)


def test_an_unreadable_selection_records_nothing(monkeypatch, no_provider):
    def unreadable(conn, run_id, key):
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(jobs, "get_run_checkpoint", unreadable)
    with pytest.raises(handoff.SelectionReadError):
        tier_c.plan(None, RUN)


# --- recording it -----------------------------------------------------------------------------------------------------

def test_apply_appends_one_record_and_never_edits_the_recorded_selection(store):
    result = tier_c.apply(None, RUN)

    assert result == {"run_id": RUN, "added": ["c-ok1.com", "c-ok2.com", "c-low.com"]}
    [(key, record)] = store.records
    assert key == handoff.TIER_C_KEY and record["tier"] == "C"
    assert record["domains"] == ["c-ok1.com", "c-ok2.com", "c-low.com"]
    assert store.selection["payload"] == store.original                    # byte for byte what was recorded
    assert handoff.advancement(None, RUN) >= frozenset(SELECTED)          # the selected companies still advance


def test_a_second_apply_adds_nobody_and_writes_nothing(store):
    tier_c.apply(None, RUN)
    again = tier_c.apply(None, RUN)

    assert again == {"run_id": RUN, "added": []}
    assert len(store.records) == 1
    plan = tier_c.plan(None, RUN)
    assert plan["candidates"] == [] and [c["domain"] for c in plan["already_added"]] == [
        "c-ok1.com", "c-ok2.com", "c-low.com"]


def test_apply_can_take_a_subset_and_refuses_anyone_the_plan_does_not_offer(store):
    assert tier_c.apply(None, RUN, ["c-ok2.com"])["added"] == ["c-ok2.com"]
    for refused in ("d-edge.com", "c-dq.com", "c-suppressed.com", "b1.com", "nobody.com"):
        with pytest.raises(tier_c.TierCError) as err:
            tier_c.apply(None, RUN, [refused])
        assert err.value.status == 400
    assert len(store.records) == 1                                          # only the first, valid, request recorded


# --- what the rest of Research sees -------------------------------------------------------------------------------

def test_the_selection_reads_back_with_the_addition_and_the_mode_that_applies_to_each_company(store):
    before = handoff.advancement(None, RUN)
    assert "c-ok1.com" not in before and before.tiers == "AB"

    tier_c.apply(None, RUN, ["c-ok1.com"])
    after = handoff.advancement(None, RUN)
    state = handoff.selection_state(None, RUN)

    assert "c-ok1.com" in after and set(SELECTED) <= set(after) and "c-ok2.com" not in after
    assert after.tiers_for("c-ok1.com") == "ABC" and after.tiers_for("a1.com") == "AB"
    assert handoff.selected_tiers(after, "c-ok1.com") == "ABC" and handoff.selected_tiers(after) == "AB"
    assert state.includes("c-ok1.com") and state.tiers_for("c-ok1.com") == "ABC" and state.tiers_for("b1.com") == "AB"


def _decide(domain, tier, chosen):
    return handoff.decide(None, run_id=RUN, company=Company(domain=domain, name=domain),
                          score_row={"domain": domain, "tier": tier, "score": 40.0, "metrics": {}},
                          qualification=None, contacts=[], selected=domain in chosen,
                          selected_tiers=handoff.selected_tiers(chosen, domain))


def test_an_added_tier_c_company_advances_with_no_qualification_and_no_contact_and_nobody_else_is_lifted(store):
    tier_c.apply(None, RUN, ["c-ok1.com"])
    chosen = handoff.advancement(None, RUN)

    added = _decide("c-ok1.com", "C", chosen)
    assert added.ready and added.advanced and added.selection == "recorded"
    assert "no_contact_email" in {a["code"] for a in added.advisories}      # a note: it waits for a contact
    assert not _decide("c-ok2.com", "C", chosen).ready                      # a Tier C company not added still is not
    assert not _decide("d1.com", "D", chosen).advanced                      # nor is Tier D
    assert _decide("b1.com", "B", chosen).advanced                          # the selected Tier B company is unchanged


def test_an_added_company_is_lifted_only_while_it_is_still_tier_c_and_not_disqualified(store):
    tier_c.apply(None, RUN, ["c-ok1.com"])
    chosen = handoff.advancement(None, RUN)
    assert not _decide("c-ok1.com", "D", chosen).advanced                   # its tier is read from the score, every time
    dq = handoff.decide(None, run_id=RUN, company=Company(domain="c-ok1.com", name="x"), qualification=None,
                        contacts=[], selected=True, selected_tiers="ABC",
                        score_row={"domain": "c-ok1.com", "tier": "C", "metrics": {"disqualified": True}})
    assert not dq.ready


def test_a_count_selection_with_no_tier_mode_can_be_extended_too(monkeypatch, no_provider):
    Store(["a1.com", "b1.com"]).install(monkeypatch)                       # a custom count: no recorded tier mode
    tier_c.apply(None, RUN, ["c-ok1.com"])
    chosen = handoff.advancement(None, RUN)
    assert chosen.tiers is None and _decide("c-ok1.com", "C", chosen).advanced
    assert not _decide("c-ok2.com", "C", chosen).advanced


def test_the_advancement_route_lists_the_addition_and_keeps_its_old_shape_when_there_is_none(monkeypatch, store):
    class Conn:
        def close(self):
            pass
    monkeypatch.setattr(db, "connect", lambda *a, **k: Conn())

    plain = api.run_advancement(RUN)
    assert "tier_c_added" not in plain and plain["domains"] == SELECTED

    tier_c.apply(None, RUN, ["c-ok1.com", "c-low.com"])
    got = api.run_advancement(RUN)
    assert got["domains"] == SELECTED + ["c-ok1.com", "c-low.com"]
    assert got["recorded_domains"] == SELECTED and got["tier_c_added"] == ["c-ok1.com", "c-low.com"]


# --- the command ------------------------------------------------------------------------------------------------------

@pytest.fixture
def cli_store(monkeypatch, store):
    class Conn:
        def close(self):
            pass
    monkeypatch.setattr(db, "connect", lambda *a, **k: Conn())
    return store


def test_the_command_is_a_dry_run_unless_told_to_apply(cli_store):
    result = CliRunner().invoke(cli.app, ["extend-tier-c", RUN])

    assert result.exit_code == 0, result.output
    assert "dry run" in result.output and "nothing was written" in result.output
    assert "c-ok1.com" in result.output and "c-dq.com" in result.output and "d-edge.com" not in result.output
    assert cli_store.records == []


def test_the_command_records_only_with_apply_and_can_name_a_subset(cli_store):
    result = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply", "--domains", "c-ok1.com"])

    assert result.exit_code == 0, result.output
    assert [p["domains"] for p in cli_store.of(handoff.TIER_C_KEY)] == [["c-ok1.com"]]
    refused = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply", "--domains", "d-edge.com"])
    assert refused.exit_code == 1 and len(cli_store.records) == 1


def test_the_command_refuses_a_run_with_no_selection(monkeypatch, no_provider):
    Store(None).install(monkeypatch)

    class Conn:
        def close(self):
            pass
    monkeypatch.setattr(db, "connect", lambda *a, **k: Conn())
    result = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply"])
    assert result.exit_code == 1 and "no recorded selection" in result.output


# --- duplicate protection and safe recovery of --apply -------------------------------------------------------------
#
# These run Research's real ``jobs.record_run_checkpoint`` (a job row, then its checkpoint) over an in-memory job table
# that enforces the one-job-per-idempotency-key rule, can answer a read as it was just before another caller wrote,
# and can fail or lose a write on demand. Nothing is mocked between ``tier_c.apply`` and the tables.

class JobTables(pg_fake.FakeConn):
    def __init__(self):
        super().__init__()
        self.stale_key_reads = 0         # this many reads of a job by key answer "none yet": the other caller was first
        self.fail_checkpoint = 0         # this many writes of the Tier C checkpoint fail (the connection drops)
        self.fail_job_delete = False     # ... and the clean-up of the job row fails too
        self.lose_checkpoint = False     # the write "succeeds" but nothing is kept
        self.edit_selection = False      # the write also changes the recorded selection (must never go unnoticed)
        self.fail_exclusion_read = False  # the exclusions cannot be read

    def select(self, table, **kw):
        if self.fail_exclusion_read and kw.get("checkpoint_key") == f"eq.{tier_c.EXCLUDED_KEY}":
            raise RuntimeError("connection reset by peer")
        if table == "agent_jobs" and "idempotency_key" in kw and self.stale_key_reads:
            self.stale_key_reads -= 1
            return []
        return super().select(table, **kw)

    def insert_if_absent(self, table, rows, on_conflict=""):
        if table == "agent_jobs":        # agent_jobs.idempotency_key is UNIQUE
            taken = {r.get("idempotency_key") for r in self.tables.get(table, []) if r.get("idempotency_key")}
            rows = [r for r in rows if not (r.get("idempotency_key") and r["idempotency_key"] in taken)]
        return super().insert_if_absent(table, rows, on_conflict)

    def upsert(self, table, rows, on_conflict=""):
        if table == "agent_job_checkpoints" and rows and rows[0]["checkpoint_key"] in (handoff.TIER_C_KEY, tier_c.EXCLUDED_KEY):
            if self.fail_checkpoint:
                self.fail_checkpoint -= 1
                raise RuntimeError("connection reset by peer")
            if self.edit_selection:
                next(r for r in self.tables[table] if r["checkpoint_key"] == handoff.ADVANCEMENT_KEY)["payload"]["domains"] = []
            if self.lose_checkpoint:
                return rows
        return super().upsert(table, rows, on_conflict)

    def delete(self, table, **filters):
        if table == "agent_jobs" and self.fail_job_delete:
            raise RuntimeError("connection reset by peer")
        return super().delete(table, **filters)

    # what a person could look at afterwards
    def records(self):
        return [r for r in self.tables.get("agent_jobs", []) if r.get("kind") == jobs.RECORD_KIND]

    def tier_c_checkpoints(self):
        return [r for r in self.tables.get("agent_job_checkpoints", []) if r["checkpoint_key"] == handoff.TIER_C_KEY]

    def exclusion_checkpoints(self):
        return [r for r in self.tables.get("agent_job_checkpoints", []) if r["checkpoint_key"] == tier_c.EXCLUDED_KEY]

    def selection_rows(self):
        return copy.deepcopy([r for r in self.tables.get("agent_job_checkpoints", [])
                              if r["checkpoint_key"] == handoff.ADVANCEMENT_KEY])


@pytest.fixture
def world(monkeypatch, no_provider):
    """The run's recorded selection in real job tables, the stored scores around it."""
    conn = JobTables()
    conn.add("agent_jobs", {"job_id": "job-0", "kind": "discover", "run_id": RUN, "status": "done",
                            "created_at": "2026-12-18T10:00:00+00:00"})
    conn.add("agent_job_checkpoints", {
        "job_id": "job-0", "checkpoint_key": handoff.ADVANCEMENT_KEY, "status": "done", "worker_id": "w",
        "updated_at": "2026-12-18T10:00:01+00:00",
        "payload": {"run_id": RUN, "top_n": len(SELECTED), "domains": list(SELECTED), "beyond_cap": [], "tiers": "AB"}})
    monkeypatch.setattr(db, "get_scores", lambda c, run_id: [dict(r) for r in ROWS] if run_id == RUN else [])
    monkeypatch.setattr(db, "get_company", lambda c, d: None if d == "c-nocompany.com" else Company(domain=d, name=d))
    monkeypatch.setattr(db, "load_suppression", lambda c: {"c-suppressed.com"})
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    return conn


ELIGIBLE = ["c-ok1.com", "c-ok2.com", "c-low.com"]


def test_one_addition_is_one_job_and_one_checkpoint_and_a_repeat_writes_nothing(world):
    selection = world.selection_rows()

    first = tier_c.apply(world, RUN)
    assert first == {"run_id": RUN, "added": ELIGIBLE}
    assert len(world.records()) == 1 and len(world.tier_c_checkpoints()) == 1
    [job] = world.records()
    assert job["idempotency_key"] == tier_c.record_key(RUN, ELIGIBLE) and job["status"] == "done"

    tables = copy.deepcopy(world.tables)
    assert tier_c.apply(world, RUN) == {"run_id": RUN, "added": []}
    assert tier_c.apply(world, RUN) == {"run_id": RUN, "added": []}
    assert world.tables == tables                                         # not one row more, not one row changed
    assert world.selection_rows() == selection                            # the recorded selection, byte for byte


def test_the_same_request_in_any_spelling_or_order_is_the_same_record(world):
    assert tier_c.record_key(RUN, ["a.com", "b.com"]) == tier_c.record_key(RUN, ["b.com", "a.com", "a.com"])
    assert tier_c.record_key(RUN, ["a.com"]) != tier_c.record_key(RUN, ["a.com", "b.com"])
    assert tier_c.record_key(RUN, ["a.com"]) != tier_c.record_key("another-run", ["a.com"])

    got = tier_c.apply(world, RUN, ["C-OK1.com", " c-ok1.com ", "c-ok1.com", "c-low.com"])
    assert got["added"] == ["c-ok1.com", "c-low.com"]                     # each company once
    assert world.tier_c_checkpoints()[0]["payload"]["domains"] == ["c-ok1.com", "c-low.com"]
    again = tier_c.apply(world, RUN, ["c-low.com", "c-ok1.com"])          # the same companies, listed again
    assert again == {"run_id": RUN, "added": [], "already_recorded": ["c-low.com", "c-ok1.com"]}
    assert len(world.records()) == 1 and len(world.tier_c_checkpoints()) == 1


def test_two_identical_requests_at_the_same_moment_make_one_record(monkeypatch, world):
    both_planned = copy.deepcopy(tier_c.plan(world, RUN))                 # each caller planned before the other wrote
    monkeypatch.setattr(tier_c, "plan", lambda conn, run_id: copy.deepcopy(both_planned))
    world.stale_key_reads = 1                                             # and the second one's look for the job is stale

    first = tier_c.apply(world, RUN)
    second = tier_c.apply(world, RUN)

    assert first["added"] == ELIGIBLE and second == {"run_id": RUN, "added": [], "already_recorded": ELIGIBLE}
    assert len(world.records()) == 1 and len(world.tier_c_checkpoints()) == 1
    assert handoff.tier_c_domains(world, RUN, strict=True) == ELIGIBLE


def test_overlapping_requests_that_race_can_never_count_a_company_twice(monkeypatch, world):
    """Two DIFFERENT requests at the same moment are two records (they ask for different things); the companies they
    share are still read once, so nothing advances twice and the selection is unaffected."""
    both_planned = copy.deepcopy(tier_c.plan(world, RUN))
    monkeypatch.setattr(tier_c, "plan", lambda conn, run_id: copy.deepcopy(both_planned))

    tier_c.apply(world, RUN, ["c-ok1.com"])
    tier_c.apply(world, RUN, ["c-ok1.com", "c-ok2.com"])

    assert len(world.tier_c_checkpoints()) == 2
    assert handoff.tier_c_domains(world, RUN, strict=True) == ["c-ok1.com", "c-ok2.com"]
    chosen = handoff.advancement(world, RUN, strict=True)
    assert len(chosen) == len(set(SELECTED) | {"c-ok1.com", "c-ok2.com"})
    assert api_advancement_domains(monkeypatch, world) == SELECTED + ["c-ok1.com", "c-ok2.com"]


def api_advancement_domains(monkeypatch, conn):
    monkeypatch.setattr(db, "connect", lambda *a, **k: conn)
    return api.run_advancement(RUN)["domains"]


def test_a_write_that_fails_halfway_leaves_nothing_changed_and_the_retry_succeeds(world):
    selection, before = world.selection_rows(), copy.deepcopy(world.tables)
    world.fail_checkpoint = 1

    with pytest.raises(tier_c.TierCError) as err:
        tier_c.apply(world, RUN)

    assert err.value.status == 503 and "run the same command again" in str(err.value)
    assert world.tables == before                                          # the half-made job row was cleaned up
    assert world.selection_rows() == selection
    assert [c["domain"] for c in tier_c.plan(world, RUN)["candidates"]] == ELIGIBLE      # still all to do

    assert tier_c.apply(world, RUN)["added"] == ELIGIBLE                   # the retry
    assert len(world.records()) == 1 and len(world.tier_c_checkpoints()) == 1
    assert world.selection_rows() == selection


def test_a_job_row_left_behind_by_a_crash_is_completed_by_the_retry_not_duplicated(world):
    selection = world.selection_rows()
    world.fail_checkpoint, world.fail_job_delete = 1, True                 # the checkpoint failed AND so did the clean-up

    with pytest.raises(tier_c.TierCError):
        tier_c.apply(world, RUN)
    assert len(world.records()) == 1 and world.tier_c_checkpoints() == []   # an empty job row, harmless to every reader
    assert handoff.tier_c_domains(world, RUN, strict=True) == []
    assert not set(ELIGIBLE) & set(handoff.advancement(world, RUN, strict=True))

    world.fail_job_delete = False
    assert tier_c.apply(world, RUN)["added"] == ELIGIBLE
    assert len(world.records()) == 1 and len(world.tier_c_checkpoints()) == 1      # the same job row, now complete
    assert world.tier_c_checkpoints()[0]["job_id"] == world.records()[0]["job_id"]
    assert world.selection_rows() == selection


def test_a_write_that_reports_success_but_was_not_kept_is_not_reported_as_done(world):
    world.lose_checkpoint = True

    with pytest.raises(tier_c.TierCError) as err:
        tier_c.apply(world, RUN)
    assert err.value.status == 503 and "read back" in str(err.value)

    world.lose_checkpoint = False
    assert tier_c.apply(world, RUN)["added"] == ELIGIBLE                    # completes the job the failed call opened
    assert len(world.records()) == 1 and len(world.tier_c_checkpoints()) == 1


def test_a_change_to_the_recorded_selection_while_writing_is_caught_and_reported(world):
    world.edit_selection = True
    with pytest.raises(tier_c.TierCError) as err:
        tier_c.apply(world, RUN)
    assert err.value.status == 409 and "selection changed" in str(err.value)


def test_naming_nobody_never_means_everybody(world):
    for empty in ([], [""], ["  "]):
        with pytest.raises(tier_c.TierCError) as err:
            tier_c.apply(world, RUN, empty)
        assert err.value.status == 400
    assert world.records() == [] and world.tier_c_checkpoints() == []


def test_the_write_helper_without_a_key_still_writes_every_time_and_a_key_belongs_to_one_run(world):
    """The selection and refill records pass no key and behave as ever; a key is refused for another run."""
    one = jobs.record_run_checkpoint(world, RUN, "some_key", {"n": 1})
    two = jobs.record_run_checkpoint(world, RUN, "some_key", {"n": 2})
    assert one["job_id"] != two["job_id"] and len(world.records()) == 2

    jobs.record_run_checkpoint(world, RUN, "k", {"n": 1}, idempotency_key="shared-key")
    with pytest.raises(RuntimeError, match="another run"):
        jobs.record_run_checkpoint(world, "another-run", "k", {"n": 1}, idempotency_key="shared-key")


# --- the command, over the same real tables --------------------------------------------------------------------------

@pytest.fixture
def cli_world(monkeypatch, world):
    monkeypatch.setattr(db, "connect", lambda *a, **k: world)
    return world


def test_the_dry_run_with_domains_shows_exactly_what_apply_would_record(cli_world):
    out = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--domains", "c-ok1.com,c-low.com"])

    assert out.exit_code == 0, out.output
    assert "can add" in out.output and "dry run: 2 would be added" in out.output
    assert "left out" in out.output and "c-ok2.com" in out.output.split("left out")[1]      # the one it would not add
    assert cli_world.records() == [] and cli_world.tier_c_checkpoints() == []


def test_the_command_refuses_an_unknown_or_empty_domains_list_and_writes_nothing(cli_world):
    for bad in (["--domains", "c-ok1.com,d1.com"], ["--domains", "nobody.com"], ["--domains", ""], ["--domains", ", ,"]):
        for extra in ([], ["--apply"]):
            out = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, *bad, *extra])
            assert out.exit_code == 1, (bad, extra, out.output)
    assert cli_world.records() == [] and cli_world.tier_c_checkpoints() == []


def test_running_the_same_apply_command_again_is_harmless(cli_world):
    args = ["extend-tier-c", RUN, "--apply", "--domains", "c-ok1.com,c-ok2.com"]
    first = CliRunner().invoke(cli.app, args)
    assert first.exit_code == 0 and "recorded" in first.output
    tables = copy.deepcopy(cli_world.tables)

    again = CliRunner().invoke(cli.app, args)

    assert again.exit_code == 0, again.output
    assert "already recorded" in again.output and "nothing was written" in again.output
    assert cli_world.tables == tables
    assert len(cli_world.records()) == 1 and len(cli_world.tier_c_checkpoints()) == 1


def test_a_failed_apply_exits_with_an_error_and_says_it_is_safe_to_run_again(cli_world):
    cli_world.fail_checkpoint = 1
    failed = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply"])
    assert failed.exit_code == 1 and "run the same command again" in " ".join(failed.output.split())
    assert cli_world.tier_c_checkpoints() == []

    retry = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply"])
    assert retry.exit_code == 0 and len(cli_world.tier_c_checkpoints()) == 1


# --- a company a person decided against stays out, for good ---------------------------------------------------------------
#
# c-ok2.com plays the part VikingCloud has for the 18 December run: five companies were added with --domains, the sixth
# was left out on purpose, and a later `extend-tier-c --apply` with no --domains must never pick it up.

WHY = "Headquarters in Illinois, outside the Georgia run"


def test_an_excluded_company_is_never_proposed_and_no_command_can_add_it(world):
    assert tier_c.exclude(world, RUN, ["C-OK2.com"], WHY) == {"run_id": RUN, "excluded": ["c-ok2.com"]}

    plan = tier_c.plan(world, RUN)
    assert [c["domain"] for c in plan["candidates"]] == ["c-ok1.com", "c-low.com"]
    assert {c["domain"]: (c["reason"], c.get("note")) for c in plan["skipped"]}["c-ok2.com"] == ("excluded_by_person", WHY)
    with pytest.raises(tier_c.TierCError) as err:                          # even when it is named
        tier_c.apply(world, RUN, ["c-ok2.com"])
    assert err.value.status == 400 and "excluded_by_person" in str(err.value)
    assert tier_c.apply(world, RUN)["added"] == ["c-ok1.com", "c-low.com"]  # a bare apply takes everyone else
    assert "c-ok2.com" not in handoff.tier_c_domains(world, RUN, strict=True)
    assert "c-ok2.com" not in handoff.advancement(world, RUN, strict=True)


def test_the_production_sequence_five_added_one_excluded_then_a_bare_apply_adds_nobody(world):
    first = tier_c.apply(world, RUN, ["c-ok1.com", "c-low.com"])           # the reviewed --domains command
    assert first["added"] == ["c-ok1.com", "c-low.com"]
    tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)

    again = tier_c.apply(world, RUN)                                       # what a careless later command would do

    assert again == {"run_id": RUN, "added": []}
    assert handoff.tier_c_domains(world, RUN, strict=True) == ["c-ok1.com", "c-low.com"]
    assert len(world.tier_c_checkpoints()) == 1 and tier_c.plan(world, RUN)["candidates"] == []


def test_an_exclusion_is_a_record_of_its_own_and_touches_nothing_else(world):
    selection = world.selection_rows()
    tier_c.apply(world, RUN, ["c-ok1.com"])
    additions = copy.deepcopy(world.tier_c_checkpoints())

    tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)

    [record] = world.exclusion_checkpoints()
    assert record["payload"]["domains"] == ["c-ok2.com"] and record["payload"]["reason"] == WHY
    assert len(world.records()) == 2                                        # the addition's job and the exclusion's
    assert world.tier_c_checkpoints() == additions and world.selection_rows() == selection


def test_excluding_twice_or_at_the_same_moment_makes_one_record(monkeypatch, world):
    real_plan = tier_c.plan
    both_planned = copy.deepcopy(real_plan(world, RUN))
    monkeypatch.setattr(tier_c, "plan", lambda conn, run_id: copy.deepcopy(both_planned))
    world.stale_key_reads = 1

    first = tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)
    second = tier_c.exclude(world, RUN, ["c-ok2.com"], "another wording")

    assert first["excluded"] == ["c-ok2.com"] and second == {"run_id": RUN, "excluded": [], "already_excluded": ["c-ok2.com"]}
    assert len(world.exclusion_checkpoints()) == 1 and tier_c.excluded(world, RUN) == {"c-ok2.com": WHY}

    monkeypatch.setattr(tier_c, "plan", real_plan)
    third = tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)                  # later, once it is no longer a candidate
    assert third == {"run_id": RUN, "excluded": [], "already_excluded": ["c-ok2.com"]}
    assert len(world.exclusion_checkpoints()) == 1


def test_only_a_company_that_could_be_added_can_be_excluded(world):
    tier_c.apply(world, RUN, ["c-ok1.com"])
    for refused in ("c-ok1.com", "b1.com", "a1.com", "d1.com", "c-dq.com", "c-suppressed.com", "nobody.com"):
        with pytest.raises(tier_c.TierCError) as err:
            tier_c.exclude(world, RUN, [refused], WHY)
        assert err.value.status == 400 and refused in str(err.value), refused
    assert "already_added" in str(pytest.raises(tier_c.TierCError, tier_c.exclude, world, RUN, ["c-ok1.com"], WHY).value)
    for bad in (([], WHY), ([" "], WHY), (["c-ok2.com"], ""), (["c-ok2.com"], "   ")):
        with pytest.raises(tier_c.TierCError) as err:
            tier_c.exclude(world, RUN, *bad)
        assert err.value.status == 400
    assert world.exclusion_checkpoints() == []                               # nothing was written by any refusal


def test_when_the_exclusions_cannot_be_read_nothing_is_proposed_or_recorded(world):
    tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)
    world.fail_exclusion_read = True

    with pytest.raises(handoff.SelectionReadError):
        tier_c.plan(world, RUN)
    with pytest.raises(handoff.SelectionReadError):
        tier_c.apply(world, RUN)
    assert world.tier_c_checkpoints() == []                                  # it never guesses "no exclusions"


def test_a_failed_exclusion_write_is_safe_to_run_again(world):
    selection = world.selection_rows()
    world.fail_checkpoint = 1

    with pytest.raises(tier_c.TierCError) as err:
        tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)
    assert err.value.status == 503 and "run the same command again" in str(err.value)
    assert world.exclusion_checkpoints() == [] and tier_c.excluded(world, RUN) == {}

    assert tier_c.exclude(world, RUN, ["c-ok2.com"], WHY)["excluded"] == ["c-ok2.com"]
    assert len(world.exclusion_checkpoints()) == 1 and world.selection_rows() == selection


def test_the_commands_exclude_for_good_and_a_bare_apply_cannot_bring_it_back(cli_world):
    run = CliRunner().invoke
    dry = run(cli.app, ["exclude-tier-c", RUN, "--domains", "c-ok2.com", "--reason", WHY])
    assert dry.exit_code == 0 and "would exclude" in dry.output and "nothing was written" in dry.output
    assert cli_world.exclusion_checkpoints() == []
    assert run(cli.app, ["exclude-tier-c", RUN, "--domains", "c-ok2.com"]).exit_code != 0         # a reason is required

    done = run(cli.app, ["exclude-tier-c", RUN, "--domains", "c-ok2.com", "--reason", WHY, "--apply"])
    assert done.exit_code == 0 and "excluded" in done.output and len(cli_world.exclusion_checkpoints()) == 1
    repeat = run(cli.app, ["exclude-tier-c", RUN, "--domains", "c-ok2.com", "--reason", WHY, "--apply"])
    assert repeat.exit_code == 0 and "already excluded" in repeat.output and len(cli_world.exclusion_checkpoints()) == 1

    shown = run(cli.app, ["extend-tier-c", RUN])                                                   # the dry run says so
    assert "excluded_by_person" in shown.output and "Illinois" in " ".join(shown.output.split())
    assert "dry run: 2 would be added" in shown.output
    assert run(cli.app, ["extend-tier-c", RUN, "--apply", "--domains", "c-ok2.com"]).exit_code == 1
    assert cli_world.tier_c_checkpoints() == []
    bare = run(cli.app, ["extend-tier-c", RUN, "--apply"])
    assert bare.exit_code == 0 and cli_world.tier_c_checkpoints()[0]["payload"]["domains"] == ["c-ok1.com", "c-low.com"]
