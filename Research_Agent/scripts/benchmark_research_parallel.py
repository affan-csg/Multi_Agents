"""Phase 3 benchmark harness: sequential vs. parallel staged research.

Runs ``enrich_company_firmographics`` directly, in-process, once with
``RESEARCH_PARALLEL_STAGES`` off and once with it on, and reports the same
metrics for both so the two modes can be compared fairly:

- total duration and per-stage duration (identity, financials, profile,
  gap_fill)
- Gemini calls and retries per company
- accepted / rejected / missing / not-applicable counts for the 12 core and
  23 depth fields, read from ``research.enrichment_completeness``'s own
  ``counts``/``depth_counts`` dicts -- the same function and the same
  tallies the product itself uses to report field status, so the harness
  never re-derives field status with its own logic
- grounding availability and the empty-grounding rate
- timeout / API failure rate (from stage failure reasons)
- queue wait time (from the mocked ``gemini_queue`` reservation, in live
  mode this reads the real queue's wait_seconds)
- final verified field completeness

Two run modes, selected by ``--mode``:

``dry-run`` (the default, and the only mode this script's own main() will
run without an explicit ``--confirm-live`` flag): installs a fake Gemini
client that returns synthetic grounded responses for a small, fixed set of
made-up domains. No network calls, no Supabase writes -- this mode exists
to prove the harness's instrumentation and reporting are correct, and is
safe to run at any time. It is NOT a performance measurement: synthetic
responses return instantly, so timing numbers from dry-run mode are not
representative of real Gemini latency and must never be quoted as such.

``live``: calls the real Gemini API for real company domains and is
guarded by ``--confirm-live`` plus an explicit ``--domains`` list -- this
script will refuse to run live without both. Live mode does not touch
Supabase: it constructs ``Company`` objects in memory and never calls
``csg.db``, so it has no database side effects by construction. The
adaptive RPM scheduler (``gemini_queue._reserve``/``_record``, which reads
and writes the shared ``gemini_scheduler_state`` Supabase row via
``record_gemini_request_result``) is stubbed the same way dry-run mode
stubs it, so a live benchmark run never nudges that shared row either --
only the real Gemini API itself is live. It still spends real Gemini
quota/budget, which is why it requires explicit confirmation. This script
does not decide to run live on its own; running it in live mode is a
deliberate, separate action taken only after the proposed test plan
(domains, call-count estimate, runtime estimate) has been presented and
approved.

Results are also written to ``--out`` incrementally, one completed
company+mode run at a time (as a JSON-lines file), not only once at the
very end -- so a crash, quota exhaustion, or Ctrl-C partway through a live
run does not lose the runs that already completed.

``--max-calls`` is a HARD ceiling on real Gemini requests, enforced by
wrapping ``research.generate_content_async`` itself -- the single call site
every stage fetch and every one of its own internal retries (connection
retries, empty-grounding retries) goes through. The wrapper raises
``CallBudgetExceeded`` *before* making the request that would cross the
ceiling, so the budget can never be exceeded, not even by one call; it is
checked in live mode as well as dry-run. Attempted/succeeded/failed/retried
calls are counted and reported separately per company+mode run (a "retry"
is any attempt after the first for the same stage).

Usage:
    python scripts/benchmark_research_parallel.py                  # dry-run, synthetic
    python scripts/benchmark_research_parallel.py --mode dry-run --companies 5
    python scripts/benchmark_research_parallel.py --mode live --confirm-live \\
        --domains example.com,example.org --max-calls 24
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from csg.discovery import research  # noqa: E402
from csg.models import Company  # noqa: E402


# --- Synthetic dry-run fixtures ---------------------------------------------
# Lifted directly from tests/test_research_phase2.py's _FIELD_DATA /
# _requested_fields / _response_key (not re-derived) so the harness's
# synthetic responses match the real Gemini response contract -- including
# each field's required *_source_url/_excerpt companions and nested shapes
# like headquarters -- instead of drifting from it with the harness's own
# guess at the schema.

ABOUT_URL = "https://example-benchmark.test/about"

_FIELD_DATA: dict[str, dict] = {
    "official_website": {
        "official_website": "https://example-benchmark.test",
        "official_website_source_url": ABOUT_URL,
        "official_website_excerpt": "Benchmark Co official website is https://example-benchmark.test",
    },
    "headquarters": {
        "headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
        "headquarters_source_url": ABOUT_URL,
        "headquarters_excerpt": "Benchmark Co is headquartered in Austin, TX, United States",
    },
    "company_classification": {
        "company_type": "SMB",
        "company_type_source_url": ABOUT_URL,
        "company_type_excerpt": "Benchmark Co is an SMB",
    },
    "business_category": {
        "business_category": "SaaS",
        "business_category_source_url": ABOUT_URL,
        "business_category_excerpt": "Benchmark Co is a SaaS company",
    },
    "employee_range": {
        "employee_count": 500,
        "employee_count_source_url": ABOUT_URL,
        "employee_count_excerpt": "Benchmark Co has 500 employees",
        "employee_range": "500 employees",
        "employee_range_source_url": ABOUT_URL,
        "employee_range_excerpt": "Benchmark Co has 500 employees",
    },
    "revenue": {
        "revenue": "$50M",
        "revenue_source_url": ABOUT_URL,
        "revenue_excerpt": "Benchmark Co annual revenue is $50M",
    },
    "funding": {
        "funding": "$10M Series A",
        "funding_source_url": ABOUT_URL,
        "funding_excerpt": "Benchmark Co raised a $10M Series A",
    },
    "industry": {
        "industry": "Software",
        "industry_source_url": ABOUT_URL,
        "industry_excerpt": "Benchmark Co is in the Software industry",
    },
    "description": {
        "description": "Benchmark Co provides workflow software",
        "description_source_url": ABOUT_URL,
        "description_excerpt": "Benchmark Co provides workflow software",
    },
}

_PROMPT_KEY_TO_FIELD = {
    "company_type": "company_classification",
    "employee_count or employee_range": "employee_range",
}


def _requested_fields(prompt: str) -> list[str]:
    scope = prompt.split("ONLY these fields:", 1)[1].split(".", 1)[0]
    keys = [part.strip() for part in scope.split(",") if part.strip()]
    return [_PROMPT_KEY_TO_FIELD.get(key, key) for key in keys]


def _response_key(field_name: str) -> str:
    if field_name == "company_classification":
        return "company_type"
    if field_name == "employee_range":
        return "employee_count"
    return field_name


def _synthetic_payload(prompt: str) -> dict:
    data: dict = {"classification_evidence": [], "research_evidence": []}
    for field_name in _requested_fields(prompt):
        if field_name in _FIELD_DATA:
            data.update(_FIELD_DATA[field_name])
        else:
            data[_response_key(field_name)] = None
    return data


def _fake_response(text: str):
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(
            grounding_metadata=SimpleNamespace(
                grounding_chunks=[SimpleNamespace(web=SimpleNamespace(uri=ABOUT_URL))],
                grounding_supports=[SimpleNamespace(
                    segment=SimpleNamespace(text=text), grounding_chunk_indices=[0],
                )],
            ),
        )],
    )


def _install_dry_run_client(call_log: list[str]):
    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs.get("contents") or ""
                call_log.append(prompt)
                return _fake_response(json.dumps(_synthetic_payload(prompt)))

    from csg.discovery import gemini_keys as gemini_keys_module
    gemini_keys_module.make_gemini_client = lambda _key: FakeClient()


def _install_dry_run_queue():
    """Mirror conftest.py's disable_external_gemini_scheduler for script use."""
    from csg import gemini_queue
    gemini_queue._reserve = lambda: {"wait_seconds": 0.0, "current_rpm": 0.5}
    gemini_queue._record = lambda *_args, **_kwargs: {"current_rpm": 0.5}


