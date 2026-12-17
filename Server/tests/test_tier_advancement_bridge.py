"""The Top-N cap decides who crosses the Research -> Outreach bridge.

Ten companies are researched and scored; eight are Tier A/B; N = 5. Research's
real selection stage ranks and picks the top five, records that one selection,
and its real hand-off drives Outreach's real import and campaign code with it.
The company-detail route answers from the same record. The three Tier A/B
companies beyond the cap, and the Tier C and D companies, never advance, however
good their evidence or contacts. Selected companies advance whether or not they
have a contact, a qualification or strong evidence. All data is invented;
nothing is sent and no provider is called.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from csg import api, db, discover, handoff, jobs
from csg.config import load_config as load_research_config
from csg.models import Company
from outreach import db as outreach_db
from outreach import ingest, pipeline
from outreach.config import load_config
from outreach.research_client import ResearchClient

_spec = importlib.util.spec_from_file_location(
    "outreach_test_support",
    Path(__file__).resolve().parents[2] / "Outreach_Agent" / "tests" / "conftest.py")
support = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(support)

RUN = "run-78"
TOP_N = 5


def _person(domain):
    return {"email": f"pat@{domain}", "first_name": "Pat", "last_name": "Lee", "source": "hunter",
            "position": "Head of Talent", "verification": "valid"}


# domain -> (tier, score, has stored contact, strong research / qualified)
# Listed in rank order. Ranks 1-5 are the Top 5; b4, b5 and b6 are Tier A/B beyond the cap.
# A selected company with no contact keeps its place in the selection but is not handed to Outreach.
RUN_DATA = {
    "a1.example": ("A", 91.0, True, True),     # strong evidence + contact           -> pending
    "a2.example": ("A", 84.0, False, False),   # weak evidence, no contact           -> needs contact, not imported
    "b1.example": ("B", 72.0, True, False),    # weak evidence + contact             -> needs_review, address kept
    "b2.example": ("B", 70.0, False, True),    # strong evidence, no contact yet     -> needs contact, not imported
    "b3.example": ("B", 66.0, False, False),   # weak, no contact, not qualified     -> needs contact, not imported
    "b4.example": ("B", 61.0, True, False),    # beyond the cap, has a contact
    "b5.example": ("B", 55.0, True, True),     # beyond the cap, strong evidence + contact: passes every check
    "b6.example": ("B", 50.0, False, False),   # beyond the cap
    "c1.example": ("C", 40.0, True, True),     # Tier C with everything in order
    "d1.example": ("D", 12.0, False, False),
}
SELECTED = ["a1.example", "a2.example", "b1.example", "b2.example", "b3.example"]
BEYOND = ["b4.example", "b5.example", "b6.example"]
REACHABLE = [d for d in SELECTED if RUN_DATA[d][2]]      # selected and has a contact
WAITING = [d for d in SELECTED if not RUN_DATA[d][2]]    # selected, needs a contact
CORE = handoff.evidence_strength.CORE_FIELDS


def _strong_company(domain: str) -> Company:
    return Company(domain=domain, name=domain, research_outcomes={
        f: {"status": "accepted_and_mapped"} for f in CORE}, research_evidence=[
        {"field": f, "claim": {f: "builds data platforms"}, "source_url": f"https://{domain}/about",
         "source_tier": 1, "confidence": "high", "evidence_type": "direct"} for f in CORE])


class _Conn:
    def close(self):
        pass


class _Recorded:
    """The job checkpoint the selection is saved to and read back from."""

    def __init__(self):
        self.rows: dict = {}

    def save(self, key, status, payload):
        self.rows[key] = {"status": status, "payload": payload}
        return True

    def load(self, key):
        return self.rows.get(key)


@pytest.fixture
def research(monkeypatch):
    """Research's real routes and stages over invented stored rows."""
    rows = [{"domain": d, "run_id": RUN, "score": s, "tier": t, "metrics": {}, "dimensions": {}, "explanation": []}
            for d, (t, s, _, _) in RUN_DATA.items()]       # already in rank order (score, highest first)
    recorded = _Recorded()
    seen: dict = {}
    monkeypatch.setattr(db, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(db, "get_company",
                        lambda conn, d: _strong_company(d) if RUN_DATA[d][3] else Company(domain=d, name=d))
    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [dict(r) for r in rows if run_id == RUN])
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(db, "get_qualification", lambda conn, d, run: (
        {"pain_summary": "p", "recommended_angle": "a"} if RUN_DATA[d][3] else None))
    monkeypatch.setattr(db, "get_qualification_attempt", lambda *a: None)
    monkeypatch.setattr(db, "get_contacts", lambda conn, d: [_person(d)] if RUN_DATA[d][2] else [])
    monkeypatch.setattr(db, "latest_score_for_domain", lambda conn, d: next(dict(r) for r in rows if r["domain"] == d))
    monkeypatch.setattr(db, "latest_research_assessment", lambda *a: None)
    monkeypatch.setattr(jobs, "get_run_checkpoint",
                        lambda conn, run_id, key: recorded.load(key) if run_id == RUN else None)
    monkeypatch.setattr(jobs, "list_run_checkpoints", lambda conn, run_id, key: [])      # nobody was added

    async def qualify_run(conn, run_id, *, domains, **kwargs):
        seen["qualify"] = (run_id, list(domains))
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def discover_run(conn, domains, **kwargs):
        seen["contacts"] = list(domains)
        return {"found": len(domains), "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")
    return SimpleNamespace(recorded=recorded, seen=seen)


