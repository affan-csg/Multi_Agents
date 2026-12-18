"""Who an email goes to: recruiting relevance first, and a person can change it safely.

Invented data, no network, nothing really sent.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from outreach import api, db, ingest, pipeline, recipient_change, recipients
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem
from outreach.personalize import DraftedMessage
from outreach.research_client import ResearchClient

D = "acme.example"
GONE = "deleted.example"
STAMP = {"ready": True, "reasons": [], "advanced": True, "review_required": False, "advisories": []}
DRAFT = DraftedMessage(subject="Hiring at Acme", body="Hi Pat,\n\nI saw Acme is hiring engineers.\n\nAffan",
                       personalized_from="pain_summary")


def person(email, position, *, first="Pat", last="Lee", verification="valid", seniority=None, department=None,
           confidence=80):
    return {"email": email, "first_name": first, "last_name": last, "position": position,
            "verification": verification, "seniority": seniority, "department": department,
            "confidence": confidence}


BENEFITS = person("benefits@acme.example", "Benefits Manager", first="Bea", last="Ngo", seniority="senior",
                  department="hr")
VP_COMP = person("comp@acme.example", "Vice President, Compensation and Benefits", first="Cy", last="Roe",
                 seniority="executive", department="hr", verification="valid")
RECRUITER = person("recruiter@acme.example", "Senior Recruiter", first="Pat", last="Lee", seniority="senior",
                   department="hr", verification="accept_all")
TA_DIRECTOR = person("ta@acme.example", "Director of Talent Acquisition", first="Tess", last="Kim",
                     seniority="senior", department="hr", verification="valid")
VALID_RECRUITER = person("vrecruiter@acme.example", "Senior Recruiter", first="Val", last="Orr",
                         seniority="senior", department="hr", verification="valid")


def detail(*people, domain=D):
    return {"company": {"domain": domain, "name": "Acme"}, "score": {"tier": "A", "score": 80},
            "qualification": {"pain_summary": "hiring"}, "postings": [], "contacts": list(people),
            "handoff": STAMP}


class Research(ResearchClient):
    """The client's real filtering over canned answers."""

    answers: dict = {}
    advanced: list = [D]

    def __init__(self, cfg=None):
        pass

    def close(self):
        pass

    def advancement(self, run_id):
        return {"recorded": True, "domains": list(type(self).advanced)}

    def companies(self, run_id, **kwargs):
        return [{"domain": d, "tier": "A", "score": 80} for d in type(self).answers]

    def company_detail(self, run_id, domain):
        return type(self).answers[domain]


@pytest.fixture
def world(conn, monkeypatch):
    sent: list = []
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(ingest, "ResearchClient", Research)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: DRAFT)
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: DRAFT)
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]))
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)
    Research.advanced = [D]

    def imports(*people):
        Research.answers = {D: detail(*people)}
        return ingest.import_prospects(conn, load_config(), "run-1")

    def campaign():
        made, _ = ingest.create_campaign_from_prospects(conn, load_config(), research_run_id="run-1")
        [item] = db.list_items(conn, campaign_id=made.campaign_id)
        return item

    return SimpleNamespace(conn=conn, sent=sent, imports=imports, campaign=campaign)


# --- 1 and 2: recruiting relevance outranks seniority and unrelated HR roles -------------------------------

@pytest.mark.parametrize("unrelated", [BENEFITS, VP_COMP, person("pay@acme.example", "Payroll Manager",
                                                                 seniority="senior", department="hr")])
def test_recruiting_contacts_rank_above_benefits_compensation_and_payroll(unrelated):
    assert recipients.best_contact([unrelated, RECRUITER])["email"] == RECRUITER["email"]
    ranked = recipients.describe_contacts([unrelated, RECRUITER])
    assert [c["email"] for c in ranked] == [RECRUITER["email"], unrelated["email"]]
    assert ranked[0]["recommended"] and not ranked[1]["suitable"]


