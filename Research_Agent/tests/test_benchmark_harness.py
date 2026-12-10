"""Phase 3.1: the benchmark harness's hard Gemini call-budget enforcement.

``scripts/benchmark_research_parallel.py`` is not part of the installed
``csg`` package (it is a standalone script, never imported by product
code), so these tests load it the same way the script loads ``csg``: by
inserting its own directory onto ``sys.path``. This mirrors the harness's
own import of ``csg.discovery.research`` rather than packaging the script.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import benchmark_research_parallel as bench  # noqa: E402
from csg.discovery import research  # noqa: E402
from csg.models import Company  # noqa: E402


@pytest.fixture(autouse=True)
def quiet_logs(monkeypatch):
    monkeypatch.setattr(research, "log_event", lambda *_args, **_kwargs: None)


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)


@pytest.fixture
def dry_run_harness(monkeypatch):
    """Install the harness's dry-run fakes the same way its own ``main()``
    does for ``--mode dry-run``, but through ``monkeypatch`` so every patch
    (the fake Gemini client, the stubbed scheduler, telemetry no-ops, the
    disabled site profiler) is reverted after the test -- unlike calling
    ``bench._install_dry_run_client``/``_install_dry_run_queue``/etc.
    directly, which is what the real CLI process does and never needs to
    undo, but which would otherwise leak a patched
    ``gemini_queue._reserve``/``research.generate_content_async`` into every
    test file collected after this one.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "dry-run-test-key")

    call_log: list[str] = []

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs.get("contents") or ""
                call_log.append(prompt)
                return bench._fake_response(json.dumps(bench._synthetic_payload(prompt)))

    from csg.discovery import gemini_keys as gemini_keys_module
    from csg import gemini_queue, usage_tracker, diagnostics
    from csg.discovery import site_profile

    monkeypatch.setattr(gemini_keys_module, "make_gemini_client", lambda _key: FakeClient())
    monkeypatch.setattr(gemini_queue, "_reserve", lambda: {"wait_seconds": 0.0, "current_rpm": 0.5})
    monkeypatch.setattr(gemini_queue, "_record", lambda *_a, **_k: {"current_rpm": 0.5})
    monkeypatch.setattr(usage_tracker, "_write_row", lambda _row: None)
    monkeypatch.setattr(diagnostics, "_write_event", lambda _row: None)

    async def _disabled_profile(*_args, **_kwargs):
        return None

    monkeypatch.setattr(site_profile, "profile_official_site", _disabled_profile)
    return call_log


@pytest.fixture
def budget_tracker_env(monkeypatch):
    """Install a CallBudgetTracker-compatible environment with a fake
    gemini_queue._generate_content_async_impl-style retry loop, so tests can
    drive the real hook mechanism (gemini_queue._PRE_REQUEST_HOOK) without
    needing a real Gemini client or event loop machinery beyond asyncio."""
    from csg import gemini_queue

    monkeypatch.setattr(gemini_queue, "_PRE_REQUEST_HOOK", None)
    return gemini_queue


def test_tracker_install_counts_every_real_attempt_via_the_hook(budget_tracker_env):
    """attempted is driven by gemini_queue._PRE_REQUEST_HOOK, which fires
    once per real attempt -- not once per outer generate_content_async call."""
    tracker = bench.CallBudgetTracker(max_calls=10)
    tracker.install()
    try:
        for _ in range(4):
            budget_tracker_env._PRE_REQUEST_HOOK()
    finally:
        tracker.uninstall()

    assert tracker.attempted == 4


