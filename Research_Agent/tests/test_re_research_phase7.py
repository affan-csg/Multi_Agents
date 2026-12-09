"""Phase 7: bulk re-research planning, execution and idempotency."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from csg.models import Company
from csg import re_research


def _company(domain: str, **outcomes) -> Company:
    company = Company(domain=domain, name=domain.split(".")[0].title())
    company.research_outcomes = dict(outcomes)
    return company


def test_never_researched_company_is_eligible():
    company = _company("acme.com")
    reasons = re_research.eligibility(company)
    assert re_research.REASON_NO_RESEARCH in reasons


def test_outdated_request_version_is_a_reason():
    company = _company(
        "acme.com",
        _summary={"status": "complete", "request_version": "old-version"},
    )
    reasons = re_research.eligibility(company)
    assert re_research.REASON_OUTDATED in reasons


def test_incomplete_research_is_a_reason():
    company = _company(
        "acme.com",
        _summary={"status": "needs_review", "request_version": re_research.research.ENRICH_REQUEST_VERSION},
    )
    reasons = re_research.eligibility(company)
    assert re_research.REASON_INCOMPLETE in reasons


def test_retryable_operational_failure_is_a_reason():
    company = _company(
        "acme.com",
        _summary={
            "status": "failed",
            "failure_reason": "quota_exhausted",
            "request_version": re_research.research.ENRICH_REQUEST_VERSION,
        },
    )
    reasons = re_research.eligibility(company)
    assert re_research.REASON_FAILED in reasons


def test_complete_current_company_is_not_eligible():
    company = _company(
        "acme.com",
        _summary={"status": "complete", "request_version": re_research.research.ENRICH_REQUEST_VERSION},
    )
    reasons = re_research.eligibility(company)
    assert reasons == ()


def test_call_estimate_reflects_gap_budget():
    company = _company("acme.com")
    assert re_research.estimate_calls(company) == re_research.STAGE_CALLS + re_research.GAP_CALLS


def test_plan_trims_to_call_budget():
    companies = [_company(f"c{i}.com") for i in range(5)]
    per_company = re_research.STAGE_CALLS + re_research.GAP_CALLS
    built = re_research.plan(companies, max_calls=2 * per_company)
    # Two companies fit the budget; the rest are skipped.
    assert built.estimated_calls <= 2 * per_company
    assert len(built.candidates) == 2
    assert built.truncated is True


def test_plan_respects_limit():
    companies = [_company(f"c{i}.com") for i in range(5)]
    built = re_research.plan(companies, limit=2, max_calls=100)
    assert len(built.candidates) == 2
    assert len(built.skipped) >= 3


def test_plan_skips_recently_researched_unless_forced():
    recent = datetime.now(timezone.utc).isoformat()
    company = _company("acme.com", _metrics={"finished_at": recent})
    built = re_research.plan([company], min_age_hours=6.0, force=False)
    assert built.candidates == []
    assert built.skipped and built.skipped[0]["domain"] == "acme.com"

    forced = re_research.plan([company], min_age_hours=6.0, force=True)
    assert len(forced.candidates) == 1


def test_gap_already_asked_is_not_counted():
    company = _company(
        "acme.com",
        legal_name={"status": "searched_but_not_found"},
        _gap_attempts={
            "legal_name": {
                "attempts": 1,
                "last_status": "searched_but_not_found",
                "last_result_at": datetime.now(timezone.utc).isoformat(),
            }
        },
        _summary={"status": "needs_review", "request_version": re_research.research.ENRICH_REQUEST_VERSION},
    )
    # _gap_fill_fields may or may not include legal_name depending on registry;
    # the idempotency guard must remove it when it does.
    gaps = re_research._gap_fields(company)
    assert "legal_name" not in gaps


def test_dry_run_does_not_execute():
    company = _company("acme.com")
    built = re_research.plan([company], max_calls=100)
    report = re_research.execute(built, execute=False)
    assert report["executed"] is False
    assert report["stopped"] == "dry_run"


def test_execute_requires_confirmation():
    company = _company("acme.com")
    built = re_research.plan([company], max_calls=100)

    def loader(_domain):
        return company

    def enricher(_company):
        return None

    report = re_research.execute(
        built, execute=True, confirm=lambda _msg: False,
        load=loader, enrich=enricher,
    )
    assert report["executed"] is False
    assert report["stopped"] == "not_confirmed"


def test_execute_runs_and_saves_each_company():
    company = _company("acme.com")
    built = re_research.plan([company], max_calls=100)
    saved: list[str] = []

    def loader(_domain):
        return company

    def enricher(c):
        c.research_outcomes["_summary"] = {
            "status": "complete",
            "request_version": re_research.research.ENRICH_REQUEST_VERSION,
        }
        return None

    def saver(c):
        saved.append(c.domain)

    report = re_research.execute(
        built, execute=True, confirm=lambda _msg: True,
        load=loader, enrich=enricher, save=saver,
    )
    assert report["executed"] is True
    assert report["totals"]["enriched"] == 1
    assert report["totals"]["failed"] == 0
    assert saved == ["acme.com"]


def test_execute_one_failure_does_not_abort_batch():
    companies = [_company("a.com"), _company("b.com")]
    built = re_research.plan(companies, max_calls=100)
    saved: list[str] = []

    state = {"n": 0}

    def loader(domain):
        return _company(domain)

    def enricher(c):
        state["n"] += 1
        if c.domain == "a.com":
            raise RuntimeError("boom")
        return None

    def saver(c):
        saved.append(c.domain)

    report = re_research.execute(
        built, execute=True, confirm=lambda _msg: True,
        load=loader, enrich=enricher, save=saver,
    )
    assert report["executed"] is True
    assert report["totals"]["companies"] == 2
    assert report["totals"]["failed"] == 1
    assert report["totals"]["enriched"] == 1
    assert saved == ["b.com"]


def test_confirmation_text_lists_companies():
    company = _company("acme.com")
    built = re_research.plan([company], max_calls=100)
    text = re_research.confirmation_text(built)
    assert "acme.com" in text
    assert "call" in text


def test_all_companies_pages_past_the_postgrest_row_cap():
    from csg import db

    rows = [{"domain": f"company{i}.com"} for i in range(2500)]

    class PagingConn:
        def __init__(self):
            self.calls = []

        def select(self, table, **params):
            self.calls.append(params)
            offset = params.get("offset", 0)
            limit = params.get("limit", 1000)
            return rows[offset:offset + limit]

    conn = PagingConn()
    companies = db.all_companies(conn)

    assert len(companies) == 2500
    assert [call["offset"] for call in conn.calls] == [0, 1000, 2000]


def test_cli_json_output_is_a_single_json_document(monkeypatch):
    import json

    from typer.testing import CliRunner

    from csg import cli

    class FakeConn:
        def close(self):
            return None

    monkeypatch.setattr(cli.db, "connect", lambda: FakeConn())
    monkeypatch.setattr(cli.db, "all_companies", lambda _conn: [_company("acme.com")])

    result = CliRunner().invoke(cli.app, ["re-research", "--json", "--limit", "1"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["eligible"] == 1
    assert set(payload) >= {
        "request_version", "max_calls", "estimated_calls", "eligible",
        "truncated", "candidates", "skipped",
    }
    # Human guidance must never be appended to machine-readable output.
    assert "dry run" not in result.output