def test_a_director_of_talent_acquisition_beats_a_chro_and_a_valid_address_wins_within_a_band():
    chro = person("chro@acme.example", "Chief Human Resources Officer", seniority="executive", department="hr")
    assert recipients.best_contact([chro, TA_DIRECTOR])["email"] == TA_DIRECTOR["email"]
    # the same role: the confirmed address is recommended
    assert recipients.best_contact([RECRUITER, VALID_RECRUITER])["email"] == VALID_RECRUITER["email"]


def test_a_valid_senior_recruiter_replaces_a_benefits_manager_on_import(world):
    world.imports(BENEFITS, VALID_RECRUITER)
    prospect = db.get_prospect(world.conn, D)
    assert prospect.contact_email == VALID_RECRUITER["email"]
    assert prospect.contact_position == "Senior Recruiter"
    assert world.campaign().stage == "needs_review"           # a person approves it; the address is only verified


def test_every_recommendation_comes_with_a_reason():
    first = recipients.describe_contacts([BENEFITS, RECRUITER])[0]
    assert "recruiter" in first["why"].lower() and "accept-all" in first["why"]


def test_nobody_is_recommended_when_nobody_is_suitable():
    ranked = recipients.describe_contacts([BENEFITS, VP_COMP])
    assert not any(c["recommended"] for c in ranked)


# --- 3: invalid and unverified addresses can never be send-ready ------------------------------------------

def test_invalid_and_disposable_addresses_are_never_chosen_or_imported(world):
    dead = person("dead@acme.example", "Head of Talent Acquisition", verification="invalid")
    temp = person("temp@acme.example", "Head of Talent Acquisition", verification="disposable")
    imported, excluded = world.imports(dead, temp)
    # the company is still imported (no contact never stops it), but neither address is ever chosen
    assert [p.research_domain for p in imported] == [D] and excluded == []
    assert db.get_prospect(world.conn, D).contact_email is None
    assert recipients.best_contact([dead, temp]) == {}


@pytest.mark.parametrize("verification", ["accept_all", "unknown", None, "webmail"])
def test_an_unconfirmed_address_is_held_never_pending(world, verification):
    world.imports(person("p@acme.example", "Head of Talent Acquisition", verification=verification))
    assert world.campaign().stage == "needs_review"


def test_a_confirmed_address_of_an_unrelated_role_is_not_send_ready(world):
    world.imports(BENEFITS)
    item = world.campaign()
    assert item.stage == "needs_review"
    view = api._recipient_view(item, db.get_prospect(world.conn, D), None, [])
    assert recipients.UNSUITABLE_RECIPIENT in view["hold_reasons"]
    assert view["recipient_suitable"] is False and "benefits" in view["recipient_why"].lower()


def test_a_role_that_is_simply_unknown_is_not_called_unsuitable(world):
    world.imports(person("p@acme.example", None))
    item = world.campaign()
    assert item.stage == "needs_review" and "unsuitable_recipient" not in api.campaign_items(item.campaign_id)[0]["hold_reasons"]


# --- 4 to 10: changing the recipient ------------------------------------------------------------------------

def cast(world):
    """A company with a recruiter and a VP of compensation, addressed to whoever ranking picked."""
    world.imports(VP_COMP, RECRUITER)
    item = world.campaign()
    # put the draft on the VP, as an older ranking would have: the item is drafted to Cy, not Pat
    pros = db.get_prospect(world.conn, D)
    pros.contact_email, pros.contact_name, pros.contact_position = VP_COMP["email"], "Cy Roe", VP_COMP["position"]
    db.upsert_prospect(world.conn, pros)
    db.update_item_fields(world.conn, item.item_id, to_email=VP_COMP["email"],
                          body="Hi Cy,\n\nI saw Acme is hiring engineers.\n\nAffan")
    return db.get_item(world.conn, item.item_id)


def test_changing_the_recipient_updates_the_existing_prospect_and_item(world):
    item = cast(world)
    result = recipient_change.change_recipient(world.conn, item.item_id, RECRUITER["email"], actor="user")
    now = db.get_item(world.conn, item.item_id)
    pros = db.get_prospect(world.conn, D)
    assert result["changed"] and result["greeting_updated"]
    assert now.to_email == RECRUITER["email"] and pros.contact_email == RECRUITER["email"]
    assert (pros.contact_name, pros.contact_position) == ("Pat Lee", "Senior Recruiter")
    assert now.body.startswith("Hi Pat,") and "Cy" not in now.body.splitlines()[0]
    assert now.subject == item.subject and now.item_id == item.item_id