def test_tracker_counts_internal_retries_invisible_to_the_outer_call(
    budget_tracker_env,
):
    """The exact gap the Phase 3.1 review found: an outer
    generate_content_async call whose own internal retry loop re-sends the
    real request several times (RPM/TPM/temporary-capacity retries, or
    empty-grounding retries) must have every one of those attempts counted,
    not just one per outer call."""
    real_generate_content_async = research.generate_content_async
    tracker = bench.CallBudgetTracker(max_calls=None)
    tracker.install()  # captures the real generate_content_async as "original"

    async def fake_original_with_internal_retries(request, **kwargs):
        # Mirrors _generate_content_async_impl's own retry loop: each
        # iteration calls the pre-request hook, exactly as the real
        # implementation does immediately before awaiting the request --
        # this is install()'s wrapped "original" being replaced, not
        # research.generate_content_async itself (which install() already
        # pointed at the tracker's own outer wrapper).
        for _attempt in range(3):
            if budget_tracker_env._PRE_REQUEST_HOOK is not None:
                budget_tracker_env._PRE_REQUEST_HOOK()
        return SimpleNamespace(usage_metadata=None)

    tracker._original_generate_content_async = fake_original_with_internal_retries

    try:
        asyncio.run(research.generate_content_async(lambda: None, call_kind="test"))
    finally:
        # tracker.uninstall() would restore research.generate_content_async
        # to tracker._original_generate_content_async -- which this test
        # just overwrote with the fake above -- so it must not be trusted to
        # undo this patch; restore the true original directly instead, the
        # same hazard test_tracker_refuses_the_call_that_would_exceed_the_
        # ceiling (pre-rewrite) hit and the Phase 3.1 review flagged.
        research.generate_content_async = real_generate_content_async
        from csg import gemini_queue
        gemini_queue._PRE_REQUEST_HOOK = tracker._original_hook

    # One outer call, three internal attempts -- attempted must be 3, not 1.
    assert tracker.attempted == 3
    assert tracker.succeeded == 1
    assert tracker.failed == 0


def test_tracker_refuses_the_attempt_that_would_exceed_the_ceiling(budget_tracker_env):
    """The ceiling is checked *before* each real attempt -- the attempt that
    would cross it raises immediately from inside the hook, before any
    request is sent, regardless of which outer call it came from."""
    tracker = bench.CallBudgetTracker(max_calls=2)
    tracker.install()
    try:
        budget_tracker_env._PRE_REQUEST_HOOK()
        budget_tracker_env._PRE_REQUEST_HOOK()
        with pytest.raises(bench.CallBudgetExceeded):
            budget_tracker_env._PRE_REQUEST_HOOK()
    finally:
        tracker.uninstall()

    assert tracker.attempted == 2


def test_tracker_ceiling_holds_under_real_concurrent_attempts(budget_tracker_env):
    """Several concurrent coroutines all calling the hook at once (the real
    shape of financials/profile overlapping) can never push attempted past
    the ceiling -- asyncio's single-threaded scheduling means the hook's own
    check-then-increment can never interleave between two callers, since
    neither statement awaits."""
    tracker = bench.CallBudgetTracker(max_calls=5)
    tracker.install()

    refused = 0
    allowed = 0

    async def caller():
        nonlocal refused, allowed
        # A real await before calling the hook, so callers are genuinely
        # interleaved by the event loop rather than running one at a time
        # just because nothing yields between them.
        await asyncio.sleep(0)
        try:
            budget_tracker_env._PRE_REQUEST_HOOK()
            allowed += 1
        except bench.CallBudgetExceeded:
            refused += 1

    async def run_all():
        await asyncio.gather(*[caller() for _ in range(20)])

    try:
        asyncio.run(run_all())
    finally:
        tracker.uninstall()

    assert tracker.attempted == 5
    assert allowed == 5
    assert refused == 15
    assert allowed + refused == 20


def test_call_budget_exceeded_is_not_caught_as_a_plain_exception():
    """CallBudgetExceeded must be a BaseException, not Exception, so the
    research pipeline's own `except Exception` failure-handling (which
    exists to absorb real Gemini errors into a recorded stage failure)
    cannot accidentally swallow a hard local budget stop."""
    assert issubclass(bench.CallBudgetExceeded, BaseException)
    assert not issubclass(bench.CallBudgetExceeded, Exception)

    caught_as_exception = False
    try:
        try:
            raise bench.CallBudgetExceeded("stop")
        except Exception:
            caught_as_exception = True
    except bench.CallBudgetExceeded:
        pass
    assert caught_as_exception is False


