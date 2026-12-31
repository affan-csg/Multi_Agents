"""Best-effort Gemini usage/token tracking for the Outreach agent.

The twin of Research's usage_tracker: same public surface (``track()``,
``record_usage()``, ``dropped_records()``, ``written_records()``, ``flush()``),
same bounded background-writer design, same ``cost.py`` for token extraction and
cost estimates. A parity check in Server/ keeps the two trackers in step.

This module is purely observational. Nothing here raises into a caller and
nothing here makes a Gemini call: every token count comes from the response
already in hand, and the DB write is off the request path. A dropped row is
acceptable (best-effort metrics) but never silent -- it is counted and logged.
"""

from __future__ import annotations

import atexit
import logging
import queue as _queue
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from . import cost as _cost

log = logging.getLogger("outreach.usage")

AGENT_NAME = "outreach"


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
    model: Optional[str] = None
    response_model: Optional[str] = None
    stage: Optional[str] = None
    campaign_id: Optional[str] = None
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

    def record_prompt(self, prompt: Optional[str]) -> None:
        """Cheap, local, pre-call sizing. Stores no prompt text -- only counts."""
        if not isinstance(prompt, str):
            return
        self.prompt_chars = len(prompt)
        self.prompt_words = len(prompt.split())
        self.est_input_tokens = (len(prompt) + 3) // 4

    def record_response_meta(self, response: Any) -> None:
        """After-call capture from the response already in hand. Never raises."""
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
            model_version = getattr(response, "model_version", None)
            if isinstance(model_version, str):
                self.response_model = model_version
            traffic = getattr(meta, "traffic_type", None)
            self.est_cost_usd = _cost.estimate_cost(counts, self.model, traffic)
            self.pricing_version = _cost.pricing_version()
            if _cost.is_flex(traffic):      # priced at the Flex rate, marked as Research marks it
                self.pricing_version = f"{self.pricing_version}+flex"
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
    """Wrap one outbound call. Records a row (success or, on an exception inside
    the block, a failure) and re-raises the caller's exception unchanged. Never
    alters caller behaviour."""
    usage = _Usage(
        provider=provider, call_kind=call_kind, run_id=run_id, domain=domain,
        model=model, stage=stage or call_kind, campaign_id=campaign_id,
        attempt_no=attempt_no,
    )
    if request_id:
        usage.request_id = request_id
    usage.record_prompt(prompt)
    try:
        yield usage
    except Exception as exc:
        if usage.success:
            usage.mark_failure(
                status_code=_guess_status_code(exc),
                error_kind=_classify(exc),
                error_details={"type": type(exc).__name__, "message": str(exc)[:2000]},
            )
        raise
    finally:
        latency_ms = int((time.monotonic() - usage._start) * 1000)
        _enqueue(_row_from_usage(usage, latency_ms))


def _guess_status_code(exc: Exception) -> Optional[int]:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    return code if isinstance(code, int) else None


def _classify(exc: Exception) -> str:
    msg = str(exc).lower()
    if "429" in msg or "resource_exhausted" in msg or "rate limit" in msg:
        return "rate_limited"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    if "quota" in msg:
        return "quota_exhausted"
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
        "error_details": usage.error_details,
        "created_at": _utc_now_iso(),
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


def record_usage(provider: str, call_kind: str, **kwargs: Any) -> None:
    """Record one outcome directly (no context manager). Accepts the same
    optional fields as a row; unknown keys are ignored."""
    usage = _Usage(provider=provider, call_kind=call_kind)
    for k, v in kwargs.items():
        if hasattr(usage, k):
            setattr(usage, k, v)
    if usage.stage is None:
        usage.stage = call_kind
    latency = kwargs.get("latency_ms")
    _enqueue(_row_from_usage(usage, latency if isinstance(latency, int) else 0))


def _persist_row(row: dict[str, Any]) -> None:
    try:
        from . import db
        conn = db.connect()
        try:
            db.insert_api_usage(conn, [row])
        finally:
            close = getattr(conn, "close", None)
            if callable(close):
                close()
    except Exception:
        pass  # usage logging must never surface an error to anything


# Indirection point for the write; tests replace it so no row reaches a live DB.
_write_row = _persist_row


# --- bounded background writer (identical design to Research's) --------------

_MAX_QUEUE = 2000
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
            if item is None:
                return
            _write_row(item)
            _written += 1
        except Exception:
            pass
        finally:
            q.task_done()


def _enqueue(row: dict[str, Any]) -> None:
    global _dropped
    try:
        q = _ensure_worker()
        if q is None:
            return
        q.put_nowait(row)
    except _queue.Full:
        _dropped += 1
        log.warning("usage_record_dropped provider=%s call_kind=%s dropped_total=%s",
                    row.get("provider"), row.get("call_kind"), _dropped)
    except Exception:
        pass


def dropped_records() -> int:
    return _dropped


def written_records() -> int:
    return _written


def flush(timeout: float = _SHUTDOWN_DRAIN_SECONDS) -> bool:
    q = _queue_obj
    if q is None:
        return True
    deadline = time.monotonic() + timeout
    while not q.empty() and time.monotonic() < deadline:
        time.sleep(0.01)
    return q.empty()


@atexit.register
def _shutdown() -> None:
    try:
        flush(_SHUTDOWN_DRAIN_SECONDS)
        q = _queue_obj
        if q is not None:
            try:
                q.put_nowait(None)
            except Exception:
                pass
    except Exception:
        pass