def _disable_telemetry_writes():
    """Keep the harness's own runs out of the live usage/diagnostics tables."""
    from csg import usage_tracker, diagnostics
    usage_tracker._write_row = lambda _row: None
    diagnostics._write_event = lambda _row: None


def _disable_official_site_profile():
    from csg.discovery import site_profile

    async def _disabled(*_args, **_kwargs):
        return None

    site_profile.profile_official_site = _disabled


class CallBudgetExceeded(BaseException):
    """Raised before a Gemini call that would exceed the hard budget.

    Deliberately a direct ``BaseException`` subclass, not ``Exception``: the
    research pipeline's own retry/failure handling (``_fetch_stage``,
    ``_enrich_stage``) catches ``except Exception`` in several places to
    turn a provider error into a recorded stage failure and keep going --
    exactly the right behaviour for a real Gemini error, but not for a hard
    local budget stop, which must reach ``run_benchmark`` and end the whole
    benchmark run instead of being absorbed as "this stage failed, try the
    next company." Using ``BaseException`` makes every one of those
    ``except Exception`` clauses, including ones in code this prototype
    must not change, pass it straight through unmodified.
    """


class CallBudgetTracker:
    """Enforces a hard ceiling on every real Gemini HTTP attempt.

    Counting at ``research.generate_content_async``'s own call site is not
    enough: ``gemini_queue._generate_content_async_impl`` has its own
    internal retry loop (``for attempt in range(MAX_RETRIES + 1)``, default
    5 attempts) that re-sends the real request on RPM/TPM/temporary-capacity
    failures *without* ever re-entering ``generate_content_async`` -- a
    wrapper around the outer function would see and count that as one call
    no matter how many real HTTP attempts it made internally. Found during
    the Phase 3.1 independent review: with the outer-only wrapper, a
    --max-calls ceiling of N could silently let through up to
    N * (MAX_RETRIES + 1) real requests under real rate-limiting -- exactly
    the condition a live benchmark is most likely to hit.

    Instead this installs ``gemini_queue._PRE_REQUEST_HOOK``, a seam that
    fires once per real attempt, immediately before ``request()`` is
    awaited, inside that same internal retry loop -- so every one of those
    attempts is counted and budget-checked individually, and a call that
    would cross the ceiling is refused before it is ever sent, not merely
    before the outer function returns.

    ``succeeded``/``failed`` are still tracked at the outer
    ``generate_content_async`` call site (one outcome per *stage's* own
    call into it), since "did this outer call eventually succeed" is a
    different, coarser question than "how many real attempts did it take" --
    the two are reported separately and should not be added together.
    """

    def __init__(self, max_calls: int | None):
        self.max_calls = max_calls
        self.attempted = 0
        self.succeeded = 0
        self.failed = 0
        self._original_generate_content_async = None
        self._original_hook = None

    def install(self):
        from csg import gemini_queue

        self._original_hook = gemini_queue._PRE_REQUEST_HOOK

        def _pre_request_hook():
            if self.max_calls is not None and self.attempted >= self.max_calls:
                raise CallBudgetExceeded(
                    f"Gemini call budget of {self.max_calls} would be exceeded "
                    f"(attempted={self.attempted}); refusing to make this request."
                )
            self.attempted += 1

        gemini_queue._PRE_REQUEST_HOOK = _pre_request_hook

        self._original_generate_content_async = research.generate_content_async

        async def _tracked_outer(request, **kwargs):
            try:
                response = await self._original_generate_content_async(request, **kwargs)
            except Exception:
                self.failed += 1
                raise
            self.succeeded += 1
            return response

        research.generate_content_async = _tracked_outer

    def uninstall(self):
        from csg import gemini_queue

        if self._original_generate_content_async is not None:
            research.generate_content_async = self._original_generate_content_async
        gemini_queue._PRE_REQUEST_HOOK = self._original_hook