def test_old_parallel_mode_propagates_budget_exceeded_during_identity(
    dry_run_harness, monkeypatch,
):
    """Regression test for the Phase 3.1 review finding: the old
    PARALLEL_STAGES path (run_identity_financials_profile_in_parallel) used
    to swallow CallBudgetExceeded raised during identity's own solo fetch
    via a bare `except BaseException: pass`, letting financials/profile
    launch anyway. It must now propagate and stop the company's enrichment
    before financials/profile are even started."""
    monkeypatch.setattr(research, "PARALLEL_STAGES", True)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGES", False)

    tracker = bench.CallBudgetTracker(max_calls=0)  # exhausted before the 1st attempt
    tracker.install()

    started_stages: list[str] = []
    real_fetch_stage = research._fetch_stage

    async def spying_fetch_stage(company, stage, fields, prompt, **kwargs):
        started_stages.append(stage)
        return await real_fetch_stage(company, stage, fields, prompt, **kwargs)

    monkeypatch.setattr(research, "_fetch_stage", spying_fetch_stage)

    company = Company(domain="acme.com", name="Acme")
    try:
        with pytest.raises(bench.CallBudgetExceeded):
            asyncio.run(research.enrich_company_firmographics(company))
    finally:
        tracker.uninstall()

    # identity's fetch was attempted (and hit the hook, which raised before
    # any real request), but financials/profile were never even launched.
    assert started_stages == ["identity"]


def test_run_benchmark_stops_before_exceeding_the_budget(dry_run_harness):
    """A low --max-calls stops the whole benchmark run early, keeps the
    results already completed, and never lets attempted exceed max_calls."""
    domains = [f"benchmark-company-{i}.test" for i in range(3)]
    report = asyncio.run(
        bench.run_benchmark(domains, stage_modes=("sequential",), max_calls=5),
    )

    assert report["call_budget"]["attempted"] <= 5
    assert report["budget_exceeded"] is True
    assert len(report["sequential"]["per_company"]) < len(domains)
    assert report["skipped_runs"]


def test_run_benchmark_completes_normally_within_budget(dry_run_harness):
    domains = [f"benchmark-company-{i}.test" for i in range(2)]
    report = asyncio.run(
        bench.run_benchmark(domains, stage_modes=("sequential", "parallel"), max_calls=100),
    )

    assert not report.get("budget_exceeded")
    assert len(report["sequential"]["per_company"]) == 2
    assert len(report["parallel"]["per_company"]) == 2
    assert report["call_budget"]["attempted"] <= 100


def test_run_benchmark_reports_attempted_succeeded_failed_retried_separately(dry_run_harness):
    domains = ["benchmark-company-0.test"]
    report = asyncio.run(
        bench.run_benchmark(domains, stage_modes=("sequential",), max_calls=None),
    )

    per_company = report["sequential"]["per_company"][0]
    assert "calls_attempted" in per_company
    assert "calls_succeeded" in per_company
    assert "calls_failed" in per_company
    assert "calls_retried" in per_company
    assert per_company["calls_attempted"] == per_company["calls_succeeded"]
    assert per_company["calls_failed"] == 0


def test_run_benchmark_preserves_incremental_jsonl_on_early_stop(dry_run_harness, tmp_path):
    incremental_out = str(tmp_path / "report.json.jsonl")
    domains = [f"benchmark-company-{i}.test" for i in range(3)]
    report = asyncio.run(
        bench.run_benchmark(
            domains, stage_modes=("sequential",),
            incremental_out=incremental_out, max_calls=5,
        ),
    )

    assert report["budget_exceeded"] is True
    lines = Path(incremental_out).read_text(encoding="utf-8").strip().splitlines()
    completed_in_report = len(report["sequential"]["per_company"])
    assert len(lines) == completed_in_report
    for line in lines:
        record = json.loads(line)
        assert record["domain"] in domains


