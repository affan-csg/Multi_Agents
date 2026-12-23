"""Top-N advancement does not depend on contact discovery.

The reported run: three companies, N = 1, one Tier B company. It was neither qualified
nor looked up nor handed over. Selection, qualification, contact discovery and the
Outreach hand-off are separate stages: a selected company advances whether or not a
contact is found, and a failed or empty contact lookup reverses nothing. These tests
run the real stage (``discover._auto_qualify_and_contact``), the real contact lookup
(``contacts.discover_run``) and the real hand-off (``discover._handoff_to_outreach``);
only the providers are replaced (Hunter's search, the qualification model, the Outreach
HTTP client). No network, no database, no key.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from csg import contacts, db, discover, handoff, jobs
from csg.config import load_config
from csg.models import Company

RUN = "disc-n1"
TIER_B, TIER_D1, TIER_D2 = "logicgate.test", "ocient.test", "tempus.test"
PERSON = {"email": "pat@logicgate.test", "first_name": "Pat", "last_name": "Lee",
          "position": "VP People", "verification": "valid"}


def _scores():
    """The run as ranked: one Tier B, two Tier D (the shape of the reported run)."""
    return [
        {"domain": TIER_B, "run_id": RUN, "tier": "B", "score": 55.0, "metrics": {}},
        {"domain": TIER_D1, "run_id": RUN, "tier": "D", "score": 25.5, "metrics": {}},
        {"domain": TIER_D2, "run_id": RUN, "tier": "D", "score": 24.4, "metrics": {}},
    ]


class _Conn:
    def commit(self):
        pass


class _World:
    """What the stage leaves behind: checkpoints, qualifications, saved contacts, calls."""

    def __init__(self):
        self.checkpoints: dict = {}
        self.qualifications: dict = {}
        self.contacts: dict = {}
        self.hunter_calls: list = []
        self.outreach_calls: list = []

    def save(self, key, status, payload):
        self.checkpoints[key] = {"status": status, "payload": payload}
        return True

    def load(self, key):
        return self.checkpoints.get(key)


@pytest.fixture
def world(monkeypatch):
    w = _World()
    scores = _scores()
    monkeypatch.setattr(discover.db, "get_scores", lambda c, run_id: scores)
    monkeypatch.setattr(discover.db, "get_company", lambda c, d: Company(domain=d, name=d))
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda c, run_id, key: None)
    monkeypatch.setattr(discover.export, "to_csv", lambda c, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda c, run_id, tiers=None: "x.jsonl")

    async def qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None):
        for d in domains:
            w.qualifications[d] = {"pain_summary": "x", "recommended_angle": "y"}
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", qualify_run)

    # the real contact stage, with only the Hunter search and the stores replaced
    monkeypatch.setattr(db, "has_contacts", lambda c, d: d in w.contacts)
    monkeypatch.setattr(db, "has_acceptable_contact", lambda c, d: d in w.contacts)

    def save_contacts(conn, domain, found, source="hunter"):
        if found:
            w.contacts[domain] = list(found)
        return len(found)

    monkeypatch.setattr(db, "save_contacts", save_contacts)
    monkeypatch.setattr(contacts, "refresh_company_assessment_safely", lambda *a, **k: None)
    return w


def _hunter(monkeypatch, world, reply):
    """``reply`` is a list of contacts, or an exception to raise."""
    async def find_contacts(domain, limit=contacts.DEFAULT_LIMIT):
        world.hunter_calls.append(domain)
        if isinstance(reply, BaseException):
            raise reply
        return list(reply)

    monkeypatch.setattr(contacts, "find_contacts", find_contacts)


def _stage(world, top_n=1):
    stats = discover.DiscoveryStats(region="Midwest", run_id=RUN)
    asyncio.run(discover._auto_qualify_and_contact(
        _Conn(), RUN, top_n, stats, None, checkpoint_load=world.load, checkpoint_save=world.save))
    return stats


def _handoff(monkeypatch, world, stats):
    import csg.outreach_client as client_mod

    class Client:
        def __init__(self, base):
            pass

        def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None,
                            limit=None, domains=None):
            # The campaign is created first now (empty), so the import can card into it.
            world.outreach_calls.append(("campaign", research_run_id, list(domains or [])))
            return {"campaign": {"campaign_id": "camp-1"}, "excluded_no_contact": []}

        def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
            # as Outreach does: a selected company is imported+carded with or without an address, and the
            # reconciliation reports which carded companies still have no contact (mirrors _reconcile_campaign).
            wanted = list(domains or [])
            world.outreach_calls.append(("import", run_id, wanted))
            return {"imported": len(wanted), "excluded_no_contact": [], "fetch_failed": [],
                    "reconciliation": {"campaign_id": campaign_id, "selected": wanted, "carded": wanted,
                                       "missing": [], "fetch_failed": [], "complete": True,
                                       "awaiting_contact": [d for d in wanted if d not in world.contacts]}}

        def close(self):
            pass

    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach.invalid")
    monkeypatch.setattr(client_mod, "OutreachClient", Client)
    asyncio.run(discover._handoff_to_outreach(
        load_config(), RUN, stats, None, checkpoint_load=world.load, checkpoint_save=world.save))


# --- N = 1, Tier B, Hunter finds nothing --------------------------------------------------

def test_n1_selects_the_one_tier_b_company_which_goes_on_with_a_contact_needed_note(monkeypatch, world):
    _hunter(monkeypatch, world, [])

    stats = _stage(world)

    # selection: exactly the top eligible company, recorded once
    assert stats.advanced_domains == [TIER_B]
    assert stats.advancement_recorded is True
    assert world.checkpoints[handoff.ADVANCEMENT_KEY]["payload"]["domains"] == [TIER_B]
    assert stats.auto_qualify_top_n == 1
    # qualification happened, and Hunter was asked about the selected company only
    assert world.qualifications.keys() == {TIER_B}
    assert world.hunter_calls == [TIER_B]
    assert stats.qualify["qualified"] == 1
    # nothing was found, and the stage says so plainly instead of reading as success
    assert world.contacts == {}
    outcome = stats.contacts["outcomes"][TIER_B]
    assert outcome["status"] == "none_found" and "no contacts" in outcome["reason"].lower()
    # it keeps its place in the selection and goes on to Outreach: the missing address is reported, not a hold
    assert stats.needs_contact == [TIER_B] and stats.as_dict()["needs_contact"] == [TIER_B]
    decision = handoff.decide(None, run_id=RUN, company=Company(domain=TIER_B, name="L"),
                              score_row=_scores()[0], qualification=world.qualifications[TIER_B],
                              contacts=[], selected=True)
    assert decision.ready and decision.advanced and decision.reasons == []
    assert "no_contact_email" in [a["code"] for a in decision.advisories]


def test_a_selected_company_without_a_contact_is_still_handed_to_outreach_and_gets_an_item(monkeypatch, world):
    _hunter(monkeypatch, world, [])
    stats = _stage(world)

    _handoff(monkeypatch, world, stats)

    # The campaign is created first, then the company is imported straight into it -- nothing is skipped.
    assert world.outreach_calls == [("campaign", RUN, [TIER_B]), ("import", RUN, [TIER_B])]
    assert stats.outreach["excluded_no_contact"] == []
    # The hand-off campaign id is deterministic from the run (so a retry reaches the same campaign).
    assert stats.outreach["campaign_id"] == discover._handoff_campaign_id(RUN) and stats.outreach["item_count"] == 1
    assert stats.outreach["status"] == "complete" and stats.outreach["carded"] == [TIER_B]
    assert stats.outreach["awaiting_contact"] == [{"domain": TIER_B}]          # reported: it waits for a contact


def test_n1_with_contacts_found_advances_and_carries_them(monkeypatch, world):
    _hunter(monkeypatch, world, [PERSON])

    stats = _stage(world)
    _handoff(monkeypatch, world, stats)

    assert stats.advanced_domains == [TIER_B]
    assert world.qualifications.keys() == {TIER_B}
    assert world.contacts[TIER_B] == [PERSON]
    assert stats.contacts["outcomes"][TIER_B]["status"] == "found"
    assert stats.contacts["contacts_saved"] == 1
    assert world.outreach_calls == [("campaign", RUN, [TIER_B]), ("import", RUN, [TIER_B])]
    assert stats.needs_contact == []


# --- a failed lookup reverses nothing ----------------------------------------------------

FAILURES = [
    pytest.param(httpx.HTTPStatusError("bad", request=httpx.Request("GET", "https://x.invalid"),
                                       response=httpx.Response(500, text="boom")), id="http-500"),
    pytest.param(contacts.ContactDiscoveryError("HUNTER_API_KEY is not set."), id="no-key"),
    pytest.param(contacts.ContactDiscoveryError("quota", error_kind="quota_exhausted"), id="quota"),
    pytest.param(httpx.ConnectError("no route"), id="connect-error"),
    pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
]


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failed_hunter_lookup_does_not_reverse_selection_or_qualification(monkeypatch, world, failure):
    _hunter(monkeypatch, world, failure)

    stats = _stage(world)               # must not raise: the lookup is an add-on to a finished run

    assert stats.advanced_domains == [TIER_B] and stats.advancement_recorded is True
    assert world.checkpoints[handoff.ADVANCEMENT_KEY]["payload"]["domains"] == [TIER_B]
    assert world.qualifications.keys() == {TIER_B} and stats.qualify["qualified"] == 1
    outcome = stats.contacts["outcomes"][TIER_B]
    assert outcome["status"] == "failed" and outcome["reason"]
    assert stats.contacts["errors"] == 1

    # the company is reported as needing a contact, and goes on to Outreach all the same (it waits there)
    assert stats.needs_contact == [TIER_B]
    _handoff(monkeypatch, world, stats)
    assert world.outreach_calls == [("campaign", RUN, [TIER_B]), ("import", RUN, [TIER_B])]
    assert stats.outreach["excluded_no_contact"] == [] and stats.outreach["awaiting_contact"] == [{"domain": TIER_B}]


def test_a_failed_lookup_is_retried_never_replayed_as_success(monkeypatch, world):
    """The failure is recorded as a failed checkpoint, so a resumed run reports it again
    instead of reading the company as having been looked up."""
    _hunter(monkeypatch, world, httpx.ConnectError("no route"))
    _stage(world)
    assert world.checkpoints[f"auto:contacts:{TIER_B}"]["status"] == "failed"


# --- the stages are separate ---------------------------------------------------------------

def test_contact_discovery_never_changes_who_was_selected_or_qualified(monkeypatch, world):
    """Same run, same N: whatever Hunter answers, the selection and the qualified set are identical."""
    results = {}
    for label, reply in (("found", [PERSON]), ("none", []), ("error", httpx.ConnectError("x"))):
        world.checkpoints.clear()
        world.qualifications.clear()
        world.contacts.clear()
        _hunter(monkeypatch, world, reply)
        stats = _stage(world)
        results[label] = (stats.advanced_domains, sorted(world.qualifications),
                          world.checkpoints[handoff.ADVANCEMENT_KEY]["payload"]["domains"])
    assert results["found"] == results["none"] == results["error"] == ([TIER_B], [TIER_B], [TIER_B])


def test_no_contact_means_no_recipient_is_ever_invented(monkeypatch, world):
    """A zero-result lookup stores nothing; the contact release hands over no address."""
    _hunter(monkeypatch, world, [])
    _stage(world)

    assert world.contacts == {}
    released = handoff.release(None, run_id=RUN, company=Company(domain=TIER_B, name="L"),
                               score_row=_scores()[0], qualification=world.qualifications[TIER_B],
                               contacts=[], selected=True)
    assert released.decision.ready and released.contacts == []          # it advances, with no address to hand over
