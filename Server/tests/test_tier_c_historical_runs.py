"""The two completed GA runs (17 and 18 December) hand their Tier C companies to Outreach, and so does a future run.

Both runs recorded an "All Tier A + B" selection, so their Tier C companies never advanced. The data below has the
shape of those runs (same run ids, same Tier C companies and scores, a recorded A/B selection, an existing campaign
per run, no contact and no qualification for any Tier C company); the A/B contents are invented. Research's real
routes and the real ``csg.tier_c`` record drive Outreach's real import and "add to campaign" code, with the shipped
``outreach.yaml`` (the score cutoff is NOT neutralised). Pinned here:

* before the Tier C record is written, Outreach refuses every Tier C company (the selection is final);
* after it, they are imported and added to their own run's existing campaign, in Manual Review;
* the existing A/B items, their stages (including ``sent``), recipients, drafts and history are untouched;
* Tier D never enters, whatever its score; nothing is approved, moved to Pending or sent;
* nothing is researched, rescored, qualified or searched for a contact, and no model is asked by Research;
* a future run that selected "All Tier A + B + C" passes the same filters without any extra step.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from csg import api, contacts as contacts_mod, db, discover, handoff, jobs, qualify as qualify_mod, tier_c
from csg.models import Company
from outreach import api as outreach_api
from outreach import db as outreach_db
from outreach import draft_quality, ingest, pipeline, quality_gate
from outreach.models import OutreachEvent
from outreach.config import load_config
from outreach.research_client import ResearchClient

_spec = importlib.util.spec_from_file_location(
    "outreach_test_support",
    Path(__file__).resolve().parents[2] / "Outreach_Agent" / "tests" / "conftest.py")
support = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(support)

LATEST = "disc-e0c89cf2fef04ab3a978f58a7929e7c5"      # 18 Dec
PREVIOUS = "disc-31dc04233fc646b1b978df4e33ac57b0"    # 17 Dec

# run -> {domain: (tier, score)} in rank order (score, highest first), then the recorded A/B selection.
RUNS = {
    LATEST: {
        "deposco.com": ("B", 59.0), "coreview.com": ("B", 57.5), "florencehc.com": ("B", 56.0),
        "nucleussec.com": ("B", 55.0), "trellahealth.com": ("B", 54.0), "cardlytics.com": ("B", 53.0),
        "flocksafety.com": ("B", 52.0), "roadie.com": ("B", 50.5),
        "oversight.com": ("C", 49.9), "answerrocket.com": ("C", 49.8), "finquery.com": ("C", 47.4),
        "tractian.com": ("C", 44.3), "vikingcloud.com": ("C", 41.4), "greyorange.com": ("C", 37.4),
        "d-edge.example": ("D", 34.5), "d-low.example": ("D", 20.0),
    },
    PREVIOUS: {
        "pindrop.com": ("A", 74.0), "onetrust.com": ("B", 66.0), "callrail.com": ("B", 63.0),
        "greenlight.com": ("B", 61.0), "fullstory.com": ("B", 58.0), "salesloft.com": ("B", 56.0),
        "beyondtrust.com": ("B", 53.0), "evidentid.com": ("B", 51.0),
        "calendly.com": ("C", 43.8), "codoxo.com": ("C", 42.9), "apptega.com": ("C", 36.9),
        "relaypayments.com": ("C", 36.5),
        "d-edge2.example": ("D", 34.2), "d-low2.example": ("D", 15.0),
    },
}


def _of(run, tier):
    return [d for d, (t, _) in RUNS[run].items() if t == tier]


SELECTION = {run: _of(run, "A") + _of(run, "B") for run in RUNS}
TIER_C = {run: _of(run, "C") for run in RUNS}
TIER_D = {run: _of(run, "D") for run in RUNS}
ALL_RUNS = {d: run for run, rows in RUNS.items() for d in rows}


def _tier(domain):
    return RUNS[ALL_RUNS[domain]][domain][0]


def _person(domain):
    return {"email": f"pat@{domain}", "first_name": "Pat", "last_name": "Lee", "source": "hunter",
            "position": "Head of Talent", "verification": "valid"}


class _Conn:
    def close(self):
        pass


class _Records:
    """Research's run records: the recorded selections, and what is appended beside them."""

    def __init__(self):
        self.selection: dict[str, dict] = {}
        self.appended: list[tuple[str, str, dict]] = []

    def get(self, conn, run_id, key):
        return self.selection.get(run_id) if key == handoff.ADVANCEMENT_KEY else None

    def listed(self, conn, run_id, key):
        return [{"payload": p} for r, k, p in self.appended if r == run_id and k == key]

    def record(self, conn, run_id, key, payload, **kw):
        self.appended.append((run_id, key, payload))
        return {"job_id": "job-x"}


