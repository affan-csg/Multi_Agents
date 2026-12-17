"""How the evidence behind a whole company profile is judged (``handoff.research_reasons``).

These pin what is true today, so a later change to the weak-evidence advisory can be made knowingly:
* company fit and evidence reliability are separate -- the same research gets the same findings whatever
  tier or score the company has;
* a missing optional fact lowers coverage only, never the evidence share; a field nobody supports is
  counted against the share, a field nobody found is not;
* one outdated source (funding) does not sink a profile whose other facts stand on authoritative sources;
* the model's own word, a source that was read and did not say it, and an old page never count as support.

Every company, page and number is invented; nothing is fetched.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from csg import db, evidence_strength as es, handoff
from csg.models import Company

CORE = es.CORE_FIELDS
OWN = "https://acme.example/about"
OLD_ARTICLE = f"https://techcrunch.com/{date.today() - timedelta(days=1000):%Y/%m/%d}/acme-raises/"
AGGREGATOR = "https://some-aggregator.example/acme"


def said(field):
    return ("Acme is hiring software engineers and works with staffing partners"
            if field == "hiring_service_fit" else "Acme builds data platforms")


def strong(field):
    """Stated on the company's own page: authoritative."""
    return {"field": field, "claim": {field: said(field)}, "source_url": OWN,
            "source_tier": 1, "confidence": "high", "evidence_type": "direct"}


def weak(field):
    """Only the model's own word, from an unclassified source, low confidence."""
    return {"field": field, "claim": {field: said(field)}, "source_url": AGGREGATOR,
            "source_tier": 4, "confidence": "low", "evidence_type": "inferred", "model_reported": True}


def old_secondary(field):
    """A news article from years ago: said once, no longer evidence of how things are now."""
    said_then = "Acme raised a $50 million Series C round" if field == "funding" else "Acme has 170 employees"
    return {"field": field, "claim": {field: said_then}, "source_url": OLD_ARTICLE,
            "source_tier": 3, "confidence": "high", "evidence_type": "direct"}


def profile(**by_field):
    """A company whose twelve core facts are accepted, each backed by the evidence builder named for it
    (default ``strong``); ``None`` leaves the fact out entirely (nobody found it)."""
    outcomes, evidence = {}, []
    for f in CORE:
        build = by_field.get(f, strong)
        if build is None:
            continue
        outcomes[f] = {"status": "accepted_and_mapped"}
        evidence.append(build(f))
    return Company(domain="acme.example", name="Acme", research_outcomes=outcomes, research_evidence=evidence)


def findings(company):
    return {r["code"]: r["detail"] for r in handoff.research_reasons(company)}


# --- strong research ------------------------------------------------------------------------

def test_research_stated_on_the_companys_own_pages_has_no_findings():
    assert findings(profile()) == {}


def test_a_missing_optional_fact_costs_coverage_only_not_evidence():
    got = findings(profile(funding=None, revenue=None))        # 10 of 12 core facts, still >= 75%
    assert got == {}


def test_missing_too_many_facts_is_a_coverage_advisory_that_says_what_is_missing():
    got = findings(profile(funding=None, revenue=None, industry=None, description=None))   # 8 of 12
    assert set(got) == {"research_coverage_low"}
    assert "8 of 12" in got["research_coverage_low"] and "funding" in got["research_coverage_low"]


def test_a_fact_that_does_not_apply_is_not_counted_as_missing():
    company = profile(funding=None, revenue=None, industry=None, description=None)
    for f in ("funding", "revenue", "industry", "description"):
        company.research_outcomes[f] = {"status": "not_applicable"}
    assert findings(company) == {}


# --- one outdated or weak field -----------------------------------------------------------------

def test_an_outdated_secondary_source_does_not_sink_an_otherwise_strong_profile():
    company = profile(employee_range=old_secondary)
    assert es.accepted_field_strength(company.model_dump(mode="json"), "employee_range") == "historical_only"
    assert findings(company) == {}                                 # 11 of 12 supported


