"""A research_evidence item whose "claim" is a bare value, not an object, must not end the stage."""

from __future__ import annotations

from csg.discovery import research

URL = "https://example.com/about"


def rejections(claim, segment):
    data = {"research_evidence": [{"field": "employee_count", "claim": claim, "source_url": URL}]}
    return research._grounding_rejections(data, {URL: URL}, {URL: [segment]})


def test_a_bare_number_the_text_states_as_people_is_supported():
    assert "employee_count" not in rejections(74, "Example has 74 employees.")


def test_a_bare_number_that_is_money_is_still_refused():
    assert "employee_count" in rejections(74, "Example reached $74 million in revenue.")


def test_a_bare_number_the_text_does_not_state_is_refused():
    assert "employee_count" in rejections(74, "Example has 12 employees.")