@pytest.fixture
def research(monkeypatch):
    """Research's real routes over invented stored rows; any step that researches, qualifies or searches fails."""
    records = _Records()
    for run, domains in SELECTION.items():
        records.selection[run] = {"status": "done", "payload": {
            "run_id": run, "top_n": len(domains), "domains": list(domains), "beyond_cap": [], "tiers": "AB"}}
    rows = {run: [{"domain": d, "run_id": run, "tier": t, "score": s, "metrics": {}, "dimensions": {},
                   "explanation": []} for d, (t, s) in scored.items()] for run, scored in RUNS.items()}

    monkeypatch.setattr(db, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [dict(r) for r in rows.get(run_id, [])])
    monkeypatch.setattr(db, "get_company", lambda conn, d: Company(domain=d, name=d) if d in ALL_RUNS else None)
    monkeypatch.setattr(db, "load_suppression", lambda conn: set())
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(db, "get_qualification", lambda conn, d, run: (
        {"pain_summary": "p", "recommended_angle": "a"} if _tier(d) in ("A", "B") else None))
    monkeypatch.setattr(db, "get_qualification_attempt", lambda *a: None)
    monkeypatch.setattr(db, "get_contacts", lambda conn, d: [_person(d)] if _tier(d) in ("A", "B") else [])
    monkeypatch.setattr(db, "latest_score_for_domain", lambda conn, d: next(
        dict(r) for rs in rows.values() for r in rs if r["domain"] == d))
    monkeypatch.setattr(db, "latest_research_assessment", lambda *a: None)
    monkeypatch.setattr(jobs, "get_run_checkpoint", records.get)
    monkeypatch.setattr(jobs, "list_run_checkpoints", records.listed)
    monkeypatch.setattr(jobs, "record_run_checkpoint", records.record)

    calls: list[str] = []

    def boom(name):
        def _fail(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} must not run: no research, scoring, qualification or contact search")
        return _fail
    monkeypatch.setattr(qualify_mod, "qualify_run", boom("qualify_run"))
    monkeypatch.setattr(contacts_mod, "discover_run", boom("discover_run"))
    monkeypatch.setattr(contacts_mod, "find_contacts", boom("find_contacts"), raising=False)
    return SimpleNamespace(records=records, rows=rows, calls=calls)


class _Client(ResearchClient):
    """Outreach's client, answered by Research's real routes instead of HTTP. ``companies`` filters like Research's."""

    def __init__(self, rows):
        self._rows = rows
        self.min_scores: list = []

    def close(self):
        pass

    def advancement(self, run_id):
        answer = api.run_advancement(run_id)
        return answer if answer["recorded"] else None

    def companies(self, run_id, *, min_score=None, **kwargs):
        self.min_scores.append(min_score)
        return [{"domain": r["domain"], "tier": r["tier"], "score": r["score"]} for r in self._rows[run_id]
                if min_score is None or r["score"] >= min_score]

    def company_detail(self, run_id, domain):
        return json.loads(json.dumps(api.company_detail(run_id, domain), default=str))


@pytest.fixture
def outreach(monkeypatch, research):
    client = _Client(research.rows)
    drafted: list[str] = []
    sent: list = []
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: client)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: (
        drafted.append(p.research_domain), SimpleNamespace(subject=f"Subject {p.research_domain}", body="Hi there,\n\nBody",
                                                           personalized_from="research_data"))[1])
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append((a, k)))
    cfg = load_config()                     # the shipped outreach.yaml: min_score 34, tiers A/B/C
    conn = support.FakeConn()
    monkeypatch.setattr(outreach_db, "connect", lambda: conn)
    return SimpleNamespace(cfg=cfg, conn=conn, client=client, drafted=drafted, sent=sent)


def _existing_campaign(outreach, run, *, sent):
    """The A/B campaign the run's own hand-off made (and, for 17 December, whose emails went out)."""
    ingest.import_prospects(outreach.conn, outreach.cfg, run, domains=SELECTION[run])
    campaign, _ = ingest.create_campaign_from_prospects(
        outreach.conn, outreach.cfg, research_run_id=run, domains=SELECTION[run], campaign_id=f"camp-{run[-6:]}")
    if sent:
        for item in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id):
            outreach_db.set_stage(outreach.conn, item.item_id, "pending", actor="user")
            outreach_db.set_stage(outreach.conn, item.item_id, "sent", actor="system")
    return campaign


