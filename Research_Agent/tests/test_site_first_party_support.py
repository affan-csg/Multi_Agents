"""The company's own page can be a source for a fact the model already settled.

Before, the official-site pass dropped what its pages stated whenever the model had accepted the same field,
so a headquarters the model took from an aggregator stayed "weak" although the company's own contact page
says the same city. Now the page's statement is stored beside the model's as a first-party source -- but only
when it states the *same* value, and only for the single-valued facts a page states word for word (the web
address and the headquarters). Nothing about the accepted value, its status or its other sources changes, and a
page that says something different adds nothing. Every company and page here is invented.
"""

from __future__ import annotations

import pytest

from csg import evidence_strength as es
from csg.discovery import site_profile
from csg.models import Company, ProvenanceValue

NOW = "2026-12-17T12:00:00+00:00"
AGGREGATOR = "https://some-aggregator.example/acme"


def accepted(field, claim, **company):
    """A company whose model accepted ``field`` on a low-trust aggregator page."""
    value = ProvenanceValue(value=claim, source="gemini", url=AGGREGATOR, method="reported", confidence="low")
    attribute = {"official_website": "website", "headquarters": "headquarters"}.get(field)
    c = Company(domain="acme.com", name="Acme", **({attribute: value} if attribute else {}), **company)
    key = f"{field}-model"
    c.research_evidence = [{"evidence_key": key, "field": field, "claim": {field: claim},
                            "source_url": AGGREGATOR, "source_tier": 4, "confidence": "low",
                            "evidence_type": "direct", "grounded_statement": "x"}]
    c.research_outcomes[field] = {"status": "accepted_and_mapped", "criterion": "x", "evidence_keys": [key]}
    return c


def state(c, field):
    return es.accepted_field_strength(c.model_dump(mode="json"), field)


def apply(c, field, value, url="https://acme.com/contact"):
    fact = site_profile.SiteFact(field, value, url, "stated on the page")
    return site_profile._apply_facts(c, [fact], retrieved_at=NOW)


def site_items(c, field):
    return [e for e in c.research_evidence if e["field"] == field and e.get("verification_method") == "official_site_fetch"]


# --- the web address -------------------------------------------------------------------------

def test_the_companys_own_canonical_address_supports_the_accepted_website():
    c = accepted("official_website", "https://acme.com")
    assert state(c, "official_website") == "weak"
    before = dict(c.research_outcomes["official_website"])

    assert apply(c, "official_website", "https://www.acme.com/", url="https://www.acme.com/") == set()
    assert state(c, "official_website") == "grounded_authoritative"
    [item] = site_items(c, "official_website")
    assert item["source_tier"] == 1 and item["verification_method"] == "official_site_fetch"
    outcome = c.research_outcomes["official_website"]
    assert outcome["status"] == "accepted_and_mapped" and "verification" not in outcome
    assert {k: v for k, v in outcome.items() if k != "evidence_keys"} == {k: v for k, v in before.items() if k != "evidence_keys"}
    assert outcome["evidence_keys"] == ["official_website-model", item["evidence_key"]]
    assert c.website.value == "https://acme.com" and c.website.url == AGGREGATOR


def test_a_different_address_on_the_page_adds_nothing():
    c = accepted("official_website", "https://acme.com")
    apply(c, "official_website", "https://acme-group.com/")
    assert site_items(c, "official_website") == [] and state(c, "official_website") == "weak"


# --- the headquarters ------------------------------------------------------------------------

@pytest.mark.parametrize("stated", [
    {"city": "Atlanta", "state": "GA"},
    {"city": "atlanta", "state": "Georgia", "country": "United States"},
    {"city": "Atlanta"},
])
def test_the_same_city_and_state_on_the_companys_page_supports_the_accepted_headquarters(stated):
    c = accepted("headquarters", {"city": "Atlanta", "state": "Georgia", "country": "United States"})
    assert state(c, "headquarters") == "weak"
    apply(c, "headquarters", stated)
    assert state(c, "headquarters") == "grounded_authoritative" and len(site_items(c, "headquarters")) == 1
    assert c.headquarters.value["city"] == "Atlanta" and c.headquarters.url == AGGREGATOR


@pytest.mark.parametrize("stated", [
    {"city": "Austin", "state": "TX"},            # another city
    {"city": "Atlanta", "state": "TX"},           # the same city name in another state
    {"state": "GA"},                              # no city
    "Atlanta, GA",                                # not a place the page gave in parts
])
def test_another_place_or_a_missing_city_adds_nothing(stated):
    c = accepted("headquarters", {"city": "Atlanta", "state": "Georgia", "country": "United States"})
    apply(c, "headquarters", stated)
    assert site_items(c, "headquarters") == [] and state(c, "headquarters") == "weak"


# --- what it never does ----------------------------------------------------------------------

def test_stating_it_twice_stores_it_once():
    c = accepted("official_website", "https://acme.com")
    for _ in range(3):
        apply(c, "official_website", "https://acme.com/")
    assert len(site_items(c, "official_website")) == 1
    assert c.research_outcomes["official_website"]["evidence_keys"].count(site_items(c, "official_website")[0]["evidence_key"]) == 1


def test_a_field_without_keys_reads_every_item_and_is_left_without_keys():
    c = accepted("official_website", "https://acme.com")
    del c.research_outcomes["official_website"]["evidence_keys"]
    apply(c, "official_website", "https://acme.com/")
    assert "evidence_keys" not in c.research_outcomes["official_website"]
    assert state(c, "official_website") == "grounded_authoritative"


@pytest.mark.parametrize("field,claim,stated", [
    ("services", ["Managed IT"], ["Managed IT", "Cloud"]),
    ("description", "Acme builds data platforms.", "Acme builds data platforms."),
])
def test_lists_and_free_text_are_not_given_a_first_party_source(field, claim, stated):
    c = accepted(field, claim)
    before = [dict(e) for e in c.research_evidence]
    apply(c, field, stated)
    assert c.research_evidence == before


def test_a_field_the_model_did_not_settle_is_filled_exactly_as_before():
    c = Company(domain="acme.com", name="Acme")
    assert apply(c, "official_website", "https://acme.com/") == {"official_website"}
    outcome = c.research_outcomes["official_website"]
    assert outcome["verification"] == "official_site_fetch"
    assert state(c, "official_website") == "page_confirmed"


def test_a_page_that_disagrees_never_overrides_or_demotes_what_the_model_accepted():
    c = accepted("headquarters", {"city": "Atlanta", "state": "Georgia", "country": "United States"})
    apply(c, "headquarters", {"city": "Austin", "state": "TX"})
    assert c.headquarters.value["city"] == "Atlanta"
    assert c.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
