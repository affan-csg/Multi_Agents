"""A qualified company with no contact is never left out: it is imported, added to a campaign and held in Manual
Review as "Contact needed". A person adds the contact and writes the email by hand; nothing is approved or sent until
they approve it. Invented data, no network, nothing really sent.

Also the recovery path: companies Research already holds (scored, tiered, selected) that earlier code left out for want
of an address are brought in by importing the run again and adding them to the existing campaign, without a second
research run and without touching what is already there.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from outreach import api, db, draft_review, ingest, manual_contact, pipeline, recipients
from outreach.config import load_config
from outreach.models import OutreachItem
from outreach.personalize import DraftedMessage
from outreach.research_client import ResearchClient

PERSONAL = DraftedMessage(subject="Hiring ML engineers at Acme", body="Hi there,\n\nbody", personalized_from="pain_summary")
GENERIC = DraftedMessage(subject="Hi", body="Hi there,\n\ngeneric", personalized_from="template_only")
D = "acme.example"
READY_NOTE = {"ready": True, "advanced": True, "reasons": [], "review_required": False,
              "advisories": [{"code": "no_contact_email", "detail": "none yet"}]}
STAMP = {"ready": True, "reasons": [], "advanced": True, "review_required": False, "advisories": []}
WRITTEN = (
    "Hi Jordan,\n\nI saw Acme is hiring machine learning engineers and migrating its telephony analytics platform. "
    "Our staffing teams place senior engineers directly into embedded roles, usually within three weeks of kickoff, "
    "and we have done exactly this kind of platform migration for other analytics companies. "
    "Would a short call this week be useful to compare notes on your hiring plan?\n\nBest,\nSam")


def detail(*people, domain=D, handoff=READY_NOTE, name="Acme"):
    return {"company": {"domain": domain, "name": name, "description": "telephony analytics platform"},
            "score": {"tier": "B", "score": 68.6},
            "qualification": {"pain_summary": "hiring machine learning engineers; platform migration; telephony analytics"},
            "postings": [], "contacts": list(people), "handoff": handoff}


def person(email, *, verification="valid", position="Senior Recruiter"):
    return {"email": email, "first_name": "Pat", "last_name": "Lee", "position": position, "verification": verification}


class Research(ResearchClient):
    """The client's real filtering over canned companies; every call is a read."""

    answers: dict = {}
    calls: list = []

    def __init__(self, cfg=None):
        pass

    def close(self):
        pass

    def advancement(self, run_id):
        type(self).calls.append("advancement")
        return {"recorded": True, "domains": list(self.answers)}

    def companies(self, run_id, **kwargs):
        type(self).calls.append("companies")
        return [{"domain": d, "tier": "B", "score": 68.6} for d in self.answers]

    def company_detail(self, run_id, domain):
        type(self).calls.append("company_detail")
        return self.answers[domain]


@pytest.fixture
def world(conn, monkeypatch):
    sent: list = []
    Research.answers, Research.calls = {}, []
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(ingest, "ResearchClient", Research)
    drafts = SimpleNamespace(result=PERSONAL)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: drafts.result)
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: drafts.result)
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]))
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)

    def importing(*answers):
        Research.answers = {a["company"]["domain"]: a for a in answers}
        return ingest.import_prospects(conn, load_config(), "run-1")

    def campaign(**kw):
        made = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-1", **kw))
        return made["campaign"]["campaign_id"], made

    def items(campaign_id):
        return {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign_id)}

    return SimpleNamespace(conn=conn, sent=sent, drafts=drafts, importing=importing, campaign=campaign, items=items)


def request(**kw):
    return api.ManualContactRequest(**kw)


CONTACT = dict(name="Jordan Rivera", position="Head of Talent", email="jordan@acme.example",
               linkedin_url="https://www.linkedin.com/in/jordan-rivera")


# --- a qualified company with no contact is never left out -----------------------------------------------

def test_a_qualified_company_without_contacts_appears_in_prospects(world):
    imported, excluded = world.importing(detail())
    assert [p.research_domain for p in imported] == [D] and excluded == []
    [row] = api.list_prospects(run_id="run-1")
    assert row["research_domain"] == D and row["contact_email"] is None
    assert (row["tier"], row["score"]) == ("B", 68.6) and row["raw_prospect"]["handoff"]["advanced"] is True