def test_scheduler_stubbed_in_both_dry_run_and_live_install(monkeypatch):
    """_install_dry_run_queue replaces gemini_queue._reserve/_record so no
    run (dry-run or live) ever reaches the shared Supabase scheduler row."""
    from csg import gemini_queue

    original_reserve = gemini_queue._reserve
    original_record = gemini_queue._record
    try:
        bench._install_dry_run_queue()
        admission = gemini_queue._reserve()
        assert admission == {"wait_seconds": 0.0, "current_rpm": 0.5}
        state = gemini_queue._record(True)
        assert state == {"current_rpm": 0.5}
    finally:
        gemini_queue._reserve = original_reserve
        gemini_queue._record = original_record


def test_stage_mode_helper_sets_exactly_one_flag(monkeypatch):
    monkeypatch.setattr(research, "PARALLEL_STAGES", False)
    monkeypatch.setattr(research, "SAFE_PARALLEL_STAGES", False)

    bench._set_stage_mode("sequential")
    assert research.PARALLEL_STAGES is False
    assert research.SAFE_PARALLEL_STAGES is False

    bench._set_stage_mode("parallel")
    assert research.PARALLEL_STAGES is True
    assert research.SAFE_PARALLEL_STAGES is False

    bench._set_stage_mode("safe-parallel")
    assert research.PARALLEL_STAGES is False
    assert research.SAFE_PARALLEL_STAGES is True


class TestRunOneRejectionDiagnostics:
    """Fix #3 follow-up: _run_one resets rejection diagnostics before each
    company/mode run and captures that run's own counts before anything
    else (the next reset) can touch them."""

    def test_run_one_captures_rejections_from_its_own_run_only(
        self, gemini_keys, monkeypatch,
    ):
        """A rejection recorded by a fake enrich call is captured on the
        result, proving the post-run snapshot is taken before any later
        reset -- not just that the field exists."""

        async def _fake_enrich(company, run_id=None):
            research.record_rejection(
                "identity", "headquarters", research._GROUNDING_UNAVAILABLE_REASON,
            )
            company.research_outcomes["_metrics"] = {
                "stage_metrics": [], "provider_calls": 0,
            }
            return None

        monkeypatch.setattr(research, "enrich_company_firmographics", _fake_enrich)
        monkeypatch.setattr(research, "enrichment_completeness", lambda _c: {})

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.rejection_counts == {
            "identity|headquarters|grounding_unavailable": 1,
        }

    def test_run_one_does_not_leak_rejections_into_the_next_company(
        self, gemini_keys, monkeypatch,
    ):
        """The reset immediately before each run means a second company's
        result never includes the first company's rejections."""
        calls = {"n": 0}

        async def _fake_enrich(company, run_id=None):
            calls["n"] += 1
            if calls["n"] == 1:
                research.record_rejection(
                    "identity", "headquarters", research._GROUNDING_UNAVAILABLE_REASON,
                )
            else:
                research.record_rejection("financials", "revenue", "supporting url is missing")
            company.research_outcomes["_metrics"] = {
                "stage_metrics": [], "provider_calls": 0,
            }
            return None

        monkeypatch.setattr(research, "enrich_company_firmographics", _fake_enrich)
        monkeypatch.setattr(research, "enrichment_completeness", lambda _c: {})

        first = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        second = asyncio.run(bench._run_one("other.test", mode="sequential"))

        assert first.rejection_counts == {
            "identity|headquarters|grounding_unavailable": 1,
        }
        assert second.rejection_counts == {
            "financials|revenue|supporting_url_missing": 1,
        }

    def test_run_one_reports_empty_counts_when_nothing_was_rejected(
        self, gemini_keys, monkeypatch,
    ):
        async def _fake_enrich(company, run_id=None):
            company.research_outcomes["_metrics"] = {
                "stage_metrics": [], "provider_calls": 0,
            }
            return None

        monkeypatch.setattr(research, "enrich_company_firmographics", _fake_enrich)
        monkeypatch.setattr(research, "enrichment_completeness", lambda _c: {})

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.rejection_counts == {}


