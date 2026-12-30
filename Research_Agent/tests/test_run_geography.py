"""A company outside a run's states is left out the same way, with the same reason, on every path: the first pass, a
resume, a recorded selection read again, "Continue run", manual contact search. Invented data, no network."""

from __future__ import annotations

import asyncio

import pytest

from csg import advance, db, discover, geo_scope, handoff, snapshots
from csg.api import ContactsRequest, _contact_candidates
from csg.config import load_config
from csg.models import Company

FLORIDA = "headquartered in Florida, outside the states this run covers"


def _company(domain: str, state: str | None, **outcomes) -> Company:
    hq = {"value": {"city": "X", "state": state, "country": "United States"}, "source": "s", "confidence": "high"}
    return Company(domain=domain, name=domain, region="GA", headquarters=hq if state else None,
                   research_outcomes=dict(outcomes))


def _scope(region="GA"):
    return geo_scope.run_scope(load_config(), region)


def test_the_mark_is_made_and_lifted_when_the_accepted_headquarters_changes():
    company = _company("a.com", "FL", _geography={"older": "elsewhere"})
    assert geo_scope.record(_scope(), company, "r1") == FLORIDA
    assert company.research_outcomes["_geography"] == {"older": "elsewhere", "r1": FLORIDA}
    company.headquarters = _company("a.com", "GA").headquarters
    assert geo_scope.record(_scope(), company, "r1") is None
    assert geo_scope.marked_outside(company, "r1") is None
    assert geo_scope.marked_outside(company, "older") == "elsewhere"


def test_nothing_is_written_for_a_company_inside_or_a_run_with_unknown_states():
    inside, outside = _company("a.com", "GA"), _company("b.com", "FL", _geography={"r1": FLORIDA})
    geo_scope.record(_scope(), inside, "r1")
    assert "_geography" not in inside.research_outcomes
    assert geo_scope.record(_scope("Nowhere"), outside, "r1") == FLORIDA          # an unknown region lifts nothing


class _Conn:
    """`companies` rows with only the geography record, as the projection returns them."""

    def __init__(self, marks):
        self.marks, self.selects = marks, []

    def select(self, table, **params):
        if table != "companies":
            return []
        self.selects.append(params["select"])
        return [{"domain": d, "marks": m} for d, m in self.marks.items() if d in params["domain"]]


ROWS = [{"domain": d, "tier": t, "score": s, "metrics": {}, "name": d}
        for d, t, s in (("b1.com", "B", 60), ("far.com", "B", 58), ("b2.com", "B", 55), ("c1.com", "C", 40),
                        ("farc.com", "C", 39))]
MARKS = {"far.com": {"r1": FLORIDA}, "farc.com": {"r1": FLORIDA}, "b1.com": {"other": FLORIDA}, "b2.com": None,
         "c1.com": {"r1": None}}


@pytest.fixture(autouse=True)
def _scores(monkeypatch):
    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: ROWS)
    monkeypatch.setattr(snapshots, "lineage_missing", lambda row: False)


def test_marks_are_read_for_this_run_only_and_never_the_whole_research():
    conn = _Conn(MARKS)
    assert db.outside_marks(conn, "r1", [r["domain"] for r in ROWS]) == {"far.com": FLORIDA, "farc.com": FLORIDA}
    assert conn.selects == ["domain,marks:research_outcomes->_geography"]
    assert db.outside_marks(conn, "r1", []) == {} and len(conn.selects) == 1


def test_a_recorded_selection_read_again_gives_the_location_not_the_rank_as_the_reason():
    recorded = {"payload": {"domains": ["b1.com"], "tiers": "ABC", "top_n": 1}}
    again = handoff.select_run(_Conn(MARKS), "r1", 0, recorded=recorded)
    assert again.domains == ["b1.com"]
    assert [r["domain"] for r in again.beyond] == ["b2.com", "c1.com"]
    assert again.missing == {d: [{"code": "out_of_region", "detail": FLORIDA}] for d in ("far.com", "farc.com")}


@pytest.mark.parametrize("payload", [None, {"domains": ["b1.com", "b2.com", "c1.com"], "tiers": "ABC"}])
def test_continue_run_counts_only_what_a_selection_can_take(monkeypatch, payload):
    monkeypatch.setattr(handoff, "recorded_checkpoint", lambda *a, **k: {"payload": payload} if payload else None)
    monkeypatch.setattr(handoff, "run_tiers", lambda *a: "ABC")
    seen = advance.overview(_Conn(MARKS), "r1")
    assert seen["available"] == {"A": 0, "B": 2, "C": 1}
    assert [(c["domain"], c["tier"], c["reason"]) for c in seen["outside_region"]] == [
        ("far.com", "B", FLORIDA), ("farc.com", "C", FLORIDA)]


def test_a_contact_search_leaves_them_out_even_when_named():
    whole = _contact_candidates(_Conn(MARKS), "r1", ContactsRequest(tiers=["A", "B", "C"]))
    assert whole == (["b1.com", "b2.com", "c1.com"], {"far.com": FLORIDA, "farc.com": FLORIDA})
    assert _contact_candidates(_Conn(MARKS), "r1", ContactsRequest(domains=["far.com"])) == ([], {"far.com": FLORIDA})


@pytest.mark.parametrize("state, reason", [("FL", FLORIDA), ("GA", None)])
def test_a_resume_checks_where_the_company_is_like_a_first_pass(monkeypatch, state, reason):
    stalled, researched, saved = _company("a.com", None), _company("a.com", state), []

    async def enrich(conn, candidates, region, on_progress, **kwargs):
        return [(candidates[0], researched)], 0, {}

    async def score(*args, **kwargs):
        return None

    monkeypatch.setattr(db, "get_company", lambda conn, d: stalled)
    monkeypatch.setattr(db, "upsert_company", lambda conn, c: saved.append(geo_scope.marked_outside(c, "r1")))
    monkeypatch.setattr(discover, "_enrich_all", enrich)
    monkeypatch.setattr(discover.pipeline, "run", score)
    monkeypatch.setattr(discover, "_export_files", lambda *a: {})

    class Conn(_Conn):
        def commit(self):
            pass

        def select(self, table, **params):
            return [{"request_payload": {"region": "GA"}}] if table == "agent_jobs" else []

    asyncio.run(discover.resume_stalled(load_config(), "r1", ["a.com"], conn=Conn({})))
    assert saved == [reason]


def test_saving_a_company_keeps_what_other_runs_recorded(monkeypatch):
    written = []

    class Conn:
        def select(self, table, **params):
            return [{"first_seen": "2026-12-01T00:00:00"}]

        def upsert(self, table, rows, on_conflict):
            written.extend(rows)

    monkeypatch.setattr(db, "get_company", lambda conn, d: _company("a.com", "FL", _geography={"r1": FLORIDA, "r2": "x"}))
    db.upsert_company(Conn(), _company("a.com", "GA", _geography={"r2": None}))
    assert written[0]["research_outcomes"]["_geography"] == {"r1": FLORIDA, "r2": None}
