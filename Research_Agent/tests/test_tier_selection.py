"""Top N by tier: "All Tier A", "All Tier A + B", or a custom count, one at a time.

A run advances either its first N Tier A/B companies (the existing behaviour, unchanged) or every company of
a tier. The tiers are the ones scoring already assigned to this run's own score rows: nothing here scores,
qualifies or changes a criterion. The selection is still made in one place (`handoff.select_top_n`),
recorded once and reused (`handoff.select_run`), and still excludes a disqualified score, a score with no
recorded snapshot, and Tier C and D. Invented data, no network, no provider call.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest
from pydantic import ValidationError

from csg import db, discover, handoff, snapshots
from csg.api import DiscoverRequest
from csg.config import load_config
from csg.discovery import DiscoveryError
from csg.models import Company


def _rows(*specs):
    return [{"domain": d, "tier": t, "score": s, "metrics": ({"disqualified": True} if dq else
                                                           {"lineage": {"status": snapshots.MISSING}} if nolineage else {}),
             **({"disqualified": True} if dq else {})}
            for d, t, s, dq, nolineage in specs]


def _ten():
    """Ten scored companies in rank order: three Tier A (one disqualified), five Tier B, a C and a D."""
    return _rows(
        ("a1.com", "A", 91, False, False), ("a2.com", "A", 84, False, False), ("dq.com", "A", 80, True, False),
        ("b1.com", "B", 72, False, False), ("b2.com", "B", 70, False, False), ("b3.com", "B", 66, False, False),
        ("b4.com", "B", 61, False, False), ("b5.com", "B", 55, False, False),
        ("c1.com", "C", 40, False, False), ("d1.com", "D", 12, False, False))


def _domains(rows):
    return [r["domain"] for r in rows]


@pytest.fixture(autouse=True)
def no_postings(monkeypatch):
    """The readiness notes read a company's stored postings; there are none here."""
    monkeypatch.setattr(db, "get_validated_postings", lambda *args, **kwargs: [])
    monkeypatch.setattr(db, "outside_marks", lambda *args, **kwargs: {})        # nobody is outside the run here


# --- the selection ---------------------------------------------------------------------------------

def test_all_tier_a_selects_every_tier_a_company_in_rank_order():
    selected, beyond = handoff.select_top_n(_ten(), 0, tiers="A")
    assert _domains(selected) == ["a1.com", "a2.com"]                       # the disqualified Tier A never counts
    assert _domains(beyond) == ["b1.com", "b2.com", "b3.com", "b4.com", "b5.com"]   # Tier B stays in the results


def test_all_tier_a_and_b_selects_every_candidate_with_nothing_left_over():
    selected, beyond = handoff.select_top_n(_ten(), 0, tiers="AB")
    assert _domains(selected) == ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com", "b4.com", "b5.com"]
    assert beyond == []


@pytest.mark.parametrize("tiers", ["A", "AB"])
def test_a_tier_selection_ignores_the_count_and_never_takes_tier_c_d_disqualified_or_unrecorded_scores(tiers):
    rows = _ten() + _rows(("nl.com", "A", 70, False, True))                 # Tier A, but its snapshot was never recorded
    for ignored in (0, 1, 500):
        selected, _ = handoff.select_top_n(rows, ignored, tiers=tiers)
        picked = _domains(selected)
        assert {"c1.com", "d1.com", "dq.com", "nl.com"}.isdisjoint(picked)
        assert picked[:2] == ["a1.com", "a2.com"]


def test_a_tier_selection_with_no_company_of_that_tier_selects_nobody():
    rows = _rows(("b1.com", "B", 72, False, False), ("c1.com", "C", 40, False, False))
    assert handoff.select_top_n(rows, 0, tiers="A") == ([], [rows[0]])
    assert handoff.select_top_n([], 0, tiers="AB") == ([], [])


