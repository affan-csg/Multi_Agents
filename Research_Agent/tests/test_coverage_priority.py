"""Which missing facts the one follow-up search asks about, within its fixed limit of fields.

Office locations, open roles and the parent company are asked about ahead of the finance details, so a company
missing many facts still gets them looked for. Offline; nothing is searched and every name is made up."""

from __future__ import annotations

from datetime import date

import pytest

from csg import coverage, research_fields
from csg.discovery import research
from csg.models import Company

TODAY = date(2026, 12, 10)
PRIORITY = ("operating_locations", "open_roles", "parent_company")
FINANCE = ("revenue", "arr", "total_funding", "funding_rounds", "investors", "valuation")


def company(**outcomes) -> Company:
    return Company(domain="acme.com", name="Acme", research_outcomes=dict(outcomes))


def accepted(value="x"):
    return {"status": "accepted_and_mapped", "value": value, "source_url": "https://acme.com/about"}


def not_found():
    return {"status": "searched_but_not_found"}


def every_field(status_for) -> dict:
    names = dict.fromkeys((*coverage._VALUABLE, *coverage._ALSO_ASK, "funding", *research_fields.DEPTH_FIELD_NAMES))
    return {name: status_for(name) for name in names}


def asked(target: Company, site_status: str = "") -> tuple[str, ...]:
    return coverage.plan(target, site_status=site_status, today=TODAY, part="business").fields


def test_the_limit_on_fields_is_unchanged():
    assert coverage.MAX_FIELDS == 16


def test_the_prioritised_fields_are_real_fields_the_follow_up_can_return():
    for name in PRIORITY:
        assert name in research_fields.DEPTH_FIELD_NAMES
        assert research_fields.question_for(name)
    prompt = research._render_gap_prompt("acme.com", "Acme", PRIORITY, "")
    for name in PRIORITY:
        assert f'"{name}"' in prompt


def test_with_every_field_missing_the_prioritised_ones_are_within_the_limit():
    target = company(_metrics={"stages": 4}, **every_field(lambda name: {"status": "not_returned"}))
    fields = asked(target)
    assert len(fields) == coverage.MAX_FIELDS
    assert set(PRIORITY) <= set(fields)


def test_after_a_normal_first_pass_locations_roles_and_owner_come_before_finance():
    """The case seen in an offline run: the basics were found and everything else was searched without an answer.
    Before this change, office locations, open roles and the parent company were all left out of the 16."""
    found = {"headquarters", "employee_range", "description", "services", "industry", "official_website"}
    target = company(_metrics={"stages": 4},
                     **every_field(lambda name: accepted() if name in found else not_found()))
    fields = asked(target)
    assert len(fields) == coverage.MAX_FIELDS
    assert set(PRIORITY) <= set(fields)
    last_priority = max(fields.index(name) for name in PRIORITY)
    assert all(fields.index(name) > last_priority for name in FINANCE if name in fields)
    assert not found & set(fields)                                  # what was found is never asked again


def test_a_blocked_website_still_leaves_room_for_them():
    target = company(_metrics={"stages": 4}, **every_field(lambda name: not_found()))
    fields = asked(target, site_status="challenged")
    assert fields[:3] == ("description", "services", "headquarters")    # what the site would have said, first
    assert set(PRIORITY) <= set(fields) and len(fields) <= coverage.MAX_FIELDS


def test_a_parent_company_searched_without_an_answer_gets_a_second_try():
    """It used to be asked again only if the first search returned nothing at all for it."""
    target = company(**{name: accepted() for name in (*coverage._VALUABLE, *coverage._ALSO_ASK)
                        if name != "parent_company"}, parent_company=not_found())
    assert asked(target) == ("parent_company",)


@pytest.mark.parametrize("status", ["accepted_and_mapped", "carried_forward", research_fields.NOT_APPLICABLE])
def test_verified_or_not_applicable_answers_are_never_searched_again(status):
    outcome = {"status": status, "value": "x"}
    target = company(_metrics={"stages": 4},
                     **every_field(lambda name: outcome if name in PRIORITY else not_found()))
    fields = asked(target)
    assert not set(PRIORITY) & set(fields)
    assert len(fields) == coverage.MAX_FIELDS


def test_the_question_block_asks_each_prioritised_field_on_its_own_line():
    target = company(_metrics={"stages": 4}, **every_field(lambda name: not_found()))
    chosen = coverage.plan(target, today=TODAY, part="business")
    block = coverage.question_block(target, chosen)
    for name in PRIORITY:
        question = research_fields.question_for(name).replace("this company", "Acme").replace("the company", "Acme")
        assert f"- {question}" in block
