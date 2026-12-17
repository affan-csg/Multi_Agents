"""Hunter's free tier is 25 searches a month, and one company can now cost up to three of them.

These tests pin how that budget is spent: a company already searched in full is not searched again, what an
earlier step returned is kept when a later step fails, nothing is searched for a company that has a usable
contact, and every search is counted. No Hunter calls: ``contacts._search`` is replaced. Invented data.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from csg import contacts, db
from pg_fake import FakeConn

D = "acme.example"


def person(email, verification="valid", seniority="executive"):
    return {"email": email, "seniority": seniority, "verification": verification, "position": "Head of Talent Acquisition"}


@pytest.fixture
def world(monkeypatch):
    conn = FakeConn()
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    monkeypatch.setattr(contacts, "refresh_company_assessment_safely", lambda *a, **k: None)
    monkeypatch.setattr(db, "save_contacts", lambda c, d, rows, source: (
        conn.add("contacts", *[{"domain": d, **r} for r in rows]), len(rows))[1])
    calls: list = []
    replies: list = []

    async def search(domain, api_key, limit, department, seniority):
        calls.append((domain, department, seniority))
        reply = replies[len(calls) - 1] if len(calls) <= len(replies) else []
        if isinstance(reply, Exception):
            raise reply
        return list(reply)

    monkeypatch.setattr(contacts, "_search", search)

    class W:
        pass

    w = W()
    w.conn, w.calls, w.replies = conn, calls, replies
    w.run = lambda domains=(D,), **kw: asyncio.run(contacts.discover_run(conn, list(domains), **kw))
    return w


def searched(conn, domain, times, *, days_ago=1, success=True):
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    conn.add("api_usage", *[{"provider": "hunter", "call_kind": "domain_search", "domain": domain,
                             "success": success, "created_at": when} for _ in range(times)])


# --- a company already searched in full is not searched again ------------------------------------

def test_a_company_searched_in_full_recently_costs_no_more_searches(world):
    searched(world.conn, D, 3)
    stats = world.run()
    assert world.calls == [] and stats["hunter_searches"] == 0
    outcome = stats["outcomes"][D]
    assert outcome["status"] == "none_found" and "already searched" in outcome["reason"]
    assert stats["recently_searched"] == [D] and stats["skipped"] == 1


def test_force_searches_again(world):
    searched(world.conn, D, 3)
    world.replies.append([person("a@acme.example")])
    stats = world.run(force=True)
    assert len(world.calls) == 1 and stats["outcomes"][D]["status"] == "found"


def test_an_old_lookup_is_searched_again(world):
    searched(world.conn, D, 3, days_ago=contacts.RECENT_LOOKUP_DAYS + 2)
    world.run()
    assert len(world.calls) == 3


@pytest.mark.parametrize("rows", [1, 2])
def test_a_lookup_that_did_not_reach_every_step_is_not_mistaken_for_nothing_there(world, rows):
    searched(world.conn, D, rows)
    world.run()
    assert len(world.calls) == 3


def test_failed_searches_do_not_count_as_a_lookup(world):
    searched(world.conn, D, 3, success=False)
    world.run()
    assert len(world.calls) == 3


def test_another_company_is_not_held_back_by_this_ones_history(world):
    searched(world.conn, D, 3)
    world.replies.append([person("a@other.example")])
    stats = world.run(domains=(D, "other.example"))
    assert [c[0] for c in world.calls] == ["other.example"] and stats["outcomes"]["other.example"]["status"] == "found"


def test_an_unreadable_history_never_withholds_a_search(world, monkeypatch):
    monkeypatch.setattr(db, "hunter_searches_since", lambda *a: (_ for _ in ()).throw(db.SupabaseError("down")))
    world.run()
    assert len(world.calls) == 3


# --- only a company that needs it is searched ----------------------------------------------------------------

def test_a_company_with_a_usable_contact_is_never_searched(world):
    world.conn.add("contacts", {"domain": D, "email": "have@acme.example", "verification": "valid"})
    stats = world.run()
    assert world.calls == [] and stats["outcomes"][D]["status"] == "skipped"


def test_invalid_only_contacts_are_searched_once_then_remembered(world):
    """The earlier lookup stored only an invalid address; searching again before the window ends would buy
    the same answer."""
    world.conn.add("contacts", {"domain": D, "email": "dead@acme.example", "verification": "invalid"})
    searched(world.conn, D, 3)
    stats = world.run()
    assert world.calls == [] and stats["outcomes"][D]["status"] == "none_found"


# --- what each search costs, and what is kept ----------------------------------------------------------------

def test_each_search_is_counted(world):
    world.replies += [[], [], [person("a@acme.example", "accept_all", None)]]
    stats = world.run()
    assert stats["hunter_searches"] == 3 and len(world.calls) == 3


def test_a_senior_contact_costs_one_search(world):
    world.replies.append([person("chro@acme.example")])
    stats = world.run()
    assert stats["hunter_searches"] == 1


def test_counts_do_not_leak_between_runs(world):
    world.replies += [[person("a@acme.example")], [person("b@other.example")]]
    first = world.run()
    second = world.run(domains=("other.example",))
    assert (first["hunter_searches"], second["hunter_searches"]) == (1, 1)


def test_results_of_earlier_steps_are_kept_when_a_later_step_fails(world):
    world.replies += [[person("dead@acme.example", "invalid")], httpx.ConnectError("no route")]
    stats = world.run()
    assert stats["outcomes"][D]["status"] == "failed" and stats["errors"] == 1
    assert [r["email"] for r in world.conn.tables["contacts"]] == ["dead@acme.example"]
    assert stats["contacts_saved"] == 1


def test_a_quota_error_keeps_what_was_found_and_stops_the_run(world):
    world.replies += [[person("dead@acme.example", "invalid")],
                      contacts.ContactDiscoveryError("quota", error_kind="quota_exhausted")]
    stats = world.run(domains=(D, "next.example"))
    assert [c[0] for c in world.calls] == [D, D]            # next.example was never searched
    assert stats["outcomes"]["next.example"]["status"] == "not_attempted"
    assert [r["email"] for r in world.conn.tables["contacts"]] == ["dead@acme.example"]


def test_a_failure_before_anything_was_found_stores_nothing(world):
    world.replies.append(httpx.ConnectError("no route"))
    world.run()
    assert world.conn.tables.get("contacts", []) == []
