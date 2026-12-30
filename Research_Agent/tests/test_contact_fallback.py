"""Contact discovery widens past senior people, and a company with no usable address is held.

No Hunter calls: ``contacts._search`` is replaced. Invented data.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import api, contacts, db, handoff, recipients
from pg_fake import FakeConn

STEPS = [(contacts.DEPARTMENT, contacts.SENIORITY), (contacts.DEPARTMENT, None), (None, None)]


def person(email, seniority=None, verification="valid", position="Head of Talent Acquisition"):
    return {"email": email, "seniority": seniority, "verification": verification, "position": position}


def hunter(monkeypatch, *replies):
    """``replies[i]`` answers the i-th search step; returns the calls made."""
    calls: list = []

    async def search(domain, api_key, limit, department, seniority):
        calls.append((department, seniority))
        return list(replies[len(calls) - 1])

    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    monkeypatch.setattr(contacts, "_search", search)
    return calls


def find(domain="acme.example"):
    return asyncio.run(contacts.find_contacts(domain))


def test_a_senior_contact_ends_the_search_at_once(monkeypatch):
    calls = hunter(monkeypatch, [person("chro@acme.example", "executive")])
    assert [c["email"] for c in find()] == ["chro@acme.example"]
    assert calls == STEPS[:1]


def test_no_senior_hr_contact_then_any_senior_person(monkeypatch):
    calls = hunter(monkeypatch, [], [person("cto@acme.example", "executive")])
    assert [c["email"] for c in find()] == ["cto@acme.example"]
    assert calls == STEPS[:2]


def test_no_senior_contact_at_all_still_finds_someone(monkeypatch):
    """The company must not be lost only because Hunter has nobody senior."""
    calls = hunter(monkeypatch, [], [], [person("recruiter@acme.example", "junior"), person("dev@acme.example")])
    assert [c["email"] for c in find()] == ["recruiter@acme.example", "dev@acme.example"]
    assert calls == STEPS


def test_seniors_with_only_unusable_addresses_do_not_end_the_search(monkeypatch):
    calls = hunter(
        monkeypatch,
        [person("Boss@acme.example", "executive", "invalid")],
        [person("boss@acme.example", "executive", "invalid")],     # the same address again
        [person("team@acme.example", "junior", "accept_all")],
    )
    found = find()
    assert calls == STEPS
    assert [c["email"] for c in found] == ["Boss@acme.example", "team@acme.example"]   # kept once each
    assert [c["email"] for c in found if recipients.usable(c)] == ["team@acme.example"]


def test_nothing_anywhere_returns_nothing_and_invents_nothing(monkeypatch):
    calls = hunter(monkeypatch, [], [], [])
    assert find() == [] and calls == STEPS


def test_only_invalid_addresses_is_reported_and_looked_up_again(monkeypatch):
    conn = FakeConn()
    saved: dict = {}
    monkeypatch.setattr(db, "save_contacts", lambda c, d, rows, source: (
        conn.add("contacts", *[{"domain": d, **r} for r in rows]), len(rows))[1])
    monkeypatch.setattr(contacts, "refresh_company_assessment_safely", lambda *a, **k: None)
    hunter(monkeypatch, [], [], [person("dead@acme.example", "executive", "invalid")])

    stats = asyncio.run(contacts.discover_run(
        conn, ["acme.example"], checkpoint_save=lambda key, status, payload: saved.update({key: payload}) or True))

    assert stats["outcomes"]["acme.example"]["status"] == "none_found"
    assert "usable email" in stats["outcomes"]["acme.example"]["reason"]
    assert saved["contacts:acme.example"]["usable"] is False
    assert not db.has_contacts(conn, "acme.example")      # a later lookup tries again
    conn.add("contacts", {"domain": "acme.example", "email": "new@acme.example", "verification": None})
    assert db.has_contacts(conn, "acme.example")          # found later: no more searches


@pytest.mark.parametrize("tier", ["A", "B"])
def test_the_company_list_marks_a_selected_company_that_needs_a_contact(monkeypatch, tier):
    conn = FakeConn()
    conn.add("contacts", {"domain": "has.example", "email": "p@has.example", "verification": "valid"},
             {"domain": "dead.example", "email": "p@dead.example", "verification": "invalid"})
    selected = frozenset({"has.example", "none.example", "dead.example"})
    monkeypatch.setattr(handoff, "advancement", lambda c, run_id, strict=False: selected)
    rows = [{"domain": d, "run_id": "r1", "tier": tier} for d in
            ("has.example", "none.example", "dead.example", "beyond.example")]

    assert api._needs_contact(conn, rows) == {"none.example", "dead.example"}


def test_an_unreadable_store_flags_nobody(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(handoff, "advancement", boom)
    assert api._needs_contact(FakeConn(), [{"domain": "a.example", "run_id": "r1"}]) == set()


@pytest.mark.parametrize("domains, expected", [
    (None, ["a.example", "b.example"]),             # the whole run, as before
    (["B.example"], ["b.example"]),                 # one company's "Find contacts"
    (["elsewhere.example"], []),
])
def test_a_retry_for_one_company_spends_searches_on_that_company_only(monkeypatch, domains, expected):
    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [
        {"domain": "a.example", "tier": "A"}, {"domain": "b.example", "tier": "B"},
        {"domain": "c.example", "tier": "C"}])
    monkeypatch.setattr(db, "outside_marks", lambda *a, **k: {})
    req = api.ContactsRequest(domains=domains)
    assert api._contact_targets(None, "r1", req) == expected
