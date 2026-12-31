"""Step 4: LLM qualification layer.

Deterministic scoring (scoring.py) never calls an LLM and stays that way --
this module runs strictly after a company is already scored, and only turns
the arithmetic score + open reqs into a human-readable pain_summary and
recommended_angle. It never re-scores or overrides a tier.

Gemini 3.8 Flash is the sole supported qualification backend.

Costs real tokens/quota either way -- callers should scope runs to qualifying
tiers (default A/B) rather than the full funnel.
"""

from __future__ import annotations

import asyncio
import json
import os
import email.utils
import inspect
import random
import sys
import time
from typing import Any, Optional, Protocol

from pydantic import BaseModel

from . import found_values, db, flex, geo_scope, run_budget, snapshots, handoff, model_guard
from .config import asset_path
from .db import SupabaseConn
from .gemini_queue import GeminiQuotaBlocked, GeminiRetryLater, generate_content
from .usage_tracker import (classify_error, gemini_token_details, is_deadline_exceeded, operation,
                            repeating, track)

PROMPT_PATH = asset_path("prompts", "qualify.md")
GEMINI_MODEL = model_guard.GEMINI_MODEL  # central guard; never drifts
# Requests are centrally paced by gemini_queue across all Research workers.
GEMINI_MAX_CONCURRENCY = 1
MAX_RETRIES = 4
BASE_RETRY_DELAY = 20.0


class QualificationError(RuntimeError):
    pass


class _Qualification(BaseModel):
    pain_summary: str
    recommended_angle: str


def _build_context(row: dict[str, Any], postings: list[dict[str, Any]],
                   research: dict[str, Any] | None = None) -> dict[str, Any]:
    # hiring_signal is included explicitly (not just left inside `metrics`,
    # which doesn't even carry it) so the prompt can tell the LLM the
    # difference between "confirmed: this company has no open reqs right
    # now" and "unknown: every discovery method was exhausted, we simply
    # never found their careers site/ATS" -- see models.py's HiringSignal
    # and scoring.py's module docstring. Without this, an empty
    # open_reqs_sample reads identically either way and the model can easily
    # write a pain_summary/recommended_angle that confidently asserts "not
    # currently hiring", which is only true in the confirmed case.
    return {
        "domain": row["domain"],
        "name": row.get("name"),
        "employee_count": row.get("employee_count"),
        "industry": row.get("industry"),
        "tier": row["tier"],
        "score": row["score"],
        "dimensions": row["dimensions"],
        "explanation": row["explanation"],
        "metrics": {k: v for k, v in row["metrics"].items() if k != "top_titles"},
        "open_reqs_sample": postings,
        "hiring_signal": row.get("hiring_signal") or "unknown",
        **({"verified_research": research} if research else {}),
    }


def _research_context(company: Any) -> dict[str, Any] | None:
    """Strongly evidenced research for the prompt."""
    return handoff.citable_facts(company)


def _read_company(conn: SupabaseConn, domain: str) -> Any:
    """Optional: if it cannot be read, the qualification runs on the job data alone."""
    try:
        return db.get_company(conn, domain)
    except Exception as exc:
        print(f"[qualify] {domain}: research context unavailable ({classify_error(exc)})")
        return None


def _verified_row(row: dict[str, Any], company: Any) -> dict[str, Any]:
    """The scoring row as the notes may read it: an industry or headcount Research could not verify is left
    out, along with any score line that repeats it. The score itself is not touched."""
    support = found_values.support(company) if company is not None else {}
    out, hidden = dict(row), []
    for key, field in (("industry", "industry"), ("employee_count", "employee_range")):
        value = out.get(key)
        if value and not support.get(field):
            hidden += [str(value).lower()] + ([f"{value:,}"] if isinstance(value, int) else [])
            out[key] = None
    if hidden:
        out["explanation"] = [line for line in (out.get("explanation") or [])
                              if not any(h in str(line).lower() for h in hidden)]
    return out


def _load_prompt_template() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def _render_prompt(row: dict[str, Any], postings: list[dict[str, Any]],
                   research: dict[str, Any] | None = None) -> str:
    context = _build_context(row, postings, research)
    template = _load_prompt_template()
    return template.replace("{context_json}", json.dumps(context, indent=2, default=str))


# --------------------------------------------------------------------------
# backends
# --------------------------------------------------------------------------

class _Backend(Protocol):
    model: str
    max_concurrency: int

    async def complete(self, prompt: str, *, run_id: str | None = None, domain: str | None = None) -> _Qualification: ...
    async def close(self) -> None: ...
    def is_retryable(self, exc: Exception) -> bool: ...


