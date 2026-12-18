"""Delete company, end to end across both services (offline).

Research's real DELETE route runs against an in-memory Research database and calls Outreach's real routes through
the real OutreachClient (its HTTP layer replaced by Outreach's own test client) over an in-memory Outreach
database. Afterwards every list the Dashboard reads is asked: the company is gone from all of them, an unrelated
company is untouched in both, history that must stay is still there, and nothing was sent.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from csg import api as research_api
from csg import db as research_db
from csg.outreach_client import OutreachClient
from outreach import api as outreach_api
from outreach import db as outreach_db
from outreach.models import Campaign, ImportedProspect, OutreachEvent, OutreachItem

# Research's own test helpers (its in-memory database with cascades, and the seed rows). This test lives in
# Server/tests because it needs both agents installed; Research's CI installs only Research.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "Research_Agent" / "tests"))
from test_delete_company import CascadingConn, seed  # noqa: E402

NOW = datetime(2026, 12, 1, 12, 0, 0)


def _outreach_fake_conn():
    path = Path(__file__).resolve().parents[2] / "Outreach_Agent" / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("outreach_conftest_for_e2e", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FakeConn()


def seed_outreach(oconn, domain, *, stage="needs_review", campaign="c1"):
    if not outreach_db.get_campaign(oconn, campaign):
        outreach_db.create_campaign(oconn, Campaign(campaign_id=campaign, name="GA outreach", created_at=NOW))
    outreach_db.upsert_prospect(oconn, ImportedProspect(
        research_domain=domain, name=domain, research_run_id="A", contact_email=f"hr@{domain}",
        contact_name="Pat Lee", imported_at=NOW))
    item_id = f"item-{campaign}-{domain}"
    outreach_db.create_item(oconn, OutreachItem(item_id=item_id, campaign_id=campaign, research_domain=domain,
                                                stage=stage, subject="Hello", body="Hi Pat", to_email=f"hr@{domain}"))
    oconn.insert("outreach_events", [OutreachEvent(event_id=f"e-{item_id}", item_id=item_id,
                                                   event_type="stage_change").model_dump(mode="json")])
    oconn.insert("draft_versions", [{"version_id": f"v-{item_id}", "item_id": item_id, "campaign_id": campaign,
                                     "source": "revise"}])
    oconn.insert("conversation_messages", [{"message_id": f"m-{item_id}", "item_id": item_id, "direction": "outbound"}])
    return item_id


@pytest.fixture
def world(monkeypatch):
    rconn, oconn = CascadingConn(), _outreach_fake_conn()
    monkeypatch.setattr(research_api.db, "connect", lambda *a, **k: rconn)
    monkeypatch.setattr(outreach_db, "connect", lambda *a, **k: oconn)
    monkeypatch.setattr(outreach_api.db, "connect", lambda *a, **k: oconn)
    outreach_http = TestClient(outreach_api.app)

    def client():
        real = OutreachClient("http://outreach.test")
        real._client = TestClient(outreach_api.app, base_url="http://outreach.test")
        return real

    monkeypatch.setattr(research_api, "_outreach_client", client)
    sent = []
    monkeypatch.setattr("outreach.pipeline.send_via_channel", lambda *a, **k: sent.append(a) or "id")
    for domain in ("a.com", "b.com"):
        seed(rconn, domain)
        seed_outreach(oconn, domain)
    return type("World", (), {"research": TestClient(research_api.app), "outreach": outreach_http,
                              "rconn": rconn, "oconn": oconn, "sent": sent})


def dashboard_views(world):
    """Every list the Dashboard fills from: Outreach's prospects, campaign boards and campaigns, Research's
    scores, saved list and contacts."""
    return {
        "prospects": [p["research_domain"] for p in world.outreach.get("/prospects").json()],
        "board": [i["research_domain"] for i in world.outreach.get("/campaigns/c1/items").json()],
        "campaigns": [c["campaign_id"] for c in world.outreach.get("/campaigns").json()],
        "scores": [s["domain"] for s in research_db.get_scores(world.rconn, "A")],
        "saved": [s["domain"] for s in research_db.get_saved(world.rconn)],
        "contacts": sorted({c["domain"] for d in ("a.com", "b.com") for c in research_db.get_contacts(world.rconn, d)}),
    }


def test_the_company_disappears_from_every_dashboard_list_and_the_other_stays(world):
    before = dashboard_views(world)
    assert sorted(before["prospects"]) == ["a.com", "b.com"] and sorted(before["board"]) == ["a.com", "b.com"]

    response = world.research.delete("/companies/a.com")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outreach"]["status"] == "ok" and body["outreach"]["items_removed"] == 1
    after = dashboard_views(world)
    assert after["prospects"] == ["b.com"]
    assert after["board"] == ["b.com"]
    assert after["campaigns"] == ["c1"]                       # the campaign itself stays
    assert after["scores"] == ["b.com"] and after["saved"] == ["b.com"] and after["contacts"] == ["b.com"]
    assert world.research.get("/companies/a.com/delete-plan").status_code == 404


def test_unrelated_records_are_byte_for_byte_untouched(world):
    def mine(conn, domain):
        return {t: [dict(r) for r in rows if domain in str(r)] for t, rows in conn.tables.items()
                if any(domain in str(r) for r in rows)}

    research_before, outreach_before = mine(world.rconn, "b.com"), mine(world.oconn, "b.com")
    world.research.delete("/companies/a.com")
    assert mine(world.rconn, "b.com") == research_before
    assert mine(world.oconn, "b.com") == outreach_before


def test_its_drafts_conversation_and_audit_rows_leave_with_it(world):
    world.research.delete("/companies/a.com")
    for table in ("outreach_events", "draft_versions", "conversation_messages", "outreach_items", "prospects"):
        assert not [r for r in world.oconn.tables.get(table, []) if "a.com" in str(r)], table
        assert [r for r in world.oconn.tables.get(table, []) if "b.com" in str(r)], table


def test_a_sent_email_blocks_the_delete_until_the_person_confirms_and_nothing_is_lost_meanwhile(world):
    seed_outreach(world.oconn, "a.com", stage="sent", campaign="c2")
    research_before = {t: list(rows) for t, rows in world.rconn.tables.items()}

    refused = world.research.delete("/companies/a.com")

    assert refused.status_code == 409 and "already sent or answered" in refused.json()["detail"]
    assert world.rconn.tables == research_before
    assert outreach_db.get_prospect(world.oconn, "a.com") is not None
    plan = world.research.get("/companies/a.com/delete-plan").json()
    assert plan["outreach"]["engaged_items"] == 1 and plan["outreach"]["items"] == 2

    done = world.research.delete("/companies/a.com?confirm_engaged=true")
    assert done.status_code == 200 and done.json()["outreach"]["engaged_items_removed"] == 1
    assert dashboard_views(world)["prospects"] == ["b.com"]


def test_a_down_outreach_deletes_nothing_in_either_system(world, monkeypatch):
    class Down(OutreachClient):
        def _delete(self, path):
            from csg.outreach_client import OutreachClientError
            raise OutreachClientError("unreachable", retryable=True)

    monkeypatch.setattr(research_api, "_outreach_client", lambda: Down("http://outreach.test"))
    research_before = {t: list(rows) for t, rows in world.rconn.tables.items()}
    outreach_before = {t: list(rows) for t, rows in world.oconn.tables.items()}

    response = world.research.delete("/companies/a.com")

    assert response.status_code == 502 and "Nothing was deleted" in response.json()["detail"]
    assert world.rconn.tables == research_before and world.oconn.tables == outreach_before


def test_the_deleted_company_can_be_imported_again_only_from_new_research(world):
    """Nothing in either system still names it, so a later run starts from scratch; deleting twice is harmless."""
    world.research.delete("/companies/a.com")
    assert world.research.delete("/companies/a.com").status_code == 404
    assert world.outreach.delete("/prospects/a.com").json()["found"] is False
    assert not [r for t in world.oconn.tables.values() for r in t if "a.com" in str(r)]
    assert not [r for t in world.rconn.tables.values() for r in t if r.get("domain") == "a.com"]


def test_no_email_is_sent_and_no_stage_changes(world):
    world.research.delete("/companies/a.com")
    assert world.sent == []
    assert [i["stage"] for i in world.outreach.get("/campaigns/c1/items").json()] == ["needs_review"]
