"""Best-effort usage/quota tracking for Gemini and Hunter.io calls.

Feeds the Settings > Usage tab (requests, tokens, 429s, retries over time).
This module is purely observational: `record()` must never raise into the
caller and must never slow down the research/qualify/contacts flow it is
instrumenting. A dropped usage row is an acceptable loss; a broken research
run is not.

Writes go to Supabase in a fire-and-forget background thread so a slow or
unreachable DB never adds latency to the provider call it is recording. Call
sites wrap an existing provider call with `track()` and add no other
control-flow changes -- retries, fallbacks, and exceptions raised to callers
are exactly what they were before instrumentation.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from . import cost as _cost
from . import job_lease, run_budget
from .diagnostics import log_event, worker_version

AGENT_NAME = "research"

_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _Usage:
    provider: str
    call_kind: str
    run_id: Optional[str] = None
    domain: Optional[str] = None
    success: bool = True
    status_code: Optional[int] = None
    error_kind: Optional[str] = None
    retry_count: int = 0
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    error_details: Optional[dict[str, Any]] = None
    # Token components the api_usage columns do not carry (thinking, search
    # tool, cache). Logged on the provider_call diagnostic event only -- no
    # schema change.
    token_details: Optional[dict[str, int]] = None
    # --- AI usage monitoring (added columns; all optional, all nullable) ------
    model: Optional[str] = None               # requested model id
    response_model: Optional[str] = None       # model/version Gemini echoes back
    stage: Optional[str] = None                # finer than call_kind
    campaign_id: Optional[str] = None          # Outreach only; None here
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    attempt_no: int = 1
    thinking_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    tool_tokens: Optional[int] = None
    grounding_requests: Optional[int] = None
    prompt_chars: Optional[int] = None
    prompt_words: Optional[int] = None
    response_chars: Optional[int] = None
    response_words: Optional[int] = None
    est_input_tokens: Optional[int] = None
    est_cost_usd: Optional[float] = None
    pricing_version: Optional[str] = None
    _start: float = field(default_factory=time.monotonic)

    def record_prompt(self, prompt: Optional[str]) -> None:
        """Cheap, local, pre-call sizing. Stores no prompt text -- only counts
        and a ~chars/4 input-token estimate (flagged as an estimate upstream)."""
        if not isinstance(prompt, str):
            return
        self.prompt_chars = len(prompt)
        self.prompt_words = len(prompt.split())
        self.est_input_tokens = (len(prompt) + 3) // 4

    def record_response_meta(self, response: Any) -> None:
        """After-call capture from the response already in hand: token
        breakdown, grounding requests, response size, echoed model, and the
        cost estimate. Never raises and never makes a provider call."""
        try:
            text = getattr(response, "text", None)
            if isinstance(text, str):
                self.response_chars = len(text)
                self.response_words = len(text.split())
            meta = getattr(response, "usage_metadata", None)
            counts = _cost.extract_tokens(meta, response)
            self.prompt_tokens = counts.prompt_tokens
            self.completion_tokens = counts.completion_tokens
            self.total_tokens = counts.total_tokens
            self.thinking_tokens = counts.thinking_tokens
            self.cached_tokens = counts.cached_tokens
            self.tool_tokens = counts.tool_tokens
            self.grounding_requests = counts.grounding_requests
            self.token_details = _detail_map(counts)
            model_version = getattr(response, "model_version", None)
            if isinstance(model_version, str):
                self.response_model = model_version
            traffic = getattr(meta, "traffic_type", None)
            self.est_cost_usd = _cost.estimate_cost(counts, self.model, traffic)
            self.pricing_version = _cost.pricing_version()
            if _cost.is_flex(traffic):
                # Marks the row as priced at the Flex rate (no new column).
                self.pricing_version = f"{self.pricing_version}+flex"
        except Exception:
            pass  # after-call capture must never surface to the caller

    def mark_failure(
        self, status_code: Optional[int] = None, error_kind: Optional[str] = None,
        error_details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.success = False
        if status_code is not None:
            self.status_code = status_code
        if error_kind is not None:
            self.error_kind = error_kind
        if error_details is not None:
            self.error_details = error_details

    def set_tokens(self, prompt: Optional[int] = None, completion: Optional[int] = None, total: Optional[int] = None) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = total if total is not None else (
            (prompt or 0) + (completion or 0) if prompt is not None or completion is not None else None
        )


_TOKEN_DETAIL_FIELDS = {
    "thoughts": "thoughts_token_count",
    "tool_use_prompt": "tool_use_prompt_token_count",
    "cached_content": "cached_content_token_count",
}


def gemini_token_details(meta: Any) -> Optional[dict[str, int]]:
    """Thinking / search-tool / cached token counts from Gemini usage
    metadata, when the SDK reports them; None when it reports none."""
    if meta is None:
        return None
    details = {
        name: value for name, attr in _TOKEN_DETAIL_FIELDS.items()
        if isinstance(value := getattr(meta, attr, None), int)
    }
    return details or None


def _detail_map(counts: "_cost.TokenCounts") -> Optional[dict[str, int]]:
    """The thinking/tool/cached subset, for the diagnostic event (unchanged
    shape, so existing readers keep working)."""
    details = {
        "thoughts": counts.thinking_tokens,
        "tool_use_prompt": counts.tool_tokens,
        "cached_content": counts.cached_tokens,
    }
    kept = {k: v for k, v in details.items() if isinstance(v, int)}
    return kept or None


@dataclass
class _Operation:
    """One question put to a provider, however many times it has to be sent."""
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    attempts: int = 0
    reason: Optional[str] = None   # why the next attempt is being made


_OPERATION: "ContextVar[Optional[_Operation]]" = ContextVar("usage_operation", default=None)
_CURRENT: "ContextVar[Optional[_Usage]]" = ContextVar("usage_current", default=None)


@contextmanager
def operation(*, separate: bool = False) -> Iterator[_Operation]:
    """Group every ``track()`` inside the block as attempts of one request: same
    ``request_id``, ``attempt_no`` 1, 2, 3 ... Nesting reuses the outer one, unless this is a
    ``separate`` question asked meanwhile, which must not be counted as a retry of the outer one."""
    active = _OPERATION.get()
    if active is not None and not separate:
        yield active
        return
    op = _Operation()
    token = _OPERATION.set(op)
    try:
        yield op
    finally:
        _OPERATION.reset(token)


@dataclass
class Spend:
    """What the requests made inside one ``spend_meter()`` block cost: an estimate
    at list price (tokens, plus every search query), from each reply's usage data."""
    usd: float = 0.0
    queries: int = 0
    requests: int = 0