def test_a_company_with_no_stored_record_is_not_selectable_by_tier_either():
    selected, _ = handoff.select_top_n(_ten(), 0, tiers="A", usable=lambda r: r["domain"] != "a1.com")
    assert _domains(selected) == ["a2.com"]


@pytest.mark.parametrize("bad", ["B", "a", "abc", "C", "BC", "AC", "", "all"])
def test_only_a_ab_and_abc_are_tier_modes(bad):
    with pytest.raises(ValueError):
        handoff.select_top_n(_ten(), 5, tiers=bad)


def test_the_custom_count_is_exactly_what_it_was():
    """No tier given: the first N Tier A/B in rank order, the rest beyond the cap, whatever the tier mix."""
    rows = _ten()
    selected, beyond = handoff.select_top_n(rows, 5)
    assert _domains(selected) == ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com"]
    assert _domains(beyond) == ["b4.com", "b5.com"]
    assert handoff.select_top_n(rows, 0) == ([], [r for r in rows if handoff.advances(r)])
    everyone, nobody = handoff.select_top_n(rows, 50)
    assert len(everyone) == 7 and nobody == []
    assert handoff.select_top_n(rows, 5, tiers=None) == handoff.select_top_n(rows, 5)


@pytest.mark.parametrize("tiers,expected", [("A", 30), ("AB", 70)])
def test_a_tier_selection_has_no_cap_however_many_companies_there_are(tiers, expected):
    """Thirty Tier A and forty Tier B companies: more than the configured default of 25 and any count a form
    would hold. A tier selection takes all of them; only a custom count caps."""
    rows = _rows(*[(f"a{i}.com", "A", 99 - i * 0.1, False, False) for i in range(30)],
                 *[(f"b{i}.com", "B", 60 - i * 0.1, False, False) for i in range(40)])
    selected, beyond = handoff.select_top_n(rows, 25, tiers=tiers)
    assert len(selected) == expected
    assert len(beyond) == 70 - expected
    assert len(handoff.select_top_n(rows, 25)[0]) == 25                        # the custom count still caps


def test_a_count_of_three_crosses_into_tier_b_while_all_tier_a_does_not():
    assert _domains(handoff.select_top_n(_ten(), 3)[0]) == ["a1.com", "a2.com", "b1.com"]
    assert _domains(handoff.select_top_n(_ten(), 0, tiers="A")[0]) == ["a1.com", "a2.com"]


# --- what is recorded -----------------------------------------------------------------------------------

def _weak_company() -> Company:
    return Company(domain="acme.example", name="Acme")


class _Checkpoints:
    def __init__(self, preset=None):
        self.saved: dict = {}
        self.preset = preset or {}

    def load(self, key):
        return self.preset.get(key)

    def save(self, key, status, payload):
        self.saved[key] = {"status": status, "payload": payload}
        return True


def _stage(monkeypatch, rows, top_n, tiers=None, preset=None):
    from csg import jobs
    seen = {"qualify": None, "contacts": None}

    async def fake_qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None, tiers=None):
        seen["qualify"] = list(domains)
        seen["qualify_tiers"] = tiers
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(conn, domains, **kwargs):
        seen["contacts"] = list(domains)
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: None)
    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)
    monkeypatch.setattr(discover.db, "get_company", lambda conn, d: _weak_company())
    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")
    cps = _Checkpoints(preset)
    stats = discover.DiscoveryStats(region="US", run_id="run-1")
    kwargs = {"tiers": tiers} if tiers else {}
    asyncio.run(discover._auto_qualify_and_contact(
        None, "run-1", top_n, stats, None, checkpoint_load=cps.load, checkpoint_save=cps.save, **kwargs))
    return stats, cps, seen


