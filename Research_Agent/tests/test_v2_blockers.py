"""The production blockers found by the end-to-end V2 run: partial status, headquarters, geography."""

from csg import db, evidence_strength, geo_scope, handoff
from csg.config import load_config
from csg.discovery import pipeline_v2, research
from csg.models import Company


def answered(status):
    return {"status": status}


def test_an_omitted_key_for_an_answered_field_is_not_a_schema_failure():
    company = Company(domain="a.example", research_outcomes={
        "revenue": answered("searched_but_not_found"), "funding": answered("not_returned"),
        "employee_range": answered("accepted_and_mapped"),
        "_missing_response_fields": {"missing": [
            "employee_range", "funding", "funding_source_url", "revenue", "revenue_excerpt",
            "revenue_source_url"]}})
    pipeline_v2._forget_answered_omissions(company, ["revenue", "funding", "employee_range"])
    # Funding was never answered, so its omission still counts.
    assert company.research_outcomes["_missing_response_fields"]["missing"] == ["funding", "funding_source_url"]


def test_a_field_no_finished_request_asked_about_keeps_its_omission():
    company = Company(domain="a.example", research_outcomes={
        "revenue": answered("searched_but_not_found"),
        "_missing_response_fields": {"missing": ["revenue"]}})
    pipeline_v2._forget_answered_omissions(company, [])
    assert company.research_outcomes["_missing_response_fields"]["missing"] == ["revenue"]


def test_answered_omissions_no_longer_make_research_partial_or_reopenable():
    outcomes = {f: answered("searched_but_not_found") for f in research._FIELD_CRITERIA}
    outcomes["industry"] = {"status": "accepted_and_mapped"}
    company = Company(domain="a.example", research_outcomes={
        **outcomes, "_missing_response_fields": {"missing": ["revenue_excerpt"]}})
    before = research.enrichment_completeness(company)
    assert before["status"] == "partial"
    pipeline_v2._forget_answered_omissions(company, list(research._FIELD_CRITERIA))
    after = research.enrichment_completeness(company)
    assert after["status"] == "complete_with_gaps" and not after["blocking_fields"]
    assert research.stored_enrichment_is_terminal(after, request_version=research.ENRICH_REQUEST_VERSION)


PLACE = {"city": "Park City", "state": "Utah", "country": "United States"}


def headquarters(own_state="UT", own_method="official_site_fetch", own_url="https://acme.example/about",
                 cited_result="not_stated"):
    cited = "https://news.example/story"
    return {
        "domain": "acme.example",
        "headquarters": {"value": PLACE, "url": cited},
        "research_outcomes": {"headquarters": {"status": "accepted_and_mapped"}},
        "research_evidence": [
            {"field": "headquarters", "claim": {"headquarters": PLACE}, "source_url": cited, "source_tier": 2,
             "page_check": {"result": cited_result, "values": [
                 {"id": evidence_strength.value_id(atom), "result": cited_result}
                 for atom in evidence_strength._claim_atoms(PLACE)]}},
            {"field": "headquarters", "claim": {"headquarters": {**PLACE, "state": own_state, "country": "USA"}},
             "source_url": own_url, "source_tier": 1, "verification_method": own_method},
        ],
    }


def test_the_companys_own_page_confirms_a_headquarters_the_cited_page_omits():
    assert evidence_strength.accepted_field_strength(headquarters(), "headquarters") == "page_confirmed"


def test_only_a_matching_own_page_read_by_code_does_that():
    for company in (headquarters(own_state="CA"),
                    headquarters(own_method=None),
                    headquarters(own_url="https://other.example/about"),
                    headquarters(cited_result="contradicted")):
        assert evidence_strength.accepted_field_strength(company, "headquarters") not in (
            "page_confirmed", "page_confirmed_corroborated"), company["research_evidence"]


def scope():
    return geo_scope.run_scope(load_config(), "GA")


def row(city, state, country="United States"):
    return {"headquarters": {"value": {"city": city, "state": state, "country": country}}}


def test_only_an_accepted_headquarters_outside_the_run_says_so():
    assert "Utah" in geo_scope.outside_reason(scope(), row("Park City", "Utah"))
    assert geo_scope.outside_reason(scope(), row("Paris", None, "France"))
    for inside_or_unknown in (row("Atlanta", "GA"), row("Atlanta", None), {}, {"headquarters": None}):
        assert geo_scope.outside_reason(scope(), inside_or_unknown) is None
    assert geo_scope.outside_reason(geo_scope.run_scope(load_config(), "Nowhere"), row("Park City", "UT")) is None


def test_an_out_of_region_company_takes_no_place_and_is_held(monkeypatch):
    marked = Company(domain="far.example", research_outcomes={"_geography": {"run1": "outside"}})
    near = Company(domain="near.example")
    monkeypatch.setattr(db, "get_company", lambda conn, d: {"far.example": marked, "near.example": near}[d])
    monkeypatch.setattr(handoff, "advances", lambda r, tiers=("A", "B"): True)
    rows = [{"domain": "far.example", "tier": "A"}, {"domain": "near.example", "tier": "A"}]
    chosen = handoff.select_run(None, "run1", 1, rows=rows)
    assert [r["domain"] for r in chosen.selected] == ["near.example"]
    assert geo_scope.marked_outside(marked, "run1") == "outside"
    assert geo_scope.marked_outside(marked, "run2") is None          # another run's states may include it


def test_qualification_buys_nothing_for_an_out_of_region_company(monkeypatch):
    import asyncio

    from csg import qualify

    marked = Company(domain="far.example", research_outcomes={"_geography": {"run1": "outside"}})

    class Backend:
        model, max_concurrency = "m", 1

    async def never(*args, **kwargs):
        raise AssertionError("a model call was made")

    monkeypatch.setattr(qualify, "pick_backend", lambda *a, **k: Backend(), raising=False)
    monkeypatch.setattr(qualify, "pending_rows", lambda *a, **k: [{"domain": "far.example", "tier": "A"}])
    monkeypatch.setattr(qualify, "blocked_domains", lambda *a, **k: [])
    monkeypatch.setattr(qualify, "_read_company", lambda conn, domain: marked)
    monkeypatch.setattr(qualify, "_complete_with_retry", never)
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setenv("GEMINI_API_KEY", "offline-test")
    stats = asyncio.run(qualify.qualify_run(None, "run1"))
    assert stats["skipped_out_of_region"] == ["far.example"] and stats["qualified"] == 0 and not stats["errors"]
