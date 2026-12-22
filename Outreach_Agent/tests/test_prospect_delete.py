"""Deleting one prospect removes it, and everything hanging off it, from the active Outreach system.

DELETE /prospects/{domain} (the Prospects page's Delete button and the Research Agent's Delete company) and the
plan the confirmation shows. In-memory, invented data, nothing sent. The fake database does not cascade, so these
tests prove the module deletes the children itself, in an order that never leaves an item without its prospect.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from outreach import api, db, prospect_delete
from outreach.models import Campaign, ImportedProspect, OutreachEvent, OutreachItem

NOW = datetime(2026, 12, 1, 12, 0, 0)


@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda *a, **kw: conn)
    monkeypatch.setattr(api.db, "connect", lambda *a, **kw: conn)
    return TestClient(api.app)


def seed(conn, domain, *, campaign="camp-1", stage="needs_review", name=None):
    if not db.get_campaign(conn, campaign):
        db.create_campaign(conn, Campaign(campaign_id=campaign, name=f"Campaign {campaign}", created_at=NOW))
    if not db.get_prospect(conn, domain):
        db.upsert_prospect(conn, ImportedProspect(
            research_domain=domain, name=name or domain.split(".")[0].title(), research_run_id="run-1",
            contact_email=f"hr@{domain}", contact_name="Pat Lee", imported_at=NOW))
    item_id = f"item-{campaign}-{domain}"
    db.create_item(conn, OutreachItem(item_id=item_id, campaign_id=campaign, research_domain=domain, stage=stage,
                                      subject="Hello", body="Hi Pat", to_email=f"hr@{domain}"))
    conn.insert("outreach_events", [OutreachEvent(event_id=f"e1-{item_id}", item_id=item_id,
                                                  event_type="stage_change", actor="system").model_dump(mode="json")])
    conn.insert("outreach_events", [OutreachEvent(event_id=f"e2-{item_id}", item_id=item_id,
                                                  event_type="recipient_change", actor="user").model_dump(mode="json")])
    conn.insert("draft_versions", [{"version_id": f"v-{item_id}", "item_id": item_id, "campaign_id": campaign,
                                    "source": "revise"}])
    conn.insert("conversation_messages", [{"message_id": f"m-{item_id}", "item_id": item_id,
                                           "direction": "outbound"}])
    conn.insert("followup_attempts", [{"item_id": item_id, "followup_number": 1, "status": "sent"}])
    return item_id


def everything_for(conn, domain):
    ids = {i["item_id"] for i in conn.tables.get("outreach_items", []) if i["research_domain"] == domain}
    found = {"prospects": [r for r in conn.tables.get("prospects", []) if r["research_domain"] == domain],
             "outreach_items": [r for r in conn.tables.get("outreach_items", []) if r["research_domain"] == domain]}
    for table in ("outreach_events", "draft_versions", "conversation_messages", "followup_attempts"):
        found[table] = [r for r in conn.tables.get(table, []) if r["item_id"] in ids]
    return {t: rows for t, rows in found.items() if rows}


def snapshot(conn):
    return {t: [dict(r) for r in rows] for t, rows in conn.tables.items()}


# --- the delete ---------------------------------------------------------------------

def test_the_prospect_its_items_drafts_and_history_all_go(conn):
    seed(conn, "acme.com")
    seed(conn, "acme.com", campaign="camp-2")        # the same company in a second campaign

    result = prospect_delete.delete(conn, "acme.com")

    assert everything_for(conn, "acme.com") == {}
    assert result["found"] and result["prospects_removed"] == 1 and result["items_removed"] == 2
    assert result["events_removed"] == 4 and result["drafts_removed"] == 2
    assert result["messages_removed"] == 2 and result["followups_removed"] == 2
    assert result["campaigns_touched"] == ["camp-1", "camp-2"]


def test_other_companies_are_not_touched(conn):
    seed(conn, "acme.com")
    seed(conn, "other.com")
    seed(conn, "other.com", campaign="camp-2")
    before = {t: [r for r in rows if "acme.com" not in str(r)] for t, rows in snapshot(conn).items()}

    prospect_delete.delete(conn, "acme.com")

    after = snapshot(conn)
    assert {t: rows for t, rows in after.items() if rows} == {t: rows for t, rows in before.items() if rows}
    assert everything_for(conn, "other.com").keys() >= {"prospects", "outreach_items", "outreach_events"}


@pytest.mark.parametrize("similar", ["acme.co", "acme.com.au", "xacme.com", "a_me.com", "acme-com.com", "sub.acme.com"])
def test_a_look_alike_domain_is_never_matched(conn, similar):
    seed(conn, "acme.com")
    seed(conn, similar)
    prospect_delete.delete(conn, "acme.com")
    assert everything_for(conn, similar) != {}
    assert everything_for(conn, "acme.com") == {}


def test_campaigns_stay_even_when_left_empty(conn):
    seed(conn, "acme.com")
    prospect_delete.delete(conn, "acme.com")
    assert db.get_campaign(conn, "camp-1") is not None
    assert db.list_items(conn, campaign_id="camp-1") == []


def test_a_booking_is_kept_and_unlinked(conn):
    item_id = seed(conn, "acme.com", stage="booked")
    conn.insert("calendly_events", [{"event_uri": "ev-1", "event_uuid": "1", "status": "active",
                                     "item_id": item_id, "research_domain": "acme.com"}])
    conn.insert("calendly_events", [{"event_uri": "ev-2", "event_uuid": "2", "status": "active",
                                     "item_id": "item-x", "research_domain": "other.com"}])

    prospect_delete.delete(conn, "acme.com", acknowledge_engaged=True)

    booking = {r["event_uri"]: r for r in conn.tables["calendly_events"]}
    assert booking["ev-1"]["item_id"] is None and booking["ev-1"]["research_domain"] is None
    assert booking["ev-2"]["item_id"] == "item-x" and booking["ev-2"]["research_domain"] == "other.com"


def test_it_is_idempotent_for_a_company_outreach_never_had(conn):
    seed(conn, "other.com")
    before = snapshot(conn)
    result = prospect_delete.delete(conn, "never-imported.com")
    assert result["found"] is False and result["prospects_removed"] == 0 and result["items_removed"] == 0
    assert snapshot(conn) == before


def test_a_prospect_with_no_items_is_removed(conn):
    db.upsert_prospect(conn, ImportedProspect(research_domain="solo.com", name="Solo", imported_at=NOW))
    result = prospect_delete.delete(conn, "solo.com")
    assert result["found"] and result["prospects_removed"] == 1 and result["items_removed"] == 0
    assert db.get_prospect(conn, "solo.com") is None


@pytest.mark.parametrize("stage", ["sent", "waiting", "replied", "booked", "not_interested", "bounced"])
def test_an_item_already_acted_on_is_not_deleted_without_acknowledgement(conn, stage):
    # `bounced` is engaged: the email was sent (then bounced) and its bounce
    # notice is real conversation history, so it must not be deleted silently.
    seed(conn, "acme.com", stage=stage)
    before = snapshot(conn)
    with pytest.raises(prospect_delete.ProspectDeleteRefused, match="already sent or answered"):
        prospect_delete.delete(conn, "acme.com")
    assert snapshot(conn) == before
    assert prospect_delete.delete(conn, "acme.com", acknowledge_engaged=True)["engaged_items_removed"] == 1
    assert everything_for(conn, "acme.com") == {}


@pytest.mark.parametrize("stage", ["needs_review", "pending", "failed"])
def test_unsent_drafts_need_no_acknowledgement(conn, stage):
    # `failed` (a send error) is NOT engaged: our server never accepted the
    # email, so nothing reached the company and there is nothing to lose --
    # the deliberate opposite of `bounced` above.
    seed(conn, "acme.com", stage=stage)
    assert prospect_delete.delete(conn, "acme.com")["items_removed"] == 1


@pytest.mark.parametrize("bad", ["", "  ", "a.com,b.com", "a.com)", "a b.com", "../x", "a.com&or=(x)", "*", "a.com%"])
def test_an_unsafe_domain_is_refused_before_any_database_call(conn, bad):
    seed(conn, "acme.com")
    before = snapshot(conn)
    with pytest.raises(prospect_delete.ProspectDeleteRefused) as raised:
        prospect_delete.delete(conn, bad)
    assert raised.value.status == 400
    assert snapshot(conn) == before


def test_a_url_style_spelling_finds_the_same_company(conn):
    seed(conn, "acme.com")
    assert prospect_delete.delete(conn, "WWW.Acme.com")["found"]
    assert everything_for(conn, "acme.com") == {}


def test_a_failure_part_way_leaves_the_prospect_and_a_retry_finishes(conn, monkeypatch):
    seed(conn, "acme.com")
    real = conn.delete

    def fail_on_items(table, **filters):
        if table == "outreach_items":
            raise db.SupabaseError("boom")
        real(table, **filters)

    monkeypatch.setattr(conn, "delete", fail_on_items)
    with pytest.raises(db.SupabaseError):
        prospect_delete.delete(conn, "acme.com")
    assert db.get_prospect(conn, "acme.com") is not None          # still listed, so it can be retried
    assert [i.item_id for i in db.list_items(conn)] == ["item-camp-1-acme.com"]

    monkeypatch.setattr(conn, "delete", real)
    prospect_delete.delete(conn, "acme.com")
    assert everything_for(conn, "acme.com") == {}


def test_the_prospect_row_is_removed_last(conn, monkeypatch):
    seed(conn, "acme.com")
    order = []
    real = conn.delete
    monkeypatch.setattr(conn, "delete", lambda table, **f: (order.append(table), real(table, **f))[1])
    prospect_delete.delete(conn, "acme.com")
    assert order[-1] == "prospects" and order.index("outreach_items") < order.index("prospects")
    assert all(order.index(t) < order.index("outreach_items")
               for t in ("outreach_events", "draft_versions", "conversation_messages", "followup_attempts"))


# --- the plan the confirmation shows -----------------------------------------------

def test_the_plan_counts_what_would_go_and_changes_nothing(conn):
    seed(conn, "acme.com")
    seed(conn, "acme.com", campaign="camp-2", stage="sent")
    seed(conn, "other.com")
    before = snapshot(conn)

    plan = prospect_delete.plan(conn, "acme.com")

    assert snapshot(conn) == before
    assert plan["found"] and plan["items"] == 2 and plan["engaged_items"] == 1
    assert plan["items_by_stage"] == {"needs_review": 1, "sent": 1}
    assert plan["drafts"] == 2 and plan["messages"] == 2 and plan["events"] == 4
    assert {c["campaign_id"]: c["items_left"] for c in plan["campaigns"]} == {"camp-1": 1, "camp-2": 0}


def test_the_plan_says_how_many_items_a_campaign_keeps(conn):
    seed(conn, "acme.com")
    seed(conn, "other.com")
    plan = prospect_delete.plan(conn, "acme.com")
    assert plan["campaigns"] == [{"campaign_id": "camp-1", "name": "Campaign camp-1",
                                  "items_removed": 1, "items_left": 1}]


def test_the_plan_for_an_unknown_company_finds_nothing(conn):
    plan = prospect_delete.plan(conn, "nope.com")
    assert plan["found"] is False and plan["items"] == 0 and plan["campaigns"] == []


# --- the routes ----------------------------------------------------------------------

def test_route_deletes_and_the_prospect_leaves_every_list(conn, client):
    seed(conn, "acme.com")
    seed(conn, "other.com")

    response = client.delete("/prospects/acme.com")

    assert response.status_code == 200 and response.json()["prospects_removed"] == 1
    assert [p["research_domain"] for p in client.get("/prospects").json()] == ["other.com"]
    assert [i["research_domain"] for i in client.get("/campaigns/camp-1/items").json()] == ["other.com"]


def test_route_is_idempotent(conn, client):
    seed(conn, "acme.com")
    assert client.delete("/prospects/acme.com").json()["found"] is True
    again = client.delete("/prospects/acme.com")
    assert again.status_code == 200 and again.json()["found"] is False


def test_route_asks_for_acknowledgement_for_a_sent_item(conn, client):
    seed(conn, "acme.com", stage="sent")
    refused = client.delete("/prospects/acme.com")
    assert refused.status_code == 409 and "already sent or answered" in refused.json()["detail"]
    assert db.get_prospect(conn, "acme.com") is not None
    assert client.delete("/prospects/acme.com?acknowledge_engaged=true").status_code == 200
    assert db.get_prospect(conn, "acme.com") is None


def test_route_rejects_an_unsafe_domain(conn, client):
    seed(conn, "acme.com")
    assert client.delete("/prospects/a.com,b.com").status_code == 400
    assert client.get("/prospects/a.com,b.com/delete-plan").status_code == 400
    assert db.get_prospect(conn, "acme.com") is not None


def test_route_plan(conn, client):
    seed(conn, "acme.com", stage="replied")
    plan = client.get("/prospects/acme.com/delete-plan").json()
    assert plan["items"] == 1 and plan["engaged_items"] == 1
    assert db.get_prospect(conn, "acme.com") is not None


def test_nothing_is_sent_or_staged_by_a_delete(conn, client, monkeypatch):
    seed(conn, "acme.com")
    seed(conn, "other.com", stage="pending")
    sent = []
    monkeypatch.setattr("outreach.pipeline.send_via_channel", lambda *a, **k: sent.append(a) or "id")
    client.delete("/prospects/acme.com")
    assert sent == []
    assert [i.stage for i in db.list_items(conn, campaign_id="camp-1")] == ["pending"]
