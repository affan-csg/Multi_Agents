"""Advanced Tier C companies get the same qualification and contact discovery as Tier A/B.

``csg.tier_c_process`` reuses ``qualify.qualify_run`` and ``contacts.discover_run`` (and Hunter's own ``find_contacts``
ladder, quota ceiling and 30-day guard) for the companies a run advanced as Tier C -- its Tier C additions or an
"All Tier A + B + C" selection -- and nothing else. Pinned here: who is processed (never Tier A/B, Tier D, a company a
person excluded, or one the run did not advance), that stored data is reused (nothing is researched, rescored or
discovered again), how Hunter credits are spent (best score first, never past the account or ``--max-searches``, nothing
when the balance cannot be read, nothing twice), what each outcome says, and how Outreach is asked to refresh. Invented
data; the Hunter HTTP call, the account balance and the Outreach API are replaced, so nothing leaves the process.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from csg import cli, contacts as contacts_mod, db, handoff, qualify as qualify_mod, tier_c, tier_c_process
from csg import discover as discover_mod
from csg import outreach_client
from test_tier_c_extension import ROWS, RUN, SELECTED, Store

ADDED = ["c-ok1.com", "c-ok2.com"]            # the Tier C companies added to the selection (49.9 and 44.3)
HEAD = {"first_name": "Pat", "last_name": "Lee", "position": "Head of Talent Acquisition"}


class World:
    """Stored qualifications and contacts, the Hunter answers, and a count of every call that would cost something."""

    def __init__(self):
        self.qualified: set[str] = set()
        self.contacts: dict[str, list[dict]] = {}
        self.hunter_script: dict[str, list[list[dict]]] = {}       # domain -> answer of step 1, 2, 3
        self.searches: list[tuple[str, int]] = []                  # (domain, step) for every Hunter request
        self.qualify_calls: list[dict] = []
        self.qualify_fails = False
        self.account: object = {"searches_remaining": 25, "reset_date": "2027-01-01"}
        self.recent: dict[str, str] = {}                           # domain -> when searched in full


@pytest.fixture
def world(monkeypatch):
    w = World()
    store = Store(SELECTED, tiers="AB").install(monkeypatch)
    w.store = store
    monkeypatch.setattr(db, "get_qualifications", lambda conn, run_id: {d: {} for d in w.qualified})
    monkeypatch.setattr(db, "has_acceptable_contact", lambda conn, d: contacts_mod.has_acceptable(w.contacts.get(d, [])))
    monkeypatch.setattr(db, "get_contacts", lambda conn, d: [dict(c) for c in w.contacts.get(d, [])])
    monkeypatch.setattr(db, "hunter_search_count_since", lambda conn, since: len(w.searches))

    def save_contacts(conn, domain, found, source="hunter"):
        have = {c["email"].lower() for c in w.contacts.get(domain, [])}
        new = [{**c, "source": source} for c in found if c["email"].lower() not in have]
        w.contacts.setdefault(domain, []).extend(new)
        return len(new)
    monkeypatch.setattr(db, "save_contacts", save_contacts)
    monkeypatch.setattr(contacts_mod, "refresh_company_assessment_safely", lambda conn, d: None)
    monkeypatch.setattr(contacts_mod, "completed_lookup", lambda conn, d, **k: w.recent.get(d))
    monkeypatch.setattr(contacts_mod, "account_quota", lambda *a, **k: w.account)
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")

    async def search(domain, api_key, limit, department, seniority):         # the one Hunter HTTP request
        step = contacts_mod.SEARCH_STEPS.index((department, seniority)) + 1
        w.searches.append((domain, step))
        script = w.hunter_script.get(domain, [])
        return [dict(c) for c in (script[step - 1] if step <= len(script) else [])]
    monkeypatch.setattr(contacts_mod, "_search", search)

    async def qualify_run(conn, run_id, tiers=None, domains=None, **kw):
        w.qualify_calls.append({"run_id": run_id, "tiers": tiers, "domains": list(domains or [])})
        if w.qualify_fails:
            raise qualify_mod.QualificationError("no Gemini key")
        w.qualified.update(domains or [])
        return {"qualified": len(domains or []), "skipped": 0, "errors": 0, "error_details": {}}
    monkeypatch.setattr(qualify_mod, "qualify_run", qualify_run)
    store.install_added = lambda domains: store.records.append((handoff.TIER_C_KEY, {"domains": list(domains)}))
    store.install_added(ADDED)
    return w


def _person(email, *, verification="valid", **extra):
    return {"email": email, "verification": verification, "confidence": 90, **HEAD, **extra}


def run(coro):
    return asyncio.run(coro)


CONN = SimpleNamespace(commit=lambda: None)


# --- who is processed -----------------------------------------------------------------------------------------------

def test_only_the_tier_c_companies_the_run_advanced_are_listed(world):
    plan = tier_c_process.plan(None, RUN)

    assert [c["domain"] for c in plan["companies"]] == ADDED                      # rank order, best score first
    listed = {c["domain"] for c in plan["companies"]}
    assert not listed & set(SELECTED)                                              # never a Tier A/B company
    assert not listed & {"d-edge.com", "d1.com"}                                   # never Tier D
    assert "c-low.com" not in listed                                              # Tier C, but the run did not advance it


def test_a_tier_c_company_a_person_excluded_is_never_added_and_so_never_processed(world):
    world.store.records.append((tier_c.EXCLUDED_KEY, {"domains": ["c-low.com"], "reason": "outside the state"}))

    assert "c-low.com" not in {c["domain"] for c in tier_c.plan(None, RUN)["candidates"]}     # not proposed for adding
    with pytest.raises(tier_c.TierCError):
        tier_c.apply(None, RUN, ["c-low.com"])                                              # nor when named
    assert "c-low.com" not in {c["domain"] for c in tier_c_process.plan(None, RUN)["companies"]}


def test_an_all_a_b_c_selection_counts_its_selected_tier_c_companies(monkeypatch, world):
    store = world.store
    store.records.clear()
    store.selection["payload"]["domains"] = [*SELECTED, "c-ok1.com", "c-low.com"]
    store.selection["payload"]["tiers"] = "ABC"

    plan = tier_c_process.plan(None, RUN)

    assert [c["domain"] for c in plan["companies"]] == ["c-ok1.com", "c-selected.com", "c-low.com"]


def test_naming_a_company_that_is_not_an_advanced_tier_c_company_is_refused_and_nothing_is_called(world):
    for bad in (["b1.com"], ["d-edge.com"], ["c-low.com"], ["nobody.com"], ["c-ok1.com", "b1.com"]):
        with pytest.raises(tier_c_process.ProcessError):
            run(tier_c_process.process(CONN, RUN, domains=bad))
    with pytest.raises(tier_c_process.ProcessError):
        run(tier_c_process.process(CONN, RUN, domains=[]))
    assert world.qualify_calls == [] and world.searches == []


def test_a_run_with_no_recorded_selection_advanced_nobody(monkeypatch, world):
    world.store.selection = None
    plan = tier_c_process.plan(None, RUN)
    assert plan["eligible"] is False and plan["companies"] == []
    with pytest.raises(tier_c_process.ProcessError):
        run(tier_c_process.process(CONN, RUN))


def test_an_unreadable_selection_processes_nothing(monkeypatch, world):
    from csg import jobs

    def unreadable(conn, run_id, key):
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(jobs, "get_run_checkpoint", unreadable)
    with pytest.raises(handoff.SelectionReadError):
        tier_c_process.plan(None, RUN)
    assert world.qualify_calls == [] and world.searches == []


# --- what it would do, without doing it -----------------------------------------------------------------------------

def test_the_plan_reads_only_and_estimates_the_cost(world):
    plan = tier_c_process.plan(None, RUN)

    assert plan["gemini_qualifications"] == 2
    assert plan["hunter"] == {"companies": 2, "searches_min": 2, "searches_max": 6, "recorded_this_calendar_month": 0}
    assert {c["qualify"] for c in plan["companies"]} == {"todo"} and {c["contacts"] for c in plan["companies"]} == {"todo"}
    assert world.qualify_calls == [] and world.searches == []


def test_a_company_that_is_already_done_costs_nothing(world):
    world.qualified.add("c-ok1.com")
    world.contacts["c-ok1.com"] = [_person("pat@c-ok1.com")]
    world.recent["c-ok2.com"] = "2026-12-10T10:00:00+00:00"                        # searched in full, found nobody

    plan = tier_c_process.plan(None, RUN)

    states = {c["domain"]: (c["qualify"], c["contacts"]) for c in plan["companies"]}
    assert states == {"c-ok1.com": ("done", "done"), "c-ok2.com": ("todo", "searched")}
    assert plan["gemini_qualifications"] == 1 and plan["hunter"]["companies"] == 0


# --- doing it: qualification and contacts the way A/B get them -------------------------------------------------------

def test_processing_qualifies_and_searches_exactly_the_advanced_tier_c_companies(world):
    world.hunter_script = {"c-ok1.com": [[_person("pat@c-ok1.com")]], "c-ok2.com": [[_person("sam@c-ok2.com", verification="accept_all")]]}

    result = run(tier_c_process.process(CONN, RUN))

    assert world.qualify_calls == [{"run_id": RUN, "tiers": ["C"], "domains": ADDED}]
    assert [d for d, _ in world.searches] == ADDED                                # best score first, one step each
    assert world.qualified == set(ADDED)
    assert result["companies"]["c-ok1.com"]["discovery_status"] == "verified_suitable"
    assert result["companies"]["c-ok2.com"]["discovery_status"] == "suitable_unverified"   # a person must approve it
    assert result["companies"]["c-ok2.com"]["reason"]                                      # and it says why
    assert result["companies"]["c-ok1.com"]["qualified"] and result["contacts"]["hunter_searches"] == 2


def test_hunter_widens_exactly_as_it_does_for_a_b_and_stops_at_a_suitable_person(world):
    world.hunter_script = {"c-ok1.com": [[], [], [_person("pat@c-ok1.com")]], "c-ok2.com": [[_person("sam@c-ok2.com")]]}

    run(tier_c_process.process(CONN, RUN))

    assert world.searches == [("c-ok1.com", 1), ("c-ok1.com", 2), ("c-ok1.com", 3), ("c-ok2.com", 1)]
    assert [c["email"] for c in world.contacts["c-ok1.com"]] == ["pat@c-ok1.com"]        # what Hunter returned, nothing built


def test_a_contact_is_never_invented(world):
    result = run(tier_c_process.process(CONN, RUN))             # Hunter knows nobody at either company

    assert not any(world.contacts.values())                      # all three steps asked, nothing built from a pattern
    assert all(c["discovery_status"] == "none_found" for c in result["companies"].values())
    assert len(world.searches) == 6


def test_each_outcome_says_what_it_is(world):
    benefits = _person("kim@c-ok1.com", position="Benefits Manager", first_name="Kim")
    world.hunter_script = {"c-ok1.com": [[benefits], [benefits], [benefits]]}

    result = run(tier_c_process.process(CONN, RUN))

    assert result["companies"]["c-ok1.com"]["discovery_status"] == "unsuitable_only"
    assert "none is suitable for recruiting" in result["companies"]["c-ok1.com"]["reason"]
    assert result["companies"]["c-ok2.com"]["discovery_status"] == "none_found"
    assert result["companies"]["c-ok2.com"]["reason"]


def test_a_failed_qualification_does_not_stop_the_contact_search_and_the_other_way_round(world):
    world.qualify_fails = True
    world.hunter_script = {"c-ok1.com": [[_person("pat@c-ok1.com")]]}

    result = run(tier_c_process.process(CONN, RUN))

    assert result["qualify"] == {"error": "no Gemini key"}
    assert list(dict.fromkeys(d for d, _ in world.searches)) == ADDED
    assert result["companies"]["c-ok1.com"]["qualified"] is False and "pat@c-ok1.com" in str(world.contacts)


# --- Hunter credits ------------------------------------------------------------------------------------------------

def test_hunter_is_never_spent_past_what_the_account_has_left(world):
    world.account = {"searches_remaining": 2}
    world.hunter_script = {"c-ok1.com": [[], [], []], "c-ok2.com": [[_person("sam@c-ok2.com")]]}

    result = run(tier_c_process.process(CONN, RUN))

    assert len(world.searches) == 2                                  # c-ok1.com used both: c-ok2.com never reached
    assert result["contacts"]["outcomes"]["c-ok2.com"]["status"] == "not_attempted"
    assert result["contacts"]["hunter_ceiling"] == 2 and result["contacts"]["hunter_account_remaining_before"] == 2
    assert "c-ok2.com" not in world.contacts                         # it is simply picked up by the next run


def test_max_searches_lowers_the_ceiling_but_never_raises_it(world):
    world.account = {"searches_remaining": 5}
    run(tier_c_process.process(CONN, RUN, max_searches=1))
    assert len(world.searches) == 1

    world.searches.clear()
    world.account = {"searches_remaining": 1}
    run(tier_c_process.process(CONN, RUN, max_searches=10))
    assert len(world.searches) == 1                                  # the account's own balance still wins


def test_when_the_balance_cannot_be_read_nothing_is_spent_but_qualification_still_runs(world):
    world.account = None

    result = run(tier_c_process.process(CONN, RUN))

    assert world.searches == []
    assert "could not be read" in result["contacts"]["skipped"]
    assert world.qualified == set(ADDED)


def test_with_no_credits_left_nothing_is_spent(world):
    world.account = {"searches_remaining": 0, "reset_date": "2027-01-01"}
    result = run(tier_c_process.process(CONN, RUN))
    assert world.searches == [] and "no searches left" in result["contacts"]["skipped"]

    world.account = {"searches_remaining": 7}
    assert run(tier_c_process.process(CONN, RUN, max_searches=0))["contacts"]["skipped"]
    assert world.searches == []


def test_running_it_again_spends_nothing(world):
    world.hunter_script = {"c-ok1.com": [[_person("pat@c-ok1.com")]], "c-ok2.com": [[_person("sam@c-ok2.com")]]}
    run(tier_c_process.process(CONN, RUN))
    spent, asked = len(world.searches), len(world.qualify_calls)

    again = run(tier_c_process.process(CONN, RUN))

    assert (len(world.searches), len(world.qualify_calls)) == (spent, asked)
    assert again["qualify"] == {"skipped": "nothing to qualify"} and "skipped" in again["contacts"]


def test_a_company_searched_in_full_recently_is_not_searched_again(world):
    world.recent = {"c-ok1.com": "2026-12-10T10:00:00+00:00", "c-ok2.com": "2026-12-11T10:00:00+00:00"}
    result = run(tier_c_process.process(CONN, RUN))
    assert world.searches == []
    assert [world.qualify_calls[0]["domains"]] == [ADDED]            # but they are still qualified
    assert all(c["discovery_status"] == "none_found" for c in result["companies"].values())


def test_a_company_that_already_has_a_suitable_contact_keeps_it_and_costs_nothing(world):
    world.contacts["c-ok1.com"] = [_person("pat@c-ok1.com")]
    run(tier_c_process.process(CONN, RUN))
    assert {d for d, _ in world.searches} == {"c-ok2.com"}
    assert [c["email"] for c in world.contacts["c-ok1.com"]] == ["pat@c-ok1.com"]


def test_tier_a_and_b_companies_are_never_touched(world):
    world.hunter_script = {d: [[_person(f"p@{d}")]] for d in (*SELECTED, "c-ok1.com", "c-ok2.com")}
    run(tier_c_process.process(CONN, RUN))
    assert not {d for d, _ in world.searches} & set(SELECTED)
    assert not set(world.qualify_calls[0]["domains"]) & set(SELECTED)
    assert world.qualify_calls[0]["tiers"] == ["C"]


# --- bringing Outreach up to date ----------------------------------------------------------------------------------

class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self, base, *a, **k):
        self.base, self.imports, self.adds, self.closed = base, [], [], False
        self.fail_at: str | None = None
        FakeClient.instances.append(self)

    def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, **k):
        self.imports.append({"run_id": run_id, "tiers": tiers, "key": idempotency_key, "domains": domains})
        if self.fail_at == "import":
            raise outreach_client.OutreachClientError("down", retryable=True)
        return {"imported": len(domains or [])}

    def add_prospects(self, campaign_id, *, domains, tiers=None):
        self.adds.append({"campaign_id": campaign_id, "domains": domains, "tiers": tiers})
        if self.fail_at == "campaign":
            raise outreach_client.OutreachClientError("busy", retryable=False)
        return {"campaign_id": campaign_id, "added": [{"domain": domains[0]}], "awaiting_contact": [domains[0]],
                "already_in_campaign": [{"domain": d} for d in domains[1:]], "not_eligible": [], "engaged_elsewhere": []}

    def close(self):
        self.closed = True


@pytest.fixture
def outreach(monkeypatch):
    FakeClient.instances = []
    monkeypatch.setattr(outreach_client, "OutreachClient", FakeClient)
    return SimpleNamespace(cfg=SimpleNamespace(outreach_api_base="http://outreach.test"), clients=FakeClient.instances)


def test_outreach_is_asked_to_refresh_exactly_these_companies_for_a_b_and_c_only(world, outreach):
    result = tier_c_process.sync_outreach(None, outreach.cfg, RUN, ADDED)

    [client] = outreach.clients
    assert client.imports[0]["tiers"] == ["A", "B", "C"] and client.imports[0]["domains"] == ADDED
    assert client.adds == [{"campaign_id": discover_mod._handoff_campaign_id(RUN), "domains": ADDED,
                            "tiers": ["A", "B", "C"]}]                                  # the run's own campaign
    assert result["added"] == ["c-ok1.com"] and result["already_in_campaign"] == ["c-ok2.com"]
    assert result["awaiting_contact"] == ["c-ok1.com"] and client.closed


def test_tier_c_refresh_targets_the_runs_existing_campaign_not_the_deterministic_id(world, outreach, monkeypatch):
    """When the run already has a campaign (a manual "New campaign" under a name-based id), the Tier C refresh adds its
    cards THERE, not into an empty deterministic twin -- the same consistency the automatic hand-off and
    complete-handoff keep."""
    monkeypatch.setattr(FakeClient, "run_campaign_id", lambda self, run_id: "manual-live-campaign", raising=False)
    tier_c_process.sync_outreach(None, outreach.cfg, RUN, ADDED)

    [client] = outreach.clients
    assert client.adds[0]["campaign_id"] == "manual-live-campaign"
    assert client.adds[0]["campaign_id"] != discover_mod._handoff_campaign_id(RUN)


def test_a_refresh_is_never_blocked_by_an_earlier_identical_request(world, outreach):
    """Outreach answers a repeated idempotency key with the earlier job, a failed one included: so none is sent, and a
    retry after a failure runs again."""
    for _ in range(2):
        tier_c_process.sync_outreach(None, outreach.cfg, RUN, ADDED)
    assert [c.imports[0]["key"] for c in outreach.clients] == [None, None]


def test_a_failed_refresh_can_simply_be_run_again(world, outreach, monkeypatch):
    calls = []

    def flaky(self, run_id, *, tiers, idempotency_key=None, domains=None, **k):
        calls.append(idempotency_key)
        if len(calls) == 1:
            raise outreach_client.OutreachClientError("down", retryable=True)
        return {"imported": len(domains)}
    monkeypatch.setattr(FakeClient, "import_prospects", flaky)

    first = tier_c_process.sync_outreach(None, outreach.cfg, RUN, ADDED)
    second = tier_c_process.sync_outreach(None, outreach.cfg, RUN, ADDED)

    assert first["error"] and first["retryable"] is True
    assert second["imported"] == 2 and "error" not in second and calls == [None, None]


def test_without_an_outreach_address_nothing_is_called(world, outreach):
    out = tier_c_process.sync_outreach(None, SimpleNamespace(outreach_api_base=None), RUN, ADDED)
    assert "OUTREACH_API_BASE" in out["skipped"] and outreach.clients == []


def test_an_outreach_failure_is_reported_not_raised_and_says_where_it_stopped(world, outreach, monkeypatch):
    monkeypatch.setattr(FakeClient, "import_prospects", lambda self, *a, **k: (_ for _ in ()).throw(
        outreach_client.OutreachClientError("down", retryable=True)))
    out = tier_c_process.sync_outreach(None, outreach.cfg, RUN, ADDED)
    assert out["stage"] == "import" and out["retryable"] is True


# --- the commands ---------------------------------------------------------------------------------------------------

class Conn:
    def __init__(self, runs):
        self.runs = runs

    def commit(self):
        pass

    def select(self, table, **kw):
        return [{"run_id": r} for r in self.runs] if table == "runs" else []

    def close(self):
        pass


@pytest.fixture
def cli_env(monkeypatch, world, outreach):
    monkeypatch.setattr(db, "connect", lambda *a, **k: Conn([RUN, "run-other"]))
    monkeypatch.setattr(cli, "_cfg", lambda *a, **k: None, raising=False)
    import csg.config as config_mod
    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: outreach.cfg)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: outreach.cfg, raising=False)
    return world


def test_the_command_is_a_dry_run_unless_told_to_apply(cli_env, outreach):
    out = CliRunner().invoke(cli.app, ["process-tier-c", RUN])

    assert out.exit_code == 0, out.output
    assert "c-ok1.com" in out.output and "c-ok2.com" in out.output and "c-low.com" not in out.output
    assert "2 Gemini" in out.output and "2-6 Hunter" in out.output and "dry run" in out.output
    assert cli_env.qualify_calls == [] and cli_env.searches == [] and outreach.clients == []


def test_apply_qualifies_searches_and_refreshes_outreach(cli_env, outreach):
    cli_env.hunter_script = {"c-ok1.com": [[_person("pat@c-ok1.com")]]}

    out = CliRunner().invoke(cli.app, ["process-tier-c", RUN, "--apply"])

    assert out.exit_code == 0, out.output
    assert cli_env.qualified == set(ADDED) and len(cli_env.searches) >= 2
    assert "verified_suitable" in out.output and "none_found" in out.output
    assert outreach.clients and outreach.clients[0].imports and outreach.clients[0].adds


def test_apply_can_leave_outreach_alone(cli_env, outreach):
    out = CliRunner().invoke(cli.app, ["process-tier-c", RUN, "--apply", "--no-outreach"])
    assert out.exit_code == 0, out.output
    assert cli_env.qualified == set(ADDED) and outreach.clients == []


def test_all_runs_covers_every_run_with_advanced_tier_c_companies_and_skips_the_rest(cli_env):
    out = CliRunner().invoke(cli.app, ["process-tier-c", "--all-runs"])
    assert out.exit_code == 0, out.output
    assert RUN in out.output and "run-other" not in out.output


def test_the_command_needs_one_run_or_all_runs_and_a_real_company_list(cli_env):
    for args in ([], [RUN, "--all-runs"], [RUN, "--domains", ""], [RUN, "--domains", "b1.com"], ["--all-runs", "--domains", "c-ok1.com"]):
        out = CliRunner().invoke(cli.app, ["process-tier-c", *args, "--apply"])
        assert out.exit_code == 1, (args, out.output)
    assert cli_env.qualify_calls == [] and cli_env.searches == []


def test_a_named_subset_is_the_only_thing_processed(cli_env):
    out = CliRunner().invoke(cli.app, ["process-tier-c", RUN, "--apply", "--no-outreach", "--domains", "c-ok2.com"])
    assert out.exit_code == 0, out.output
    assert cli_env.qualify_calls[0]["domains"] == ["c-ok2.com"] and {d for d, _ in cli_env.searches} == {"c-ok2.com"}


# --- the same steps, automatically, when a run's Tier C companies are added -------------------------------------------

@pytest.fixture
def adding(monkeypatch, world, outreach):
    """A run that selected A/B, with no Tier C addition recorded yet (the first one is what the command makes)."""
    world.store.records.clear()
    monkeypatch.setattr(db, "connect", lambda *a, **k: Conn([RUN]))
    import csg.config as config_mod
    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: outreach.cfg)
    return world


def test_adding_tier_c_companies_goes_on_to_qualify_search_and_refresh_outreach_by_itself(adding, outreach):
    adding.hunter_script = {"c-ok1.com": [[_person("pat@c-ok1.com")]]}

    out = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply"])

    assert out.exit_code == 0, out.output
    added = ["c-ok1.com", "c-ok2.com", "c-low.com"]
    assert adding.store.of(handoff.TIER_C_KEY)[0]["domains"] == added
    assert adding.qualify_calls == [{"run_id": RUN, "tiers": ["C"], "domains": added}]
    assert list(dict.fromkeys(d for d, _ in adding.searches)) == added
    assert outreach.clients[0].imports[0]["domains"] == added and outreach.clients[0].adds[0]["domains"] == added


def test_no_process_records_and_calls_nothing(adding, outreach):
    out = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--apply", "--no-process"])

    assert out.exit_code == 0, out.output
    assert adding.store.of(handoff.TIER_C_KEY) and adding.qualify_calls == [] and adding.searches == [] and outreach.clients == []


def test_the_dry_run_says_what_applying_would_spend_and_spends_nothing(adding, outreach):
    out = CliRunner().invoke(cli.app, ["extend-tier-c", RUN, "--domains", "c-ok1.com,c-ok2.com"])

    assert out.exit_code == 0, out.output
    said = " ".join(out.output.split())
    assert "up to 2 Gemini calls" in said and "(2 to 6 credits" in said
    assert adding.store.records == [] and adding.qualify_calls == [] and adding.searches == [] and outreach.clients == []


def test_a_subset_is_the_only_thing_processed_and_a_repeat_spends_nothing(adding, outreach):
    args = ["extend-tier-c", RUN, "--apply", "--domains", "c-ok2.com"]
    assert CliRunner().invoke(cli.app, args).exit_code == 0
    assert adding.qualify_calls[0]["domains"] == ["c-ok2.com"] and {d for d, _ in adding.searches} == {"c-ok2.com"}
    spent, calls = len(adding.searches), len(adding.qualify_calls)

    again = CliRunner().invoke(cli.app, args)

    assert again.exit_code == 0 and len(adding.searches) == spent and len(adding.qualify_calls) == calls
    assert len(adding.store.of(handoff.TIER_C_KEY)) == 1


def test_a_failure_part_way_keeps_what_was_found_and_the_retry_only_asks_for_the_rest(world, monkeypatch):
    import httpx
    world.hunter_script = {"c-ok1.com": [[_person("pat@c-ok1.com")]], "c-ok2.com": [[_person("sam@c-ok2.com")]]}
    real_search = contacts_mod._search
    outage = {"on": True}

    async def flaky(domain, api_key, limit, department, seniority):
        if domain == "c-ok2.com" and outage["on"]:
            raise httpx.ConnectError("no route")
        return await real_search(domain, api_key, limit, department, seniority)
    monkeypatch.setattr(contacts_mod, "_search", flaky)

    first = run(tier_c_process.process(CONN, RUN))

    assert first["companies"]["c-ok1.com"]["discovery_status"] == "verified_suitable"
    assert first["companies"]["c-ok2.com"]["discovery_status"] == "none_found"
    assert "could not be reached" in first["companies"]["c-ok2.com"]["reason"]
    world.searches.clear()
    world.qualify_calls.clear()
    outage["on"] = False

    second = run(tier_c_process.process(CONN, RUN))

    assert {d for d, _ in world.searches} == {"c-ok2.com"}                  # the paid-for answer is not bought again
    assert world.qualify_calls == []                                          # and qualification is not repeated
    assert second["companies"]["c-ok2.com"]["discovery_status"] == "verified_suitable"
    assert [c["email"] for c in world.contacts["c-ok1.com"]] == ["pat@c-ok1.com"]
