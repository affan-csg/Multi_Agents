"""Phase 5: cross-source reconciliation.

Candidates are built from stored evidence and field outcomes only, so every test
is deterministic: no provider, no clock, no network.
"""

from __future__ import annotations

import pytest

from csg import evidence_strength, reconciliation, research_fields
from csg.discovery import research
from csg.models import Company, ProvenanceValue

OFFICIAL = "https://acme.com/about"
PRESS = "https://prnewswire.com/acme"
BLOG = "https://someblog.example/acme"


def _evidence(
    field: str, claim_value, url: str, *, tier: int, retrieved_at: str,
    excerpt: str | None = None,
) -> dict:
    return {
        "evidence_key": f"{field}-{url}-{retrieved_at}",
        "field": field,
        "criterion": research._field_criterion(field),
        "claim": {field: claim_value},
        "source_url": url,
        "excerpt": excerpt if excerpt is not None else f"Acme states {claim_value}",
        "source_tier": tier,
        "confidence": "high",
        "retrieved_at": retrieved_at,
    }


def _depth_outcome(value, url: str, *, tier: int, checked_at: str, **extra) -> dict:
    outcome = {
        "status": research_fields.ACCEPTED,
        "criterion": "company_legal_name",
        "value": value,
        "source_url": url,
        "source_tier": tier,
        "checked_at": checked_at,
    }
    outcome.update(extra)
    return outcome


# --- agreement and conflict detection --------------------------------------

def test_agreeing_sources_reconcile_without_a_conflict():
    company = Company(domain="acme.com", name="Acme", research_evidence=[
        _evidence("legal_name", "Acme Security Technologies, Inc.", OFFICIAL,
                  tier=1, retrieved_at="2026-11-01T00:00:00+00:00"),
        _evidence("legal_name", "Acme Security Technologies, Inc.", PRESS,
                  tier=2, retrieved_at="2026-10-01T00:00:00+00:00"),
    ], research_outcomes={
        "legal_name": _depth_outcome(
            "Acme Security Technologies, Inc.", OFFICIAL, tier=1,
            checked_at="2026-11-01T00:00:00+00:00",
        ),
    })

    report = reconciliation.reconcile_company(company)

    record = report["fields"]["legal_name"]
    assert record["decision"] == "agreed"
    assert not record.get("conflicts")
    assert report["conflict_fields"] == []
    assert "conflicts" not in company.research_outcomes["legal_name"]


def test_disagreeing_sources_keep_every_credible_candidate():
    company = Company(domain="acme.com", name="Acme", research_evidence=[
        _evidence("legal_name", "Acme Security Technologies, Inc.", OFFICIAL,
                  tier=1, retrieved_at="2026-11-01T00:00:00+00:00"),
        _evidence("legal_name", "Acme Security Ltd.", OFFICIAL,
                  tier=1, retrieved_at="2026-09-01T00:00:00+00:00"),
    ], research_outcomes={
        "legal_name": _depth_outcome(
            "Acme Security Technologies, Inc.", OFFICIAL, tier=1,
            checked_at="2026-11-01T00:00:00+00:00",
        ),
    })

    report = reconciliation.reconcile_company(company)

    record = report["fields"]["legal_name"]
    assert record["decision"] == "agreed"
    conflicts = record["conflicts"]
    assert [item["value"] for item in conflicts] == ["Acme Security Ltd."]
    assert conflicts[0]["source_tier"] == 1
    # The conflict stays on the field for a reviewer, and the value stands.
    outcome = company.research_outcomes["legal_name"]
    assert outcome["value"] == "Acme Security Technologies, Inc."
    assert outcome["conflict"] is True
    assert outcome["conflicts"][0]["value"] == "Acme Security Ltd."
    assert report["conflict_fields"] == ["legal_name"]


# --- supersession -----------------------------------------------------------

def test_stronger_evidence_supersedes_a_weaker_value():
    company = Company(domain="acme.com", name="Acme", research_evidence=[
        _evidence("legal_name", "Acme Security Technologies, Inc.", OFFICIAL,
                  tier=1, retrieved_at="2026-11-01T00:00:00+00:00"),
    ], research_outcomes={
        "legal_name": _depth_outcome(
            "Acme Security Group", BLOG, tier=4,
            checked_at="2026-08-01T00:00:00+00:00",
        ),
    })

    report = reconciliation.reconcile_company(company)

    outcome = company.research_outcomes["legal_name"]
    assert report["fields"]["legal_name"]["decision"] == "upgraded"
    assert outcome["value"] == "Acme Security Technologies, Inc."
    assert outcome["source_tier"] == 1
    assert outcome["status"] == research_fields.ACCEPTED
    # The superseded value is preserved, never deleted.
    assert outcome["superseded"][0]["value"] == "Acme Security Group"
    assert report["upgraded_fields"] == ["legal_name"]


def test_weaker_evidence_never_overwrites_a_stronger_value():
    company = Company(domain="acme.com", name="Acme", research_evidence=[
        _evidence("legal_name", "Acme Security Technologies, Inc.", OFFICIAL,
                  tier=1, retrieved_at="2026-11-01T00:00:00+00:00"),
        _evidence("legal_name", "Acme Security Group", BLOG,
                  tier=4, retrieved_at="2026-11-28T00:00:00+00:00"),
    ], research_outcomes={
        "legal_name": _depth_outcome(
            "Acme Security Technologies, Inc.", OFFICIAL, tier=1,
            checked_at="2026-11-01T00:00:00+00:00",
        ),
    })

    report = reconciliation.reconcile_company(company)

    assert report["fields"]["legal_name"]["decision"] == "agreed"
    assert company.research_outcomes["legal_name"]["value"] == (
        "Acme Security Technologies, Inc."
    )
    # Newer but weaker: kept for review, never promoted.
    assert company.research_outcomes["legal_name"]["conflicts"][0]["value"] == (
        "Acme Security Group"
    )