def test_the_previous_draft_and_recipient_are_kept_in_the_audit_trail(world):
    item = cast(world)
    recipient_change.change_recipient(world.conn, item.item_id, RECRUITER["email"], actor="user", note="why")
    [event] = [e for e in db.list_events(world.conn, item.item_id) if e.event_type == "recipient_change"]
    assert event.actor == "user"
    assert event.from_stage == "needs_review" and event.to_stage == "needs_review"
    assert event.detail["previous_recipient"] == VP_COMP["email"] and event.detail["new_recipient"] == RECRUITER["email"]
    assert event.detail["previous_body"].startswith("Hi Cy,") and event.detail["previous_subject"] == item.subject
    assert event.detail["note"] == "why"


def test_the_previous_approval_is_cleared_and_the_item_returns_to_review(world):
    world.imports(person("a@acme.example", "Senior Recruiter", first="Pat", verification="accept_all"),
                  person("b@acme.example", "Recruiting Manager", first="Max", verification="accept_all"))
    item = world.campaign()
    api.approve_item(item.item_id)                                   # a person approved a@
    assert db.get_item(world.conn, item.item_id).stage == "pending"
    events = db.list_events(world.conn, item.item_id)
    other = "b@acme.example" if recipients.same_address(db.get_item(world.conn, item.item_id).to_email, "a@acme.example") \
        else "a@acme.example"
    recipient_change.change_recipient(world.conn, item.item_id, other, actor="user")
    after = db.get_item(world.conn, item.item_id)
    events = db.list_events(world.conn, item.item_id)
    assert after.stage == "needs_review"
    assert not recipients.same_address(recipients.approved_address(events), other)
    pros = db.get_prospect(world.conn, D)
    block = recipients.send_block(pros, after, events)
    assert block is not None and block.code == "approval_required"


def test_a_recipient_change_never_promotes_or_sends(world):
    item = cast(world)
    db.set_stage(world.conn, item.item_id, "pending", actor="user", detail={"recipient": VP_COMP["email"]})
    recipient_change.change_recipient(world.conn, item.item_id, RECRUITER["email"], actor="user")
    assert db.get_item(world.conn, item.item_id).stage == "needs_review"
    moves = [e for e in db.list_events(world.conn, item.item_id)
             if e.event_type == "stage_change" and e.to_stage == "pending"]
    assert len(moves) == 1                       # only the person's own earlier approval; none after the change
    assert world.sent == []


def test_a_valid_new_address_still_waits_for_a_person(world):
    world.imports(BENEFITS, VALID_RECRUITER, TA_DIRECTOR)
    item = world.campaign()
    assert item.stage == "needs_review" and item.to_email == TA_DIRECTOR["email"]   # valid + suitable at import
    db.set_stage(world.conn, item.item_id, "pending", actor="user", detail={"recipient": TA_DIRECTOR["email"]})   # a person approved it
    recipient_change.change_recipient(world.conn, item.item_id, VALID_RECRUITER["email"], actor="user")
    after = db.get_item(world.conn, item.item_id)
    assert after.to_email == VALID_RECRUITER["email"]
    assert after.stage == "needs_review"                 # even a confirmed address is not approved by the change
    assert world.sent == []


def test_only_unsent_items_and_stored_usable_contacts_can_be_chosen(world):
    item = cast(world)
    with pytest.raises(recipient_change.RecipientChangeError, match="not one of this company's stored contacts"):
        recipient_change.change_recipient(world.conn, item.item_id, "stranger@elsewhere.example")
    dead = person("dead@acme.example", "Head of Talent", verification="invalid")
    pros = db.get_prospect(world.conn, D)
    pros.raw_prospect = {**pros.raw_prospect, "contacts": [*pros.raw_prospect["contacts"], dead]}
    db.upsert_prospect(world.conn, pros)
    with pytest.raises(recipient_change.RecipientChangeError, match="cannot be written to"):
        recipient_change.change_recipient(world.conn, item.item_id, dead["email"])
    db.set_stage(world.conn, item.item_id, "sent", actor="system")
    with pytest.raises(recipient_change.RecipientChangeError, match="not been sent"):
        recipient_change.change_recipient(world.conn, item.item_id, RECRUITER["email"])