def _snapshot(outreach, campaign_id):
    items = outreach_db.list_items(outreach.conn, campaign_id=campaign_id)
    return {i.item_id: (i.research_domain, i.stage, i.to_email, i.subject, i.body, i.personalized_from,
                        [(e.event_type, e.from_stage, e.to_stage, e.actor)
                         for e in outreach_db.list_events(outreach.conn, i.item_id)]) for i in items}


def _tier_c_import(outreach, run, campaign_id, monkeypatch):
    """The import the Dashboard / API runs: no tiers asked for, a named campaign, exactly these domains."""
    monkeypatch.setattr(outreach_api.jobs, "claim", lambda *a, **k: True)
    monkeypatch.setattr(outreach_api.Job, "publish", lambda self: None)
    monkeypatch.setattr(outreach_api.db, "connect", lambda: outreach.conn)
    job = outreach_api.Job(job_id="job-import", kind="import")
    outreach_api._run_import_job(job, outreach_api.ImportRequest(
        run_id=run, domains=TIER_C[run], campaign_id=campaign_id))
    return job


# --- the two historical runs -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("run,sent", [(LATEST, False), (PREVIOUS, True)], ids=["18-dec", "17-dec-already-sent"])
def test_before_the_record_is_written_outreach_refuses_every_tier_c_company(research, outreach, run, sent):
    _existing_campaign(outreach, run, sent=sent)

    imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, run, domains=TIER_C[run])

    assert imported == []
    assert {b["domain"] for b in blocked} == set(TIER_C[run]) and {b["reason"] for b in blocked} == {"outside_top_n"}
    assert not {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} & set(TIER_C[run])


@pytest.mark.parametrize("run,sent", [(LATEST, False), (PREVIOUS, True)], ids=["18-dec", "17-dec-already-sent"])
def test_each_run_adds_its_own_tier_c_companies_to_its_own_campaign_in_manual_review(
        monkeypatch, research, outreach, run, sent):
    campaign = _existing_campaign(outreach, run, sent=sent)
    other = LATEST if run == PREVIOUS else PREVIOUS
    other_campaign = _existing_campaign(outreach, other, sent=(other == PREVIOUS))
    before, other_before = _snapshot(outreach, campaign.campaign_id), _snapshot(outreach, other_campaign.campaign_id)
    drafted_before = list(outreach.drafted)

    assert tier_c.apply(None, run)["added"] == TIER_C[run]
    job = _tier_c_import(outreach, run, campaign.campaign_id, monkeypatch)

    assert job.status == "done", job.error
    assert job.result["imported"] == len(TIER_C[run]) and sorted(job.result["domains"]) == sorted(TIER_C[run])
    assert job.result["blocked_outside_top_n"] == [] and "campaign_error" not in job.result
    assert sorted(r["domain"] for r in job.result["campaign"]["added"]) == sorted(TIER_C[run])
    assert outreach.client.min_scores[-1] == 34                      # the shipped cutoff, from the shipped config

    after = _snapshot(outreach, campaign.campaign_id)
    new = {k: v for k, v in after.items() if k not in before}
    assert {v[0] for v in new.values()} == set(TIER_C[run])
    # Manual Review: no approval, no Pending, and no contact was invented (Research had none to give)
    assert {v[1] for v in new.values()} == {"needs_review"} and {v[2] for v in new.values()} == {None}
    # every existing A/B item is exactly as it was: stage (sent stays sent), recipient, draft and history
    assert {k: v for k, v in after.items() if k in before} == before
    assert _snapshot(outreach, other_campaign.campaign_id) == other_before      # the other run's campaign too
    assert sorted(outreach.drafted[len(drafted_before):]) == sorted(TIER_C[run])
    # the tier Research assigned is what Outreach stores; a score was never turned into a tier
    assert {outreach_db.get_prospect(outreach.conn, d).tier for d in TIER_C[run]} == {"C"}
    assert all(outreach_db.get_prospect(outreach.conn, d).advanced for d in TIER_C[run])
    assert outreach.sent == [] and research.calls == []


