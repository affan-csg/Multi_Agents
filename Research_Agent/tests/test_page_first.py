"""Page check before the model's word (RESEARCH_OPT_PAGE_FIRST), the official-website
rejection, and the per-stage repeat list. No network or model."""

from __future__ import annotations

import pytest

from csg import claim_matching, cost_controls, found_values, recovery
from csg.models import Company
from test_cost_controls import ABOUT, HQ, SENTENCE, clean, research_identity  # noqa: F401

DALLAS = "Northwind is headquartered in Dallas, United States."


def outcome(monkeypatch, *, on: bool, site_text: str | None):
    if on:
        monkeypatch.setenv(cost_controls.PAGE_FIRST, "true")
    company, asked, _configs = research_identity(monkeypatch, HQ, site_text=site_text)
    assert not recovery.holding()   # nothing is left held for the next company
    return company.research_outcomes.get("headquarters") or {}, asked, company


@pytest.mark.parametrize("on", [False, True])
def test_a_value_the_page_states_is_page_verified_only_with_the_check_first(monkeypatch, on):
    got, asked, _company = outcome(monkeypatch, on=on, site_text=SENTENCE)
    assert got["status"] == "accepted_and_mapped"
    assert got["verification"] == ("page_verified" if on else "model_reported")
    assert asked == 2               # this flag alone never changes what is asked
    assert found_values.support(_company)["headquarters"] is on   # only then is it labelled Verified


def test_a_value_no_page_states_is_still_kept_on_the_models_word(monkeypatch):
    got, _asked, company = outcome(monkeypatch, on=True, site_text="Northwind sells tea.")
    assert (got["status"], got["verification"]) == ("accepted_and_mapped", "model_reported")
    assert company.headquarters.value["city"] == "Austin"


def test_a_value_the_companys_page_contradicts_is_not_accepted(monkeypatch):
    got, _asked, company = outcome(monkeypatch, on=True, site_text=DALLAS)
    assert got.get("verification") != "model_reported"
    assert got.get("status") != "accepted_and_mapped"


def test_part_of_a_list_is_not_enough():
    units = ["Alpha", "Beta"]
    hit = (["Alpha"], "u", "p", None)
    assert not recovery._states_all(units, [hit])
    assert recovery._states_all(units, [hit, (["Beta"], "u", "p", None)])
    pair = [{"name": "Jo", "title": "CEO"}]
    assert not recovery._states_all(pair, [({"name": "Jo"}, "u", "p", None)])


def verdict(page_url: str, website: str):
    document = claim_matching.read_document(page_url, "<html><head><title>Northwind</title></head>"
                                                      "<body><h1>Northwind</h1></body></html>")
    subject = claim_matching.Subject(names=("Northwind",), domain="northwind.com", controlled=True)
    return claim_matching.match_website(document, subject, website)


def test_the_confirming_text_names_the_address_only_on_its_own_host():
    assert "https://northwind.com" in verdict("https://www.northwind.com/about", "https://northwind.com").passage
    assert "other.com" not in verdict(ABOUT, "https://other.com").passage


def test_a_stage_left_off_the_list_is_not_asked_again(monkeypatch):
    monkeypatch.setenv(cost_controls.REASK_STAGES, "profile, market")
    assert not cost_controls.reask_allowed("identity") and cost_controls.reask_allowed("market")
    _company, asked, _configs = research_identity(monkeypatch, HQ, site_text=None)
    assert asked == 1
    monkeypatch.delenv(cost_controls.REASK_STAGES)
    assert cost_controls.reask_allowed("identity")


def test_an_official_website_confirmed_on_its_own_page_is_accepted(monkeypatch):
    monkeypatch.setenv(cost_controls.PAGE_FIRST, "true")
    answer = {"official_website": "https://northwind.com", "official_website_source_url": ABOUT,
              "official_website_excerpt": "Northwind official website"}
    company, _asked, _configs = research_identity(monkeypatch, answer, site_text=SENTENCE)
    got = company.research_outcomes["official_website"]
    assert (got["status"], got["verification"]) == ("accepted_and_mapped", "page_verified")


@pytest.mark.parametrize("later_city, kept", [("Dallas", True), ("Austin", False)])
def test_a_contradiction_counts_only_against_the_value_that_was_checked(later_city, kept):
    company = Company(domain="northwind.com", name="Northwind", status="discovered")

    def candidate(city):
        return {"value": {"city": city, "state": "TX", "country": "United States"}, "source_url": ABOUT,
                "excerpt": f"Northwind is headquartered in {city}.", "reason": "no grounding",
                "reason_code": "grounding_unavailable", "stage": "identity", "verification": None}

    first = {"headquarters": candidate("Austin")["value"], "headquarters_source_url": ABOUT,
             "headquarters_excerpt": "Northwind is headquartered in Austin."}
    recovery.hold_model_reported(True)
    try:
        recovery.registry(company)["headquarters"] = candidate("Austin")
        recovery.accept_model_reported(company, first, ["headquarters"])
        # A later answer's candidate replaces it, and the page contradicts that one.
        recovery.registry(company)["headquarters"] = {
            **candidate(later_city), "verification": {"result": claim_matching.CONTRADICTED}}
        assert recovery.release_model_reported(company) == (["headquarters"] if kept else [])
    finally:
        recovery.hold_model_reported(False)