def _select(research, top_n=TOP_N):
    stats = discover.DiscoveryStats(region="US", run_id=RUN)
    asyncio.run(discover._auto_qualify_and_contact(
        None, RUN, top_n, stats, None, checkpoint_load=research.recorded.load,
        checkpoint_save=research.recorded.save))
    return stats


class _Client(ResearchClient):
    """Outreach's client, answered by the Research functions instead of HTTP."""

    def __init__(self, cfg=None):
        self.asked: list[str] = []

    def close(self):
        pass

    def advancement(self, run_id):
        answer = api.run_advancement(run_id)         # Research's own route: Outreach never selects
        return answer if answer["recorded"] else None

    def companies(self, run_id, **kwargs):
        return [{"domain": d, "tier": t, "score": s} for d, (t, s, _, _) in RUN_DATA.items()]

    def company_detail(self, run_id, domain):
        self.asked.append(domain)
        return json.loads(json.dumps(api.company_detail(run_id, domain), default=str))


@pytest.fixture
def outreach(monkeypatch, research):
    client = _Client()
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: client)
    monkeypatch.setattr(ingest, "draft_message", lambda *a, **k: SimpleNamespace(
        subject="s", body="b", personalized_from="qualification"))
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)
    cfg = load_config()
    cfg.raw["selection"] = {**cfg.raw.get("selection", {}), "require_contact_email": True, "min_score": None}
    conn = support.FakeConn()
    monkeypatch.setattr(outreach_db, "connect", lambda: conn)      # Outreach's routes use the fake store
    return SimpleNamespace(cfg=cfg, conn=conn, client=client, sent=sent)


class _DirectOutreach:
    """OutreachClient stand-in that calls Outreach's real import/campaign code."""

    ctx: SimpleNamespace = None
    calls: list = []

    def __init__(self, base):
        pass

    def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None):
        type(self).calls.append(("import", domains))
        imported, excluded = ingest.import_prospects(self.ctx.conn, self.ctx.cfg, run_id, tiers=tiers, domains=domains)
        return {"imported": len(imported), "domains": [p.research_domain for p in imported],
                "excluded_no_contact": excluded}

    def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
        type(self).calls.append(("campaign", domains))
        campaign, excluded = ingest.create_campaign_from_prospects(
            self.ctx.conn, self.ctx.cfg, name=name, research_run_id=research_run_id, tiers=tiers,
            campaign_id=campaign_id, limit=limit, domains=domains)
        items = outreach_db.list_items(self.ctx.conn, campaign_id=campaign.campaign_id)
        return {"campaign": campaign.model_dump(mode="json"), "item_count": len(items),
                "excluded_no_contact": excluded,
                "awaiting_contact": [{"domain": i.research_domain} for i in items if not i.to_email]}

    def close(self):
        pass