@pytest.mark.parametrize("run", [LATEST, PREVIOUS])
def test_tier_d_never_enters_even_when_asked_for_and_even_above_the_score_cutoff(monkeypatch, research, outreach, run):
    campaign = _existing_campaign(outreach, run, sent=False)
    tier_c.apply(None, run)
    assert not set(TIER_D[run]) & {c["domain"] for c in tier_c.plan(None, run)["candidates"]}

    for tiers in (None, ["A", "B", "C", "D"], ["D"]):
        ingest.import_prospects_detailed(outreach.conn, outreach.cfg, run, tiers=tiers, domains=TIER_D[run] + TIER_C[run])
    ingest.add_prospects_to_campaign(outreach.conn, outreach.cfg, campaign.campaign_id,
                                     domains=TIER_D[run], tiers=["A", "B", "C", "D"])

    assert not set(TIER_D[run]) & {p.research_domain for p in outreach_db.list_prospects(outreach.conn)}
    assert not set(TIER_D[run]) & {i.research_domain for i in outreach_db.list_items(outreach.conn)}
    edge = RUNS[run][next(d for d in TIER_D[run] if "edge" in d)][1]
    assert edge >= 34                                                # the score alone would have passed the cutoff


@pytest.mark.parametrize("run", [LATEST, PREVIOUS])
def test_the_company_page_agrees_and_nothing_about_the_scoring_changes(research, outreach, run):
    before = {d: api.company_detail(run, d)["score"] for d in TIER_C[run]}
    for d in TIER_C[run]:
        assert api.company_detail(run, d)["handoff"]["advanced"] is False          # not selected yet

    tier_c.apply(None, run)

    for d in TIER_C[run]:
        got = api.company_detail(run, d)
        assert got["handoff"]["advanced"] is True and got["handoff"]["ready"] is True, d
        assert "no_contact_email" in [a["code"] for a in got["handoff"]["advisories"]]
        assert got["score"] == before[d] and got["score"]["tier"] == "C"
        assert got["contacts"] == []                                                # nothing was invented
    for d in TIER_D[run]:
        assert api.company_detail(run, d)["handoff"]["advanced"] is False


@pytest.mark.parametrize("run", [LATEST, PREVIOUS])
def test_repeating_the_whole_step_changes_nothing(monkeypatch, research, outreach, run):
    campaign = _existing_campaign(outreach, run, sent=False)
    tier_c.apply(None, run)
    _tier_c_import(outreach, run, campaign.campaign_id, monkeypatch)
    settled = _snapshot(outreach, campaign.campaign_id)
    appended = len(research.records.appended)

    assert tier_c.apply(None, run)["added"] == []
    job = _tier_c_import(outreach, run, campaign.campaign_id, monkeypatch)

    assert job.status == "done" and job.result["campaign"]["added"] == []
    assert _snapshot(outreach, campaign.campaign_id) == settled and len(research.records.appended) == appended


# --- a future run ------------------------------------------------------------------------------------------------------