def test_it_is_added_to_a_campaign_without_a_contact_and_waits_in_manual_review_as_contact_needed(world):
    world.importing(detail())
    campaign_id, made = world.campaign()
    item = world.items(campaign_id)[D]
    assert item.stage == "needs_review" and item.to_email is None
    assert made["awaiting_contact"] == [{"domain": D}] and made["excluded_no_contact"] == []
    [row] = api.campaign_items(campaign_id)
    # (the canned stub draft is generic, so the quality check adds its own reason beside the recipient one)
    assert [r for r in row["hold_reasons"] if r != "draft_quality"] == ["needs_contact"] \
        and row["recipient_status"] == "missing" and row["recipient"] is None


def test_no_contact_can_be_neither_approved_nor_sent(world):
    world.importing(detail())
    campaign_id, _ = world.campaign()
    item = world.items(campaign_id)[D]
    with pytest.raises(HTTPException) as err:
        api.approve_item(item.item_id)
    assert err.value.status_code == 400
    db.set_stage(world.conn, item.item_id, "pending", actor="test")      # even forced into pending ...
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == []                                              # ... the send-time check refuses it


def test_research_is_only_read_never_rerun(world):
    world.importing(detail())
    world.campaign()
    assert set(Research.calls) <= {"advancement", "companies", "company_detail"}


def test_companies_with_automatically_found_contacts_work_as_before(world):
    world.importing(detail(person("pat@acme.example")), )
    campaign_id, made = world.campaign()
    item = world.items(campaign_id)[D]
    assert item.stage == "needs_review" and item.to_email == "pat@acme.example" and made["awaiting_contact"] == []
    card = next(c for c in api.campaign_items(campaign_id) if c["item_id"] == item.item_id)
    # no recipient reason holds it: only a person's approval (the canned stub draft's own quality reason is not one)
    assert [r for r in card["hold_reasons"] if r != "draft_quality"] in ([], ["awaiting_approval"])


# --- adding a contact ---------------------------------------------------------------------------------

def _no_contact_item(world):
    world.importing(detail())
    campaign_id, _ = world.campaign()
    return campaign_id, world.items(campaign_id)[D]


def test_a_manual_contact_becomes_the_recipient_unverified_and_the_item_stays_in_manual_review(world):
    campaign_id, item = _no_contact_item(world)
    out = api.add_manual_contact(item.item_id, request(**CONTACT))
    assert out["added"] is True and out["selected"] is True and out["unverified"] is True
    assert out["stage"] == "needs_review" and out["recipient"] == "jordan@acme.example"
    assert out["recipient_status"] == "unverified" and out["verification"] is None
    assert [r for r in out["hold_reasons"] if r != "draft_quality"] == ["unknown_recipient"]    # unverified, not "contact needed"
    got = world.items(campaign_id)[D]
    assert got.to_email == "jordan@acme.example" and got.stage == "needs_review"
    prospect = db.get_prospect(world.conn, D)
    assert (prospect.contact_email, prospect.contact_name, prospect.contact_position) == (
        "jordan@acme.example", "Jordan Rivera", "Head of Talent")
    assert prospect.contact_linkedin_url == "https://www.linkedin.com/in/jordan-rivera"
    assert recipients.status(prospect) == recipients.UNVERIFIED               # never "valid" unless Hunter says so
    assert world.sent == []