def test_all_tier_a_qualifies_looks_up_and_records_exactly_the_tier_a_companies(monkeypatch):
    stats, cps, seen = _stage(monkeypatch, _ten(), 0, tiers="A")
    assert seen["qualify"] == seen["contacts"] == ["a1.com", "a2.com"]
    payload = cps.saved[handoff.ADVANCEMENT_KEY]["payload"]
    assert payload["domains"] == ["a1.com", "a2.com"] and payload["tiers"] == "A" and payload["top_n"] == 2
    assert payload["beyond_cap"] == ["b1.com", "b2.com", "b3.com", "b4.com", "b5.com"]
    assert stats.advanced_domains == ["a1.com", "a2.com"] and stats.auto_qualify_top_n == 2
    assert stats.not_advanced_beyond_cap == payload["beyond_cap"]


def test_all_tier_a_and_b_records_every_candidate(monkeypatch):
    stats, cps, seen = _stage(monkeypatch, _ten(), 0, tiers="AB")
    assert seen["qualify"] == ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com", "b4.com", "b5.com"]
    payload = cps.saved[handoff.ADVANCEMENT_KEY]["payload"]
    assert payload["tiers"] == "AB" and payload["top_n"] == 7 and payload["beyond_cap"] == []
    assert stats.auto_qualify_top_n == 7 and stats.not_advanced_beyond_cap == []


def test_a_custom_count_records_what_it_always_did_and_no_tier(monkeypatch):
    stats, cps, seen = _stage(monkeypatch, _ten(), 5)
    payload = cps.saved[handoff.ADVANCEMENT_KEY]["payload"]
    assert seen["qualify"] == ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com"]
    assert payload == {"run_id": "run-1", "top_n": 5, "domains": seen["qualify"], "beyond_cap": ["b4.com", "b5.com"]}
    assert "tiers" not in payload
    assert stats.auto_qualify_top_n == 5


def test_a_tier_selection_with_no_tier_a_company_spends_nothing(monkeypatch):
    rows = _rows(("b1.com", "B", 72, False, False), ("c1.com", "C", 40, False, False))
    stats, cps, seen = _stage(monkeypatch, rows, 0, tiers="A")
    assert seen == {"qualify": None, "contacts": None}
    assert cps.saved[handoff.ADVANCEMENT_KEY]["payload"]["domains"] == []
    assert stats.auto_qualify_top_n == 0 and stats.not_advanced_beyond_cap == ["b1.com"]


@pytest.mark.parametrize("tiers,top_n", [("A", 0), ("AB", 0), (None, 3)])
def test_a_resumed_run_keeps_the_selection_it_recorded_whatever_it_is_asked_now(monkeypatch, tiers, top_n):
    preset = {handoff.ADVANCEMENT_KEY: {"status": "done", "payload": {
        "domains": ["a1.com", "b1.com"], "top_n": 2, "tiers": "A"}}}
    stats, cps, seen = _stage(monkeypatch, _ten(), top_n, tiers=tiers, preset=preset)
    assert seen["qualify"] == ["a1.com", "b1.com"]
    assert stats.advanced_domains == ["a1.com", "b1.com"]
    assert handoff.ADVANCEMENT_KEY not in cps.saved                      # a recorded selection is never rewritten


def test_a_recorded_tier_selection_reads_back_with_its_tier(monkeypatch):
    monkeypatch.setattr(handoff.db, "get_company", lambda conn, d: _weak_company())
    fresh = handoff.select_run(None, "run-1", 0, rows=_ten(), tiers="A")
    assert fresh.tiers == "A" and fresh.top_n == 2 and not fresh.reused
    again = handoff.select_run(None, "run-1", 0, rows=_ten(), recorded={"payload": fresh.payload()})
    assert again.reused and again.tiers == "A" and again.domains == ["a1.com", "a2.com"]
    counted = handoff.select_run(None, "run-1", 4, rows=_ten())
    assert counted.tiers is None and counted.top_n == 4 and "tiers" not in counted.payload()


# --- one way to choose -------------------------------------------------------------------------------