def test_a_future_run_that_selects_every_tier_a_b_and_c_company_reaches_a_campaign_with_no_extra_step(
        monkeypatch, research, outreach):
    """The hand-off asks Outreach for A, B and C with no cutoff of its own; the shipped 34 lets all of Tier C in."""
    import csg.outreach_client as outreach_client_mod

    run = LATEST
    research.records.selection.clear()                              # as a run that has not selected yet
    recorded: dict = {}
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")
    stats = discover.DiscoveryStats(region="GA", run_id=run)
    stats.auto_qualify_tiers = "ABC"                  # what run_discovery records before this stage
    qualified: list = []

    async def qualify_run(conn, run_id, *, domains, **kwargs):          # the stage's own call, for this test only
        qualified.append((list(domains), kwargs.get("tiers")))
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def discover_run(conn, domains, **kwargs):
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(qualify_mod, "qualify_run", qualify_run)
    monkeypatch.setattr(contacts_mod, "discover_run", discover_run)
    monkeypatch.setattr(jobs, "record_run_checkpoint", lambda conn, run_id, key, payload, **kw: (
        research.records.selection.__setitem__(run_id, {"status": "done", "payload": payload}), {"job_id": "j"})[1])
    asyncio.run(discover._auto_qualify_and_contact(None, run, 0, stats, None, tiers="ABC"))

    assert sorted(stats.advanced_domains) == sorted(d for d in RUNS[run] if _tier(d) != "D")
    assert qualified[0][1] == ["A", "B", "C"]                           # qualification is let through to Tier C

    class _Direct:
        def __init__(self, base):
            pass

        def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
            campaign, excluded = ingest.create_campaign_from_prospects(
                outreach.conn, outreach.cfg, name=name, research_run_id=research_run_id, tiers=tiers,
                campaign_id=campaign_id, limit=limit, domains=domains)
            items = outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)
            return {"campaign": campaign.model_dump(mode="json"), "item_count": len(items),
                    "excluded_no_contact": excluded, "awaiting_contact": []}

        def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
            from outreach import api as outreach_api
            recorded["tiers"] = list(tiers)
            imported, excluded, _blocked, fetch_failed = ingest.import_prospects_detailed(
                outreach.conn, outreach.cfg, run_id, tiers=tiers, domains=domains)
            result = {"imported": len(imported), "excluded_no_contact": excluded, "fetch_failed": fetch_failed}
            if campaign_id:
                ingest.add_prospects_to_campaign(
                    outreach.conn, outreach.cfg, campaign_id,
                    domains=[p.research_domain for p in imported], tiers=tiers)
                result["reconciliation"] = outreach_api._reconcile_campaign(
                    outreach.conn, campaign_id, selected=domains,
                    fetch_failed=[f["domain"] for f in fetch_failed])
            return result

        def close(self):
            pass

    monkeypatch.setattr(outreach_client_mod, "OutreachClient", _Direct)
    monkeypatch.setenv("OUTREACH_API_BASE", "http://direct")
    from csg.config import load_config as load_research_config
    asyncio.run(discover._handoff_to_outreach(load_research_config(), run, stats, None))

    assert recorded["tiers"] == ["A", "B", "C"]
    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn)}
    assert set(items) == {d for d in RUNS[run] if _tier(d) != "D"}
    assert {items[d].stage for d in TIER_C[run]} == {"needs_review"}
    assert outreach.sent == []


# --- the 17 December campaign: eight emails already sent --------------------------------------------------------------
#
# Adding four Manual Review cards to a campaign whose every email has gone out must leave what went out exactly as it
# is. Pinned at the connection, not through the code's own report: every row that existed before is still there,
# byte for byte, in every table (items, their approvals and send records, events, replies, follow-ups, prospects, the
# campaign itself); the only new rows are the four cards, their audit events and their prospects; and the code
# never updates or deletes anything. The campaign-wide draft checks that run after a card is made are shown to have
# actually run (their errors are swallowed by design), and the stale result left on a sent item is the trap they must
# step over.

def _sent_campaign(outreach, run):
    """The run's A/B campaign as 17 December left it: each email approved by a person for its address, then sent, with
    a send record, a reply and a follow-up on file, and a quality result recorded under older rules on one of them."""
    campaign = _existing_campaign(outreach, run, sent=False)
    conn = outreach.conn
    items = outreach_db.list_items(conn, campaign_id=campaign.campaign_id)
    for n, item in enumerate(items):
        outreach_db.set_stage(conn, item.item_id, "pending", actor="user", detail={"recipient": item.to_email})
        time.sleep(0.003)                                   # one audit event per millisecond, as in real use
        outreach_db.mark_sent(conn, item.item_id, provider_message_id=f"<sent-{n}@mail.example>",
                              sender_email="sender@csg.example")
        conn.insert("conversation_messages", [{"message_id": f"m-{n}", "item_id": item.item_id, "direction": "inbound",
                                               "body": "Thanks, not now.", "created_at": "2026-12-17T16:00:00+00:00"}])
        conn.insert("followup_attempts", [{"item_id": item.item_id, "followup_number": 1, "status": "sent"}])
    outreach_db.add_event(conn, OutreachEvent(
        event_id=f"{items[0].item_id}-quality-old", item_id=items[0].item_id, event_type=draft_quality.QUALITY_EVENT,
        detail={"errors": 0, "warnings": 0, "issues": [], "source": "campaign_creation", "rules": "0ld0rules000"}))
    stale = draft_quality.quality_by_item(conn, [items[0].item_id])[items[0].item_id]
    assert stale["stale"] is True                          # recorded under older rules: the check that would re-check it
    return campaign, [i.item_id for i in items]


def _rows(tables):
    return {t: Counter(json.dumps(r, sort_keys=True, default=str) for r in rows) for t, rows in tables.items()}


