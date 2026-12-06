"""Hiring signals: read from verified current postings, never from a model."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from csg import hiring_signals, references
from csg.models import JobPosting

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


def posting(title, *, verified=True, department=None, description="", employment_type=None, practice=None,
            closed=False):
    raw = {"_csg_validation": {
        "ownership": "verified" if verified else "unknown", "current": "delisted" if closed else (
            "verified" if verified else "unknown"),
        "active_source": "live_ats_board", "board_identity": "linked_from_company_site",
        "listing_fetched_at": (NOW - timedelta(days=1)).isoformat(), "listing_url": "https://boards.example/acme"}}
    return JobPosting(domain="acme.example", ats_provider="greenhouse", source="ats", external_id=title,
                      title=title, department=department, url=f"https://boards.example/acme/{title}".replace(" ", "-"),
                      posted_at=NOW - timedelta(days=5), description=description,
                      employment_type=employment_type, practice_areas=[practice] if practice else [], raw=raw)


def test_functions_come_from_titles_and_only_verified_open_roles_count():
    rows = [posting("Senior Backend Engineer"), posting("Staff Software Engineer"),
            posting("Account Executive"), posting("Security Engineer"),
            posting("Data Scientist"), posting("Mystery Role"),
            posting("Ghost Engineer", verified=False), posting("Old Engineer", closed=True)]
    result = hiring_signals.summarize(rows, NOW)
    by_name = {f["function"]: f["open_roles"] for f in result["functions"]}
    assert by_name == {"Engineering": 2, "Sales": 1, "Security": 1, "Data & machine learning": 1, "Other": 1}
    assert result["open_roles"] == 6
    assert result["postings"] == {"active": 6, "uncertain": 1, "closed": 1}
    assert result["seniority"]["Senior / staff"] == 2
    top = result["functions"][0]
    assert top["function"] == "Engineering" and top["roles"][0]["listing_url"] == "https://boards.example/acme"


def test_a_department_label_only_settles_a_title_that_names_nothing():
    assert hiring_signals.function_of("Member of Staff", "Marketing") == "Marketing"
    assert hiring_signals.function_of("Backend Engineer", "Marketing") == "Engineering"


def test_hiring_is_not_a_staffing_need_unless_the_posting_says_so():
    quiet = hiring_signals.summarize([posting("Backend Engineer", description="Build APIs. No agencies please.")], NOW)
    assert quiet["external_staffing_stated"] == []
    assert quiet["staffing_need"].startswith("not established")
    said = hiring_signals.summarize([posting(
        "Backend Engineer", description="We work with external staffing partners to extend the team.")], NOW)
    assert said["external_staffing_stated"][0]["sentence"].startswith("We work with external staffing")
    assert "not evidence that it needs CSG-specific staffing" in said["staffing_need"]
    refused = hiring_signals.summarize([posting(
        "Backend Engineer", description="We do not work with external staffing agencies.")], NOW)
    assert refused["external_staffing_stated"] == []


def test_no_postings_gives_an_empty_picture_not_an_error():
    result = hiring_signals.summarize([], NOW)
    assert result["open_roles"] == 0 and result["functions"] == []


def test_practice_areas_are_counted_as_potential_not_as_need():
    result = hiring_signals.summarize([posting("Backend Engineer", practice="software")], NOW)
    assert result["potential_practice_areas"] == [{"area": "software", "open_roles": 1}]
    assert "does not show" in result["note"]


def _company(domain, url, **extra):
    item = {"field": "headquarters", "source_url": url, "excerpt": "Acme is based in Austin. (" + url + ")", "grounded_statement": True,
            "verification_method": "grounded_search", **extra}
    return {"domain": domain, "research_evidence": [item],
            "research_outcomes": {"headquarters": {"status": "accepted_and_mapped"}}}


def test_attribution_separates_company_reported_from_independently_reported(monkeypatch):
    monkeypatch.setattr(references.evidence_strength, "accepted_field_strength", lambda c, f: "grounded_authoritative")
    own = references.field_references(_company("acme.example", "https://acme.example/about"), "headquarters")
    assert own["attribution"] == "company_reported"
    news = references.field_references(_company("acme.example", "https://www.reuters.com/x"), "headquarters")
    assert news["attribution"] == "independently_reported"
    assert news["references"][0]["reported_by"] == "independently_reported"
    monkeypatch.setattr(references.evidence_strength, "accepted_field_strength", lambda c, f: "corroborated")
    assert references.field_references(_company("acme.example", "https://www.reuters.com/x"),
                                       "headquarters")["attribution"] == "corroborated"


# ----- review fixes (2026-12-06) -------------------------------------------------------------
import pytest  # noqa: E402


@pytest.mark.parametrize("title,level", [
    ("Associate Product Manager", "Early career"),       # an entry role, not a manager
    ("Associate Director, Sales", "Director / manager"),  # "associate" does not demote a director
    ("Lead Generation Specialist", "Not stated"),         # the sales term, not a level
    ("Lead Qualification Analyst", "Not stated"),
    ("Tech Lead", "Senior / staff"),
    ("Lead Engineer", "Senior / staff"),
    ("Senior Manager, Engineering", "Director / manager"),
    ("Sr. Software Engineer", "Senior / staff"),
    ("Engineering Manager", "Director / manager"),
    ("Junior Designer", "Early career"),
    ("VP of Sales", "Executive"),
])
def test_seniority_is_not_fooled_by_associate_or_lead(title, level):
    assert hiring_signals.seniority_of(title) == level


@pytest.mark.parametrize("title,function", [
    ("Growth Engineer", "Engineering"),
    ("Content Engineer", "Engineering"),
    ("Data Platform Engineer", "Data & machine learning"),
    ("Data Infrastructure Engineer", "Data & machine learning"),
    ("Senior Data Scientist", "Data & machine learning"),
    ("Growth Marketing Manager", "Marketing"),
    ("Content Marketing Manager", "Marketing"),
    ("Content Designer", "Product & design"),
    ("Sales Engineer", "Sales"),
    ("Backend Engineer", "Engineering"),
])
def test_function_of_engineers_follows_the_job_not_the_product_area(title, function):
    assert hiring_signals.function_of(title) == function


def test_generic_recruiting_agency_language_is_not_a_staffing_statement():
    for text in ("We partner with recruiting agencies to find talent.",
                 "We use recruitment firms to fill roles.",
                 "Agencies: please do not contact us."):
        assert hiring_signals.staffing_statement(text) is None
    result = hiring_signals.summarize([posting(
        "Backend Engineer", description="We partner with recruiting agencies to find talent.")], NOW)
    assert result["external_staffing_stated"] == []
    assert result["staffing_need"].startswith("not established")


def test_a_stated_staffing_arrangement_is_still_not_a_csg_specific_need():
    result = hiring_signals.summarize([posting(
        "Backend Engineer", description="We work with external staffing partners to extend the team.")], NOW)
    assert len(result["external_staffing_stated"]) == 1
    assert "not evidence that it needs CSG-specific staffing" in result["staffing_need"]
    assert "stated by the employer" not in result["staffing_need"]


# ----- attribution ---------------------------------------------------------------------------
def _multi(domain, urls):
    items = [{"field": "headquarters", "source_url": u, "excerpt": f"Acme is in Austin. ({u})",
              "grounded_statement": True, "verification_method": "grounded_search"} for u in urls]
    return {"domain": domain, "research_evidence": items,
            "research_outcomes": {"headquarters": {"status": "accepted_and_mapped"}}}


def test_a_press_release_on_a_wire_is_company_reported(monkeypatch):
    monkeypatch.setattr(references.evidence_strength, "accepted_field_strength", lambda c, f: "grounded_authoritative")
    for url in ("https://www.businesswire.com/news/acme-raises", "https://www.prnewswire.com/news/acme"):
        got = references.field_references(_company("acme.example", url), "headquarters")
        assert got["attribution"] == "company_reported", url
        assert got["references"][0]["reported_by"] == "company_reported"


def test_two_company_databases_are_one_voice_not_corroboration(monkeypatch):
    monkeypatch.setattr(references.evidence_strength, "accepted_field_strength", lambda c, f: "grounded_authoritative")
    dbs = references.field_references(
        _multi("acme.example", ["https://www.zoominfo.com/c/acme", "https://www.owler.com/company/acme"]), "headquarters")
    assert dbs["attribution"] == "independently_reported"
    mixed = references.field_references(
        _multi("acme.example", ["https://www.zoominfo.com/c/acme", "https://www.reuters.com/x"]), "headquarters")
    assert mixed["attribution"] == "corroborated"
    two_papers = references.field_references(
        _multi("acme.example", ["https://www.reuters.com/x", "https://techcrunch.com/y"]), "headquarters")
    assert two_papers["attribution"] == "corroborated"


def test_the_evidence_grade_also_treats_databases_as_one_voice():
    from csg import evidence_strength
    company = {"domain": "acme.example"}
    a = evidence_strength.independence_group("https://www.zoominfo.com/c/acme", company)
    b = evidence_strength.independence_group("https://www.crunchbase.com/organization/acme", company)
    c = evidence_strength.independence_group("https://www.reuters.com/x", company)
    assert a == b == evidence_strength.DATABASE_GROUP
    assert c != a