class _GeminiBackend:
    """Gemini qualification adapter; quota control lives in gemini_queue."""

    def __init__(self, api_key: str) -> None:
        from google import genai
        from .discovery.gemini_keys import GeminiKeyPool, is_connection_error, make_gemini_client
        self.model = GEMINI_MODEL
        self.max_concurrency = GEMINI_MAX_CONCURRENCY
        self._genai = genai
        self._make_client = make_gemini_client
        self._is_connection_error = is_connection_error
        self._pool = GeminiKeyPool.from_env()
        if not self._pool:
            self._pool = GeminiKeyPool(keys=[api_key])

    async def complete(self, prompt: str, *, run_id: str | None = None, domain: str | None = None) -> _Qualification:
        from google.genai import types
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=_Qualification,
            max_output_tokens=2048,
        )

        def send(client):
            options = flex.next_attempt("qualify")
            return client.models.generate_content(
                model=self.model, contents=prompt,
                config=config.model_copy(update={"http_options": types.HttpOptions(**options)}) if options else config,
            )

        last_exc: Exception | None = None
        for attempt in self._pool.attempts():
            client = self._make_client(attempt.key)
            try:
                with track("gemini", "qualify", run_id=run_id, domain=domain,
                           model=self.model, stage="qualify", prompt=prompt) as u:
                    model_guard.enforce(self.model, where="qualify")
                    response = await asyncio.to_thread(
                        generate_content,
                        lambda: send(client),
                        call_kind="qualify", run_id=run_id, domain=domain,
                    )
                    u.record_response_meta(response)
            except Exception as exc:
                last_exc = exc
                if isinstance(exc, (GeminiRetryLater, GeminiQuotaBlocked)):
                    raise
                if self._is_connection_error(exc):
                    print(f"[qualify] Gemini unreachable (connection/TLS error, "
                          f"not quota): {exc}", file=sys.stderr)
                raise
            parsed = response.parsed
            if parsed is None:
                raise QualificationError(f"Gemini returned no parseable output: {response.text!r}")
            return parsed

        assert last_exc is not None
        raise last_exc

    async def close(self) -> None:
        pass

    def is_retryable(self, exc: Exception) -> bool:
        if flex.failed_attempt() and not isinstance(exc, (GeminiRetryLater, GeminiQuotaBlocked)):
            return True         # whatever ended the Flex try, the standard service is asked
        if not isinstance(exc, self._genai.errors.APIError):
            return False
        code = getattr(exc, "code", None)
        if isinstance(code, int) and code >= 500:
            return True
        if code != 429:
            return False
        from .discovery.gemini_keys import is_daily_quota_exhausted
        if is_daily_quota_exhausted(exc):
            return False
        return True


def _select_backend() -> _Backend:
    gemini_key = os.environ.get("GEMINI_API_KEY")

    if gemini_key:
        try:
            return _GeminiBackend(gemini_key)
        except ImportError as exc:
            raise QualificationError(
                "GEMINI_API_KEY is set but the 'google-genai' package is not installed. "
                "Run `pip install -e .`."
            ) from exc

    raise QualificationError(
        "no Gemini API key found. Set GEMINI_API_KEY in .env "
        "(see .env.example) before running `csg qualify`."
    )


def backend_name() -> str:
    """Which provider+model would be used, without opening a client -- for
    cost-preview / confirmation prompts that must not require network access
    or hold a live connection just to report a name."""
    if os.environ.get("GEMINI_API_KEY"):
        return GEMINI_MODEL
    raise QualificationError(
        "no Gemini API key found. Set GEMINI_API_KEY in .env "
        "(see .env.example) before running `csg qualify`."
    )


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def _retry_after(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    value = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


async def _complete_with_retry(
    backend: _Backend, prompt: str, *, run_id: str | None = None, domain: str | None = None,
) -> _Qualification:
    """Retry on rate-limit (429) and transient server (5xx) errors with backoff.
    Free-tier Gemini in particular enforces a low per-minute request cap and
    occasionally returns 503 under load -- both are expected transient
    conditions, not bugs, and must not be swallowed as silent permanent
    failures."""
    with operation(), flex.request():   # every retry is another attempt of the same request
        return await _retrying(backend, prompt, run_id=run_id, domain=domain)


async def _retrying(
    backend: _Backend, prompt: str, *, run_id: str | None, domain: str | None,
) -> _Qualification:
    last_exc: Optional[Exception] = None
    deadline_retried = False
    tries = MAX_RETRIES + flex.covers("qualify")        # a Flex try uses up none of them
    for attempt in range(tries):
        try:
            parameters = inspect.signature(backend.complete).parameters
            if "run_id" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            ):
                return await backend.complete(prompt, run_id=run_id, domain=domain)
            return await backend.complete(prompt)
        except Exception as exc:
            last_exc = exc
            if not backend.is_retryable(exc) or attempt == tries - 1:
                raise
            on_flex = flex.failed_attempt()
            deadline = is_deadline_exceeded(exc) and not on_flex
            if deadline and deadline_retried:
                raise       # ended by Google twice: each try can take minutes and may be billed
            deadline_retried = deadline_retried or deadline
            exponential = BASE_RETRY_DELAY * (2 ** attempt)
            advertised = _retry_after(exc)
            base = advertised if advertised is not None else exponential
            delay = base + random.uniform(0.0, base * 0.25)
            print(f"[qualify] {type(exc).__name__}, retrying in {delay:.1f}s "
                  f"(attempt {attempt + 1}/{tries})", file=sys.stderr)
            await asyncio.sleep(delay)
            repeating("flex_not_served" if on_flex else "deadline_exceeded" if deadline else "rate_limit_or_server_error")
    assert last_exc is not None
    raise last_exc


