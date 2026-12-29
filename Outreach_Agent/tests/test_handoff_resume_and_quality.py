"""A repeated hand-off resumes the running import; shared inboxes and filler wording are flagged."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from outreach import api, db, draft_quality, ingest, jobs, personalize, recipients
from outreach.models import Campaign, ImportedProspect, OutreachItem

PAYLOAD = {"run_id": "run", "tiers": ["A", "B"], "domains": ["a.com", "b.com"], "campaign_id": "camp",
           "min_score": None, "limit": None}


def _job(conn, payload=PAYLOAD):
    return jobs.create(conn, kind="import", payload=payload, campaign_id=payload["campaign_id"])


def test_a_queued_or_running_import_of_the_same_work_is_reused(conn):
    row = _job(conn)
    assert jobs.active_import(conn, {**PAYLOAD, "domains": ["b.com", "a.com"]})["job_id"] == row["job_id"]
    jobs.update(conn, row["job_id"], status="running")
    assert jobs.active_import(conn, PAYLOAD)["job_id"] == row["job_id"]


def test_a_finished_dead_or_different_import_is_not_reused(conn):
    row = _job(conn)
    assert jobs.active_import(conn, {**PAYLOAD, "domains": ["a.com"]}) is None      # not the same work
    assert jobs.active_import(conn, {**PAYLOAD, "campaign_id": None}) is None
    jobs.update(conn, row["job_id"], status="running")
    lapsed = (db.utcnow() - timedelta(seconds=1)).isoformat() + "+00:00"
    conn.update(jobs.TABLE, {"lease_until": lapsed}, job_id=f"eq.{row['job_id']}")
    assert jobs.active_import(conn, PAYLOAD) is None
    jobs.update(conn, row["job_id"], status="done")
    assert jobs.active_import(conn, PAYLOAD) is None


def test_post_import_answers_a_repeat_with_the_running_job(conn, monkeypatch):
    db.create_campaign(conn, Campaign(campaign_id="camp", name="C", research_run_id="run", channel="email"))
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    row = _job(conn)
    monkeypatch.setattr(api, "_new_job", lambda **_: pytest.fail("started a second import beside the first"))
    assert api.start_import(api.ImportRequest(**PAYLOAD), idempotency_key="another-attempt") == {"job_id": row["job_id"]}


def test_a_card_another_request_made_meanwhile_does_not_fail_the_batch(conn, monkeypatch):
    from outreach.config import load_config
    campaign = Campaign(campaign_id="camp", name="C", research_run_id="run", channel="email")
    db.create_campaign(conn, campaign)
    real = db.create_item

    def raced(c, item):
        if item.research_domain == "a.com":
            real(c, OutreachItem(item_id=str(uuid.uuid4()), campaign_id="camp", research_domain="a.com",
                                 stage="needs_review", channel="email"))
            raise db.SupabaseError("409 duplicate key value violates unique constraint")
        real(c, item)

    monkeypatch.setattr(db, "create_item", raced)
    prospects = [ImportedProspect(research_domain=d, research_run_id="run", name=d, tier="A") for d in ("a.com", "b.com")]
    created = ingest._create_items(conn, load_config(), campaign, prospects)
    assert [i.research_domain for i in created] == ["b.com"]
    assert sorted(i.research_domain for i in db.list_items(conn, campaign_id="camp")) == ["a.com", "b.com"]


@pytest.mark.parametrize("address", ["info@x.co", "legal@x.co", "press@x.co", "careers@x.co"])
def test_a_shared_inbox_is_unsuitable_for_review(address):
    contact = {"email": address, "position": None}
    assert not recipients.classify(contact).suitable
    assert recipients.recipient_unsuitable(ImportedProspect(
        research_domain="x.co", research_run_id="run", contact_email=address, raw_prospect={"contacts": [contact]}))


def test_a_person_outranks_a_shared_inbox_and_a_named_person_is_not_an_inbox():
    person = {"email": "vp@x.co", "position": "VP of Marketing", "verification": "accept_all"}
    inbox = {"email": "info@x.co", "verification": "valid"}
    assert recipients.best_contact([inbox, person]) == person
    named = {"email": "hello@x.co", "first_name": "Ana", "verification": "valid"}
    assert recipients.classify(named).category == "unknown"


def test_the_template_greets_by_first_name():
    draft = personalize._fallback_template(
        ImportedProspect(research_domain="x.co", research_run_id="run", name="X", contact_name="Kristy Williams"), "Sig")
    assert draft.body.startswith("Hi Kristy,")


@pytest.mark.parametrize("body,code", [
    ("X lists 33 open roles on its job sources.", "internal_jargon"),
    ("The role focuses on Rust, which is named in your current job postings.", "generic_language"),
    ("Your company operates as a document management provider.", "generic_language"),
])
def test_internal_wording_and_filler_are_flagged(body, code):
    from outreach.config import load_config
    report = draft_quality.evaluate(load_config(), None, "Two engineering roles", f"Hi Ana,\n\n{body}\n\nBest,\nSig")
    assert code in {i.code for i in report.issues}
