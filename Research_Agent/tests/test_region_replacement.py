"""A company that only research places outside the run is replaced until the run holds the number asked for, and stays
free for the region that covers its headquarters. Whole runs with a fake provider and research; invented names."""

from __future__ import annotations

import asyncio

import pytest

from csg import discover, geo_scope, scoring, site_screen
from csg.config import load_config
from csg.discovery import exclusion, research
from csg.models import Company, JobPosting
from pg_fake import FakeConn
from test_dedupe import _Env

pytestmark = pytest.mark.usefixtures("lineage_ok")
REGIONS = {"GA": "GA", "East Coast": "NY", "Midwest": "OH", "West Coast": "CA", "Texas": "TX"}


def rounds(*names):
    return [[(f"{n}.com", f"{n.title()} Works") for n in batch.split()] for batch in names]


class Saved(dict):
    """The job's checkpoints. ``stop(key, status, payload)`` true = the worker is gone and the write is refused."""
    stop = staticmethod(lambda key, status, payload: False)
    history: list

    def __init__(self):
        super().__init__()
        self.history = []

    def save(self, key, status, payload):
        if self.stop(key, status, payload):
            return False
        self[key] = {"status": status, "payload": payload}
        self.history.append((key, status))
        return True


@pytest.fixture
def world(monkeypatch):
    env = _Env(monkeypatch, FakeConn())
    cfg = load_config()
    env.cfg.region_states = cfg.region_states
    env.home = "GA"
    env.researched = []

    async def research_it(company, **_kw):
        env.researched.append(company.domain)
        # "away..." is headquartered in Colorado, which no configured region covers.
        company.hq_state = "CO" if company.domain.startswith("away") else env.home
        company.research_outcomes = {field: {"status": "accepted_and_mapped", "criterion": c}
                                     for field, c in research._FIELD_CRITERIA.items()}
        company.research_outcomes["_summary"] = {"status": "complete", "missing_fields": {}, "blocking_fields": {},
                                                 "review_fields": {}, "request_version": research.ENRICH_REQUEST_VERSION}
        company.research_outcomes["_metrics"] = {"stage_metrics": []}

    monkeypatch.setattr(discover, "enrich_company_firmographics", research_it)
    return env


def go(env, limit, run_id="r1", region="GA", saved=None, **kw):
    if saved is not None:
        kw.update(checkpoint_load=saved.get, checkpoint_save=saved.save)
    return env.run(run_id, region=region, limit=limit, **kw)


def inside(env, run_id="r1"):
    return sorted(c["domain"] for c in env.companies
                  if not ((c.get("research_outcomes") or {}).get(geo_scope.OUTSIDE_KEY) or {}).get(run_id))


@pytest.mark.parametrize("region", REGIONS)
def test_it_is_replaced_in_every_region_and_kept_for_its_own(world, region):
    world.home = REGIONS[region]
    world.rounds = rounds("away1 one two", "three four")
    seen = []
    stats = go(world, 3, region=region, on_progress=lambda *a: seen.append(a))
    assert (stats.discovery_target, stats.eligible_found, stats.discovery_shortfall) == (3, 3, 0)
    assert stats.discovery_stop_reason == "target_reached" and stats.discovery_rounds == 2
    assert inside(world) == ["one.com", "three.com", "two.com"] and world.researched.count("away1.com") == 1
    assert "four.com" not in world.researched                                  # only as many as were missing
    assert [(o["domain"], o["reason"]) for o in stats.outside_after_research] == [
        ("away1.com", "headquartered in Colorado, outside the states this run covers")]
    stats.pipeline = None
    assert stats.as_dict()["outside_after_research"] == stats.outside_after_research
    # Saved and scored with the rest, in one pass, for the region that covers it.
    assert [sorted(p) for p in world.pipeline_domains] == [["away1.com", "one.com", "three.com", "two.com"]]
    assert len(world.companies) == 4 and stats.discovered == 4
    assert all(done <= total == 3 for stage, done, total, _ in seen if stage == "discover" and total != 1)


def test_a_replacement_that_is_outside_too_is_replaced_again(world):
    world.rounds = rounds("away1 one", "away2", "away3", "two")
    stats = go(world, 2)
    assert stats.eligible_found == 2 and inside(world) == ["one.com", "two.com"]
    assert [o["domain"] for o in stats.outside_after_research] == ["away1.com", "away2.com", "away3.com"]
    assert len(world.researched) == len(set(world.researched)) == 5


def test_nothing_more_is_searched_when_everyone_is_inside_or_there_is_no_region_to_be_outside_of(world):
    world.rounds = rounds("one two", "three")
    assert go(world, 2).discovery_rounds == 1
    world.rounds = rounds("away1 four", "five")
    stats = go(world, 2, run_id="r2", region="Nowhere At All")
    assert stats.discovery_rounds == 1 and stats.eligible_found == 2 and not stats.outside_after_research


