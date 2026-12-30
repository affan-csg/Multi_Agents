"""The Top-N cap end to end, with Research's data in a real, disposable PostgreSQL.

Research's own stages and routes run over PostgREST against the disposable
cluster (the selection is recorded as a real job checkpoint / run record, read
back by the real readers); Outreach's real import and campaign code is driven by
a client that calls those Research routes. Only the paid providers are stubbed
(qualification and contact lookup run after the selection), and Outreach keeps its
own in-memory store: it is a different database. Nothing is sent.

Skipped unless both are named (see Research_Agent/tests/test_snapshots_postgres.py):

    CSG_TEST_PG_BIN     directory holding initdb, pg_ctl and psql
    CSG_TEST_POSTGREST  path to a postgrest executable

The cluster listens on loopback only, is built from schema.sql (so this also
checks a fresh database), is destroyed afterwards, and no URL or key is read
from anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "Research_Agent" / "tests"))
import pg_harness  # noqa: E402
import test_tier_advancement_bridge as bridge  # noqa: E402

from csg import api, cli as research_cli, db, discover, handoff, jobs  # noqa: E402
from csg.models import Company, ScoreResult  # noqa: E402
from outreach import api as outreach_api  # noqa: E402
from outreach import db as outreach_db  # noqa: E402
from outreach import ingest, pipeline  # noqa: E402
from outreach.config import load_config  # noqa: E402
from outreach.models import ImportedProspect  # noqa: E402
from outreach.research_client import ResearchClient  # noqa: E402

PG_BIN = os.environ.get("CSG_TEST_PG_BIN")
POSTGREST = os.environ.get("CSG_TEST_POSTGREST")
pytestmark = pytest.mark.skipif(
    not (PG_BIN and POSTGREST), reason="set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST to run")

RUN = bridge.RUN
RUN_DATA, SELECTED, BEYOND = bridge.RUN_DATA, bridge.SELECTED, bridge.BEYOND
REACHABLE, WAITING = bridge.REACHABLE, bridge.WAITING
support = bridge.support


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    base = tmp_path_factory.mktemp("pgflow")
    with pg_harness.disposable_cluster(base, Path(PG_BIN), postgrest=Path(POSTGREST)) as made:
        assert made.rest_url.startswith("http://127.0.0.1:")
        yield made


def _connect(cluster) -> db.SupabaseConn:
    assert cluster.rest_url.startswith("http://127.0.0.1:")      # only ever the disposable cluster
    conn = db.SupabaseConn(cluster.rest_url, cluster.service_key)
    conn._client = httpx.Client(base_url=cluster.rest_url, headers=db._supabase_headers(cluster.service_key), timeout=30)
    return conn


@pytest.fixture
def conn(cluster, monkeypatch):
    cluster.sql(
        "SET session_replication_role = replica;\n"
        + "".join(f"DELETE FROM {t};\n" for t in (
            "agent_jobs", "scores", "contacts", "qualifications", "qualification_attempts",
            "job_postings", "companies", "runs")), user="postgres")
    monkeypatch.setattr(db, "connect", lambda *a, **k: _connect(cluster))
    made = _connect(cluster)
    yield made
    made.close()


def seed_run(conn, run, data, *, odd=None):
    """Research's stored rows for a run, written through the application's own functions."""
    db.start_run(conn, run, "test", len(data))
    for domain, (tier, score, has_contact, strong) in data.items():
        company = bridge._strong_company(domain) if strong else Company(domain=domain, name=domain)
        db.upsert_company(conn, company)
        kind = (odd or {}).get(domain)
        metrics = ({"disqualified": True} if kind == "disqualified"
                   else {"lineage": {"status": "missing"}} if kind == "no_lineage" else {})
        db.save_score(conn, run, ScoreResult(domain=domain, score=score, tier=tier, metrics=metrics))
        if has_contact:
            db.save_contacts(conn, domain, [bridge._person(domain)], "hunter")
        if strong:
            db.save_qualification(conn, run, domain, "pain", "angle", "model")


@pytest.fixture
def providers(monkeypatch):
    """Qualification and Hunter lookup are the only things stubbed; they record who they were asked about."""
    seen = {"qualify": [], "contacts": []}

    async def qualify_run(c, run_id, *, domains, **kw):
        seen["qualify"].append(list(domains))
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def discover_run(c, domains, **kw):
        seen["contacts"].append(list(domains))
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda c, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda c, run_id, tiers=None: "x.jsonl")
    return seen


def dashboard_hooks(conn, run, worker="worker-1"):
    job = jobs.create(conn, kind="discover", payload={"run_id": run}, run_id=run)
    assert jobs.claim(conn, job["job_id"], worker)
    return (lambda key: jobs.get_checkpoint(conn, job["job_id"], key),
            lambda key, status, payload: jobs.save_checkpoint(conn, job["job_id"], worker, key, status=status, payload=payload))


def select(conn, run, n, *, cli=False):
    """The stage every entry point runs: a Dashboard/API job (checkpoint hooks) or the command line (none)."""
    stats = discover.DiscoveryStats(region="US", run_id=run)
    load, save = (None, None) if cli else dashboard_hooks(conn, run)
    asyncio.run(discover._auto_qualify_and_contact(conn, run, n, stats, None, checkpoint_load=load, checkpoint_save=save))
    return stats


class RealRouteClient(ResearchClient):
    """Outreach's client, answered by Research's real routes (and so by the disposable database)."""

    def __init__(self, cfg=None):
        self.asked: list[str] = []

    def close(self):
        pass

    def advancement(self, run_id):
        answer = api.run_advancement(run_id)
        return answer if answer["recorded"] else None

    def companies(self, run_id, **kwargs):
        return json.loads(json.dumps(api.run_companies(run_id, **kwargs), default=str))

    def company_detail(self, run_id, domain):
        self.asked.append(domain)
        return json.loads(json.dumps(api.company_detail(run_id, domain), default=str))


@pytest.fixture
def outreach(monkeypatch):
    client = RealRouteClient()
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: client)
    monkeypatch.setattr(ingest, "draft_message", lambda *a, **k: SimpleNamespace(
        subject="s", body="b", personalized_from="qualification"))
    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(pipeline.time, "sleep", lambda *_: None)
    cfg = load_config()
    cfg.raw["selection"] = {**cfg.raw.get("selection", {}), "require_contact_email": True, "min_score": None}
    store = support.FakeConn()
    monkeypatch.setattr(outreach_db, "connect", lambda: store)
    return SimpleNamespace(cfg=cfg, conn=store, client=client, sent=sent)


def hand_off(monkeypatch, outreach, stats, run=RUN):
    import csg.outreach_client as outreach_client_mod

    bridge._DirectOutreach.ctx, bridge._DirectOutreach.calls = outreach, []
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", bridge._DirectOutreach)
    monkeypatch.setenv("OUTREACH_API_BASE", "http://direct")
    from csg.config import load_config as load_research_config
    asyncio.run(discover._handoff_to_outreach(load_research_config(), run, stats, None))


# --- 10 companies, 8 Tier A/B, N = 5 ---------------------------------------------------------------

def test_the_same_five_reach_qualification_contacts_import_and_campaign(monkeypatch, conn, providers, outreach):
    seed_run(conn, RUN, RUN_DATA)
    stats = select(conn, RUN, 5)

    assert stats.advanced_domains == SELECTED and stats.not_advanced_beyond_cap == BEYOND
    assert providers["qualify"] == [SELECTED] and providers["contacts"] == [SELECTED]
    recorded = handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"]
    assert recorded == {"run_id": RUN, "top_n": 5, "domains": SELECTED, "beyond_cap": BEYOND}

    hand_off(monkeypatch, outreach, stats)
    assert bridge._DirectOutreach.calls == [("campaign", SELECTED), ("import", SELECTED)]
    prospects = {p.research_domain: p for p in outreach_db.list_prospects(outreach.conn, run_id=RUN)}
    assert set(prospects) == set(SELECTED) and all(p.advanced for p in prospects.values())
    assert outreach.client.asked == SELECTED                    # Outreach read no company outside the selection

    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=stats.outreach["campaign_id"])}
    assert set(items) == set(SELECTED)
    assert {i.stage for i in items.values()} == {"needs_review"}  # only a person's approval makes an item pending
    assert {d: items[d].to_email for d in REACHABLE} == {d: f"pat@{d}" for d in REACHABLE}
    assert not any(items[d].to_email for d in WAITING)            # handed over all the same, waiting for a contact

    # beyond the cap and Tier C/D stay in the research results, advance nowhere, and nothing is lost
    scores = {r["domain"]: r for r in db.get_scores(conn, RUN)}
    assert set(scores) == set(RUN_DATA) and scores["c1.example"]["tier"] == "C" and scores["d1.example"]["tier"] == "D"
    for domain in BEYOND + ["c1.example", "d1.example"]:
        assert api.company_detail(RUN, domain)["handoff"]["advanced"] is False, domain
    assert {x["domain"] for x in api.run_companies(RUN)} == set(RUN_DATA)


def test_manual_imports_cannot_admit_the_other_three(monkeypatch, conn, providers, outreach):
    seed_run(conn, RUN, RUN_DATA)
    select(conn, RUN, 5)

    imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == SELECTED and [b["domain"] for b in blocked] == BEYOND
    imported, _, blocked, _ = ingest.import_prospects_detailed(
        outreach.conn, outreach.cfg, RUN, tiers=["A", "B"], domains=SELECTED[:2] + BEYOND)
    assert [p.research_domain for p in imported] == SELECTED[:2]
    assert {b["domain"] for b in blocked} >= set(BEYOND)
    assert not set(BEYOND) & set(outreach.client.asked)
    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} == set(SELECTED)

    campaign, _ = ingest.create_campaign_from_prospects(
        outreach.conn, outreach.cfg, research_run_id=RUN, tiers=["A", "B"], domains=SELECTED + BEYOND)
    assert {i.research_domain for i in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)} == set(SELECTED)


def test_a_run_less_campaign_is_no_way_around_the_cap(monkeypatch, conn, providers, outreach):
    seed_run(conn, RUN, RUN_DATA)
    stats = select(conn, RUN, 5)
    for domain in ("legacy-a.example", "b5.example"):           # cached before the selection existed / never selected
        outreach_db.upsert_prospect(outreach.conn, ImportedProspect(
            research_domain=domain, research_run_id="run-old", tier="A", score=99,
            contact_email=f"pat@{domain}", pain_summary="hiring", raw_prospect={}))
    ingest.import_prospects(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"], domains=stats.advanced_domains)

    campaign, _ = ingest.create_campaign_from_prospects(outreach.conn, outreach.cfg, tiers=["A", "B"], limit=50)
    created = {i.research_domain for i in outreach_db.list_items(outreach.conn, campaign_id=campaign.campaign_id)}
    assert created == set(SELECTED)                             # only the stamped ones; the unstamped are refused
    via_api = outreach_db.list_items(outreach.conn)
    assert not {"legacy-a.example", "b5.example"} & {i.research_domain for i in via_api}


def test_dashboard_and_cli_record_the_same_selection_and_import_the_same_five(monkeypatch, cluster, conn, providers, outreach):
    seed_run(conn, "run-dash", RUN_DATA)
    seed_run(conn, "run-cli", RUN_DATA)
    dash = select(conn, "run-dash", 5)
    cli_stats = select(conn, "run-cli", 5, cli=True)
    assert dash.advanced_domains == cli_stats.advanced_domains == SELECTED
    kinds = dict(r.split(":") for r in cluster.sql("SELECT run_id || ':' || kind FROM agent_jobs ORDER BY 1;").splitlines())
    assert kinds == {"run-cli": "run_record", "run-dash": "discover"}

    for run in ("run-dash", "run-cli"):
        imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, run, tiers=["A", "B"])
        assert [p.research_domain for p in imported] == SELECTED and [b["domain"] for b in blocked] == BEYOND, run


def test_a_resumed_run_keeps_its_original_five_even_when_n_changes(monkeypatch, conn, providers, outreach):
    seed_run(conn, RUN, RUN_DATA)
    select(conn, RUN, 5)
    for n in (2, 8):                                            # a resumed job, configured differently
        stats = select(conn, RUN, n)
        assert stats.advanced_domains == SELECTED and stats.advancement_recorded is True
    cli_stats = select(conn, RUN, 3, cli=True)
    assert cli_stats.advanced_domains == SELECTED
    assert providers["qualify"] == [SELECTED] * 4

    hand_off(monkeypatch, outreach, cli_stats)
    assert bridge._DirectOutreach.calls == [("campaign", SELECTED), ("import", SELECTED)]
    assert {p.research_domain for p in outreach_db.list_prospects(outreach.conn)} == set(SELECTED)


def test_disqualified_and_lineage_less_scores_are_excluded_and_never_free_a_slot_unfairly(monkeypatch, conn, providers, outreach):
    data = {"dq.example": ("A", 99.0, True, True), "nolineage.example": ("A", 97.0, True, True), **RUN_DATA}
    seed_run(conn, RUN, data, odd={"dq.example": "disqualified", "nolineage.example": "no_lineage"})
    stats = select(conn, RUN, 5)
    assert stats.advanced_domains == SELECTED                  # the next five eligible, in rank order
    imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == SELECTED
    assert {"dq.example", "nolineage.example"} <= {b["domain"] for b in blocked}
    assert {r["domain"] for r in db.get_scores(conn, RUN)} >= {"dq.example", "nolineage.example"}   # kept in the results


def test_a_run_with_no_selection_is_refused_until_select_top_records_it(monkeypatch, conn, providers, outreach):
    from typer.testing import CliRunner

    seed_run(conn, RUN, RUN_DATA)
    with pytest.raises(Exception, match="no recorded Top-N selection"):
        ingest.import_prospects(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert outreach_db.list_prospects(outreach.conn) == []

    result = CliRunner().invoke(research_cli.app, ["select-top", RUN, "5"])
    assert result.exit_code == 0, result.output
    imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == SELECTED and [b["domain"] for b in blocked] == BEYOND
    again = CliRunner().invoke(research_cli.app, ["select-top", RUN, "2"])
    assert "already recorded" in again.output                  # kept, not replaced
    assert api.run_advancement(RUN)["domains"] == SELECTED


def test_nothing_is_sent_and_a_person_must_approve_held_drafts(monkeypatch, conn, providers, outreach):
    seed_run(conn, RUN, RUN_DATA)
    stats = select(conn, RUN, 5)
    hand_off(monkeypatch, outreach, stats)
    campaign_id = stats.outreach["campaign_id"]
    items = {i.research_domain: i for i in outreach_db.list_items(outreach.conn, campaign_id=campaign_id)}
    assert outreach.sent == []                                  # preparing the campaign emailed nobody

    pipeline.send_campaign(outreach.conn, outreach.cfg, campaign_id)              # a person starts a send
    assert outreach.sent == []                                                   # nothing is approved: nothing goes
    assert outreach_api.approve_item(items["a1.example"].item_id) == {"status": "ok"}   # a deliberate human act
    assert outreach.sent == []                                                           # ...which sends nothing by itself
    pipeline.send_campaign(outreach.conn, outreach.cfg, campaign_id)
    assert [k["to_email"] for _, k in outreach.sent] == ["pat@a1.example"]       # held drafts are not sent
    with pytest.raises(Exception) as refused:
        outreach_api.approve_item(items["a2.example"].item_id)                   # no recipient: nothing to approve
    assert 400 <= getattr(refused.value, "status_code", 0) < 500


# --- "All research" -------------------------------------------------------------------------------

def test_all_research_authorizes_a_company_only_through_the_run_that_scored_it_last(monkeypatch, conn, providers, outreach):
    """p and q were selected in run-old. p was re-scored later in run-new where it fell beyond the cap; q was
    re-scored by a rescore run that never recorded a selection. Neither is authorized by run-old's older record."""
    old = {d: v for d, v in {
        "p.example": ("A", 90.0, True, True), "q.example": ("A", 80.0, True, True), "r.example": ("A", 70.0, True, True),
        "s.example": ("B", 60.0, True, True), "t.example": ("B", 50.0, True, True)}.items()}
    seed_run(conn, "run-old", old)
    select(conn, "run-old", 3)                                  # p, q, r selected
    time.sleep(1.2)
    seed_run(conn, "run-new", {"u.example": ("A", 99.0, True, True), "v.example": ("A", 95.0, True, True),
                               "p.example": ("A", 85.0, True, True)})
    select(conn, "run-new", 2)                                  # u, v selected; p is beyond the cap here
    time.sleep(1.2)
    db.start_run(conn, "rescore-1", "rescore", 1)
    db.save_score(conn, "rescore-1", ScoreResult(domain="q.example", score=82.0, tier="A"))   # no selection recorded

    expected = {"r.example", "u.example", "v.example"}
    assert set(api.run_advancement("all")["domains"]) == expected
    latest = {x["domain"]: x["run_id"] for x in api.run_companies("all")}
    assert latest["p.example"] == "run-new" and latest["q.example"] == "rescore-1" and latest["r.example"] == "run-old"
    imported, _, blocked, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, "all", tiers=["A", "B"])
    assert {p.research_domain for p in imported} == expected
    assert {"p.example", "q.example", "s.example", "t.example"} <= {b["domain"] for b in blocked}
    # the older run still answers for what it selected, by its own record
    assert api.run_advancement("run-old")["domains"] == ["p.example", "q.example", "r.example"]


