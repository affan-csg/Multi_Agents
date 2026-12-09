"""Phase 1: standalone rescoring after a safe re-research.

Covers rescore.py (new synthetic run_id per rescore, no `runs` row, history
preserved) and the `rescore` hook re_research.execute() now accepts to wire
a rescore immediately after a successful save, without letting a rescore
failure discard the research that was already saved.

No network/LLM/live DB: db.* and qualify.qualify_run are monkeypatched with
an in-memory store, same style as test_qualify_run.py.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

from csg import rescore
from csg.config import load_config
from csg.models import Company, JobPosting

pytestmark = pytest.mark.usefixtures("lineage_ok")


NOW = datetime(2026, 9, 8, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def cfg():
    return load_config()


class _FakeConn:
    def commit(self) -> None:
        pass


class _ScoreStore:
    """domain -> list of score rows (one per run_id), newest last."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.runs_table: list[dict[str, Any]] = []  # must stay empty for rescores

    def save_score(self, conn, run_id, res) -> None:
        self.rows[(res.domain, run_id)] = {
            "domain": res.domain, "run_id": run_id, "score": res.score,
            "tier": res.tier, "dimensions": res.dimensions,
            "metrics": dict(res.metrics), "disqualified": res.disqualified,
            "scored_at": f"2026-01-0{len(self.rows) + 1}T00:00:00Z",
        }

    def latest_score_for_domain(self, conn, domain):
        matches = [r for (d, _rid), r in self.rows.items() if d == domain]
        if not matches:
            return None
        return max(matches, key=lambda r: r["scored_at"])

    def latest_research_run(self, conn, domain, prefix):
        rows = sorted((r for (d, rid), r in self.rows.items()
                       if d == domain and not rid.startswith(prefix)), key=lambda r: r["scored_at"])
        return rows[-1]["run_id"] if rows else None

    def get_scores(self, conn, run_id):
        return [r for (_d, rid), r in self.rows.items() if rid == run_id]


def _company(domain: str = "acme.com") -> Company:
    return Company(domain=domain, name="Acme Data Systems", employee_count=400)


@pytest.fixture
def store(monkeypatch):
    s = _ScoreStore()
    monkeypatch.setattr(rescore.db, "save_score", s.save_score)
    monkeypatch.setattr(rescore.db, "latest_score_for_domain", s.latest_score_for_domain)
    monkeypatch.setattr(rescore.db, "get_validated_postings", lambda conn, domain, run_id=None: [])
    monkeypatch.setattr(rescore.db, "get_owned_postings", lambda conn, domain, run_id=None: [])
    monkeypatch.setattr(rescore.db, "score_row", lambda conn, domain, run_id: s.rows.get((domain, run_id)))
    monkeypatch.setattr(rescore.db, "latest_research_run", s.latest_research_run)
    return s


def _seed_baseline(store, domain: str, run_id: str = "discovery-run-1", **score_kwargs) -> None:
    from csg.models import ScoreResult
    res = ScoreResult(domain=domain, score=score_kwargs.get("score", 40.0),
                       tier=score_kwargs.get("tier", "C"))
    store.save_score(None, run_id, res)


# --- never scored / missing company --------------------------------------

def test_never_scored_domain_is_skipped_not_errored(monkeypatch, cfg, store):
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, domain: _company(domain))
    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, "never-scored.com", now=NOW))
    assert result["outcome"] == "never_scored"
    assert result["run_id"] is None


def test_missing_company_is_reported_distinctly(monkeypatch, cfg, store):
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, domain: None)
    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, "ghost.com", now=NOW))
    assert result["outcome"] == "missing_company"


# --- history preservation --------------------------------------------------

def test_rescore_creates_new_row_without_touching_original(monkeypatch, cfg, store):
    domain = "acme.com"
    _seed_baseline(store, domain, run_id="discovery-run-1", score=40.0, tier="C")
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, now=NOW))

    assert result["outcome"] == "scored"
    # original untouched
    original = store.rows[(domain, "discovery-run-1")]
    assert original["score"] == 40.0 and original["tier"] == "C"
    # new row exists under a different run_id
    new_run_id = result["run_id"]
    assert new_run_id != "discovery-run-1"
    assert (domain, new_run_id) in store.rows
    assert len(store.rows) == 2


def test_rescore_run_id_is_uuid_based_and_prefixed(monkeypatch, cfg, store):
    domain = "acme.com"
    _seed_baseline(store, domain)
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, now=NOW))

    run_id = result["run_id"]
    assert run_id.startswith(rescore.RESCORE_PREFIX)
    suffix = run_id[len(rescore.RESCORE_PREFIX):]
    import uuid
    uuid.UUID(suffix)  # raises if not a valid UUID