@pytest.mark.parametrize("later, reason, calls", [
    (rounds("away1 one"), "exhausted", 1 + discover.DISCOVERY_STALL_ROUNDS),
    (rounds("away0 one", *(f"away{i}" for i in range(1, 30))), "round_limit", discover.DISCOVERY_MAX_ROUNDS)])
def test_a_search_with_nothing_more_to_give_ends_short_and_says_so(world, later, reason, calls):
    world.rounds = later
    stats = go(world, 2)
    assert (stats.eligible_found, stats.discovery_shortfall, stats.discovery_stop_reason) == (1, 1, reason)
    assert len(world.provider_calls) == calls and inside(world) == ["one.com"]


def test_a_provider_that_fails_while_replacing_costs_the_run_nothing_it_has(world):
    world.rounds, world.fail_at = rounds("away1 one"), {1: discover.DiscoveryError("quota")}
    stats = go(world, 2)
    assert stats.eligible_found == 1 and stats.discovery_stop_reason == "provider_error" and stats.discovery_error == "quota"
    assert world.pipeline_domains == [["away1.com", "one.com"]] and len(world.provider_calls) == 2


def test_the_leftovers_of_the_search_are_used_before_another_is_paid_for(world, monkeypatch):
    async def nothing_moved(batch):
        return {}

    monkeypatch.setenv("RESEARCH_PIPELINE", "v2")
    monkeypatch.setattr(site_screen, "screen", nothing_moved)
    world.rounds, saved = rounds("away1 one two three away2 four"), Saved()
    stats = go(world, 2, saved=saved)
    assert stats.eligible_found == 2 and stats.discovery_rounds == 1 and len(world.provider_calls) == 1
    assert world.researched == ["away1.com", "one.com", "two.com"]
    manifest = saved["discovery"]["payload"]
    assert [c["domain"] for c in manifest["candidates"]] == ["away1.com", "one.com", "two.com"]
    assert [c["domain"] for c in manifest["surplus"]] == ["three.com", "away2.com", "four.com"]     # still there for later


def test_a_replacement_already_stored_or_the_same_company_is_not_researched_twice(world):
    world.conn.add("companies", {"domain": "known.com", "name": "Known Works", "region": "GA", "hq_state": "GA",
                                 "status": "scored"})
    world.rounds = [rounds("away1 one")[0], [("known.com", "Known Works"), ("one-inc.com", "One Works"),
                                             ("away1.com", "Away1 Works"), ("two.com", "Two Works")]]
    stats = go(world, 2)
    assert stats.eligible_found == 2 and world.researched == ["away1.com", "one.com", "two.com"]
    assert len(world.companies) == 4


@pytest.mark.parametrize("stop", [
    lambda key, status, p: key == "discovery" and status == "started" and p.get("rounds") == 2,     # while searching
    lambda key, status, p: key == "discovery" and status == "done" and len(p["candidates"]) == 3,   # found, not saved
    lambda key, status, p: key == "enrich:two.com"])                                                # while researching
def test_a_restart_in_the_middle_of_a_replacement_repeats_nothing_it_saved(world, stop):
    saved = Saved()
    world.rounds, saved.stop = rounds("away1 one", "two"), stop
    with pytest.raises(asyncio.CancelledError):
        go(world, 2, saved=saved)
    saved.stop = Saved.stop
    stats = go(world, 2, saved=saved)
    assert stats.eligible_found == 2 and stats.discovery_shortfall == 0 and inside(world) == ["one.com", "two.com"]
    assert [o["domain"] for o in stats.outside_after_research] == ["away1.com"]
    assert world.researched.count("away1.com") == world.researched.count("one.com") == 1
    assert len(world.companies) == 3 and not stats.existing_matches
    # Once finished, a third pass finds the target met and asks for nothing.
    calls = len(world.provider_calls)
    assert go(world, 2, saved=saved).eligible_found == 2 and len(world.provider_calls) == calls


def test_a_restart_during_replacement_keeps_every_company_found(world):
    """The search saved after its second round holds more companies than the run asked for."""
    saved = Saved()
    world.rounds = rounds("away1 one", "two")
    saved.stop = lambda key, status, p: key == "discovery" and status == "done" and len(p["candidates"]) == 3
    with pytest.raises(asyncio.CancelledError):
        go(world, 2, saved=saved)
    assert saved["discovery"]["status"] == "started" and saved["discovery"]["payload"]["limit"] == 3
    saved.stop = Saved.stop
    assert go(world, 2, saved=saved).eligible_found == 2 and len(world.provider_calls) == 2


def test_a_manifest_saved_by_the_earlier_version_goes_on_from_the_rounds_it_used(world):
    saved = Saved()
    world.rounds = rounds("away1 one", "two")
    go(world, 2, saved=saved)
    payload = saved["discovery"]["payload"]
    payload.pop("state")
    payload["candidates"] = payload["candidates"][:2]
    payload["discovery_stats"].update(discovery_rounds=discover.DISCOVERY_MAX_ROUNDS)
    calls = len(world.provider_calls)
    stats = go(world, 2, saved=saved)
    assert stats.eligible_found == 1 and stats.discovery_stop_reason == "round_limit" and len(world.provider_calls) == calls


