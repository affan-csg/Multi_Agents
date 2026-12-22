"""The companies Research selected (its Top N) are imported and prepared whether or
not a contact email has been found yet; nobody else is, and Outreach applies no
selection of its own. Invented data, no network.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from outreach import api, db
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem
from outreach.research_client import ResearchClient, advances


# --- what Research hands over ----------------------------------------------------

def test_research_decides_and_an_older_response_falls_back_to_outreach_ready():
    assert advances({"handoff": {"ready": True}, "outreach_ready": False}) is True
    assert advances({"handoff": {"ready": False}, "outreach_ready": True}) is False
    assert advances({"outreach_ready": True}) is True   # Research Agent without the handoff field
    assert advances({"outreach_ready": False}) is False
    assert advances({}) is False


class _Client(ResearchClient):
    """The client's real selection over canned Research answers."""

    def __init__(self, rows, details, selection="all"):
        self._rows, self._details = rows, details
        # the run's recorded Top-N selection as Research reports it: a list, or None for "none recorded"
        self.selection = [r["domain"] for r in rows] if selection == "all" else selection
        self.asked: list[tuple[str, str]] = []

    def close(self):
        pass

    def advancement(self, run_id):
        return None if self.selection is None else {"recorded": True, "domains": self.selection}

    def companies(self, run_id, **kwargs):
        return self._rows

    def company_detail(self, run_id, domain):
        self.asked.append((run_id, domain))
        return self._details[domain]


def _detail(domain, *, ready, contact):
    return {"company": {"domain": domain, "name": domain}, "contacts": [{"email": f"x@{domain}"}] if contact else [],
            "outreach_ready": contact, "handoff": {"ready": ready, "advanced": ready, "reasons": [], "advisories": []}}


def test_the_client_keeps_every_company_research_hands_over_contact_or_not_and_reports_the_rest():
    rows = [
        {"domain": "a-no-contact.com", "tier": "A", "score": 90},
        {"domain": "b-no-contact.com", "tier": "B", "score": 80},
        {"domain": "c-no-contact.com", "tier": "C", "score": 70},
        {"domain": "c-contact.com", "tier": "C", "score": 60},
    ]
    details = {
        "a-no-contact.com": _detail("a-no-contact.com", ready=True, contact=False),
        "b-no-contact.com": _detail("b-no-contact.com", ready=True, contact=False),
        "c-no-contact.com": _detail("c-no-contact.com", ready=False, contact=False),
        "c-contact.com": _detail("c-contact.com", ready=True, contact=True),
    }
    client = _Client(rows, details)

    kept, excluded = client.qualified_prospects("run-9", tiers=["A", "B", "C"])

    # Research decides who is handed over; a missing address is no part of it, so a company it reports ready
    # is imported with or without one, and only the one it holds back is reported as left out
    assert [d["company"]["domain"] for d in kept] == ["a-no-contact.com", "b-no-contact.com", "c-contact.com"]
    assert [e["domain"] for e in excluded] == ["c-no-contact.com"]
    # every company is read under the run it was asked for
    assert {run for run, _ in client.asked} == {"run-9"}


# --- the campaign response and approval ---------------------------------------------