def _log_writes(conn):
    log = []
    for name in ("insert", "upsert", "update", "update_returning", "delete"):
        def wrapped(table, *args, _real=getattr(conn, name), _name=name, **kwargs):
            log.append((_name, table, args, kwargs))
            return _real(table, *args, **kwargs)
        setattr(conn, name, wrapped)
    return log


def _watch_the_campaign_checks(monkeypatch):
    seen = {}
    for module, name in ((quality_gate, "settle_campaign"), (draft_quality, "refresh_stale")):
        def spy(*args, _real=getattr(module, name), _name=name, **kwargs):
            try:
                out = _real(*args, **kwargs)
            except BaseException as exc:
                seen[_name] = {"raised": repr(exc)}
                raise
            seen[_name] = {"result": out, "kwargs": kwargs}
            return out
        monkeypatch.setattr(module, name, spy)
    return seen


def test_adding_tier_c_cards_to_the_campaign_whose_emails_were_sent_changes_nothing_that_was_sent(
        monkeypatch, research, outreach):
    campaign, sent_ids = _sent_campaign(outreach, PREVIOUS)
    conn = outreach.conn
    assert len(sent_ids) == 8 and {i.stage for i in outreach_db.list_items(conn, campaign_id=campaign.campaign_id)} == {"sent"}
    before_tables = copy.deepcopy(conn.tables)
    before_campaign = outreach_db.get_campaign(conn, campaign.campaign_id).model_dump(mode="json")
    log = _log_writes(conn)
    checks = _watch_the_campaign_checks(monkeypatch)

    tier_c.apply(None, PREVIOUS)
    job = _tier_c_import(outreach, PREVIOUS, campaign.campaign_id, monkeypatch)
    assert job.status == "done" and "campaign_error" not in job.result, job.error

    after = outreach_db.list_items(conn, campaign_id=campaign.campaign_id)
    new_ids = {i.item_id for i in after} - set(sent_ids)
    assert len(new_ids) == 4 and {i.research_domain for i in after if i.item_id in new_ids} == set(TIER_C[PREVIOUS])

    # the campaign-wide draft checks really ran, and looked only at the new cards
    assert "raised" not in checks["settle_campaign"] and "raised" not in checks["refresh_stale"], checks
    assert set(checks["settle_campaign"]["kwargs"]["item_ids"]) == new_ids
    assert {r["item_id"] for r in checks["refresh_stale"]["result"]["items"]} <= new_ids     # never the stale sent item

    # every row that existed is still there, unchanged, in every table
    gone_or_changed = {t: before - _rows(conn.tables).get(t, Counter()) for t, before in _rows(before_tables).items()}
    assert {t: c for t, c in gone_or_changed.items() if c} == {}
    # the only new rows are the four cards, their audit events and their prospects
    added = {t: rows - _rows(before_tables).get(t, Counter()) for t, rows in _rows(conn.tables).items()}
    added = {t: c for t, c in added.items() if c}
    # (the email lifecycle keeps each new card's FIRST draft as an append-only snapshot -- and only the new cards')
    assert set(added) <= {"outreach_items", "outreach_events", "prospects", "draft_snapshots"}, added
    assert {"outreach_items", "outreach_events", "prospects"} <= set(added), added
    assert {json.loads(r)["item_id"] for r in added.get("draft_snapshots", {})} <= new_ids
    assert {json.loads(r)["kind"] for r in added.get("draft_snapshots", {})} <= {"ai_draft"}
    assert sum(added["outreach_items"].values()) == 4 and sum(added["prospects"].values()) == 4
    assert {json.loads(r)["item_id"] for r in added["outreach_events"]} <= new_ids
    assert {json.loads(r)["research_domain"] for r in added["prospects"]} == set(TIER_C[PREVIOUS])
    # nothing was updated or deleted, and nothing but new rows was written
    assert [w for w in log if w[0] in ("update", "update_returning", "delete")] == []
    assert not [w for w in log if w[1] in ("campaigns", "conversation_messages", "followup_attempts", "calendly_events")]
    assert outreach_db.get_campaign(conn, campaign.campaign_id).model_dump(mode="json") == before_campaign

    # the eight sent items: stage, send record, approval and history as they were
    sent = {i.item_id: i for i in after if i.item_id in sent_ids}
    assert {i.stage for i in sent.values()} == {"sent"} and all(i.sent_at and i.provider_message_id for i in sent.values())
    approvals = outreach_db.pending_moves_by_item(conn, sent_ids)
    assert all([(e.actor, e.detail.get("recipient")) for e in approvals[i]] == [("user", sent[i].to_email)] for i in sent_ids)
    # the four new cards wait for a person: no approval, not pending, no address invented
    new = [i for i in after if i.item_id in new_ids]
    assert {i.stage for i in new} == {"needs_review"} and {i.to_email for i in new} == {None}
    assert all(not moves for moves in outreach_db.pending_moves_by_item(conn, list(new_ids)).values())

    # and nothing can go out: the campaign has no Pending item, so sending it sends nothing and writes nothing
    settled = copy.deepcopy(conn.tables)
    stats = pipeline.send_campaign(conn, outreach.cfg, campaign.campaign_id)
    assert stats.total == 0 and outreach.sent == [] and conn.tables == settled