def test_the_greeting_follows_the_new_contact_when_the_draft_was_generated(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    assert world.items(campaign_id)[D].body.startswith("Hi Jordan,")


def test_adding_a_contact_never_approves_it(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    assert world.items(campaign_id)[D].stage == "needs_review"
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == []
    events = db.list_events(world.conn, item.item_id)
    assert not [e for e in events if e.event_type == "stage_change" and e.to_stage == "pending"]
    assert [e for e in events if e.event_type == manual_contact.EVENT]       # the addition is in the audit trail


@pytest.mark.parametrize("change, message", [
    ({"name": ""}, "full name"), ({"position": " "}, "job title"), ({"email": "not-an-address"}, "email address"),
    ({"email": "a@b"}, "email address"), ({"linkedin_url": "https://example.com/x"}, "linkedin.com"),
])
def test_a_contact_is_checked_before_anything_is_saved(world, change, message):
    campaign_id, item = _no_contact_item(world)
    with pytest.raises(HTTPException) as err:
        api.add_manual_contact(item.item_id, request(**{**CONTACT, **change, "subject": "kept?", "body": "kept?"}))
    assert err.value.status_code == 400 and message in str(err.value.detail)
    got = world.items(campaign_id)[D]
    assert got.to_email is None and got.subject == PERSONAL.subject           # neither the contact nor the draft
    assert db.get_prospect(world.conn, D).contact_email is None


def test_an_item_that_was_sent_cannot_get_a_contact(world):
    campaign_id, item = _no_contact_item(world)
    db.set_stage(world.conn, item.item_id, "sent", actor="test")
    with pytest.raises(HTTPException) as err:
        api.add_manual_contact(item.item_id, request(**CONTACT))
    assert err.value.status_code == 400
    with pytest.raises(HTTPException) as missing:
        api.add_manual_contact("nope", request(**CONTACT))
    assert missing.value.status_code == 404


def test_nothing_to_save_is_refused(world):
    _, item = _no_contact_item(world)
    with pytest.raises(HTTPException) as err:
        api.add_manual_contact(item.item_id, request())
    assert err.value.status_code == 400


# --- writing the email -------------------------------------------------------------------------------

def test_the_subject_and_whole_body_are_the_persons_own_and_persist(world):
    campaign_id, item = _no_contact_item(world)
    out = api.add_manual_contact(item.item_id, request(**CONTACT, subject="ML hiring at Acme", body=WRITTEN))
    got = world.items(campaign_id)[D]
    assert (got.subject, got.body) == ("ML hiring at Acme", WRITTEN)          # exactly as typed
    assert got.personalized_from == draft_review.MANUAL and out["personalized_from"] == draft_review.MANUAL
    # reopened later (a fresh read, and the preview the drawer shows)
    reread = db.get_item(world.conn, item.item_id)
    assert (reread.subject, reread.body) == ("ML hiring at Acme", WRITTEN)
    assert api.item_preview(item.item_id)["body"] == WRITTEN


def test_the_email_can_be_edited_again_and_again(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT, subject="First", body=WRITTEN))
    api.add_manual_contact(item.item_id, request(subject="Second subject", body=WRITTEN + "\n\nP.S. more"))
    got = world.items(campaign_id)[D]
    assert got.subject == "Second subject" and got.body.endswith("P.S. more")
    assert got.to_email == "jordan@acme.example" and got.stage == "needs_review"


def test_a_half_written_draft_is_saved_and_never_replaced_by_a_generated_one(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(subject="Only a subject so far", body=""))
    got = world.items(campaign_id)[D]
    assert got.subject == "Only a subject so far" and not got.body and got.personalized_from == draft_review.MANUAL
    preview = api.item_preview(item.item_id)                                  # opening it must not regenerate
    assert preview["subject"] == "Only a subject so far" and preview["body"] == ""
    assert db.get_item(world.conn, item.item_id).subject == "Only a subject so far"


def test_a_draft_can_be_written_before_any_contact_exists_and_the_item_stays_contact_needed(world):
    campaign_id, item = _no_contact_item(world)
    out = api.add_manual_contact(item.item_id, request(subject="ML hiring at Acme", body=WRITTEN))
    assert out["hold_reasons"][0] == "needs_contact" and out["stage"] == "needs_review"
    assert db.get_item(world.conn, item.item_id).to_email is None


def test_saving_the_draft_never_approves_or_sends_even_when_it_is_a_good_personal_email(world):
    """The one rule that could move a held item on by itself (a real personalized message) cannot, because the
    address a person typed is unverified: it still needs that person's approval."""
    world.drafts.result = GENERIC
    campaign_id, item = _no_contact_item(world)
    assert item.personalized_from == "template_only"
    out = api.add_manual_contact(item.item_id, request(**CONTACT, subject="ML hiring at Acme", body=WRITTEN))
    assert out["stage"] == "needs_review" and out["promoted"] is False
    assert "unknown_recipient" in out["hold_reasons"]
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == [] and world.items(campaign_id)[D].stage == "needs_review"


def test_the_ordinary_save_route_cannot_promote_it_either(world):
    world.drafts.result = GENERIC
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    saved = api.save_draft(item.item_id, api.DraftRequest(subject="ML hiring at Acme", body=WRITTEN))
    assert saved["stage"] == "needs_review" and saved["promoted"] is False


# --- approval is a separate, explicit act ----------------------------------------------------------------

def test_explicit_approval_moves_it_to_pending_and_send_then_goes_to_that_exact_address(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT, subject="ML hiring at Acme", body=WRITTEN))
    assert api.approve_item(item.item_id) == {"status": "ok"}
    got = world.items(campaign_id)[D]
    assert got.stage == "pending" and got.to_email == "jordan@acme.example"
    approval = [e for e in db.list_events(world.conn, item.item_id)
                if e.event_type == "stage_change" and e.to_stage == "pending"][-1]
    assert approval.actor == "user" and approval.detail["recipient"] == "jordan@acme.example"
    assert approval.detail["verification"] is None                            # recorded as what it is: unverified
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == ["jordan@acme.example"]


