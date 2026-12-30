"""Global company de-duplication across research runs.

Offline: a fake in-memory PostgREST (same idea as test_db_roundtrip.FakeConn,
plus insert_if_absent / delete / in. filters) drives the real db.py and
discover.run_discovery code paths. Only the network edges are faked -- the
discovery provider, LLM enrichment, scoring pipeline and the Outreach client.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from csg import db, discover
from csg.dedupe import ExistingCompanies, find_duplicate_groups, normalize_domain, normalize_name
from csg.discovery import research
from csg.discovery.base import CompanyCandidate
from csg.discovery.resolver import deduplicate_and_resolve
from csg.models import Company, ProvenanceValue
from pg_fake import FakeConn

pytestmark = pytest.mark.usefixtures("lineage_ok")

# --- pure normalization -----------------------------------------------------

@pytest.mark.parametrize("raw", [
    "company.com", "COMPANY.COM", "www.company.com", "https://www.Company.com/",
    "http://company.com/careers?x=1#y", "company.com:443", "company.com.",
    "  https://user@www.company.com:8080/a/b  ",
])
def test_domain_variants_normalize_to_one_key(raw):
    assert normalize_domain(raw) == "company.com"


def test_name_variants_normalize_to_one_key():
    keys = {normalize_name(n) for n in ("Acme Staffing, Inc.", "ACME STAFFING INC", "Acme  Staffing LLC", "Acmé Staffing")}
    assert keys == {"acmestaffing"}


def test_short_or_generic_names_never_match_by_name():
    assert normalize_name("Inc") == ""
    assert normalize_name("Ace Co") == ""  # too short to identify a company


def test_resolver_collapses_url_variants_within_a_batch():
    now = datetime.now()
    cands = [CompanyCandidate(domain=d, source="t", discovered_at=now)
             for d in ("Foo.com", "https://www.foo.com/jobs", "foo.com:443", "bar.com", "")]
    assert [c.domain for c in deduplicate_and_resolve(cands)] == ["foo.com", "bar.com"]


def test_existing_lookup_prefers_domain_then_name():
    idx = ExistingCompanies([{"domain": "acme.com", "name": "Acme Staffing Inc"}])
    assert idx.lookup("https://WWW.acme.com/x", "Other").matched_by == "domain"
    m = idx.lookup("acme-staffing.io", "ACME Staffing, LLC")
    assert (m.domain, m.matched_by) == ("acme.com", "name")
    assert idx.lookup("different.com", "Different Corp") is None
    assert idx.lookup("x.com", "Ace") is None


def test_find_duplicate_groups_reports_legacy_duplicates():
    rows = [{"domain": "foo.com", "name": "Foo"}, {"domain": "Foo.com", "name": "Foo"},
            {"domain": "a.com", "name": "Globex Corp"}, {"domain": "b.com", "name": "Globex Inc"},
            {"domain": "solo.com", "name": "Solo Systems"}]
    kinds = {(g["kind"], tuple(g["domains"])) for g in find_duplicate_groups(rows)}
    assert ("domain", ("Foo.com", "foo.com")) in kinds
    assert ("name", ("a.com", "b.com")) in kinds
    assert len(kinds) == 2


# --- claim_company: atomic, never overwrites --------------------------------

def test_claim_company_inserts_once_and_never_overwrites():
    conn = FakeConn()
    assert db.claim_company(conn, Company(domain="acme.com", name="Acme", region="GA", status="scored")) is True
    assert db.claim_company(conn, Company(domain="acme.com", name="Changed", region="TX")) is False
    row = conn.tables["companies"][0]
    assert (row["name"], row["region"], row["status"]) == ("Acme", "GA", "scored")


def test_concurrent_claims_create_exactly_one_company():
    conn = FakeConn()
    wins: list[bool] = []

    def go():
        wins.append(db.claim_company(conn, Company(domain="race.com", name="Race")))

    threads = [threading.Thread(target=go) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wins.count(True) == 1
    assert len(conn.tables["companies"]) == 1


def test_enrichment_timeout_is_counted_and_reports_progress(monkeypatch):
    candidate = CompanyCandidate(
        domain="slow.example", name="Slow", source="fake", discovered_at=datetime.now(),
    )
    progress = []

    # Each stage now owns its timeout budget (gemini_queue), so a provider
    # timeout arrives as this exception instead of an outer wait_for cancelling
    # the whole enrichment pipeline.
    async def times_out(company, **_kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(discover, "ENRICH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(discover, "LATE_RESPONSE_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(discover, "enrich_company_firmographics", times_out)

    pairs, skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", lambda *event: progress.append(event),
    ))

    assert len(pairs) == 1 and skipped == 0
    assert failures == {"timeout": 1}
    assert progress[0][0:3] == ("enrich", 0, 1)
    assert "researching slow.example" in progress[0][3]
    assert progress[-1][0:3] == ("enrich", 1, 1)


def test_enrichment_timeout_cancellation_does_not_mutate_company(monkeypatch):
    candidate = CompanyCandidate(
        domain="slow.example", name="Slow", source="fake", discovered_at=datetime.now(),
    )
    checkpoints = {}

    async def times_out(company, **_kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(discover, "ENRICH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(discover, "LATE_RESPONSE_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(discover, "enrich_company_firmographics", times_out)

    pairs, _skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None,
        checkpoint_load=lambda key: checkpoints.get(key),
        checkpoint_save=lambda key, status, payload: checkpoints.update({key: {"status": status, "payload": payload}}) is None,
        run_id="disc-cancellation-test",
    ))

    assert failures == {"timeout": 1}
    assert pairs[0][1].employee_count is None
    assert checkpoints["enrich:slow.example"]["status"] == "failed"


def test_done_enrichment_checkpoint_recovers_without_api_repeat(monkeypatch):
    candidate = CompanyCandidate(
        domain="done.example", name="Done", source="fake", discovered_at=datetime.now(),
    )
    cached = Company(domain="done.example", name="Done")
    checkpoints = {
        "enrich:done.example": {
            "status": "done",
            "payload": {"company": cached.model_dump(mode="json")},
        }
    }
    calls = []

    async def should_not_run(company):
        calls.append(company.domain)
        return None

    monkeypatch.setattr(discover, "enrich_company_firmographics", should_not_run)

    pairs, _skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None,
        checkpoint_load=lambda key: checkpoints.get(key),
        checkpoint_save=lambda key, status, payload: True,
    ))

    assert calls == []
    assert failures == {}
    assert pairs[0][1].domain == "done.example"


def test_zero_evidence_needs_review_checkpoint_is_retried_once_per_version():
    outcomes = {
        field: {"status": "found_but_rejected", "reason": "grounding unavailable"}
        for field in research._FIELD_CRITERIA
    }
    summary = {"status": "needs_review", "review_fields": {"grounding": "unavailable"}}
    payload = {"company": Company(domain="empty.example").model_dump(mode="json")}
    old = {"status": "done", "payload": {**payload, "completeness": summary}}
    assert discover._enrichment_checkpoint_is_reusable(old) is False

    old_failed = {
        "status": "failed",
        "payload": {**payload, "completeness": summary, "reason": "ungrounded_response"},
    }
    assert discover._enrichment_checkpoint_is_reusable(old_failed) is False

    retried = {
        "status": "done",
        "payload": {
            **payload, "completeness": summary,
            "review_recovery_version": discover.ENRICHMENT_RECOVERY_VERSION,
            "review_recovery_attempted": True,
        },
    }
    assert discover._enrichment_checkpoint_is_reusable(retried) is True

    verified = {
        "status": "done",
        "payload": {
            "company": Company(
                domain="partial.example",
                research_outcomes={
                    "employee_range": {"status": "accepted_and_mapped"},
                    "_summary": summary,
                },
            ).model_dump(mode="json"),
            "completeness": summary,
        },
    }
    assert discover._enrichment_checkpoint_is_reusable(verified) is True


def test_researched_checkpoint_resumes_profiler_without_repeating_gemini(monkeypatch):
    candidate = CompanyCandidate(
        domain="resume.example", name="Resume", source="fake", discovered_at=datetime.now(),
    )
    cached = Company(
        domain="resume.example", name="Resume",
        research_outcomes={
            "employee_range": {"status": "accepted_and_mapped", "criterion": "automatic_company_size"},
            "_summary": {"status": "partial"},
        },
    )
    checkpoints = {
        "enrich:resume.example": {
            "status": "researched",
            "payload": {"company": cached.model_dump(mode="json"), "reason": None},
        }
    }
    calls = []

    async def should_not_run(company, **_kwargs):
        calls.append(company.domain)
        return None

    monkeypatch.setattr(discover, "enrich_company_firmographics", should_not_run)

    pairs, _skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None,
        checkpoint_load=lambda key: checkpoints.get(key),
        checkpoint_save=lambda key, status, payload: True,
        run_id="resume-run",
    ))

    assert calls == []
    assert failures == {}
    assert pairs[0][1].domain == "resume.example"


def test_site_checkpoint_restores_missing_facts_without_overwriting_stronger_values():
    live = Company(
        domain="site.example",
        employee_count=ProvenanceValue(value=500, source="gemini_grounded_search"),
        research_evidence=[{"evidence_key": "gemini", "field": "employee_range", "source_tier": 1}],
    )
    saved = Company(
        domain="site.example",
        website=ProvenanceValue(value="https://site.example", source="official_site"),
        headquarters=ProvenanceValue(
            value={"city": "Austin", "state": "TX"}, source="official_site",
        ),
        employee_count=ProvenanceValue(value=100, source="official_site"),
        careers_url="https://site.example/careers",
        research_evidence=[
            {"evidence_key": "site", "field": "official_website", "source_tier": 1},
            {"evidence_key": "other", "field": "industry", "source_tier": 3},
        ],
    )

    restored = discover._restore_site_checkpoint(live, {
        "profile": {"status": "ok", "extractor": discover.site_profile.EXTRACTOR_VERSION},
        "company": saved.model_dump(mode="json"),
    })

    assert restored["status"] == "ok"
    assert live.website.value == "https://site.example"
    assert live.headquarters.value["city"] == "Austin"
    assert live.employee_count.value == 500  # stronger Gemini value retained
    assert live.careers_url == "https://site.example/careers"
    assert [item["evidence_key"] for item in live.research_evidence] == ["gemini", "site"]


def test_profiler_failure_after_successful_gemini_keeps_research_success(monkeypatch):
    from csg.discovery import site_profile

    candidate = CompanyCandidate(
        domain="site-down.example", name="Site Down", source="fake", discovered_at=datetime.now(),
    )

    async def enrich(company, **_kwargs):
        company.employee_count = ProvenanceValue(value=100, source="gemini_grounded_search")
        company.research_outcomes["employee_range"] = {
            "status": "accepted_and_mapped", "criterion": "automatic_company_size",
        }
        company.research_outcomes["_summary"] = {"status": "partial"}
        return "incomplete_result"

    async def broken(_company):
        return {"status": "error", "error": "robots.txt blocked"}

    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)
    monkeypatch.setattr(site_profile, "profile_official_site", broken)

    pairs, _skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None, run_id="site-failure",
    ))

    company = pairs[0][1]
    assert failures == {}
    assert company.employee_count.value == 100
    assert company.research_outcomes["_summary"]["status"] == "partial"
    assert company.research_outcomes["_site_profile"]["status"] == "error"


def test_profiler_success_cannot_hide_a_gemini_operational_failure(monkeypatch):
    from csg.discovery import site_profile

    candidate = CompanyCandidate(
        domain="provider-down.example", name="Provider Down", source="fake", discovered_at=datetime.now(),
    )

    async def failed(company, **_kwargs):
        return "timeout"

    async def profile(company):
        company.employee_count = ProvenanceValue(value=40, source="gemini_grounded_search")
        return {"status": "ok", "fields": {"employee_count": "accepted"}}

    monkeypatch.setattr(discover, "enrich_company_firmographics", failed)
    monkeypatch.setattr(site_profile, "profile_official_site", profile)

    pairs, _skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None, run_id="provider-failure",
    ))

    company = pairs[0][1]
    assert failures == {"timeout": 1}
    assert company.employee_count.value == 40
    assert company.research_outcomes["_site_profile"]["status"] == "ok"
    assert company.research_outcomes["_summary"]["status"] == "failed"
    assert company.research_outcomes["_summary"]["failure_reason"] == "timeout"


def test_nonempty_enrichment_reason_is_saved_as_failed_checkpoint(monkeypatch):
    candidate = CompanyCandidate(
        domain="quota.example", name="Quota", source="fake", discovered_at=datetime.now(),
    )
    checkpoints = {}

    async def failed_enrichment(company):
        return "quota_exhausted"

    monkeypatch.setattr(discover, "enrich_company_firmographics", failed_enrichment)

    asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None,
        checkpoint_save=lambda key, status, payload: checkpoints.update(
            {key: {"status": status, "payload": payload}}
        ) is None,
    ))

    assert checkpoints["enrich:quota.example"]["status"] == "failed"


def test_mixed_enrichment_attempts_each_company_and_keeps_distinct_outcomes(monkeypatch):
    candidates = [
        CompanyCandidate(domain="complete.example", name="Complete", source="fake", discovered_at=datetime.now()),
        CompanyCandidate(domain="partial.example", name="Partial", source="fake", discovered_at=datetime.now()),
    ]
    calls = []
    checkpoints = {}

    async def enrich(company, **_kwargs):
        calls.append(company.domain)
        if company.domain == "complete.example":
            company.research_outcomes = {
                field: {"status": "accepted_and_mapped", "criterion": criterion}
                for field, criterion in research._FIELD_CRITERIA.items()
            }
            company.research_outcomes["_summary"] = {"status": "complete", "missing_fields": {}, "blocking_fields": {}}
            return None
        company.research_outcomes["employee_range"] = {
            "status": "not_returned", "reason": "Gemini omitted employee_count",
        }
        company.research_outcomes["_summary"] = {
            "status": "partial", "missing_fields": {"employee_range": "Gemini omitted employee_count"},
            "blocking_fields": {"employee_range": "Gemini omitted employee_count"},
        }
        return "incomplete_result"

    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)

    pairs, skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(), candidates, "US", None,
        checkpoint_save=lambda key, status, payload: checkpoints.update(
            {key: {"status": status, "payload": payload}}
        ) is None,
        run_id="run-mixed",
    ))

    assert set(calls) == {"complete.example", "partial.example"}
    assert skipped == 0
    assert failures == {}
    assert checkpoints["enrich:complete.example"]["status"] == "done"
    assert checkpoints["enrich:partial.example"]["status"] == "done"
    assert pairs[0][1].research_outcomes["_summary"]["status"] == "complete"
    assert pairs[1][1].research_outcomes["_summary"]["status"] == "partial"
    assert "failure_reason" not in pairs[1][1].research_outcomes["_summary"]


def test_partial_firmographics_are_checkpointed_and_available_on_retry(monkeypatch):
    candidate = CompanyCandidate(
        domain="partial.example", name="Partial", source="fake", discovered_at=datetime.now(),
    )
    checkpoints = {}
    calls = []

    async def enrich(company):
        calls.append(company.domain)
        if len(calls) == 1:
            company.employee_count = ProvenanceValue(
                value=500, source="gemini_grounded_search",
                url="https://partial.example/about", method="estimated", confidence="medium",
            )
            company.research_evidence.append({
                "evidence_key": "valid-evidence", "field": "employee_range",
                "source_url": "https://partial.example/about",
            })
            company.research_outcomes["employee_range"] = {
                "status": "accepted_and_mapped", "criterion": "automatic_company_size",
            }
        else:
            assert company.employee_count is not None
            assert company.employee_count.value == 500
            assert company.research_evidence[0]["evidence_key"] == "valid-evidence"
        return "partial"

    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)

    def save(key, status, payload):
        checkpoints[key] = {"status": status, "payload": payload}
        return True

    first = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None,
        checkpoint_save=save, run_id="partial-resume",
    ))
    assert first[2] == {}
    checkpoint_company = checkpoints["enrich:partial.example"]["payload"]["company"]
    assert checkpoint_company["employee_count"]["value"] == 500
    assert checkpoint_company["research_evidence"][0]["evidence_key"] == "valid-evidence"
    assert checkpoint_company["research_outcomes"]["_summary"]["status"] == "partial"
    assert checkpoints["enrich:partial.example"]["status"] == "done"

    second = asyncio.run(discover._enrich_all(
        FakeConn(), [candidate], "GA", None,
        checkpoint_load=lambda key: checkpoints.get(key),
        checkpoint_save=save, run_id="partial-resume",
    ))
    assert calls == ["partial.example"]
    assert second[0][0][1].employee_count.value == 500
    assert second[0][0][1].research_evidence[0]["evidence_key"] == "valid-evidence"
    assert second[0][0][1].research_outcomes["_summary"]["status"] == "partial"


def test_resume_selection_uses_latest_failed_checkpoint_independent_of_ats():
    from csg import db

    jobs = [
        {"job_id": "resume-job", "status": "done", "created_at": "2026-01-02"},
        {"job_id": "original-job", "status": "done", "created_at": "2026-01-01"},
    ]
    checkpoints = {
        "resume-job": [
            {"checkpoint_key": "enrich:completed.example", "status": "done", "payload": {}},
        ],
        "original-job": [
            {"checkpoint_key": "enrich:failed-with-ats.example", "status": "done",
             "payload": {"reason": "quota_exhausted"}},
            {"checkpoint_key": "enrich:completed.example", "status": "failed",
             "payload": {"reason": "older failure"}},
            {"checkpoint_key": "enrich:failed.example", "status": "failed",
             "payload": {"reason": "request_error"}},
        ],
    }

    class CheckpointConn:
        def select(self, table, **params):
            if table == "agent_jobs":
                return jobs
            if table == "agent_job_checkpoints":
                return checkpoints[params["job_id"][3:]]
            raise AssertionError(f"unexpected table: {table}")

    assert db.stalled_companies(CheckpointConn(), "run-1") == [
        "failed-with-ats.example", "failed.example",
    ]


def test_historical_partial_checkpoint_is_not_stalled_or_repeated(monkeypatch):
    from csg import db
    from csg.discover import _needs_enrichment

    saved = Company(domain="partial.example", name="Partial", region="US")
    saved.employee_count = ProvenanceValue(
        value=500, source="gemini_grounded_search", url="https://partial.example/about",
        method="reported", confidence="high",
    )
    saved.research_outcomes = {
        field: {"status": "accepted_and_mapped", "criterion": criterion}
        for field, criterion in research._FIELD_CRITERIA.items()
    }
    saved.research_outcomes["funding"] = {
        "status": "searched_but_not_found", "reason": "No reliable information was returned",
    }
    saved.research_outcomes["_summary"] = {
        "status": "failed",
        "failure_reason": "incomplete_result",
        "missing_fields": {"funding": "No reliable information was returned"},
        "blocking_fields": {},
    }
    assert not _needs_enrichment(saved)

    jobs = [{"job_id": "original-job", "status": "done", "created_at": "2026-01-01"}]
    checkpoints = {
        "original-job": [
            {"checkpoint_key": "enrich:partial.example", "status": "failed",
             "payload": {"reason": "incomplete_result", "company": saved.model_dump(mode="json")}},
            {"checkpoint_key": "enrich:quota.example", "status": "failed",
             "payload": {"reason": "quota_exhausted"}},
        ],
    }

    class CheckpointConn:
        def select(self, table, **params):
            if table == "agent_jobs":
                return jobs
            if table == "agent_job_checkpoints":
                return checkpoints[params["job_id"][3:]]
            raise AssertionError(table)

    assert db.stalled_companies(CheckpointConn(), "run-1") == ["quota.example"]

    calls = []

    async def enrich(company, **_kwargs):
        calls.append(company.domain)
        return "quota_exhausted"

    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)
    pairs, skipped, failures = asyncio.run(discover._enrich_all(
        FakeConn(),
        [CompanyCandidate(domain="partial.example", name="Partial", source="fake", discovered_at=datetime.now())],
        "US", None,
        checkpoint_load=lambda key: {
            "enrich:partial.example": checkpoints["original-job"][0],
        }.get(key),
    ))

    assert calls == []
    assert skipped == 1
    assert failures == {}
    summary = pairs[0][1].research_outcomes["_summary"]
    assert summary["status"] == "complete_with_gaps"
    assert pairs[0][1].employee_count.value == 500
    assert "failure_reason" not in summary


def test_resume_stalled_retries_failed_only_and_preserves_success(monkeypatch):
    failed_company = Company(domain="failed.example", name="Failed", region="US")
    successful_company = Company(domain="success.example", name="Success", region="US")
    successful_company.research_outcomes = {
        field: {"status": "accepted_and_mapped", "criterion": criterion}
        for field, criterion in research._FIELD_CRITERIA.items()
    }
    successful_company.research_outcomes["_summary"] = {
        "status": "complete", "missing_fields": {}, "blocking_fields": {},
    }
    checkpoints = {
        "enrich:failed.example": {
            "status": "failed",
            "payload": {
                "company": failed_company.model_dump(mode="json"),
                "reason": "quota_exhausted",
            },
        },
        "enrich:success.example": {
            "status": "done",
            "payload": {"company": successful_company.model_dump(mode="json")},
        },
    }
    provider_calls = []
    saved = {}

    class ResumeConn:
        def commit(self):
            pass

        def select(self, table, **_params):              # the run's discovery job (its region): none
            assert table == "agent_jobs"
            return []

    async def enrich(company, **_kwargs):
        provider_calls.append(company.domain)
        company.research_outcomes = {
            field: {"status": "accepted_and_mapped", "criterion": criterion}
            for field, criterion in research._FIELD_CRITERIA.items()
        }
        company.research_outcomes["_summary"] = {
            "status": "complete", "missing_fields": {}, "blocking_fields": {},
        }
        return None

    async def run_pipeline(*_args, **_kwargs):
        return discover.pipeline.Stats()

    monkeypatch.setattr(discover.db, "get_company", lambda _conn, domain: {
        "failed.example": failed_company,
        "success.example": successful_company,
    }[domain])
    monkeypatch.setattr(discover.db, "upsert_company", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)
    monkeypatch.setattr(discover.pipeline, "run", run_pipeline)
    monkeypatch.setattr(discover.export, "to_csv", lambda *_args, **_kwargs: "csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda *_args, **_kwargs: "jsonl")

    stats = asyncio.run(discover.resume_stalled(
        object(), "run-1", ["failed.example", "success.example"],
        conn=ResumeConn(),
        checkpoint_load=lambda key: checkpoints.get(key),
        checkpoint_save=lambda key, status, payload: saved.update(
            {key: {"status": status, "payload": payload}}
        ) is None,
    ))

    assert provider_calls == ["failed.example"]
    assert saved["enrich:failed.example"]["status"] == "done"
    assert "enrich:success.example" not in saved
    assert stats.enriched == 1


def test_resume_stalled_keeps_gemini_quota_failure_queued(monkeypatch):
    company = Company(domain="quota.example", name="Quota", region="US")
    checkpoints = {
        "enrich:quota.example": {
            "status": "failed",
            "payload": {"company": company.model_dump(mode="json"), "reason": "quota_exhausted"},
        },
    }
    saved = {}

    class ResumeConn:
        pass

    monkeypatch.setattr(discover.db, "get_company", lambda _conn, _domain: company)

    async def blocked(company, **_kwargs):
        raise discover.GeminiQuotaBlocked("monthly_quota", retry_after=60)

    monkeypatch.setattr(discover, "enrich_company_firmographics", blocked)
    with pytest.raises(discover.GeminiQuotaBlocked):
        asyncio.run(discover.resume_stalled(
            object(), "run-quota", [company.domain],
            conn=ResumeConn(),
            checkpoint_load=lambda key: checkpoints.get(key),
            checkpoint_save=lambda key, status, payload: saved.update(
                {key: {"status": status, "payload": payload}}
            ) is None,
        ))

    queued = saved["enrich:quota.example"]
    assert queued["status"] == "queued"
    assert queued["payload"]["provider_error"]["error_kind"] == "monthly_quota"
    assert queued["payload"]["retry_after_seconds"] == 60


# --- run_discovery end to end (network edges faked) --------------------------

class _Env:
    """Wires run_discovery to fakes and records what reached Outreach."""

    def __init__(self, monkeypatch, conn: FakeConn) -> None:
        self.conn = conn
        self.found: list[tuple[str, str]] = []          # (domain, name) the provider returns
        # Per-round answers: when set, round N returns rounds[N] (and nothing past
        # the end); when None every round returns `found`, like a saturated region.
        self.rounds: list[list[tuple[str, str]]] | None = None
        self.provider_calls: list[dict] = []
        self.fail_at: dict[int, Exception] = {}          # round index -> error the provider raises
        self.region_states: dict[str, set[str]] = {}
        self.import_calls: list[str] = []
        self.campaigns: list[dict] = []
        self.pipeline_domains: list[list[str]] = []
        self.enriched: list[str] = []
        env = self

        class Provider:
            name = "fake"
            def __init__(self, **_): ...
            async def discover(self, region, limit, round_index=0, exclude=None):
                env.provider_calls.append({"region": region, "limit": limit, "round_index": round_index,
                                           "exclude": list(exclude or [])})
                if round_index in env.fail_at:
                    raise env.fail_at[round_index]
                if env.rounds is None:
                    found = env.found
                else:
                    found = env.rounds[round_index] if round_index < len(env.rounds) else []
                now = datetime.now()
                return [CompanyCandidate(domain=d, name=n, source="fake", discovered_at=now) for d, n in found]

        class Fetcher:
            def __init__(self, **_): ...
            async def __aenter__(self): return self
            async def __aexit__(self, *a): ...

        async def enrich(company):
            env.enriched.append(company.domain)
            company.research_outcomes = {
                field: {"status": "accepted_and_mapped", "criterion": criterion}
                for field, criterion in research._FIELD_CRITERIA.items()
            }
            company.research_outcomes["_summary"] = {
                "status": "complete", "missing_fields": {}, "blocking_fields": {},
            }

        async def fake_pipeline(cfg, companies, conn_, run_id, **kw):
            env.pipeline_domains.append([c.domain for c in companies])
            db.start_run(conn_, run_id, "default", len(companies))
            for c in companies:
                c.status = "scored"
                db.upsert_company(conn_, c)
                conn_.upsert("scores", [{"domain": c.domain, "run_id": run_id, "score": 90.0, "tier": "A",
                                         "scored_at": "2026-10-07T00:00:00"}], on_conflict="domain,run_id")
            return SimpleNamespace(tiers={"A": len(companies)}, companies=len(companies))

        async def fake_qualify(conn_, run_id, top_n, stats, on_progress):
            stats.qualify = {"ok": True}

        class OutreachClient:
            def __init__(self, base): ...
            def close(self): ...
            def import_prospects(self, run_id, tiers):
                env.import_calls.append(run_id)
                domains = [r["domain"] for r in env.conn.tables.get("scores", []) if r["run_id"] == run_id]
                return {"imported": len(domains), "domains": domains}
            def create_campaign(self, **kw):
                env.campaigns.append(kw)
                return {"campaign": {"campaign_id": f"c{len(env.campaigns)}"}, "item_count": 1}

        import csg.outreach_client as oc
        monkeypatch.setattr(oc, "OutreachClient", OutreachClient)
        monkeypatch.setattr(discover, "WebSearchProvider", Provider)
        monkeypatch.setattr(discover, "Fetcher", Fetcher)
        monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)
        monkeypatch.setattr(discover.pipeline, "run", fake_pipeline)
        monkeypatch.setattr(discover, "_auto_qualify_and_contact", fake_qualify)
        monkeypatch.setattr(discover.export, "to_csv", lambda *a, **k: "x.csv")
        monkeypatch.setattr(discover.export, "to_jsonl", lambda *a, **k: "x.jsonl")
        self.cfg = SimpleNamespace(
            resolve_region=lambda r: r or "GA", raw={"profile": "default"}, auto_qualify_top_n=5,
            region_states=lambda r: set(env.region_states.get(r, ())),
            outreach_api_base="http://fake-outreach",
            http={"user_agent": "t", "per_host_delay_seconds": 0, "timeout_seconds": 1,
                  "cache_ttl_hours": 1, "max_concurrency": 1},
        )

    def mark_qualified(self, domain: str, run_id: str) -> None:
        self.conn.upsert("qualifications", [{"domain": domain, "run_id": run_id,
                                             "qualified_at": "2026-10-07T00:00:00"}],
                         on_conflict="domain,run_id")

    def run(self, run_id: str, region: str = "GA", limit: int = 100, **kwargs):
        return asyncio.run(discover.run_discovery(
            self.cfg, region=region, limit=limit, conn=self.conn, run_id=run_id, **kwargs))

    @property
    def companies(self):
        return self.conn.tables.get("companies", [])


@pytest.fixture
def env(monkeypatch):
    return _Env(monkeypatch, FakeConn())


@pytest.fixture
def legacy_mode(monkeypatch):
    """RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED=false: one discovery pass, and every
    stored match judged only by the original settled rule."""
    monkeypatch.setenv("RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED", "false")


def test_discovery_scores_and_persists_company_with_optional_research_gaps(env, monkeypatch):
    env.found = [("partial.example", "Partial Example")]

    async def enrich(company):
        company.employee_count = ProvenanceValue(
            value=500, source="gemini_grounded_search",
            url="https://partial.example/about", method="reported", confidence="high",
        )
        company.research_outcomes = {
            field: {
                "status": "searched_but_not_found",
                "criterion": criterion,
                "reason": "No reliable information was returned",
            }
            for field, criterion in research._FIELD_CRITERIA.items()
        }
        company.research_outcomes["employee_range"] = {
            "status": "accepted_and_mapped",
            "criterion": research._FIELD_CRITERIA["employee_range"],
            "evidence_keys": ["employee-evidence"],
        }
        return None

    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)

    stats = env.run("incomplete-facts-run")
    saved = next(row for row in env.companies if row["domain"] == "partial.example")
    summary = stats.enrichment_summary["partial.example"]

    assert env.pipeline_domains == [["partial.example"]]
    assert stats.enrich_failures == {}
    assert summary["status"] == "complete_with_gaps"
    assert stats.enrich_complete_with_gaps == 1
    assert saved["employee_count"]["value"] == 500
    assert saved["research_outcomes"]["funding"]["status"] == "searched_but_not_found"
    assert saved["research_outcomes"]["_summary"]["status"] == "complete_with_gaps"


def test_settled_company_is_left_out_before_research_in_any_state(env):
    env.found = [("acme.com", "Acme Staffing")]
    a = env.run("disc-A", region="GA")
    assert a.duplicates_existing == 0 and len(env.companies) == 1
    env.companies[0]["status"] = "scored"
    env.mark_qualified("acme.com", "disc-A")

    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B", region="TX")

    # Qualified in an earlier run: settled, so it never takes a place in B (not
    # even a different state's). It is counted, not researched, scored or handed over.
    assert b.excluded_before_discovery["settled"] == 1
    assert b.eligible_found == 0 and b.discovered == 0
    assert len(env.companies) == 1
    assert env.companies[0]["region"] == "GA" and env.companies[0]["status"] == "scored"  # not reset
    assert [s["run_id"] for s in env.conn.tables["scores"]] == ["disc-A"]
    assert env.enriched.count("acme.com") == 1
    assert env.conn.tables.get("run_company_matches", []) == []


def test_kill_switch_records_a_settled_duplicate_as_a_match(env, legacy_mode):
    env.found = [("acme.com", "Acme Staffing")]
    a = env.run("disc-A", region="GA")
    assert a.duplicates_existing == 0 and len(env.companies) == 1
    env.companies[0]["status"] = "scored"
    env.mark_qualified("acme.com", "disc-A")

    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B", region="TX")

    assert len(env.companies) == 1
    assert env.companies[0]["region"] == "GA" and env.companies[0]["status"] == "scored"  # not reset
    assert b.duplicates_existing == 1
    assert b.existing_matches == [{"domain": "acme.com", "matched_by": "domain"}]
    assert b.as_dict()["company_outcomes"] == [{
        "domain": "acme.com",
        "outcome": "duplicate",
        "reason": "qualified_in_prior_run",
        "matched_by": "domain",
    }]
    assert [s["run_id"] for s in env.conn.tables["scores"]] == ["disc-A"]
    assert env.enriched.count("acme.com") == 1


def test_incomplete_firmographic_provenance_is_not_skipped():
    from datetime import datetime, timedelta, timezone

    from csg.discover import _needs_enrichment
    from csg.models import Company, ProvenanceValue

    recent = Company(
        domain="recent.example",
        employee_count=ProvenanceValue(
            value=100, source="search", fetched_at=datetime.now(timezone.utc),
            method="estimated", confidence="medium",
        ),
    )
    stale = Company(
        domain="stale.example",
        employee_count=ProvenanceValue(
            value=100, source="search", fetched_at=datetime.now(timezone.utc) - timedelta(days=31),
            method="estimated", confidence="medium",
        ),
    )
    complete = Company(
        domain="complete.example",
        employee_count=ProvenanceValue(
            value=100, source="profile", url="https://complete.example/about",
            fetched_at=datetime.now(timezone.utc) - timedelta(days=365),
            method="estimated", confidence="medium",
        ),
    )

    assert _needs_enrichment(recent)
    assert _needs_enrichment(stale)
    complete.research_outcomes["_summary"] = {
        "status": "complete", "missing_fields": {}, "blocking_fields": {},
    }
    assert not _needs_enrichment(complete)


def test_url_and_name_formatting_variants_match_the_existing_company(env):
    env.found = [("acme.com", "Acme Staffing, Inc.")]
    env.run("disc-A")
    env.mark_qualified("acme.com", "disc-A")
    env.found = [("https://www.ACME.com/careers", "Other Name"), ("acme-jobs.io", "ACME STAFFING INC"),
                 ("brandnew.com", "Brand New Co Ltd")]
    b = env.run("disc-B")

    assert sorted(c["domain"] for c in env.companies) == ["acme.com", "brandnew.com"]
    assert b.excluded_before_discovery["settled"] == 2     # the URL variant and the name variant
    assert env.pipeline_domains[-1] == ["brandnew.com"]


def test_deleted_company_can_be_added_again(env):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    # Deleting run A removes the company (nothing else scored it); the real DB
    # cascades -- the fake needs it spelled out.
    assert db.delete_run(env.conn, "disc-A") == 1
    assert env.companies == []

    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B")
    assert b.duplicates_existing == 0
    assert [c["domain"] for c in env.companies] == ["acme.com"]
    assert [s["run_id"] for s in env.conn.tables["scores"]] == ["disc-B"]


def test_rerunning_same_run_id_is_idempotent(env):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    again = env.run("disc-A")  # resume/re-run of the same run: its own company, not a duplicate
    assert again.duplicates_existing == 0
    assert len(env.companies) == 1 and len(env.conn.tables["scores"]) == 1


def test_race_loser_treats_company_as_existing_instead_of_overwriting(env, monkeypatch):
    env.found = [("acme.com", "Acme Staffing")]
    real_claim = db.claim_company

    def claim_after_rival(conn, c):
        # a concurrent run inserts between our existence check and our claim
        real_claim(conn, Company(domain=c.domain, name="Rival", region="NY", status="scored"))
        return real_claim(conn, c)

    monkeypatch.setattr(db, "claim_company", claim_after_rival)
    s = env.run("disc-B")

    assert len(env.companies) == 1 and env.companies[0]["name"] == "Rival"
    assert s.duplicates_existing == 1
    assert env.pipeline_domains == []  # nothing left to score
    assert env.import_calls == [] and env.campaigns == []


def test_existing_company_does_not_create_another_campaign(env):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    assert env.import_calls == ["disc-A"] and len(env.campaigns) == 1
    env.mark_qualified("acme.com", "disc-A")

    env.found = [("www.Acme.com", "Acme Staffing")]
    b = env.run("disc-B")

    assert b.excluded_before_discovery["settled"] == 1
    assert len(env.campaigns) == 1                      # still only run A's campaign
    assert "disc-B" not in env.import_calls             # nothing handed to Outreach for B
    assert b.outreach is None


def test_matches_are_listed_for_the_run_but_never_keep_a_company_alive(env, legacy_mode):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    env.mark_qualified("acme.com", "disc-A")
    env.found = [("acme.com", "Acme Staffing"), ("new.com", "New Thing")]
    env.run("disc-B")

    rows = db.get_run_matches(env.conn, "disc-B")
    assert [(r["domain"], r["existing_match"], r["matched_from_run"]) for r in rows] == [("acme.com", True, "disc-A")]

    # Deleting B drops its match rows but leaves A's company in place.
    db.delete_run(env.conn, "disc-B")
    assert env.conn.tables["run_company_matches"] == []
    assert "acme.com" in [c["domain"] for c in env.companies]
    # Deleting A removes the company (B's match never counted as a reference).
    db.delete_run(env.conn, "disc-A")
    assert "acme.com" not in [c["domain"] for c in env.companies]


# --- already discovered != already qualified -----------------------------------

def test_discovered_but_unqualified_company_is_requalified_in_later_run(env):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")                       # scored but never qualified (missed the top-N)

    env.found = [("www.Acme.com", "Acme Staffing")]
    b = env.run("disc-B", region="TX")

    assert b.duplicates_existing == 0 and b.reeligible == 1
    assert len(env.companies) == 1                        # same row, not a second company
    assert env.companies[0]["region"] == "GA"             # stored region kept
    assert env.pipeline_domains[-1] == ["acme.com"]       # scored again in run B
    assert sorted(s["run_id"] for s in env.conn.tables["scores"]) == ["disc-A", "disc-B"]
    assert env.import_calls == ["disc-A", "disc-B"] and len(env.campaigns) == 2
    assert env.conn.tables.get("run_company_matches", []) == []


def test_name_match_of_unqualified_company_reuses_stored_domain(env):
    # Stored with no known state, under region GA. Another region's search is a
    # different search: the company stays eligible and re-enters under its own domain.
    env.found = [("acme.com", "Acme Staffing, Inc.")]
    env.run("disc-A")
    env.found = [("acme-jobs.io", "ACME STAFFING INC")]
    b = env.run("disc-B", region="TX")

    assert b.reeligible == 1 and b.unlocated_matches == 1
    assert [c["domain"] for c in env.companies] == ["acme.com"]   # no second company
    assert env.pipeline_domains[-1] == ["acme.com"]


def test_company_with_only_failed_qualification_is_still_eligible_in_another_state(env):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    env.conn.upsert("qualification_attempts", [{"domain": "acme.com", "run_id": "disc-A", "status": "failed",
                                                "attempt_count": 3}], on_conflict="domain,run_id")
    env.companies[0]["hq_state"] = "TX"       # found by a Georgia search, headquartered in Texas
    env.region_states = {"GA": {"GA"}, "TX": {"TX"}}
    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B", region="TX")
    assert b.reeligible == 1 and env.pipeline_domains[-1] == ["acme.com"]


def test_unqualified_company_researched_in_this_state_is_left_out(env):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")                       # scored but never qualified
    env.conn.upsert("qualification_attempts", [{"domain": "acme.com", "run_id": "disc-A", "status": "failed",
                                                "attempt_count": 3}], on_conflict="domain,run_id")
    env.companies[0]["hq_state"] = "Georgia"

    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B")                   # same state: qualification status does not matter
    assert b.excluded_before_discovery["researched_in_state"] == 1
    assert b.reeligible == 0 and b.eligible_found == 0
    assert env.pipeline_domains[-1] == ["acme.com"]       # only run A's pipeline ran
    assert len(env.pipeline_domains) == 1


def test_kill_switch_restores_reeligibility_in_the_same_state(env, legacy_mode):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    env.companies[0]["hq_state"] = "GA"
    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B")
    assert b.reeligible == 1 and env.pipeline_domains[-1] == ["acme.com"]


@pytest.mark.parametrize("status", ["suppressed", "disqualified"])
def test_terminal_status_company_stays_skipped(env, status):
    env.found = [("acme.com", "Acme Staffing")]
    env.run("disc-A")
    env.companies[0]["status"] = status
    env.found = [("acme.com", "Acme Staffing")]
    b = env.run("disc-B", region="TX")      # another state: only "settled" can keep it out
    assert b.excluded_before_discovery["settled"] == 1 and b.reeligible == 0
    assert len(env.pipeline_domains) == 1


# ---------------------------------------------------------------------------
# D3 regression: zero-evidence incomplete checkpoint is stalled
# ---------------------------------------------------------------------------

def test_zero_evidence_done_checkpoint_is_stalled():
    """D3: a checkpoint that is 'done' with reason=None but whose completeness
    shows needs_review with verified=0 must be resumable, not permanently
    invisible."""
    from csg import db

    jobs = [{"job_id": "job-1", "status": "done", "created_at": "2026-01-01"}]
    checkpoints = {
        "job-1": [
            {
                "checkpoint_key": "enrich:stuck.example",
                "status": "done",
                "payload": {
                    "reason": None,
                    "completeness": {
                        "status": "needs_review",
                        "counts": {"verified": 0, "carried_forward": 9},
                    },
                },
            },
            {
                "checkpoint_key": "enrich:ok.example",
                "status": "done",
                "payload": {
                    "reason": None,
                    "completeness": {
                        "status": "complete",
                        "counts": {"verified": 12, "carried_forward": 0},
                    },
                },
            },
        ],
    }

    class Conn:
        def select(self, table, **params):
            if table == "agent_jobs":
                return jobs
            if table == "agent_job_checkpoints":
                return checkpoints[params["job_id"][3:]]
            raise AssertionError(table)

    stalled = db.stalled_companies(Conn(), "run-1")
    assert "stuck.example" in stalled
    assert "ok.example" not in stalled


# ---------------------------------------------------------------------------
# D4 regression: carried_forward alone does not satisfy zero_evidence_review
# ---------------------------------------------------------------------------

def test_carried_forward_alone_triggers_zero_evidence_review():
    """D4: a company with 9 carried-forward fields and 0 verified fields in
    this run must be caught by _zero_evidence_review, not treated as finished."""
    from csg.discover import _zero_evidence_review, _has_verified_research

    outcomes = {
        "industry": {"status": "carried_forward"},
        "headquarters": {"status": "carried_forward"},
        "employee_range": {"status": "carried_forward"},
        "revenue": {"status": "carried_forward"},
        "funding": {"status": "carried_forward"},
        "description": {"status": "carried_forward"},
        "services": {"status": "carried_forward"},
        "employee_count": {"status": "carried_forward"},
        "company_type": {"status": "carried_forward"},
    }
    summary = {"status": "needs_review", "counts": {"verified": 0, "carried_forward": 9}}

    assert not _has_verified_research(outcomes)
    assert _zero_evidence_review(summary, outcomes)


def test_verified_field_prevents_zero_evidence_review():
    """D4: even one accepted_and_mapped field means this run produced evidence."""
    from csg.discover import _zero_evidence_review, _has_verified_research

    outcomes = {
        "industry": {"status": "accepted_and_mapped"},
        "headquarters": {"status": "carried_forward"},
    }
    summary = {"status": "needs_review", "counts": {"verified": 1, "carried_forward": 1}}

    assert _has_verified_research(outcomes)
    assert not _zero_evidence_review(summary, outcomes)


# ---------------------------------------------------------------------------
# Pre-discovery exclusion and top-up
# ---------------------------------------------------------------------------

from csg.discovery import exclusion  # noqa: E402
from csg.discovery.web_search import DiscoveryError  # noqa: E402
from csg.gemini_queue import GeminiQuotaBlocked  # noqa: E402


def _seed(env, domain, name, *, hq_state=None, region="GA", status="scored", country=None):
    """A company already stored, as an earlier run would have left it."""
    row = {"domain": domain, "name": name, "region": region, "hq_state": hq_state, "status": status,
           "first_seen": "2026-01-01T00:00:00", "last_checked": "2026-01-02T00:00:00"}
    if country or hq_state:
        row["headquarters"] = {"value": {"state": hq_state, "country": country}, "source": "test",
                               "method": "reported", "confidence": "high"}
    env.conn.add("companies", row)


def test_discovery_tops_up_until_the_target_of_new_companies_is_reached(env):
    for i in range(3):
        _seed(env, f"old{i}.com", f"Old Company {i}", hq_state="GA")
    env.rounds = [
        [("old0.com", "Old Company 0"), ("old1.com", "Old Company 1"), ("new-a.com", "New Alpha Inc")],
        [("old2.com", "Old Company 2"), ("new-b.com", "New Bravo Inc"), ("new-c.com", "New Charlie Inc")],
    ]
    stats = env.run("disc-T", limit=3)

    assert sorted(env.pipeline_domains[-1]) == ["new-a.com", "new-b.com", "new-c.com"]
    assert sorted(env.enriched) == ["new-a.com", "new-b.com", "new-c.com"]   # the old ones cost nothing
    assert stats.eligible_found == 3 and stats.discovery_target == 3
    assert stats.discovery_stop_reason == "target_reached" and stats.discovery_rounds == 2
    assert stats.excluded_before_discovery == {
        "researched_in_state": 3, "same_search_unlocated": 0, "researched_in_region": 0,
        "same_company_in_batch": 0, "settled": 0}
    assert stats.discovery_shortfall == 0
    assert [c["round_index"] for c in env.provider_calls] == [0, 1]
    assert env.provider_calls[0]["limit"] == 3
    # Researched companies are named in the prompt, and so is this run's own find.
    assert ("Old Company 0", "old0.com") in env.provider_calls[0]["exclude"]
    assert ("New Alpha Inc", "new-a.com") in env.provider_calls[1]["exclude"]
    assert len(env.companies) == 6 and not env.conn.tables.get("run_company_matches")


def test_target_caps_the_run_and_an_empty_store_changes_nothing(env):
    env.found = [(f"fresh{i}.io", f"Fresh Name {i}x") for i in range(5)]
    stats = env.run("disc-N", limit=3)
    assert stats.eligible_found == 3 and len(env.pipeline_domains[-1]) == 3
    assert stats.discovery_stop_reason == "target_reached" and stats.discovery_rounds == 1
    assert env.provider_calls[0]["exclude"] == [] and len(env.provider_calls) == 1


def test_exhausted_region_stops_with_a_shortfall_instead_of_failing(env):
    _seed(env, "old.com", "Old Name Corp", hq_state="GA")
    env.rounds = [[("old.com", "Old Name Corp"), ("new-a.com", "New Alpha Inc")]]
    stats = env.run("disc-X", limit=5)

    assert stats.eligible_found == 1 and stats.discovery_exhausted is True
    assert stats.discovery_stop_reason == "exhausted"
    assert stats.discovery_rounds == 1 + discover.DISCOVERY_STALL_ROUNDS
    assert stats.discovery_shortfall == 4
    assert env.pipeline_domains[-1] == ["new-a.com"]


def test_round_budget_is_enforced(env, monkeypatch):
    monkeypatch.setattr(discover, "DISCOVERY_MAX_ROUNDS", 2)
    env.rounds = [[(f"co{i}.io", f"Company Number {i}x")] for i in range(6)]
    stats = env.run("disc-R", limit=10)
    assert stats.discovery_rounds == 2 and stats.discovery_stop_reason == "round_limit"
    assert stats.discovery_exhausted is False and stats.eligible_found == 2


def test_the_same_company_found_twice_in_a_run_counts_once(env):
    env.rounds = [[("dup.io", "Dup Name Inc")], [("https://www.DUP.io/about", "Dup Name Inc"),
                                                  ("other.io", "Other Name Inc")]]
    stats = env.run("disc-D", limit=2)
    assert sorted(env.pipeline_domains[-1]) == ["dup.io", "other.io"] and stats.eligible_found == 2


def test_empty_answer_ends_discovery_at_once_as_before(env):
    env.found = []
    stats = env.run("disc-E")
    assert stats.discovered == 0 and stats.discovery_stop_reason == "no_results"
    assert len(env.provider_calls) == 1


def test_provider_failure_after_a_good_round_keeps_what_was_found(env):
    env.rounds = [[("new-a.com", "New Alpha Inc")]]
    env.fail_at = {1: DiscoveryError("all queries failed")}
    stats = env.run("disc-F", limit=3)
    assert stats.discovery_stop_reason == "provider_error" and "all queries failed" in stats.discovery_error
    assert stats.eligible_found == 1 and env.pipeline_domains[-1] == ["new-a.com"]


def test_provider_failure_in_the_first_round_is_still_an_error(env):
    env.fail_at = {0: DiscoveryError("no key")}
    with pytest.raises(DiscoveryError):
        env.run("disc-G")


def test_quota_pause_resumes_after_the_last_paid_round(env):
    saved: dict[str, dict] = {}

    def save(key, status, payload):
        saved[key] = {"status": status, "payload": payload}
        return True

    env.rounds = [[("new-a.com", "New Alpha Inc")], [("new-b.com", "New Bravo Inc")]]
    env.fail_at = {1: GeminiQuotaBlocked("monthly_quota", retry_after=60)}
    with pytest.raises(GeminiQuotaBlocked):
        env.run("disc-Q", limit=2, checkpoint_load=saved.get, checkpoint_save=save)
    assert saved["discovery"]["status"] == "started" and saved["discovery"]["payload"]["rounds"] == 1

    env.fail_at, env.provider_calls = {}, []
    stats = env.run("disc-Q", limit=2, checkpoint_load=saved.get, checkpoint_save=save)
    assert [c["round_index"] for c in env.provider_calls] == [1]       # round 0 is not paid for again
    assert stats.eligible_found == 2 and stats.discovery_rounds == 2
    assert saved["discovery"]["status"] == "done"
    assert sorted(env.pipeline_domains[-1]) == ["new-a.com", "new-b.com"]


def test_finished_discovery_restores_how_it_was_found(env):
    saved: dict[str, dict] = {}

    def save(key, status, payload):
        saved[key] = {"status": status, "payload": payload}
        return True

    _seed(env, "old.com", "Old Name Corp", hq_state="GA")
    env.rounds = [[("old.com", "Old Name Corp"), ("new-a.com", "New Alpha Inc")]]
    env.run("disc-S", limit=1, checkpoint_load=saved.get, checkpoint_save=save)
    env.provider_calls.clear()
    again = env.run("disc-S", limit=1, checkpoint_load=saved.get, checkpoint_save=save)
    assert env.provider_calls == []                                     # the manifest is reused
    assert again.excluded_before_discovery["researched_in_state"] == 1 and again.discovery_stop_reason == "target_reached"


# -- who is excluded ----------------------------------------------------------

def test_known_state_decides_not_the_discovery_region(env):
    # Found by ANOTHER region's search, and research placed its headquarters in Texas: a Georgia run
    # leaves it out before research, and a Texas run may take it.
    _seed(env, "tx.com", "Lone Star Works", hq_state="TX", region="East Coast")
    env.region_states = {"East Coast": {"NY", "FL"}}
    env.found = [("tx.com", "Lone Star Works")]
    stats = env.run("disc-GA")
    assert stats.reeligible == 0 and stats.excluded_before_discovery["out_of_region"] == 1
    assert stats.excluded_before_discovery["researched_in_state"] == 0
    assert stats.excluded_before_discovery["researched_in_region"] == 0
    assert env.run("disc-TX", region="TX").reeligible == 1
    assert [c["domain"] for c in env.companies] == ["tx.com"]           # same row, no second company


def test_a_company_this_regions_search_already_researched_is_never_researched_again_wherever_it_is(env):
    # Found by a Georgia search; research placed its headquarters in Texas. Region is the search
    # that researched it, and a region is never researched twice for one company.
    _seed(env, "tx.com", "Lone Star Works", hq_state="TX", region="GA")
    env.found = [("tx.com", "Lone Star Works")]
    stats = env.run("disc-GA")
    assert stats.excluded_before_discovery["researched_in_region"] == 1 and stats.eligible_found == 0
    assert stats.reeligible == 0 and env.enriched == []


def test_state_names_and_codes_are_the_same_state(env):
    _seed(env, "a.com", "Alpha Works", hq_state="Georgia")
    _seed(env, "b.com", "Bravo Works", hq_state="Atlanta, GA")
    env.found = [("a.com", "Alpha Works"), ("b.com", "Bravo Works")]
    stats = env.run("disc-1")
    assert stats.excluded_before_discovery["researched_in_state"] == 2 and stats.eligible_found == 0


def test_company_headquartered_outside_the_us_is_never_in_a_us_state(env):
    # Researched under another region: its headquarters is not in any state this run covers.
    _seed(env, "ca.com", "Maple Works", hq_state="Ontario", country="Canada", region="East Coast")
    env.found = [("ca.com", "Maple Works")]
    stats = env.run("disc-2")
    assert stats.reeligible == 0 and stats.excluded_before_discovery["researched_in_state"] == 0
    assert stats.excluded_before_discovery["out_of_region"] == 1
    assert env.run("disc-any", region="Ontario").reeligible == 1        # a run that covers no US state leaves nobody out


def test_unlocated_company_is_left_out_only_of_the_search_that_surfaced_it(env):
    _seed(env, "unk.com", "Unknown Place Works", hq_state=None, region="GA")
    env.found = [("unk.com", "Unknown Place Works")]

    same = env.run("disc-same", region="GA")
    assert same.excluded_before_discovery["same_search_unlocated"] == 1
    assert same.excluded_before_discovery["researched_in_state"] == 0 and same.unlocated_matches == 0

    other = env.run("disc-other", region="TX")
    assert other.reeligible == 1 and other.unlocated_matches == 1
    assert other.excluded_before_discovery["same_search_unlocated"] == 0


def test_company_with_no_state_and_no_region_is_never_excluded_by_location(env):
    _seed(env, "legacy.com", "Legacy Works", hq_state=None, region=None)
    env.found = [("legacy.com", "Legacy Works")]
    stats = env.run("disc-L", region="GA")
    assert stats.reeligible == 1 and stats.unlocated_matches == 1 and stats.excluded_before_discovery["settled"] == 0
    assert len(env.companies) == 1                     # the domain still keys one row


def test_a_same_named_company_in_another_state_is_a_different_company(env):
    _seed(env, "summit-tx.com", "Summit Systems", hq_state="TX", region="TX")
    env.found = [("summitsystems.io", "Summit Systems, Inc.")]
    stats = env.run("disc-GA")
    assert sorted(c["domain"] for c in env.companies) == ["summit-tx.com", "summitsystems.io"]
    assert stats.eligible_found == 1 and stats.reeligible == 0


def test_a_same_named_company_in_this_state_is_the_same_company(env):
    _seed(env, "summit.com", "Summit Systems", hq_state="GA")
    env.found = [("summitsystems.io", "Summit Systems, Inc.")]
    stats = env.run("disc-GA")
    assert [c["domain"] for c in env.companies] == ["summit.com"]
    assert stats.excluded_before_discovery["researched_in_state"] == 1


def test_an_ambiguous_name_proves_nothing(env):
    _seed(env, "one.com", "Summit Systems", hq_state="GA")
    _seed(env, "two.com", "Summit Systems LLC", hq_state="GA")
    env.found = [("summitsystems.io", "Summit Systems")]
    stats = env.run("disc-GA")
    assert stats.eligible_found == 1 and stats.excluded_before_discovery["researched_in_state"] == 0


def test_overlapping_regions_exclude_by_state_not_by_region_name(env):
    env.region_states = {"Southeast": {"GA", "FL", "NC"}, "East Coast": {"NY", "FL", "NC"},
                         "Midwest": {"IL", "OH"}, "GA": {"GA"}}
    _seed(env, "fl.com", "Sunshine Works", hq_state="FL", region="East Coast")   # found by another region
    env.found = [("fl.com", "Sunshine Works")]
    assert env.run("disc-se", region="Southeast").excluded_before_discovery["researched_in_state"] == 1
    assert env.run("disc-ec", region="East Coast").excluded_before_discovery["researched_in_state"] == 1
    assert env.run("disc-mw", region="Midwest").excluded_before_discovery["out_of_region"] == 1
    assert env.run("disc-ga", region="GA").excluded_before_discovery["out_of_region"] == 1


def test_a_company_saved_by_another_job_meanwhile_is_still_caught_in_step_1b(env, monkeypatch):
    _seed(env, "old.com", "Old Name Corp", hq_state="GA")
    env.rounds = [[("old.com", "Old Name Corp"), ("new-a.com", "New Alpha Inc")]]
    real = exclusion.ResearchedIndex.load
    calls = {"n": 0}

    def stale_first(conn, scope, own=(), *, legacy=False):
        calls["n"] += 1
        if calls["n"] == 1:      # the top-up loop reads the store before the other job saved it
            return exclusion.ResearchedIndex([], scope, own, legacy=legacy)
        return real(conn, scope, own, legacy=legacy)

    monkeypatch.setattr(exclusion.ResearchedIndex, "load", staticmethod(stale_first))
    stats = env.run("disc-race", limit=2)

    assert stats.duplicates_existing == 1 and stats.existing_matches == [{"domain": "old.com", "matched_by": "domain"}]
    assert stats.eligible_found == 1 and env.pipeline_domains[-1] == ["new-a.com"]
    assert [o["reason"] for o in stats.company_outcomes if o["outcome"] == "duplicate"] == ["researched_in_state"]
    assert [s["domain"] for s in env.conn.tables["scores"]] == ["new-a.com"]


def test_a_run_never_excludes_its_own_companies(env):
    env.found = [("acme-co.io", "Acme Corp Works")]
    env.run("disc-own")
    env.companies[0]["hq_state"] = "GA"
    again = env.run("disc-own")                          # a re-run of the same run id
    assert again.excluded_before_discovery["researched_in_state"] == 0
    assert len(env.companies) == 1 and len(env.conn.tables["scores"]) == 1


def test_kill_switch_is_one_pass_with_no_exclusion_hint(env, legacy_mode):
    _seed(env, "old.com", "Old Name Corp", hq_state="GA")
    env.found = [("new-a.com", "New Alpha Inc")]
    stats = env.run("disc-K", limit=5)
    assert len(env.provider_calls) == 1 and env.provider_calls[0]["exclude"] == []
    assert stats.discovery_stop_reason == "single_pass" and stats.discovery_rounds == 1


def test_deleting_the_researching_run_makes_the_company_eligible_again(env):
    env.found = [("acme-co.io", "Acme Corp Works")]
    env.run("disc-A")
    env.companies[0]["hq_state"] = "GA"
    assert env.run("disc-B").excluded_before_discovery["researched_in_state"] == 1
    db.delete_run(env.conn, "disc-A")                    # B owned nothing, so A's company goes
    again = env.run("disc-C")
    assert again.excluded_before_discovery["researched_in_state"] == 0 and again.eligible_found == 1