def test_a_request_asks_for_a_count_or_a_tier_never_both():
    assert DiscoverRequest(auto_qualify_top=25).auto_qualify_tiers is None
    assert DiscoverRequest(auto_qualify_tiers="A").auto_qualify_top is None
    assert DiscoverRequest(auto_qualify_tiers="AB").auto_qualify_tiers == "AB"
    assert DiscoverRequest().auto_qualify_top is None and DiscoverRequest().auto_qualify_tiers is None
    assert DiscoverRequest(auto_qualify_top=0).auto_qualify_top == 0          # an explicit zero still means "skip"
    with pytest.raises(ValidationError):
        DiscoverRequest(auto_qualify_top=10, auto_qualify_tiers="A")
    later = DiscoverRequest(auto_qualify_top=0, auto_qualify_tiers="AB")      # zero beside a tier: choose later
    assert later.auto_qualify_top == 0 and later.auto_qualify_tiers == "AB"
    for bad in ("B", "a", "C", "abc", "BC", "ALL"):
        with pytest.raises(ValidationError):
            DiscoverRequest(auto_qualify_tiers=bad)


def test_a_stored_request_without_a_tier_still_loads():
    """A job saved before this option existed has no such key."""
    request = DiscoverRequest.model_validate({"region": "GA", "limit": 50, "auto_qualify_top": 25})
    assert request.auto_qualify_tiers is None and request.auto_qualify_top == 25
    assert DiscoverRequest.model_validate(DiscoverRequest(auto_qualify_tiers="A").model_dump()).auto_qualify_tiers == "A"


@pytest.mark.parametrize("top,tiers", [(5, "A"), (1, "AB")])
def test_the_pipeline_refuses_both_before_anything_is_spent(top, tiers):
    with pytest.raises(DiscoveryError):
        asyncio.run(discover.run_discovery(load_config(), auto_qualify_top=top, auto_qualify_tiers=tiers))


def test_the_pipeline_refuses_an_unknown_tier_before_anything_is_spent():
    with pytest.raises(DiscoveryError):
        asyncio.run(discover.run_discovery(load_config(), auto_qualify_tiers="B"))


def test_the_pipeline_and_the_stage_accept_the_tier_option():
    assert "auto_qualify_tiers" in inspect.signature(discover.run_discovery).parameters
    assert "tiers" in inspect.signature(discover._auto_qualify_and_contact).parameters
    assert discover.DiscoveryStats(region="US", run_id="r").as_dict()["auto_qualify_tiers"] is None


# --- the run itself: which option reaches the selection stage (run_discovery, network edges faked) ------------

from pg_fake import FakeConn  # noqa: E402
from test_dedupe import _Env  # noqa: E402


@pytest.fixture
def env(monkeypatch):
    environment = _Env(monkeypatch, FakeConn())
    environment.found = [("acme.example", "Acme")]
    environment.stage_calls = []

    async def stage(conn, run_id, top_n, stats, on_progress, tiers=None, **kwargs):
        environment.stage_calls.append({"top_n": top_n, "tiers": tiers})

    monkeypatch.setattr(discover, "_auto_qualify_and_contact", stage)
    return environment


def test_a_custom_count_reaches_the_stage_as_that_count_and_no_tier(env):
    env.run("run-n", auto_qualify_top=7)
    assert env.stage_calls == [{"top_n": 7, "tiers": None}]


def test_nothing_chosen_still_uses_the_configured_default_count(env):
    env.run("run-default")
    assert env.stage_calls == [{"top_n": 5, "tiers": None}]               # the test config's auto_qualify_top_n


def test_a_custom_count_of_zero_skips_qualification_entirely(env):
    stats = env.run("run-zero", auto_qualify_top=0)
    assert env.stage_calls == []                                           # nothing selected, recorded or spent
    assert stats.auto_qualify_tiers is None and stats.auto_qualify_top_n == 0


def test_without_the_automatic_pipeline_and_no_choice_nothing_runs(env):
    env.run("run-cli", auto_pipeline=False)
    assert env.stage_calls == []