def test_a_pending_manual_item_is_held_at_send_if_the_address_changes_after_approval(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT, subject="ML hiring at Acme", body=WRITTEN))
    api.approve_item(item.item_id)
    other = request(name="Sam Park", position="VP Recruiting", email="sam@acme.example", select=True)
    api.add_manual_contact(item.item_id, other)                               # another recipient: approval is dropped
    assert world.items(campaign_id)[D].stage == "needs_review"
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == []


# --- several contacts, no duplicates ---------------------------------------------------------------------

def test_a_second_contact_is_added_beside_the_first_without_a_new_item_or_a_new_recipient(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    out = api.add_manual_contact(item.item_id, request(name="Sam Park", position="VP Recruiting",
                                                       email="sam@acme.example"))
    assert out["added"] is True and out["selected"] is False
    assert len(world.items(campaign_id)) == 1 and len(db.list_items(world.conn)) == 1
    assert world.items(campaign_id)[D].to_email == "jordan@acme.example"      # the recipient did not move
    listed = api.item_contacts(item.item_id)["contacts"]
    assert {c["email"] for c in listed} == {"jordan@acme.example", "sam@acme.example"}
    assert {c["source"] for c in listed} == {"manual"}


def test_change_recipient_switches_between_manual_contacts(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    api.add_manual_contact(item.item_id, request(name="Sam Park", position="VP Recruiting", email="sam@acme.example"))
    changed = api.change_item_recipient(item.item_id, api.RecipientRequest(email="sam@acme.example"))
    assert changed["to_email"] == "sam@acme.example" and changed["stage"] == "needs_review"


def test_adding_the_same_address_twice_adds_nothing(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    again = api.add_manual_contact(item.item_id, request(**{**CONTACT, "email": "JORDAN@acme.example"}))
    assert again["added"] is False
    assert len(manual_contact.manual_contacts(db.get_prospect(world.conn, D))) == 1
    assert len(db.list_items(world.conn)) == 1


def test_the_contact_belongs_to_the_company_and_campaign_it_was_added_for(world):
    world.importing(detail(), detail(domain="other.example", name="Other"))
    campaign_id, _ = world.campaign()
    items = world.items(campaign_id)
    api.add_manual_contact(items[D].item_id, request(**CONTACT))
    assert db.get_prospect(world.conn, "other.example").contact_email is None
    assert world.items(campaign_id)["other.example"].to_email is None
    assert world.items(campaign_id)[D].to_email == "jordan@acme.example"


# --- a refresh from Research never erases what a person typed ------------------------------------------

def test_a_reimport_keeps_the_manual_contact_and_the_recipient(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT, subject="ML hiring at Acme", body=WRITTEN))
    world.importing(detail())                                                  # Research still has nobody
    got = world.items(campaign_id)[D]
    assert got.to_email == "jordan@acme.example" and got.stage == "needs_review"
    assert (got.subject, got.body) == ("ML hiring at Acme", WRITTEN)
    prospect = db.get_prospect(world.conn, D)
    assert prospect.contact_email == "jordan@acme.example"
    assert len(manual_contact.manual_contacts(prospect)) == 1
    assert len(db.list_items(world.conn)) == 1


def test_a_contact_research_finds_later_does_not_replace_the_one_the_person_chose(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    world.importing(detail(person("pat@acme.example", position="Senior Recruiter")))
    got = world.items(campaign_id)[D]
    assert got.to_email == "jordan@acme.example"                               # the person's choice stands
    offered = {c["email"]: c for c in api.item_contacts(item.item_id)["contacts"]}
    assert set(offered) == {"jordan@acme.example", "pat@acme.example"}
    assert offered["pat@acme.example"]["send_ready"] is True and offered["jordan@acme.example"]["send_ready"] is False


def test_hunters_own_verdict_wins_if_it_later_confirms_the_same_address(world):
    campaign_id, item = _no_contact_item(world)
    api.add_manual_contact(item.item_id, request(**CONTACT))
    world.importing(detail(person("jordan@acme.example", verification="valid", position="Head of Talent")))
    assert recipients.status(db.get_prospect(world.conn, D)) == recipients.VALID


# --- recovery: companies Research already holds, no second research run -----------------------------------

def test_existing_qualified_companies_without_contacts_join_the_existing_campaign_untouched(world):
    """The production shape: a campaign already exists for the run with companies that had contacts; two qualified
    companies Research holds (scored, tiered, selected) were left out for want of an address. Importing the run
    again and adding them brings them in; nothing existing changes and nothing is duplicated or sent."""
    callrail, fullstory = "callrail.example", "fullstory.example"
    world.importing(detail(person("pat@acme.example")))
    campaign_id, _ = world.campaign()
    before = world.items(campaign_id)[D]
    before_events = [e.event_id for e in db.list_events(world.conn, before.item_id)]

    world.importing(detail(person("pat@acme.example")),
                    detail(domain=callrail, name="CallRail"), detail(domain=fullstory, name="Fullstory"))
    Research.calls.clear()
    again = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-1", campaign_id=campaign_id))

    items = world.items(campaign_id)
    assert set(items) == {D, callrail, fullstory} and again["item_count"] == 3
    assert {d for d in items if items[d].stage == "needs_review" and items[d].to_email is None} == {callrail, fullstory}
    assert items[D] == before                                                  # the existing item is untouched
    assert [e.event_id for e in db.list_events(world.conn, before.item_id)] == before_events
    assert len(db.list_campaigns(world.conn)) == 1 and world.sent == []
    for domain in (callrail, fullstory):
        prospect = db.get_prospect(world.conn, domain)
        assert (prospect.tier, prospect.score, prospect.research_run_id) == ("B", 68.6, "run-1")
    # a second time adds nothing (duplicate protection)
    assert api.create_campaign(api.CampaignCreateRequest(
        research_run_id="run-1", campaign_id=campaign_id))["item_count"] == 3
    assert len(db.list_items(world.conn)) == 3


def test_each_recovered_company_takes_its_own_contact_and_email(world):
    callrail, fullstory = "callrail.example", "fullstory.example"
    world.importing(detail(domain=callrail, name="CallRail"), detail(domain=fullstory, name="Fullstory"))
    campaign_id, _ = world.campaign()
    items = world.items(campaign_id)
    api.add_manual_contact(items[callrail].item_id, request(
        name="Jaly Example", position="VP of Talent & Culture", email="jaly@callrail.example", subject="Hi CallRail", body=WRITTEN))
    api.add_manual_contact(items[fullstory].item_id, request(
        name="Randi Example", position="Head of Talent", email="randi@fullstory.example"))
    got = world.items(campaign_id)
    assert got[callrail].to_email == "jaly@callrail.example" and got[fullstory].to_email == "randi@fullstory.example"
    assert got[callrail].subject == "Hi CallRail"
    assert {i.stage for i in got.values()} == {"needs_review"} and world.sent == []


def test_the_lack_of_a_contact_alone_never_makes_research_hold_a_company_back(world):
    """What Research says for a selected company with nobody to write to: handed over, with a note, not held."""
    imported, excluded = world.importing(detail(handoff=READY_NOTE))
    assert len(imported) == 1 and excluded == []
    not_ready = {"ready": False, "advanced": False, "reasons": [{"code": "disqualified", "detail": "x"}], "advisories": []}
    imported, excluded = world.importing(detail(domain="held.example", handoff=not_ready))
    assert imported == [] and [e["domain"] for e in excluded] == ["held.example"]   # other holds still apply


# --- the company's contact manager -------------------------------------------------------------------------

def _hunter(email, *, verification="valid", position="Senior Recruiter", first="Pat", last="Lee"):
    return {"email": email, "first_name": first, "last_name": last, "position": position, "verification": verification,
            "source": "hunter"}


def test_a_typed_contact_keeps_where_it_came_from_and_the_notes(world):
    world.importing(detail())
    api.add_prospect_contact(D, api.CompanyContactRequest(
        **CONTACT, source_detail="callrail.com/about, 18 Dec", notes="Prefers a short note; reports to the COO."))
    view = api.prospect_contacts(D)
    [row] = view["contacts"]
    assert row["manual"] is True and row["source"] == "manual" and row["verification"] is None
    assert row["source_detail"] == "callrail.com/about, 18 Dec" and row["notes"].startswith("Prefers a short note")
    assert row["send_ready"] is False and row["added_by"] == "user" and row["added_at"]


def test_the_manager_lists_discovered_and_typed_contacts_with_their_verification(world):
    world.importing(detail(_hunter("pat@acme.example"), _hunter("sam@acme.example", verification="accept_all")))
    api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT))
    view = api.prospect_contacts(D)
    by = {c["email"]: c for c in view["contacts"]}
    assert set(by) == {"pat@acme.example", "sam@acme.example", "jordan@acme.example"}
    assert (by["pat@acme.example"]["manual"], by["pat@acme.example"]["send_ready"]) == (False, True)
    assert by["sam@acme.example"]["verification"] == "accept_all" and by["jordan@acme.example"]["manual"] is True
    assert view["default_email"] == "pat@acme.example" and by["pat@acme.example"]["default"] is True


@pytest.mark.parametrize("again", ["jordan@acme.example", "JORDAN@Acme.example", " jordan@acme.example "])
def test_the_same_address_is_never_held_twice(world, again):
    world.importing(detail())
    api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT))
    out = api.add_prospect_contact(D, api.CompanyContactRequest(**{**CONTACT, "email": again, "notes": "second time"}))
    assert out["added"] is False and out["duplicate_of"] == "manual"
    contacts = api.prospect_contacts(D)["contacts"]
    assert len(contacts) == 1 and contacts[0]["notes"] == "second time"          # only what was new is refreshed


