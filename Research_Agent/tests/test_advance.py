"""Continuing a finished run (`csg.advance`): the run's tiers and a limit chosen later, one recorded selection,
the existing qualification / contact / hand-off stages, no research. Invented data, no network, no provider."""

from __future__ import annotations

import asyncio

import pytest

from csg import advance, contacts, db, discover, handoff, jobs, refill, snapshots
from csg.api import ContactsRequest, _contact_targets
from csg.models import Company


def _row(domain, tier, score):
    return {"domain": domain, "tier": tier, "score": score, "metrics": {}, "name": domain}


ROWS = [_row("a1.com", "A", 90), _row("b1.com", "B", 70), _row("b2.com", "B", 65), _row("c1.com", "C", 40),
        _row("d1.com", "D", 10)]


class _Store:
    def __init__(self):
        self.records: dict = {}

    def select(self, table, **params):
        if table == "runs":
            return [{"run_id": "r1", "region": "GA"}]
        return []


@pytest.fixture
def world(monkeypatch):
    store = _Store()
    seen = {"qualify": [], "contacts": [], "handoff": [], "tiers": None}
    company = Company(domain="x.com", name="X")

    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: ROWS)
    monkeypatch.setattr(db, "get_company", lambda conn, d: company)
    monkeypatch.setattr(db, "get_qualifications", lambda conn, run_id: {})
    monkeypatch.setattr(db, "contacts_by_domain", lambda conn, domains: {})
    monkeypatch.setattr(db, "stalled_companies", lambda conn, run_id: [])
    monkeypatch.setattr(db, "has_contacts", lambda conn, d: False)
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(snapshots, "lineage_missing", lambda row: False)
    monkeypatch.setattr(contacts, "completed_lookup", lambda conn, d: None)
    monkeypatch.setattr(contacts, "account_quota", lambda: None)
    monkeypatch.setattr(refill, "hunter_budget", lambda conn: {"monthly_limit": 25, "used_this_month": 0,
                                                               "remaining": 25})

    def get_record(conn, run_id, key):
        return store.records.get(key)

    def record(conn, run_id, key, payload, **kwargs):
        assert key != handoff.ADVANCEMENT_KEY or key not in store.records, "a selection is written once"
        store.records[key] = {"status": "done", "payload": payload}
        return {}

    monkeypatch.setattr(jobs, "get_run_checkpoint", get_record)
    monkeypatch.setattr(jobs, "record_run_checkpoint", record)
    monkeypatch.setattr(jobs, "list_run_checkpoints", lambda conn, run_id, key: [])

    async def qualify_run(conn, run_id, *, domains, tiers=None, **kwargs):
        seen["qualify"].append(list(domains))
        seen["tiers"] = tiers
        return {"qualified": len(domains)}

    async def discover_run(conn, domains, **kwargs):
        seen["contacts"].append(list(domains))
        return {"found": 0}

    async def hand_off(cfg, run_id, stats, on_progress, **kwargs):
        seen["handoff"].append((list(stats.advanced_domains), stats.auto_qualify_tiers))

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", discover_run)
    monkeypatch.setattr(discover, "_handoff_to_outreach", hand_off)
    monkeypatch.setattr(discover, "_export_files", lambda conn, run_id: {})

    async def research(*args, **kwargs):
        raise AssertionError("continuing a run must not research anything")

    monkeypatch.setattr(discover.pipeline, "run", research)
    store.seen = seen
    return store


def _picked(plan):
    return [c["domain"] for c in plan["companies"]]


def test_the_original_choice_is_the_default_and_can_be_changed(world):
    handoff.record_run_tiers(world, "r1", "ABC")
    assert _picked(advance.plan(world, "r1")) == ["a1.com", "b1.com", "b2.com", "c1.com"]
    assert _picked(advance.plan(world, "r1", "A")) == ["a1.com"]
    assert _picked(advance.plan(world, "r1", "AB", 2)) == ["a1.com", "b1.com"]
    assert _picked(advance.plan(world, "r1", "ABC", 3)) == ["a1.com", "b1.com", "b2.com"]
    assert handoff.ADVANCEMENT_KEY not in world.records                   # a plan writes nothing


