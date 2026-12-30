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
# A selected company with no contact advances like any other and waits in Outreach's Manual Review ("Contact needed").
RUN_DATA = {
    "a1.example": ("A", 91.0, True, True),     # strong evidence + contact           -> pending
    "a2.example": ("A", 84.0, False, False),   # weak evidence, no contact           -> imported, Contact needed
    "b1.example": ("B", 72.0, True, False),    # weak evidence + contact             -> needs_review, address kept
    "b2.example": ("B", 70.0, False, True),    # strong evidence, no contact yet     -> imported, Contact needed
    "b3.example": ("B", 66.0, False, False),   # weak, no contact, not qualified     -> imported, Contact needed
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
    """OutreachClient stand-in that calls Outreach's real import/campaign code.

    Mirrors the real flow exactly: the hand-off creates the (possibly empty)
    campaign first, then imports every selected company STRAIGHT INTO it (an import
    with a campaign_id imports + cards + reconciles in one job, like
    ``outreach.api._run_import_job``). ``create_campaign`` ensures the campaign row;
    ``import_prospects`` imports, cards via ``add_prospects_to_campaign`` and returns
    the ``reconciliation`` block the hand-off uses to tell complete from incomplete.
    """

    ctx: SimpleNamespace = None
    calls: list = []

    def __init__(self, base):
        pass

    def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
        type(self).calls.append(("campaign", domains))
        campaign, excluded = ingest.create_campaign_from_prospects(
            self.ctx.conn, self.ctx.cfg, name=name, research_run_id=research_run_id, tiers=tiers,
            campaign_id=campaign_id, limit=limit, domains=domains)
        items = outreach_db.list_items(self.ctx.conn, campaign_id=campaign.campaign_id)
        return {"campaign": campaign.model_dump(mode="json"), "item_count": len(items),
                "excluded_no_contact": excluded,
                "awaiting_contact": [{"domain": i.research_domain} for i in items if not i.to_email]}

    def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
        from outreach import api as outreach_api
        type(self).calls.append(("import", domains))
        imported, excluded, _blocked, fetch_failed = ingest.import_prospects_detailed(
            self.ctx.conn, self.ctx.cfg, run_id, tiers=tiers, domains=domains)
        result = {"imported": len(imported), "domains": [p.research_domain for p in imported],
                  "excluded_no_contact": excluded, "fetch_failed": fetch_failed}
        if campaign_id:
            ingest.add_prospects_to_campaign(
                self.ctx.conn, self.ctx.cfg, campaign_id,
                domains=[p.research_domain for p in imported], tiers=tiers)
            result["reconciliation"] = outreach_api._reconcile_campaign(
                self.ctx.conn, campaign_id, selected=domains,
                fetch_failed=[f["domain"] for f in fetch_failed])
        return result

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
        assert detail["handoff"]["reasons"] == [], domain
    for domain in WAITING:
        # no contact does not hold a selected company: it advances, with the missing contact noted beside it
        got = api.company_detail(RUN, domain)["handoff"]
        assert got["ready"] is True and got["advanced"] is True and got["reasons"] == [], domain
        assert "no_contact_email" in [a["code"] for a in got["advisories"]], domain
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

    # one selection drove both calls -- the campaign is created first, then the import cards into it
    assert _DirectOutreach.calls == [("campaign", SELECTED), ("import", SELECTED)]
    prospects = {p.research_domain: p for p in outreach_db.list_prospects(outreach.conn, run_id=RUN)}
    assert set(prospects) == set(SELECTED)                     # with or without a contact
    assert not set(BEYOND) & set(prospects)                    # not even b5, which passes every check
    assert {p.research_run_id for p in prospects.values()} == {RUN}
    assert outreach.client.asked == SELECTED                   # Outreach never read a company outside the selection

    campaign_id = stats.outreach["campaign_id"]
    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign_id)}
    assert set(items) == set(SELECTED) and stats.outreach["item_count"] == len(SELECTED)
    assert stats.outreach["excluded_no_contact"] == []
    # the list comes from the board order (newest card first); which card was made first is not what this checks
    assert sorted(x["domain"] for x in stats.outreach["awaiting_contact"]) == sorted(WAITING)

    # strong research + contact -> nothing holds it, and it still starts in Manual Review (only a person's
    # approval makes an item pending)
    assert items["a1.example"].stage == "needs_review" and items["a1.example"].to_email == "pat@a1.example"
    # weak research + contact -> thin research advances (it is an advisory, never a blocker) but sets
    # review_required, so the draft is held for a person in needs_review with the address kept
    assert items["b1.example"].stage == "needs_review" and items["b1.example"].to_email == "pat@b1.example"
    # no contact -> a prospect and an item in Manual Review with nobody to write to, whatever the tier or evidence
    for domain in WAITING:
        assert items[domain].stage == "needs_review" and items[domain].to_email is None, domain
        assert prospects[domain].contact_email is None and prospects[domain].tier == RUN_DATA[domain][0], domain