# --- Measurement -------------------------------------------------------------

@dataclass
class CompanyRunResult:
    domain: str
    mode: str  # "sequential" | "parallel"
    total_ms: int
    stage_ms: dict[str, int] = field(default_factory=dict)
    stage_calls: dict[str, int] = field(default_factory=dict)
    total_calls: int = 0
    stage_failures: dict[str, str] = field(default_factory=dict)
    calls_attempted: int = 0
    calls_succeeded: int = 0
    calls_failed: int = 0
    calls_retried: int = 0
    core_verified: int = 0
    core_missing: int = 0
    core_review: int = 0
    depth_verified: int = 0
    depth_missing: int = 0
    depth_not_applicable: int = 0
    grounding_available: bool = False
    first_failure_reason: str | None = None
    # Snapshot of research.rejection_diagnostics() for just this company/mode
    # run (reset immediately before the run starts, captured immediately
    # after it finishes, before anything else can add to the counters).
    # Keys are "stage|field|rejection_code" (tuple keys don't survive JSON).
    rejection_counts: dict[str, int] = field(default_factory=dict)
    # Per-field gap-fill attempt record for this company, taken from
    # company.research_outcomes["_gap_attempts"]: which fields the targeted
    # gap-fill call actually selected, how many attempts each spent, and
    # what it ultimately decided. Empty when gap-fill never ran (every core
    # field was already settled) or the company has no outcomes at all.
    gap_fill_fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    # company.research_outcomes["_summary"]["status"] -- the pipeline's own
    # final verdict (e.g. "complete", "complete_with_gaps", "needs_review").
    # None when no summary was ever written, never invented.
    final_status: str | None = None
    # Always 0.0 today: gemini_queue._reserve's wait_seconds is consumed
    # internally by generate_content_async and never surfaced back to
    # research.py's stage result, so there is no hook point yet to measure
    # real queue wait time per stage. Kept as an explicit field (rather than
    # silently omitted) so a live report cannot be misread as having
    # measured this; wiring it up is a separate, future change to
    # gemini_queue/research.py, not something this harness can add on its
    # own without touching product code.
    queue_wait_seconds: float = 0.0
    # True when one or more entries in stage_ms are impossible given this
    # company's own total_ms (e.g. a single stage reporting more elapsed time
    # than the whole run took, or a negative duration) -- see
    # _find_suspect_stage_timings. The original stage_ms/total_ms values are
    # always kept as-is for debugging; this is purely an additional signal
    # that they must not be read as reliable elapsed time. False when every
    # stage's duration is consistent with total_ms.
    timing_suspect: bool = False
    # Which stage(s) in stage_ms triggered timing_suspect, and why -- e.g.
    # {"identity": "stage elapsed_ms (16436718) exceeds company total_ms (865921)"}.
    # Empty when timing_suspect is False.
    timing_suspect_reasons: dict[str, str] = field(default_factory=dict)