class TestRunOneGapFillAndFinalStatus:
    """Phase 4 live-benchmark preflight: gap_fill_fields and final_status
    are read off company.research_outcomes safely, never invented, and
    survive JSON/JSONL serialization."""

    @staticmethod
    def _install(monkeypatch, outcomes: dict):
        async def _fake_enrich(company, run_id=None):
            company.research_outcomes.update(outcomes)
            company.research_outcomes.setdefault(
                "_metrics", {"stage_metrics": [], "provider_calls": 0},
            )
            return None

        monkeypatch.setattr(research, "enrich_company_firmographics", _fake_enrich)
        monkeypatch.setattr(research, "enrichment_completeness", lambda _c: {})

    def test_normal_gap_fill_results_are_captured(self, gemini_keys, monkeypatch):
        self._install(monkeypatch, {
            "_gap_attempts": {
                "revenue": {
                    "attempts": 1, "last_status": "accepted_and_mapped",
                    "last_attempt_at": "2026-01-01T00:00:00Z",
                },
                "founders": {"attempts": 1, "last_status": "rejected"},
            },
        })

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.gap_fill_fields == {
            "revenue": {
                "attempts": 1, "last_status": "accepted_and_mapped",
                "last_attempt_at": "2026-01-01T00:00:00Z",
            },
            "founders": {"attempts": 1, "last_status": "rejected"},
        }

    def test_missing_gap_fill_data_yields_empty_dict(self, gemini_keys, monkeypatch):
        """No _gap_attempts key at all (gap-fill never ran) -- not an error."""
        self._install(monkeypatch, {})

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.gap_fill_fields == {}

    def test_malformed_gap_fill_data_is_handled_safely(self, gemini_keys, monkeypatch):
        """A non-dict _gap_attempts value, or a non-dict entry inside it,
        must not raise -- the harness treats the pipeline's own evolving
        output as untrusted."""
        self._install(monkeypatch, {"_gap_attempts": "not-a-dict"})
        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.gap_fill_fields == {}

        self._install(monkeypatch, {
            "_gap_attempts": {
                "revenue": {"attempts": 1, "last_status": "accepted_and_mapped"},
                "founders": "not-a-dict-either",
                123: {"attempts": 1, "last_status": "rejected"},
            },
        })
        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.gap_fill_fields == {
            "revenue": {"attempts": 1, "last_status": "accepted_and_mapped"},
        }

    def test_normal_final_status_is_captured(self, gemini_keys, monkeypatch):
        self._install(monkeypatch, {"_summary": {"status": "needs_review"}})

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.final_status == "needs_review"

    def test_missing_summary_yields_none_not_a_guess(self, gemini_keys, monkeypatch):
        self._install(monkeypatch, {})
        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.final_status is None

    def test_missing_status_key_yields_none_not_a_guess(self, gemini_keys, monkeypatch):
        self._install(monkeypatch, {"_summary": {"other_key": "value"}})
        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.final_status is None

    def test_malformed_summary_is_handled_safely(self, gemini_keys, monkeypatch):
        self._install(monkeypatch, {"_summary": "not-a-dict"})
        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.final_status is None

        self._install(monkeypatch, {"_summary": {"status": 404}})
        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))
        assert result.final_status is None

    def test_both_fields_survive_json_and_jsonl_serialization(
        self, gemini_keys, monkeypatch, tmp_path,
    ):
        self._install(monkeypatch, {
            "_gap_attempts": {
                "revenue": {"attempts": 1, "last_status": "accepted_and_mapped"},
            },
            "_summary": {"status": "complete_with_gaps"},
        })
        incremental_out = str(tmp_path / "report.jsonl")

        result = asyncio.run(
            bench._run_one("acme.test", mode="sequential", incremental_out=incremental_out),
        )

        # Final-report path: report[mode]["per_company"] is built from
        # vars(result) and dumped with json.dumps(..., default=str).
        as_json = json.loads(json.dumps(vars(result), default=str))
        assert as_json["gap_fill_fields"] == {
            "revenue": {"attempts": 1, "last_status": "accepted_and_mapped"},
        }
        assert as_json["final_status"] == "complete_with_gaps"

        # Incremental JSONL path: _append_jsonl wrote exactly one line.
        lines = Path(incremental_out).read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["gap_fill_fields"] == {
            "revenue": {"attempts": 1, "last_status": "accepted_and_mapped"},
        }
        assert record["final_status"] == "complete_with_gaps"


