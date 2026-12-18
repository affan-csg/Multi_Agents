"""The recipient rules: who is chosen, what an address allows, and that approval, redrafting and
re-import keep an item's recipient true. Invented data, no network, nothing really sent."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from outreach import api, db, ingest, pipeline, recipients
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem
from outreach.personalize import DraftedMessage
from outreach.research_client import ResearchClient

PERSONAL = DraftedMessage(subject="Hi", body="body", personalized_from="pain_summary")
GENERIC = DraftedMessage(subject="Hi", body="body", personalized_from="template_only")
D = "acme.example"
STAMP = {"ready": True, "reasons": [], "advanced": True, "review_required": False, "advisories": []}


def person(email, *, seniority=None, position="", department=None, verification="valid", confidence=80):
    return {"email": email, "seniority": seniority, "position": position, "department": department,
            "verification": verification, "confidence": confidence}


def pick(*people):
    return recipients.best_contact(people).get("email")


# --- choosing the one recipient ------------------------------------------------

def test_recruiting_relevance_comes_before_generic_seniority():
    """A recruiter is the right person for a recruiting partnership; a VP of Sales is merely senior."""
    assert pick(person("recruiter@a.co", position="Recruiter"),
                person("vp@a.co", seniority="executive", position="VP Sales")) == "recruiter@a.co"


def test_among_seniors_hiring_then_engineering_then_leadership_then_others():
    people = [
        person("sales@a.co", seniority="executive", position="VP Sales", confidence=99),
        person("ceo@a.co", seniority="executive", position="Chief Executive Officer"),
        person("eng@a.co", seniority="senior", position="Director of Engineering"),
        person("talent@a.co", seniority="senior", position="Head of Talent Acquisition"),
    ]
    assert [recipients.best_contact(people[:n])["email"] for n in (1, 2, 3, 4)] == [
        "sales@a.co", "ceo@a.co", "eng@a.co", "talent@a.co"]


def test_without_any_senior_the_most_relevant_person_with_an_email_is_used():
    assert pick(person("a@a.co", position="Designer"), person("eng@a.co", position="Software Engineer"),
                person("hr@a.co", position="HR Coordinator")) == "hr@a.co"


def test_words_are_matched_whole():
    assert recipients.relevance({"position": "Director of Sales"}) == 0      # not "cto"
    assert recipients.relevance({"position": "Threat Analyst"}) == 0         # not "hr"
    assert recipients.relevance({"position": "CTO"}) == 2
    assert recipients.relevance({"department": "hr"}) == 3


def test_invalid_and_missing_addresses_are_never_chosen():
    assert pick(person("dead@a.co", seniority="executive", position="CHRO", verification="invalid"),
                person(None, seniority="executive", position="CHRO"),
                person("temp@a.co", verification="disposable"),
                person("junior@a.co", verification="accept_all")) == "junior@a.co"
    assert pick(person("dead@a.co", verification="invalid"), person("")) is None


def test_a_confirmed_address_wins_between_equals():
    assert pick(person("maybe@a.co", seniority="senior", verification="accept_all", confidence=99),
                person("sure@a.co", seniority="senior", confidence=60)) == "sure@a.co"


# --- helpers ---------------------------------------------------------------------

def detail(*people, domain=D, handoff=STAMP, blocked=None):
    return {"company": {"domain": domain, "name": "Acme"}, "score": {"tier": "A", "score": 80},
            "qualification": {"pain_summary": "hiring"}, "postings": [], "contacts": list(people),
            "handoff": handoff, **({"handoff_blocked": blocked} if blocked else {})}


# What Research says for a selected company it has no address for: handed over all the same, with a note.
NO_CONTACT = {"ready": True, "advanced": True, "reasons": [], "review_required": False,
              "advisories": [{"code": "no_contact_email", "detail": "none"}]}


class Research(ResearchClient):
    """The client's real filtering over one canned company."""

    answer: dict = {}

    def __init__(self, cfg=None):
        pass

    def close(self):
        pass

    def advancement(self, run_id):
        return {"recorded": True, "domains": [D]}

    def companies(self, run_id, **kwargs):
        return [{"domain": D, "tier": "A", "score": 80}]

    def company_detail(self, run_id, domain):
        return type(self).answer