def _find_suspect_stage_timings(total_ms: int, stage_ms: dict[str, int]) -> dict[str, str]:
    """Flag stage_ms entries that are impossible given this company's own
    total_ms, without altering or discarding either measurement.

    A single stage is strictly a subset of one company's run, so its
    elapsed_ms can never legitimately exceed that company's own total_ms, and
    a duration can never legitimately be negative. Both are read straight
    from company.research_outcomes (research.py's own _time.monotonic()
    timing) and from the harness's own independent total_ms measurement
    (also time.monotonic(), taken around the whole run in _run_one) -- two
    sources that must agree in direction even if a rare clock-source glitch
    (see the Phase 6 investigation) makes one of them wrong in magnitude.
    Returns an empty dict when nothing is suspect.
    """
    reasons: dict[str, str] = {}
    for stage, elapsed_ms in stage_ms.items():
        if elapsed_ms < 0:
            reasons[stage] = f"stage elapsed_ms ({elapsed_ms}) is negative"
        elif elapsed_ms > total_ms:
            reasons[stage] = (
                f"stage elapsed_ms ({elapsed_ms}) exceeds company total_ms ({total_ms})"
            )
    return reasons


def _append_jsonl(path: str, record: dict) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str))
        fh.write("\n")


def _extract_gap_fill_fields(company: Company) -> dict[str, dict[str, Any]]:
    """Safely read research._gap_attempts-style data off the company.

    research.py only ever writes a dict of dicts here, but this harness
    treats whatever a live, evolving pipeline wrote as untrusted: a missing
    key, a non-dict value, or a non-dict entry must produce an empty/partial
    result, never raise and lose the rest of the company's report.
    """
    attempts = company.research_outcomes.get("_gap_attempts")
    if not isinstance(attempts, dict):
        return {}
    return {
        field_name: dict(record)
        for field_name, record in attempts.items()
        if isinstance(field_name, str) and isinstance(record, dict)
    }


