"""Contact discovery looks for someone suitable, not for the first usable address.

A successful Hunter call is not a contact found: a Benefits Manager with a valid address does not end the search;
a lookup is "full" only when one lookup ran every step; the run never spends more than the account has; and a
name-based lookup is accepted only when Hunter itself says the address is valid.
No Hunter calls: ``contacts._search`` and the HTTP client are replaced. Invented data.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from csg import contact_relevance, contacts, db
from pg_fake import FakeConn

D = "acme.example"


def person(email, position, verification="valid", seniority="senior", **extra):
    return {"email": email, "position": position, "verification": verification, "seniority": seniority,
            "first_name": "Pat", "last_name": "Lee", **extra}


BENEFITS = person("b@acme.example", "Benefits Manager")
RECRUITER = person("r@acme.example", "Senior Recruiter", verification="accept_all")
TA_DIRECTOR = person("t@acme.example", "Director of Talent Acquisition", seniority="executive")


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
        return list(reply)

    monkeypatch.setattr(contacts, "_search", search)

    class W:
        pass

    w = W()
    w.conn, w.calls, w.replies = conn, calls, replies
    w.run = lambda domains=(D,), **kw: asyncio.run(contacts.discover_run(conn, list(domains), **kw))
    return w


def when(**ago):
    return (datetime.now(timezone.utc) - timedelta(**ago)).isoformat()


def searches(conn, *stamps, domain=D):
    conn.add("api_usage", *[{"provider": "hunter", "call_kind": "domain_search", "domain": domain,
                             "success": True, "created_at": s} for s in stamps])


# --- the search continues until it finds someone suitable ---------------------------------------------------

def test_the_search_goes_past_a_benefits_manager_and_stops_at_a_recruiter(world):
    world.replies += [[BENEFITS], [RECRUITER]]
    stats = world.run()
    assert [c[1:] for c in world.calls] == [(contacts.DEPARTMENT, contacts.SENIORITY), (contacts.DEPARTMENT, None)]
    out = stats["outcomes"][D]
    assert out["status"] == "found" and out["discovery_status"] == "suitable_unverified"
    assert out["best"]["position"] == "Senior Recruiter"
    assert stats["manual_verification"] == 1 and stats["verified"] == 0


def test_a_verified_suitable_contact_costs_one_search(world):
    world.replies += [[TA_DIRECTOR]]
    stats = world.run()
    assert len(world.calls) == 1
    assert stats["outcomes"][D]["discovery_status"] == "verified_suitable" and stats["verified"] == 1


def test_people_found_but_none_suitable_is_not_a_contact_found(world):
    world.replies += [[BENEFITS], [person("p@acme.example", "Payroll Manager")], [person("e@acme.example", "Software Engineer")]]
    stats = world.run()
    assert len(world.calls) == 3                                      # every step ran
    out = stats["outcomes"][D]
    assert out["status"] == "none_found" and out["discovery_status"] == "unsuitable_only"
    assert stats["no_suitable"] == 1 and stats["found"] == 1          # the lookup completed, nothing suitable came of it
    assert "none is suitable" in out["reason"]


def test_people_with_no_title_are_unconfirmed_not_unsuitable_and_do_not_trigger_more_searches(world):
    world.replies += [[person("p@acme.example", None)]]
    stats = world.run()
    assert len(world.calls) == 1 and stats["outcomes"][D]["discovery_status"] == "roles_unknown"


def test_a_company_holding_only_an_unrelated_contact_is_searched_again(world):
    world.conn.add("contacts", {"domain": D, "email": "b@acme.example", "verification": "valid",
                                "position": "Benefits Manager", "seniority": "senior"})
    world.replies += [[RECRUITER]]
    stats = world.run()
    assert len(world.calls) == 1 and stats["outcomes"][D]["status"] == "found"


def test_a_company_with_a_suitable_contact_on_file_is_not_searched(world):
    world.conn.add("contacts", {"domain": D, "email": "r@acme.example", "verification": "valid",
                                "position": "Senior Recruiter", "seniority": "senior"})
    stats = world.run()
    assert world.calls == [] and stats["outcomes"][D]["status"] == "skipped"
    assert stats["outcomes"][D]["discovery_status"] == "verified_suitable"


def test_start_step_skips_steps_already_known_to_be_empty(world):
    world.replies += [[RECRUITER]]
    asyncio.run(contacts.find_contacts(D, start_step=1))
    assert [c[1:] for c in world.calls] == [(contacts.DEPARTMENT, None)]


# --- "searched in full" means one lookup ran every step, not that three calls add up ----------------------

def test_three_one_step_lookups_are_not_a_full_search(world):
    """OneTrust: four lookups over six weeks, each found people on its first step; the contacts were deleted later."""
    searches(world.conn, when(days=28), when(days=18), when(days=3))
    assert contacts.completed_lookup(world.conn, D) is None
    world.replies += [[RECRUITER]]
    stats = world.run()
    assert len(world.calls) == 1 and stats["outcomes"][D]["status"] == "found"


def test_two_step_lookups_made_before_the_last_step_existed_are_not_a_full_search(world):
    """CallRail: two earlier lookups of two calls each (the third, widest step never ran)."""
    day1, day2 = datetime.now(timezone.utc) - timedelta(days=10), datetime.now(timezone.utc) - timedelta(days=3)
    searches(world.conn, day1.isoformat(), (day1 + timedelta(seconds=1)).isoformat(),
             day2.isoformat(), (day2 + timedelta(seconds=1)).isoformat())
    assert contacts.completed_lookup(world.conn, D) is None


def test_one_lookup_that_ran_every_step_is_a_full_search_and_skips_the_company(world):
    base = datetime.now(timezone.utc) - timedelta(days=2)
    searches(world.conn, *[(base + timedelta(seconds=i)).isoformat() for i in range(3)])
    assert contacts.completed_lookup(world.conn, D) is not None
    stats = world.run()
    assert world.calls == [] and "in full" in stats["outcomes"][D]["reason"]


def test_a_lookup_resumed_part_way_is_full_once_its_widest_step_ran(world, monkeypatch):
    base = datetime.now(timezone.utc) - timedelta(days=1)
    stamps = [(base + timedelta(seconds=i)).isoformat() for i in range(2)]
    searches(world.conn, *stamps)                                    # two calls: not three...
    assert contacts.completed_lookup(world.conn, D) is None
    monkeypatch.setattr(db, "hunter_search_steps_since", lambda *a: {stamps[0]: 2, stamps[1]: 3})
    assert contacts.completed_lookup(world.conn, D) is not None      # ...but steps 2 and 3 ran: the widest one did


def test_an_old_full_lookup_no_longer_protects_the_company(world):
    base = datetime.now(timezone.utc) - timedelta(days=45)
    searches(world.conn, *[(base + timedelta(seconds=i)).isoformat() for i in range(3)])
    assert contacts.completed_lookup(world.conn, D) is None


# --- the run never spends more than the account has --------------------------------------------------------

def test_the_run_stops_when_hunter_reports_no_credits_left(world):
    world.replies += [[BENEFITS], [BENEFITS], [BENEFITS]]
    stats = world.run(quota={"searches_remaining": 1})
    assert len(world.calls) == 1                                       # one credit, one search, then it stops
    assert stats["errors"] == 1 and stats["outcomes"][D]["status"] == "failed"
    assert stats["hunter_credits_before"] == 1


def test_an_unreadable_quota_does_not_block_a_search(world):
    world.replies += [[TA_DIRECTOR]]
    assert world.run(quota=None)["outcomes"][D]["status"] == "found"


# --- a name-based lookup is accepted only when Hunter itself says the address is valid ---------------------

class _Reply:
    def __init__(self, status_code, data):
        self.status_code, self._data = status_code, data

    def json(self):
        return {"data": self._data}

    def raise_for_status(self):
        pass


def fake_http(monkeypatch, reply):
    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return reply

    monkeypatch.setattr(contacts.httpx, "AsyncClient", Client)


@pytest.mark.parametrize("status, accepted", [("valid", True), ("accept_all", False), ("unknown", False), ("invalid", False)])
def test_only_a_valid_name_based_result_is_ever_used(monkeypatch, status, accepted):
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    fake_http(monkeypatch, _Reply(200, {"email": "pat@acme.example", "score": 90, "first_name": "Pat",
                                        "last_name": "Lee", "verification": {"status": status}}))
    found = asyncio.run(contacts.find_person_email(D, "Pat", "Lee"))
    assert bool(found["email"]) is accepted
    if accepted:
        assert found["verification"] == "valid"
    else:
        assert "verdict" in found["refused"]


def test_no_address_from_hunter_means_none(monkeypatch):
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    fake_http(monkeypatch, _Reply(200, {"email": None, "score": None, "verification": {"status": None}}))
    assert asyncio.run(contacts.find_person_email(D, "Pat", "Lee"))["email"] is None


# --- what a person reads about where discovery stands -------------------------------------------------------

def test_discovery_summary_says_what_to_do_next(world):
    world.conn.add("contacts", {"domain": D, "email": "b@acme.example", "verification": "valid",
                                "position": "Benefits Manager", "seniority": "senior"})
    summary = contacts.discovery_summary(world.conn, D, db.get_contacts(world.conn, D))
    assert summary["discovery_status"] == "unsuitable_only" and "none is suitable" in summary["next_action"]
    assert "email" not in " ".join(summary).lower().replace("next_action", "")      # carries no addresses
    base = datetime.now(timezone.utc) - timedelta(days=2)
    searches(world.conn, *[(base + timedelta(seconds=i)).isoformat() for i in range(3)])
    summary = contacts.discovery_summary(world.conn, D, db.get_contacts(world.conn, D))
    assert "already searched in full" in summary["next_action"] and summary["full_lookup_at"]


def test_contacts_are_annotated_best_first_with_a_reason():
    ranked = contact_relevance.annotate([BENEFITS, RECRUITER])
    assert [c["position"] for c in ranked] == ["Senior Recruiter", "Benefits Manager"]
    assert ranked[0]["suitable"] and not ranked[1]["suitable"] and ranked[0]["why"]
    assert "relevance" not in BENEFITS                                   # stored rows are not changed