@pytest.fixture
def world(conn, monkeypatch):
    sent: list = []
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(ingest, "ResearchClient", Research)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: PERSONAL)
    monkeypatch.setattr(api.personalize, "draft_message", lambda cfg, p, **k: PERSONAL)
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k["to_email"]))
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)

    def imports(answer):
        Research.answer = answer
        return ingest.import_prospects(conn, load_config(), "run-1")

    def campaign():
        made, _ = ingest.create_campaign_from_prospects(conn, load_config(), research_run_id="run-1")
        [item] = db.list_items(conn, campaign_id=made.campaign_id)
        return item

    def current(item):
        return db.get_item(conn, item.item_id)

    return SimpleNamespace(conn=conn, sent=sent, imports=imports, campaign=campaign, current=current)


# --- what an address allows -------------------------------------------------------

@pytest.mark.parametrize("verification", ["valid", "accept_all", "unknown", "webmail", None])
def test_every_new_item_starts_in_review_whatever_the_address(world, verification):
    """Even a Hunter-verified address with a personalized draft waits for a person: only an approval moves it."""
    world.imports(detail(person("p@acme.example", verification=verification)))
    item = world.campaign()
    assert item.stage == "needs_review" and item.to_email == "p@acme.example"
    assert world.sent == []
    pipeline.send_campaign(world.conn, load_config(), item.campaign_id)
    assert world.sent == [] and world.current(item).stage == "needs_review"      # nothing to send until approved


@pytest.mark.parametrize("people", [
    [], [person("dead@acme.example", verification="invalid")], [person("not-an-address")],
])
def test_no_usable_address_means_a_prospect_and_a_held_item_that_can_never_be_approved_or_sent(world, people):
    imported, excluded = world.imports(detail(*people, handoff=NO_CONTACT))
    assert [p.research_domain for p in imported] == [D] and excluded == []
    assert db.get_prospect(world.conn, D).contact_email is None
    item = world.campaign()                                  # prepared, not left out
    assert item.stage == "needs_review" and item.to_email is None
    with pytest.raises(HTTPException):
        api.approve_item(item.item_id)
    pipeline.send_campaign(world.conn, load_config(), item.campaign_id)
    assert world.sent == [] and world.current(item).stage == "needs_review"


def test_once_a_contact_is_found_the_company_goes_through(world):
    world.imports(detail(handoff=NO_CONTACT))
    world.imports(detail(person("p@acme.example")))
    item = world.campaign()
    assert item.stage == "needs_review"                       # the address is verified; a person still approves
    api.approve_item(item.item_id)
    assert world.current(item).stage == "pending"


# --- the reproduced bugs ------------------------------------------------------------

def legacy_item(world, *, stage="needs_review", to_email=None, contact="p@acme.example",
                verification="valid", personalized_from="template_only"):
    """An item as the old code could leave it, beside a cached prospect."""
    db.create_campaign(world.conn, Campaign(campaign_id="c1", research_run_id="run-1"))
    people = [person(contact, verification=verification)] if contact else []
    db.upsert_prospect(world.conn, ImportedProspect(
        research_domain=D, research_run_id="run-1", tier="A", contact_email=contact,
        raw_prospect={"handoff": STAMP, "contacts": people}))
    item = OutreachItem(item_id="i1", campaign_id="c1", research_domain=D, stage=stage, to_email=to_email,
                        subject="s", body="b", personalized_from=personalized_from)
    db.create_item(world.conn, item)
    return item


def test_approval_writes_the_address_onto_the_item(world):
    item = legacy_item(world)
    assert api.approve_item(item.item_id) == {"status": "ok"}
    got = world.current(item)
    assert got.stage == "pending" and got.to_email == "p@acme.example"


def test_approval_of_a_changed_recipient_shows_it_first(world):
    item = legacy_item(world, to_email="old@acme.example")
    with pytest.raises(HTTPException) as err:
        api.approve_item(item.item_id)
    assert err.value.status_code == 409 and "p@acme.example" in err.value.detail
    assert world.current(item).stage == "needs_review" and world.current(item).to_email == "p@acme.example"
    api.approve_item(item.item_id)
    assert world.current(item).stage == "pending"


@pytest.mark.parametrize("contact, verification", [(None, None), ("p@acme.example", "invalid")])
def test_nothing_without_a_usable_address_can_be_approved(world, contact, verification):
    item = legacy_item(world, contact=contact, verification=verification, to_email="p@acme.example")
    with pytest.raises(HTTPException) as err:
        api.approve_item(item.item_id)
    assert err.value.status_code == 400 and world.current(item).stage == "needs_review"