def _extract_final_status(company: Company) -> str | None:
    """Safely read the pipeline's own final verdict, never inventing one."""
    summary = company.research_outcomes.get("_summary")
    if not isinstance(summary, dict):
        return None
    status = summary.get("status")
    return status if isinstance(status, str) else None


_STAGE_MODES = ("sequential", "parallel", "safe-parallel")


def _set_stage_mode(mode: str) -> None:
    import os as _os
    if mode == "safe-parallel":
        _os.environ["RESEARCH_PARALLEL_STAGES"] = "false"
        _os.environ["RESEARCH_SAFE_PARALLEL_STAGES"] = "true"
        research.PARALLEL_STAGES = False
        research.SAFE_PARALLEL_STAGES = True
    elif mode == "parallel":
        _os.environ["RESEARCH_PARALLEL_STAGES"] = "true"
        _os.environ["RESEARCH_SAFE_PARALLEL_STAGES"] = "false"
        research.PARALLEL_STAGES = True
        research.SAFE_PARALLEL_STAGES = False
    else:
        _os.environ["RESEARCH_PARALLEL_STAGES"] = "false"
        _os.environ["RESEARCH_SAFE_PARALLEL_STAGES"] = "false"
        research.PARALLEL_STAGES = False
        research.SAFE_PARALLEL_STAGES = False


async def _run_one(
    domain: str, *, mode: str, incremental_out: str = "",
    budget: CallBudgetTracker | None = None,
) -> CompanyRunResult:
    _set_stage_mode(mode)

    company = Company(domain=domain, name=domain.split(".")[0].title())
    started_attempted = budget.attempted if budget else 0
    started_succeeded = budget.succeeded if budget else 0
    started_failed = budget.failed if budget else 0
    # Reset right before this company's run so its counters cannot include
    # rejections from an earlier company or mode; captured right after the
    # run finishes, before the next reset can touch them.
    research.reset_rejection_diagnostics()
    started = time.monotonic()
    first_failure = await research.enrich_company_firmographics(
        company, run_id=f"benchmark-{domain}",
    )
    total_ms = int((time.monotonic() - started) * 1000)
    rejection_counts = {
        f"{stage}|{field}|{code}": count
        for (stage, field, code), count in research.rejection_diagnostics().items()
    }

    metrics = company.research_outcomes.get("_metrics") or {}
    stage_metrics = metrics.get("stage_metrics") or []
    completeness = research.enrichment_completeness(company)
    grounding = company.research_outcomes.get("_grounding") or {}
    gap_fill_fields = _extract_gap_fill_fields(company)
    final_status = _extract_final_status(company)

    result = CompanyRunResult(
        domain=domain,
        mode=mode,
        total_ms=total_ms,
        total_calls=metrics.get("provider_calls", 0),
        first_failure_reason=first_failure,
        grounding_available=bool(grounding.get("available")),
        rejection_counts=rejection_counts,
        gap_fill_fields=gap_fill_fields,
        final_status=final_status,
    )
    for item in stage_metrics:
        stage = item.get("stage", "?")
        result.stage_ms[stage] = item.get("elapsed_ms", 0)
        result.stage_calls[stage] = item.get("calls", 0)
        if item.get("reason"):
            result.stage_failures[stage] = item["reason"]
    suspect_reasons = _find_suspect_stage_timings(result.total_ms, result.stage_ms)
    if suspect_reasons:
        result.timing_suspect = True
        result.timing_suspect_reasons = suspect_reasons
    counts = completeness.get("counts") or {}
    depth_counts = completeness.get("depth_counts") or {}
    result.core_verified = counts.get("verified", 0)
    result.core_missing = counts.get("searched_but_not_found", 0)
    result.core_review = counts.get("found_but_rejected", 0)
    result.depth_verified = depth_counts.get("verified", 0)
    result.depth_missing = depth_counts.get("missing", 0)
    result.depth_not_applicable = depth_counts.get("not_applicable", 0)
    if budget:
        result.calls_attempted = budget.attempted - started_attempted
        result.calls_succeeded = budget.succeeded - started_succeeded
        result.calls_failed = budget.failed - started_failed
        # "Retried" = real network attempts beyond what research.py's own
        # per-stage accounting (attempts_used, i.e. stage_calls) already
        # knows about. stage_calls already folds in empty-grounding retries
        # (_fetch_stage increments attempts_used for those itself), so the
        # gap between calls_attempted (every real attempt, counted by
        # gemini_queue's own _PRE_REQUEST_HOOK -- see CallBudgetTracker)
        # and stage_calls_total is exactly the retries invisible to
        # research.py itself: connection retries inside
        # _call_with_connection_retry, and RPM/TPM/temporary-capacity
        # retries inside gemini_queue._generate_content_async_impl's own
        # loop. Empty-grounding retries are real retries too, but they are
        # not double-counted here since they already raise both sides of
        # this subtraction by the same amount.
        stage_calls_total = sum(result.stage_calls.values())
        result.calls_retried = max(0, result.calls_attempted - stage_calls_total)
    if incremental_out:
        _append_jsonl(incremental_out, vars(result))
    return result


