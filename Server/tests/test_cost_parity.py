"""The Gemini cost/token module and the model guard are each copied into both
agents (they must not import each other) and must stay byte-identical, so the
billing formula and the one-model rule can never drift between Research and
Outreach. These fail the moment the two copies diverge.
(Needs both packages installed.)
"""

from __future__ import annotations

import inspect

import pytest

pytest.importorskip("csg")
pytest.importorskip("outreach")

from csg import cost as research_cost  # noqa: E402
from outreach import cost as outreach_cost  # noqa: E402
from csg import model_guard as research_guard  # noqa: E402
from outreach import model_guard as outreach_guard  # noqa: E402


def test_the_guard_that_keeps_tests_off_live_databases_is_the_same_in_both_agents():
    from csg import live_guard as ours
    from outreach import live_guard as theirs

    assert inspect.getsource(ours) == inspect.getsource(theirs)


def test_cost_modules_are_byte_identical():
    research_src = inspect.getsource(research_cost)
    outreach_src = inspect.getsource(outreach_cost)
    assert research_src == outreach_src, (
        "csg/cost.py and outreach/cost.py have drifted; the billing formula must "
        "stay identical. Re-copy one onto the other."
    )


@pytest.mark.parametrize("module", ["usage_insights", "usage_export"])
def test_usage_page_calculations_are_byte_identical(module):
    """The usage page adds both agents' figures together, so both must count and price a request alike."""
    from importlib import import_module

    ours, theirs = (inspect.getsource(import_module(f"{package}.{module}")) for package in ("csg", "outreach"))
    assert ours == theirs, f"csg/{module}.py and outreach/{module}.py have drifted; re-copy one onto the other."


def test_both_expose_the_same_surface():
    for name in ("extract_tokens", "estimate_cost", "load_pricing", "pricing_version",
                 "TokenCounts", "reset_pricing_cache", "grounding_rates",
                 "grounding_cost", "grounding_cost_by_month"):
        assert hasattr(research_cost, name) and hasattr(outreach_cost, name), name


def test_model_guard_is_byte_identical():
    assert inspect.getsource(research_guard) == inspect.getsource(outreach_guard), (
        "csg/model_guard.py and outreach/model_guard.py have drifted; the one-model "
        "rule must stay identical. Re-copy one onto the other."
    )


def test_both_agents_enforce_the_same_single_model():
    assert research_guard.GEMINI_MODEL == outreach_guard.GEMINI_MODEL == "gemini-3.8-flash"
    assert research_guard.ALLOWED_MODELS == outreach_guard.ALLOWED_MODELS


def test_both_wheels_ship_the_price_list():
    """The production image installs non-editable: without force-include every
    cost estimate there would silently be empty."""
    from pathlib import Path

    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for agent, package in (("Research_Agent", "csg"), ("Outreach_Agent", "outreach")):
        text = (root / agent / "pyproject.toml").read_text(encoding="utf-8")
        assert f'"config/pricing.yaml" = "{package}/config/pricing.yaml"' in text


def test_usage_insights_are_byte_identical():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    research = root / "Research_Agent" / "src" / "csg" / "usage_insights.py"
    outreach = root / "Outreach_Agent" / "src" / "outreach" / "usage_insights.py"
    assert research.read_bytes() == outreach.read_bytes()