class TestFindSuspectStageTimings:
    """Phase 6 benchmark investigation: a stage's elapsed_ms can never
    legitimately exceed the company's own total_ms (a stage is strictly a
    subset of one company's run), and never legitimately be negative. This
    is the pure detection logic, independent of _run_one's plumbing."""

    def test_normal_timings_are_not_flagged(self):
        reasons = bench._find_suspect_stage_timings(
            total_ms=10_000,
            stage_ms={"identity": 2_000, "financials": 3_000, "profile": 1_500},
        )
        assert reasons == {}

    def test_stage_exceeding_total_is_flagged(self):
        reasons = bench._find_suspect_stage_timings(
            total_ms=865_921,
            stage_ms={"identity": 16_436_718, "financials": 290_061},
        )
        assert "identity" in reasons
        assert "16436718" in reasons["identity"]
        assert "865921" in reasons["identity"]
        assert "financials" not in reasons

    def test_extreme_duration_is_flagged(self):
        reasons = bench._find_suspect_stage_timings(
            total_ms=500,
            stage_ms={"identity": 999_999_999_999},
        )
        assert "identity" in reasons

    def test_negative_duration_is_flagged(self):
        reasons = bench._find_suspect_stage_timings(
            total_ms=10_000,
            stage_ms={"identity": -5},
        )
        assert "identity" in reasons
        assert "negative" in reasons["identity"]

    def test_stage_equal_to_total_is_not_flagged(self):
        """A single stage may legitimately account for the company's entire
        total_ms (e.g. every other stage was reused/skipped) -- only
        exceeding it is impossible."""
        reasons = bench._find_suspect_stage_timings(
            total_ms=5_000,
            stage_ms={"identity": 5_000},
        )
        assert reasons == {}

    def test_empty_stage_ms_is_not_flagged(self):
        assert bench._find_suspect_stage_timings(total_ms=0, stage_ms={}) == {}