def test_nothing_is_sent_by_advancing_and_a_contactless_item_cannot_be_released(monkeypatch, research, outreach):
    stats = _select(research)
    _hand_off(monkeypatch, outreach, stats)
    campaign_id = stats.outreach["campaign_id"]
    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign_id)}
    assert outreach.sent == []                                  # preparing the campaign emailed nobody

    pipeline.send_campaign(outreach.conn, outreach.cfg, campaign_id)    # a person starts a send
    assert outreach.sent == []                                  # nothing is approved, so nothing goes, a1 included
    api_approve(outreach, items["a1.example"].item_id)          # the person approves the strong-research draft
    pipeline.send_campaign(outreach.conn, outreach.cfg, campaign_id)
    # Only the approved draft is sent. b1 has a contact but thin research (review_required), so it stays in
    # needs_review until a person approves it: never sent here.
    assert sorted(k["to_email"] for _, k in outreach.sent) == ["pat@a1.example"]
    assert outreach_db.get_item(outreach.conn, items["b1.example"].item_id).stage == "needs_review"
    # a company with no contact has nothing to approve or send: still in Manual Review, and approval is refused
    from fastapi import HTTPException

    for domain in WAITING:
        assert outreach_db.get_item(outreach.conn, items[domain].item_id).stage == "needs_review", domain
        with pytest.raises(HTTPException):
            api_approve(outreach, items[domain].item_id)


def api_approve(outreach, item_id):
    from outreach import api as outreach_api

    return outreach_api.approve_item(item_id)


def test_a_different_n_changes_the_selection_everywhere(monkeypatch, research, outreach):
    stats = _select(research, top_n=2)
    _hand_off(monkeypatch, outreach, stats)

    assert stats.advanced_domains == ["a1.example", "a2.example"]
    assert research.seen["qualify"][1] == research.seen["contacts"] == ["a1.example", "a2.example"]
    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn, run_id=RUN)} == {
        "a1.example", "a2.example"}
    assert stats.not_advanced_beyond_cap == ["b1.example", "b2.example", "b3.example",
                                             "b4.example", "b5.example", "b6.example"]


# --- manual, run-associated imports are held to the same record ---------------------------------

def test_a_manual_import_of_the_run_cannot_admit_a_beyond_cap_company(monkeypatch, research, outreach):
    """b5 has strong evidence, a contact and a qualification: it passes every readiness check. It is
    still outside the Top 5, so no manual import -- with or without `domains` -- can bring it in."""
    _select(research)
    assert api.company_detail(RUN, "b5.example")["handoff"]["ready"] is True       # by the full rule alone

    imported, excluded, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == SELECTED
    assert excluded == []
    assert [b["domain"] for b in blocked] == BEYOND
    assert outreach.client.asked == SELECTED

    outreach.client.asked.clear()
    imported, _, blocked, _ = ingest.import_prospects_detailed(
        outreach.conn, outreach.cfg, RUN, tiers=["A", "B"], domains=SELECTED[:2] + ["b5.example"])
    assert [p.research_domain for p in imported] == ["a1.example", "a2.example"]     # a2 has no contact: still imported
    assert "b5.example" in {b["domain"] for b in blocked}
    assert "b5.example" not in outreach.client.asked

    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} == set(SELECTED)
    campaign, _ = ingest.create_campaign_from_prospects(outreach.conn, outreach.cfg, research_run_id=RUN, tiers=["A", "B"])
    assert {i.research_domain for i in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)} == set(SELECTED)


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
    imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == SELECTED and [b["domain"] for b in blocked] == BEYOND


def test_a_resumed_run_hands_over_its_original_five_even_if_n_changed(monkeypatch, research, outreach):
    monkeypatch.setattr(discover.db, "outside_marks", lambda *a, **k: {})
    _select(research, top_n=TOP_N)
    stats = _select(research, top_n=2)                  # the resumed job is configured with a smaller N

    assert stats.advanced_domains == SELECTED
    _hand_off(monkeypatch, outreach, stats)
    assert _DirectOutreach.calls == [("campaign", SELECTED), ("import", SELECTED)]
    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} == set(SELECTED)


def test_a_company_with_no_contact_is_finished_by_a_person_without_running_research_again(monkeypatch, research, outreach):
    """The whole path on the real Research routes and the real Outreach code: a selected company Hunter found nobody
    for is handed over, a person adds the contact and writes the email, and only their approval makes it sendable.
    Nothing in Research runs a second time and nothing is sent."""
    from outreach import api as outreach_api

    stats = _select(research)
    _hand_off(monkeypatch, outreach, stats)
    campaign_id = stats.outreach["campaign_id"]
    item = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign_id)}["b2.example"]
    assert item.stage == "needs_review" and item.to_email is None
    research_before = dict(research.seen)
    tier_before = api.company_detail(RUN, "b2.example")["score"]

    outreach_api.add_manual_contact(item.item_id, outreach_api.ManualContactRequest(
        name="Riley Chen", position="Head of Talent Acquisition", email="riley@b2.example",
        subject="Platform hiring at b2", body="Hi Riley,\n\nWritten by hand."))
    got = outreach_db.get_item(outreach.conn, item.item_id)
    assert got.stage == "needs_review" and got.to_email == "riley@b2.example"      # not approved by being added
    assert outreach_db.get_prospect(outreach.conn, "b2.example").tier == "B"
    assert outreach.sent == []

    assert outreach_api.approve_item(item.item_id) == {"status": "ok"}               # the person's own step
    assert outreach_db.get_item(outreach.conn, item.item_id).stage == "pending" and outreach.sent == []
    pipeline.send_campaign(outreach.conn, outreach.cfg, campaign_id)
    assert [k["to_email"] for _, k in outreach.sent if k["to_email"] == "riley@b2.example"] == ["riley@b2.example"]

    assert research.seen == research_before                                          # no qualification, no Hunter
    assert api.company_detail(RUN, "b2.example")["score"] == tier_before             # score and tier untouched
