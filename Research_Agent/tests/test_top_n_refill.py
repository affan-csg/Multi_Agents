"""Manual Top N refill (csg.refill, GET/POST /runs/{id}/advancement/refill).

Offline, on the in-memory PostgREST stand-in. What is pinned:

* the plan only reads: it proposes next-ranked Tier A/B companies for the places a "Needs contact" company
  leaves empty, shows what each could cost in Hunter searches and what the month has already used;
* nothing searches Hunter from here: ``apply`` records the addition and returns what the caller may search, and
  refuses unless the person approved at least that many searches;
* the original selection, the companies it left out and their history are never edited; the addition is a
  separate record that ``advancement`` / ``selection_state`` / ``GET /runs/{id}/advancement`` read beside it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from csg import api, db, handoff, jobs, refill
from pg_fake import FakeConn as _Base

NOW = datetime.now(timezone.utc)


class Conn(_Base):
    """pg_fake plus the one ``gte.`` filter the monthly Hunter count uses."""

    def _filter(self, table, filters):
        gte = {f: e[4:] for f, e in filters.items() if e.startswith("gte.")}
        rows = super()._filter(table, {f: e for f, e in filters.items() if f not in gte})
        for field, bound in gte.items():
            rows = [r for r in rows if str(r.get(field)) >= bound]
        return rows


@pytest.fixture
def conn():
    return Conn()


def score(conn, domain, value, tier="A", run="R1", **extra):
    conn.add("companies", {"domain": domain, "name": domain.split(".")[0].title(), "status": "scored"})
    conn.add("scores", {"domain": domain, "run_id": run, "score": value, "tier": tier, "metrics": {}, **extra})


def contact(conn, domain, verification="valid", email=None):
    conn.add("contacts", {"domain": domain, "email": email or f"hr@{domain}", "verification": verification,
                          "confidence": 90})


def hunter(conn, domain, times, *, when=None, success=True):
    for _ in range(times):
        conn.add("api_usage", {"id": len(conn.tables.get("api_usage", [])) + 1,       # a real row always has its id
                               "provider": "hunter", "call_kind": "domain_search", "domain": domain,
                               "success": success, "created_at": (when or NOW).isoformat()})


def world(conn, *, top_n=3):
    """Run R1: eight Tier A/B companies c1 (best) .. c8, the first ``top_n`` selected."""
    for i in range(1, 9):
        score(conn, f"c{i}.com", 100 - i, tier="A" if i <= 4 else "B")
    domains = [f"c{i}.com" for i in range(1, top_n + 1)]
    jobs.record_run_checkpoint(conn, "R1", handoff.ADVANCEMENT_KEY, {
        "run_id": "R1", "top_n": top_n, "domains": domains,
        "beyond_cap": [f"c{i}.com" for i in range(top_n + 1, 9)]})
    return domains


def refills(conn):
    return [c for c in conn.tables.get("agent_job_checkpoints", []) if c["checkpoint_key"] == handoff.REFILL_KEY]


def selection(conn):
    return [c for c in conn.tables.get("agent_job_checkpoints", []) if c["checkpoint_key"] == handoff.ADVANCEMENT_KEY]


# --- the plan reads, and says what it would do ---------------------------------------------

def test_empty_places_are_filled_by_the_next_ranked_companies(conn):
    world(conn)
    contact(conn, "c1.com")                       # c2 and c3 have no email
    plan = refill.plan(conn, "R1")

    assert plan["eligible"] and plan["open_slots"] == 2
    assert plan["needs_contact"] == ["c2.com", "c3.com"]
    assert [c["domain"] for c in plan["candidates"]] == ["c4.com", "c5.com"]
    assert [c["rank"] for c in plan["candidates"]] == [4, 5]
    assert plan["candidates"][0]["tier"] == "A" and plan["candidates"][0]["score"] == 96


def test_a_full_selection_proposes_nothing(conn):
    world(conn)
    for d in ("c1.com", "c2.com", "c3.com"):
        contact(conn, d)
    plan = refill.plan(conn, "R1")
    assert plan["open_slots"] == 0 and plan["candidates"] == [] and plan["max_searches"] == 0
    assert "usable email" in plan["reason"]


def test_cost_is_zero_with_an_email_stored_and_up_to_three_without(conn):
    world(conn)
    contact(conn, "c1.com")
    contact(conn, "c4.com")                       # c4 already has a usable email
    plan = refill.plan(conn, "R1")
    by = {c["domain"]: c for c in plan["candidates"]}

    assert by["c4.com"]["contact"] == "has_email" and by["c4.com"]["max_searches"] == 0
    assert by["c5.com"]["contact"] == "needs_search" and by["c5.com"]["max_searches"] == 3
    assert plan["max_searches"] == 3 and plan["searches_per_company"] == 3


def test_an_unusable_stored_address_is_not_a_contact(conn):
    world(conn)
    contact(conn, "c1.com")
    contact(conn, "c4.com", verification="invalid")
    plan = refill.plan(conn, "R1")
    assert plan["candidates"][0]["domain"] == "c4.com" and plan["candidates"][0]["contact"] == "needs_search"


def test_a_company_already_searched_in_full_is_passed_over_not_searched_again(conn):
    world(conn)
    contact(conn, "c1.com")
    hunter(conn, "c4.com", 3, when=NOW - timedelta(days=5))     # a full lookup that found nothing usable
    plan = refill.plan(conn, "R1")

    assert [c["domain"] for c in plan["candidates"]] == ["c5.com", "c6.com"]
    assert plan["skipped"][0]["domain"] == "c4.com" and "not searched again" in plan["skipped"][0]["reason"]


def test_suppressed_companies_are_never_proposed(conn):
    world(conn)
    contact(conn, "c1.com")
    conn.add("suppression", {"domain": "c4.com"})
    plan = refill.plan(conn, "R1")
    assert [c["domain"] for c in plan["candidates"]] == ["c5.com", "c6.com"]
    assert plan["skipped"][0]["reason"] == "on the do-not-contact list"


def test_tier_c_and_d_and_disqualified_companies_are_never_candidates(conn):
    world(conn)
    contact(conn, "c1.com")
    score(conn, "d1.com", 95.5, tier="C")
    score(conn, "d2.com", 95.4, tier="A", disqualified=True)
    plan = refill.plan(conn, "R1")
    assert [c["domain"] for c in plan["candidates"]][:2] == ["c4.com", "c5.com"]
    assert "d1.com" not in [c["domain"] for c in plan["candidates"] + plan["skipped"]]
    assert "d2.com" not in [c["domain"] for c in plan["candidates"] + plan["skipped"]]


def test_the_month_so_far_is_shown_beside_the_cost(conn, monkeypatch):
    world(conn)
    hunter(conn, "other.com", 7)
    hunter(conn, "old.com", 4, when=NOW - timedelta(days=70))
    monkeypatch.delenv("HUNTER_MONTHLY_SEARCHES", raising=False)
    plan = refill.plan(conn, "R1")
    assert plan["hunter"] == {"monthly_limit": 25, "used_this_month": 7, "remaining": 18}
    monkeypatch.setenv("HUNTER_MONTHLY_SEARCHES", "500")
    assert refill.plan(conn, "R1")["hunter"]["monthly_limit"] == 500


def test_planning_changes_nothing_and_searches_nothing(conn, monkeypatch):
    world(conn)
    searched = []
    monkeypatch.setattr(refill.contacts_mod, "find_contacts", lambda *a, **k: searched.append(a))
    before = {t: [dict(r) for r in rows] for t, rows in conn.tables.items()}
    refill.plan(conn, "R1")
    refill.plan(conn, "R1")
    assert searched == []
    assert {t: rows for t, rows in conn.tables.items()} == before


def test_a_run_without_a_selection_or_with_a_tier_selection_has_no_refill(conn):
    score(conn, "a.com", 90)
    assert refill.plan(conn, "R1")["eligible"] is False
    jobs.record_run_checkpoint(conn, "R1", handoff.ADVANCEMENT_KEY,
                               {"run_id": "R1", "top_n": 1, "domains": ["a.com"], "tiers": "A"})
    plan = refill.plan(conn, "R1")
    assert plan["eligible"] is False and "tier" in plan["reason"]


# --- applying ------------------------------------------------------------------------------

def test_apply_records_a_separate_addition_and_leaves_the_selection_alone(conn):
    original = world(conn)
    contact(conn, "c1.com")
    selection_before = [dict(c) for c in selection(conn)]
    result = refill.apply(conn, "R1", ["c4.com", "c5.com"], approved_searches=6)

    assert result["added"] == ["c4.com", "c5.com"] and result["search_domains"] == ["c4.com", "c5.com"]
    assert selection(conn) == selection_before                              # the original, byte for byte
    assert handoff.recorded_checkpoint(conn, "R1")["payload"]["domains"] == original
    [record] = refills(conn)
    assert record["payload"]["domains"] == ["c4.com", "c5.com"]
    assert record["payload"]["replaces"] == ["c2.com", "c3.com"]
    assert record["payload"]["approved_searches"] == 6 and record["payload"]["source"] == "manual"
    assert record["payload"]["candidates"][0]["rank"] == 4


def test_apply_refuses_without_approval_for_the_searches_it_could_spend(conn):
    world(conn)
    contact(conn, "c1.com")
    for approved in (0, 5):
        with pytest.raises(refill.RefillError) as caught:
            refill.apply(conn, "R1", ["c4.com", "c5.com"], approved_searches=approved)
        assert caught.value.status == 400 and "6" in str(caught.value)
    assert refills(conn) == []


def test_a_company_with_an_email_needs_no_approval(conn):
    world(conn)
    contact(conn, "c1.com")
    contact(conn, "c4.com")
    result = refill.apply(conn, "R1", ["c4.com"], approved_searches=0)
    assert result["added"] == ["c4.com"] and result["search_domains"] == [] and result["max_searches"] == 0


def test_apply_takes_only_what_the_plan_proposes(conn):
    world(conn)
    contact(conn, "c1.com")
    for bad in (["c8.com"], ["c2.com"], ["c4.com", "c4.com"], []):
        with pytest.raises(refill.RefillError):
            refill.apply(conn, "R1", bad, approved_searches=99)
    assert refills(conn) == []


def test_apply_refuses_more_searches_than_the_month_has_left(conn):
    world(conn)
    contact(conn, "c1.com")
    hunter(conn, "other.com", 22)                                            # 3 left
    with pytest.raises(refill.RefillError) as caught:
        refill.apply(conn, "R1", ["c4.com", "c5.com"], approved_searches=6)
    assert "only 3 remain" in str(caught.value)
    assert refills(conn) == []
    assert refill.apply(conn, "R1", ["c4.com"], approved_searches=3)["max_searches"] == 3


def test_a_second_refill_cannot_reuse_a_taken_place(conn):
    world(conn)
    contact(conn, "c1.com")
    refill.apply(conn, "R1", ["c4.com", "c5.com"], approved_searches=6)
    plan = refill.plan(conn, "R1")
    assert plan["open_slots"] == 0 and plan["pending"] == ["c4.com", "c5.com"]
    with pytest.raises(refill.RefillError):
        refill.apply(conn, "R1", ["c6.com"], approved_searches=3)


def test_a_place_is_given_back_when_the_replacement_is_searched_and_has_nothing(conn):
    world(conn)
    contact(conn, "c1.com")
    refill.apply(conn, "R1", ["c4.com", "c5.com"], approved_searches=6)
    contact(conn, "c4.com")                                                  # found one
    hunter(conn, "c5.com", 3)                                                # searched in full, nothing usable
    plan = refill.plan(conn, "R1")

    assert plan["open_slots"] == 1 and plan["pending"] == []
    assert [c["domain"] for c in plan["candidates"]] == ["c6.com"]           # never c4/c5 again


def test_filling_a_place_by_finding_the_original_company_an_email_closes_it(conn):
    world(conn)
    contact(conn, "c1.com")
    contact(conn, "c2.com")                                                  # c2 got an email after all
    plan = refill.plan(conn, "R1")
    assert plan["open_slots"] == 1 and plan["needs_contact"] == ["c3.com"]


# --- everything downstream reads the selection and the addition together --------------------

def test_the_added_companies_advance_and_the_original_list_is_still_reported(conn):
    original = world(conn)
    contact(conn, "c1.com")
    assert handoff.advancement(conn, "R1") == frozenset(original)
    refill.apply(conn, "R1", ["c4.com", "c5.com"], approved_searches=6)

    assert handoff.advancement(conn, "R1") == frozenset(original) | {"c4.com", "c5.com"}
    state = handoff.selection_state(conn, "R1")
    assert state.status == "recorded" and state.includes("c4.com") and state.includes("c1.com")
    assert not state.includes("c6.com")


def test_an_addition_never_creates_a_selection(conn):
    score(conn, "a.com", 90)
    jobs.record_run_checkpoint(conn, "R1", handoff.REFILL_KEY, {"domains": ["a.com"]})
    assert handoff.advancement(conn, "R1") is None
    assert handoff.selection_state(conn, "R1").status == "none"


def test_additions_accumulate_and_keep_their_order(conn):
    world(conn)
    jobs.record_run_checkpoint(conn, "R1", handoff.REFILL_KEY, {"domains": ["c4.com"]})
    jobs.record_run_checkpoint(conn, "R1", handoff.REFILL_KEY, {"domains": ["c6.com", "c4.com"]})
    assert sorted(handoff.refilled_domains(conn, "R1")) == ["c4.com", "c6.com"]


def test_an_unreadable_addition_is_an_error_for_strict_readers_and_nothing_for_the_rest(conn, monkeypatch):
    world(conn)

    def broken(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(jobs, "list_run_checkpoints", broken)
    assert handoff.refilled_domains(conn, "R1") == []                        # fewer advance, never more
    with pytest.raises(handoff.SelectionReadError):
        handoff.advancement(conn, "R1", strict=True)
    assert handoff.selection_state(conn, "R1").status == "unreadable"


# --- the routes ----------------------------------------------------------------------------

@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setattr(api.db, "connect", lambda *a, **k: conn)
    started = []

    class _Job:
        job_id = "job-1"

    def new_job(**kw):
        started.append(kw)
        return _Job()

    monkeypatch.setattr(api, "_new_job", new_job)
    client = TestClient(api.app)
    client.started = started
    return client


def test_the_plan_route_reads_only(conn, client):
    world(conn)
    contact(conn, "c1.com")
    body = client.get("/runs/R1/advancement/refill").json()
    assert body["open_slots"] == 2 and [c["domain"] for c in body["candidates"]] == ["c4.com", "c5.com"]
    assert client.started == [] and refills(conn) == []


def test_the_apply_route_starts_a_contact_search_only_for_what_was_approved(conn, client):
    world(conn)
    contact(conn, "c1.com")
    contact(conn, "c4.com")
    response = client.post("/runs/R1/advancement/refill", json={"domains": ["c4.com", "c5.com"],
                                                                "approved_searches": 3})
    assert response.status_code == 200
    body = response.json()
    assert body["added"] == ["c4.com", "c5.com"] and body["job_id"] == "job-1" and body["max_searches"] == 3
    [job] = client.started
    assert job["kind"] == "contacts" and job["payload"]["domains"] == ["c5.com"] and not job["payload"]["force"]


def test_the_apply_route_refuses_and_starts_nothing_without_approval(conn, client):
    world(conn)
    contact(conn, "c1.com")
    response = client.post("/runs/R1/advancement/refill", json={"domains": ["c4.com"]})
    assert response.status_code == 400 and "up to 3 Hunter searches" in response.json()["detail"]
    assert client.started == [] and refills(conn) == []


def test_no_search_job_when_every_replacement_already_has_an_email(conn, client):
    world(conn)
    contact(conn, "c1.com")
    contact(conn, "c4.com")
    body = client.post("/runs/R1/advancement/refill", json={"domains": ["c4.com"]}).json()
    assert body["job_id"] is None and client.started == []


def test_the_advancement_route_lists_the_addition_beside_the_original(conn, client):
    world(conn)
    contact(conn, "c1.com")
    refill.apply(conn, "R1", ["c4.com"], approved_searches=3)
    body = client.get("/runs/R1/advancement").json()
    assert body["recorded_domains"] == ["c1.com", "c2.com", "c3.com"]
    assert body["domains"] == ["c1.com", "c2.com", "c3.com", "c4.com"] and body["refilled"] == ["c4.com"]
    assert body["top_n"] == 3


def test_the_company_list_flags_an_added_company_without_an_email_as_needing_contact(conn, client):
    world(conn)
    contact(conn, "c1.com")
    refill.apply(conn, "R1", ["c4.com"], approved_searches=3)
    rows = {r["domain"]: r for r in client.get("/runs/R1/companies").json()}
    assert rows["c4.com"]["needs_contact"] is True            # selected now, and not reachable yet
    assert rows["c5.com"]["needs_contact"] is False           # never selected
    assert rows["c1.com"]["needs_contact"] is False
