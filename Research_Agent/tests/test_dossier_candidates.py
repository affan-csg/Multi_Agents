"""A value reads Verified in the dossier only when its evidence supports it, Unverified
otherwise, and Not Found with no value. Nothing is invented, and nothing stored is changed."""

from __future__ import annotations

import pytest

from csg import dossier
from csg.models import Company

URL = "https://www.acme.com/contact"


def _entries(company: Company) -> dict[str, dict]:
    result = dossier.build_dossier(company)
    return {entry["field"]: entry for section in result["sections"] for entry in section["entries"]}


def _candidate(value, code="grounding_unavailable", **extra):
    return {"value": value, "source_url": URL, "excerpt": "Acme is in Atlanta, GA.", "reason_code": code,
            "reason": "provider grounding support was unavailable, so the claim could not be verified",
            "verification": {"result": "unavailable", "reason": "http_403", "checked_at": "2026-12-06T00:00:00+00:00"},
            **extra}


def test_a_found_value_that_was_not_stored_is_shown_as_unverified():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"headquarters": {
        "status": "found_but_rejected", "reason_code": "grounding_unavailable",
        "reason": "provider grounding support was unavailable, so the claim could not be verified",
        "candidate": _candidate({"city": "Atlanta", "state": "GA"})}})
    stored = company.model_dump(mode="json")

    entry = _entries(company)["headquarters"]

    assert entry["tone"] == "unverified" and entry["status_label"] == "Unverified"
    assert entry["display"] == "Atlanta, GA" and entry["source_url"] == URL
    assert entry["reason"] is None and "candidate" not in entry
    assert company.model_dump(mode="json") == stored and company.headquarters is None


@pytest.mark.parametrize("outcome", [
    {"status": "accepted_and_mapped", "verification": "page_verified", "value": ["Globex"]},
    {"status": "accepted_and_mapped", "verification": "model_reported", "value": ["Globex"]},
    {"status": "accepted_and_mapped", "value": ["Globex"]},
    {"status": "carried_forward", "value": ["Globex"]},
    {"status": "found_but_rejected", "candidate": {"value": ["Globex"], "reason_code": "conflicting_claims"}},
])
def test_a_value_with_no_supporting_evidence_reads_unverified(outcome):
    company = Company(domain="acme.com", name="Acme", research_outcomes={"partnerships": outcome})
    entry = _entries(company)["partnerships"]
    assert (entry["status_label"], entry["tone"], entry["display"]) == ("Unverified", "unverified", "Globex")


def test_a_value_read_on_the_companys_own_page_reads_verified():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"partnerships": {
        "status": "accepted_and_mapped", "verification": "official_site_fetch", "value": ["Globex"]}})
    entry = _entries(company)["partnerships"]
    assert (entry["status_label"], entry["tone"]) == ("Verified", "verified")


@pytest.mark.parametrize("outcome", [
    {"status": "searched_but_not_found"},
    {"status": "not_searched"},
    {"status": "not_returned", "reason": "Gemini returned no text content"},
    {"status": "found_but_rejected", "reason": "supporting URL missing"},
    {"status": "found_but_rejected", "candidate": {"value": "many", "shape_valid": False}},
])
def test_a_field_with_no_value_reads_not_found(outcome):
    company = Company(domain="acme.com", name="Acme", research_outcomes={"partnerships": outcome})
    entry = _entries(company)["partnerships"]
    assert (entry["status_label"], entry["display"], entry["value"], entry["reason"]) == (
        "Not Found", None, None, None)


def test_executives_are_listed_from_the_shape_production_stores():
    company = Company(domain="acme.com", name="Acme", research_outcomes={
        "leadership": {"status": "accepted_and_mapped"}},
        research_evidence=[{
            "evidence_key": "k1", "field": "leadership", "criterion": "company_leadership",
            "claim": {"name": "Jane Doe", "title": "Chief Executive Officer"},     # one flat person per item
            "source_url": "https://www.acme.com/team", "excerpt": "Jane Doe, Chief Executive Officer",
            "source_tier": 1, "confidence": "high", "retrieved_at": "2026-12-01T00:00:00+00:00"}])
    people = _entries(company)["leadership_people"]["people"]
    assert [(p["name"], p["title"]) for p in people] == [("Jane Doe", "Chief Executive Officer")]


def test_executives_found_without_stored_evidence_are_listed_as_executives():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"leadership": {
        "status": "found_but_rejected", "reason_code": "grounding_unavailable",
        "candidate": _candidate([{"name": "Sam Roe", "title": "CTO"}],
                                people=[{"name": "Sam Roe", "title": "CTO", "source_url": URL}])}})
    entry = _entries(company)["leadership_people"]
    assert entry["status_label"] == "Unverified"
    assert [(p["name"], p["title"], p["source_url"]) for p in entry["people"]] == [("Sam Roe", "CTO", URL)]


def test_coverage_counts_found_and_missing_fields():
    company = Company(domain="acme.com", name="Acme", research_outcomes={
        "partnerships": {"status": "accepted_and_mapped", "verification": "official_site_fetch", "value": ["Globex"]},
        "headquarters": {"status": "found_but_rejected", "candidate": _candidate("Atlanta, GA")},
        "stated_challenges": {"status": "not_returned"},
        "recent_news": {"status": "searched_but_not_found"},
    })
    coverage = {s["id"]: s["coverage"] for s in dossier.build_dossier(company)["sections"]}
    assert coverage["operations"]["verified"] == 1 and coverage["operations"]["unavailable"] == 2
    assert coverage["overview"]["verified"] == 0 and coverage["overview"]["unverified"] == 1


def test_sources_carry_the_title_and_fact_count_the_dashboard_shows():
    company = Company(domain="acme.com", name="Acme", research_evidence=[{
        "evidence_key": "k", "field": "legal_name", "criterion": "company_legal_name", "claim": {"legal_name": "Acme Inc"},
        "source_url": "https://www.acme.com/legal", "excerpt": "Acme Inc", "source_tier": 1, "confidence": "high",
        "retrieved_at": "2026-12-01T00:00:00+00:00"}, {
        "evidence_key": "k2", "field": "founded_year", "criterion": "company_founded_year", "claim": {"founded_year": 2014},
        "source_url": "https://www.acme.com/legal", "excerpt": "since 2014", "source_tier": 1, "confidence": "high",
        "retrieved_at": "2026-12-01T00:00:00+00:00"}])
    source = dossier.build_dossier(company)["sources"][0]
    assert source["title"] == "acme.com" and source["count"] == 2


def test_the_market_fields_have_a_place_in_the_dossier():
    for field in ("products", "customers", "partnerships", "recent_news", "initiatives", "stated_challenges",
                  "operating_locations"):
        assert field in dossier.FIELD_CATALOG


def test_the_first_answer_is_the_one_shown_when_a_second_search_disagreed():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"headquarters": {
        "status": "found_but_rejected", "reason_code": "grounding_unavailable",
        "reground": {"stage": "reground_identity", "result": "still_ungrounded"},
        "candidate": _candidate({"city": "Atlanta", "state": "GA"}, second_attempts=[
            {"value": {"city": "Dallas", "state": "TX"}, "source_url": "https://b.example/hq", "excerpt": "x"}])}})
    entry = _entries(company)["headquarters"]
    assert entry["status_label"] == "Unverified" and entry["display"] == "Atlanta, GA"