_METER: "ContextVar[Optional[Spend]]" = ContextVar("usage_meter", default=None)


@contextmanager
def spend_meter() -> Iterator[Spend]:
    spend = Spend()
    token = _METER.set(spend)
    try:
        yield spend
    finally:
        _METER.reset(token)


def _meter(usage: "_Usage") -> None:
    rates = _cost.grounding_rates() or {}
    queries = usage.grounding_requests or 0
    usd = (usage.est_cost_usd or 0.0) + queries * rates.get("per_thousand_after", 14.0) / 1000.0
    run_budget.add(usd)
    spend = _METER.get()
    if spend is None:
        return
    spend.requests += 1
    spend.queries += queries
    spend.usd += usd


def repeating(reason: str) -> None:
    """Say why the next attempt of the current operation is being made."""
    op = _OPERATION.get()
    if op is not None:
        op.reason = reason


def _note_reason(usage: _Usage, reason: Optional[str]) -> None:
    if reason and usage.attempt_no > 1:
        usage.error_details = {**(usage.error_details or {}), "retry_reason": reason}


def retry_in_place(exc: Exception, reason: str) -> None:
    """A physical attempt inside the current ``track()`` block failed and is about
    to be sent again: record it as its own row and carry on as the next attempt.
    Never raises."""
    try:
        usage = _CURRENT.get()
        if usage is None:
            return
        failed = copy.copy(usage)
        failed.mark_failure(
            status_code=_guess_status_code(exc), error_kind=classify_error(exc),
            error_details=_provider_error_details(exc, usage.provider),
        )
        _note_reason(failed, (usage.error_details or {}).get("retry_reason"))
        _record_async(failed, int((time.monotonic() - usage._start) * 1000))
        op = _OPERATION.get()
        if op is not None:
            op.attempts += 1
            usage.attempt_no = op.attempts
        else:
            usage.attempt_no += 1
        usage.retry_count = 1
        usage.error_details = {"retry_reason": reason}
        usage._start = time.monotonic()
    except Exception:
        pass


