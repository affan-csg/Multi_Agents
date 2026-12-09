"""The dossier keeps verified facts, page-verified facts, found-but-unverified values,
provider failures and genuine absences apart, and never hides a value that was found."""

from __future__ import annotations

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


def test_a_found_value_is_shown_as_a_candidate_not_as_a_fact():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"headquarters": {
        "status": "found_but_rejected", "reason_code": "grounding_unavailable",
        "reason": "provider grounding support was unavailable, so the claim could not be verified",
        "candidate": _candidate({"city": "Atlanta", "state": "GA"})}})

    entry = _entries(company)["headquarters"]

    assert entry["tone"] == "candidate" and entry["status_label"] == dossier.LABEL_CANDIDATE
    assert entry["value"] is None and entry["display"] is None          # not presented as a fact
    assert entry["candidate"]["display"] == "Atlanta, GA"               # but not hidden either
    assert entry["candidate"]["source_url"] == URL and entry["candidate"]["page_check"] == "unavailable"


def test_a_value_refused_on_its_merits_is_labelled_differently_but_still_shown():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"funding": {
        "status": "found_but_rejected", "reason_code": "financial_concept_mismatch",
        "candidate": _candidate("$100M valuation", code="financial_concept_mismatch")}})
    entry = _entries(company)["funding"]
    assert entry["status_label"] == dossier.LABEL_REFUSED and entry["tone"] == "candidate"
    assert entry["candidate"]["display"] == "$100M valuation"


def test_how_a_verified_field_was_established_is_visible():
    company = Company(domain="acme.com", name="Acme", research_outcomes={
        "partnerships": {"status": "accepted_and_mapped", "verification": "page_verified",
                         "value": ["Globex (reseller)"], "source_url": URL},
        "customers": {"status": "accepted_and_mapped", "verification": "official_site_fetch",
                      "value": ["Initech"], "source_url": URL},
        "initiatives": {"status": "accepted_and_mapped", "value": ["AI governance programme"], "source_url": URL},
    })
    entries = _entries(company)
    assert entries["partnerships"]["status_label"] == dossier.LABEL_PAGE_VERIFIED
    assert entries["partnerships"]["tone"] == "page_verified" and entries["partnerships"]["evidence_path"] == "page_verified"
    assert entries["customers"]["status_label"] == dossier.LABEL_OWN_SITE
    assert entries["initiatives"]["status_label"] == "Verified" and entries["initiatives"]["evidence_path"] == "grounded"


def test_a_provider_failure_is_not_reported_as_nothing_found():
    company = Company(domain="acme.com", name="Acme", research_outcomes={
        "stated_challenges": {"status": "not_returned", "reason": "Gemini returned no text content"},
        "recent_news": {"status": "searched_but_not_found"},
        "_summary": {"status": "failed", "failure_reason": "timeout"},
        "products": {"status": "not_searched"},
    })
    entries = _entries(company)
    assert entries["stated_challenges"]["tone"] == "provider_failed"
    assert entries["stated_challenges"]["status_label"] == "Provider failure — no answer received"
    assert entries["recent_news"]["tone"] == "unavailable" and "Not found" in entries["recent_news"]["status_label"]
    assert entries["products"]["tone"] == "provider_failed"                # the stage never finished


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


def test_executives_who_were_named_but_not_verified_are_listed_apart():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"leadership": {
        "status": "found_but_rejected", "reason_code": "grounding_unavailable",
        "candidate": _candidate([{"name": "Sam Roe", "title": "CTO"}])}})
    entries = _entries(company)
    assert "leadership_people" not in entries
    assert entries["leadership_candidates"]["tone"] == "candidate"
    shown = entries["leadership_candidates"]["candidate"]["display"]
    assert "Sam Roe" in shown and "CTO" in shown


def test_coverage_counts_each_kind_of_result_separately():
    company = Company(domain="acme.com", name="Acme", research_outcomes={
        "partnerships": {"status": "accepted_and_mapped", "verification": "page_verified", "value": ["Globex"], "source_url": URL},
        "headquarters": {"status": "found_but_rejected", "candidate": _candidate("Atlanta, GA")},
        "stated_challenges": {"status": "not_returned"},
        "recent_news": {"status": "searched_but_not_found"},
    })
    coverage = {s["id"]: s["coverage"] for s in dossier.build_dossier(company)["sections"]}
    assert coverage["operations"]["page_verified"] == 1 and coverage["operations"]["verified"] >= 1
    assert coverage["overview"]["candidate"] == 1
    assert coverage["operations"]["provider_failed"] == 1 and coverage["operations"]["unavailable"] >= 1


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


def test_a_second_search_is_shown_beside_the_first_candidate_and_nothing_is_verified():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"headquarters": {
        "status": "found_but_rejected", "reason_code": "grounding_unavailable",
        "reground": {"stage": "reground_identity", "result": "still_ungrounded"},
        "candidate": _candidate({"city": "Atlanta", "state": "GA"}, second_attempts=[
            {"value": {"city": "Dallas", "state": "TX"}, "source_url": "https://b.example/hq", "excerpt": "x"}])}})
    entry = _entries(company)["headquarters"]
    assert entry["tone"] == "candidate" and entry["value"] is None
    assert entry["candidate"]["display"] == "Atlanta, GA"                       # the first answer stays first
    assert entry["candidate"]["reground"]["result"] == "still_ungrounded"
    assert entry["candidate"]["reground"]["answers"][0]["display"] == "Dallas, TX"


def test_a_field_accepted_by_the_second_search_says_so():
    company = Company(domain="acme.com", name="Acme", research_outcomes={"partnerships": {
        "status": "accepted_and_mapped", "value": ["Globex (reseller)"], "source_url": URL,
        "regrounded": {"stage": "reground_market", "from_stage": "market",
                       "replaced_candidate": _candidate(["Globex"])}}})
    entry = _entries(company)["partnerships"]
    assert entry["regrounded"] is True and entry["evidence_path"] == "grounded"
    assert "candidate" not in entry
