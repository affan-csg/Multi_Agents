"""Jobs first (RESEARCH_JOBS_FIRST): openings are looked for before searches are bought. No network or model."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from csg import ats, db, discover, jobs_discovery, research_gate
from csg.config import load_config
from csg.discovery import pipeline_v2
from csg.models import Company, JobPosting
from test_pipeline_v2 import HQ, environment, run  # noqa: F401  (environment is an autouse fixture)

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def switches(monkeypatch):
    monkeypatch.delenv(research_gate.SWITCH, raising=False)
    monkeypatch.delenv(research_gate.NO_SOURCE, raising=False)


def posting(title: str) -> JobPosting:
    return JobPosting(domain="northwind.com", source="careers_page", external_id=title, title=title,
                      url="https://northwind.com/careers/1", location="Atlanta, GA", posted_at=NOW,
                      first_seen=NOW, last_seen=NOW)


STATES_NONE = {"careers_page": {"status": "empty", "states_none": True}}


def looked(signal="unknown", postings=(), *, outcome="incomplete_sources_inaccessible", notes=None, **ledger):
    return SimpleNamespace(postings=list(postings), hiring_signal=signal, outcome=outcome, notes=notes,
                           ledger={"inaccessible": 0, "stages": {}, "causes": [], **ledger})


def decide(monkeypatch, result, *, company=None, readable=True, settled=pipeline_v2.settled):
    monkeypatch.setattr(db, "is_validated_current_posting", lambda _p: True)
    company = company or Company(domain="northwind.com", name="Northwind")
    return research_gate.decide(load_config(), company, result, site_readable=readable, settled=settled, now=NOW)


# --- the decision -------------------------------------------------------------------------------

@pytest.mark.parametrize("result,why", [
    (looked(inaccessible=1), "source_unreadable"),
    (looked("confirmed", [posting("Account Executive")], inaccessible=2), "source_unreadable"),
    (looked(outcome="failed_technical_error"), "technical_error"),
    (looked(stages={"careers_page": {"status": "unreachable"}}), "careers_page_unreachable"),
    (looked(causes=["board_unproven"]), "board_unproven"),
    (looked("confirmed", [posting("Account Executive")], causes=["roles_unconfirmed"]), "roles_unconfirmed"),
    (looked("confirmed", [posting("Account Executive")], notes="incomplete: the board lists 40"), "listing_incomplete"),
])
def test_a_source_not_read_completely_is_never_no_openings(monkeypatch, result, why):
    monkeypatch.setenv(research_gate.NO_SOURCE, "limit")
    record = decide(monkeypatch, result)
    assert record["limited"] is False and record["full_because"] == why


def test_no_source_found_is_researched_in_full_unless_a_person_chose_otherwise(monkeypatch):
    record = decide(monkeypatch, looked(causes=["no_careers_page", "ats_not_detected"]))
    assert record == {"limited": False, "signal": "unknown", "openings": 0, "full_because": "no_job_source_found"}


def test_an_unreadable_site_is_researched_in_full(monkeypatch):
    record = decide(monkeypatch, looked("none", outcome="no_open_jobs_found"), readable=False)
    assert record["limited"] is False and record["full_because"] == "site_unreadable"


@pytest.mark.parametrize("stages", [
    {},
    {"ats": {"status": "empty"}, "careers_page": {"status": "empty", "states_none": False}},
])
def test_an_empty_board_alone_is_not_no_openings(monkeypatch, stages):
    record = decide(monkeypatch, looked("none", outcome="no_open_jobs_found", stages=stages))
    assert record["limited"] is False and record["full_because"] == "no_openings_not_stated"


def test_openings_that_could_reach_tier_c_are_researched_in_full(monkeypatch):
    jobs = [posting(t) for t in ("Senior Software Engineer", "DevOps Engineer", "Data Engineer",
                                 "Cloud Architect", "Backend Developer", "QA Engineer")]
    record = decide(monkeypatch, looked("confirmed", jobs, outcome="verified_careers_page"))
    assert record["limited"] is False and record["full_because"] == "could_reach_tier_c"


def test_the_ceiling_keeps_what_is_already_verified(monkeypatch):
    """A verified industry outside the targets and a verified headcount outside the band cannot improve."""
    verified = {"industry", "employee_range", "description", "revenue", "funding"}
    company = Company(domain="northwind.com", name="Northwind", industry="Funeral services",
                      description="Northwind sells tea.")
    record = decide(monkeypatch, looked("confirmed", [posting("Account Executive")], outcome="verified_ats"),
                    company=company, settled=lambda _c, name: name in verified)
    assert (record["limited"], record["reason"]) == (True, research_gate.BELOW_TIER_C)
    assert record["label"].startswith("Limited research")


def test_nothing_the_ceiling_assumes_is_left_on_the_company(monkeypatch):
    company = Company(domain="northwind.com", name="Northwind")
    decide(monkeypatch, looked("none", outcome="no_open_jobs_found", stages=STATES_NONE), company=company)
    assert company.revenue is None and company.funding is None and company.employee_count is None


# --- in the research path -----------------------------------------------------------------------

def gate(monkeypatch, record):
    async def check(_company, *, site_readable, settled):
        return dict(record)

    monkeypatch.setattr(research_gate, "check", check)


LIMITED = {"limited": True, "reason": research_gate.NO_OPENINGS,
           "label": research_gate.LABELS[research_gate.NO_OPENINGS]}


def test_off_by_default_nothing_changes(monkeypatch):
    gate(monkeypatch, LIMITED)
    company, calls = run(monkeypatch, extraction=HQ)
    assert [c["search"] for c in calls] == [False, True]
    assert research_gate.KEY not in company.research_outcomes


def test_a_limited_company_reads_its_own_pages_and_buys_no_search(monkeypatch):
    monkeypatch.setenv(research_gate.SWITCH, "true")
    gate(monkeypatch, LIMITED)
    company, calls = run(monkeypatch, extraction=HQ)
    assert [c["search"] for c in calls] == [False]
    assert company.research_outcomes[research_gate.KEY]["limited"] is True
    assert company.headquarters.value["city"] == "Austin"
    state = company.research_outcomes["_v2"]
    assert state["skipped"] == [{"stage": "search", "why": "jobs_first_no_open_jobs"}]
    assert company.research_outcomes["revenue"]["status"] == "not_returned"
    # Not searched is not "searched and not found": it can still be researched.
    assert company.research_outcomes.get("revenue", {}).get("status") != "searched_but_not_found"


def test_a_full_request_searches_and_is_then_closed(monkeypatch):
    monkeypatch.setenv(research_gate.SWITCH, "true")
    gate(monkeypatch, LIMITED)
    company = Company(domain="northwind.com", name="Northwind")
    company.research_outcomes[research_gate.KEY] = {**LIMITED, "full_requested": True}
    assert discover._needs_enrichment(company)
    company, calls = run(monkeypatch, extraction=HQ, company=company)
    assert [c["search"] for c in calls] == [False, True]
    assert company.research_outcomes[research_gate.KEY] == {"limited": False, "full_because": "requested"}


def test_an_earlier_limited_checkpoint_is_recognised():
    saved = {"status": "done", "payload": {"company": {"research_outcomes": {research_gate.KEY: LIMITED}}}}
    assert discover._checkpoint_is_limited(saved)
    assert not discover._checkpoint_is_limited({"status": "done", "payload": {}})


def test_a_job_check_that_fails_researches_in_full(monkeypatch):
    async def broken(*_args, **_kwargs):
        raise OSError("network down")

    monkeypatch.setattr(ats, "detect_for_company", broken)
    record = asyncio.run(research_gate.check(Company(domain="northwind.com"), site_readable=True,
                                             settled=pipeline_v2.settled))
    assert record == {"limited": False, "full_because": "job_check_failed"}


def test_the_job_check_works_on_a_copy(monkeypatch):
    company = Company(domain="northwind.com", name="Northwind")

    async def detect(_fetcher, _company, lead_urls=()):
        return None

    async def jobs(_fetcher, checked, _found, **kwargs):
        checked.research_outcomes["_job_discovery"] = {"scratch": True}
        assert "searcher" not in kwargs      # no model call
        return looked("none", outcome="no_open_jobs_found", stages=STATES_NONE, causes=[])

    monkeypatch.setattr(ats, "detect_for_company", detect)
    monkeypatch.setattr(jobs_discovery, "discover_jobs", jobs)
    record = asyncio.run(research_gate.check(company, site_readable=True, settled=pipeline_v2.settled))
    assert record["limited"] is True and record["reason"] == research_gate.NO_OPENINGS
    assert company.research_outcomes == {}
