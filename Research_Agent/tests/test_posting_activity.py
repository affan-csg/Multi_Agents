"""Which postings count as verified current openings, on what evidence, and
how rescores and later runs leave history alone. All data is invented; no
network and no live database.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from csg import db, http, jobs_discovery, rescore
from csg import posting_validation as pv
from csg.config import load_config
from csg.models import Company, JobPosting, ScoreResult

NOW = datetime(2026, 3, 10, tzinfo=timezone.utc)


def posting(*, posted_days=10, read_days=1, title="Platform Engineer", source="live_ats_board",
            identity=pv.LINKED_BOARD, recorded=True, raw=None, **validation):
    read = (NOW - timedelta(days=read_days)).isoformat()
    record = {"ownership": "verified", "current": "verified", "active_source": source,
              "retrieved_at": read, "board_identity": identity, **validation}
    if recorded:
        record["listing_fetched_at"] = read
    return JobPosting(
        domain="acme.example", external_id="1", title=title,
        posted_at=NOW - timedelta(days=posted_days) if posted_days is not None else None,
        raw={**(raw or {}), "_csg_validation": record})


# --- active or uncertain ----------------------------------------------------------

@pytest.mark.parametrize("case", [
    {},
    {"posted_days": 200},                                      # old, on the company's own board
    {"posted_days": 200, "identity": pv.NAMED_BOARD},
    {"posted_days": None},
    {"posted_days": 20, "identity": pv.GUESSED_BOARD},         # recent needs no board proof
    {"posted_days": 20, "recorded": False},                    # earlier record, read days ago
])
def test_verified_active(case):
    found = pv.activity(posting(**case), NOW)
    assert found.status == pv.ACTIVE, found.reason
    assert found.evidence["observed_at"] and found.evidence["days_since_observed"] <= 14


@pytest.mark.parametrize("case,says,rescan", [
    ({"read_days": 15}, "rescan", True),
    ({"posted_days": 5, "read_days": 20}, "rescan", True),
    ({"recorded": False, "read_days": 8}, "rescan", True),     # the cache may have held it a week
    ({"posted_days": 200, "identity": pv.GUESSED_BOARD}, "own", False),
    ({"posted_days": 200, "identity": None}, "own", False),
    ({"posted_days": 200, "recorded": False}, "direct reading", False),
    ({"posted_days": 200, "source": "live_careers_listing"}, "applicant-tracking", False),
    ({"posted_days": 400}, "over a year", False),
    ({"posted_days": -5}, "future", False),
    ({"title": "General Application"}, "standing", False),
    ({"title": "Join our Talent Community"}, "standing", False),
    ({"title": "Future Opportunities - Engineering"}, "standing", False),
    ({"source": "web_search"}, "never confirmed", False),
])
def test_uncertain_is_not_counted_and_says_why(case, says, rescan):
    found = pv.activity(posting(**case), NOW)
    assert found.status == pv.UNCERTAIN and says in found.reason, found.reason
    assert found.needs_rescan is rescan
    assert not pv.is_current_validated_posting(posting(**case), NOW)


@pytest.mark.parametrize("case", [
    {"current": "delisted"}, {"raw": {"status": "filled"}},
    {"raw": {"application_deadline": "2026-03-01T00:00:00Z"}},
])
def test_closed(case):
    assert pv.activity(posting(**case), NOW).status == pv.CLOSED


# --- the reading itself -------------------------------------------------------------

def _fetcher(tmp_path, monkeypatch, requests):
    monkeypatch.setattr(http, "CACHE_DIR", tmp_path)

    def serve(request):
        requests.append(str(request.url))
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": 7, "title": "Platform Engineer"}]})
        return httpx.Response(200, json={"name": "Acme"})

    fetcher = http.Fetcher("test", per_host_delay=0)
    fetcher._client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    return fetcher


def test_a_cached_board_is_not_passed_off_as_a_new_sighting(tmp_path, monkeypatch):
    requests: list[str] = []
    company = Company(domain="acme.example", name="Acme")

    async def read():
        async with _fetcher(tmp_path, monkeypatch, requests) as fetcher:
            return await jobs_discovery._ats_postings(fetcher, company, "greenhouse", "acme", "careers_page")

    first = asyncio.run(read())[0].raw["_csg_validation"]
    assert first["board_identity"] == pv.LINKED_BOARD and first["board"] == "greenhouse:acme"
    assert first["listing_url"].endswith("/acme/jobs?content=true")
    made = len(requests)

    def age(hours):
        for path in tmp_path.glob("*.json"):
            os.utime(path, (time.time() - hours * 3600,) * 2)

    # A response a few hours old may be reused, and keeps its real time.
    age(3)
    reused = asyncio.run(read())[0].raw["_csg_validation"]
    fetched = datetime.fromisoformat(reused["listing_fetched_at"])
    assert len(requests) == made
    assert timedelta(hours=2.9) < datetime.now(timezone.utc) - fetched < timedelta(hours=3.1)
    assert reused["retrieved_at"] == reused["listing_fetched_at"]

    # An older one is fetched again, though the general cache would still serve it.
    age(48)
    asyncio.run(read())
    assert len(requests) > made


def test_a_guessed_board_is_recorded_as_guessed_unless_it_names_the_company(tmp_path, monkeypatch):
    async def read(name):
        async with _fetcher(tmp_path, monkeypatch, []) as fetcher:
            postings = await jobs_discovery._ats_postings(
                fetcher, Company(domain="acme.example", name=name), "greenhouse", "acme", "token_probe")
            return postings[0].raw["_csg_validation"]["board_identity"]

    assert asyncio.run(read("Acme")) == pv.NAMED_BOARD


# --- later runs do not erase earlier associations ------------------------------------

class _Table:
    def __init__(self):
        self.rows: dict[tuple, dict] = {}

    def select(self, table, **filters):
        return [dict(r) for r in self.rows.values()]

    def upsert(self, table, rows, on_conflict=""):
        for r in rows:
            self.rows[(r["domain"], r["ats_provider"], r["external_id"])] = dict(r)
        return rows


def _seen(run_id):
    now = datetime.now(timezone.utc).isoformat()
    return JobPosting(
        domain="acme.example", ats_provider="greenhouse", external_id="7", title="Platform Engineer",
        url="https://boards.greenhouse.io/acme/jobs/7",
        raw={"_csg_validation": {"ownership": "verified", "current": "verified", "run_id": run_id,
                                 "active_source": "live_ats_board", "listing_fetched_at": now,
                                 "retrieved_at": now, "board_identity": pv.LINKED_BOARD}})


def test_a_posting_seen_again_stays_with_every_run_that_saw_it():
    conn = _Table()
    for run_id in ("run-1", "run-2", "run-2", "run-3"):
        db.upsert_postings(conn, [_seen(run_id)])
    for run_id in ("run-1", "run-2", "run-3"):
        assert [p.external_id for p in db.get_validated_postings(conn, "acme.example", run_id)] == ["7"]
    assert db.get_validated_postings(conn, "acme.example", "run-4") == []
    history = next(iter(conn.rows.values()))["raw_json"]["_csg_validation"]["run_history"]
    assert [h["run_id"] for h in history] == ["run-1", "run-2"]


# --- rescores are tied to one research run --------------------------------------------

@pytest.fixture
def scored(monkeypatch, lineage_ok):
    """A company researched by run-1, with one posting stored."""
    conn = _Table()
    conn.commit = lambda: None
    scores: dict[tuple[str, str], dict] = {
        ("acme.example", "run-1"): {"domain": "acme.example", "run_id": "run-1", "score": 40.0,
                                    "tier": "C", "metrics": {}, "scored_at": "2026-01-01"}}

    def save(_conn, run_id, result: ScoreResult):
        scores[(result.domain, run_id)] = {
            "domain": result.domain, "run_id": run_id, "score": result.score, "tier": result.tier,
            "metrics": dict(result.metrics), "scored_at": f"2026-02-{len(scores):02d}"}

    monkeypatch.setattr(db, "get_company",
                        lambda c, d: Company(domain=d, name="Acme", employee_count=400))
    monkeypatch.setattr(db, "save_score", save)
    monkeypatch.setattr(db, "score_row", lambda c, d, r: scores.get((d, r)))
    monkeypatch.setattr(db, "latest_score_for_domain",
                        lambda c, d: max(scores.values(), key=lambda r: r["scored_at"]))
    monkeypatch.setattr(db, "latest_research_run", lambda c, d, prefix: max(
        (r for r in scores.values() if not r["run_id"].startswith(prefix)),
        key=lambda r: r["scored_at"])["run_id"])
    db.upsert_postings(conn, [_seen("run-1")])
    return conn, scores


def _rescore(conn, **options):
    return asyncio.run(rescore.rescore_domain(conn, load_config(), "acme.example", **options))


def test_a_rescore_records_its_research_run_and_exact_posting_set(scored):
    conn, scores = scored
    original = dict(scores[("acme.example", "run-1")])
    done = _rescore(conn)
    assert done["outcome"] == "scored" and done["research_run_id"] == "run-1"
    inputs = scores[("acme.example", done["run_id"])]["metrics"]["inputs"]
    assert inputs["research_run_id"] == "run-1" and inputs["postings"] == ["ats:7"]
    assert inputs["posting_count"] == 1 and len(inputs["posting_set_sha256"]) == 64
    assert scores[("acme.example", "run-1")] == original


def test_only_the_named_runs_postings_are_scored(scored):
    conn, scores = scored
    other = _seen("run-2").model_copy(update={"external_id": "8", "url": "https://x.example/8"})
    db.upsert_postings(conn, [other])
    done = _rescore(conn, research_run_id="run-1")
    assert scores[("acme.example", done["run_id"])]["metrics"]["inputs"]["postings"] == ["ats:7"]


def test_a_rescore_stops_when_the_postings_have_not_been_read_recently(scored):
    conn, scores = scored
    validation = next(iter(conn.rows.values()))["raw_json"]["_csg_validation"]
    stale = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    validation.update(listing_fetched_at=stale, retrieved_at=stale)
    done = _rescore(conn)
    assert done["outcome"] == "postings_need_rescan" and done["run_id"] is None
    assert list(scores) == [("acme.example", "run-1")]


@pytest.mark.parametrize("options,outcome", [
    ({"run_id": "run-1"}, "invalid_run_id"),
    ({"research_run_id": "run-9"}, "unknown_research_run"),
    ({"research_run_id": "rescore-abc"}, "unknown_research_run"),
])
def test_a_rescore_never_writes_over_a_research_run(scored, options, outcome):
    conn, scores = scored
    before = {k: dict(v) for k, v in scores.items()}
    assert _rescore(conn, **options)["outcome"] == outcome
    assert scores == before


def test_reusing_a_rescore_id_keeps_the_stored_score(scored):
    conn, scores = scored
    first = _rescore(conn)
    kept = dict(scores[("acme.example", first["run_id"])])
    validation = next(iter(conn.rows.values()))["raw_json"]["_csg_validation"]
    validation["current"] = "delisted"                       # inputs changed since
    again = _rescore(conn, run_id=first["run_id"])
    assert again["reused"] is True and again["score"] == first["score"]
    assert scores[("acme.example", first["run_id"])] == kept and len(scores) == 2