def test_campaign_response_lists_items_prepared_without_a_contact(monkeypatch):
    campaign = Campaign(campaign_id="c1", research_run_id="run-1", name="n")
    items = [
        OutreachItem(item_id="i1", campaign_id="c1", research_domain="has.com", stage="pending", to_email="p@has.com"),
        OutreachItem(item_id="i2", campaign_id="c1", research_domain="wait.com", stage="needs_review"),
    ]
    monkeypatch.setattr(api.db, "connect", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(db, "list_items", lambda *a, **k: items)
    monkeypatch.setattr(api, "load_config", lambda: object())
    monkeypatch.setattr(api.ingest, "create_campaign_from_prospects", lambda *a, **k: (campaign, []))

    result = api.create_campaign(api.CampaignCreateRequest(research_run_id="run-1", tiers=["A", "B"]))

    assert result["item_count"] == 2
    assert result["awaiting_contact"] == [{"domain": "wait.com"}]
    assert result["excluded_no_contact"] == []


def _approve(monkeypatch, item, prospect):
    moved = []
    monkeypatch.setattr(api.db, "connect", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(db, "get_item", lambda *a: item)
    monkeypatch.setattr(db, "get_prospect", lambda *a: prospect)
    monkeypatch.setattr(db, "set_stage", lambda conn, item_id, stage, **k: moved.append((item_id, stage)))
    monkeypatch.setattr(db, "update_item_fields", lambda conn, item_id, **fields: None)
    return moved


def test_an_item_with_no_contact_cannot_be_approved_into_pending(monkeypatch):
    item = OutreachItem(item_id="i1", campaign_id="c1", research_domain="wait.com", stage="needs_review")
    moved = _approve(monkeypatch, item, ImportedProspect(research_domain="wait.com", tier="A"))

    with pytest.raises(HTTPException) as err:
        api.approve_item("i1")

    assert err.value.status_code == 400 and "no contact email" in err.value.detail
    assert moved == []


def test_an_item_with_a_contact_is_still_approved_by_a_person(monkeypatch):
    item = OutreachItem(item_id="i1", campaign_id="c1", research_domain="has.com", stage="needs_review",
                        to_email="p@has.com")
    moved = _approve(monkeypatch, item, ImportedProspect(research_domain="has.com", tier="A",
                                                         contact_email="p@has.com"))

    assert api.approve_item("i1") == {"status": "ok"}
    assert moved == [("i1", "pending")]


def test_an_item_whose_prospect_gained_a_contact_since_can_be_approved(monkeypatch):
    item = OutreachItem(item_id="i1", campaign_id="c1", research_domain="late.com", stage="needs_review")
    moved = _approve(monkeypatch, item, ImportedProspect(research_domain="late.com", tier="A",
                                                         contact_email="p@late.com"))

    assert api.approve_item("i1") == {"status": "ok"}
    assert moved == [("i1", "pending")]


def test_default_selection_config_is_unchanged():
    """Nothing in the sending configuration moved: selection still requires a
    contact email for the tiers that are not advanced on their tier."""
    cfg = load_config()
    assert cfg.selection.get("require_contact_email", True) is True


RANKED = [("a1", "A"), ("a2", "A"), ("b1", "B"), ("b2", "B"), ("b3", "B"),
          ("b4", "B"), ("b5", "B"), ("b6", "B"), ("c1", "C"), ("d1", "D")]
TOP5 = [f"{d}.com" for d, _ in RANKED[:5]]


def _ten(ready_beyond_cap=True):
    """10 companies, 8 Tier A/B, N = 5. Every Tier A/B company reports ready -- the
    three beyond the cap pass every readiness check on their own."""
    rows = [{"domain": f"{d}.com", "tier": t, "score": 100 - i} for i, (d, t) in enumerate(RANKED)]
    details = {r["domain"]: {**_detail(r["domain"], ready=True, contact=True),
                             "score": {"tier": r["tier"], "score": r["score"]}} for r in rows}
    return rows, details


def test_a_run_associated_import_reads_and_admits_only_the_recorded_selection():
    rows, details = _ten()
    client = _Client(rows, details, selection=TOP5)

    kept, excluded = client.qualified_prospects("run-9", tiers=["A", "B"], domains=TOP5)

    assert [d["company"]["domain"] for d in kept] == TOP5
    assert [d for _, d in client.asked] == TOP5               # the other Tier A/B were never even read
    assert excluded == []
    assert [b["domain"] for b in client.blocked_outside_top_n] == ["b4.com", "b5.com", "b6.com"]


def test_omitting_domains_is_not_a_way_past_the_cap():
    """A manual import with no `domains` is held to the same recorded selection, even though
    three beyond-cap companies pass every readiness check."""
    rows, details = _ten()
    client = _Client(rows, details, selection=TOP5)

    kept, _ = client.qualified_prospects("run-9", tiers=["A", "B"])          # no domains
    assert [d["company"]["domain"] for d in kept] == TOP5
    assert not {"b4.com", "b5.com", "b6.com"} & {d for _, d in client.asked}
    assert {b["reason"] for b in client.blocked_outside_top_n} == {"outside_top_n"}

    # ... and without the contact requirement too
    kept, _ = _Client(rows, details, selection=TOP5).qualified_prospects(
        "run-9", tiers=["A", "B"], require_contact_email=False)
    assert [d["company"]["domain"] for d in kept] == TOP5


def test_naming_a_beyond_cap_company_in_domains_blocks_it():
    rows, details = _ten()
    client = _Client(rows, details, selection=TOP5)

    kept, _ = client.qualified_prospects("run-9", tiers=["A", "B"], domains=TOP5[:2] + ["b5.com", "nope.com"])

    assert [d["company"]["domain"] for d in kept] == TOP5[:2]
    assert {"b5.com", "nope.com"} <= {b["domain"] for b in client.blocked_outside_top_n}
    assert "b5.com" not in {d for _, d in client.asked}


@pytest.mark.parametrize("domains", [None, TOP5])
def test_a_run_without_a_recorded_selection_cannot_be_imported(domains):
    rows, details = _ten()
    client = _Client(rows, details, selection=None)

    with pytest.raises(Exception, match="no recorded Top-N selection"):
        client.qualified_prospects("run-9", tiers=["A", "B"], domains=domains)
    assert client.asked == []


def test_an_older_research_agent_without_the_route_is_treated_as_no_selection(monkeypatch):
    from outreach.research_client import ResearchClientError

    client = ResearchClient.__new__(ResearchClient)

    def not_found(path, **params):
        raise ResearchClientError("GET http://r/runs/run-9/advancement -> 404: Not Found")

    monkeypatch.setattr(client, "_get", not_found)
    assert client.advancement("run-9") is None
    monkeypatch.setattr(client, "_get", lambda path, **p: {"recorded": False, "domains": []})
    assert client.advancement("run-9") is None
    monkeypatch.setattr(client, "_get", lambda path, **p: {"recorded": True, "domains": ["a.com"]})
    assert client.advancement("run-9")["domains"] == ["a.com"]

    def down(path, **params):
        raise ResearchClientError("Research Agent API unreachable at http://r: boom")

    monkeypatch.setattr(client, "_get", down)
    with pytest.raises(ResearchClientError):                  # an unreachable Research fails loudly, not open
        client.advancement("run-9")


# --- through Outreach's real import and campaign code ----------------------------------------

@pytest.fixture
def imports(conn, monkeypatch):
    from outreach import ingest

    rows, details = _ten()
    client = _Client(rows, details, selection=TOP5)
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: client)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: SimpleNamespace(
        subject="s", body="b", personalized_from="qualification"))
    cfg = load_config()
    cfg.raw["selection"] = {**cfg.raw.get("selection", {}), "min_score": None}
    return SimpleNamespace(client=client, cfg=cfg, conn=conn, ingest=ingest, details=details)


