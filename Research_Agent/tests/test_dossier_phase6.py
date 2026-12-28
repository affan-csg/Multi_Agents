"""Phase 6: the Company Research Dossier.

The dossier is presentation only, so every test is about fidelity: a fact is
shown with the evidence that backs it, an unavailable fact is explained rather
than dropped, a conflict is visible, and nothing is invented.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from csg import api, db, dossier
from csg.discovery import research
from csg.models import Company, JobPosting, ProvenanceValue

OFFICIAL = "https://acme.com/about"
PRESS = "https://prnewswire.com/acme"


def _evidence(field: str, claim: dict, url: str, *, tier: int, excerpt: str,
              retrieved_at: str = "2026-11-01T00:00:00+00:00") -> dict:
    return {
        "evidence_key": f"{field}-{url}",
        "field": field,
        "criterion": research._field_criterion(field),
        "claim": claim,
        "source_url": url,
        "excerpt": excerpt,
        "source_tier": tier,
        "confidence": "high",
        "retrieved_at": retrieved_at,
    }


def _researched_company() -> Company:
    return Company(
        domain="acme.com",
        name="Acme",
        website=ProvenanceValue(
            value="https://acme.com", source="gemini_grounded_search",
            method="reported", confidence="high", url=OFFICIAL,
            fetched_at="2026-11-01T00:00:00+00:00",
        ),
        headquarters=ProvenanceValue(
            value={"city": "Austin", "state": "TX", "country": "United States"},
            source="gemini_grounded_search", method="reported", confidence="high",
            url=OFFICIAL,
        ),
        company_type=ProvenanceValue(
            value="Private Company", source="gemini_grounded_search",
            method="reported", confidence="high", url=OFFICIAL,
        ),
        business_category=ProvenanceValue(
            value="SaaS", source="gemini_grounded_search", method="reported",
            confidence="high", url=OFFICIAL,
        ),
        employee_count=ProvenanceValue(
            value=180, source="gemini_grounded_search", method="reported",
            confidence="medium", url=OFFICIAL,
        ),
        revenue=ProvenanceValue(
            value="$42M", source="gemini_grounded_search", method="reported",
            confidence="medium", url=PRESS,
        ),
        industry="Workflow software",
        description="Acme builds workflow software for operations teams.",
        research_outcomes={
            "official_website": {"status": "accepted_and_mapped", "criterion": "automatic_website"},
            "headquarters": {"status": "accepted_and_mapped", "criterion": "automatic_headquarters"},
            "company_classification": {"status": "accepted_and_mapped", "criterion": "automatic_company_type"},
            "business_category": {"status": "accepted_and_mapped", "criterion": "automatic_business_category"},
            "employee_range": {"status": "accepted_and_mapped", "criterion": "automatic_company_size"},
            "revenue": {
                "status": "accepted_and_mapped", "criterion": "company_revenue",
                "source_tier": 2, "confidence": "medium",
                "checked_at": "2026-11-01T00:00:00+00:00",
            },
            "industry": {"status": "accepted_and_mapped", "criterion": "company_industry"},
            "description": {"status": "accepted_and_mapped", "criterion": "company_description"},
            "legal_name": {
                "status": "accepted_and_mapped", "criterion": "company_legal_name",
                "value": "Acme Security Technologies, Inc.",
                "source_url": OFFICIAL, "source_tier": 1,
                "confidence": "high", "checked_at": "2026-11-01T00:00:00+00:00",
            },
            "founded_year": {
                "status": "accepted_and_mapped", "criterion": "company_founded_year",
                "value": 2014, "source_url": OFFICIAL, "source_tier": 1,
                "checked_at": "2026-11-01T00:00:00+00:00",
            },
            "services": {"status": "accepted_and_mapped", "criterion": "company_services"},
            "leadership": {"status": "accepted_and_mapped", "criterion": "company_leadership"},
            "market_cap": {
                "status": "not_applicable", "criterion": "company_market_cap",
                "reason": "not applicable: the company is not a public company",
            },
            "arr": {
                "status": "searched_but_not_found", "criterion": "company_arr",
                "reason": "Gemini returned no supported ARR claim",
            },
            "founders": {
                "status": "found_but_rejected", "criterion": "company_founders",
                "reason": "provider grounding text does not state the claim",
            },
            "carried_note": {},
            "industry_legacy": {},
            "investors": {
                "status": "carried_forward", "criterion": "company_investors",
                "value": ["Northwind Ventures"],
                "reason": "previously stored value retained",
                "source_url": PRESS, "source_tier": 2,
                "checked_at": "2026-10-01T00:00:00+00:00",
            },
            "valuation": {
                "status": "accepted_and_mapped", "criterion": "company_valuation",
                "value": "$1.2B", "source_url": PRESS, "source_tier": 3,
                "checked_at": "2026-11-01T00:00:00+00:00",
                "conflicts": [{
                    "value": "$1.0B", "source_url": OFFICIAL, "source_tier": 3,
                    "retrieved_at": "2026-09-01T00:00:00+00:00",
                    "reason": "disagrees with the standing value",
                }],
                "conflict": True,
            },
            "_summary": {
                "status": "complete_with_gaps",
                "counts": {"verified": 12, "carried_forward": 1, "searched_but_not_found": 1},
                "depth_counts": {"verified": 4, "missing": 6, "not_applicable": 1},
                "request_version": research.ENRICH_REQUEST_VERSION,
                "research_stages": ["identity", "financials", "profile", "gap_fill"],
            },
            "_site_profile": {"status": "ok", "sitemap_url_count": 12},
        },
        research_evidence=[
            _evidence("legal_name", {"legal_name": "Acme Security Technologies, Inc."},
                      OFFICIAL, tier=1, excerpt="Acme Security Technologies, Inc."),
            _evidence("revenue", {"revenue": "$42M"}, PRESS, tier=2,
                      excerpt="Acme reports annual revenue of $42M"),
            _evidence("services", {"services": "Workflow automation services"}, OFFICIAL,
                      tier=1, excerpt="Acme provides workflow automation services"),
            _evidence("services", {"services": "Data integration services"}, OFFICIAL,
                      tier=1, excerpt="Acme provides data integration services"),
            _evidence("leadership", {"leadership": {
                "name": "Alex Kim", "title": "Chief Executive Officer",
                "bio": "Alex Kim has led Acme since 2014.",
                "profile_url": "https://acme.com/team/alex-kim",
            }}, OFFICIAL, tier=1, excerpt="Alex Kim Chief Executive Officer"),
            _evidence("industry", {"industry": "Workflow software"}, OFFICIAL, tier=1,
                      excerpt="Acme builds workflow software"),
        ],
    )


# --- assembly ---------------------------------------------------------------

def test_dossier_sections_are_assembled_from_stored_research():
    company = _researched_company()

    result = dossier.build_dossier(company)

    assert result["version"] == dossier.DOSSIER_VERSION
    ids = [section["id"] for section in result["sections"]]
    assert ids == ["overview", "operations", "leadership", "financials", "hiring", "quality"]
    overview = {entry["field"]: entry for entry in result["sections"][0]["entries"]}
    assert overview["legal_name"]["display"] == "Acme Security Technologies, Inc."
    assert overview["founded_year"]["display"] == "2014"
    assert overview["headquarters"]["display"] == "Austin, TX, United States"
    assert overview["company_classification"]["display"] == "Private Company"
    financials = {entry["field"]: entry for entry in result["sections"][3]["entries"]}
    assert financials["revenue"]["display"] == "$42M"
    assert financials["investors"]["display"] == "Northwind Ventures"
    assert result["counts"]["sections"] == 6


def test_every_fact_keeps_its_evidence_and_source_quality():
    company = _researched_company()

    result = dossier.build_dossier(company)

    financials = {entry["field"]: entry for entry in result["sections"][3]["entries"]}
    revenue = financials["revenue"]
    assert revenue["source_url"] == PRESS
    assert revenue["excerpt"] == "Acme reports annual revenue of $42M"
    assert revenue["source_tier"] == 2
    assert revenue["source_tier_label"].startswith("Tier 2")
    assert revenue["retrieved_at"]
    overview = {entry["field"]: entry for entry in result["sections"][0]["entries"]}
    assert overview["legal_name"]["source_tier"] == 1
    assert overview["legal_name"]["evidence_count"] == 1
    assert result["sources"]
    assert result["sources"][0]["source_tier"] == 1
    assert "legal_name" in result["sources"][0]["fields"]
    assert all(source["url"] for source in result["sources"])


def test_missing_and_not_applicable_fields_are_told_apart():
    company = _researched_company()

    result = dossier.build_dossier(company)

    financials = {entry["field"]: entry for entry in result["sections"][3]["entries"]}
    assert financials["market_cap"]["status"] == "not_applicable"
    assert financials["market_cap"]["tone"] == "not_applicable"
    assert "not a public company" in financials["market_cap"]["reason"]
    assert financials["arr"]["status"] == "searched_but_not_found"
    assert financials["arr"]["display"] is None
    assert financials["arr"]["tone"] == "unavailable"
    leadership = {entry["field"]: entry for entry in result["sections"][2]["entries"]}
    assert leadership["founders"]["status"] == "found_but_rejected"
    # Refused with no value kept: there is nothing to show.
    assert leadership["founders"]["status_label"] == "Not Found"
    assert leadership["founders"]["display"] is None and leadership["founders"]["reason"] is None


def test_leadership_people_keep_bio_and_profile_url():
    company = _researched_company()

    result = dossier.build_dossier(company)

    leadership = {entry["field"]: entry for entry in result["sections"][2]["entries"]}
    people = leadership["leadership_people"]["people"]
    assert people[0]["name"] == "Alex Kim"
    assert people[0]["title"] == "Chief Executive Officer"
    assert people[0]["bio"].startswith("Alex Kim has led")
    assert people[0]["profile_url"] == "https://acme.com/team/alex-kim"
    assert people[0]["source_url"] == OFFICIAL


def test_conflicts_are_visible_and_never_collapsed_into_one_fact():
    company = _researched_company()

    result = dossier.build_dossier(company)

    financials = {entry["field"]: entry for entry in result["sections"][3]["entries"]}
    assert financials["valuation"]["conflict"] is True
    assert financials["valuation"]["conflicts"][0]["display"] == "$1.0B"
    assert result["conflicts"][0]["field"] == "valuation"
    assert result["conflicts"][0]["standing_value"] == "$1.2B"
    quality = result["sections"][5]
    assert quality["coverage"]["conflicting"] == 1


def test_multiple_service_claims_are_each_attributed():
    company = _researched_company()

    result = dossier.build_dossier(company)

    operations = {entry["field"]: entry for entry in result["sections"][1]["entries"]}
    claims = operations["services"]["claims"]
    assert [claim["display"] for claim in claims] == [
        "Workflow automation services", "Data integration services",
    ]
    assert all(claim["source_url"] == OFFICIAL for claim in claims)


def test_practice_areas_are_counted_from_stored_postings():
    company = _researched_company()
    postings = [
        JobPosting(domain="acme.com", external_id="1", title="Data Engineer",
                   practice_areas=["data", "cloud"]),
        JobPosting(domain="acme.com", external_id="2", title="Cloud Engineer",
                   practice_areas=["cloud"]),
    ]

    result = dossier.build_dossier(company, postings=postings)

    hiring = {entry["field"]: entry for entry in result["sections"][4]["entries"]}
    assert hiring["practice_areas"]["value"] == [
        {"area": "cloud", "open_roles": 2},
        {"area": "data", "open_roles": 1},
    ]
    assert hiring["practice_areas"]["reason"].startswith("counted from job postings")


def test_quality_section_groups_every_researched_field():
    company = _researched_company()

    result = dossier.build_dossier(company)

    groups = {group["status"]: group for group in result["sections"][5]["groups"]}
    assert [g["label"] for g in groups.values()] == ["Unverified", "Not Found", "Not applicable"]
    assert "legal_name" in [field["field"] for field in groups["unverified"]["fields"]]
    assert result["quality"]["evidence_items"] == len(company.research_evidence)
    assert result["quality"]["site_status"] == "ok"


def test_a_company_with_no_research_yields_no_invented_facts():
    company = Company(domain="empty.example")

    result = dossier.build_dossier(company)

    assert result["sections"]
    assert result["counts"]["facts"] == 0
    assert result["counts"]["verified"] == 0
    assert result["sources"] == []
    assert result["conflicts"] == []
    for section in result["sections"]:
        for entry in section.get("entries") or []:
            assert entry["display"] is None
            assert entry["status"]


def test_stored_values_without_outcome_rows_are_shown_as_unverified():
    company = Company(
        domain="legacy.example", name="Legacy",
        revenue=ProvenanceValue(value="$5M", source="manual_entry", method="reported"),
    )

    result = dossier.build_dossier(company)

    financials = {entry["field"]: entry for entry in result["sections"][3]["entries"]}
    assert financials["revenue"]["status"] == "stored_legacy"
    assert financials["revenue"]["display"] == "$5M"
    assert financials["revenue"]["status_label"] == "Unverified"


def test_limitations_come_only_from_recorded_conditions():
    company = _researched_company()
    company.research_outcomes["_summary"]["stage_failures"] = {"profile": "timeout"}
    company.research_outcomes["_gap_attempts"] = {
        "arr": {"attempts": 1, "last_status": "not_completed"},
    }

    result = dossier.build_dossier(company)

    joined = " ".join(result["limitations"])
    assert "profile" in joined and "timeout" in joined
    assert "arr" in joined
    assert dossier.dossier_summary(result)["counts"]["facts"] == result["counts"]["facts"]


# --- API --------------------------------------------------------------------

class _FakeConn:
    def close(self):
        pass


def test_dossier_endpoint_is_additive_and_read_only(monkeypatch):
    company = _researched_company()
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "get_company", lambda _conn, _domain: company)
    monkeypatch.setattr(db, "get_validated_postings", lambda _conn, _domain, run_id=None: [])
    monkeypatch.setattr(db, "latest_scores_per_domain", lambda _conn: [])

    with TestClient(api.app) as client:
        response = client.get("/runs/all/companies/acme.com/dossier")

    assert response.status_code == 200
    payload = response.json()
    assert payload["domain"] == "acme.com"
    assert [section["id"] for section in payload["sections"]][0] == "overview"
    assert payload["completeness"]["request_version"] == research.ENRICH_REQUEST_VERSION
    # Read-only: the route never writes the company record.
    assert company.model_dump()["research_outcomes"]["legal_name"]["value"] == (
        "Acme Security Technologies, Inc."
    )


def test_dossier_endpoint_404s_for_unknown_company(monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(db, "get_company", lambda _conn, _domain: None)

    with TestClient(api.app) as client:
        response = client.get("/runs/all/companies/missing.example/dossier")

    assert response.status_code == 404
