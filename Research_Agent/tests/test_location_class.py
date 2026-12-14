"""A job that lists US and foreign places is US presence, never "foreign only".

Scoring reads a posting's location in three places: the "no US presence" disqualification
(`disqualify`, every job foreign), the geography points (`_states`, "US presence detected"), and the
delivery bucket. A listing of several places ("Austin, TX; Toronto, Canada", "Canada or US") used to be
judged by whichever foreign word it held first, so one Canadian office made a US job "foreign". Each place
is now read on its own. The formulas, the weights and the rules are untouched; only what a listing says
about where it is has changed. A place that cannot be read (a bare city, "Remote", a code that could be a
state or a country) is never US presence.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from csg.config import load_config
from csg.models import Company, JobPosting
from csg.scoring import _location_class, _states, disqualify, evaluate

NOW = datetime(2026, 9, 8)


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def req(location, i=1, title="Software Engineer"):
    return JobPosting(domain="acme.com", ats_provider="greenhouse", external_id=f"r{i}", title=title,
                      location=location, posted_at=NOW - timedelta(days=30), description="")


def company():
    return Company(domain="acme.com", name="Acme Data Systems", employee_count=400)


@pytest.mark.parametrize("location", [
    "Austin, TX", "Austin, TX, United States", "United States", "Remote - US", "USA", "New York, NY",
    "Dallas, TX / Atlanta, GA",
])
def test_a_us_only_location_is_us(location):
    assert _location_class(location) == "us"


@pytest.mark.parametrize("location", [
    "London, United Kingdom", "Toronto, Canada", "Berlin, Germany", "Bangalore, India", "Brazil", "India",
    "Lisbon, Portugal; Toronto, Canada", "Canada / Mexico", "Dublin, Ireland or London, England",
])
def test_a_foreign_only_location_stays_foreign(location):
    assert _location_class(location) == "foreign"


@pytest.mark.parametrize("location", [
    "Austin, TX; Toronto, Canada",                       # two places, a US one and a foreign one
    "Austin, TX, United States; Toronto, Canada",        # what structured data with two places now stores
    "Toronto, Canada; Austin, TX",                       # the order makes no difference
    "Canada or US", "US / Canada", "Remote - US | Remote - Canada",
    "Canada, United States",                             # one place names both countries
    "London, UK; Dallas, TX; Berlin, Germany",
    "Lisbon, Portugal + New York, NY",
])
def test_a_listing_with_a_us_place_and_a_foreign_place_is_us(location):
    assert _location_class(location) == "us"


@pytest.mark.parametrize("location", [
    None, "", "Remote", "Hybrid", "Vietnam", "Georgia", "Austin", "Americas", "Worldwide", "Remote; Hybrid",
])
def test_an_ambiguous_or_missing_location_is_unknown_and_never_us(location):
    assert _location_class(location) == "unknown"


@pytest.mark.parametrize("location", ["Bangalore, IN", "Berlin, DE", "Austin, TX, Canada", "Remote; Toronto, Canada"])
def test_a_code_beside_a_foreign_place_is_not_taken_as_us(location):
    # "IN" and "DE" are also US state codes; beside a foreign word the place is not read as US
    assert _location_class(location) == "foreign"


def test_unknown_places_do_not_hide_a_us_place_or_make_the_rest_foreign():
    assert _location_class("Remote; Austin, TX") == "us"
    assert _location_class("Vietnam; Toronto, Canada") == "foreign"
    assert _location_class("Vietnam; Remote") == "unknown"


# --- the disqualification and the geography points --------------------------------------------------

def test_every_job_foreign_still_disqualifies(cfg):
    reqs = [req("London, United Kingdom", 1), req("Berlin, Germany", 2), req("Brazil; India", 3)]
    assert "no US presence" in disqualify(cfg, company(), reqs)


def test_jobs_that_each_list_a_us_and_a_foreign_place_do_not_disqualify(cfg):
    reqs = [req("Austin, TX; Toronto, Canada", 1), req("Canada or US", 2)]
    assert disqualify(cfg, company(), reqs) is None


def test_one_job_with_a_us_place_among_foreign_jobs_does_not_disqualify(cfg):
    reqs = [req("London, United Kingdom", 1), req("Dallas, TX; Dublin, Ireland", 2)]
    assert disqualify(cfg, company(), reqs) is None


def test_unreadable_locations_never_disqualify_and_never_count_as_us(cfg):
    reqs = [req("Remote", 1), req("Vietnam", 2), req(None, 3)]
    assert disqualify(cfg, company(), reqs) is None
    assert _states(reqs) == set()


def test_every_state_a_listing_names_is_counted_wherever_it_sits():
    reqs = [req("Austin, TX; Denver, CO", 1), req("Atlanta, GA or Dallas, TX", 2), req("Toronto, Canada", 3)]
    assert _states(reqs) == {"TX", "CO", "GA"}
    assert _states([req("Austin, TX", 1)]) == {"TX"}            # a single place reads exactly as before
    assert _states([req("Dallas, TX / Atlanta, GA", 1)]) == {"TX", "GA"}


def test_a_listing_with_a_us_and_a_foreign_place_scores_like_the_us_place_alone(cfg):
    """The geography points follow the states a job names; a foreign place beside them adds nothing and
    removes nothing. Same formulas, same weights."""
    alone = evaluate(cfg, company(), [req("Austin, TX", i, "Data Engineer") for i in range(3)], NOW)
    mixed = evaluate(cfg, company(), [req("Austin, TX; Toronto, Canada", i, "Data Engineer") for i in range(3)], NOW)
    assert not mixed.disqualified and not alone.disqualified
    assert mixed.score == alone.score and mixed.tier == alone.tier


def test_a_single_place_scores_exactly_as_before(cfg):
    """No separator, no change: the classification of one place is the one it always had."""
    for location, expected in [("Austin, TX", "us"), ("London, United Kingdom", "foreign"), ("Remote", "unknown"),
                               ("Dallas, TX", "us"), ("Berlin, Germany", "foreign")]:
        assert _location_class(location) == expected


# --- names are whole words, and a code is read with the place it follows ---------------------------------

@pytest.mark.parametrize("location", [
    "Mumbai, IN", "Bombay, IN", "Pune, IN", "Chennai, IN", "Hyderabad, IN", "Gurugram, IN", "New Delhi, IN",
    "Bangalore, IN", "Mumbai, India", "Pune, Maharashtra, India",
])
def test_an_indian_city_with_the_code_in_is_india_not_indiana(location):
    assert _location_class(location) == "foreign"


@pytest.mark.parametrize("location", ["Indianapolis, IN", "Fort Wayne, IN", "Indiana", "Indian Trail, NC", "West Lafayette, IN"])
def test_indiana_is_not_india(location):
    # "india" inside "Indiana", "Indianapolis" or "Indian" is not the country; the state code still is Indiana
    assert _location_class(location) in ("us", "unknown")
    assert _location_class(location) != "foreign"
    if location.endswith(", IN") or location.endswith(", NC"):
        assert _location_class(location) == "us"


@pytest.mark.parametrize("location", ["Lausanne", "Lausanne, Switzerland", "Sausalito", "Thousand Oaks", "Mausanne"])
def test_a_word_that_holds_usa_is_not_the_united_states(location):
    assert _location_class(location) == "unknown"


@pytest.mark.parametrize("location", ["USA", "U.S.A.", "U.S.", "Austin, TX, USA", "Remote (USA)", "Remote (US)",
                                      "Remote - USA", "US Remote", "United States", "U.S.-based", "Remote - US"])
def test_the_united_states_is_still_the_united_states(location):
    assert _location_class(location) == "us"


@pytest.mark.parametrize("location,expected", [
    ("Albuquerque, New Mexico", "unknown"), ("New Mexico", "unknown"), ("New England", "unknown"),
    ("Mexico City, Mexico", "foreign"), ("Mexico", "foreign"), ("England", "foreign"), ("London, England", "foreign"),
    ("Canadian", "unknown"), ("Toronto, Canada", "foreign"),
])
def test_a_foreign_name_inside_a_us_name_or_another_word_is_not_foreign(location, expected):
    assert _location_class(location) == expected


@pytest.mark.parametrize("location,expected", [
    ("Dublin, OH", "us"), ("Paris, TX", "us"), ("Vancouver, WA", "us"), ("London, KY", "us"), ("Berlin, NH", "us"),
    ("Warsaw, IN", "us"), ("Amsterdam, NY", "us"), ("Mexico, MO", "us"), ("Delhi, NY", "us"),
    ("Dublin, Ireland", "foreign"), ("Paris, France", "foreign"), ("Vancouver, BC", "foreign"),
    ("Vancouver, Canada", "foreign"), ("London, UK", "foreign"), ("London, ON", "foreign"),
    ("Berlin, DE", "foreign"), ("Berlin, Germany", "foreign"), ("Warsaw, Poland", "foreign"),
    ("Paris, DE", "foreign"), ("Dublin", "foreign"), ("Toronto", "foreign"),
])
def test_a_name_shared_with_a_us_place_is_the_us_place_only_with_that_places_state_code(location, expected):
    assert _location_class(location) == expected


@pytest.mark.parametrize("location,expected", [
    ("Austin, TX", "us"), ("Dallas, TX / Atlanta, GA", "us"), ("United States", "us"), ("Remote - US", "us"),
    ("London, United Kingdom", "foreign"), ("Berlin, Germany", "foreign"), ("Brazil", "foreign"), ("India", "foreign"),
    ("São Paulo, Brazil", "foreign"), ("Tel Aviv, Israel", "foreign"),
    ("Austin, TX; Toronto, Canada", "us"), ("Canada or US", "us"), ("Canada, United States", "us"),
    ("Remote", "unknown"), ("Vietnam", "unknown"), ("Georgia", "unknown"), ("Austin", "unknown"), ("", "unknown"),
    ("Austin, TX, Canada", "foreign"), ("Remote; Toronto, Canada", "foreign"),
])
def test_the_existing_us_foreign_mixed_and_ambiguous_readings_are_unchanged(location, expected):
    assert _location_class(location) == expected


def test_a_job_in_mumbai_is_not_us_presence_for_the_disqualification(cfg):
    reqs = [req("Mumbai, IN", 1), req("Pune, IN", 2)]
    assert "no US presence" in disqualify(cfg, company(), reqs)
    assert _states(reqs) == set()                 # and "IN" is not the state of Indiana here


def test_an_indianapolis_job_is_us_presence_for_the_disqualification(cfg):
    assert disqualify(cfg, company(), [req("Indianapolis, IN", 1)]) is None


@pytest.mark.parametrize("location,expected", [
    ("Mumbai, IN", set()), ("Pune, IN", set()), ("Berlin, DE", set()), ("Toronto, ON", set()),
    ("Indianapolis, IN", {"IN"}), ("Dublin, OH", {"OH"}), ("Berlin, NH", {"NH"}), ("Austin, TX", {"TX"}),
    ("Austin, TX; Mumbai, IN", {"TX"}), ("Indianapolis, IN; Mumbai, IN", {"IN"}),
    ("Austin, TX; Denver, CO", {"TX", "CO"}), ("Remote", set()), ("Vietnam", set()),
])
def test_a_code_is_a_state_only_in_a_place_that_is_not_foreign(location, expected):
    assert _states([req(location)]) == expected


def test_a_job_in_mumbai_earns_no_us_geography_points_and_one_in_indianapolis_does(cfg):
    def geo(location):
        res = evaluate(cfg, company(), [req(location, i, "Data Engineer") for i in range(3)], NOW)
        return res.disqualified, [r.detail for r in res.reasons if "US presence" in r.detail or "geo" in r.detail.lower()]

    assert geo("Mumbai, IN")[0] is True                              # all foreign: no US presence
    disqualified, notes = geo("Indianapolis, IN")
    assert not disqualified and any("US presence in 1 state(s): IN" in n for n in notes)