@pytest.mark.parametrize("tiers", ["A", "AB", "ABC"])
def test_a_tier_choice_reaches_the_stage_as_a_tier(env, tiers):
    stats = env.run(f"run-{tiers}", auto_qualify_tiers=tiers)
    assert [c["tiers"] for c in env.stage_calls] == [tiers]                # the count that rides along is never used
    assert stats.auto_qualify_tiers == tiers


@pytest.mark.parametrize("tiers", ["A", "AB", "ABC"])
def test_a_tier_choice_runs_even_when_the_pipeline_default_is_off(env, tiers):
    env.run(f"run-cli-{tiers}", auto_pipeline=False, auto_qualify_tiers=tiers)
    assert [c["tiers"] for c in env.stage_calls] == [tiers]


@pytest.mark.parametrize("tiers", ["A", "AB"])
def test_a_tier_choice_never_falls_back_to_the_configured_count(env, tiers):
    """The stage gets the tier, and the tier selection ignores whatever count came with it."""
    env.run(f"run-{tiers}-nocount", auto_qualify_tiers=tiers)
    [call] = env.stage_calls
    rows = _ten()
    selected, _ = handoff.select_top_n(rows, call["top_n"], tiers=call["tiers"])
    assert len(selected) == (2 if tiers == "A" else 7)                     # not cut to the default 5


# --- "All Tier A + B + C" ---------------------------------------------------------------------------------
# Tier C is selectable through this one mode only; a count, "A" and "AB" never take it.

def _abc_rows():
    return _ten() + _rows(("c2.com", "C", 35, False, False), ("c3.com", "C", 30, True, False),
                          ("c4.com", "C", 28, False, True))   # a disqualified C and a C with no recorded snapshot


def test_all_tier_a_b_c_selects_every_candidate_including_tier_c_in_rank_order():
    selected, beyond = handoff.select_top_n(_abc_rows(), 0, tiers="ABC")
    assert _domains(selected) == ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com", "b4.com", "b5.com",
                                  "c1.com", "c2.com"]
    assert beyond == []                                                      # nothing is capped or left over


def test_all_tier_a_b_c_still_never_takes_tier_d_disqualified_or_unrecorded_scores():
    picked = _domains(handoff.select_top_n(_abc_rows(), 0, tiers="ABC")[0])
    assert {"d1.com", "dq.com", "c3.com", "c4.com"}.isdisjoint(picked)


@pytest.mark.parametrize("ignored", [0, 1, 25, 500])
def test_all_tier_a_b_c_ignores_the_count(ignored):
    assert _domains(handoff.select_top_n(_abc_rows(), ignored, tiers="ABC")[0]) == \
        _domains(handoff.select_top_n(_abc_rows(), 0, tiers="ABC")[0])


def test_all_tier_a_b_c_has_no_cap_however_many_companies_there_are():
    rows = _rows(*[(f"a{i}.com", "A", 99 - i * 0.1, False, False) for i in range(30)],
                 *[(f"b{i}.com", "B", 60 - i * 0.1, False, False) for i in range(40)],
                 *[(f"c{i}.com", "C", 40 - i * 0.1, False, False) for i in range(20)])
    selected, beyond = handoff.select_top_n(rows, 25, tiers="ABC")
    assert len(selected) == 90 and beyond == []
    assert len(handoff.select_top_n(rows, 25, tiers="AB")[0]) == 70          # the other modes are unchanged
    assert len(handoff.select_top_n(rows, 25)[0]) == 25


def test_the_other_modes_never_take_tier_c_and_keep_it_out_of_the_beyond_list():
    rows = _abc_rows()
    for tiers in ("A", "AB", None):
        selected, beyond = handoff.select_top_n(rows, 50, tiers=tiers)
        assert not [r for r in selected + beyond if r["tier"] == "C"]
    assert [r["domain"] for r in handoff.select_top_n(rows, 50)[0]] == _domains(handoff.select_top_n(_ten(), 50)[0])


