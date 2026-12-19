"""A Tier C card made before any contact was known is brought up to date when Research finds one.

A company with no contact gets its card in Manual Review ("Contact needed", draft opening "Hi there,"). When Research
later stores contacts (qualification + Hunter), importing the company again must reach that card -- and only that
card -- the way it already does for a Tier A/B card: the best-ranked suitable contact becomes its recipient, the code-
added salutation names the person, and everything else stays: the stage (never approved, never pending, never sent),
the draft text, a person's own choice of recipient, other campaigns' cards (sent ones included), the contact history.
No suitable contact leaves the card in Manual Review with the reason it already shows. Invented data; nothing is sent.
"""

from __future__ import annotations

import pytest

from outreach import api, db, draft_review, recipients
from test_manual_contact import D, _hunter, _no_contact_item, _second_campaign_item, detail, person, request, world  # noqa: F401


def tier_c(*people, **kw):
    answer = detail(*people, **kw)
    answer["score"] = {"tier": "C", "score": 41.2}
    return answer


def _card(world, **kw):
    """A Tier C company imported with no contact, and its card in a campaign."""
    world.importing(tier_c())
    campaign_id, _ = world.campaign()
    return campaign_id, world.items(campaign_id)[D]


def _events(world, item, kind):
    return [e for e in db.list_events(world.conn, item.item_id) if e.event_type == kind]


def test_a_tier_c_card_with_no_contact_waits_in_manual_review_as_contact_needed(world):
    campaign_id, item = _card(world)
    [row] = api.campaign_items(campaign_id)
    assert (item.stage, item.to_email) == ("needs_review", None)
    assert "needs_contact" in row["hold_reasons"] and row["recipient"] is None
    assert db.get_prospect(world.conn, D).tier == "C"


def test_the_contact_research_finds_becomes_the_cards_recipient_and_the_greeting_names_the_person(world):
    campaign_id, item = _card(world)
    assert item.body.startswith("Hi there,")

    world.importing(tier_c(_hunter("pat@acme.example", position="Head of Talent Acquisition")))

    got = db.get_item(world.conn, item.item_id)
    assert got.to_email == "pat@acme.example"
    assert got.stage == "needs_review"                                       # never approved, never pending
    assert got.body.startswith("Hi Pat,") and got.body[len("Hi Pat,"):] == item.body[len("Hi there,"):]   # only the salutation
    assert got.subject == item.subject
    [event] = _events(world, item, "greeting_updated")
    assert event.detail["previous_body"] == item.body and event.detail["recipient"] == "pat@acme.example"
    [row] = api.campaign_items(campaign_id)
    assert row["recipient"] == "pat@acme.example" and row["stage"] == "needs_review"
    assert "needs_contact" not in row["hold_reasons"]
    assert world.sent == []                                                  # nothing was sent


def test_with_several_suitable_contacts_the_existing_ranking_picks_the_recipient(world):
    campaign_id, item = _card(world)

    world.importing(tier_c(
        _hunter("sam@acme.example", position="Recruiting Manager", first="Sam", last="Park"),
        _hunter("pat@acme.example", position="Head of Talent Acquisition"),
        _hunter("kim@acme.example", position="Benefits Manager", first="Kim", last="Ng")))

    got = db.get_item(world.conn, item.item_id)
    assert got.to_email == "pat@acme.example"                                # suitable first, then relevance
    assert got.body.startswith("Hi Pat,")
    assert {c["email"] for c in recipients.known_contacts(db.get_prospect(world.conn, D))} == {
        "sam@acme.example", "pat@acme.example", "kim@acme.example"}          # the others are kept, never deleted


def test_a_contact_hunter_did_not_confirm_is_the_recipient_but_a_person_must_approve_it(world):
    campaign_id, item = _card(world)

    world.importing(tier_c(_hunter("pat@acme.example", verification="accept_all", position="Head of Talent Acquisition")))

    [row] = api.campaign_items(campaign_id)
    assert row["recipient"] == "pat@acme.example" and row["stage"] == "needs_review"
    assert row["recipient_status"] != "valid" and "accept_all_recipient" in row["hold_reasons"]
    assert world.sent == []


def test_only_an_unsuitable_contact_leaves_the_card_held_with_the_reason_it_already_shows(world):
    campaign_id, item = _card(world)

    world.importing(tier_c(_hunter("kim@acme.example", position="Benefits Manager", first="Kim", last="Ng")))

    [row] = api.campaign_items(campaign_id)
    assert row["stage"] == "needs_review" and "unsuitable_recipient" in row["hold_reasons"]
    assert world.sent == []