def test_a_run_with_no_recorded_choice_is_never_guessed(world):
    plan = advance.plan(world, "r1")
    assert plan["needs_tiers"] and plan["companies"] == [] and plan["original_tiers"] is None
    with pytest.raises(advance.AdvanceError):
        asyncio.run(advance.run(world, "r1"))
    assert world.records == {} and world.seen["qualify"] == []


def test_continuing_runs_the_stages_for_exactly_the_chosen_companies(world):
    stats = asyncio.run(advance.run(world, "r1", "ABC", 4))
    chosen = ["a1.com", "b1.com", "b2.com", "c1.com"]
    assert stats.advanced_domains == chosen
    assert world.seen["qualify"] == [chosen] and world.seen["contacts"] == [chosen]
    assert world.seen["tiers"] == ["A", "B", "C"]                         # Tier C is let through qualification
    assert world.seen["handoff"] == [(chosen, "ABC")]
    assert world.records[handoff.ADVANCEMENT_KEY]["payload"]["tiers"] == "ABC"


def test_a_limit_with_tier_a_and_b_is_an_ordinary_top_n(world):
    asyncio.run(advance.run(world, "r1", "AB", 2))
    payload = world.records[handoff.ADVANCEMENT_KEY]["payload"]
    assert payload["domains"] == ["a1.com", "b1.com"] and payload["top_n"] == 2 and "tiers" not in payload


def test_continuing_again_keeps_the_selection_and_refuses_a_different_one(world):
    asyncio.run(advance.run(world, "r1", "A"))
    asyncio.run(advance.run(world, "r1"))                                 # the same selection again
    assert world.seen["qualify"] == [["a1.com"], ["a1.com"]]
    with pytest.raises(advance.AdvanceError):
        advance.plan(world, "r1", "ABC")
    with pytest.raises(advance.AdvanceError):
        advance.plan(world, "r1", None, 3)


def test_an_empty_selection_is_never_recorded(world, monkeypatch):
    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [_row("d1.com", "D", 10)])
    with pytest.raises(advance.AdvanceError):
        asyncio.run(advance.run(world, "r1", "ABC"))
    assert handoff.ADVANCEMENT_KEY not in world.records


@pytest.mark.parametrize("tiers,limit", [("B", None), ("A", 0), ("A", -1)])
def test_bad_choices_are_refused(world, tiers, limit):
    with pytest.raises(advance.AdvanceError):
        advance.plan(world, "r1", tiers, limit)


def test_manual_qualification_and_contact_searches_follow_the_runs_tiers(world):
    assert handoff.manual_tiers(world, "r1") == ["A", "B"]                # no record: the earlier default
    handoff.record_run_tiers(world, "r1", "A")
    assert handoff.manual_tiers(world, "r1") == ["A"]
    assert _contact_targets(world, "r1", ContactsRequest()) == ["a1.com"]
    assert _contact_targets(world, "r1", ContactsRequest(domains=["c1.com"])) == ["c1.com"]   # a named company


def test_the_overview_reads_no_company_record(world, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the Companies page must not read company records")

    monkeypatch.setattr(db, "get_company", refuse)
    first = advance.overview(world, "r1")
    assert not first["recorded"] and first["available"] == {"A": 1, "B": 2, "C": 1}
    handoff.record_run_tiers(world, "r1", "A")
    world.records[handoff.ADVANCEMENT_KEY] = {"payload": {"domains": ["a1.com"], "tiers": "A", "top_n": 1}}
    after = advance.overview(world, "r1")
    assert after["recorded"] and after["selected"] == 1 and after["original_tiers"] == "A"


def test_a_restarted_job_continues_the_selection_it_recorded(world):
    asyncio.run(advance.run(world, "r1", "A", 10))                        # fewer companies than the limit
    asyncio.run(advance.run(world, "r1", "A", 10))                        # the same job, taken up again
    assert world.seen["qualify"] == [["a1.com"], ["a1.com"]]
