"""State parsing, stored-location reading and run scope. Pure and offline."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from csg import geo_scope
from csg.config import load_config
from csg.geo_scope import Location, RunScope, normalize_state, region_key, row_location, run_scope


@pytest.mark.parametrize("raw, code", [
    ("GA", "GA"), ("ga", "GA"), ("Ga.", "GA"), ("Georgia", "GA"), ("GEORGIA", "GA"),
    ("State of Georgia", "GA"), ("Atlanta, GA", "GA"), ("Atlanta, Georgia", "GA"),
    ("Georgia, USA", "GA"), ("Atlanta, GA, United States", "GA"), ("Atlanta, GA 30303", "GA"),
    ("Washington", "WA"), ("Washington, D.C.", "DC"), ("Washington DC", "DC"), ("DC", "DC"),
    ("New York", "NY"), ("North  Carolina", "NC"), ("west virginia", "WV"),
])
def test_us_states_are_recognised_in_every_common_spelling(raw, code):
    assert normalize_state(raw) == code


@pytest.mark.parametrize("raw", [None, "", "   ", "Atlanta", "Ontario", "England", "Greater Atlanta Area",
                                 "XX", "Georgia (country)", "Metro", 42])
def test_anything_else_is_not_a_state(raw):
    assert normalize_state(raw) is None


def test_every_state_name_and_code_round_trips():
    assert len(geo_scope.US_STATES) == 51          # 50 states and DC
    for code, name in geo_scope.US_STATES.items():
        assert normalize_state(code) == code and normalize_state(name) == code


def test_region_key_is_case_and_space_insensitive():
    assert region_key("  East   Coast ") == region_key("east coast") == "east coast"
    assert region_key(None) == "" and region_key("") == ""


def _row(**kw):
    return {"domain": "x.com", **kw}


def test_location_reads_hq_state_first_then_the_headquarters_envelope():
    assert row_location(_row(hq_state="Georgia")) == Location("state", "GA", "")
    envelope = {"value": {"city": "Austin", "state": "TX", "country": "USA"}, "source": "s"}
    assert row_location(_row(headquarters=envelope)) == Location("state", "TX", "")
    assert row_location(_row(hq_state="GA", headquarters=envelope)).state == "GA"


def test_a_stated_foreign_country_beats_any_state_text():
    envelope = {"value": {"state": "Ontario", "country": "Canada"}, "source": "s"}
    assert row_location(_row(hq_state="Ontario", headquarters=envelope)).kind == "elsewhere"
    odd = {"value": {"state": "GA", "country": "Georgia (country)"}, "source": "s"}
    assert row_location(_row(hq_state="GA", headquarters=odd)).kind == "elsewhere"


def test_no_usable_state_is_unlocated_and_keeps_the_search_region_apart():
    assert row_location(_row(region="GA")) == Location("unlocated", None, "ga")
    assert row_location(_row(region="East Coast", hq_state="Ontario")).kind == "unlocated"
    assert row_location(_row(headquarters={"value": "Atlanta"})).kind == "unlocated"
    assert row_location(_row()) == Location("unlocated", None, "")


def test_a_region_never_makes_a_company_located():
    # Found by a Georgia search: that is where Gemini looked, not where it is.
    assert row_location(_row(region="GA")).state is None


# -- run scope ------------------------------------------------------------------

def _cfg(**regions):
    return SimpleNamespace(
        resolve_region=lambda r: next((k for k in regions if k.lower() == (r or "").lower()), r or "GA"),
        region_states=lambda r: set(regions.get(r, ())),
    )


def test_configured_region_covers_its_configured_states():
    scope = run_scope(_cfg(**{"East Coast": {"NY", "FL"}}), "east coast")
    assert scope == RunScope("East Coast", "east coast", frozenset({"NY", "FL"}))


def test_unconfigured_region_that_is_one_state_covers_it():
    assert run_scope(_cfg(), "TX").states == {"TX"}
    assert run_scope(_cfg(), "Texas").states == {"TX"}


def test_unconfigured_region_that_is_not_a_state_covers_no_state():
    scope = run_scope(_cfg(), "Austin Metro")
    assert scope.states == frozenset() and scope.key == "austin metro"


def test_a_config_without_region_helpers_still_resolves_a_state():
    assert run_scope(SimpleNamespace(), "GA").states == {"GA"}


def test_scope_covers_by_state_and_same_search_only_for_unlocated():
    scope = run_scope(_cfg(GA={"GA"}), "GA")
    assert scope.covers(Location("state", "GA", "midwest")) and not scope.covers(Location("state", "TX", "ga"))
    assert not scope.covers(Location("unlocated", None, "ga")) and not scope.covers(Location("elsewhere"))
    assert scope.same_search(Location("unlocated", None, "ga"))
    assert not scope.same_search(Location("unlocated", None, "midwest"))
    assert not scope.same_search(Location("unlocated", None, ""))
    assert not scope.same_search(Location("state", "GA", "ga"))
    assert not run_scope(_cfg(), "").same_search(Location("unlocated", None, ""))


# -- the real configuration -------------------------------------------------------

def test_configured_regions_are_real_states_and_do_not_overlap():
    cfg = load_config()
    seen: dict[str, str] = {}
    for key in cfg.regions:
        states = cfg.region_states(key)
        assert states, f"region {key!r} covers no state"
        for code in states:
            assert code in geo_scope.US_STATES, f"{key}: {code} is not a US state code"
            assert code not in seen, f"{code} is in both {seen[code]!r} and {key!r}"
            seen[code] = key
        assert run_scope(cfg, key).states == frozenset(states)


def test_georgia_is_its_own_region_and_not_part_of_the_east_coast():
    cfg = load_config()
    assert run_scope(cfg, "GA").states == {"GA"}
    assert "GA" not in run_scope(cfg, "East Coast").states
