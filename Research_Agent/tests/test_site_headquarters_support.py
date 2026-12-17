"""The company's own pages can confirm a headquarters the research already accepted, in more shapes.

Shapes read: a sentence (About page, careers FAQ, press boilerplate), a labelled address on a contact page or in
a footer, a map marker, one Organization address in structured data, location metadata. Only an accepted value is
ever checked; nothing accepted is changed, a different place is never written over it, and a page that states
another place as THE headquarters adds nothing and is recorded. Pages and companies here are invented, shaped
like the real pages the shapes came from.
"""

from __future__ import annotations

import json

import pytest

from csg import evidence_strength as es
from csg.discovery import site_extractors as se, site_profile
from csg.discovery.site_profile import FetchedPage
from csg.models import Company, ProvenanceValue

NOW = "2026-12-17T12:00:00+00:00"
AGGREGATOR = "https://some-aggregator.example/acme"
NAMES = ("Acme", "acme")


def accepted(city="Chicago", state="Illinois", **extra) -> Company:
    claim = {"city": city, "state": state, "country": "United States", **extra}
    value = ProvenanceValue(value=claim, source="gemini", url=AGGREGATOR, method="reported", confidence="low")
    c = Company(domain="acme.com", name="Acme", headquarters=value)
    c.research_evidence = [{"evidence_key": "hq-model", "field": "headquarters", "claim": {"headquarters": claim},
                            "source_url": AGGREGATOR, "source_tier": 4, "confidence": "low",
                            "evidence_type": "direct", "grounded_statement": "x"}]
    c.research_outcomes["headquarters"] = {"status": "accepted_and_mapped", "criterion": "x", "evidence_keys": ["hq-model"]}
    return c


def page(path: str, html: str) -> FetchedPage:
    return FetchedPage(url=f"https://acme.com{path}", status=200, body=f"<html><body>{html}</body></html>")


def check(c: Company, *pages: FetchedPage):
    return site_profile._confirm_headquarters(c, list(pages))


def strength(c: Company) -> str:
    return es.accepted_field_strength(c.model_dump(mode="json"), "headquarters")


# --- the shapes that support the accepted value ---------------------------------------------------

@pytest.mark.parametrize("html", [
    "<p>Acme is headquartered in Chicago, with offices in Indianapolis, Sydney and Dublin.</p>",
    "<p>With our headquarters in Chicago and offices across Latin America, Europe and APAC, we are built to support you.</p>",
    "<h3>Where is Acme headquartered?</h3><p>Our HQ is in Chicago with hubs in Austin and Toronto.</p>",
    "<p>Headquartered in Chicago with offices around the world, Acme works with over 1,900 businesses.</p>",
    "<p>Acme's Chicago, IL headquarters is right in the heart of the Loop.</p>",
    "<p>We are proudly headquartered in Chicago, Illinois.</p>",
    "<div>Acme HQ</div><div>120 N Racine Ave. Suite 100 Chicago, IL 60607</div>",
    "<div>Corporate Headquarters</div><div>1 North Dearborn Street, 5th floor Chicago, IL 60602 United States</div>",
    "<footer><div>US (North America HQ)</div><div>Acme 28 Liberty Street, Chicago, IL 60601</div></footer>",
    "<p>Chicago HQ</p>",
    "<footer><div>Acme HQ</div><div>1100 Wilson Blvd,</div><div>Ste 2100</div><div>Chicago, IL 60601</div><div>©2026 Acme, Inc.</div></footer>",
])
def test_a_statement_of_the_headquarters_names_the_accepted_city(html):
    c = accepted()
    fact, info = check(c, page("/about", html))
    assert info["status"] == "supported", info
    assert fact.value == c.headquarters.value                    # the accepted value itself, never a new one
    assert fact.url == "https://acme.com/about" and fact.excerpt


def test_it_becomes_a_first_party_source_through_the_ordinary_path():
    c = accepted()
    assert strength(c) == "weak"
    fact, _ = check(c, page("/about", "<p>Acme is headquartered in Chicago.</p>"))
    site_profile._apply_facts(c, [fact], retrieved_at=NOW)
    assert strength(c) == "grounded_authoritative"
    [item] = [e for e in c.research_evidence if e.get("verification_method") == "official_site_fetch"]
    assert item["source_tier"] == 1 and item["source_url"] == "https://acme.com/about"
    assert item["extraction"] == "stated_headquarters:prose:state_not_stated"       # says what the page did not state
    assert c.headquarters.value["state"] == "Illinois" and c.headquarters.url == AGGREGATOR
    assert c.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"


def test_structured_data_and_location_metadata_support_it():
    ld = json.dumps({"@type": "Organization", "name": "Acme",
                     "address": {"@type": "PostalAddress", "addressLocality": "Chicago", "addressRegion": "IL"}})
    fact, info = check(accepted(), page("/", f'<script type="application/ld+json">{ld}</script>'))
    assert info["status"] == "supported" and fact.url == "https://acme.com/"
    meta = '<meta property="business:contact_data:locality" content="Chicago"><meta property="business:contact_data:region" content="IL">'
    assert check(accepted(), FetchedPage("https://acme.com/", 200, f"<html><head>{meta}</head></html>"))[1]["status"] == "supported"
    nested = json.dumps({"@type": "Organization", "location": {"@type": "Place", "address": "1 Main St, Chicago, IL 60601"}})
    assert check(accepted(), page("/", f'<script type="application/ld+json">{nested}</script>'))[1]["status"] == "supported"


