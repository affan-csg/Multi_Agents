from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from csg import pipeline
from csg.models import Company, JobPosting, ScoreResult

pytestmark = pytest.mark.usefixtures("lineage_ok")


class _Fetcher:
    stats = {"hits": 0, "misses": 0}

    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass


class _Conn:
    def __init__(self):
        self.statuses = []

    def select(self, table, **_params):
        return []

    def update(self, table, values, **_filters):
        self.statuses.append((table, values))

    def commit(self):
        pass


def _async_value(value):
    async def result(*_args, **_kwargs):
        return value
    return result


def _run_pipeline(monkeypatch, *, hiring_signal, postings, score_error=None):
    conn = _Conn()
    job_result = SimpleNamespace(
        ats_provider=None,
        ats_token=None,
        ats_detected_by=None,
        careers_url=None,
        method="unknown" if hiring_signal == "unknown" else "careers_page",
        source="careers page" if postings else None,
        hiring_signal=hiring_signal,
        notes="no current job source" if hiring_signal == "unknown" else None,
        postings=postings,
    )
    monkeypatch.setattr(pipeline.ats, "detect", _async_value(None))
    monkeypatch.setattr(pipeline, "discover_jobs", _async_value(job_result))
    monkeypatch.setattr(pipeline, "Fetcher", _Fetcher)
    monkeypatch.setattr(pipeline.db, "load_suppression", lambda _conn: set())
    monkeypatch.setattr(pipeline.db, "start_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "finish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "upsert_company", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "upsert_postings", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "save_score", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "set_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "is_validated_current_posting", lambda _posting: True)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_args, **_kwargs: None)

    def evaluate(_cfg, company, _postings, _now):
        if score_error:
            raise score_error
        return ScoreResult(domain=company.domain, score=50, tier="C")

    monkeypatch.setattr(pipeline, "evaluate", evaluate)
    cfg = SimpleNamespace(
        http={"user_agent": "test", "per_host_delay_seconds": 0, "timeout_seconds": 1,
              "cache_ttl_hours": 1, "max_concurrency": 1},
        raw={"profile": "test"},
        classify=lambda _title, _context="": [],
    )
    stats = asyncio.run(pipeline.run(cfg, [Company(domain="acme.example")], conn, "run-1"))
    return stats


def test_missing_job_data_is_reported_but_does_not_skip_scoring(monkeypatch):
    stats = _run_pipeline(monkeypatch, hiring_signal="unknown", postings=[])

    assert stats.scored == 1
    assert stats.failed == 0
    assert stats.company_outcomes == [{
        "domain": "acme.example",
        "outcome": "scored",
        "reason": "score_created",
        "job_data_available": False,
        "job_data_reason": "no_confirmed_job_signal",
        "job_discovery_method": "unknown",
        "hiring_signal": "unknown",
        "posting_count": 0,
    }]


def test_successful_scoring_reports_usable_job_data(monkeypatch):
    posting = JobPosting(
        domain="acme.example", external_id="job-1", title="Data Engineer",
    )
    stats = _run_pipeline(monkeypatch, hiring_signal="confirmed", postings=[posting])

    assert stats.scored == 1
    assert stats.company_outcomes[0]["outcome"] == "scored"
    assert stats.company_outcomes[0]["job_data_available"] is True
    assert stats.company_outcomes[0]["posting_count"] == 1
    assert stats.company_outcomes[0]["job_data_reason"] is None


def test_scoring_exception_is_reported_as_company_failure(monkeypatch):
    stats = _run_pipeline(
        monkeypatch, hiring_signal="unknown", postings=[],
        score_error=ValueError("invalid score input"),
    )

    assert stats.scored == 0
    assert stats.failed == 1
    assert stats.company_outcomes == [{
        "domain": "acme.example",
        "outcome": "failed",
        "reason": "pipeline_error",
        "error": "ValueError: invalid score input",
    }]

# ---------------------------------------------------------------------------
# D5 regression: research_incomplete flag on scores with zero evidence
# ---------------------------------------------------------------------------

def test_research_incomplete_flag_set_on_score_with_zero_verified_evidence(monkeypatch):
    """D5: when research finished with zero verified evidence, the score must
    carry a research_incomplete flag in its metrics."""
    conn = _Conn()
    saved_scores = []
    job_result = SimpleNamespace(
        ats_provider=None, ats_token=None, ats_detected_by=None,
        careers_url=None, method="unknown", source=None,
        hiring_signal="unknown", notes=None, postings=[],
    )
    monkeypatch.setattr(pipeline.ats, "detect", _async_value(None))
    monkeypatch.setattr(pipeline, "discover_jobs", _async_value(job_result))
    monkeypatch.setattr(pipeline, "Fetcher", _Fetcher)
    monkeypatch.setattr(pipeline.db, "load_suppression", lambda _conn: set())
    monkeypatch.setattr(pipeline.db, "start_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "finish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "upsert_company", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "upsert_postings", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "save_score", lambda _conn, _run_id, result: saved_scores.append(result))
    monkeypatch.setattr(pipeline.db, "set_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "is_validated_current_posting", lambda _posting: True)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline, "evaluate", lambda _cfg, company, _postings, _now: ScoreResult(
        domain=company.domain, score=80, tier="A",
    ))

    company = Company(domain="incomplete.example")
    company.research_outcomes = {
        "_summary": {
            "status": "needs_review",
            "counts": {"verified": 0, "carried_forward": 9},
        },
    }

    cfg = SimpleNamespace(
        http={"user_agent": "test", "per_host_delay_seconds": 0, "timeout_seconds": 1,
              "cache_ttl_hours": 1, "max_concurrency": 1},
        raw={"profile": "test"},
        classify=lambda _title, _context="": [],
    )
    asyncio.run(pipeline.run(cfg, [company], conn, "run-1"))

    assert len(saved_scores) == 1
    assert saved_scores[0].metrics.get("research_incomplete") is True