def _summarize(results: list[CompanyRunResult]) -> dict[str, Any]:
    if not results:
        return {}
    total_durations = [r.total_ms for r in results]
    empty_grounding = sum(1 for r in results if not r.grounding_available)
    failed = sum(1 for r in results if r.first_failure_reason)
    return {
        "companies": len(results),
        "mean_total_ms": round(statistics.mean(total_durations), 1),
        "median_total_ms": round(statistics.median(total_durations), 1),
        "max_total_ms": max(total_durations),
        "min_total_ms": min(total_durations),
        "mean_calls": round(statistics.mean(r.total_calls for r in results), 2),
        "empty_grounding_rate": round(empty_grounding / len(results), 3),
        "failure_rate": round(failed / len(results), 3),
        "mean_core_verified": round(statistics.mean(r.core_verified for r in results), 2),
        "mean_depth_verified": round(statistics.mean(r.depth_verified for r in results), 2),
        "calls_attempted": sum(r.calls_attempted for r in results),
        "calls_succeeded": sum(r.calls_succeeded for r in results),
        "calls_failed": sum(r.calls_failed for r in results),
        "calls_retried": sum(r.calls_retried for r in results),
    }


async def run_benchmark(
    domains: list[str],
    *,
    stage_modes: tuple[str, ...] = ("sequential", "parallel"),
    incremental_out: str = "",
    max_calls: int | None = None,
) -> dict[str, Any]:
    """Run every (mode, domain) pair in order, stopping early on budget exhaustion.

    ``max_calls`` is a hard ceiling on real Gemini requests across the
    *entire* run (every mode and every company), enforced by
    ``CallBudgetTracker`` -- see its docstring for why it is checked before
    each request rather than after. If the ceiling is hit partway through,
    already-completed (mode, domain) results -- already flushed to
    ``incremental_out`` as they finished -- are kept and returned with
    ``"budget_exceeded": True`` and a note on exactly what was skipped,
    instead of raising out of this function and losing the report.
    """
    budget = CallBudgetTracker(max_calls)
    budget.install()
    results: dict[str, list[CompanyRunResult]] = {mode: [] for mode in stage_modes}
    budget_exceeded = False
    budget_exceeded_at: dict[str, Any] = {}
    try:
        for mode in stage_modes:
            for domain in domains:
                try:
                    result = await _run_one(
                        domain, mode=mode, incremental_out=incremental_out, budget=budget,
                    )
                except CallBudgetExceeded as exc:
                    budget_exceeded = True
                    budget_exceeded_at = {"mode": mode, "domain": domain, "reason": str(exc)}
                    break
                results[mode].append(result)
            if budget_exceeded:
                break
    finally:
        budget.uninstall()

    report: dict[str, Any] = {"domains": domains}
    for mode in stage_modes:
        report[mode] = {
            "per_company": [vars(r) for r in results[mode]],
            "summary": _summarize(results[mode]),
        }
    report["call_budget"] = {
        "max_calls": max_calls,
        "attempted": budget.attempted,
        "succeeded": budget.succeeded,
        "failed": budget.failed,
    }
    if budget_exceeded:
        report["budget_exceeded"] = True
        report["budget_exceeded_at"] = budget_exceeded_at
        remaining: list[str] = []
        for mode in stage_modes:
            done_domains = {r.domain for r in results[mode]}
            remaining.extend(
                f"{mode}:{d}" for d in domains if d not in done_domains
            )
        report["skipped_runs"] = remaining
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["dry-run", "live"], default="dry-run")
    parser.add_argument("--companies", type=int, default=3, help="dry-run only")
    parser.add_argument("--domains", type=str, default="", help="comma-separated, required for --mode live")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--out", type=str, default="")
    parser.add_argument(
        "--max-calls", type=int, default=None,
        help="Hard ceiling on real Gemini requests across the whole run "
             "(including retries); aborts before exceeding it. Strongly "
             "recommended for --mode live.",
    )
    parser.add_argument(
        "--stage-modes", type=str, default="sequential,parallel",
        help=f"Comma-separated subset of {_STAGE_MODES}, in the order to run them.",
    )
    args = parser.parse_args()

    stage_modes = tuple(m.strip() for m in args.stage_modes.split(",") if m.strip())
    invalid = [m for m in stage_modes if m not in _STAGE_MODES]
    if invalid:
        print(f"Invalid --stage-modes value(s): {invalid}. Choose from {_STAGE_MODES}.", file=sys.stderr)
        return 2

    if args.mode == "live":
        if not args.confirm_live or not args.domains:
            print(
                "Refusing to run live: --mode live requires both --confirm-live "
                "and an explicit --domains list. This script never runs live "
                "research on its own.",
                file=sys.stderr,
            )
            return 2
        domains = [d.strip() for d in args.domains.split(",") if d.strip()]
        _disable_telemetry_writes()  # still never touch Supabase
        _install_dry_run_queue()  # stub the shared gemini_scheduler_state row too
        # NOTE: this intentionally does NOT install a fake Gemini client --
        # live mode calls the real GEMINI_API_KEY from the environment.
    else:
        domains = [f"benchmark-company-{i}.test" for i in range(args.companies)]
        call_log: list[str] = []
        _install_dry_run_client(call_log)
        _install_dry_run_queue()
        _disable_telemetry_writes()
        _disable_official_site_profile()
        import os as _os
        _os.environ["GEMINI_API_KEY"] = "dry-run-test-key"

    incremental_out = f"{args.out}.jsonl" if args.out else ""
    if incremental_out and Path(incremental_out).exists():
        Path(incremental_out).unlink()

    report = asyncio.run(run_benchmark(
        domains, stage_modes=stage_modes, incremental_out=incremental_out,
        max_calls=args.max_calls,
    ))
    report["mode"] = args.mode
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"Wrote report to {args.out}")
        if incremental_out:
            print(f"Incremental per-run results at {incremental_out}")
    else:
        print(text)
    if report.get("budget_exceeded"):
        print(
            f"Stopped early: call budget exhausted at {report['budget_exceeded_at']}. "
            f"Skipped runs: {report.get('skipped_runs')}",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