def test_choosing_the_current_recipient_changes_nothing(world):
    item = cast(world)
    result = recipient_change.change_recipient(world.conn, item.item_id, VP_COMP["email"])
    assert result["changed"] is False
    assert [e for e in db.list_events(world.conn, item.item_id) if e.event_type == "recipient_change"] == []


# --- 7 and 8: a refresh from Research does not undo a manual choice, and nothing is duplicated --------------

def test_a_reimport_does_not_undo_a_manual_choice_and_creates_nothing_new(world):
    item = cast(world)
    manual = person("manual@acme.example", "HR Manager", first="Mo", last="Ito", seniority="senior",
                    department="hr", verification="accept_all")
    world.imports(VP_COMP, RECRUITER, manual)
    recipient_change.change_recipient(world.conn, item.item_id, manual["email"], actor="user")
    world.imports(VP_COMP, RECRUITER, manual)                     # Research refreshes: ranking prefers the recruiter
    world.imports(VP_COMP, RECRUITER, manual)
    pros = db.get_prospect(world.conn, D)
    assert pros.contact_email == manual["email"] and pros.contact_name == "Mo Ito"
    assert db.get_item(world.conn, item.item_id).to_email == manual["email"]
    assert len(db.list_prospects(world.conn)) == 1 and len(db.list_items(world.conn)) == 1
    assert len(db.list_campaigns(world.conn)) == 1


def test_a_choice_whose_address_vanished_from_research_falls_back_and_says_so(world):
    item = cast(world)
    recipient_change.change_recipient(world.conn, item.item_id, RECRUITER["email"], actor="user")
    world.imports(VP_COMP, TA_DIRECTOR)                           # the chosen person is no longer in Research
    pros = db.get_prospect(world.conn, D)
    assert pros.contact_email == TA_DIRECTOR["email"]
    assert "recipient_override" not in (pros.raw_prospect or {})
    assert db.get_item(world.conn, item.item_id).stage == "needs_review"


# --- the API ------------------------------------------------------------------------------------------------

def test_the_contacts_endpoint_lists_everyone_with_a_reason_and_marks_current_and_recommended(world):
    item = cast(world)
    data = api.item_contacts(item.item_id)
    assert data["can_change"] and data["current_email"] == VP_COMP["email"]
    assert data["recommended_email"] == RECRUITER["email"] and data["any_suitable"]
    current = [c for c in data["contacts"] if c["current"]]
    assert [c["email"] for c in current] == [VP_COMP["email"]] and not current[0]["suitable"]
    assert all(c["why"] and "source" in c and "verification" in c for c in data["contacts"])


def test_the_change_endpoint_answers_with_the_item_as_it_now_stands(world):
    item = cast(world)
    answer = api.change_item_recipient(item.item_id, api.RecipientRequest(email=RECRUITER["email"]))
    assert answer["stage"] == "needs_review" and answer["recipient"] == RECRUITER["email"]
    assert answer["body"].startswith("Hi Pat,") and answer["recipient_chosen_by_person"] is True
    with pytest.raises(HTTPException) as err:
        api.change_item_recipient("missing", api.RecipientRequest(email="x@y.z"))
    assert err.value.status_code == 404


# --- 12: a company deleted from Research does not come back -------------------------------------------------

def test_a_company_deleted_from_research_is_not_recreated_by_an_import(world):
    Research.advanced = [D, GONE]                       # the write-once selection still names it
    Research.answers = {D: detail(RECRUITER)}           # but it has no score row and no detail any more
    ingest.import_prospects(world.conn, load_config(), "run-1")
    assert db.get_prospect(world.conn, GONE) is None
    assert [p.research_domain for p in db.list_prospects(world.conn)] == [D]