@pytest.mark.parametrize("redraft", [
    lambda item: api.redraft_item(item.item_id), lambda item: api.redraft_generic_items("c1"),
])
def test_both_redrafts_write_the_address_but_never_promote(world, redraft):
    item = legacy_item(world)
    redraft(item)
    got = world.current(item)
    assert got.stage == "needs_review" and got.to_email == "p@acme.example"   # only a person's approval moves it


@pytest.mark.parametrize("redraft", [
    lambda item: api.redraft_item(item.item_id), lambda item: api.redraft_generic_items("c1"),
])
def test_neither_redraft_promotes_an_unverified_address(world, redraft):
    item = legacy_item(world, verification="accept_all")
    redraft(item)
    got = world.current(item)
    assert got.stage == "needs_review" and got.to_email == "p@acme.example"


@pytest.mark.parametrize("redraft", [
    lambda item: api.redraft_item(item.item_id), lambda item: api.redraft_generic_items("c1"),
])
def test_a_redraft_demotes_a_pending_item_with_nobody_to_write_to(world, redraft):
    item = legacy_item(world, stage="pending", to_email="p@acme.example", contact=None)
    redraft(item)
    got = world.current(item)
    assert got.stage == "needs_review" and got.to_email is None


# --- re-import ------------------------------------------------------------------------

@pytest.fixture
def pending(world):
    world.imports(detail(person("p@acme.example", seniority="senior")))
    item = world.campaign()
    assert item.stage == "needs_review"                       # a new item always waits for a person ...
    api.approve_item(item.item_id)                            # ... whose approval is what makes it pending
    assert world.current(item).stage == "pending"
    return world.current(item)


@pytest.mark.parametrize("answer", [
    detail(handoff=NO_CONTACT),                                                       # Research: needs a contact
    detail(person("p@acme.example", verification="invalid"), handoff=NO_CONTACT),     # now known to be dead
])
def test_a_reimport_without_the_address_makes_the_item_unsendable(world, pending, answer):
    world.imports(answer)
    got = world.current(pending)
    assert got.stage == "needs_review" and got.to_email is None
    assert db.get_prospect(world.conn, D).contact_email is None
    with pytest.raises(HTTPException):
        api.approve_item(pending.item_id)
    pipeline.send_campaign(world.conn, load_config(), pending.campaign_id)
    assert world.sent == []


def test_a_replaced_address_goes_back_to_review_with_the_new_one(world, pending):
    world.imports(detail(person("new@acme.example")))
    got = world.current(pending)
    assert got.stage == "needs_review" and got.to_email == "new@acme.example"
    api.approve_item(pending.item_id)
    pipeline.send_campaign(world.conn, load_config(), pending.campaign_id)
    assert world.sent == ["new@acme.example"]


def test_a_reimport_never_swaps_a_recipient_that_is_still_there(world, pending):
    better = person("chro@acme.example", seniority="executive", position="CHRO")
    world.imports(detail(person("p@acme.example", seniority="senior"), better))
    got = world.current(pending)
    assert got.stage == "pending" and got.to_email == "p@acme.example"
    assert db.get_prospect(world.conn, D).contact_email == "p@acme.example"


def test_an_address_no_longer_confirmed_waits_for_a_person(world, pending):
    world.imports(detail(person("p@acme.example", verification="accept_all")))
    assert world.current(pending).stage == "needs_review"
    api.approve_item(pending.item_id)
    world.imports(detail(person("p@acme.example", verification="accept_all")))   # nothing changed since approval
    assert world.current(pending).stage == "pending"


def test_contacts_held_back_by_research_are_not_taken_for_missing(world, pending):
    held = {"ready": False, "advanced": False, "advisories": [],
            "reasons": [{"code": "selection_unreadable", "detail": "try again"}]}
    world.imports(detail(handoff=held, blocked={"contacts_withheld": 1}))
    got = world.current(pending)
    assert got.stage == "pending" and got.to_email == "p@acme.example"


def test_a_sent_item_is_never_touched(world, pending):
    pipeline.send_campaign(world.conn, load_config(), pending.campaign_id)
    before = world.current(pending)
    world.imports(detail(handoff=NO_CONTACT))
    after = world.current(pending)
    assert (after.stage, after.to_email) == (before.stage, before.to_email) == ("sent", "p@acme.example")


# --- what the board is told -----------------------------------------------------------

def test_the_board_gets_the_real_reasons_and_the_recipient(world):
    legacy_item(world, contact=None, personalized_from="pain_summary")
    [row] = api.campaign_items("c1")
    assert row["recipient_status"] == "missing" and row["hold_reasons"] == ["needs_contact"]
    assert row["recipient"] is None