def test_no_contact_found_leaves_the_card_exactly_as_it_was(world):
    campaign_id, item = _card(world)

    world.importing(tier_c())                                                # Research looked and has nobody

    assert db.get_item(world.conn, item.item_id) == item
    [row] = api.campaign_items(campaign_id)
    assert "needs_contact" in row["hold_reasons"] and _events(world, item, "greeting_updated") == []


def test_a_recipient_a_person_chose_is_never_replaced(world):
    campaign_id, item = _card(world)
    api.add_manual_contact(item.item_id, request(name="Jordan Rivera", position="Head of Talent",
                                                 email="jordan@acme.example"))
    before = db.get_item(world.conn, item.item_id)
    assert before.to_email == "jordan@acme.example"

    world.importing(tier_c(_hunter("pat@acme.example", position="Head of Talent Acquisition")))

    got = db.get_item(world.conn, item.item_id)
    assert got.to_email == "jordan@acme.example" and got.body == before.body            # still the person's choice
    assert "jordan@acme.example" in {c["email"] for c in recipients.known_contacts(db.get_prospect(world.conn, D))}
    assert _events(world, item, "greeting_updated") == []


def test_a_draft_a_person_edited_keeps_its_own_opening(world):
    campaign_id, item = _card(world)
    db.update_item_fields(world.conn, item.item_id, body="Hi there,\n\nMy own words.", personalized_from=draft_review.MANUAL)

    world.importing(tier_c(_hunter("pat@acme.example", position="Head of Talent Acquisition")))

    got = db.get_item(world.conn, item.item_id)
    assert got.to_email == "pat@acme.example" and got.body == "Hi there,\n\nMy own words."
    assert _events(world, item, "greeting_updated") == []


def test_a_draft_that_does_not_open_with_the_code_salutation_is_left_alone(world):
    campaign_id, item = _card(world)
    db.update_item_fields(world.conn, item.item_id, body="Hello team,\n\nBody.")

    world.importing(tier_c(_hunter("pat@acme.example", position="Head of Talent Acquisition")))

    assert db.get_item(world.conn, item.item_id).body == "Hello team,\n\nBody."


def test_other_campaigns_cards_and_a_sent_email_are_untouched(world):
    campaign_id, item = _card(world)
    sent = _second_campaign_item(world, to_email="old@acme.example", stage="sent", campaign="c-sent")
    other = _second_campaign_item(world, to_email=None, stage="needs_review", campaign="c-other")
    snapshot = {i.item_id: i.model_dump() for i in (db.get_item(world.conn, sent.item_id), )}
    sent_events = list(db.list_events(world.conn, sent.item_id))

    world.importing(tier_c(_hunter("pat@acme.example", position="Head of Talent Acquisition")))

    assert {sent.item_id: db.get_item(world.conn, sent.item_id).model_dump()} == snapshot      # the sent email, as it was
    assert list(db.list_events(world.conn, sent.item_id)) == sent_events
    assert db.get_item(world.conn, item.item_id).to_email == "pat@acme.example"
    assert world.sent == []


def test_importing_again_changes_nothing_more(world):
    campaign_id, item = _card(world)
    answer = tier_c(_hunter("pat@acme.example", position="Head of Talent Acquisition"))
    world.importing(answer)
    once = db.get_item(world.conn, item.item_id).model_dump()
    events = len(db.list_events(world.conn, item.item_id))

    world.importing(answer)

    assert db.get_item(world.conn, item.item_id).model_dump() == once
    assert len(db.list_events(world.conn, item.item_id)) == events


@pytest.mark.parametrize("tier", ["A", "B"])
def test_a_tier_a_or_b_card_follows_its_new_contact_exactly_as_before_and_keeps_its_opening(world, tier):
    def graded(*people):
        answer = detail(*people)
        answer["score"] = {"tier": tier, "score": 68.6}
        return answer
    world.importing(graded())
    campaign_id, _ = world.campaign()
    item = world.items(campaign_id)[D]

    world.importing(graded(_hunter("pat@acme.example", position="Head of Talent Acquisition")))

    got = db.get_item(world.conn, item.item_id)
    assert got.to_email == "pat@acme.example" and got.stage == "needs_review"             # the recipient follows, as always
    assert got.body == item.body and got.body.startswith("Hi there,")                      # the opening is left as written
    assert _events(world, item, "greeting_updated") == []