def test_with_the_single_pass_there_is_one_search_and_no_replacement(world, monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED", "false")
    world.found = rounds("away1 one two")[0]
    stats = go(world, 2)
    assert len(world.provider_calls) == 1 and stats.eligible_found == 1


# -- its own region ------------------------------------------------------------

def test_the_region_of_its_headquarters_takes_it_in_later_with_its_research(world):
    world.rounds = rounds("away1 one", "two")
    go(world, 2)
    world.rounds, world.researched[:] = rounds("away1"), []
    stats = go(world, 1, run_id="co", region="Colorado")
    assert stats.reeligible == 1 and stats.eligible_found == 1 and world.researched == []        # reused whole
    row = next(c for c in world.companies if c["domain"] == "away1.com")
    assert len(world.companies) == 3 and row["region"] == "Colorado"
    # Considered at home once: no region researches it again.
    for run_id, region in (("co2", "Colorado"), ("ga2", "GA"), ("ec", "East Coast")):
        assert go(world, 1, run_id=run_id, region=region).eligible_found == 0
    assert world.researched == []


def stored(**over):
    return {"domain": "fly.com", "name": "Fly Works", "region": "GA", "hq_state": "TX", "status": "scored", **over}


def verdict(row, region="Texas", **tables):
    conn = FakeConn()
    conn.add("companies", row)
    for table, extra in tables.items():
        conn.add(table, {"domain": "fly.com", **extra})
    index = exclusion.ResearchedIndex.load(conn, geo_scope.run_scope(load_config(), region))
    return index.classify(conn, [Company(domain="fly.com")])[0].verdict


def openings_reasons():
    """The reasons as scoring itself words them, so a change of wording there fails here."""
    cfg, company = load_config(), Company(domain="fly.com", name="Fly Works")
    chef = [JobPosting(domain="fly.com", external_id="1", title="Pastry Chef", location="Austin, TX")]
    abroad = [JobPosting(domain="fly.com", external_id="2", title="Senior Software Engineer", location="Berlin, Germany")]
    return [scoring.disqualify(cfg, company, p) for p in (chef, abroad)]


def test_disqualified_away_for_that_days_openings_it_is_free_at_home_only():
    reasons = openings_reasons()
    assert all(reasons)
    for reason in reasons:
        row = stored(status="disqualified", dq_reason=reason)
        assert verdict(row) == exclusion.REELIGIBLE
        assert verdict(row, "GA") == verdict(row, "Midwest") == exclusion.EXCLUDED_SETTLED
        # Judged at home already, or for a reason that holds everywhere, it stays out.
        assert verdict({**row, "region": "Texas"}) == exclusion.EXCLUDED_SETTLED
    for reason in ("competitor: staffing/recruiting firm (matched name)", "below size floor (3 < 20 employees)", None):
        assert verdict(stored(status="disqualified", dq_reason=reason)) == exclusion.EXCLUDED_SETTLED


def test_one_that_may_have_been_written_to_or_was_suppressed_stays_out_at_home():
    assert verdict(stored()) == exclusion.REELIGIBLE
    assert verdict(stored(), qualifications={"run_id": "ga"}) == exclusion.EXCLUDED_SETTLED
    assert verdict(stored(), suppression={"reason": "asked"}) == exclusion.EXCLUDED_SETTLED
    reason = openings_reasons()[0]
    assert verdict(stored(status="disqualified", dq_reason=reason), qualifications={"run_id": "ga"}) == exclusion.EXCLUDED_SETTLED


def test_one_saved_but_never_scored_with_no_region_recorded_is_free_at_home():
    assert verdict(stored(region=None, status="discovered")) == exclusion.REELIGIBLE
    assert verdict(stored(region=None, status="scored")) == exclusion.EXCLUDED_STATE
    assert verdict(stored(region="Texas", status="discovered")) == exclusion.EXCLUDED_STATE


def test_a_refusal_by_the_spending_limit_reaches_the_search_as_a_provider_error(monkeypatch):
    """So a run that reaches its limit while replacing ends short with what it has (see the provider test above)."""
    from csg import run_budget
    from csg.discovery.web_search import WebSearchProvider

    def refuse(prompt, **_kw):
        raise run_budget.BudgetExceeded("run spending limit reached")

    provider = WebSearchProvider(fetcher=None, cfg=load_config(), run_id="r1")
    monkeypatch.setattr(provider, "_explicit_key", "k")
    monkeypatch.setattr(provider, "_generate", refuse)
    with pytest.raises(discover.DiscoveryError, match="spending limit"):
        asyncio.run(provider.discover("GA", 10, round_index=1))