def test_an_address_research_already_holds_is_left_exactly_as_research_has_it(world):
    world.importing(detail(_hunter("pat@acme.example")))
    out = api.add_prospect_contact(D, api.CompanyContactRequest(
        name="Someone Else", position="Intern", email="PAT@acme.example", notes="mine"))
    assert out["added"] is False and out["duplicate_of"] == "research"
    [row] = api.prospect_contacts(D)["contacts"]
    assert row["verification"] == "valid" and row["position"] == "Senior Recruiter" and row["manual"] is False
    assert manual_contact.manual_contacts(db.get_prospect(world.conn, D)) == []


def test_the_same_linkedin_profile_under_another_address_is_flagged(world):
    world.importing(detail())
    api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT))
    out = api.add_prospect_contact(D, api.CompanyContactRequest(
        **{**CONTACT, "email": "j.rivera@acme.example", "linkedin_url": CONTACT["linkedin_url"] + "/"}))
    assert out["added"] is True and out["similar_to"] == "jordan@acme.example"      # allowed, but said


def test_a_company_contact_changes_no_campaign_and_approves_nothing(world):
    campaign_id, item = _no_contact_item(world)
    before = db.get_item(world.conn, item.item_id)
    api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT))
    assert db.get_item(world.conn, item.item_id) == before and db.get_prospect(world.conn, D).contact_email is None
    assert world.sent == []