@contextmanager
def track(
    provider: str,
    call_kind: str,
    run_id: Optional[str] = None,
    domain: Optional[str] = None,
    *,
    model: Optional[str] = None,
    stage: Optional[str] = None,
    campaign_id: Optional[str] = None,
    request_id: Optional[str] = None,
    attempt_no: int = 1,
    prompt: Optional[str] = None,
) -> Iterator[_Usage]:
    """Wrap one outbound call. On any exception raised inside the block, the
    row is recorded as a failure (best-guess status_code/error_kind from the
    exception) and the exception is re-raised unchanged -- this context
    manager never swallows or alters caller behavior.

    Usage:
        with track("gemini", "enrich_firmographics", domain=d, model=MODEL,
                   stage="enrich", prompt=prompt) as u:
            response = client.models.generate_content(...)
            u.record_response_meta(response)

    ``request_id`` groups a logical operation's physical attempts; pass the same
    value with an incrementing ``attempt_no`` for each retry/repair so overhead
    is just the rows beyond attempt 1.
    """
    job_lease.check()       # nothing is sent, or recorded, for a job that is no longer this worker's
    usage = _Usage(
        provider=provider, call_kind=call_kind, run_id=run_id, domain=domain,
        model=model, stage=stage or call_kind, campaign_id=campaign_id,
        attempt_no=attempt_no,
    )
    if request_id:
        usage.request_id = request_id
    op = _OPERATION.get()
    if op is not None:
        op.attempts += 1
        usage.request_id, usage.attempt_no = op.request_id, op.attempts
        _note_reason(usage, op.reason)
        op.reason = None
    usage.record_prompt(prompt)
    token = _CURRENT.set(usage)
    try:
        yield usage
    except asyncio.CancelledError:
        # The old to_thread implementation recorded a successful usage row
        # when its awaiting coroutine was cancelled, even though the provider
        # result was discarded. A cancelled in-flight call is a failed
        # attempt for telemetry purposes; the caller still decides whether it
        # was a timeout, job cancellation, or shutdown.
        if usage.success:
            usage.mark_failure(
                error_kind="timeout",
                error_details={
                    "type": "CancelledError",
                    "message": "provider call was cancelled before a result was applied",
                },
            )
        raise
    except Exception as exc:
        if usage.success:  # not already marked by the caller
            usage.mark_failure(
                status_code=_guess_status_code(exc), error_kind=classify_error(exc),
                error_details=_provider_error_details(exc, provider),
            )
        raise
    finally:
        _CURRENT.reset(token)
        latency_ms = int((time.monotonic() - usage._start) * 1000)
        _record_async(usage, latency_ms)


def _guess_status_code(exc: Exception) -> Optional[int]:
    # httpx.HTTPStatusError (raised by resp.raise_for_status(), the common
    # path for every plain-httpx call site here) carries the real status on
    # .response, not on .code/.status_code -- check it first so a 4xx/5xx
    # from Hunter is recorded exactly, not just guessed at 429.
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    if "429" in str(exc):
        return 429
    return None


def _provider_error_details(exc: Exception, provider: str) -> dict[str, Any]:
    root_exc = exc
    while getattr(root_exc, "__cause__", None) is not None:
        root_exc = root_exc.__cause__
    response = getattr(root_exc, "response", None)
    body = getattr(root_exc, "details", None)
    if body is None:
        body = getattr(response, "text", None)
    if isinstance(body, str):
        body = body[:4000]
    headers = getattr(response, "headers", None) or {}
    retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
    quota_type = getattr(exc, "classification", None)
    if provider == "gemini":
        try:
            from .discovery.gemini_keys import classify_gemini_error
            quota_type = classify_gemini_error(exc)
        except Exception:
            pass
    return {
        "type": type(root_exc).__name__,
        "message": str(root_exc)[:2000],
        "response": body,
        "retry_after": retry_after,
        "quota_type": quota_type,
        # No usage data came back, so the row's empty cost means "not reported", not "free".
        **({"cost_unknown": True} if is_deadline_exceeded(exc) else {}),
    }


def is_deadline_exceeded(exc: Optional[BaseException]) -> bool:
    """True when Google itself ended a Gemini request at its own time limit (504
    DEADLINE_EXCEEDED). The request is over and no answer will follow, so asking again cannot
    produce two. Our own timeouts and other sites' 504 pages are not this. Never raises."""
    if exc is None:
        return False
    try:
        if str(getattr(exc, "status", None) or "").upper() == "DEADLINE_EXCEEDED":
            return True
        if "504 DEADLINE_EXCEEDED" in str(exc):
            return True
        if getattr(exc, "code", None) == 504:
            from google.genai import errors
            return isinstance(exc, errors.APIError)     # a 504 without a readable body
    except Exception:
        pass
    return False


