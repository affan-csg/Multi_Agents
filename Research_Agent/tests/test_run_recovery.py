"""A worker that stops partway loses nothing: its researched companies are still the run's own,
nothing is researched twice, and the run's counters describe the whole run.

Offline. The restart is simulated the way production does it: the first segment writes its
checkpoints and scores some companies, then stops; a second segment resumes the same run id
with the same checkpoints.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from csg import db, discover, pipeline, run_report
from csg.config import load_config
from csg.discovery import exclusion
from csg.models import Company
from jobweb import WORKDAY_BOARD, WORKDAY_LIST, Conn, Web, company, with_open_roles, workday_response
from pg_fake import FakeConn
from test_dedupe import _Env, _seed

pytestmark = pytest.mark.usefixtures("lineage_ok")

RUN = "disc-restart-0001"


def _checkpoints():
    store: dict = {}

    def load(key):
        return store.get(key)

    def save(key, status, payload):
        store[key] = {"status": status, "payload": payload}
        return True
    return store, load, save


def _score(conn, domain, run_id, tier="B"):
    conn.upsert("scores", [{"domain": domain, "run_id": run_id, "score": 60.0, "tier": tier,
                            "scored_at": "2026-12-13T20:44:00"}], on_conflict="domain,run_id")


@pytest.fixture
def env(monkeypatch):
    return _Env(monkeypatch, FakeConn())


FIVE = [(f"{name}.com", f"{name.title()} Works") for name in ("alpha", "bravo", "charlie", "delta", "echo")]


# --- who belongs to the run -----------------------------------------------------------------------

def test_a_run_owns_what_it_scored_and_what_its_job_already_researched():
    conn = FakeConn()
    _score(conn, "scored.com", RUN)
    _score(conn, "elsewhere.com", "disc-other")
    store, load, _ = _checkpoints()
    store["enrich:researched.com"] = {"status": "done", "payload": {}}
    store["enrich:half.com"] = {"status": "started", "payload": {}}
    own, scored = discover._own_run_domains(
        conn, RUN, ["scored.com", "researched.com", "half.com", "elsewhere.com", "new.com"], load)
    assert scored == {"scored.com"}
    assert own == {"scored.com", "researched.com", "half.com"}          # another run's score is not this run's


def test_ownership_needs_no_checkpoints_and_survives_a_checkpoint_that_cannot_be_read():
    conn = FakeConn()
    _score(conn, "scored.com", RUN)
    assert discover._own_run_domains(conn, RUN, ["scored.com", "x.com"], None) == ({"scored.com"}, {"scored.com"})

    def broken(key):
        raise RuntimeError("checkpoint store unavailable")
    assert discover._own_run_domains(conn, RUN, ["scored.com", "x.com"], broken)[0] == {"scored.com"}


# --- the restart ----------------------------------------------------------------------------------

def _restart(env, monkeypatch, *, scored_before_stop=2, checkpoints=True):
    """Segment 1 researches and saves five companies, scores some, and stops. Returns the checkpoints
    (all None for a run with no job, which has none)."""
    store, load, save = _checkpoints() if checkpoints else (None, None, None)
    env.found = list(FIVE)

    async def stops(cfg, companies, conn_, run_id, **kw):
        db.start_run(conn_, run_id, "default", len(companies))
        for c in companies[:scored_before_stop]:
            c.status = "scored"
            db.upsert_company(conn_, c)
            _score(conn_, c.domain, run_id)
        raise RuntimeError("the instance went away")

    monkeypatch.setattr(discover.pipeline, "run", stops)
    with pytest.raises(RuntimeError, match="went away"):
        env.run(RUN, limit=5, checkpoint_load=load, checkpoint_save=save)
    return store, load, save


def test_companies_researched_but_not_yet_scored_when_the_worker_stopped_are_not_duplicates(env, monkeypatch):
    store, load, save = _restart(env, monkeypatch)
    researched_before = list(env.enriched)
    searched_before = len(env.provider_calls)
    assert {c["domain"] for c in env.companies} == {d for d, _ in FIVE}             # all five were saved
    assert len({r["domain"] for r in env.conn.tables["scores"]}) == 2               # ...but only two scored

    handed: list[list[str]] = []

    async def resumes(cfg, companies, conn_, run_id, skip_scored=False, **kw):
        handed.append([c.domain for c in companies])
        done = {r["domain"] for r in conn_.tables["scores"] if r["run_id"] == run_id} if skip_scored else set()
        for c in companies:
            if c.domain not in done:
                _score(conn_, c.domain, run_id)
        return SimpleNamespace(tiers={}, companies=len(companies))

    monkeypatch.setattr(discover.pipeline, "run", resumes)
    stats = env.run(RUN, limit=5, checkpoint_load=load, checkpoint_save=save)

    assert stats.duplicates_existing == 0 and stats.existing_matches == []
    assert not [o for o in stats.company_outcomes if o.get("outcome") == "duplicate"]
    assert env.conn.tables.get("run_company_matches", []) == []                     # nothing recorded as "existing"
    assert stats.eligible_found == 5 and sorted(handed[-1]) == sorted(d for d, _ in FIVE)
    assert {r["domain"] for r in env.conn.tables["scores"] if r["run_id"] == RUN} == {d for d, _ in FIVE}
    # ...and nothing was paid for twice
    assert env.enriched == researched_before                                         # no research call on resume
    assert len(env.provider_calls) == searched_before                                # no new discovery search


def test_the_safety_net_still_catches_a_company_another_job_saved_in_the_meantime(env, monkeypatch):
    store, load, save = _checkpoints()
    env.region_states = {"GA": {"GA"}}
    # Discovery finished earlier and named two companies; the job has researched neither of them.
    store["discovery"] = {"status": "done", "payload": {
        "provider_name": "fake", "discovery_stats": {},
        "candidates": [{"domain": "mine.com", "name": "Mine Works", "source": "fake", "discovered_at": datetime.now().isoformat()},
                       {"domain": "theirs.com", "name": "Theirs Works", "source": "fake", "discovered_at": datetime.now().isoformat()}]}}
    _seed(env, "theirs.com", "Theirs Works", hq_state="GA")                          # another job saved it meanwhile
    stats = env.run("disc-meanwhile", limit=2, checkpoint_load=load, checkpoint_save=save)
    assert [o["domain"] for o in stats.company_outcomes if o.get("outcome") == "duplicate"] == ["theirs.com"]
    assert stats.existing_matches == [{"domain": "theirs.com", "matched_by": "domain"}]
    assert env.enriched == ["mine.com"]


def test_a_company_this_job_researched_is_not_a_duplicate_even_with_no_score_and_a_matching_region(env):
    store, load, save = _checkpoints()
    env.region_states = {"GA": {"GA"}}
    store["discovery"] = {"status": "done", "payload": {
        "provider_name": "fake", "discovery_stats": {},
        "candidates": [{"domain": "mine.com", "name": "Mine Works", "source": "fake", "discovered_at": datetime.now().isoformat()}]}}
    store["enrich:mine.com"] = {"status": "started", "payload": {}}
    _seed(env, "mine.com", "Mine Works", hq_state="GA", status="discovered")         # saved by this job, not yet scored
    stats = env.run("disc-own", limit=1, checkpoint_load=load, checkpoint_save=save)
    assert stats.duplicates_existing == 0 and env.pipeline_domains[-1] == ["mine.com"]


# --- the run's counters ---------------------------------------------------------------------------

def _web():
    return Web(pages={}, posts={WORKDAY_LIST: workday_response(
        ["Software Engineer II", "Director, Translational Science", "Clinical Account Executive"])},
        default=(403, ""))


def _tempus():
    return with_open_roles(company("tempus.com", "Tempus AI"),
                           ["Software Engineer II", "Director, Translational Science", "Clinical Account Executive"],
                           WORKDAY_BOARD)


def _netspi():
    return with_open_roles(company("netspi.com", "NetSPI"),
                           ["Payroll and Benefits Specialist", "Senior DevOps & Platform Engineer"],
                           "https://www.indeed.com/cmp/Netspi/jobs")


def _plain():
    return company("plain.com", "Plain Works")


def _run(monkeypatch, conn, companies, **kwargs):
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kw: _web())
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
    return asyncio.run(pipeline.run(cfg, companies, conn, RUN, **kwargs))


COUNTERS = ("scored", "disqualified", "tiers", "ats_found", "no_ats", "no_ats_unavailable", "providers",
            "detected_by", "reqs_fetched",
            "reqs_verified", "reqs_unverified", "job_discovery_methods", "job_discovery_outcomes",
            "hiring_signal_unknown", "no_reqs", "companies", "failed")


def _shape(stats):
    return {k: getattr(stats, k) for k in COUNTERS}, {
        o["domain"]: (o["outcome"], o.get("reason"), o.get("job_discovery_outcome"), o.get("posting_count"),
                      o.get("hiring_signal")) for o in stats.company_outcomes}


def test_a_restarted_run_reports_exactly_what_an_uninterrupted_run_reports(monkeypatch):
    whole = _run(monkeypatch, Conn(), [_tempus(), _netspi(), _plain()])

    conn = Conn()
    _run(monkeypatch, conn, [_tempus(), _netspi()])                                  # segment 1 ... and the worker stops
    restarted = _run(monkeypatch, conn, [_tempus(), _netspi(), _plain()], skip_scored=True)

    assert _shape(restarted) == _shape(whole)
    assert restarted.scored == 3 and restarted.ats_found == 1 and restarted.reqs_verified == 3
    assert not [o for o in restarted.company_outcomes if o.get("reason") == "already_scored_in_this_run"]
    recovered = {o["domain"] for o in restarted.company_outcomes if o.get("scored_before_restart")}
    assert recovered == {"tempus.com", "netspi.com"}                                 # what the first segment did
    notes = conn.tables["runs"][0]["notes"]
    assert "scored=3" in notes and "outcome=completed" in notes                      # the run row says so too


def test_a_restart_that_cannot_recover_what_detection_said_reports_it_unavailable_and_everything_else_exactly(monkeypatch):
    """Scored by a version that did not save the detection fact: that one counter is unknown, no other is affected."""
    whole = _run(monkeypatch, Conn(), [_tempus(), _netspi(), _plain()])
    conn = Conn()
    _run(monkeypatch, conn, [_tempus(), _netspi()])
    for row in conn.tables["companies"]:
        row["research_outcomes"].get("_ats_detection", {}).pop("board_detected", None)    # an older run's record
    restarted = _run(monkeypatch, conn, [_tempus(), _netspi(), _plain()], skip_scored=True)

    assert restarted.no_ats_unavailable == 2 and restarted.no_ats_reported is None
    assert {k: v for k, v in _shape(restarted)[0].items() if k not in ("no_ats", "no_ats_unavailable")} ==            {k: v for k, v in _shape(whole)[0].items() if k not in ("no_ats", "no_ats_unavailable")}
    assert whole.no_ats_unavailable == 0 and whole.no_ats_reported == whole.no_ats      # an uninterrupted run always knows


@pytest.mark.parametrize("status", pipeline.UNFINISHED_STATUSES)
def test_a_company_whose_score_was_saved_but_not_its_status_is_scored_again(monkeypatch, status):
    whole = _run(monkeypatch, Conn(), [_tempus(), _netspi(), _plain()])
    conn = Conn()
    _run(monkeypatch, conn, [_tempus(), _netspi()])
    next(c for c in conn.tables["companies"] if c["domain"] == "netspi.com").update(     # the worker died in between
        status=status, dq_reason=None)
    restarted = _run(monkeypatch, conn, [_tempus(), _netspi(), _plain()], skip_scored=True)
    assert _shape(restarted) == _shape(whole)
    assert {o["domain"] for o in restarted.company_outcomes if o.get("scored_before_restart")} == {"tempus.com"}
    assert {c["status"] for c in conn.tables["companies"]} <= {"scored", "disqualified"}
    assert sorted(r["domain"] for r in conn.tables["scores"]) == ["netspi.com", "plain.com", "tempus.com"]


def test_a_run_nobody_interrupted_is_reported_exactly_as_before(monkeypatch):
    stats = _run(monkeypatch, Conn(), [_tempus(), _plain()], skip_scored=True)
    assert stats.scored == 2 and not [o for o in stats.company_outcomes if o.get("scored_before_restart")]


def test_recovery_counts_a_disqualified_company_apart_and_leaves_an_unpersisted_one_flagged():
    conn = Conn()
    conn.upsert("scores", [{"domain": "dq.com", "run_id": RUN, "score": 0, "tier": "D", "metrics": {}},
                           {"domain": "ok.com", "run_id": RUN, "score": 72.0, "tier": "A",
                            "metrics": {"research_incomplete": True}}])
    conn.upsert("companies", [
        {"domain": "dq.com", "status": "disqualified", "dq_reason": "no US presence detected (3 reqs)",
         "hiring_signal": "none", "job_discovery_method": "careers_page"},
        {"domain": "ok.com", "status": "scored", "hiring_signal": "unknown", "job_discovery_method": "unknown",
         "research_outcomes": {"_job_discovery": {"outcome": "incomplete_sources_inaccessible", "unverified": 4}}}])
    stats = pipeline.Stats(companies=3)
    stats.company_outcomes = [{"domain": d, "outcome": "skipped", "reason": "already_scored_in_this_run"}
                              for d in ("dq.com", "ok.com", "ghost.com")]
    assert run_report.recover_prior_results(conn, RUN, ["dq.com", "ok.com", "ghost.com"], stats) == 2

    assert stats.scored == 1 and stats.disqualified == 1 and stats.tiers["A"] == 1
    assert stats.dq_reasons == {"no US presence detected": 1}
    assert stats.job_discovery_outcomes == {"incomplete_sources_inaccessible": 1} and stats.hiring_signal_unknown == 1
    by = {o["domain"]: o for o in stats.company_outcomes}
    assert by["dq.com"]["outcome"] == "disqualified" and by["ok.com"]["outcome"] == "scored"
    assert by["ok.com"]["research_incomplete"] is True and by["ok.com"]["unverified_postings"] == 4
    assert by["ghost.com"]["reason"] == "already_scored_in_this_run"                  # nothing saved: left as it was
    assert run_report.recover_prior_results(conn, RUN, [], stats) == 0


# --- a run with no job: recognized by the record it leaves on each saved company -----------------------
#
# A job's checkpoints are one durable record of what a run saved; a command-line run has no job. The
# run therefore names itself on each company it saves (db.RUN_CLAIMS_KEY), in the write that saves it.

def test_a_run_records_its_name_on_each_company_it_saves_and_keeps_earlier_runs():
    once = db.with_run_claim({"_summary": {"status": "complete"}}, "disc-first")
    twice = db.with_run_claim(once, RUN)
    assert db.run_claims(twice) == ["disc-first", RUN]
    assert db.with_run_claim(twice, RUN) == twice                                  # naming it twice changes nothing
    assert db.run_claims(once) == ["disc-first"] and twice["_summary"] == {"status": "complete"}
    record = twice[db.RUN_CLAIMS_KEY]
    assert not {"status", "source_url", "candidate"} & set(record)                  # other readers of the outcomes skip it
    assert db.run_claims(None) == [] and db.run_claims({db.RUN_CLAIMS_KEY: "junk"}) == []


def test_a_run_owns_what_it_recorded_saving_with_no_job_and_no_score():
    conn = FakeConn()
    conn.add("companies",
             {"domain": "saved.com", "research_outcomes": db.with_run_claim({}, RUN)},
             {"domain": "later.com", "research_outcomes": db.with_run_claim(db.with_run_claim({}, "disc-old"), RUN)},
             {"domain": "theirs.com", "research_outcomes": db.with_run_claim({}, "disc-other")},
             {"domain": "bare.com", "research_outcomes": {}},
             {"domain": "legacy.com"})
    own, scored = discover._own_run_domains(
        conn, RUN, ["saved.com", "later.com", "theirs.com", "bare.com", "legacy.com", "absent.com"], None)
    assert own == {"saved.com", "later.com"} and scored == set()                    # another run's name is not this run's


def test_a_company_with_no_record_and_no_checkpoint_is_never_guessed_to_belong_to_the_run():
    conn = FakeConn()
    conn.add("companies", {"domain": "legacy.com", "region": "GA", "status": "discovered",
                           "first_seen": "2026-12-13T20:00:00", "research_outcomes": {}})
    assert discover._own_run_domains(conn, RUN, ["legacy.com"], None) == (set(), set())
    assert db.unscored_run_companies(conn, RUN) == []                               # nothing ties it to the run


def test_the_runs_record_is_read_even_when_the_database_cannot_project_inside_it():
    class NoProjection(FakeConn):
        def select(self, table, select="*", **kw):
            if "->" in select:
                raise db.SupabaseError("PGRST100: cannot parse the select")
            return super().select(table, select=select, **kw)
    conn = NoProjection()
    conn.add("companies", {"domain": "saved.com", "research_outcomes": db.with_run_claim({}, RUN)},
             {"domain": "theirs.com", "research_outcomes": db.with_run_claim({}, "disc-other")})
    assert discover._own_run_domains(conn, RUN, ["saved.com", "theirs.com"], None)[0] == {"saved.com"}
    assert db.run_saved_domains(conn, RUN) == {"saved.com"}


def test_naming_the_run_on_a_stored_company_touches_that_one_key_and_nothing_else():
    conn = FakeConn()
    conn.add("companies", {"domain": "a.com", "status": "scored", "name": "A",
                           "research_outcomes": {"_summary": {"status": "complete"}, "founders": {"status": "accepted_and_mapped"}}})
    assert db.record_run_claim(conn, "a.com", RUN) is True
    row = conn.tables["companies"][0]
    assert row["status"] == "scored" and row["name"] == "A"
    assert row["research_outcomes"]["founders"] == {"status": "accepted_and_mapped"}
    assert db.run_claims(row["research_outcomes"]) == [RUN]
    assert db.record_run_claim(conn, "a.com", RUN) is False                         # already named: no write
    assert db.record_run_claim(conn, "missing.com", RUN) is False


def test_a_writer_holding_an_older_copy_of_a_company_cannot_erase_which_runs_saved_it():
    conn = FakeConn()
    saved = Company(domain="a.com", name="A", status="discovered",
                    research_outcomes=db.with_run_claim({}, "disc-first"))
    db.upsert_company(conn, saved)
    older_copy = Company(domain="a.com", name="A", status="scored",
                         research_outcomes=db.with_run_claim({"_summary": {"status": "complete"}}, RUN))
    db.upsert_company(conn, older_copy)
    stale = Company(domain="a.com", name="A", status="scored", research_outcomes={"_summary": {"status": "complete"}})
    db.upsert_company(conn, stale)                                                   # restored from a checkpoint: no record
    assert db.run_claims(conn.tables["companies"][0]["research_outcomes"]) == ["disc-first", RUN]


def test_a_run_with_no_job_that_stops_after_saving_is_not_treated_as_a_duplicate_on_its_next_pass(env, monkeypatch):
    _restart(env, monkeypatch, checkpoints=False)                                   # no checkpoint_load, no checkpoint_save
    researched_before = list(env.enriched)
    assert {c["domain"] for c in env.companies} == {d for d, _ in FIVE}
    assert len({r["domain"] for r in env.conn.tables["scores"]}) == 2               # five saved, two scored
    assert all(db.run_claims(c["research_outcomes"]) == [RUN] for c in env.companies)   # each names its run

    handed: list[list[str]] = []

    async def resumes(cfg, companies, conn_, run_id, skip_scored=False, **kw):
        handed.append([c.domain for c in companies])
        for c in companies:
            _score(conn_, c.domain, run_id)
        return SimpleNamespace(tiers={}, companies=len(companies))

    monkeypatch.setattr(discover.pipeline, "run", resumes)
    stats = env.run(RUN, limit=5)                                                    # still no job, no checkpoints

    assert stats.duplicates_existing == 0 and env.conn.tables.get("run_company_matches", []) == []
    assert not [o for o in stats.company_outcomes if o.get("outcome") == "duplicate"]
    assert sorted(handed[-1]) == sorted(d for d, _ in FIVE)                         # every saved company is finished
    assert env.enriched == researched_before                                         # none of them researched again
    assert db.unscored_run_companies(env.conn, RUN) == []


def test_without_the_runs_record_the_same_stop_would_have_lost_the_companies(env, monkeypatch):
    """The failure this record prevents: with no job, scores were the only thing that said 'mine'."""
    _restart(env, monkeypatch, checkpoints=False)
    for row in env.conn.tables["companies"]:
        row["research_outcomes"].pop(db.RUN_CLAIMS_KEY, None)                       # as a run saved by older code
    handed: list[list[str]] = []

    async def pipeline_run(cfg, companies, conn_, run_id, **kw):
        handed.append([c.domain for c in companies])
        return SimpleNamespace(tiers={}, companies=len(companies))
    monkeypatch.setattr(discover.pipeline, "run", pipeline_run)
    stats = env.run(RUN, limit=5)
    assert sum(stats.excluded_before_discovery.values()) == 3                       # the three never scored: taken for another run's
    assert len(handed[-1]) == 2 and stats.eligible_found == 2                       # ...and never finished


def test_the_unfinished_companies_are_resumed_from_what_was_saved_with_no_search_and_no_research(env, monkeypatch):
    _restart(env, monkeypatch, checkpoints=False)
    searched, researched = len(env.provider_calls), list(env.enriched)
    todo = db.unscored_run_companies(env.conn, RUN)
    assert len(todo) == 3
    assert set(todo).isdisjoint({r["domain"] for r in env.conn.tables["scores"]})

    handed: list[list[str]] = []

    async def resumes(cfg, companies, conn_, run_id, **kw):
        handed.append(sorted(c.domain for c in companies))
        for c in companies:
            _score(conn_, c.domain, run_id)
        return SimpleNamespace(tiers={}, companies=len(companies))
    monkeypatch.setattr(discover.pipeline, "run", resumes)

    stats = asyncio.run(discover.resume_stalled(env.cfg, RUN, todo, conn=env.conn))

    assert handed == [sorted(todo)] and stats.enrich_skipped == 3                    # all three reused as saved
    assert len(env.provider_calls) == searched and env.enriched == researched        # no discovery, no research
    assert db.unscored_run_companies(env.conn, RUN) == []
    assert {r["domain"] for r in env.conn.tables["scores"] if r["run_id"] == RUN} == {d for d, _ in FIVE}


def test_the_resume_command_lists_then_finishes_a_runs_saved_companies(env, monkeypatch):
    from typer.testing import CliRunner
    from csg import cli
    _restart(env, monkeypatch, checkpoints=False)
    todo = db.unscored_run_companies(env.conn, RUN)
    monkeypatch.setattr(cli.db, "connect", lambda *a, **k: env.conn)
    monkeypatch.setattr(cli, "_cfg", lambda path: env.cfg)
    calls: list = []

    async def resume(cfg, run_id, domains, conn=None, **kw):
        calls.append((run_id, list(domains)))
        return SimpleNamespace(enrich_skipped=len(domains), enriched=0, pipeline=None)
    monkeypatch.setattr(cli.discover_mod, "resume_stalled", resume)

    listed = CliRunner().invoke(cli.app, ["resume-run", RUN, "--dry-run"])
    assert listed.exit_code == 0 and all(d in listed.output for d in todo) and calls == []
    done = CliRunner().invoke(cli.app, ["resume-run", RUN])
    assert done.exit_code == 0 and calls == [(RUN, todo)]
    nothing = CliRunner().invoke(cli.app, ["resume-run", "disc-unknown"])
    assert nothing.exit_code == 0 and "nothing to resume" in nothing.output and len(calls) == 1


def test_a_stored_company_a_run_goes_on_with_is_named_for_the_run_before_anything_is_scored(env, monkeypatch):
    """An existing row is not re-inserted, so it is named explicitly: a stop before scoring still leaves the record."""
    env.region_states = {"GA": {"GA"}}
    _seed(env, "old.com", "Old Works", hq_state=None, region="TX", status="discovered")      # stored by another run, re-eligible here
    env.conn.tables["companies"][0]["research_outcomes"] = db.with_run_claim({}, "disc-earlier")
    env.found = [("old.com", "Old Works")]

    async def stops(*_a, **_k):
        raise RuntimeError("the instance went away")
    monkeypatch.setattr(discover.pipeline, "run", stops)
    with pytest.raises(RuntimeError, match="went away"):
        env.run(RUN, limit=1)
    row = next(c for c in env.companies if c["domain"] == "old.com")
    assert db.run_claims(row["research_outcomes"]) == ["disc-earlier", RUN]                  # both runs, the earlier kept


def test_a_snapshot_of_unchanged_research_is_the_same_whichever_run_saved_it():
    from csg import snapshots
    base = {"_summary": {"status": "complete"}}
    a = Company(domain="a.com", name="A", research_outcomes=db.with_run_claim(base, "disc-one"))
    b = Company(domain="a.com", name="A", research_outcomes=db.with_run_claim(base, "disc-two"))
    as_of = datetime(2026, 12, 14)
    built_a = snapshots.build(a, [], assessment=None, contacts=[], as_of=as_of)
    built_b = snapshots.build(b, [], assessment=None, contacts=[], as_of=as_of)
    assert built_a.snapshot["content_sha256"] == built_b.snapshot["content_sha256"]
    assert db.RUN_CLAIMS_KEY not in built_a.snapshot["company"]["research_outcomes"]
    assert a.research_outcomes[db.RUN_CLAIMS_KEY]                                    # the company itself is not changed


# --- counters that are never estimated ------------------------------------------------------------

def _persisted(conn, domain, *, provider=None, detected="absent", method="unknown", signal="none"):
    """A company an earlier segment scored, as pipeline._process_one saved it."""
    outcomes = {} if detected == "absent" else {"_ats_detection": {"board_detected": detected}}
    conn.upsert("scores", [{"domain": domain, "run_id": RUN, "score": 50.0, "tier": "C", "metrics": {}}])
    conn.upsert("companies", [{"domain": domain, "status": "scored", "ats_provider": provider,
                               "job_discovery_method": method, "hiring_signal": signal,
                               "research_outcomes": outcomes}])


def _recover(conn, domains):
    stats = pipeline.Stats(companies=len(domains))
    stats.company_outcomes = [{"domain": d, "outcome": "skipped", "reason": "already_scored_in_this_run"} for d in domains]
    run_report.recover_prior_results(conn, RUN, domains, stats)
    return stats


def test_no_ats_is_what_detection_said_not_what_the_recorded_provider_suggests():
    conn = Conn()
    # detection found nothing, but job discovery then found a board (a careers page linked one): still "no ATS detected"
    _persisted(conn, "found-later.com", provider="lever", detected=False, method="ats", signal="confirmed")
    # detection found a board that then listed nothing and was not recorded: detected, so not "no ATS"
    _persisted(conn, "empty-board.com", provider=None, detected=True, method="careers_page", signal="none")
    _persisted(conn, "linked.com", provider="greenhouse", detected=False, method="ats", signal="confirmed")
    stats = _recover(conn, ["found-later.com", "empty-board.com", "linked.com"])
    assert stats.no_ats == 2 and stats.no_ats_unavailable == 0 and stats.no_ats_reported == 2
    assert stats.ats_found == 2 and stats.providers == {"lever": 1, "greenhouse": 1}


def test_no_ats_is_reported_unavailable_when_a_skipped_company_never_saved_what_detection_said():
    conn = Conn()
    _persisted(conn, "recorded.com", detected=False)
    _persisted(conn, "older.com", detected="absent")                                 # scored before the fact was recorded
    stats = _recover(conn, ["recorded.com", "older.com"])
    assert stats.no_ats == 1 and stats.no_ats_unavailable == 1
    assert stats.no_ats_reported is None                                             # never a partial count as the whole
    report = discover.DiscoveryStats(region="GA", run_id=RUN)
    report.pipeline = stats
    result = report.as_dict()
    assert result["no_ats"] is None and result["no_ats_unavailable"] == 1


def test_a_run_with_every_detection_result_reports_its_count_as_a_number():
    report = discover.DiscoveryStats(region="GA", run_id=RUN)
    report.pipeline = pipeline.Stats(no_ats=3)
    assert report.as_dict()["no_ats"] == 3 and report.as_dict()["no_ats_unavailable"] == 0
    assert report.as_dict() is not None and discover.DiscoveryStats(region="GA", run_id=RUN).as_dict()["no_ats"] == 0


def test_a_recovered_company_whose_record_cannot_be_projected_is_still_counted_from_the_whole_record():
    class NoProjection(Conn):
        def select(self, table, **kw):
            if "->" in (kw.get("select") or ""):
                raise db.SupabaseError("PGRST100: cannot parse the select")
            return super().select(table, **kw)
    conn = NoProjection()
    _persisted(conn, "a.com", detected=False)
    stats = _recover(conn, ["a.com"])
    assert stats.no_ats == 1 and stats.no_ats_unavailable == 0


def test_a_company_the_detection_record_could_not_be_attached_to_is_unavailable_not_none(monkeypatch):
    """pipeline writes the record with every company; attach() failing must leave 'unknown', never a false 'found'."""
    from csg.ats import diagnostics
    company_ = Company(domain="x.com", name="X")
    monkeypatch.setattr(diagnostics, "summarize", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    diagnostics.attach(company_, diagnostics.Log(), ats_result=None, ledger=None)
    assert "_ats_detection" not in company_.research_outcomes                        # nothing saved ...
    conn = Conn()
    _persisted(conn, "x.com", detected="absent")
    assert _recover(conn, ["x.com"]).no_ats_unavailable == 1                          # ... so nothing is claimed


def test_the_detection_record_says_whether_detection_found_a_board():
    from csg.ats import diagnostics
    log = diagnostics.Log()
    assert diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger=None)["board_detected"] is False
    found = diagnostics.summarize(log, ats_result=("lever", "acme", "token_probe"), recorded_provider="lever", ledger=None)
    assert found["board_detected"] is True
