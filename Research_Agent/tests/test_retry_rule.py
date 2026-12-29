"""The optional narrower "search again" instruction: off by default, one line when on."""

from __future__ import annotations

import pytest

from csg import cost_controls
from csg.discovery import research

FIELDS = ("headquarters", "revenue", "technology_stack")
LINE = "- If your initial search for a field returns no results"


@pytest.fixture(autouse=True)
def _off(monkeypatch):
    monkeypatch.delenv(cost_controls.RETRY_KEY_FIELDS, raising=False)


def render() -> str:
    return research._render_gap_prompt("example.com", "Example", FIELDS, "")


def test_off_by_default_the_instruction_is_unchanged():
    assert render().count(LINE) == 1


def test_on_only_that_line_changes(monkeypatch):
    before = render().splitlines()
    monkeypatch.setenv(cost_controls.RETRY_KEY_FIELDS, "true")
    after = render().splitlines()
    assert len(before) == len(after)
    changed = [(a, b) for a, b in zip(before, after) if a != b]
    assert len(changed) == 1 and changed[0][0].startswith(LINE)
    assert changed[0][1].startswith("- Only for headquarters, employee_count")


def test_scoring_inputs_keep_their_second_search():
    from csg.discovery import pipeline_v2

    needed = set(pipeline_v2.CRITICAL_FIELDS) | {"leadership", "hiring_service_fit", "total_funding"}
    assert needed <= set(cost_controls.KEY_FIELDS)