def test_a_company_with_no_stored_record_is_not_selectable_by_tier_abc_either():
    selected, _ = handoff.select_top_n(_abc_rows(), 0, tiers="ABC", usable=lambda r: r["domain"] != "c1.com")
    assert "c1.com" not in _domains(selected) and "c2.com" in _domains(selected)


def test_advances_keeps_its_tiers_unless_asked_for_more():
    c = {"domain": "c1.com", "tier": "C", "metrics": {}}
    assert not handoff.advances(c)                                           # the default is unchanged
    assert handoff.advances(c, handoff.SELECTABLE_TIERS)
    assert not handoff.advances({"domain": "d1.com", "tier": "D", "metrics": {}}, handoff.SELECTABLE_TIERS)
    assert not handoff.advances({**c, "disqualified": True}, handoff.SELECTABLE_TIERS)
    assert handoff.ADVANCING_TIERS == ("A", "B")


def _decide_for(tier, selected, mode=None):
    return handoff.decide(None, run_id="run-1", company=_weak_company(),
                          score_row={"domain": "acme.example", "tier": tier, "score": 40, "metrics": {}},
                          qualification=None, contacts=[], selected=selected, selected_tiers=mode)


def test_a_selected_tier_c_company_advances_only_in_a_selection_recorded_as_abc():
    chosen = _decide_for("C", selected=True, mode="ABC")
    assert chosen.ready and chosen.advanced and chosen.selection == "recorded"
    for mode in (None, "A", "AB"):                                            # any other recording never lifts Tier C
        lifted = _decide_for("C", selected=True, mode=mode)
        assert not lifted.ready and not lifted.advanced
        assert "not_qualified_in_run" in {r["code"] for r in lifted.reasons}


def test_an_abc_selection_never_lifts_tier_d_a_disqualified_score_or_an_unselected_company():
    assert not _decide_for("D", selected=True, mode="ABC").advanced
    assert not _decide_for("C", selected=False, mode="ABC").advanced          # only a named company advances
    assert _decide_for("A", selected=True, mode="ABC").advanced and _decide_for("B", selected=True).advanced
    disqualified = handoff.decide(None, run_id="run-1", company=_weak_company(), qualification=None, contacts=[],
                                  score_row={"domain": "acme.example", "tier": "C", "metrics": {}, "disqualified": True},
                                  selected=True, selected_tiers="ABC")
    assert not disqualified.ready


@pytest.mark.parametrize("payload,expected_tiers,tier_c_ready", [
    ({"domains": ["c1.com"], "top_n": 1, "tiers": "ABC"}, "ABC", True),
    ({"domains": ["c1.com"], "top_n": 1, "tiers": "AB"}, "AB", False),
    ({"domains": ["c1.com"], "top_n": 1}, None, False),
])
def test_the_recorded_mode_is_what_the_readers_pass_on(monkeypatch, payload, expected_tiers, tier_c_ready):
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: {"status": "done", "payload": payload})
    monkeypatch.setattr(jobs, "list_run_checkpoints", lambda conn, run_id, key: [])
    chosen = handoff.advancement(None, "run-1")
    assert chosen == frozenset({"c1.com"}) and handoff.selected_tiers(chosen) == expected_tiers
    state = handoff.selection_state(None, "run-1")
    assert state.status == "recorded" and state.includes("c1.com") and state.tiers == expected_tiers
    for selected, mode in ((True, handoff.selected_tiers(chosen)), (state.includes("c1.com"), state.tiers)):
        assert _decide_for("C", selected=selected, mode=mode).ready is tier_c_ready
    released = handoff.release(None, run_id="run-1", company=_weak_company(),
                               score_row={"domain": "c1.com", "tier": "C", "score": 40, "metrics": {}},
                               qualification=None, contacts=[{"email": "pat@c1.com"}], selected=True,
                               selected_tiers=state.tiers)
    assert bool(released.contacts) is tier_c_ready                            # held contacts stay withheld otherwise