def _hand_off(monkeypatch, outreach, stats):
    import csg.outreach_client as outreach_client_mod

    _DirectOutreach.ctx, _DirectOutreach.calls = outreach, []
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", _DirectOutreach)
    monkeypatch.setenv("OUTREACH_API_BASE", "http://direct")
    asyncio.run(discover._handoff_to_outreach(load_research_config(), RUN, stats, None))


# --- the cap, end to end -----------------------------------------------------------------

def test_research_ranks_selects_and_records_the_top_five_and_drives_every_stage_with_them(research):
    stats = _select(research)

    assert stats.advanced_domains == SELECTED
    assert stats.not_advanced_beyond_cap == BEYOND            # still in the results, not advanced
    assert research.seen["qualify"] == (RUN, SELECTED)         # qualification: the top five, in rank order
    assert research.seen["contacts"] == SELECTED               # contact discovery: the same five
    assert research.recorded.rows[handoff.ADVANCEMENT_KEY]["payload"]["domains"] == SELECTED


def test_the_company_page_agrees_with_the_selection(research):
    _select(research)

    for domain in REACHABLE:
        detail = api.company_detail(RUN, domain)
        assert detail["handoff"]["ready"] is True and detail["handoff"]["advanced"] is True, domain
        assert detail["handoff"]["reasons"] == [], domain          # nothing but a missing contact holds one
    for domain in WAITING:
        got = api.company_detail(RUN, domain)["handoff"]
        assert got["ready"] is False and [r["code"] for r in got["reasons"]] == ["no_contact_email"], domain
    # beyond the cap: judged by the full rule, whatever the tier
    for domain in ("b4.example", "b6.example"):
        got = api.company_detail(RUN, domain)["handoff"]
        assert got["ready"] is False and got["advanced"] is False and got["reasons"], domain
    assert api.company_detail(RUN, "b5.example")["handoff"]["advanced"] is False   # ready only by passing every check
    for domain in ("c1.example", "d1.example"):
        assert api.company_detail(RUN, domain)["handoff"]["advanced"] is False


def test_without_a_recorded_selection_nobody_is_advanced_by_tier(research):
    for domain in ("a2.example", "b3.example"):
        got = api.company_detail(RUN, domain)["handoff"]
        assert got["ready"] is False and got["advanced"] is False


def test_the_hand_off_imports_and_prepares_exactly_the_top_five(monkeypatch, research, outreach):
    stats = _select(research)
    _hand_off(monkeypatch, outreach, stats)

    # one selection drove both calls
    assert _DirectOutreach.calls == [("import", SELECTED), ("campaign", SELECTED)]
    prospects = {p.research_domain: p for p in outreach_db.list_prospects(outreach.conn, run_id=RUN)}
    assert set(prospects) == set(REACHABLE)
    assert not set(BEYOND) & set(prospects)                    # not even b5, which passes every check
    assert {p.research_run_id for p in prospects.values()} == {RUN}
    assert outreach.client.asked == SELECTED                   # Outreach never read a company outside the selection

    campaign_id = stats.outreach["campaign_id"]
    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign_id)}
    assert set(items) == set(REACHABLE) and stats.outreach["item_count"] == len(REACHABLE)
    assert [x["domain"] for x in stats.outreach["excluded_no_contact"]] == WAITING
    assert "awaiting_contact" not in stats.outreach

    # strong research + contact -> the usual pending draft
    assert items["a1.example"].stage == "pending" and items["a1.example"].to_email == "pat@a1.example"
    # weak research + contact -> thin research advances (it is an advisory, never a blocker) but sets
    # review_required, so the draft is held for a person in needs_review with the address kept
    assert items["b1.example"].stage == "needs_review" and items["b1.example"].to_email == "pat@b1.example"
    # no contact -> no prospect and no item, whatever the tier or evidence
    assert not set(WAITING) & (set(prospects) | set(items))


def test_nothing_is_sent_by_advancing_and_a_contactless_item_cannot_be_released(monkeypatch, research, outreach):
    stats = _select(research)
    _hand_off(monkeypatch, outreach, stats)
    campaign_id = stats.outreach["campaign_id"]
    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign_id)}
    assert outreach.sent == []                                  # preparing the campaign emailed nobody

    pipeline.send_campaign(outreach.conn, outreach.cfg, campaign_id)    # a person starts a send
    # Only the strong-research draft is pending and sent. b1 has a contact but thin research
    # (review_required), so it stays in needs_review until a person approves it: never sent here.
    assert sorted(k["to_email"] for _, k in outreach.sent) == ["pat@a1.example"]
    assert items["b1.example"].stage == "needs_review"
    # a company with no contact has nothing to approve or send
    assert not set(WAITING) & set(items)