@pytest.mark.parametrize("verification, weak, draft, reasons", [
    ("accept_all", False, "pain_summary", ["accept_all_recipient"]),
    ("unknown", False, "pain_summary", ["unknown_recipient"]),
    (None, False, "pain_summary", ["unknown_recipient"]),
    ("valid", True, "pain_summary", ["weak_research"]),
    ("valid", False, "template_only", ["generic_draft"]),
    ("valid", False, "pain_summary", ["awaiting_approval"]),
])
def test_each_hold_is_named(world, verification, weak, draft, reasons):
    legacy_item(world, verification=verification, personalized_from=draft, to_email="p@acme.example")
    if weak:
        cached = db.get_prospect(world.conn, D)
        cached.raw_prospect["handoff"] = {**STAMP, "review_required": True}
        db.upsert_prospect(world.conn, cached)
    [row] = api.campaign_items("c1")
    assert row["hold_reasons"] == reasons and row["recipient"] == "p@acme.example"


# --- a contact found after the campaign was made ------------------------------------------

def _two_company_world(world, answers):
    class Two(Research):
        def advancement(self, run_id):
            return {"recorded": True, "domains": list(answers)}

        def companies(self, run_id, **kwargs):
            return [{"domain": d, "tier": "A", "score": 80} for d in answers]

        def company_detail(self, run_id, domain):
            return answers[domain]

    ingest.ResearchClient = Two                     # `world` restores it


def test_a_company_that_reaches_the_run_later_joins_the_existing_campaign_without_a_contact(world):
    """The recovery path for a company that was left out before: it is imported and added to the run's existing
    campaign with no contact, in Manual Review. Adding it drafts the newcomer only; the existing item is
    untouched, nothing is duplicated and nothing is sent."""
    answers = {D: detail(person("p@acme.example"))}
    _two_company_world(world, answers)
    ingest.import_prospects(world.conn, load_config(), "run-1")
    first = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-1"))
    campaign_id = first["campaign"]["campaign_id"]
    [before] = db.list_items(world.conn, campaign_id=campaign_id)

    answers["late.example"] = detail(domain="late.example", handoff=NO_CONTACT)       # qualified, no address
    ingest.import_prospects(world.conn, load_config(), "run-1")
    again = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-1", campaign_id=campaign_id))

    items = {i.research_domain: i for i in db.list_items(world.conn, campaign_id=campaign_id)}
    assert again["item_count"] == 2 and set(items) == {D, "late.example"}
    assert again["awaiting_contact"] == [{"domain": "late.example"}] and again["excluded_no_contact"] == []
    assert items["late.example"].stage == "needs_review" and items["late.example"].to_email is None
    assert items[D] == before and len(db.list_campaigns(world.conn)) == 1 and world.sent == []
    # asking again adds nothing
    assert api.create_campaign(api.CampaignCreateRequest(
        research_run_id="run-1", campaign_id=campaign_id))["item_count"] == 2


def test_a_contact_found_after_the_item_exists_is_put_on_it_and_still_needs_a_person(world):
    """Contact discovery finds an address later: the existing item follows it, stays in Manual Review and adds no
    duplicate."""
    answers = {D: detail(handoff=NO_CONTACT)}
    _two_company_world(world, answers)
    ingest.import_prospects(world.conn, load_config(), "run-1")
    campaign_id = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-1"))["campaign"]["campaign_id"]
    [before] = db.list_items(world.conn, campaign_id=campaign_id)
    assert before.to_email is None

    answers[D] = detail(person("found@acme.example"))
    ingest.import_prospects(world.conn, load_config(), "run-1")
    [after] = db.list_items(world.conn, campaign_id=campaign_id)
    assert after.item_id == before.item_id and after.to_email == "found@acme.example"
    assert after.stage == "needs_review" and world.sent == []        # a person still approves it


def test_a_reimport_keeps_the_run_and_company_association_and_adds_no_item(world):
    world.imports(detail(person("p@acme.example")))
    item = world.campaign()
    world.imports(detail(person("p@acme.example"), person("boss@acme.example", seniority="executive")))
    assert [(p.research_domain, p.research_run_id) for p in db.list_prospects(world.conn)] == [(D, "run-1")]
    assert [i.item_id for i in db.list_items(world.conn)] == [item.item_id]
    assert world.current(item).to_email == "p@acme.example"          # not swapped for the newer senior
    assert db.get_campaign(world.conn, item.campaign_id).research_run_id == "run-1"
