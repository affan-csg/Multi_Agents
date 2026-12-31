"""Jobs first, monitoring only (RESEARCH_JOBS_FIRST_MONITOR): it notes, and changes nothing. No network or model."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from csg import ats, cli, db, discover, http, jobs_discovery, jobs_first_monitor as monitor, recovery, research_gate, snapshots
from csg.config import load_config
from csg.discovery import pipeline_v2
from csg.models import Company
from pg_fake import FakeConn
from test_jobs_first import LIMITED, NOW, STATES_NONE, looked, posting, switches  # noqa: F401  (autouse fixture)
from test_pipeline_v2 import ABOUT, HQ, environment, run  # noqa: F401  (autouse fixture)

RUN = "disc-monitor-1"
ENGINEERS = ("Senior Software Engineer", "DevOps Engineer", "Data Engineer", "Cloud Architect", "Backend Developer",
             "QA Engineer")


@pytest.fixture(autouse=True)
def off(monkeypatch):
    monkeypatch.delenv(monitor.SWITCH, raising=False)
    monkeypatch.setattr(db, "is_validated_current_posting", lambda _p: True)


def jobs(monkeypatch, result=None, *, error: Exception | None = None):
    """Stand in for the job sources. Returns the calls job discovery received."""
    seen: list[dict] = []

    async def detect(_fetcher, _company, lead_urls=()):
        return None

    async def find(_fetcher, checked, _found, **kwargs):
        seen.append({"company": checked, "kwargs": kwargs})
        if error:
            raise error
        checked.research_outcomes["_job_discovery"] = {"scratch": True}
        checked.careers_url = "https://elsewhere.example/careers"
        return copy.deepcopy(result or looked())

    monkeypatch.setattr(ats, "detect_for_company", detect)
    monkeypatch.setattr(jobs_discovery, "discover_jobs", find)
    return seen


def comparable(company: Company) -> dict:
    """Everything research stored, without the monitor's own note, times and random ids."""
    def scrub(node):
        if isinstance(node, dict):
            return {k: scrub(v) for k, v in node.items()
                    if k != monitor.KEY and not k.endswith(("_at", "_ms", "_seconds")) and k != "at"}
        return [scrub(v) for v in node] if isinstance(node, list) else node
    return scrub(company.model_dump(mode="json"))


# --- it changes nothing ---------------------------------------------------------------------------

def test_off_by_default_no_check_is_made(monkeypatch):
    seen = jobs(monkeypatch)
    company, _ = run(monkeypatch, extraction=HQ)
    assert not monitor.enabled() and seen == [] and monitor.KEY not in company.research_outcomes
    assert monitor.run_summary(None, RUN) is None


@pytest.mark.parametrize("answers", [
    {"extraction": HQ}, {"extraction": HQ, "searches": {"revenue": "$40 million"}, "queries": 0},
    {"documents": []}, {"extraction": HQ, "fail_first_search": True},
])
@pytest.mark.parametrize("found", ["nothing", "openings", "broken"])
def test_every_request_and_every_stored_value_is_the_same_with_and_without_it(monkeypatch, answers, found):
    jobs(monkeypatch, looked("confirmed", [posting(t) for t in ENGINEERS]) if found == "openings" else None,
         error=OSError("down") if found == "broken" else None)
    plain, calls = run(monkeypatch, **answers)
    monkeypatch.setenv(monitor.SWITCH, "true")
    watched, watched_calls = run(monkeypatch, **answers)
    assert watched_calls == calls                                  # same prompts, same settings, same number
    assert any(c["search"] for c in watched_calls)
    assert comparable(watched) == comparable(plain)
    assert watched.research_outcomes[monitor.KEY]["model_requests"] == 0


def test_flex_requests_are_unchanged(monkeypatch):
    monkeypatch.setenv("RESEARCH_GEMINI_FLEX", "true")
    jobs(monkeypatch)
    _, calls = run(monkeypatch, extraction=HQ)
    monkeypatch.setenv(monitor.SWITCH, "true")
    _, watched = run(monkeypatch, extraction=HQ)
    assert watched == calls and "flex" in repr(calls).lower()