def test_several_addresses_in_structured_data_are_branches_not_a_headquarters():
    ld = json.dumps({"@type": "Organization", "address": [
        {"addressLocality": "Chicago", "addressRegion": "IL"}, {"addressLocality": "Austin", "addressRegion": "TX"}]})
    assert check(accepted(), page("/", f'<script type="application/ld+json">{ld}</script>'))[1]["status"] == "not_stated"


def test_an_abbreviation_and_a_city_alias_agree():
    c = accepted("New York", "NY")
    assert check(c, page("/about", "<p>Our HQ is in New York City with hubs in Austin.</p>"))[1]["status"] == "supported"
    c = accepted("Ann Arbor", "Mich.")
    assert check(c, page("/contact", "<div>Acme HQ</div><div>650 Avis Drive Ann Arbor ,  MI   48108 United States</div>"))[1]["status"] == "supported"


# --- what it never accepts --------------------------------------------------------------------------

@pytest.mark.parametrize("html", [
    "<p>Acme is headquartered in Austin, TX.</p>",                              # another city
    "<p>Acme is headquartered in Chicago, Georgia.</p>",                        # the same name in another state
    "<p>We are headquartered in the United States.</p>",                        # no city
    "<p>Acme is based in Chicago and has offices in Austin.</p>",               # "based in" is not a headquarters
    "<p>CHICAGO - Acme, the platform for teams, today announced a new product.</p>",   # a press-release dateline
    "<p>Our partner Globex, headquartered in Chicago, helps retailers.</p>",    # somebody else's headquarters
    "<p>Globex is headquartered in Chicago, IL.</p>",                           # a customer, not the company
    "<p>This role is based in Chicago and expected to visit the office.</p>",   # a job's location
    "<p>The latest from the Acme headquarters about events in Chicago.</p>",    # a figure of speech
    "<div>Northern European Headquarters</div><div>Phone: +44 118 903 8903</div>",
    "<div>Regional Headquarters</div><div>5 Bay St Austin, TX 78701</div>",     # a regional office
])
def test_these_statements_do_not_support_it(html):
    fact, info = check(accepted(), page("/about", html))
    assert fact is None and info["status"] != "supported", info


def test_a_statement_without_the_company_as_its_subject_is_not_read():
    html = "<p>US federal agencies on public safety, headquartered in Chicago, IL.</p>"
    assert check(accepted(), page("/partners", html))[1]["status"] == "not_stated"


def test_pages_that_state_another_place_as_the_headquarters_add_nothing_and_are_recorded():
    c = accepted("Hanover", "MD")
    fact, info = check(
        c,
        page("/", "<p>Acme is the leader in industrial security. Privately held and headquartered in Washington, DC, with a global presence.</p>"),
        page("/about", "<p>Acme opens its new global headquarters in Hanover, MD, with training facilities.</p>"))
    assert fact is None and info["status"] == "conflict"
    assert info["supporting"] == 1 and info["statements"][0]["places"] == [{"city": "Washington", "state": "DC"}]
    assert c.headquarters.value["city"] == "Hanover"                               # never replaced


def test_a_legal_address_in_another_country_is_a_disagreement_not_support():
    c = accepted("New York", "New York")
    fact, info = check(c, page("/privacy", "<p>Acme Inc, whose headquarters are located on 9 rue des Colonnes, 75002 Paris, France.</p>"))
    assert fact is None and info["status"] == "conflict"
    assert info["statements"][0]["places"] == [{"city": "Paris", "state": ""}]


def test_two_headquarters_named_together_support_either():
    c = accepted("New York", "NY")
    page_ = page("/company", "<p>Headquartered in New York and Brussels, Acme makes data easy to find.</p>"
                              "<footer><div>Belgium (Global HQ)</div><div>Acme Belgium BV Picardstraat 11, 1000 Brussels</div></footer>")
    assert check(c, page_)[1]["status"] == "supported"
    assert check(accepted("Brussels", ""), page_)[1]["status"] == "supported"


# --- only an accepted value is checked ------------------------------------------------------------------

def test_nothing_is_checked_when_no_headquarters_was_accepted():
    c = Company(domain="acme.com", name="Acme")
    assert check(c, page("/about", "<p>Acme is headquartered in Chicago.</p>")) == (None, {})
    c = accepted()
    c.research_outcomes["headquarters"] = {"status": "found_but_rejected", "reason": "x"}
    assert check(c, page("/about", "<p>Acme is headquartered in Chicago.</p>")) == (None, {})


def test_the_check_is_recorded_beside_the_site_profile_and_a_conflict_adds_no_fact():
    c = accepted("Hanover", "MD")
    meta: dict = {}
    facts = site_profile._with_headquarters_check(
        c, [page("/", "<p>Acme is headquartered in Washington, DC, with a global presence.</p>")], [], meta)
    assert facts == [] and meta["headquarters_check"]["status"] == "conflict"
    facts = site_profile._with_headquarters_check(
        accepted(), [page("/about", "<p>Acme is headquartered in Chicago.</p>")], [], meta)
    assert len(facts) == 1 and meta["headquarters_check"]["status"] == "supported"


def test_the_footer_is_read_only_for_headquarters_statements():
    html = "<footer><div>Acme HQ</div><div>1 Main St Chicago, IL 60601</div></footer>"
    assert se.headquarters_statement(html, NAMES) is None                      # the older reading ignores it
    [found] = se.hq_statements(html, NAMES)
    assert found.city.endswith("Chicago") and found.state == "IL"          # a street may run into the city: matched as a suffix
    assert [b.text for b in se.text_blocks(html)] == []                        # people are never read from a footer