def test_a_company_contact_can_become_the_default_the_prospects_page_shows(world):
    campaign_id, item = _no_contact_item(world)
    out = api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT, make_default=True))
    assert out["default"] is True
    [row] = api.list_prospects(run_id="run-1")
    assert row["contact_email"] == "jordan@acme.example" and row["contact_name"] == "Jordan Rivera"
    assert row["contact_position"] == "Head of Talent"
    # the item had no recipient of its own and never got one by this: still contact needed, never approved
    assert db.get_item(world.conn, item.item_id).to_email is None and db.get_item(world.conn, item.item_id).stage == "needs_review"


def test_the_default_can_be_changed_to_any_usable_contact_and_nothing_else(world):
    world.importing(detail(_hunter("pat@acme.example", position="Head of Talent Acquisition"),
                           _hunter("sam@acme.example", position="Recruiting Manager")))
    api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT))
    out = api.set_prospect_default_contact(D, api.DefaultContactRequest(email="jordan@acme.example"))
    assert out["changed"] is True and out["previous_default"] == "pat@acme.example"
    assert db.get_prospect(world.conn, D).contact_email == "jordan@acme.example"
    assert api.set_prospect_default_contact(D, api.DefaultContactRequest(email="JORDAN@acme.example"))["changed"] is False
    with pytest.raises(HTTPException) as err:
        api.set_prospect_default_contact(D, api.DefaultContactRequest(email="stranger@elsewhere.example"))
    assert err.value.status_code == 400
    world.importing(detail(_hunter("pat@acme.example", position="Head of Talent Acquisition"),
                           _hunter("sam@acme.example", position="Recruiting Manager")))
    assert db.get_prospect(world.conn, D).contact_email == "jordan@acme.example"       # a re-import keeps the choice