def test_it_overrides_the_switch_that_skips(monkeypatch):
    """With both switches on, a company the skipping rule would limit is still researched in full."""
    async def limits(*_a, **_k):
        return dict(LIMITED)

    jobs(monkeypatch, looked("none", stages=STATES_NONE))
    monkeypatch.setattr(research_gate, "check", limits)
    monkeypatch.setenv(research_gate.SWITCH, "true")
    _, calls = run(monkeypatch, extraction=HQ)
    assert [c["search"] for c in calls] == [False]                  # alone, it does skip
    monkeypatch.setenv(monitor.SWITCH, "true")
    company, calls = run(monkeypatch, extraction=HQ)
    assert [c["search"] for c in calls] == [False, True]
    assert research_gate.KEY not in company.research_outcomes
    assert company.research_outcomes[monitor.KEY]["would_hold"]["all_unconfirmed"] is True


def test_the_check_comes_before_the_search_and_hands_over_no_searcher(monkeypatch):
    monkeypatch.setenv(monitor.SWITCH, "true")
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "true")               # even with paid job search on
    seen = jobs(monkeypatch)
    company, calls = run(monkeypatch, extraction=HQ, queries=4)
    assert len(seen) == 1 and seen[0]["kwargs"] == {}
    assert seen[0]["company"] is not company and company.careers_url is None
    record = company.research_outcomes[monitor.KEY]
    assert record["spent_at_check"]["requests"] == 1 and record["spent_at_check"]["queries"] == 0
    assert record["paid_after_check"]["requests"] == len(calls) - 1
    assert record["paid_after_check"]["queries"] == 4 * sum(c["search"] for c in calls)
    state = company.research_outcomes["_v2"]
    assert record["paid_after_check"]["usd"] == pytest.approx(
        state["spent_usd"] - record["spent_at_check"]["usd"], abs=1e-5)


