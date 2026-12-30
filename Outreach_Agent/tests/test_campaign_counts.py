"""The campaigns list says how many companies each campaign holds now, whatever its name says."""

from outreach import api, db
from outreach.models import Campaign


def test_the_list_counts_the_cards_each_campaign_holds_now(conn, monkeypatch):
    for cid in ("one", "empty"):
        db.create_campaign(conn, Campaign(campaign_id=cid, name="GA — 10 Tier B (Dec 30, 2026)", selection={}))
    conn.upsert("outreach_items", [{"item_id": f"i{n}", "campaign_id": "one", "research_domain": f"c{n}.com",
                                    "stage": "needs_review", "channel": "email"} for n in range(3)], on_conflict="item_id")
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    counts = {c["campaign_id"]: c["item_count"] for c in api.list_campaigns()}
    assert counts == {"one": 3, "empty": 0}