def classify_error(exc: Exception) -> str:
    if isinstance(exc, run_budget.BudgetExceeded):
        return "budget_exhausted"
    """Best-guess classification of any provider exception into one of:
    'timeout', 'connection_error', 'quota_exhausted', 'rate_limited',
    'parse_error', 'other'. Shared by usage_tracker's own recording and by
    call sites (discovery/research.py, discover.py) that want the SAME
    classification to show up in a run's user-facing failure reason, not
    just in the Usage tab -- so "why did this fail" reads the same way in
    both places instead of two independently-maintained heuristics drifting
    apart. Never raises -- an exception during classification just falls
    through to 'other', since misclassifying a failure must never itself
    break error handling.
    """
    classification = getattr(exc, "classification", None)
    if classification in {"rpm", "tpm"}:
        return "rate_limited"
    if classification in {"daily_quota", "monthly_quota"}:
        return "quota_exhausted"
    if classification == "temporary_capacity":
        return "rate_limited"
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    status_code = status_code or getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code == 432:
        return "quota_exhausted"
    if is_deadline_exceeded(exc):
        return "timeout"
    try:
        import httpx
        if isinstance(exc, (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.PoolTimeout)):
            return "timeout"
    except Exception:
        pass
    if isinstance(exc, ConnectionError):
        # Builtin/socket connection failures (including provider SDK wrappers
        # that do not expose httpx's exception classes) are the same
        # operational condition: the request never reached a usable provider.
        return "connection_error"
    try:
        from .discovery.gemini_keys import is_connection_error, is_daily_quota_exhausted
        if is_connection_error(exc):
            return "connection_error"
        if is_daily_quota_exhausted(exc):
            return "quota_exhausted"
    except Exception:
        pass
    message = str(exc)
    if "timed out" in message.lower() or "timeout" in type(exc).__name__.lower():
        return "timeout"
    if isinstance(exc, ValueError) or "parse" in type(exc).__name__.lower() or "json" in message.lower():
        return "parse_error"
    if "429" in message or "RESOURCE_EXHAUSTED" in message or "rate limit" in message.lower():
        return "rate_limited"
    return "other"


def _row_from_usage(usage: _Usage, latency_ms: int) -> dict[str, Any]:
    return {
        "provider": usage.provider,
        "call_kind": usage.call_kind,
        "run_id": usage.run_id,
        "domain": usage.domain,
        "success": usage.success,
        "status_code": usage.status_code,
        "error_kind": usage.error_kind,
        "retry_count": usage.retry_count,
        "latency_ms": latency_ms,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "worker_version": worker_version(),
        "error_details": usage.error_details,
        "created_at": _utc_now_iso(),
        # --- AI usage monitoring columns -------------------------------------
        "agent": AGENT_NAME,
        "model": usage.model,
        "response_model": usage.response_model,
        "stage": usage.stage,
        "campaign_id": usage.campaign_id,
        "request_id": usage.request_id,
        "attempt_no": usage.attempt_no,
        "thinking_tokens": usage.thinking_tokens,
        "cached_tokens": usage.cached_tokens,
        "tool_tokens": usage.tool_tokens,
        "grounding_requests": usage.grounding_requests,
        "prompt_chars": usage.prompt_chars,
        "prompt_words": usage.prompt_words,
        "response_chars": usage.response_chars,
        "response_words": usage.response_words,
        "est_input_tokens": usage.est_input_tokens,
        "est_cost_usd": usage.est_cost_usd,
        "pricing_version": usage.pricing_version,
    }


def _record_async(usage: _Usage, latency_ms: int) -> None:
    try:
        _meter(usage)
    except Exception:  # accounting never interrupts a request
        pass
    row = _row_from_usage(usage, latency_ms)
    log_event(
        "provider_call",
        provider=usage.provider,
        call_kind=usage.call_kind,
        run_id=usage.run_id,
        domain=usage.domain,
        success=usage.success,
        status_code=usage.status_code,
        error_kind=usage.error_kind,
        error_details=usage.error_details,
        worker_version=row["worker_version"],
        retry_count=usage.retry_count,
        latency_ms=latency_ms,
        created_at=row["created_at"],
        **({"token_details": usage.token_details} if usage.token_details else {}),
    )
    _enqueue(row)


def _persist_row(row: dict[str, Any]) -> None:
    try:
        from . import db
        conn = db.connect()
        try:
            db.insert_api_usage(conn, [row])
        finally:
            conn.close()
    except Exception:
        pass  # usage logging must never surface an error to anything


# Indirection point for the write itself. The offline test suite replaces this
# for the whole session (tests/conftest.py) so the background worker can never
# reach the live api_usage table. Tests that assert the persisted row opt back
# into `_persist_row` explicitly.
_write_row = _persist_row