def test_a_check_that_fails_or_hangs_is_noted_and_holds_nothing(monkeypatch):
    monkeypatch.setenv(monitor.SWITCH, "true")
    jobs(monkeypatch, error=OSError("down"))
    company, calls = run(monkeypatch, extraction=HQ)
    record = company.research_outcomes[monitor.KEY]
    assert (record["checked"], record["why"], record["error"]) == (False, "check_failed", "OSError")
    assert not any(record["would_hold"].values()) and any(c["search"] for c in calls)

    async def hangs(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(ats, "detect_for_company", hangs)
    monkeypatch.setattr(monitor, "CHECK_TIMEOUT_SECONDS", 0.05)
    company, calls = run(monkeypatch, extraction=HQ)
    assert company.research_outcomes[monitor.KEY]["why"] == "check_failed" and any(c["search"] for c in calls)


def test_what_the_check_downloads_is_not_seen_by_the_job_discovery_that_follows(monkeypatch, tmp_path):
    """A page that failed during the check must not be remembered as failed for an hour."""
    monkeypatch.setattr(http, "CACHE_DIR", tmp_path)
    answers = {"/shared": [200, 200], "/careers": [403, 200]}
    asked: list[str] = []

    def reply(request):
        asked.append(request.url.path)
        return httpx.Response(answers[request.url.path].pop(0), text=f"page {len(asked)}")

    async def go():
        async with http.Fetcher("test", per_host_delay=0) as fetcher:
            fetcher._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
            await fetcher.get("https://northwind.com/shared")
            before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
            with http.scratch_cache() as folder:
                assert await fetcher.get("https://northwind.com/shared") == (200, "page 1")      # shared cache is read
                assert (await fetcher.get("https://northwind.com/careers"))[0] == 403
                assert (await fetcher.get("https://northwind.com/careers"))[0] == 403            # and kept inside
            assert not folder.exists()
            assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
            assert (await fetcher.get("https://northwind.com/careers"))[0] == 200

    asyncio.run(go())
    assert asked == ["/shared", "/careers", "/careers"]


def test_the_check_runs_inside_the_scratch_cache(monkeypatch):
    inside: list = []

    async def look(company):
        inside.append(http._SCRATCH.get())
        return load_config(), company, looked()

    monkeypatch.setattr(research_gate, "look", look)
    monkeypatch.setenv(monitor.SWITCH, "true")
    run(monkeypatch, extraction=HQ)
    assert inside[0] is not None and http._SCRATCH.get() is None


# --- what it decides ------------------------------------------------------------------------------

def decide(result, *, company=None, readable=True, settled=pipeline_v2.settled):
    return monitor.decide(load_config(), company or Company(domain="northwind.com", name="Northwind"), result,
                          site_readable=readable, settled=settled, now=NOW)


EVERYTHING = lambda _company, _field: True      # noqa: E731  (the pages answered every scoring input)


def test_confirmed_openings_are_never_held():
    record = decide(looked("confirmed", [posting(t) for t in ENGINEERS]))
    assert record["openings"] == 6 and record["why"] is None and not any(record["would_hold"].values())


def test_a_readable_company_without_openings_is_held_by_both_rules_when_tier_c_is_out_of_reach():
    record = decide(looked(causes=["no_careers_page"]), settled=EVERYTHING)
    assert record["best_possible_tier"] == "D" and record["why"] == "no_openings_found"
    assert record["would_hold"] == {"readable_sites": True, "all_unconfirmed": True}


def test_the_careful_rule_never_holds_what_could_still_reach_tier_c(monkeypatch):
    monkeypatch.setattr(research_gate, "ceiling", lambda *_a: "C")
    assert decide(looked())["would_hold"] == {"readable_sites": False, "all_unconfirmed": True}


@pytest.mark.parametrize("result,readable,why,unreadable", [
    (looked(), False, "site_unreadable", True),
    (looked(inaccessible=1), True, "source_unreadable", True),
    (looked(stages={"careers_page": {"status": "unreachable"}}), True, "careers_page_unreachable", True),
    (looked(causes=["roles_unconfirmed"]), True, "roles_unconfirmed", False),
    (looked(), True, "no_openings_found", False),
])
def test_an_unreadable_source_is_named_and_never_called_no_openings(result, readable, why, unreadable):
    record = decide(result, readable=readable, settled=EVERYTHING)
    assert (record["why"], record["unreadable"]) == (why, unreadable)
    assert record["would_hold"]["readable_sites"] is readable


def test_our_own_technical_error_holds_nothing():
    record = decide(looked(outcome="failed_technical_error"), settled=EVERYTHING)
    assert record["why"] == "technical_error" and not any(record["would_hold"].values()) and not record["unreadable"]


def test_openings_are_labelled_before_they_are_scored(monkeypatch):
    """Unlabelled openings score up to ten points low, which would hold companies that qualify."""
    jobs(monkeypatch, looked("confirmed", [posting("Senior Software Engineer")]))
    _, _, result = asyncio.run(research_gate.look(Company(domain="northwind.com", name="Northwind")))
    assert result.postings[0].practice_area and result.postings[0].delivery_fit


def test_the_copy_holds_what_the_pages_said_and_research_keeps_holding_it_back(monkeypatch):
    company = Company(domain="northwind.com", name="Northwind")
    accepted: list = []
    monkeypatch.setattr(recovery, "accept_model_reported",
                        lambda c, data, fields, redirects: accepted.append((c, recovery.holding(), data)) or [])
    recovery.hold_model_reported(True)
    try:
        copied = monitor.with_page_answers(company, [{"data": {"industry": "Software"}, "fields": ["industry"], "redirects": {}}])
        assert recovery.holding()
    finally:
        recovery.hold_model_reported(False)
    assert accepted == [(copied, False, {"industry": "Software"})] and copied is not company
    assert company.research_outcomes == {}


def test_a_value_the_page_check_could_not_confirm_still_counts_as_said(monkeypatch):
    """Research keeps such a value on the model's word in the end, so the check must not treat it as
    unknown: that would make Tier C look reachable and understate what the careful rule holds."""
    monkeypatch.setenv(monitor.SWITCH, "true")
    seen = jobs(monkeypatch)
    said = "Northwind plans freight capacity for grocery chains across three continents."
    company, _ = run(monkeypatch, extraction={**HQ, "description": said, "description_source_url": ABOUT,
                                              "description_excerpt": "words that are not on the page"})
    checked = seen[0]["company"]
    assert checked.description == said and pipeline_v2.settled(checked, "description")
    assert company.research_outcomes["description"]["verification"] == "model_reported"
    assert company.research_outcomes[monitor.KEY]["best_possible_tier"] == "D"
    assert company.research_outcomes[monitor.KEY]["would_hold"]["readable_sites"] is True


# --- restarts and reused research -----------------------------------------------------------------

def observe(company, *, state=None, searched=False, refreshing=False):
    asyncio.run(monitor.observe(company, run_id=RUN, site_readable=True, pending=[], settled=pipeline_v2.settled,
                                state=state or {}, searched=searched, refreshing=refreshing))
    return company.research_outcomes[monitor.KEY]


def test_a_restart_keeps_the_first_check_and_goes_on_counting_what_was_paid(monkeypatch):
    seen = jobs(monkeypatch)
    company = Company(domain="northwind.com", name="Northwind")
    observe(company, state={"spent_usd": 0.02, "search_queries": 0, "requests": 1})
    monitor.note_paid(company, {"spent_usd": 0.22, "search_queries": 14, "requests": 2})
    restored = Company.model_validate(company.model_dump(mode="json"))
    observe(restored, state={"spent_usd": 0.22, "search_queries": 14, "requests": 2}, searched=True)
    monitor.note_paid(restored, {"spent_usd": 0.32, "search_queries": 20, "requests": 3, "unpriced_requests": 1})
    record = restored.research_outcomes[monitor.KEY]
    assert len(seen) == 1 and record["checked"] is True
    assert record["paid_after_check"] == {"usd": 0.3, "queries": 20, "requests": 2, "unpriced": 1}


@pytest.mark.parametrize("kwargs,why", [({"searched": True}, "searched_before_the_check"),
                                        ({"refreshing": True}, "stored_research_reused")])
def test_a_company_that_cannot_be_checked_beforehand_says_so(monkeypatch, kwargs, why):
    seen = jobs(monkeypatch)
    record = observe(Company(domain="northwind.com"), **kwargs)
    assert (record["checked"], record["why"]) == (False, why) and not seen and not any(record["would_hold"].values())


def test_a_person_who_asked_for_full_research_is_not_second_guessed(monkeypatch):
    jobs(monkeypatch)
    company = Company(domain="northwind.com")
    company.research_outcomes[research_gate.KEY] = {"full_requested": True}
    assert observe(company)["why"] == "full_research_requested"


def test_the_note_is_not_part_of_the_research_history():
    plain = Company(domain="northwind.com", name="Northwind")
    noted = plain.model_copy(deep=True)
    noted.research_outcomes[monitor.KEY] = {"checked": True, "seconds": 3.2}
    built = [snapshots.build(c, [], assessment=None, contacts=[], as_of=NOW).snapshot for c in (plain, noted)]
    assert built[0] == built[1]


# --- the report -----------------------------------------------------------------------------------

def check(hold=(), *, why="no_openings_found", usd=0.3, queries=14, before="D", readable=True, unreadable=False,
          problem=None, openings=0, run_id=RUN, **extra):
    return {"version": 1, "run_id": run_id, "checked": True, "why": why if hold else None, "openings": openings,
            "site_readable": readable, "unreadable": unreadable, "source_problem": problem, "tier_before_search": before,
            "would_hold": {r: r in hold for r in monitor.RULES}, "seconds": 10.0, "model_requests": 0,
            "paid_after_check": {"usd": usd, "queries": queries, "requests": 1, "unpriced": 0}, **extra}


BOTH = monitor.RULES
WIDE = ("all_unconfirmed",)


def saved(conn, domain, tier, record, *, signal="unknown", status="scored", outside=False, run_id=RUN):
    conn.upsert("scores", [{"domain": domain, "run_id": run_id, "score": {"A": 80, "B": 60, "C": 40, "D": 10}[tier],
                            "tier": tier, "scored_at": "2026-12-31T00:00:00"}], on_conflict="domain,run_id")
    outcomes = {monitor.KEY: record} if record else {}
    if outside:
        outcomes["_geography"] = {run_id: "headquartered in Texas"}
    conn.upsert("companies", [{"domain": domain, "status": status, "hiring_signal": signal,
                               "research_outcomes": outcomes}], on_conflict="domain")


@pytest.fixture
def conn():
    conn = FakeConn()
    saved(conn, "kept-a.com", "A", check(openings=5), signal="confirmed")
    saved(conn, "kept-c.com", "C", check(openings=2), signal="confirmed")
    saved(conn, "readable-d.com", "D", check(BOTH))
    saved(conn, "blocked-d.com", "D", check(WIDE, why="site_unreadable", readable=False, unreadable=True, usd=0.6, queries=30))
    saved(conn, "missed-b.com", "B", check(WIDE, why="source_unreadable", unreadable=True, problem="source_unreadable",
                                           usd=0.5, queries=20), signal="confirmed")
    saved(conn, "texas-b.com", "B", check(BOTH, usd=0.2, queries=10), outside=True)
    saved(conn, "reused.com", "C", {**monitor._not_checked("stored_research_reused"), "run_id": RUN})
    saved(conn, "older.com", "D", check(BOTH, run_id="disc-other"))
    return conn


def test_the_report_adds_up(conn):
    found = monitor.report(conn, [RUN])
    assert (found["scored"], found["checked"], found["qualified"], found["qualified_not_checked"]) == (8, 6, 3, 1)
    assert found["not_checked"] == {"stored_research_reused": 1, "not_monitored": 1}
    assert found["paid_after_check"] == {"usd": 2.2, "queries": 102, "requests": 6, "unpriced": 0}
    assert found["tiers"] == {"A": 1, "B": 2, "C": 1, "D": 2} and found["check"]["model_requests"] == 0

    careful, wide = (found["rules"][r] for r in monitor.RULES)
    assert (careful["would_hold"], careful["saving"]["usd"], careful["saving"]["queries"]) == (2, 0.5, 24)
    assert careful["missed_qualified"] == [] and careful["within_pass_mark"] and careful["qualified_kept"] == 3
    assert (wide["would_hold"], wide["would_research"], wide["saving"]["usd"], wide["saving_percent"]) == (4, 2, 1.6, 72.7)
    assert [m["domain"] for m in wide["missed_qualified"]] == ["missed-b.com"]       # not the one outside the run
    assert wide["missed_by_tier"] == {"B": 1} and not wide["within_pass_mark"] and wide["qualified_kept"] == 2
    assert wide["tier_changes"] == {"B->D": 2} and wide["tiers"] == {"A": 1, "B": 0, "C": 1, "D": 4}

    assert found["unreadable"]["count"] == 2
    assert found["unreadable"]["by_reason"] == {"site_unreadable": 1, "source_unreadable": 1}
    assert [c["domain"] for c in found["openings_found_only_later"]] == ["missed-b.com"]


def test_a_disqualified_company_is_not_a_missed_prospect():
    conn = FakeConn()
    saved(conn, "dq.com", "B", check(BOTH), status="disqualified")
    assert monitor.report(conn, [RUN])["rules"]["all_unconfirmed"]["missed_qualified"] == []


@pytest.mark.parametrize("tiers,passes", [("C", True), ("CC", False), ("B", False), ("A", False), ("", True)])
def test_the_pass_mark(tiers, passes):
    conn = FakeConn()
    for n, tier in enumerate(tiers):
        saved(conn, f"c{n}.com", tier, check(BOTH))
    assert monitor.report(conn, [RUN])["rules"]["readable_sites"]["within_pass_mark"] is passes


def test_several_runs_are_added_together_and_an_empty_one_is_fine(conn):
    saved(conn, "second.com", "C", check(BOTH, run_id="disc-monitor-2"), run_id="disc-monitor-2")
    found = monitor.report(conn, [RUN, "disc-monitor-2", RUN])
    assert found["runs"] == [RUN, "disc-monitor-2"] and found["scored"] == 9
    empty = monitor.report(conn, ["disc-none"])
    assert empty["scored"] == 0 and empty["rules"]["readable_sites"]["saving_percent"] is None


def test_the_report_only_reads_and_asks_for_no_whole_research_record(conn, monkeypatch):
    asked: list = []
    real = conn.select

    def select(table, **kwargs):
        asked.append((table, kwargs["select"]))
        return real(table, **kwargs)

    def refuse(*_a, **_k):
        raise AssertionError("the report wrote something")

    monkeypatch.setattr(conn, "select", select)
    for name in ("upsert", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(conn, name, refuse, raising=False)
    monitor.report(conn, [RUN])
    assert [t for t, _ in asked] == ["scores", "companies"]
    assert not any(column == "research_outcomes" for _, columns in asked for column in columns.split(","))


def test_a_failing_report_never_stops_the_run(monkeypatch):
    monkeypatch.setenv(monitor.SWITCH, "true")
    broken = SimpleNamespace(select=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("down")))
    assert monitor.run_summary(broken, RUN) == {"runs": [RUN], "error": "RuntimeError"}


def test_the_run_result_carries_it_only_when_it_ran():
    stats = discover.DiscoveryStats(region="GA", run_id=RUN)
    assert "jobs_first_monitor" not in stats.as_dict()
    stats.jobs_first_monitor = {"checked": 1}
    assert stats.as_dict()["jobs_first_monitor"] == {"checked": 1}


def test_the_command_prints_the_comparison(conn, monkeypatch):
    monkeypatch.setattr(cli.db, "connect", lambda: conn)
    monkeypatch.setattr(conn, "close", lambda: None, raising=False)
    shown = CliRunner().invoke(cli.app, ["jobs-first-report", RUN])
    assert shown.exit_code == 0 and "missed-b.com" in shown.output and "Unreadable sources: 2" in shown.output
    raw = CliRunner().invoke(cli.app, ["jobs-first-report", RUN, "--json"])
    assert len(json.loads(raw.output)["companies"]) == 8


# --- the whole run --------------------------------------------------------------------------------

def test_a_finished_run_reports_once_its_companies_are_scored(monkeypatch):
    """The report is made from the saved scores, after scoring and before the export."""
    from test_dedupe import _Env
    env = _Env(monkeypatch, FakeConn())
    env.found = [("alpha.com", "Alpha Works"), ("bravo.com", "Bravo Works")]

    async def scores(_cfg, companies, conn_, run_id, **_kw):
        for c in companies:
            saved(conn_, c.domain, "D", check(BOTH, run_id=run_id), run_id=run_id)
        return SimpleNamespace(tiers={}, companies=len(companies))

    monkeypatch.setattr(discover.pipeline, "run", scores)
    monkeypatch.setenv(monitor.SWITCH, "true")
    stats = env.run(RUN, limit=2)
    assert (stats.jobs_first_monitor["checked"], stats.jobs_first_monitor["paid_after_check"]["queries"]) == (2, 28)