def api_approve(outreach, item_id):
    from outreach import api as outreach_api

    return outreach_api.approve_item(item_id)


def test_a_different_n_changes_the_selection_everywhere(monkeypatch, research, outreach):
    stats = _select(research, top_n=2)
    _hand_off(monkeypatch, outreach, stats)

    assert stats.advanced_domains == ["a1.example", "a2.example"]
    assert research.seen["qualify"][1] == research.seen["contacts"] == ["a1.example", "a2.example"]
    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn, run_id=RUN)} == {
        "a1.example"}
    assert stats.not_advanced_beyond_cap == ["b1.example", "b2.example", "b3.example",
                                             "b4.example", "b5.example", "b6.example"]


# --- manual, run-associated imports are held to the same record ---------------------------------

def test_a_manual_import_of_the_run_cannot_admit_a_beyond_cap_company(monkeypatch, research, outreach):
    """b5 has strong evidence, a contact and a qualification: it passes every readiness check. It is
    still outside the Top 5, so no manual import -- with or without `domains` -- can bring it in."""
    _select(research)
    assert api.company_detail(RUN, "b5.example")["handoff"]["ready"] is True       # by the full rule alone

    imported, excluded, blocked = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == REACHABLE
    assert [e["domain"] for e in excluded] == WAITING
    assert [b["domain"] for b in blocked] == BEYOND
    assert outreach.client.asked == SELECTED

    outreach.client.asked.clear()
    imported, _, blocked = ingest.import_prospects_detailed(
        outreach.conn, outreach.cfg, RUN, tiers=["A", "B"], domains=SELECTED[:2] + ["b5.example"])
    assert [p.research_domain for p in imported] == ["a1.example"]     # a2 needs a contact
    assert "b5.example" in {b["domain"] for b in blocked}
    assert "b5.example" not in outreach.client.asked

    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} == set(REACHABLE)
    campaign, _ = ingest.create_campaign_from_prospects(outreach.conn, outreach.cfg, research_run_id=RUN, tiers=["A", "B"])
    assert {i.research_domain for i in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)} == set(REACHABLE)


def test_a_run_with_no_recorded_selection_cannot_be_imported_by_hand(research, outreach):
    with pytest.raises(Exception, match="no recorded Top-N selection"):
        ingest.import_prospects(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    with pytest.raises(Exception, match="no recorded Top-N selection"):
        ingest.import_prospects(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"], domains=BEYOND)
    assert outreach_db.list_prospects(outreach.conn) == []
    assert outreach.client.asked == []


def test_a_command_line_run_records_the_same_selection_and_imports_the_same_five(monkeypatch, research, outreach):
    """No job to save a checkpoint through: the stage records a run-level record. Same selection,
    same import."""
    written = []
    monkeypatch.setattr(jobs, "record_run_checkpoint", lambda conn, run_id, key, payload, **kw: (
        written.append((run_id, key)), research.recorded.save(key, "done", payload)))

    stats = discover.DiscoveryStats(region="US", run_id=RUN)
    asyncio.run(discover._auto_qualify_and_contact(None, RUN, TOP_N, stats, None))     # CLI: no checkpoint hooks

    assert written == [(RUN, handoff.ADVANCEMENT_KEY)] and stats.advancement_recorded is True
    assert stats.advanced_domains == SELECTED
    imported, _, blocked = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == REACHABLE and [b["domain"] for b in blocked] == BEYOND


def test_a_resumed_run_hands_over_its_original_five_even_if_n_changed(monkeypatch, research, outreach):
    _select(research, top_n=TOP_N)
    stats = _select(research, top_n=2)                  # the resumed job is configured with a smaller N

    assert stats.advanced_domains == SELECTED
    _hand_off(monkeypatch, outreach, stats)
    assert _DirectOutreach.calls == [("import", SELECTED), ("campaign", SELECTED)]
    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} == set(REACHABLE)