def test_rescore_never_writes_a_runs_row(monkeypatch, cfg, store):
    domain = "acme.com"
    _seed_baseline(store, domain)
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, now=NOW))

    assert store.runs_table == []


def test_passed_run_id_is_reused_not_replaced(monkeypatch, cfg, store):
    """A qualification retry must reuse the same rescore run_id instead of
    minting a new one and duplicating the score row."""
    domain = "acme.com"
    _seed_baseline(store, domain)
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    first = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, now=NOW))
    again = asyncio.run(rescore.rescore_domain(
        _FakeConn(), cfg, domain, run_id=first["run_id"], now=NOW,
    ))

    assert again["run_id"] == first["run_id"]
    # still exactly 2 rows: the original baseline + the one rescore row (reused, not duplicated)
    assert len(store.rows) == 2


def test_rescore_scores_dated_postings_with_an_aware_now(monkeypatch, cfg, store):
    """Regression: an aware `now` against naive posting dates raised TypeError."""
    domain = "acme.com"
    _seed_baseline(store, domain)
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))
    monkeypatch.setattr(rescore.db, "get_validated_postings", lambda conn, d, run_id=None: [
        JobPosting(domain=d, external_id="1", title="Senior Machine Learning Engineer",
                   posted_at=datetime(2026, 9, 1))])

    for now in (NOW, None):
        result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, now=now))
        assert result["outcome"] == "scored", result


# --- score_failed isolation --------------------------------------------------

def test_score_failure_is_reported_without_raising(monkeypatch, cfg, store):
    domain = "acme.com"
    _seed_baseline(store, domain)
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    def boom(cfg, company, postings, now):
        raise RuntimeError("scoring exploded")

    monkeypatch.setattr(rescore, "rescore_company", boom)
    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, now=NOW))

    assert result["outcome"] == "score_failed"
    assert "scoring exploded" in result["error"]
    # nothing new was written
    assert len(store.rows) == 1


# --- qualification gating ---------------------------------------------------

def _patch_qualify_run(monkeypatch, result: dict[str, Any]):
    calls = []

    async def fake_qualify_run(conn, run_id, **kwargs):
        calls.append((run_id, kwargs))
        return result

    monkeypatch.setattr(rescore.qualify_mod, "qualify_run", fake_qualify_run)
    return calls


def test_qualify_true_runs_qualification_for_tier_a(monkeypatch, cfg, store):
    domain = "acme.com"
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))
    monkeypatch.setattr(
        rescore, "rescore_company",
        lambda cfg, company, postings, now: _result(domain, score=90, tier="A"),
    )
    _seed_baseline(store, domain)
    calls = _patch_qualify_run(monkeypatch, {"qualified": 1, "errors": 0, "error_details": {}})

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, qualify=True, now=NOW))

    assert result["qualification"]["outcome"] == "qualified"
    assert len(calls) == 1
    assert calls[0][1]["domains"] == [domain]


def test_qualify_true_skips_tier_c(monkeypatch, cfg, store):
    domain = "acme.com"
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))
    monkeypatch.setattr(
        rescore, "rescore_company",
        lambda cfg, company, postings, now: _result(domain, score=40, tier="C"),
    )
    _seed_baseline(store, domain)
    calls = _patch_qualify_run(monkeypatch, {"qualified": 0, "errors": 0, "error_details": {}})

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, qualify=True, now=NOW))

    assert result["qualification"]["outcome"] == "skipped"
    assert result["qualification"]["reason"] == "tier_C_not_qualifying"
    assert calls == []


def test_qualify_true_still_qualifies_tier_a_whose_research_is_incomplete(monkeypatch, cfg, store):
    """Tier A/B advances whatever the research looked like; the flag stays on the
    stored score as a note, it is not a reason to skip qualification."""
    domain = "acme.com"
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    def incomplete_result(cfg, company, postings, now):
        r = _result(domain, score=90, tier="A")
        r.metrics["research_incomplete"] = True
        return r

    monkeypatch.setattr(rescore, "rescore_company", incomplete_result)
    _seed_baseline(store, domain)
    calls = _patch_qualify_run(monkeypatch, {"qualified": 1, "errors": 0, "error_details": {}})

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, qualify=True, now=NOW))

    assert result["qualification"]["outcome"] == "qualified"
    assert len(calls) == 1
    assert result["research_incomplete"] is True