def test_manual_import_of_a_run_caches_only_the_selection_and_reports_the_rest(imports):
    imported, excluded, blocked, _ = imports.ingest.import_prospects_detailed(
        imports.conn, imports.cfg, "run-9", tiers=["A", "B"])          # a manual import: no domains

    assert [p.research_domain for p in imported] == TOP5
    assert {p.research_domain for p in db.list_prospects(imports.conn)} == set(TOP5)
    assert [b["domain"] for b in blocked] == ["b4.com", "b5.com", "b6.com"]
    # the 2-tuple form used elsewhere gives the same companies
    assert [p.research_domain for p in imports.ingest.import_prospects(
        imports.conn, imports.cfg, "run-9", tiers=["A", "B"])[0]] == TOP5


def test_a_manual_import_of_a_run_with_no_selection_caches_nothing(imports):
    imports.client.selection = None
    with pytest.raises(Exception, match="no recorded Top-N selection"):
        imports.ingest.import_prospects(imports.conn, imports.cfg, "run-9", tiers=["A", "B"])
    assert db.list_prospects(imports.conn) == []


def test_a_beyond_cap_prospect_already_cached_is_not_prepared_by_a_run_campaign(imports):
    """Even a prospect that reached the cache some other way (an import from before the selection
    existed) is never inferred to be authorized by its tier."""
    db.upsert_prospect(imports.conn, ImportedProspect(
        research_domain="b5.com", research_run_id="run-9", tier="B", score=55, contact_email="pat@b5.com",
        raw_prospect={"handoff": {"ready": True}}))                         # ready, but never marked advanced
    imports.ingest.import_prospects(imports.conn, imports.cfg, "run-9", tiers=["A", "B"])

    campaign, _ = imports.ingest.create_campaign_from_prospects(
        imports.conn, imports.cfg, research_run_id="run-9", tiers=["A", "B"])
    items = {i.research_domain for i in db.list_items(imports.conn, campaign_id=campaign.campaign_id)}

    assert items == set(TOP5)