def test_an_old_article_about_a_funding_round_is_still_a_source_for_it():
    """Funding happened: its date is when it happened, so an old report of it is not "out of date"."""
    company = profile(funding=old_secondary)
    assert es.accepted_field_strength(company.model_dump(mode="json"), "funding") in es.SUPPORTED_CLASSES


def test_a_few_weak_fields_among_supported_ones_are_not_a_finding():
    company = profile(funding=weak, revenue=weak, headquarters=weak, leadership=weak)    # 8 of 12 supported
    assert findings(company) == {}


def test_mixed_quality_is_judged_by_the_share_of_supported_facts():
    five = profile(**{f: weak for f in CORE[5:]})              # 5 of 12 = 42%
    four = profile(**{f: weak for f in CORE[4:]})              # 4 of 12 = 33%
    assert findings(five) == {}
    detail = findings(four)["research_evidence_weak"]
    assert "33%" in detail and "authoritative or confirmed" in detail


def test_the_finding_names_the_facts_only_old_sources_state():
    got = findings(profile(**{**{f: weak for f in CORE[3:]}, "employee_range": old_secondary}))
    assert "stated only by out-of-date sources: employee_range" in got["research_evidence_weak"]


# --- missing is not the same as unverified -------------------------------------------------------------

def test_an_unsupported_field_counts_against_the_share_but_a_missing_one_does_not():
    base = {f: weak for f in CORE[:8]}                          # eight weak, four strong
    unsupported = profile(**base)                               # 4 of 12 = 33%
    with_gaps = profile(**{**{f: None for f in CORE[:8]}})      # eight not found, four strong: 4 of 4
    assert "research_evidence_weak" in findings(unsupported)
    assert set(findings(with_gaps)) == {"research_coverage_low"}   # incomplete, but nothing unverified


def test_nothing_the_model_merely_said_is_ever_supported():
    company = profile(**{f: weak for f in CORE})
    data = company.model_dump(mode="json")
    assert {es.accepted_field_strength(data, f) for f in CORE} == {"weak"}
    assert not {"weak"} & set(es.SUPPORTED_CLASSES)
    assert "0%" in findings(company)["research_evidence_weak"]


def test_a_source_that_was_read_and_did_not_say_it_is_never_support():
    item = strong("headquarters")
    item["page_check"] = {"result": "not_stated", "values": []}
    company = profile(headquarters=lambda f: item)
    assert es.accepted_field_strength(company.model_dump(mode="json"), "headquarters") not in es.SUPPORTED_CLASSES


def test_a_low_authority_source_never_settles_a_claim_alone():
    item = {**strong("headquarters"), "source_url": AGGREGATOR, "source_tier": 4, "confidence": "high"}
    company = profile(headquarters=lambda f: item)
    assert es.accepted_field_strength(company.model_dump(mode="json"), "headquarters") == "weak"


# --- company fit is not evidence reliability -------------------------------------------------------------

@pytest.mark.parametrize("tier", ["A", "B", "C", "D"])
def test_the_same_research_gets_the_same_findings_whatever_the_companys_tier(monkeypatch, tier):
    monkeypatch.setattr(db, "get_validated_postings", lambda *args, **kwargs: [])
    company = profile(**{f: weak for f in CORE[4:]})
    assert set(findings(company)) == {"research_evidence_weak"}
    # ...and what the finding does to a Tier A/B company that the run selected is only to hold its drafts
    # for a person: it is not a block.
    got = handoff.decide(None, run_id="r1", company=company, score_row={"domain": "acme.example", "tier": tier,
                                                                         "metrics": {}},
                         qualification=None, contacts=[{"email": "pat@acme.example", "verification": "valid"}],
                         selected=True)
    codes = {a["code"] for a in got.advisories}
    assert "research_evidence_weak" in codes | {r["code"] for r in got.reasons}
    if tier in handoff.ADVANCING_TIERS:
        assert got.ready and got.review_required