# ---------------------------------------------------------------------------
# D7 regression: finish_run records honest outcome in notes
# ---------------------------------------------------------------------------

def test_finish_run_notes_include_outcome_completed(monkeypatch):
    """D7: a fully successful run records outcome=completed."""
    finished: list[dict] = []

    def capture_finish(_conn, _run_id, notes=""):
        finished.append({"notes": notes})

    conn = _Conn()
    job_result = SimpleNamespace(
        ats_provider=None, ats_token=None, ats_detected_by=None,
        careers_url=None, method="unknown", source=None,
        hiring_signal="unknown", notes=None, postings=[],
    )
    monkeypatch.setattr(pipeline.ats, "detect", _async_value(None))
    monkeypatch.setattr(pipeline, "discover_jobs", _async_value(job_result))
    monkeypatch.setattr(pipeline, "Fetcher", _Fetcher)
    monkeypatch.setattr(pipeline.db, "load_suppression", lambda _conn: set())
    monkeypatch.setattr(pipeline.db, "start_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "finish_run", capture_finish)
    monkeypatch.setattr(pipeline.db, "upsert_company", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "upsert_postings", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "save_score", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "set_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "is_validated_current_posting", lambda _posting: True)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline, "evaluate", lambda _cfg, company, _postings, _now: ScoreResult(
        domain=company.domain, score=80, tier="A",
    ))

    company = Company(domain="ok.example")
    company.research_outcomes = {
        "_summary": {"status": "complete", "counts": {"verified": 5}},
    }
    cfg = SimpleNamespace(
        http={"user_agent": "test", "per_host_delay_seconds": 0, "timeout_seconds": 1,
              "cache_ttl_hours": 1, "max_concurrency": 1},
        raw={"profile": "test"},
        classify=lambda _title, _context="": [],
    )
    asyncio.run(pipeline.run(cfg, [company], conn, "run-ok"))

    assert len(finished) == 1
    assert "outcome=completed;" in finished[0]["notes"]
    assert "failed=0" in finished[0]["notes"]


def test_finish_run_notes_include_outcome_with_gaps(monkeypatch):
    """D7: a run with research-incomplete companies records outcome=completed_with_gaps."""
    finished: list[dict] = []

    def capture_finish(_conn, _run_id, notes=""):
        finished.append({"notes": notes})

    conn = _Conn()
    job_result = SimpleNamespace(
        ats_provider=None, ats_token=None, ats_detected_by=None,
        careers_url=None, method="unknown", source=None,
        hiring_signal="unknown", notes=None, postings=[],
    )
    monkeypatch.setattr(pipeline.ats, "detect", _async_value(None))
    monkeypatch.setattr(pipeline, "discover_jobs", _async_value(job_result))
    monkeypatch.setattr(pipeline, "Fetcher", _Fetcher)
    monkeypatch.setattr(pipeline.db, "load_suppression", lambda _conn: set())
    monkeypatch.setattr(pipeline.db, "start_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "finish_run", capture_finish)
    monkeypatch.setattr(pipeline.db, "upsert_company", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "upsert_postings", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "save_score", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "set_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.db, "is_validated_current_posting", lambda _posting: True)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline, "evaluate", lambda _cfg, company, _postings, _now: ScoreResult(
        domain=company.domain, score=80, tier="A",
    ))

    company = Company(domain="incomplete.example")
    company.research_outcomes = {
        "_summary": {"status": "needs_review", "counts": {"verified": 0, "carried_forward": 9}},
    }
    cfg = SimpleNamespace(
        http={"user_agent": "test", "per_host_delay_seconds": 0, "timeout_seconds": 1,
              "cache_ttl_hours": 1, "max_concurrency": 1},
        raw={"profile": "test"},
        classify=lambda _title, _context="": [],
    )
    asyncio.run(pipeline.run(cfg, [company], conn, "run-gaps"))

    assert len(finished) == 1
    assert "outcome=completed_with_gaps" in finished[0]["notes"]
    assert "research_incomplete=1" in finished[0]["notes"]


@pytest.mark.parametrize("failure", [None, RuntimeError("page reader broke")])
def test_cited_pages_are_checked_before_scoring_and_never_fail_a_company(monkeypatch, failure):
    seen = []

    async def confirm(company, reader, *, postings):
        seen.append((company.domain, reader is not None, len(postings)))
        if failure:
            raise failure

    monkeypatch.setattr(pipeline.page_confirmation, "confirm_company", confirm)
    stats = _run_pipeline(monkeypatch, hiring_signal="unknown", postings=[])
    assert seen == [("acme.example", True, 0)]
    assert stats.scored == 1 and stats.failed == 0
