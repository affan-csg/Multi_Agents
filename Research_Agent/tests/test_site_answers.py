"""Products, customers and partners the company's own site gave are not searched for again
(RESEARCH_V2_KEEP_SITE_ANSWERS). No network, no model."""

from __future__ import annotations

import pytest

from csg import recovery, site_answers
from csg.evidence_strength import SUPPORTED_CLASSES, accepted_field_strength

from test_pipeline_v2 import ABOUT, environment, field, page, run  # noqa: F401

# As menus and tiles print them: the ordinary page check wants a sentence, a search result does not.
PRODUCTS = "Explore Planner PLAN YOUR WEEK Explore Dispatch SEND CREWS OUT"
PARTNERS = "Northwind has announced a technology partnership with Contoso Cloud."
NEWS = "https://northwind.com/news"
SERVICES = "Northwind offers onboarding and training services."


def answer(name, value, line, url=ABOUT):
    return {name: value, f"{name}_source_url": url, f"{name}_excerpt": line}


GOOD = answer("products", ["Planner", "Dispatch"], PRODUCTS)
PARTNER = answer("partnerships", ["Contoso Cloud (technology partnership)"], PARTNERS)


def asked(call):
    return call["prompt"].split("Research and return ONLY these fields:")[1].split("\n")[0]


def supported(company, name):
    return accepted_field_strength(company.model_dump(mode="json"), name) in SUPPORTED_CLASSES


def on(monkeypatch):
    monkeypatch.setenv(site_answers.SWITCH, "true")


def test_off_by_default_they_are_searched_for_again(monkeypatch):
    company, calls = run(monkeypatch, extraction={**GOOD, **PARTNER, "partnerships_source_url": NEWS},
                         documents=[page(PRODUCTS), page(PARTNERS, NEWS)])
    assert "products" in asked(calls[1]) and "partnerships" in asked(calls[1])
    assert "from_site" not in company.research_outcomes["_v2"]
    assert not supported(company, "products")


def test_what_the_page_proves_is_accepted_and_not_searched_for(monkeypatch):
    on(monkeypatch)
    company, calls = run(monkeypatch, extraction=GOOD, documents=[page(PRODUCTS)])
    assert "products" not in asked(calls[1]) and "customers" in asked(calls[1])
    assert company.research_outcomes["_v2"]["from_site"] == ["products"]
    assert field(company, "products")["value"] == ["Planner", "Dispatch"]
    assert supported(company, "products") and field(company, "products").get("verification") != "model_reported"
    (item,) = [e for e in company.research_evidence if e.get("field") == "products"]
    assert item["source_url"] == ABOUT and item["source_text"] == "page_opened" and "search_provider" not in item


@pytest.mark.parametrize("extraction, text", [
    (answer("products", ["Northwind Orbit"], "Northwind Orbit"), PRODUCTS),                      # not on the page
    (answer("products", ["Planner"], PRODUCTS, "https://northwind.com/other"), PRODUCTS),  # no such page
    (answer("products", ["Planner", "Orbit"], PRODUCTS), PRODUCTS),                               # one of them is not
    ({}, PRODUCTS)])
def test_what_it_does_not_prove_is_searched_for_and_left_as_it_was(monkeypatch, extraction, text):
    with monkeypatch.context() as off:
        before, _calls = run(off, extraction=extraction, documents=[page(text)])
    on(monkeypatch)
    company, calls = run(monkeypatch, extraction=extraction, documents=[page(text)])
    assert "products" in asked(calls[1]) and company.research_outcomes["_v2"]["from_site"] == []
    keep = lambda c: {k: v for k, v in field(c, "products").items() if not k.endswith("_at") and k != "candidate"
                      and k != "model_reported"}
    assert keep(company) == keep(before) and supported(company, "products") == supported(before, "products")


def test_partners_the_page_states_are_kept_as_reported_and_never_called_verified(monkeypatch):
    on(monkeypatch)
    company, calls = run(monkeypatch, extraction=PARTNER, documents=[page(PARTNERS)])
    assert "partnerships" not in asked(calls[1])
    outcome = field(company, "partnerships")
    assert outcome["value"] == ["Contoso Cloud (technology partnership)"] and outcome["verification"] == "model_reported"
    assert not supported(company, "partnerships")


def test_partners_whose_sentence_is_not_on_the_page_are_searched_for(monkeypatch):
    on(monkeypatch)
    _company, calls = run(monkeypatch, extraction=PARTNER, documents=[page(PRODUCTS)])
    assert "partnerships" in asked(calls[1])


def test_services_and_everything_scoring_reads_are_still_searched_for(monkeypatch):
    on(monkeypatch)
    given = {**answer("services", "onboarding and training services", SERVICES),
             **answer("funding", "$20M", "Northwind raised a lot."), **GOOD}
    _company, calls = run(monkeypatch, extraction=given, documents=[page(f"{SERVICES} {PRODUCTS}")])
    assert all(name in asked(calls[1]) for name in ("services", "funding", "employee_range", "headquarters"))
    assert not {*site_answers.PROVED, *site_answers.REPORTED} & {
        "employee_range", "headquarters", "funding", "revenue", "industry", "description", "hiring_service_fit", "leadership"}


def test_a_fault_costs_nothing(monkeypatch, capsys):
    on(monkeypatch)
    monkeypatch.setattr(site_answers, "_proved", lambda *_a: 1 / 0)
    company, calls = run(monkeypatch, extraction=GOOD, documents=[page(PRODUCTS)])
    assert "products" in asked(calls[1]) and "were not judged" in capsys.readouterr().out
    assert not recovery.holding() and field(company, "products")