# --- manual values and evidence requirements ------------------------------

def test_a_manually_entered_value_is_protected():
    company = Company(domain="acme.com", name="Acme", research_evidence=[
        _evidence("legal_name", "Acme Security Technologies, Inc.", OFFICIAL,
                  tier=1, retrieved_at="2026-11-01T00:00:00+00:00"),
    ], research_outcomes={
        "legal_name": _depth_outcome(
            "Acme Security (manual)", "", tier=4,
            checked_at="2026-01-01T00:00:00+00:00", verification="manual_entry",
        ),
    })

    report = reconciliation.reconcile_company(company)

    outcome = company.research_outcomes["legal_name"]
    assert report["fields"]["legal_name"]["decision"] == "manual_protected"
    assert outcome["value"] == "Acme Security (manual)"
    assert report["manual_protected_fields"] == ["legal_name"]
    assert report["fields"]["legal_name"]["conflicts"]


def test_an_accepted_field_without_evidence_is_reported_not_trusted():
    company = Company(domain="acme.com", name="Acme", research_evidence=[
        _evidence("legal_name", "Acme Security Technologies, Inc.", "",
                  tier=4, retrieved_at="", excerpt=""),
    ], research_outcomes={
        "legal_name": _depth_outcome(
            "Acme Security Technologies, Inc.", "", tier=4, checked_at="",
        ),
    })

    report = reconciliation.reconcile_company(company)

    assert report["fields"]["legal_name"]["decision"] == "insufficient_evidence"
    assert report["insufficient_evidence_fields"] == ["legal_name"]
    assert company.research_outcomes["legal_name"]["value"] == (
        "Acme Security Technologies, Inc."
    )


# --- legacy records and compatibility -------------------------------------

def test_legacy_outcomes_are_not_rewritten_by_reconciliation():
    legacy = {
        "description": {
            "status": "accepted_and_mapped", "criterion": "company_description",
            "checked_at": "2025-01-01T00:00:00+00:00",
        },
        "_summary": {"status": "complete", "request_version": "2026-11-field-outcomes-v2"},
    }
    company = Company(domain="acme.com", name="Acme", research_outcomes=legacy)
    before = company.model_dump(mode="json")

    report = reconciliation.reconcile_company(company)

    after = company.model_dump(mode="json")
    assert after["research_outcomes"]["description"] == before["research_outcomes"]["description"]
    assert company.description is None
    assert report["counts"]["fields"] == 0
    assert company.research_outcomes["_reconciliation"]["checked_at"]
    # Only the additive run-level block is new.
    assert set(after["research_outcomes"]) - set(before["research_outcomes"]) == {
        "_reconciliation",
    }


def test_reconciliation_details_do_not_leak_into_the_presented_summary():
    company = Company(domain="acme.com", name="Acme")
    report = reconciliation.reconcile_company(company)
    summary = reconciliation.reconciliation_summary(report)

    assert set(summary) == {
        "checked_at", "conflict_fields", "upgraded_fields",
        "manual_protected_fields", "insufficient_evidence_fields", "counts",
    }
    presented = research.present_stored_enrichment_summary(company.research_outcomes)
    assert "_reconciliation" in presented


# --- one headquarters, written in two ways ----------------------------------

ATLANTA = {"city": "Atlanta", "state": "GA", "country": "United States"}


@pytest.mark.parametrize("other, conflict", [
    ({"city": "Atlanta", "state": "GA", "country": "US"}, False),
    ({"city": "Atlanta", "state": "Georgia", "country": "USA"}, False),
    ({"city": "atlanta", "state": "Georgia"}, False),
    ({"city": "Austin", "state": "TX", "country": "US"}, True),
    ({"city": "Atlanta", "state": "TX", "country": "US"}, True),            # a namesake city in another state
    ({"city": "Atlanta", "state": "GA", "country": "Georgia Republic"}, True),
    ({"state": "GA", "country": "US"}, True),                                 # names no city: not the same statement
])
def test_one_headquarters_in_other_words_is_no_conflict(other, conflict):
    company = Company(domain="acme.com", name="Acme", headquarters=ProvenanceValue(
        value=ATLANTA, source="gemini_grounded_search", url=OFFICIAL), research_evidence=[
        _evidence("headquarters", ATLANTA, OFFICIAL, tier=1, retrieved_at="2026-12-30T00:00:00+00:00"),
        _evidence("headquarters", other, OFFICIAL, tier=1, retrieved_at="2026-12-29T00:00:00+00:00"),
    ], research_outcomes={"headquarters": {"status": "accepted_and_mapped", "criterion": "automatic_headquarters"}})
    record = reconciliation.reconcile_field(company, "headquarters")
    outcome = company.research_outcomes["headquarters"]
    assert bool(record.get("conflicts")) is conflict and bool(outcome.get("conflict")) is conflict
    # A record saved before this rule still carries the mark; it is judged when it is read.
    outcome.update(conflict=True, conflicts=[{"value": other}])
    stored = company.model_dump(mode="json")
    strength = evidence_strength.accepted_field_strength(stored, "headquarters")
    assert (strength == "contradicted") is conflict
