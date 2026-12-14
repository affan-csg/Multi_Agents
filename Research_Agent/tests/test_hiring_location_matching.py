"""A posting's location says where the company hires, in every form a board writes it.

"Remote - US", "Remote U.S." and "US Remote" are the United States; a city alone, a different
country and the pronoun "us" are not. A country the board states in its own fields counts the
same as one written in the location. Nothing is guessed from a city.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from csg import db, research_assessment_generation as generation
from csg.models import Company, JobPosting


def posting(location: str | None, raw: dict[str, Any] | None = None, description: str = "", title: str = "Engineer",
            external_id: str = "1") -> JobPosting:
    return JobPosting(
        domain="acme.com", ats_provider="ashby", source="ats", external_id=external_id, title=title,
        location=location, url=f"https://jobs.ashbyhq.com/acme/{external_id}", description=description,
        first_seen=datetime(2026, 12, 13, tzinfo=timezone.utc),
        raw={"_csg_validation": {
            "ownership": "verified", "current": "verified", "active_source": "live_ats_board",
            "board_identity": "board_name_matches_company", "run_id": "run-1",
            "retrieved_at": "2026-12-13T20:40:00+00:00", "listing_fetched_at": "2026-12-13T20:40:00+00:00"},
            **(raw or {})})


def regions(location, **kw):
    return sorted(generation._regions_for_posting(posting(location, **kw)))


@pytest.mark.parametrize("location", [
    "Remote - US", "Remote - US ", "Remote, US", "Remote U.S.", "Remote U.S", "US Remote", "Remote US", "USA",
    "Remote (US)", "Remote (US/Canada)", "Remote (US or Canada)", "Hybrid/Remote (US)", "US - Eastern - Remote",
    "Remote - United States", "United States", "Austin, TX", "Remote, California", "New York, NY",
])
def test_every_way_a_board_writes_the_united_states_is_onshore(location):
    assert regions(location) == ["onshore"]


@pytest.mark.parametrize("location", [
    "Remote - Canada", "Hybrid - London", "Dublin, IE", "Remote, Ireland", "Berlin", "San Francisco", "Atlanta",
    "Remote", "Remote - USD payroll", "Join us anywhere", "Remote - CUSTOMER", "Bus Rapid Transit", None, "",
])
def test_a_place_that_is_not_the_united_states_and_a_city_alone_say_nothing(location):
    assert regions(location) == []


@pytest.mark.parametrize("location, expected", [
    ("Remote - Mexico", ["nearshore"]), ("LATAM", ["nearshore"]), ("Sao Paulo, Brazil", ["nearshore"]),
    ("Karachi, Pakistan", ["offshore"]), ("Remote - US or Mexico", ["nearshore", "onshore"]),
])
def test_the_other_hiring_regions_are_unchanged(location, expected):
    assert regions(location) == expected


def test_the_pronoun_us_in_a_description_is_not_a_country():
    text = "Come and work with us. We are remote friendly and hiring in Berlin. Join us!"
    assert regions("Remote", description=text) == []
    assert regions("Remote", description="This role is remote. Located in the United States.") == ["onshore"]


def test_an_upper_case_us_in_marketing_prose_is_not_a_country_either():
    text = "Fully remote and based anywhere in Europe. Our team is based in Berlin, JOIN US TODAY"
    assert regions("Remote", description=text) == []                    # the acronym is read from the location only


# --- the country a board states itself -------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ({"address": {"postalAddress": {"addressCountry": "United States"}}}, ["onshore"]),               # Ashby
    ({"address": {"postalAddress": {"addressCountry": "United Kingdom"}}}, []),
    ({"country": "US"}, ["onshore"]),                                                                 # Lever
    ({"country": {"descriptor": "United States of America", "id": "x"}}, ["onshore"]),                # Workday
    ({"locations": [{"country": "Brazil", "countryCode": "BR"}]}, ["nearshore"]),                     # Rippling
    ({"atsLocation": {"country": "Pakistan", "state": None}}, ["offshore"]),                          # BambooHR
    ({"secondaryLocations": [{"address": {"postalAddress": {"addressCountry": "United States"}}}]}, ["onshore"]),
    ({"country": "Canada"}, []),
    ({"description": {"country": "US"}, "address": {"postalAddress": {"addressCountry": "France"}}}, []),
])
def test_a_country_the_board_states_counts_even_when_the_location_text_is_only_a_city(raw, expected):
    assert regions("Hybrid - San Francisco", raw=raw) == expected


def test_a_stated_country_never_hides_what_the_location_says():
    raw = {"address": {"postalAddress": {"addressCountry": "United Kingdom"}}}
    assert regions("Remote - US", raw=raw) == ["onshore"]


def test_evidence_from_a_stated_country_alone_names_it():
    evidence = generation._posting_location_evidence(
        posting(None, raw={"country": "US"}), "acme.com")
    assert evidence.claim["regions"] == ["onshore"]
    assert evidence.excerpt == "Country stated by the job board: us"            # says where the finding came from


# --- the whole path: postings -> hiring-model evidence ----------------------------------------------

DRATA_SHAPE = [
    ("Emerging Account Executive - London", "Hybrid - London", {"address": {"postalAddress": {"addressCountry": "United Kingdom"}}}),
    ("Commercial Account Executive - PA, OH, CT", "Remote - US ", {"address": {"postalAddress": {"addressCountry": "United States"}}}),
    ("Senior HRIS Implementation Contractor", "Remote - US ", {"address": {"postalAddress": {"addressCountry": "United States"}}}),
    ("HRIS Implementation Contractor", "Remote - US ", {"address": {"postalAddress": {"addressCountry": "United States"}}}),
    ("GTM Engineer", "Hybrid - San Francisco", {"address": {"postalAddress": {"addressCountry": "United States"}}}),
]


def _assessment(monkeypatch, postings):
    monkeypatch.setattr(db, "latest_research_assessment", lambda conn, domain: None)
    monkeypatch.setattr(db, "get_validated_postings", lambda conn, domain, run_id=None: postings)
    monkeypatch.setattr(db, "get_contacts", lambda conn, domain: [])
    return generation._assessment_payload(None, Company(domain="acme.com", name="Acme"), "run-1")


def test_a_company_hiring_in_the_united_states_has_onshore_regional_evidence(monkeypatch):
    payload = _assessment(monkeypatch, [posting(loc, raw, title=title, external_id=str(i))
                                        for i, (title, loc, raw) in enumerate(DRATA_SHAPE)])
    models = {m.model: m for m in payload.hiring_model_assessments}
    onshore = models["onshore"]
    assert onshore.regional_hiring == "open" and onshore.regional_hiring_evidence_status == "verified"
    assert len(onshore.regional_hiring_evidence_ids) == 4                       # the four US roles, not London
    assert models["nearshore"].regional_hiring == "unknown" and models["offshore"].regional_hiring == "unknown"
    assert models["nearshore"].regional_hiring_evidence_ids == []
    evidence = {e.evidence_id: e for e in payload.evidence}
    assert all(evidence[i].criterion == "automatic_role_location" and evidence[i].claim["regions"] == ["onshore"]
               for i in onshore.regional_hiring_evidence_ids)
    assert all(evidence[i].source_url.startswith("https://jobs.ashbyhq.com/acme/")
               for i in onshore.regional_hiring_evidence_ids)
    # the criterion Research completes on is met by it
    assert next(c for c in payload.criteria_assessments if c.criterion == "hiring_model").result == "met"


def test_openness_is_never_filled_in_by_regional_hiring(monkeypatch):
    payload = _assessment(monkeypatch, [posting("Remote - US")])
    onshore = next(m for m in payload.hiring_model_assessments if m.model == "onshore")
    assert (onshore.openness, onshore.evidence_status, onshore.confidence, onshore.evidence_ids) == \
        ("unknown", "unavailable", None, [])                                    # regional evidence is not staffing openness


def test_a_company_with_no_us_posting_has_no_regional_evidence(monkeypatch):
    payload = _assessment(monkeypatch, [posting("Hybrid - London", raw=DRATA_SHAPE[0][2]),
                                        posting("Remote - Canada", external_id="2")])
    assert all(m.regional_hiring == "unknown" and m.regional_hiring_evidence_ids == []
               for m in payload.hiring_model_assessments)