def test_a_refill_never_proposes_tier_c_and_a_count_never_records_a_mode(monkeypatch):
    assert not handoff.advances({"domain": "c1.com", "tier": "C", "metrics": {}})   # refill ranks with the default
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: {"payload": {"domains": ["a1.com"]}})
    monkeypatch.setattr(jobs, "list_run_checkpoints", lambda conn, run_id, key: [])
    assert handoff.selected_tiers(handoff.advancement(None, "run-1")) is None
    assert handoff.selected_tiers(None) is None and handoff.selected_tiers(frozenset({"x"})) is None


def test_all_tier_a_b_c_qualifies_looks_up_and_records_every_candidate(monkeypatch):
    stats, cps, seen = _stage(monkeypatch, _abc_rows(), 0, tiers="ABC")
    everyone = ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com", "b4.com", "b5.com", "c1.com", "c2.com"]
    assert seen["qualify"] == seen["contacts"] == everyone
    payload = cps.saved[handoff.ADVANCEMENT_KEY]["payload"]
    assert payload["domains"] == everyone and payload["tiers"] == "ABC" and payload["top_n"] == 9
    assert payload["beyond_cap"] == []
    assert stats.advanced_domains == everyone and stats.auto_qualify_top_n == 9
    assert stats.not_advanced_beyond_cap == []


def test_qualification_is_told_to_include_tier_c_only_when_a_tier_c_company_is_selected(monkeypatch):
    """qualify_run keeps to Tier A/B unless given tiers; without this a selected Tier C company is never qualified."""
    _, _, seen = _stage(monkeypatch, _abc_rows(), 0, tiers="ABC")
    assert seen["qualify_tiers"] == ["A", "B", "C"]
    for tiers, top_n in (("A", 0), ("AB", 0), (None, 5)):
        _, _, seen = _stage(monkeypatch, _abc_rows(), top_n, tiers=tiers)
        assert seen["qualify_tiers"] is None                                 # called exactly as before


def test_qualify_run_really_does_drop_tier_c_unless_given_the_tiers(monkeypatch):
    """The reason for the line above: the real filter, not a fake."""
    from csg import qualify
    monkeypatch.setattr(qualify.db, "get_scores", lambda conn, run_id: _abc_rows())
    monkeypatch.setattr(qualify.db, "get_qualifications", lambda conn, run_id: {})
    assert "c1.com" not in [r["domain"] for r in qualify.pending_rows(None, "run-1", None, domains=["a1.com", "c1.com"])]
    assert "c1.com" in [r["domain"] for r in
                        qualify.pending_rows(None, "run-1", ["A", "B", "C"], domains=["a1.com", "c1.com"])]


def test_a_recorded_abc_selection_reads_back_with_its_tier_and_is_never_rebuilt(monkeypatch):
    monkeypatch.setattr(handoff.db, "get_company", lambda conn, d: _weak_company())
    fresh = handoff.select_run(None, "run-1", 0, rows=_abc_rows(), tiers="ABC")
    assert fresh.tiers == "ABC" and fresh.top_n == 9 and not fresh.reused
    assert "c1.com" in fresh.domains
    again = handoff.select_run(None, "run-1", 0, rows=_abc_rows(), recorded={"payload": fresh.payload()})
    assert again.reused and again.tiers == "ABC" and again.domains == fresh.domains