# --- a database built from schema.sql alone has the write-once guard active -----------------------------------

def test_a_database_built_from_schema_sql_has_the_write_once_guard_active(cluster, conn):
    assert cluster.sql("SELECT tgenabled FROM pg_trigger WHERE tgname = 'trg_guard_advancement_checkpoint' "
                       "AND tgrelid = 'agent_job_checkpoints'::regclass;") == "O"
    first = {"run_id": RUN, "top_n": 2, "domains": SELECTED[:2], "beyond_cap": []}
    jobs.record_run_checkpoint(conn, RUN, handoff.ADVANCEMENT_KEY, first)
    with pytest.raises(db.SupabaseError, match="409"):
        jobs.record_run_checkpoint(conn, RUN, handoff.ADVANCEMENT_KEY, dict(first, top_n=3, domains=SELECTED[:3]))
    assert handoff.recorded_checkpoint(conn, RUN, strict=True)["payload"] == first


def test_the_company_page_and_the_advancement_route_say_a_selection_could_not_be_read(monkeypatch, cluster, conn, providers, outreach):
    seed_run(conn, RUN, RUN_DATA)
    select(conn, RUN, 5)
    cluster.sql("REVOKE SELECT ON agent_jobs FROM service_role;")
    try:
        page = api.company_detail(RUN, "a1.example")["handoff"]
        assert page["selection"] == "unreadable" and page["reasons"][0]["code"] == "selection_unreadable"
        with pytest.raises(Exception) as err:
            api.run_advancement(RUN)                           # Outreach's import asks this route
        assert getattr(err.value, "status_code", None) == 503
        with pytest.raises(Exception, match="could not read the recorded selection"):
            ingest.import_prospects(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])    # never "no selection"
        assert outreach_db.list_prospects(outreach.conn) == []
    finally:
        cluster.sql("GRANT SELECT ON agent_jobs TO service_role;")
    imported, _, _, _ = ingest.import_prospects_detailed(outreach.conn, outreach.cfg, RUN, tiers=["A", "B"])
    assert [p.research_domain for p in imported] == SELECTED
