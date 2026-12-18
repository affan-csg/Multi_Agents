"""Phase 0 -- model failures are visible through the existing Outreach workflow, and never change an approval.

A missing key, a rejected key, an exhausted quota, a rate limit or an outage used to vanish: every provider failure
was swallowed and several different failures ended in the same "no LLM available" text. Now each one is a named
code (``outreach.llm``) that reaches the item (``draft_failed`` event, ``draft_failure`` on the board, in the
redraft response), the API's 502 text and the Conversation Agent's ``TickResult.errors``.

None of it moves a stage: a template draft after a failure is still a ``needs_review`` item, and only a person's
approval (``POST /items/{id}/approve``) makes anything ``pending``. Offline: the conftest guard blocks Gemini.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from google.genai import errors as genai_errors

from outreach import api, db, draft_review, ingest, llm, personalize
from outreach.config import load_config
from outreach.conversation import classifier, engine, responder
from outreach.conversation.inbox import InboundEmail
from outreach.conversation.settings import set_settings
from outreach.models import Campaign, ImportedProspect, OutreachItem

SECRET = "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKEFAKE12345"
SIGNATURE = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
# A draft that passes every quality check (so the one-repair rule never spends a second call in these tests).
GOOD = (
    "SUBJECT: Payroll engineering hiring at Acme\n\nBODY: Hi Dana,\n\n"
    "Acme builds payroll software for restaurants, and teams building in that space often struggle to hire engineers "
    "who understand multi-location operators. CSG is a US talent delivery firm specialised in technology and AI hiring. "
    "Would it be worth a short conversation about how you are covering engineering hiring right now?\n\n"
    f"Best,\n{SIGNATURE}")


def _gemini_error(code, status, message="boom", details=None):
    body = {"error": {"code": code, "status": status, "message": message, **(details or {})}}
    return (genai_errors.ClientError if code < 500 else genai_errors.ServerError)(code, body)


class _Client:
    def __init__(self, script):
        self.script, self.calls, self.models = list(script), [], self

    def generate_content(self, **kw):
        self.calls.append(kw)
        item = self.script[min(len(self.calls), len(self.script)) - 1]
        if isinstance(item, BaseException):
            raise item

        class R:
            text = item
        return R()


@pytest.fixture
def gemini(monkeypatch):
    """gemini(script): a key is configured and each call returns / raises the next scripted item."""
    def _set(script):
        monkeypatch.setenv("GEMINI_API_KEY", SECRET)
        client = _Client(script)
        monkeypatch.setattr(llm, "make_gemini_client", lambda key: client)
        return client
    return _set


def _prospect(conn, domain="acme.com", *, researched=True, contact=True):
    db.upsert_prospect(conn, ImportedProspect(
        research_domain=domain, name="Acme", research_run_id="run1", tier="A", score=90,
        industry="SaaS" if researched else None,
        description="Builds payroll software for restaurants." if researched else None,
        contact_name="Dana", contact_email=f"dana@{domain}" if contact else None,
        raw_prospect={"handoff": {"ready": True, "advanced": True},
                      **({"contacts": [{"email": f"dana@{domain}", "verification": "valid"}]} if contact else {})},
    ))


def _campaign(conn, **kw):
    _prospect(conn, **kw)
    campaign, _ = ingest.create_campaign_from_prospects(conn, load_config(), limit=5, tiers=["A"])
    return campaign, db.list_items(conn, campaign_id=campaign.campaign_id)[0]


def _failed_events(conn, item_id):
    return [e for e in db.list_events(conn, item_id) if e.event_type == draft_review.DRAFT_FAILED_EVENT]


# --- cold drafts: campaign creation ----------------------------------------------------------------------

@pytest.mark.parametrize("script, code", [
    ([_gemini_error(401, "UNAUTHENTICATED")], "auth"),
    ([_gemini_error(429, "RESOURCE_EXHAUSTED", "quota", {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]})], "quota_daily"),
    ([_gemini_error(429, "RESOURCE_EXHAUSTED", "slow", {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}]}]})], "rate_limited"),
    ([_gemini_error(503, "UNAVAILABLE")], "unavailable"),
    ([""], "empty_response"),
    (["I cannot write that."], "unparseable"),
])
def test_a_failed_draft_is_a_visible_template_in_manual_review(conn, gemini, script, code):
    gemini(script)
    _, item = _campaign(conn)

    assert item.personalized_from == "template_only"
    assert item.stage == "needs_review"                       # never anything but Manual Review
    (event,) = _failed_events(conn, item.item_id)
    assert event.detail["code"] == code and event.detail["source"] == "campaign_creation"
    assert event.detail["message"] and SECRET not in str(event.detail)
    # The failure changed no stage and approved nothing.
    assert [e for e in db.list_events(conn, item.item_id) if e.event_type == "stage_change"] == []


def test_no_key_is_reported_as_no_key_without_a_model_call(conn):
    _, item = _campaign(conn)                                  # conftest guard would fail on any client
    (event,) = _failed_events(conn, item.item_id)
    assert event.detail["code"] == "no_key" and "GEMINI_API_KEY" in event.detail["message"]
    assert item.stage == "needs_review" and item.personalized_from == "template_only"


def test_a_prospect_with_no_research_says_so_and_asks_no_model(conn, monkeypatch):
    monkeypatch.setattr(personalize, "_call_llm", lambda p: pytest.fail("nothing to ground a draft in"))
    _, item = _campaign(conn, researched=False)
    (event,) = _failed_events(conn, item.item_id)
    assert event.detail["code"] == "no_research_data"
    assert item.stage == "needs_review"


def test_a_successful_draft_records_no_failure(conn, gemini):
    gemini([GOOD])
    _, item = _campaign(conn)
    assert item.personalized_from == "research_data" and item.stage == "needs_review"
    assert _failed_events(conn, item.item_id) == []


def test_a_transient_failure_that_recovers_on_retry_is_not_a_failure(conn, gemini):
    client = gemini([_gemini_error(503, "UNAVAILABLE"), GOOD])
    _, item = _campaign(conn)
    assert item.personalized_from == "research_data" and len(client.calls) == 2
    assert _failed_events(conn, item.item_id) == []


def test_fatal_failures_do_not_spend_a_second_model_call_on_the_second_tier(conn, gemini):
    client = gemini([_gemini_error(401, "UNAUTHENTICATED")])
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="acme.com", name="Acme", pain_summary="hiring urgently", industry="SaaS",
        contact_email="dana@acme.com", contact_name="Dana", research_run_id="run1"))
    draft = personalize.draft_message(load_config(), db.get_prospect(conn, "acme.com"))
    assert draft.personalized_from == "template_only" and draft.failure.code == "auth"
    assert len(client.calls) == 1


# --- the board and redraft responses ---------------------------------------------------------------------

def test_board_items_expose_draft_failure_for_template_drafts_only(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    gemini([_gemini_error(429, "RESOURCE_EXHAUSTED", "quota", {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]})])
    campaign, item = _campaign(conn)
    _prospect(conn, "second.com")
    db.create_item(conn, OutreachItem(item_id="ok-item", campaign_id=campaign.campaign_id,
                                      research_domain="second.com", stage="needs_review",
                                      subject="S", body="B", personalized_from="research_data"))

    rows = {r["item_id"]: r for r in api.campaign_items(campaign.campaign_id)}

    assert rows[item.item_id]["draft_failure"]["code"] == "quota_daily"
    assert "daily quota" in rows[item.item_id]["draft_failure"]["message"]
    assert "draft_failure" not in rows["ok-item"]
    assert rows[item.item_id]["stage"] == "needs_review"


def test_a_failed_redraft_keeps_the_existing_draft_and_reports_why(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    _, item = _campaign(conn)
    gemini([GOOD])
    api.redraft_item(item.item_id)                             # a real, personalized draft is now on file
    good = db.get_item(conn, item.item_id)
    assert good.personalized_from == "research_data"
    gemini([_gemini_error(503, "UNAVAILABLE")])

    out = api.redraft_item(item.item_id)

    assert out["kept_existing_draft"] is True and out["draft_failure"]["code"] == "unavailable"
    assert (out["subject"], out["body"], out["personalized_from"]) == (good.subject, good.body, "research_data")
    after = db.get_item(conn, item.item_id)
    assert (after.subject, after.body, after.personalized_from) == (good.subject, good.body, "research_data")
    assert after.stage == "needs_review" and out["stage"] == "needs_review"
    events = _failed_events(conn, item.item_id)
    assert events[-1].detail["source"] == "redraft" and events[-1].detail["kept_existing_draft"] is True
    assert events[-1].detail["code"] == "unavailable"


def test_a_failed_redraft_of_a_template_draft_keeps_it_and_says_why(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    _, item = _campaign(conn)                                  # template (no key), needs_review
    before = db.get_item(conn, item.item_id)
    gemini([_gemini_error(503, "UNAVAILABLE")])

    out = api.redraft_item(item.item_id)

    assert out["personalized_from"] == "template_only" and out["stage"] == "needs_review"
    assert out["kept_existing_draft"] is True and out["draft_failure"]["code"] == "unavailable"
    assert (db.get_item(conn, item.item_id).subject, db.get_item(conn, item.item_id).body) == (before.subject, before.body)
    assert [e.detail["source"] for e in _failed_events(conn, item.item_id)] == ["campaign_creation", "redraft"]


def test_an_item_with_no_draft_yet_still_gets_the_template_when_the_model_fails(conn, gemini, monkeypatch):
    """The first draft is different: nothing useful exists to keep, so the template fallback is unchanged."""
    monkeypatch.setattr(db, "connect", lambda: conn)
    _prospect(conn)
    db.create_campaign(conn, Campaign(campaign_id="c-empty", name="x", created_at=NOW))
    db.create_item(conn, OutreachItem(item_id="empty", campaign_id="c-empty", research_domain="acme.com",
                                      stage="needs_review", personalized_from="template_only"))
    gemini([_gemini_error(503, "UNAVAILABLE")])

    out = api.redraft_item("empty")

    assert out["kept_existing_draft"] is False and out["personalized_from"] == "template_only"
    stored = db.get_item(conn, "empty")
    assert stored.subject and stored.body and "Acme" in stored.body       # the template was written
    assert out["draft_failure"]["code"] == "unavailable" and stored.stage == "needs_review"


def test_no_research_data_is_not_a_provider_failure_and_is_handled_as_before(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    _, item = _campaign(conn, researched=False)
    out = api.redraft_item(item.item_id)
    assert out["draft_failure"]["code"] == "no_research_data" and out["kept_existing_draft"] is False


def test_bulk_redraft_keeps_every_existing_draft_when_the_model_fails(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    campaign, item = _campaign(conn)
    before = db.get_item(conn, item.item_id)
    gemini([_gemini_error(401, "UNAUTHENTICATED")])

    out = api.redraft_generic_items(campaign.campaign_id)

    assert out["checked"] == 1 and out["still_generic"] == 1 and out["upgraded"] == 0
    assert out["failures"] == {"auth": 1} and out["kept_existing"] == 1
    assert "API key" in out["failure_message"]["auth"]
    after = db.get_item(conn, item.item_id)
    assert (after.subject, after.body, after.stage) == (before.subject, before.body, "needs_review")


def test_a_successful_redraft_reports_no_failure_and_still_needs_approval(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    _, item = _campaign(conn)
    gemini([GOOD])

    out = api.redraft_item(item.item_id)

    assert out["personalized_from"] == "research_data" and out["draft_failure"] is None
    assert out["stage"] == "needs_review"                      # only POST /items/{id}/approve moves it


def test_bulk_redraft_counts_failures_by_code(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    campaign, _ = _campaign(conn)
    gemini([_gemini_error(401, "UNAUTHENTICATED")])

    out = api.redraft_generic_items(campaign.campaign_id)

    assert out["checked"] == 1 and out["still_generic"] == 1 and out["upgraded"] == 0
    assert out["failures"] == {"auth": 1}
    assert "API key" in out["failure_message"]["auth"]


def _approved(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    campaign, item = _campaign(conn)
    gemini([GOOD])
    api.redraft_item(item.item_id)
    api.approve_item(item.item_id)
    approved = db.get_item(conn, item.item_id)
    assert approved.stage == "pending"
    return campaign, approved


def test_a_failed_redraft_leaves_an_approved_email_exactly_as_approved(conn, gemini, monkeypatch):
    """Nothing was edited, so the approval still describes what would be sent: the item stays pending with its
    text untouched (the send-time recipient check still applies), and nothing is sent."""
    sent = []
    from outreach import pipeline
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append(k) or "m1")
    _, approved = _approved(conn, gemini, monkeypatch)
    gemini([_gemini_error(503, "UNAVAILABLE")])

    out = api.redraft_item(approved.item_id)

    after = db.get_item(conn, approved.item_id)
    assert out["kept_existing_draft"] is True and out["stage"] == "pending"
    assert (after.subject, after.body, after.stage) == (approved.subject, approved.body, "pending")
    assert [e for e in db.list_events(conn, approved.item_id) if e.to_stage == "pending"][-1].actor == "user"
    assert sent == []


def test_a_failed_redraft_still_falls_back_to_review_when_the_recipient_changed(conn, gemini, monkeypatch):
    _, approved = _approved(conn, gemini, monkeypatch)
    _prospect(conn, "acme.com", contact=False)                 # the contact vanished since approval
    gemini([_gemini_error(503, "UNAVAILABLE")])

    out = api.redraft_item(approved.item_id)

    after = db.get_item(conn, approved.item_id)
    assert out["stage"] == "needs_review" and after.stage == "needs_review"      # the safeguard is unchanged
    assert (after.subject, after.body) == (approved.subject, approved.body)      # ... and the text is kept
    assert after.to_email == approved.to_email                 # the draft still names the recipient it was written to


def test_a_successful_redraft_that_changes_an_approved_email_still_sends_it_back(conn, gemini, monkeypatch):
    _, approved = _approved(conn, gemini, monkeypatch)
    gemini(["SUBJECT: A different subject\n\nBODY: A different, personalized body about their payroll software."])

    out = api.redraft_item(approved.item_id)

    assert out["kept_existing_draft"] is False and out["stage"] == "needs_review"
    assert db.get_item(conn, approved.item_id).stage == "needs_review"


# --- revisions ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("script, expected", [
    (None, "GEMINI_API_KEY is not set"),
    ([_gemini_error(401, "UNAUTHENTICATED")], "rejected the API key"),
    ([_gemini_error(429, "RESOURCE_EXHAUSTED", "quota", {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]})], "daily quota"),
    ([_gemini_error(429, "RESOURCE_EXHAUSTED", "slow", {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}]}]})], "rate limit"),
    ([_gemini_error(500, "INTERNAL")], "temporarily unavailable"),
])
def test_revise_502_names_the_reason_and_leaves_the_draft_alone(conn, gemini, monkeypatch, script, expected):
    monkeypatch.setattr(db, "connect", lambda: conn)
    _, item = _campaign(conn)
    before = db.get_item(conn, item.item_id)
    if script:
        gemini(script)

    with pytest.raises(HTTPException) as exc:
        api.revise_item(item.item_id, api.ReviseRequest(instruction="shorter"))

    assert exc.value.status_code == 502 and expected in exc.value.detail
    assert SECRET not in exc.value.detail and "ANTHROPIC" not in exc.value.detail
    after = db.get_item(conn, item.item_id)
    assert (after.subject, after.body, after.stage) == (before.subject, before.body, before.stage)
    revise_events = [e for e in _failed_events(conn, item.item_id) if e.detail["source"] == "revise"]
    assert len(revise_events) == 1 and revise_events[0].detail["kept_existing_draft"] is True
    assert SECRET not in str(revise_events[0].detail)


def test_a_failed_revision_leaves_an_approved_email_approved_and_unchanged(conn, gemini, monkeypatch):
    _, approved = _approved(conn, gemini, monkeypatch)
    gemini([_gemini_error(429, "RESOURCE_EXHAUSTED", "quota", {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]})])

    with pytest.raises(HTTPException) as exc:
        api.revise_item(approved.item_id, api.ReviseRequest(instruction="shorter"))

    assert exc.value.status_code == 502 and "daily quota" in exc.value.detail
    after = db.get_item(conn, approved.item_id)
    assert (after.subject, after.body, after.stage) == (approved.subject, approved.body, "pending")


def test_a_failed_conversation_revision_leaves_the_draft_unchanged(conn, monkeypatch):
    from outreach.conversation import routes
    _conv_seed(conn, stage="replied")
    db.add_conversation_message(conn, engine.ConversationMessage(
        message_id="in1", item_id="item-1", direction="inbound", subject="Re: x", body="Tell me more",
        from_email="cto@acme.com", to_email="o@c.com", intent="interested", received_at=NOW))
    db.add_conversation_message(conn, engine.ConversationMessage(
        message_id="draft1", item_id="item-1", direction="outbound", subject="Re: x", body="Original draft.",
        from_email="o@c.com", to_email="cto@acme.com", draft_pending=True, created_at=NOW + timedelta(minutes=1)))
    monkeypatch.setattr(routes.db, "connect", lambda: conn)

    with pytest.raises(HTTPException) as exc:
        routes.revise_draft("draft1", routes.ReviseDraftRequest(instruction="shorter"))

    assert exc.value.status_code == 502 and "GEMINI_API_KEY is not set" in exc.value.detail
    kept = db.get_conversation_message(conn, "draft1")
    assert (kept.subject, kept.body, kept.draft_pending) == ("Re: x", "Original draft.", True)


def test_revise_message_unparseable_answer_is_its_own_error(conn, gemini):
    gemini(["no format here"])
    _prospect(conn)
    with pytest.raises(RuntimeError, match="could not be parsed"):
        personalize.revise_message(load_config(), db.get_prospect(conn, "acme.com"),
                                   current_subject="s", current_body="b", instruction="x")


# --- Conversation Agent -----------------------------------------------------------------------------------

NOW = datetime(2026, 3, 10, 12, 0, 0)


def _conv_seed(conn, *, stage="sent", sent_days_ago=0):
    db.create_campaign(conn, Campaign(campaign_id="camp-1", name="Test", created_at=NOW))
    db.upsert_prospect(conn, ImportedProspect(
        research_domain="acme.com", name="Acme", industry="SaaS", contact_email="cto@acme.com", contact_name="Dana"))
    db.create_item(conn, OutreachItem(
        item_id="item-1", campaign_id="camp-1", research_domain="acme.com", stage=stage, to_email="cto@acme.com",
        subject="Hiring support for Acme", body="Original pitch.", provider_message_id="<orig@csg>",
        sent_at=NOW - timedelta(days=sent_days_ago), created_at=NOW - timedelta(days=sent_days_ago),
        stage_updated_at=NOW - timedelta(days=sent_days_ago)))


def _reply(body="Sounds interesting, tell me more."):
    return InboundEmail(message_id="<reply-1@acme.com>", in_reply_to="<orig@csg>", references=[],
                        from_email="cto@acme.com", to_email="outreach@csg.com",
                        subject="Re: Hiring support for Acme", body=body, received_at=NOW)


def _email(body="Tell me more"):
    return _reply(body)


def test_classification_failure_degrades_to_unclear_and_says_why():
    # No key (guard clears it): same `unclear` the engine always produced, now with a reason.
    assert classifier.classify(load_config(), _email()) == "unclear"
    assert llm.last_failure().code == "no_key" and llm.last_failure().purpose == "classification"


def test_a_genuine_unclear_answer_is_not_reported_as_a_failure(gemini):
    gemini(["INTENT: unclear"])
    assert classifier.classify(load_config(), _email()) == "unclear"
    assert llm.last_failure() is None


def test_an_unparseable_classification_is_reported(gemini):
    gemini(["I think they might be somewhat keen?"])
    assert classifier.classify(load_config(), _email()) == "unclear"
    assert llm.last_failure().code == "unparseable"


def test_deterministic_classifications_never_show_a_stale_failure():
    llm.record_failure("auth")
    bounce = InboundEmail(message_id="<b@x>", in_reply_to=None, references=[], from_email="mailer-daemon@x.com",
                          to_email="o@c.com", subject="Undeliverable: hi", body="no such user", received_at=NOW)
    assert classifier.classify(load_config(), bounce) == "bounce"
    assert llm.last_failure() is None


def test_engine_reports_a_classification_outage_and_changes_nothing_else(conn, gemini):
    """Existing behaviour is preserved exactly: the reply is `unclear`, the card still moves to Replied, and (with
    auto-reply off) a draft is written for a person. The only addition is that the cause is visible."""
    _conv_seed(conn)
    set_settings(conn, "camp-1", enabled=True)
    gemini([_gemini_error(401, "UNAUTHENTICATED")])

    result = engine.tick(conn, load_config(), "camp-1", emails=[_reply()], now=NOW)

    assert result.classified == {"unclear": 1}
    assert db.get_item(conn, "item-1").stage == "replied"      # same stage transition as before
    note = result.errors["acme.com"]
    assert "could not be classified" in note and "rejected the API key" in note and SECRET not in note
    assert "could not draft a reply" in note                   # the draft failed for the same reason
    (event,) = [e for e in db.list_events(conn, "item-1") if e.event_type == "classification_failed"]
    assert event.detail["code"] == "auth" and event.actor == engine.ACTOR
    assert event.detail["purpose"] == "classification"


def test_engine_with_no_key_names_the_missing_key(conn):
    _conv_seed(conn)
    set_settings(conn, "camp-1", enabled=True)
    result = engine.tick(conn, load_config(), "camp-1", emails=[_reply()], now=NOW)
    assert "GEMINI_API_KEY is not set" in result.errors["acme.com"]
    assert result.replies_sent == 0                            # nothing was composed, nothing was sent


def test_engine_records_nothing_when_classification_works(conn, gemini):
    _conv_seed(conn)
    set_settings(conn, "camp-1", enabled=True)
    gemini(["INTENT: interested", "SUBJECT: Re: x\n\nBODY: Happy to help."])
    result = engine.tick(conn, load_config(), "camp-1", emails=[_reply()], now=NOW)
    assert result.classified == {"interested": 1} and "acme.com" not in result.errors
    assert [e for e in db.list_events(conn, "item-1") if e.event_type == "classification_failed"] == []


def test_a_failed_follow_up_compose_releases_its_claim_and_reports_why(conn, gemini):
    """Follow-up attempts are only counted for SEND failures: a model outage releases the claim (no ledger row, no
    attempt used), so a multi-hour outage cannot exhaust MAX_SEND_ATTEMPTS, and the next healthy tick sends."""
    _conv_seed(conn, stage="waiting", sent_days_ago=8)
    set_settings(conn, "camp-1", enabled=True, auto_reply=True)
    gemini([_gemini_error(503, "UNAVAILABLE")])

    sent = []
    import outreach.conversation.responder as r
    real_send = r.send_via_channel
    r.send_via_channel = lambda *a, **k: sent.append(k) or "<fu1@csg>"
    try:
        for _ in range(5):                                      # five outage ticks: more than MAX_SEND_ATTEMPTS
            result = engine.tick(conn, load_config(), "camp-1", emails=[], now=NOW)
            assert "could not draft a follow-up" in result.errors["acme.com"]
            assert "temporarily unavailable" in result.errors["acme.com"]
        assert db.list_followup_attempts(conn, "item-1") == []  # nothing consumed
        assert sent == [] and db.get_item(conn, "item-1").followup_count == 0

        gemini(["SUBJECT: Re: x\n\nBODY: A short nudge."])
        result = engine.tick(conn, load_config(), "camp-1", emails=[], now=NOW)
        assert result.followups_sent == 1 and len(sent) == 1
    finally:
        r.send_via_channel = real_send


def test_conversation_routes_502_names_the_reason(conn, monkeypatch):
    from outreach.conversation import routes
    _conv_seed(conn, stage="replied")
    inbound = engine.ConversationMessage(
        message_id="m1", item_id="item-1", direction="inbound", subject="Re: x", body="Tell me more",
        from_email="cto@acme.com", to_email="o@c.com", intent="interested", received_at=NOW)
    db.add_conversation_message(conn, inbound)
    monkeypatch.setattr(routes.db, "connect", lambda: conn)
    with pytest.raises(HTTPException) as exc:
        routes.draft_reply("item-1")
    assert exc.value.status_code == 502 and "GEMINI_API_KEY is not set" in exc.value.detail
    assert "no LLM available" not in exc.value.detail


def test_revise_reply_error_names_the_reason_and_no_other_provider(conn):
    _conv_seed(conn, stage="replied")
    item = db.get_item(conn, "item-1")
    msg = engine.ConversationMessage(message_id="m1", item_id="item-1", direction="inbound", subject="Re: x",
                                     body="hi", from_email="cto@acme.com", to_email="o@c.com", received_at=NOW)
    with pytest.raises(RuntimeError) as exc:
        responder.revise_reply(load_config(), item, None, latest_reply=msg, current_subject="s",
                               current_body="b", instruction="shorter")
    assert "GEMINI_API_KEY is not set" in str(exc.value) and "ANTHROPIC" not in str(exc.value)


# --- the human-approval requirement is untouched ---------------------------------------------------------

def test_no_failure_path_can_reach_pending_without_a_persons_approval(conn, gemini, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    campaign, item = _campaign(conn)
    for script in ([_gemini_error(401, "UNAUTHENTICATED")], [_gemini_error(503, "UNAVAILABLE")], [GOOD]):
        gemini(script)
        api.redraft_item(item.item_id)
        api.redraft_generic_items(campaign.campaign_id)
        assert db.get_item(conn, item.item_id).stage == "needs_review"
    assert [e for e in db.list_events(conn, item.item_id) if e.to_stage == "pending"] == []