def test_an_invalid_address_cannot_be_the_default(world):
    world.importing(detail(_hunter("pat@acme.example"), _hunter("dead@acme.example", verification="invalid")))
    with pytest.raises(HTTPException) as err:
        api.set_prospect_default_contact(D, api.DefaultContactRequest(email="dead@acme.example"))
    assert err.value.status_code == 400


# --- campaign recipients are independent of each other and of the company default --------------------------------

def _second_campaign_item(world, *, to_email, stage="pending", campaign="c2"):
    from outreach.models import Campaign
    db.create_campaign(world.conn, Campaign(campaign_id=campaign, research_run_id="run-1", name="Another campaign"))
    item = OutreachItem(item_id=f"i-{campaign}", campaign_id=campaign, research_domain=D, stage=stage, to_email=to_email,
                        subject="Subject", body="Hi Pat,\n\nBody", personalized_from="pain_summary")
    db.create_item(world.conn, item)
    return item


def _two_campaign_world(world):
    """The company has two people; campaign 1 writes to Pat, a second campaign's item (a leftover that was never
    sent) also writes to Pat."""
    world.importing(detail(_hunter("pat@acme.example", position="Head of Talent Acquisition"),
                           _hunter("sam@acme.example", position="Recruiting Manager", first="Sam", last="Park")))
    campaign_id, _ = world.campaign()
    first = world.items(campaign_id)[D]
    assert first.to_email == "pat@acme.example"                                           # the best-ranked person
    other = _second_campaign_item(world, to_email="pat@acme.example")
    return campaign_id, first, other


