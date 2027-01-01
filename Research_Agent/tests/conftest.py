from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def disable_external_gemini_scheduler(monkeypatch, request):
    if Path(request.node.path).name == "test_gemini_queue.py":
        return
    from csg import gemini_queue
    monkeypatch.setattr(gemini_queue, "_reserve", lambda: {"wait_seconds": 0, "current_rpm": 0.5})
    monkeypatch.setattr(gemini_queue, "_record", lambda *_args, **_kwargs: {"current_rpm": 0.5})


# --- Moved-domain screen -------------------------------------------------------
# The free pre-research check reads a home page. Offline tests only run it with a fetcher of their own.
@pytest.fixture(autouse=True)
def offline_site_screen(monkeypatch):
    from csg import site_screen
    real = site_screen.screen

    async def screen(candidates, fetcher=None):
        return await real(candidates, fetcher) if fetcher is not None else {}

    monkeypatch.setattr(site_screen, "screen", screen)


# The headquarters check reads the company's own pages and then searches: off unless a test turns it on with fakes.
@pytest.fixture(autouse=True)
def offline_hq_check(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_CHECK_HQ", "false")


# The fit check reads front pages and careers pages: off unless a test turns it on with fakes.
@pytest.fixture(autouse=True)
def offline_fit_check(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_CHECK_FIT", "false")


# --- ATS detection retry delay -----------------------------------------------
# A board check that failed on a throttle or an outage is asked once more after a pause
# (csg.ats.diagnostics). Tests answer 429/5xx from fakes, so they never wait for it.

@pytest.fixture(autouse=True)
def no_ats_retry_wait(monkeypatch):
    from csg.ats import diagnostics
    monkeypatch.setattr(diagnostics, "RETRY_DELAY_SECONDS", 0)


# --- Snapshot lineage stand-in ----------------------------------------------
# Tests whose fake database has no migration-017 functions opt in to this. The
# real behaviour is covered by test_snapshots.py and, against a disposable
# PostgreSQL, test_snapshots_postgres.py.

@pytest.fixture
def lineage_ok(monkeypatch):
    from csg import db, snapshots

    captured: list[tuple[str, str]] = []

    def capture(conn, company, *args, **kwargs):
        captured.append((company.domain, kwargs["reason"]))
        return snapshots.Snapshot(f"snapshot-{len(captured)}", 1, False)

    def record_score(conn, run_id, result, snapshot, postings, cfg, **kwargs):
        result.metrics["lineage"] = {"status": snapshots.RECORDED, "snapshot_id": snapshot.snapshot_id}
        db.save_score(conn, run_id, result)

    monkeypatch.setattr(snapshots, "capture", capture)
    monkeypatch.setattr(snapshots, "capture_stored", capture)
    monkeypatch.setattr(snapshots, "record_score", record_score)
    monkeypatch.setattr(snapshots, "score_exists", lambda *args: False)
    return captured


# --- Readiness gate stand-ins -----------------------------------------------
# Tests about something other than the gate itself opt in to an open gate.
# The gate's own rules are covered by test_handoff_gate.py.

@pytest.fixture
def gate_open(monkeypatch):
    from csg import db, handoff
    from csg.models import Company

    monkeypatch.setattr(db, "get_company", lambda conn, domain: Company(domain=domain))
    monkeypatch.setattr(handoff, "hold_reasons", lambda *args, **kwargs: [])


@pytest.fixture
def handoff_ready(monkeypatch):
    from csg import db, handoff

    monkeypatch.setattr(db, "get_company", lambda conn, domain: None)
    monkeypatch.setattr(db, "get_qualification", lambda *args: None)
    monkeypatch.setattr(handoff, "decide", lambda *args, **kwargs: handoff.Decision(True, []))


# --- Provider telemetry isolation -------------------------------------------
# usage_tracker and diagnostics write through a daemon thread per event. A
# test that exercises a provider call site therefore keeps writing after the
# test (and after any function-scoped db monkeypatch) is torn down, which is
# how fake domains like acme.com/slow.example ended up in the live api_usage
# and research_diagnostic_events tables. Isolation has to live for the whole
# session and be checked when the write happens, not installed per test.
#
# Tests that assert on the persisted row opt back into the real writer
# explicitly (`_persist_row` / `_persist_event`) inside their own fixture.

@pytest.fixture(scope="session")
def isolated_usage_rows():
    from csg import usage_tracker

    rows: list[dict] = []
    original = usage_tracker._write_row
    usage_tracker._write_row = rows.append
    try:
        yield rows
    finally:
        usage_tracker._write_row = original


@pytest.fixture(scope="session")
def isolated_diagnostic_events():
    from csg import diagnostics

    events: list[dict] = []
    original = diagnostics._write_event
    diagnostics._write_event = events.append
    try:
        yield events
    finally:
        diagnostics._write_event = original


@pytest.fixture(autouse=True)
def isolate_provider_telemetry(isolated_usage_rows, isolated_diagnostic_events):
    """Offline tests must never write provider telemetry to a live database."""
    return None


# --- Official-site profiler isolation ---------------------------------------
# Enrichment now also runs a deterministic pass over the company's own public
# pages. Tests are offline by default, so the pass is stubbed out unless the
# test explicitly opts in; a test that exercises the profiler also injects its
# own fake fetcher, so even opted-in tests make no real requests.

@pytest.fixture
def enable_official_site_profile():
    """Opt in to the real official-site profiler (with a fake fetcher)."""
    return None


@pytest.fixture(autouse=True)
def disable_official_site_network(request, monkeypatch):
    if "enable_official_site_profile" in request.fixturenames:
        return
    from csg.discovery import site_profile

    async def _disabled(*_args, **_kwargs):
        return None

    monkeypatch.setattr(site_profile, "profile_official_site", _disabled)


# --- Page confirmation isolation --------------------------------------------
# Tests never read real source pages; page confirmation's own tests supply a
# fetcher of their own.

@pytest.fixture(autouse=True)
def disable_page_confirmation_network(monkeypatch):
    from csg import page_confirmation
    from csg.discovery import site_profile

    class _Offline:
        async def fetch(self, url, **_options):
            return site_profile.FetchedPage(url=url, error="offline_test")

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr(page_confirmation, "new_fetcher", _Offline)


# --- Parallel-stage mode isolation -------------------------------------------
# research.PARALLEL_STAGES is read once from RESEARCH_PARALLEL_STAGES at
# import time, so a value left set in the shell environment (e.g. while
# manually verifying the parallel path) silently flips every test in the
# session, including ones that mock the sequential _enrich_stage contract and
# never asked for parallel mode. Pin it to the shipped default here so the
# ambient environment can never affect a test; tests that want parallel mode
# opt in explicitly via their own fixture (see test_research_phase2.py's
# `parallel_stages`), which overrides this with monkeypatch as usual.

@pytest.fixture(autouse=True)
def default_sequential_stage_mode(monkeypatch):
    from csg.discovery import research

    monkeypatch.setattr(research, "PARALLEL_STAGES", False)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGES", False)


# --- Company identity isolation -----------------------------------------------
# Enrichment reads the company's own home page once to learn about a rebrand.
# Tests are offline, so that read is a no-op unless the test opts in (and then
# supplies its own fetcher).

@pytest.fixture
def enable_identity_resolution():
    """Opt in to the real home-page read (with a fake fetcher)."""
    return None


@pytest.fixture(autouse=True)
def disable_identity_network(request, monkeypatch):
    if "enable_identity_resolution" in request.fixturenames:
        return
    from csg import aliases
    from csg.discovery import research

    async def _none(company, fetcher=None):
        return aliases.stored_aliases(company)

    monkeypatch.setattr(aliases, "resolve_identity", _none)
    monkeypatch.setattr(research, "resolve_identity", _none)



# --- Official-site crawl isolation --------------------------------------------
# The crawl that runs before the model is asked fetches real sites. Tests are
# offline: it is off unless a test opts in with its own fetcher.

@pytest.fixture(autouse=True)
def disable_site_first(monkeypatch):
    from csg.discovery import research

    monkeypatch.setattr(research, "SITE_FIRST", False)


# The independent re-ask of an ungrounded stage (csg/reground.py) adds provider requests, so the
# older suites that count requests keep the pipeline they were written for. tests/test_reground.py
# turns it on explicitly.

@pytest.fixture(autouse=True)
def disable_reground(monkeypatch):
    from csg import reground

    monkeypatch.setattr(reground, "ENABLED", False)


# The planned follow-up question (csg/coverage.py) adds a provider request and
# search instructions to every prompt, so the older suites that count requests
# keep the pipeline they were written for. tests/test_completeness.py turns it
# on explicitly.

@pytest.fixture(autouse=True)
def disable_coverage_gap(monkeypatch):
    from csg import coverage

    monkeypatch.setattr(coverage, "ENABLED", False)
    monkeypatch.setattr(coverage, "SPLIT", False)


# A stage with no usable answer is asked once more, which changes request counts
# in the older suites too. tests/test_nothing_lost.py turns it on explicitly.

@pytest.fixture(autouse=True)
def disable_stage_retry(monkeypatch):
    from csg.discovery import research

    monkeypatch.setattr(research, "STAGE_RETRIES", 0)


# --- Grounded job search ----------------------------------------------------
# Job discovery's last-resort source makes a (paid) Gemini call. The entry points
# that run it build their searcher from the environment, so a developer's real
# GEMINI_API_KEY would otherwise let a test that runs discovery end to end reach
# the live API. It is off for every test; a test that needs a searcher hands one in.

@pytest.fixture(autouse=True)
def no_live_job_search(monkeypatch):
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "false")


# --- Browser rendering --------------------------------------------------------
# Detection opens a script-drawn careers page in a headless browser when Playwright is installed (``csg.js_render``).
# No test may start one by accident: it is off for every test; the tests of rendering hand in a stand-in
# (or, for the real-browser tests in test_js_render.py and test_egress.py, skipped without Chromium, start their own).

@pytest.fixture(autouse=True)
def no_browser_rendering(monkeypatch):
    monkeypatch.setenv("RESEARCH_JS_RENDER", "false")
