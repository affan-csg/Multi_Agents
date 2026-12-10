"""A claim is matched to its source however the source spells it -- and only then. All offline."""

from __future__ import annotations

import pytest

from csg import titles
from csg.discovery import research


def stated(name: str, title: str, sentence: str) -> bool:
    return research._claim_matches_excerpt({"name": name, "title": title}, sentence)


@pytest.mark.parametrize("title,sentence", [
    ("Co-Founder and Co-CEO", "Ana Reyes has served as our Co-Founder and Co-Chief Executive Officer since 2011."),
    ("Co-CEO", "Ana Reyes is Co-Chief Executive Officer of the hospital group."),
    ("Co-Chief Executive Officer", "Ana Reyes, Co-CEO, opened the new clinic."),
    ("CEO & Co-Founder", "Ana Reyes is the co-founder and CEO of the company."),
    ("Co-Founder and CEO", "Ana Reyes, chief executive officer and cofounder, spoke on Tuesday."),
    ("SVP, Chief Technology Officer", "Ana Reyes joined as Senior Vice President and CTO."),
    ("VP of Engineering", "Ana Reyes is Vice President of Engineering at the plant."),
    ("Chief People Officer", "Ana Reyes was named CHRO in March."),
    ("Chief Information Security Officer", "Ana Reyes is the company's CISO."),
    ("Chief Executive", "Ana Reyes is the CEO of the charity."),
    ("Chief Product and Supply Chain Officer",
     "Ana Reyes is the Chief Product and Supply Chain Officer of the retailer."),
])
def test_one_title_spelled_two_ways_is_one_claim(title, sentence):
    assert stated("Ana Reyes", title, sentence)


@pytest.mark.parametrize("sentence", [
    'Ana "Annie" Reyes was appointed Chief Financial Officer.',
    "Ana (Annie) Reyes was appointed Chief Financial Officer.",
    "Ana “Annie” Reyes was appointed Chief Financial Officer.",
])
def test_a_nickname_inside_a_name_does_not_hide_the_person(sentence):
    assert stated("Ana Reyes", "Chief Financial Officer", sentence)


@pytest.mark.parametrize("title,sentence", [
    ("Chief Financial Officer", "Ana Reyes is the Chief Operating Officer."),
    ("CEO", "Ana Reyes is chief of staff to the board."),
    ("Co-CEO", "Ana Reyes is the Chief Executive Officer."),
    ("CEO and Founder", "Ana Reyes is the CEO of the company."),
    ("Chief Technology Officer", "Ana Reyes is not the Chief Technology Officer."),
    ("VP of Engineering", "Ana Reyes is Vice President of Sales."),
    ("Chief Product and Supply Chain Officer", "Ana Reyes is the Chief Supply Chain Officer."),
])
def test_a_different_title_is_still_refused(title, sentence):
    assert not stated("Ana Reyes", title, sentence)


def test_a_different_person_is_still_refused():
    assert not stated("Ana Reyes", "CEO", "Ana Torres is the Chief Executive Officer.")


@pytest.mark.parametrize("first,second", [
    ('Ana "Annie" Reyes', "Ana Reyes"), ("Haibei (Happy) Wang", "Haibei Wang"), ("J.P. Okafor", "JP Okafor"),
])
def test_one_person_is_counted_once(first, second):
    assert titles.person_key(first) == titles.person_key(second)


def test_an_ambiguous_abbreviation_is_left_as_written():
    assert titles.canonical("CPO") == "cpo"


# --- rejections that threw away stated facts ----------------------------------------------

@pytest.mark.parametrize("statement", [
    "Bramble Foods has grown its customer base from 750 to over 1,400",
    "Bramble Foods increased its employee count from 150 to 210",
    "Headcount at the clinic group rose 24% last year",
    "Reaching more than 1,600 employees globally",
    "Signed a definitive agreement to acquire a packaging supplier",
    "Active job postings climbed to 88",
])
def test_growth_stated_as_a_change_is_growth(statement):
    assert research._growth_signal_has_explicit_indicator(statement)


@pytest.mark.parametrize("statement", [
    "Bramble Foods makes frozen meals for schools",
    "The platform increases visibility for finance teams",
    "Bramble was acquired software by many customers",
])
def test_a_description_is_still_not_a_growth_signal(statement):
    assert not research._growth_signal_has_explicit_indicator(statement)


def test_two_hiring_statements_are_not_a_contradiction():
    from csg import claim_quality

    assert not claim_quality.hiring_contradiction(
        ["Bramble is hiring drivers in Leeds", "Bramble is recruiting a head of finance"])


@pytest.mark.parametrize("stopped", [
    "Bramble announced a hiring freeze", "Bramble is not currently hiring", "Bramble announced layoffs",
    "Bramble does not use external contractors", "Bramble doesn't hire contractors", "Bramble has no openings",
])
def test_hiring_and_not_hiring_disagree(stopped):
    from csg import claim_quality

    assert claim_quality.hiring_contradiction(["Bramble is hiring drivers", stopped])


@pytest.mark.parametrize("statement", [
    "Bramble's busiest teams are Engineering (6 roles) and Finance (4 roles)",
    "Bramble has 37 openings in sales and operations",
])
def test_openings_counted_by_function_are_a_hiring_signal(statement):
    from csg import claim_quality

    assert claim_quality.hiring_fit_problem(statement) is None


def test_a_researched_industry_is_kept_beside_a_discovery_guess_without_replacing_it():
    from csg import recovery
    from csg.models import Company

    company = Company(domain="bramblefoods.example", name="Bramble Foods", industry="Consumer goods")
    data = {"industry": "Food manufacturing", "industry_source_url": "https://bramblefoods.example/about",
            "industry_excerpt": "Bramble Foods is a food manufacturing company."}
    research._apply_firmographics(company, data, source="gemini_grounded_search", searched_fields={"industry"},
                                  allowed_source_urls=set(), grounding_available=False)
    recovery.capture_candidates(company, data, ("industry",))
    recovery.accept_model_reported(company, data, ("industry",))
    outcome = company.research_outcomes["industry"]
    assert company.industry == "Consumer goods", "the value scoring reads is unchanged"
    assert outcome["status"] == "discovery_hint_unverified"
    assert outcome["candidate"]["value"] == "Food manufacturing"