def pending_rows(
    conn: SupabaseConn, run_id: str, tiers: Optional[list[str]] = None, force: bool = False,
    domains: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Scored companies in `run_id` matching `tiers` that still need qualifying.

    `domains`, when given, restricts to exactly those domains (e.g. a
    top-N-by-score slice that may not align with tier boundaries) instead of
    every company in `tiers` -- still subject to the same already-qualified
    skip below.

    Without `force`, a domain already qualified for this run_id is excluded --
    this is what makes `csg qualify` cheap to re-run after partial failures
    (only the missing ones cost tokens/quota) and what the CLI's cost preview
    counts before asking for confirmation. A domain whose last attempt FAILED
    is never considered "already qualified" here -- only a row in
    `qualifications` (a real success) counts, so a previously-failed company
    is picked up again on the very next un-forced run without needing
    `force=True` at all. See `failed_rows` for filtering to just those.
    """
    # A score without recorded lineage is never qualified, `force` included.
    rows = [r for r in _tier_rows(conn, run_id, tiers, domains) if not snapshots.lineage_missing(r)]
    if force:
        return rows
    already = set(db.get_qualifications(conn, run_id).keys())
    return [r for r in rows if r["domain"] not in already]


def _tier_rows(
    conn: SupabaseConn, run_id: str, tiers: Optional[list[str]], domains: Optional[list[str]],
) -> list[dict[str, Any]]:
    want = {t.upper() for t in (tiers or ["A", "B"])}
    rows = [r for r in db.get_scores(conn, run_id) if r["tier"] in want]
    if domains is not None:
        domain_set = set(domains)
        rows = [r for r in rows if r["domain"] in domain_set]
    return rows


def blocked_domains(
    conn: SupabaseConn, run_id: str, tiers: Optional[list[str]] = None,
    domains: Optional[list[str]] = None,
) -> list[str]:
    """Domains excluded from qualification because their score has no lineage."""
    return sorted(r["domain"] for r in _tier_rows(conn, run_id, tiers, domains)
                  if snapshots.lineage_missing(r))


def failed_rows(conn: SupabaseConn, run_id: str) -> list[dict[str, Any]]:
    """Scored companies in `run_id` whose most recent qualification attempt
    failed and have no successful qualification since -- the "Retry failed"
    action's input. Distinct from `pending_rows` (which is "not yet
    attempted OR failed"): this is specifically "attempted and failed", for
    a UI that wants to show/retry only genuine failures rather than
    re-running the full pending set."""
    failed_domains = {r["domain"] for r in db.get_failed_qualifications(conn, run_id)}
    if not failed_domains:
        return []
    already = set(db.get_qualifications(conn, run_id).keys())
    failed_domains -= already
    return [r for r in db.get_scores(conn, run_id)
            if r["domain"] in failed_domains and not snapshots.lineage_missing(r)]


async def qualify_run(
    conn: SupabaseConn,
    run_id: str,
    tiers: Optional[list[str]] = None,
    limit_reqs: int = 8,
    force: bool = False,
    on_progress: Optional[Any] = None,
    domains: Optional[list[str]] = None,
    ensure_owned: Optional[Any] = None,
) -> dict[str, Any]:
    """Qualify scored companies in `run_id` whose tier is in `tiers` (default A/B).

    Pass `domains` to restrict to an exact set (e.g. top-N-by-score) rather
    than every company in `tiers`. Skips domains already qualified for this
    run_id unless `force` is set -- see `pending_rows`. Returns
    {"qualified", "skipped", "errors", "error_details"}.
    """
    backend = _select_backend()
    if ensure_owned:
        ensure_owned()
    rows = pending_rows(conn, run_id, tiers, force=force, domains=domains)

    stats: dict[str, Any] = {"qualified": 0, "skipped": 0, "errors": 0, "error_details": {}}
    blocked = blocked_domains(conn, run_id, tiers, domains)
    if blocked:
        stats["blocked_lineage_missing"] = blocked
    if not rows:
        return stats

    sem = asyncio.Semaphore(backend.max_concurrency)
    done = 0

    async def worker(row: dict[str, Any]) -> None:
        nonlocal done
        async with sem:
            if ensure_owned:
                ensure_owned()
            postings = db.get_validated_postings(conn, row["domain"], run_id=run_id)[:limit_reqs]
            postings_ctx = [
                {
                    "title": p.title,
                    "location": p.location,
                    "department": p.department,
                    "employment_type": p.employment_type,
                    "posted_at": p.posted_at.isoformat() if p.posted_at else None,
                    "description": p.description[:1500],
                }
                for p in postings
            ]
            try:
                company = _read_company(conn, row["domain"])
                if geo_scope.marked_outside(company, run_id):      # outside the run: nothing is bought for it
                    stats.setdefault("skipped_out_of_region", []).append(row["domain"])
                    return
                research = _research_context(company)
                evidenced = _verified_row(row, company)
                prompt = (_render_prompt(evidenced, postings_ctx, research) if research
                          else _render_prompt(evidenced, postings_ctx))
                qual = await _complete_with_retry(
                    backend, prompt, run_id=run_id, domain=row["domain"],
                )
                if ensure_owned:
                    ensure_owned()
                db.save_qualification(
                    conn, run_id, row["domain"],
                    pain_summary=qual.pain_summary,
                    recommended_angle=qual.recommended_angle,
                    model=backend.model,
                )
                db.save_qualification_attempt(conn, run_id, row["domain"], status="succeeded")
                conn.commit()
                stats["qualified"] += 1
            except Exception as exc:
                if isinstance(exc, (GeminiQuotaBlocked, GeminiRetryLater)):
                    raise
                if ensure_owned:
                    ensure_owned()
                stats["errors"] += 1
                reason = classify_error(exc)
                detail = f"{type(exc).__name__}: {exc}"
                stats["error_details"][row["domain"]] = f"[{reason}] {detail}"
                # Persisted even though save_qualification never ran for this
                # domain -- a failure must be queryable/retryable, not
                # indistinguishable from "never attempted" (see migrations/004).
                try:
                    db.save_qualification_attempt(
                        conn, run_id, row["domain"], status="failed",
                        error_reason=reason, error_detail=detail,
                    )
                    conn.commit()
                except Exception as persist_exc:
                    # The qualification failure itself is already recorded in
                    # stats/error_details above; losing the DB-side attempt
                    # record too must not crash the whole run over it.
                    print(f"[qualify] failed to persist attempt record for "
                          f"{row['domain']}: {persist_exc}", file=sys.stderr)
            done += 1
            if on_progress:
                on_progress(done, len(rows), row["domain"])

    # A run already under a limit keeps it; a command of its own gets one for these companies.
    with run_budget.scope(conn, run_id, len(rows), resumes=False):
        await asyncio.gather(*(worker(r) for r in rows))
    await backend.close()
    return stats


async def retry_failed_run(
    conn: SupabaseConn,
    run_id: str,
    limit_reqs: int = 8,
    on_progress: Optional[Any] = None,
    ensure_owned: Optional[Any] = None,
) -> dict[str, Any]:
    """Retry only the domains whose last qualification attempt for `run_id`
    failed (see `failed_rows`) and have not since succeeded. Reuses
    `qualify_run` with an explicit `domains` list and `force=True` -- `force`
    is needed here specifically because a failed domain has no row in
    `qualifications`, so `pending_rows` would already include it without
    `force`, but forcing keeps this call's intent explicit ("retry exactly
    these") regardless of pending_rows' own already-qualified logic.
    Returns the same {"qualified", "skipped", "errors", "error_details"}
    shape as qualify_run; {"qualified": 0, "skipped": 0, "errors": 0,
    "error_details": {}} if nothing is currently failed.
    """
    rows = failed_rows(conn, run_id)
    if not rows:
        return {"qualified": 0, "skipped": 0, "errors": 0, "error_details": {}}
    domains = [r["domain"] for r in rows]
    return await qualify_run(
        conn, run_id, limit_reqs=limit_reqs, force=True,
        on_progress=on_progress, domains=domains, ensure_owned=ensure_owned,
    )