def test_qualify_true_still_skips_tier_c_whose_research_is_incomplete(monkeypatch, cfg, store):
    domain = "acme.com"
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))

    def incomplete_result(cfg, company, postings, now):
        r = _result(domain, score=40, tier="C")
        r.metrics["research_incomplete"] = True
        return r

    monkeypatch.setattr(rescore, "rescore_company", incomplete_result)
    _seed_baseline(store, domain)
    calls = _patch_qualify_run(monkeypatch, {"qualified": 0, "errors": 0, "error_details": {}})

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, qualify=True, now=NOW))

    assert result["qualification"]["reason"] == "tier_C_not_qualifying"
    assert calls == []


def test_qualification_failure_leaves_score_row_intact(monkeypatch, cfg, store):
    domain = "acme.com"
    monkeypatch.setattr(rescore.db, "get_company", lambda conn, d: _company(d))
    monkeypatch.setattr(
        rescore, "rescore_company",
        lambda cfg, company, postings, now: _result(domain, score=90, tier="A"),
    )
    _seed_baseline(store, domain)
    _patch_qualify_run(monkeypatch, {
        "qualified": 0, "errors": 1, "error_details": {domain: "[other] boom"},
    })

    result = asyncio.run(rescore.rescore_domain(_FakeConn(), cfg, domain, qualify=True, now=NOW))

    assert result["outcome"] == "scored"  # the score itself succeeded
    assert result["qualification"]["outcome"] == "failed"
    # score row for the rescore run_id still exists
    assert (domain, result["run_id"]) in store.rows


def _result(domain: str, *, score: float, tier: str):
    from csg.models import ScoreResult
    return ScoreResult(domain=domain, score=score, tier=tier)


# --- re_research.execute()'s rescore hook -----------------------------------

def test_execute_calls_rescore_after_successful_save():
    from csg import re_research

    built = re_research.Plan(candidates=[
        re_research.Candidate(
            domain="acme.com", reasons=(re_research.REASON_INCOMPLETE,),
            estimated_calls=1, summary_status="partial",
            request_version="v1", last_researched_at=None,
        ),
    ])
    company = _company("acme.com")
    rescore_calls = []

    report = re_research.execute(
        built, execute=True, confirm=lambda _text: True,
        load=lambda domain: company,
        save=lambda c: None,
        enrich=lambda c: None,
        rescore=lambda c: (rescore_calls.append(c.domain), {"outcome": "scored", "run_id": "rescore-x"})[1],
    )

    assert rescore_calls == ["acme.com"]
    assert report["results"][0]["rescore"] == {"outcome": "scored", "run_id": "rescore-x"}
    assert report["totals"]["rescored"] == 1


def test_execute_rescore_failure_does_not_discard_research_result():
    """Requirement: if research saved successfully but rescoring fails, the
    research outcome must still read as success -- a rescoring problem must
    never look like a research problem."""
    from csg import re_research

    built = re_research.Plan(candidates=[
        re_research.Candidate(
            domain="acme.com", reasons=(re_research.REASON_INCOMPLETE,),
            estimated_calls=1, summary_status="partial",
            request_version="v1", last_researched_at=None,
        ),
    ])
    company = _company("acme.com")

    def failing_rescore(c):
        raise RuntimeError("db unavailable")

    report = re_research.execute(
        built, execute=True, confirm=lambda _text: True,
        load=lambda domain: company,
        save=lambda c: None,
        enrich=lambda c: None,
        rescore=failing_rescore,
    )

    result = report["results"][0]
    assert result["outcome"] == "enriched"  # research itself still succeeded
    assert result["rescore"]["outcome"] == "rescore_failed"
    assert "db unavailable" in result["rescore"]["error"]
    assert report["totals"]["enriched"] == 1


def test_execute_skips_rescore_when_not_requested():
    from csg import re_research

    built = re_research.Plan(candidates=[
        re_research.Candidate(
            domain="acme.com", reasons=(re_research.REASON_INCOMPLETE,),
            estimated_calls=1, summary_status="partial",
            request_version="v1", last_researched_at=None,
        ),
    ])
    company = _company("acme.com")

    report = re_research.execute(
        built, execute=True, confirm=lambda _text: True,
        load=lambda domain: company,
        save=lambda c: None,
        enrich=lambda c: None,
        # rescore omitted entirely
    )

    assert report["results"][0]["rescore"] is None
    assert report["totals"]["rescored"] == 0