def test_a_failure_while_adding_the_cards_leaves_the_sent_items_alone_and_the_retry_finishes_without_duplicates(
        monkeypatch, research, outreach):
    campaign, sent_ids = _sent_campaign(outreach, PREVIOUS)
    conn = outreach.conn
    before = _rows(copy.deepcopy(conn.tables))
    tier_c.apply(None, PREVIOUS)

    real_draft, calls = ingest.draft_message, []

    def flaky(cfg, p, **kwargs):
        calls.append(p.research_domain)
        if len(calls) == 3:
            raise RuntimeError("model unavailable")
        return real_draft(cfg, p, **kwargs)
    monkeypatch.setattr(ingest, "draft_message", flaky)
    first = _tier_c_import(outreach, PREVIOUS, campaign.campaign_id, monkeypatch)

    assert first.status == "done" and "model unavailable" in first.result["campaign_error"]    # reported, not hidden
    kept = [i for i in outreach_db.list_items(conn, campaign_id=campaign.campaign_id) if i.item_id not in sent_ids]
    assert len(kept) == 2 and {i.stage for i in kept} == {"needs_review"}                      # the two made before it failed
    assert {t: b for t, b in {t: before[t] - _rows(conn.tables).get(t, Counter()) for t in before}.items() if b} == {}

    monkeypatch.setattr(ingest, "draft_message", real_draft)
    second = _tier_c_import(outreach, PREVIOUS, campaign.campaign_id, monkeypatch)

    assert second.status == "done" and "campaign_error" not in second.result
    items = outreach_db.list_items(conn, campaign_id=campaign.campaign_id)
    assert len(items) == 12 and sorted(i.research_domain for i in items if i.item_id not in sent_ids) == sorted(TIER_C[PREVIOUS])
    assert len({i.research_domain for i in items}) == 12                                       # one card per company
    assert {t: b for t, b in {t: before[t] - _rows(conn.tables).get(t, Counter()) for t in before}.items() if b} == {}


# --- after qualification and contact discovery -------------------------------------------------------------------------
#
# ``csg process-tier-c`` stores a qualification and Hunter's contacts for the advanced Tier C companies (tested in
# Research). What matters across the two agents is what those stored rows do: Research's real routes now release the
# contacts of a Tier C company the record advanced, and Outreach's real import reaches the card of a company that
# already has one (17 December: four cards made without contacts) or makes the card with the contact (18 December).

def _processed(monkeypatch, run, contacts_by_domain):
    """Research as it is after processing: a stored qualification for every Tier C company and these contacts."""
    tier_c_domains = set(TIER_C[run])
    ab = lambda d: _tier(d) in ("A", "B")              # noqa: E731 -- A/B keep what they had
    monkeypatch.setattr(db, "get_qualification", lambda conn, d, r: (
        {"pain_summary": f"hiring at {d}", "recommended_angle": "a"} if ab(d) or d in tier_c_domains else None))
    monkeypatch.setattr(db, "get_contacts", lambda conn, d: (
        [_person(d)] if ab(d) else [dict(c) for c in contacts_by_domain.get(d, [])]))


def _hunter_person(domain, *, position="Head of Talent Acquisition", verification="valid", first="Pat", last="Lee"):
    return {"email": f"{first.lower()}@{domain}", "first_name": first, "last_name": last, "source": "hunter",
            "position": position, "verification": verification}