@pytest.mark.parametrize("tiers,top_n", [("A", 0), ("AB", 0), (None, 3)])
def test_a_run_that_recorded_an_abc_selection_keeps_it_whatever_it_is_asked_now(monkeypatch, tiers, top_n):
    preset = {handoff.ADVANCEMENT_KEY: {"status": "done", "payload": {
        "domains": ["a1.com", "c1.com"], "top_n": 2, "tiers": "ABC"}}}
    stats, cps, seen = _stage(monkeypatch, _abc_rows(), top_n, tiers=tiers, preset=preset)
    assert seen["qualify"] == seen["contacts"] == ["a1.com", "c1.com"]
    assert seen["qualify_tiers"] == ["A", "B", "C"]                          # its Tier C company is still qualified
    assert handoff.ADVANCEMENT_KEY not in cps.saved


def test_the_abc_request_is_accepted_and_survives_a_stored_job():
    assert DiscoverRequest(auto_qualify_tiers="ABC").auto_qualify_tiers == "ABC"
    assert DiscoverRequest.model_validate(
        DiscoverRequest(auto_qualify_tiers="ABC").model_dump()).auto_qualify_tiers == "ABC"
    with pytest.raises(ValidationError):
        DiscoverRequest(auto_qualify_top=10, auto_qualify_tiers="ABC")       # still a count or a tier, never both
    assert DiscoverRequest(auto_qualify_top=0, auto_qualify_tiers="ABC").auto_qualify_tiers == "ABC"   # choose later


def test_the_pipeline_refuses_a_count_beside_abc_before_anything_is_spent():
    with pytest.raises(DiscoveryError):
        asyncio.run(discover.run_discovery(load_config(), auto_qualify_top=5, auto_qualify_tiers="ABC"))


def test_a_tier_choice_abc_ignores_the_configured_count(env):
    env.run("run-ABC-nocount", auto_qualify_tiers="ABC")
    [call] = env.stage_calls
    selected, _ = handoff.select_top_n(_abc_rows(), call["top_n"], tiers=call["tiers"])
    assert len(selected) == 9                                                # not cut to the default 5


# --- the hand-off to Outreach asks for Tier C only for this mode ---------------------------------------

def _handed_over(tiers):
    import csg.outreach_client as outreach_client_mod
    from test_tier_advancement import _Outreach

    _Outreach.instances.clear()
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
        monkey.setattr(outreach_client_mod, "OutreachClient", _Outreach)
        stats = discover.DiscoveryStats(region="US", run_id="run-78")
        stats.auto_qualify_tiers = tiers
        stats.advanced_domains = ["a1.com", "c1.com"]
        asyncio.run(discover._handoff_to_outreach(load_config(), "run-78", stats, None))
    finally:
        monkey.undo()
    [client] = _Outreach.instances
    return client.calls


def test_the_abc_hand_off_imports_and_creates_the_campaign_with_tier_c_included():
    # The campaign is created first, then the selection (Tier C included) is imported into it.
    assert _handed_over("ABC") == [
        ("campaign", "run-78", ("A", "B", "C"), ["a1.com", "c1.com"]),
        ("import", "run-78", ("A", "B", "C"), ["a1.com", "c1.com"]),
    ]


@pytest.mark.parametrize("tiers", [None, "A", "AB"])
def test_every_other_hand_off_still_asks_for_tier_a_and_b_only(tiers):
    assert [call[2] for call in _handed_over(tiers)] == [("A", "B"), ("A", "B")]


def test_the_campaign_name_counts_the_companies_handed_over_not_everything_scored():
    from types import SimpleNamespace

    stats = discover.DiscoveryStats(region="Georgia", run_id="disc-20261218-101500", auto_qualify_tiers="ABC")
    stats.pipeline = SimpleNamespace(tiers={"B": 10, "C": 2, "D": 28})      # four of the ten were left out
    stats.selected_tier_counts = {"B": 6, "C": 2}
    assert "Georgia — 6 Tier B + 2 Tier C (" in discover._campaign_name("disc-20261218-101500", stats, 8)
    stats.selected_tier_counts = {"B": 5, "C": 2}                           # one selected company has no score row
    assert "Georgia — 8 prospects (" in discover._campaign_name("disc-20261218-101500", stats, 8)