class TestRunOneTimingSuspectFlag:
    """End-to-end through _run_one: timing_suspect/timing_suspect_reasons are
    set from real stage_metrics/total_ms, and the original values are always
    preserved alongside the flag."""

    @staticmethod
    def _install_with_stage_metrics(
        monkeypatch, stage_metrics: list[dict], *, total_ms: int,
    ):
        """Fake enrich_company_firmographics to write the given stage_metrics,
        and pin _run_one's own time.monotonic() diff to exactly total_ms, so
        the test controls both of the two independent measurements
        _find_suspect_stage_timings compares -- not just the stage data."""
        async def _fake_enrich(company, run_id=None):
            company.research_outcomes["_metrics"] = {
                "stage_metrics": stage_metrics, "provider_calls": 0,
            }
            return None

        monkeypatch.setattr(research, "enrich_company_firmographics", _fake_enrich)
        monkeypatch.setattr(research, "enrichment_completeness", lambda _c: {})
        # Only bench's own two time.monotonic() reads around the
        # enrich_company_firmographics await (the "started"/"total_ms" pair
        # in _run_one) need to be pinned; asyncio's internals call the real
        # clock many more times and must not be disturbed. The first call after
        # _fake_enrich returns reads exactly total_ms after the "started"
        # reading; the half millisecond keeps int() from truncating a float
        # difference such as 865.92099999 down to 865920.
        real_monotonic = bench.time.monotonic
        state = {"armed": False, "last": 0.0, "started": 0.0}

        def _patched_monotonic():
            if state["armed"]:
                state["armed"] = False
                return state["started"] + (total_ms + 0.5) / 1000.0
            state["last"] = real_monotonic()
            return state["last"]

        async def _fake_enrich_and_arm(company, run_id=None):
            state["started"] = state["last"]   # _run_one read the clock just before this call
            await _fake_enrich(company, run_id=run_id)
            state["armed"] = True

        monkeypatch.setattr(research, "enrich_company_firmographics", _fake_enrich_and_arm)
        monkeypatch.setattr(bench.time, "monotonic", _patched_monotonic)

    def test_normal_run_is_not_flagged(self, gemini_keys, monkeypatch):
        self._install_with_stage_metrics(monkeypatch, [
            {"stage": "identity", "calls": 1, "reason": None, "elapsed_ms": 1_000},
            {"stage": "financials", "calls": 1, "reason": None, "elapsed_ms": 2_000},
        ], total_ms=10_000)

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.timing_suspect is False
        assert result.timing_suspect_reasons == {}
        assert result.stage_ms == {"identity": 1_000, "financials": 2_000}

    def test_inconsistent_total_is_flagged_and_original_values_kept(
        self, gemini_keys, monkeypatch,
    ):
        """Reproduces the exact Phase 6 shape: a stage's own elapsed_ms (from
        research.py) wildly exceeds the harness's independently measured
        total_ms for the same company."""
        self._install_with_stage_metrics(monkeypatch, [
            {"stage": "identity", "calls": 1, "reason": "timeout", "elapsed_ms": 16_436_718},
            {"stage": "financials", "calls": 2, "reason": None, "elapsed_ms": 290_061},
        ], total_ms=865_921)

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.timing_suspect is True
        assert "identity" in result.timing_suspect_reasons
        assert "financials" not in result.timing_suspect_reasons
        # Original measurements are never discarded or replaced.
        assert result.stage_ms["identity"] == 16_436_718
        assert result.stage_ms["financials"] == 290_061
        assert result.total_ms == 865_921

    def test_extreme_duration_is_flagged_through_run_one(self, gemini_keys, monkeypatch):
        self._install_with_stage_metrics(monkeypatch, [
            {"stage": "identity", "calls": 1, "reason": None, "elapsed_ms": 999_999_999_999},
        ], total_ms=500)

        result = asyncio.run(bench._run_one("acme.test", mode="sequential"))

        assert result.timing_suspect is True
        assert result.stage_ms["identity"] == 999_999_999_999

    def test_flag_survives_json_and_jsonl_serialization(
        self, gemini_keys, monkeypatch, tmp_path,
    ):
        self._install_with_stage_metrics(monkeypatch, [
            {"stage": "identity", "calls": 1, "reason": "timeout", "elapsed_ms": 16_436_718},
        ], total_ms=865_921)
        incremental_out = str(tmp_path / "report.jsonl")

        result = asyncio.run(
            bench._run_one("acme.test", mode="sequential", incremental_out=incremental_out),
        )

        as_json = json.loads(json.dumps(vars(result), default=str))
        assert as_json["timing_suspect"] is True
        assert "identity" in as_json["timing_suspect_reasons"]
        assert as_json["stage_ms"]["identity"] == 16_436_718

        lines = Path(incremental_out).read_text(encoding="utf-8").strip().splitlines()
        record = json.loads(lines[0])
        assert record["timing_suspect"] is True
        assert "identity" in record["timing_suspect_reasons"]