def test_the_18_december_cards_are_made_with_the_contact_research_found_and_each_outcome_reads_as_it_is(
        monkeypatch, research, outreach):
    run = LATEST
    campaign = _existing_campaign(outreach, run, sent=False)
    before = _snapshot(outreach, campaign.campaign_id)
    tier_c.apply(None, run, [d for d in TIER_C[run] if d != "vikingcloud.com"])
    domains = [d for d in TIER_C[run] if d != "vikingcloud.com"]                   # the five approved companies
    _processed(monkeypatch, run, {
        "oversight.com": [_hunter_person("oversight.com")],                                         # verified, suitable
        "answerrocket.com": [_hunter_person("answerrocket.com", verification="accept_all")],        # not confirmed
        "finquery.com": [_hunter_person("finquery.com", position="Benefits Manager", first="Kim")], # wrong role
    })                                                                                              # tractian, greyorange: none

    for d in domains:                                                    # the company page now releases the contacts
        page = api.company_detail(run, d)
        assert page["handoff"]["advanced"] is True and page["handoff"]["selection"] == "recorded"
        assert bool(page["contacts"]) == (d in ("oversight.com", "answerrocket.com", "finquery.com")), d
    outreach.client.min_scores.clear()
    imported, _ = ingest.import_prospects(outreach.conn, outreach.cfg, run, domains=domains)
    campaign_result = ingest.add_prospects_to_campaign(outreach.conn, outreach.cfg, campaign.campaign_id, domains=domains)

    assert sorted(imported_p.research_domain for imported_p in imported) == sorted(domains)
    assert sorted(r["domain"] for r in campaign_result["added"]) == sorted(domains)
    after = _snapshot(outreach, campaign.campaign_id)
    new = {v[0]: v for k, v in after.items() if k not in before}
    assert {k: v for k, v in after.items() if k in before} == before              # the existing A/B items, exactly
    assert {v[1] for v in new.values()} == {"needs_review"}                        # nothing approved, pending or sent
    assert new["oversight.com"][2] == "pat@oversight.com"
    assert new["answerrocket.com"][2] == "pat@answerrocket.com"                   # held: a person must approve the address
    assert new["tractian.com"][2] is None and new["greyorange.com"][2] is None    # no contact: "Contact needed", none invented
    assert outreach_db.get_prospect(outreach.conn, "tractian.com").contact_email is None
    assert outreach_db.get_prospect(outreach.conn, "oversight.com").raw_prospect["qualification"]["pain_summary"]
    assert outreach.sent == []


def test_the_17_december_cards_made_without_contacts_follow_the_contacts_found_later_and_the_sent_ones_stay(
        monkeypatch, research, outreach):
    run = PREVIOUS
    campaign, sent_ids = _sent_campaign(outreach, run)
    tier_c.apply(None, run)
    job = _tier_c_import(outreach, run, campaign.campaign_id, monkeypatch)             # how production holds them today
    assert job.status == "done"
    cards = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)
             if i.item_id not in sent_ids}
    assert set(cards) == set(TIER_C[run]) and {c.to_email for c in cards.values()} == {None}
    sent_before = _snapshot(outreach, campaign.campaign_id)
    sent_before = {k: v for k, v in sent_before.items() if k in sent_ids}
    greeting_before = {d: c.body for d, c in cards.items()}

    _processed(monkeypatch, run, {
        "calendly.com": [_hunter_person("calendly.com", position="Head of Talent Acquisition"),
                         _hunter_person("calendly.com", position="Recruiting Manager", first="Sam")],
        "codoxo.com": [_hunter_person("codoxo.com", position="Benefits Manager", first="Kim")],
    })
    again = _tier_c_import(outreach, run, campaign.campaign_id, monkeypatch)             # Outreach's own import: a refresh

    assert again.status == "done" and again.result["campaign"]["added"] == []             # no second card for anybody
    now = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)
           if i.item_id not in sent_ids}
    assert set(now) == set(TIER_C[run]) and {c.item_id for c in now.values()} == {c.item_id for c in cards.values()}
    assert now["calendly.com"].to_email == "pat@calendly.com"                             # the best-ranked suitable person
    assert now["calendly.com"].stage == "needs_review" and now["calendly.com"].body.startswith("Hi Pat,")
    assert now["codoxo.com"].to_email is not None and now["codoxo.com"].stage == "needs_review"
    assert now["apptega.com"].to_email is None and now["relaypayments.com"].to_email is None
    assert now["apptega.com"].body == greeting_before["apptega.com"]                       # no contact: nothing changed
    assert {k: v for k, v in _snapshot(outreach, campaign.campaign_id).items() if k in sent_ids} == sent_before
    assert {c.stage for c in now.values()} == {"needs_review"} and outreach.sent == []