def test_choosing_a_recipient_in_one_campaign_never_changes_another_campaigns_recipient(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    assert db.get_item(world.conn, first.item_id).to_email == "sam@acme.example"
    assert db.get_item(world.conn, other.item_id).to_email == "pat@acme.example"          # untouched
    assert db.get_prospect(world.conn, D).contact_email == "sam@acme.example"             # the company default follows
    [row] = api.campaign_items("c2")
    assert row["recipient"] == "pat@acme.example" and row["stage"] == "pending" and row["send_blocked"] is False
    assert row["hold_reasons"] == [] and row["recipient_status"] == "valid"               # not held as "recipient changed"
    [mine] = api.campaign_items(campaign_id)
    assert mine["recipient"] == "sam@acme.example" and mine["stage"] == "needs_review"


def test_the_other_campaign_still_sends_to_its_own_recipient_after_the_default_moved(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    pipeline.send_campaign(world.conn, load_config(), "c2")
    assert world.sent == ["pat@acme.example"]                                              # not to Sam


def test_a_typed_contact_chosen_in_one_campaign_does_not_touch_another(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.add_manual_contact(first.item_id, request(**CONTACT, select=True))
    assert db.get_item(world.conn, first.item_id).to_email == "jordan@acme.example"
    assert db.get_item(world.conn, other.item_id).to_email == "pat@acme.example"
    assert db.get_prospect(world.conn, D).contact_email == "jordan@acme.example"
    pipeline.send_campaign(world.conn, load_config(), "c2")
    assert world.sent == ["pat@acme.example"]


def test_a_reimport_keeps_every_campaigns_own_recipient(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    world.importing(detail(_hunter("pat@acme.example", position="Head of Talent Acquisition"),
                           _hunter("sam@acme.example", position="Recruiting Manager", first="Sam", last="Park")))
    assert db.get_item(world.conn, first.item_id).to_email == "sam@acme.example"
    assert db.get_item(world.conn, other.item_id).to_email == "pat@acme.example"
    assert db.get_item(world.conn, other.item_id).stage == "pending"


def test_a_reimport_that_loses_one_campaigns_person_moves_only_that_campaign(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    world.importing(detail(_hunter("pat@acme.example")))                                    # Sam is no longer known
    assert db.get_item(world.conn, other.item_id).to_email == "pat@acme.example"
    assert db.get_item(world.conn, other.item_id).stage == "pending"
    assert db.get_item(world.conn, first.item_id).to_email != "sam@acme.example"            # followed the default


def test_an_item_with_no_recipient_follows_the_company_default_but_is_never_given_one(world):
    campaign_id, item = _no_contact_item(world)
    api.add_prospect_contact(D, api.CompanyContactRequest(**CONTACT, make_default=True))
    [row] = api.campaign_items(campaign_id)
    assert row["recipient"] == "jordan@acme.example" and row["stage"] == "needs_review"
    assert db.get_item(world.conn, item.item_id).to_email is None                          # nothing was written to it
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == []


def test_previous_contacts_and_choices_are_never_lost(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    api.add_manual_contact(first.item_id, request(**CONTACT, select=True))
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="pat@acme.example"))
    view = api.item_contacts(first.item_id)
    assert {c["email"] for c in view["contacts"]} == {"pat@acme.example", "sam@acme.example", "jordan@acme.example"}
    kinds = [h["kind"] for h in view["history"]]
    assert kinds.count("recipient_changed") == 3 and "contact_added" in kinds
    assert {h.get("previous_email") for h in view["history"]} >= {"pat@acme.example", "sam@acme.example"}
    world.importing(detail(_hunter("pat@acme.example", position="Head of Talent Acquisition"),
                           _hunter("sam@acme.example", position="Recruiting Manager", first="Sam", last="Park")))
    again = api.prospect_contacts(D)
    assert len(again["history"]) == len(view["history"])                                   # a re-import kept the record
    assert "jordan@acme.example" in {c["email"] for c in again["contacts"]}
    events = [e.event_type for e in db.list_events(world.conn, first.item_id)]
    assert events.count("recipient_change") == 3                                           # and the item's audit trail


def test_the_manager_for_an_item_says_who_that_campaign_writes_to(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    mine = api.prospect_contacts(D, item_id=first.item_id)
    theirs = api.prospect_contacts(D, item_id=other.item_id)
    assert (mine["current_email"], theirs["current_email"]) == ("sam@acme.example", "pat@acme.example")
    assert mine["default_email"] == theirs["default_email"] == "sam@acme.example"
    assert mine["can_change"] and theirs["can_change"]
    with pytest.raises(HTTPException) as err:
        api.prospect_contacts("other.example", item_id=first.item_id)
    assert err.value.status_code == 404


def test_choosing_a_contact_never_approves_or_sends(world):
    campaign_id, first, other = _two_campaign_world(world)
    api.change_item_recipient(first.item_id, api.RecipientRequest(email="sam@acme.example"))
    assert db.get_item(world.conn, first.item_id).stage == "needs_review"
    pipeline.send_campaign(world.conn, load_config(), campaign_id)
    assert world.sent == []