# --- bounded background writer ---------------------------------------------
#
# One worker thread drains a bounded queue, instead of a thread per call. This
# keeps thread count flat under a burst (a big research run), still never blocks
# the caller (enqueue is non-blocking; a full queue DROPS the row and counts it
# rather than waiting), and shuts down gracefully (atexit drains what is queued
# within a short deadline). A dropped row is acceptable for a best-effort
# metrics table, but it is never silent: `dropped_records()` exposes the count,
# the Usage endpoint surfaces it, and each drop logs once.

import atexit
import queue as _queue

_MAX_QUEUE = 2000            # bound: memory stays flat even under a burst
_SHUTDOWN_DRAIN_SECONDS = 3.0

_queue_obj: "Optional[_queue.Queue[Optional[dict[str, Any]]]]" = None
_worker: Optional[threading.Thread] = None
_dropped = 0
_written = 0
_worker_lock = threading.Lock()


def _ensure_worker() -> "Optional[_queue.Queue[Optional[dict[str, Any]]]]":
    global _queue_obj, _worker
    with _worker_lock:
        if _queue_obj is None:
            _queue_obj = _queue.Queue(maxsize=_MAX_QUEUE)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(
                target=_drain_loop, args=(_queue_obj,),
                name="usage-writer", daemon=True,
            )
            _worker.start()
        return _queue_obj


def _drain_loop(q: "_queue.Queue[Optional[dict[str, Any]]]") -> None:
    global _written
    while True:
        item = q.get()
        try:
            if item is None:  # shutdown sentinel
                return
            _write_row(item)
            _written += 1
        except Exception:
            pass  # never let a write error kill the worker
        finally:
            q.task_done()


def _enqueue(row: dict[str, Any]) -> None:
    """Hand a row to the background writer without ever blocking the caller.
    A full queue drops the row (counted + logged once), never waits."""
    global _dropped
    try:
        q = _ensure_worker()
        if q is None:
            return
        q.put_nowait(row)
    except _queue.Full:
        _dropped += 1
        log_event("usage_record_dropped", provider=row.get("provider"),
                  call_kind=row.get("call_kind"), dropped_total=_dropped)
    except Exception:
        pass  # enqueue must never surface to the caller


def dropped_records() -> int:
    """How many usage rows were dropped because the writer queue was full.
    Surfaced on the Usage endpoint as tracking overhead; 0 in normal operation."""
    return _dropped


def written_records() -> int:
    """How many usage rows the background writer has persisted this process."""
    return _written


def flush(timeout: float = _SHUTDOWN_DRAIN_SECONDS) -> bool:
    """Block until the queued rows are written or ``timeout`` elapses. Returns
    True if the queue drained in time. Used by graceful shutdown and tests; not
    on any request path."""
    q = _queue_obj
    if q is None:
        return True
    deadline = time.monotonic() + timeout
    while not q.empty() and time.monotonic() < deadline:
        time.sleep(0.01)
    return q.empty()


@atexit.register
def _shutdown() -> None:
    """Best-effort graceful drain at process exit: give the writer a short window
    to flush what is queued, then stop it. Never raises."""
    try:
        flush(_SHUTDOWN_DRAIN_SECONDS)
        q = _queue_obj
        if q is not None:
            try:
                q.put_nowait(None)  # wake the worker to exit
            except Exception:
                pass
    except Exception:
        pass


def record_usage(
    provider: str,
    call_kind: str,
    *,
    run_id: Optional[str] = None,
    domain: Optional[str] = None,
    success: bool = True,
    status_code: Optional[int] = None,
    error_kind: Optional[str] = None,
    retry_count: int = 0,
    latency_ms: Optional[int] = None,
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    error_details: Optional[dict[str, Any]] = None,
) -> None:
    """Record one provider outcome without affecting the provider call path."""
    row = {
        "provider": provider,
        "call_kind": call_kind,
        "run_id": run_id,
        "domain": domain,
        "success": success,
        "status_code": status_code,
        "error_kind": error_kind,
        "retry_count": retry_count,
        "latency_ms": latency_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "worker_version": worker_version(),
        "error_details": error_details,
        "created_at": _utc_now_iso(),
        "agent": AGENT_NAME,
        "stage": call_kind,
    }
    log_event(
        "provider_call",
        provider=provider,
        call_kind=call_kind,
        run_id=run_id,
        domain=domain,
        success=success,
        status_code=status_code,
        error_kind=error_kind,
        error_details=error_details,
        worker_version=row["worker_version"],
        retry_count=retry_count,
        latency_ms=latency_ms,
        created_at=row["created_at"],
    )
    _enqueue(row)
