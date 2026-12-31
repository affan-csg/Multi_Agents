"""The Outreach Agent's only door to a language model.

Every model call in Outreach -- cold-email drafting, revisions, redrafts, the
Conversation Agent's classifier, replies and follow-ups -- goes through
``generate`` below, and ``generate`` talks to exactly one provider with exactly
one credential: Google Gemini, using the single ``GEMINI_API_KEY`` variable.

What this module deliberately does NOT do:

  * No key rotation. ``GEMINI_API_KEY_2``, ``_3`` ... are never read, even when
    the combined server's environment happens to hold them for the Research
    Agent.
  * No other provider. There is no Anthropic, Groq or Tavily path, and no
    web-search drafting. When Gemini cannot answer, the caller gets a
    structured, explainable failure (never an exception) and decides what its
    own non-model fallback is -- the static template for a cold draft, a manual
    reply for a conversation.
  * No leaking. Prompts contain prospect data and the key is a secret, so
    neither is ever logged, returned or put in an event. A failure carries a
    fixed, human-readable description chosen from the failure *code*; the raw
    provider exception text is only inspected to choose that code, never
    copied out. ``redact`` is still applied to everything that leaves the
    module as a belt-and-braces measure.

Failure codes (``LlmFailure.code``):

  no_key          GEMINI_API_KEY is not set
  auth            Gemini rejected the key (401/403, "API key not valid")
  quota_daily     the per-day quota is spent; retrying today cannot help
  rate_limited    a per-minute limit; recovers in seconds, retried once
  unavailable     5xx, a dropped connection or a timeout; retried once
  empty_response  Gemini answered with no text (empty, or blocked)
  bad_request     Gemini rejected the request itself (HTTP 400/404 ...)
  error           anything else

Callers may also record two codes of their own through ``LlmFailure`` --
``unparseable`` (the model answered, but not in the SUBJECT/BODY shape) and
``no_research_data`` (nothing to personalize from, so no call was made).

Retry policy: at most ONE retry, only for ``rate_limited`` and ``unavailable``,
after a short pause capped at ``MAX_RETRY_DELAY_SECONDS``. Never for
``no_key``, ``auth`` or ``quota_daily``, and never against another provider.

Flex (off by default, ``OUTREACH_GEMINI_FLEX``): the same model and prompt at half the token
price, answered more slowly. Only first drafts written by a background import job use it
(``background``); a person waiting for a draft, revisions, replies and follow-ups never do.
Whatever ends a Flex attempt, the request is then made as a standard one with its usual retry.

Timeout: each request carries ``HttpOptions(timeout=...)`` (milliseconds, as
google-genai 3.2.0 documents it) inside its ``GenerateContentConfig``. The SDK's
own ``retry_options`` is left unset so this module is the only place that
decides whether a call is repeated.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Iterator, Optional

from . import model_guard, spend_limit

log = logging.getLogger("outreach.llm")

# The one model Outreach and the Conversation Agent call. Derived from the central
# guard so it can never drift from Research's constant (see outreach/model_guard.py).
GEMINI_MODEL = model_guard.GEMINI_MODEL
API_KEY_ENV = "GEMINI_API_KEY"

REQUEST_TIMEOUT_SECONDS = 45.0
MAX_RETRIES = 1  # one retry on top of the first attempt, never more
MAX_RETRY_DELAY_SECONDS = 10.0
DEFAULT_RETRY_DELAY_SECONDS = {"rate_limited": 3.0, "unavailable": 2.0}

PROVIDER_CODES = (
    "no_key", "auth", "quota_daily", "rate_limited", "unavailable",
    "empty_response", "bad_request", "error",
)
# Codes only a caller can decide (see module docstring).
CALLER_CODES = ("unparseable", "no_research_data")

# Failures that will fail the same way if asked again a moment later in the
# same request flow, so a caller with two prompts to try (draft_message's two
# tiers) should not spend a second call on them.
FATAL_CODES = frozenset({"no_key", "auth", "quota_daily"})
_RETRYABLE = frozenset({"rate_limited", "unavailable"})

_DESCRIPTIONS = {
    "no_key": "GEMINI_API_KEY is not set, so no model call was made",
    "auth": "Gemini rejected the API key (authentication or permission error)",
    "quota_daily": "Gemini's daily quota is exhausted; it resets within a day",
    "rate_limited": "Gemini's per-minute rate limit was hit; try again shortly",
    "unavailable": "Gemini was temporarily unavailable (server error, timeout or network failure)",
    "empty_response": "Gemini returned no text (an empty or blocked response)",
    "bad_request": "Gemini rejected the request as invalid",
    "error": "Gemini call failed with an unexpected error",
    "unparseable": "the model answered, but not in the expected SUBJECT/BODY format",
    "no_research_data": "no research data on file to personalize from, so no model call was made",
    "budget_exhausted": "today's Gemini spending limit is reached, so no model call was made",
}


@dataclass(frozen=True)
class LlmFailure:
    """Why a call produced no usable text. Safe to store, log and return."""

    code: str
    message: str = ""
    http_status: Optional[int] = None
    attempts: int = 0
    purpose: str = ""

    def __post_init__(self) -> None:
        if not self.message:
            object.__setattr__(self, "message", _DESCRIPTIONS.get(self.code, _DESCRIPTIONS["error"]))
        object.__setattr__(self, "message", redact(self.message))

    def as_detail(self) -> dict:
        """The JSON shape stored in an audit event and returned by the API."""
        out: dict = {"code": self.code, "message": self.message}
        if self.http_status is not None:
            out["http_status"] = self.http_status
        if self.attempts:
            out["attempts"] = self.attempts
        if self.purpose:
            out["purpose"] = self.purpose
        return out

    def __str__(self) -> str:
        return f"{self.message} [{self.code}]"


@dataclass(frozen=True)
class LlmResult:
    """What ``generate`` returns: text, or a failure -- never both, never raised."""

    text: Optional[str] = field(default=None, repr=False)
    failure: Optional[LlmFailure] = None
    attempts: int = 0
    model: str = GEMINI_MODEL

    @property
    def ok(self) -> bool:
        return bool(self.text) and self.failure is None


# --- secrets ----------------------------------------------------------------

_KEY_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{16,}"),           # Google API keys
    re.compile(r"(?i)\b(?:sk|gsk|tvly|xai)[-_][0-9A-Za-z_\-]{12,}"),  # other providers' key shapes
    re.compile(r"(?i)bearer\s+[0-9A-Za-z._\-]{12,}"),
    re.compile(r"(?i)([?&]key=)[^&\s\"']+"),
    re.compile(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*[\"']?)[0-9A-Za-z_\-]{8,}"),
)
_MAX_LEN = 300


def redact(text: object) -> str:
    """Strip anything that looks like a credential from ``text`` and shorten it.

    Removes the configured ``GEMINI_API_KEY`` value verbatim, Google ``AIza...``
    keys, other providers' key shapes, bearer tokens and ``key=`` query
    parameters. Never raises."""
    try:
        s = "" if text is None else str(text)
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if len(key) >= 6:
            s = s.replace(key, "[redacted]")
        for pat in _KEY_PATTERNS:
            s = pat.sub(lambda m: (m.group(1) if m.groups() else "") + "[redacted]", s)
        if len(s) > _MAX_LEN:
            s = s[:_MAX_LEN] + "..."
        return s
    except Exception:  # pragma: no cover - redaction must never be the thing that fails
        return "[unprintable]"


# --- failure side channel ---------------------------------------------------

_last_failure: contextvars.ContextVar[Optional[LlmFailure]] = contextvars.ContextVar(
    "outreach_llm_last_failure", default=None)
_purpose: contextvars.ContextVar[str] = contextvars.ContextVar("outreach_llm_purpose", default="llm")
# Optional usage-attribution context (company domain, campaign) for AI usage
# monitoring. Purely a label on the usage row -- never changes behaviour. Set via
# the `context()` manager around a drafting/revision/reply block.
_usage_context: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "outreach_llm_usage_context", default={})


def last_failure() -> Optional[LlmFailure]:
    """The failure of the most recent ``generate`` in this context (thread or
    task), or None if it succeeded or none was made. Lets the string-returning
    compatibility wrappers (``personalize._call_llm``, ``classifier._call_llm``)
    keep their signatures while callers still learn *why* they got None."""
    return _last_failure.get()


def reset_failure() -> None:
    """Forget the last failure. Callers do this before a call they will read
    ``last_failure`` after, so a stubbed model can never expose an old one."""
    _last_failure.set(None)


def record_failure(code: str, *, purpose: str = "") -> LlmFailure:
    """Record a failure that only the caller can see (``unparseable``) so it is
    reported the same way as a provider one."""
    failure = LlmFailure(code=code, purpose=purpose or _purpose.get())
    _last_failure.set(failure)
    return failure


def describe_failure(default: str = "no response from the language model") -> str:
    """One sentence for the last failure, or ``default`` if there is none."""
    failure = _last_failure.get()
    return str(failure) if failure else default


@contextlib.contextmanager
def purpose(name: str) -> Iterator[None]:
    """Label every ``generate`` inside the block (drafting, revision,
    follow-up, classification ...) so a failure log line says what was being
    attempted. Purely a label: it never changes behaviour."""
    token = _purpose.set(name)
    try:
        yield
    finally:
        _purpose.reset(token)


@contextlib.contextmanager
def context(*, domain: Optional[str] = None, campaign_id: Optional[str] = None,
            run_id: Optional[str] = None, campaign_run_id: Optional[str] = None) -> Iterator[None]:
    """Attribute every ``generate`` inside the block to a company, campaign and/or
    research run for AI usage monitoring. Blocks nest: an inner block fills in what
    is still unknown and never replaces what an outer one said (the campaign's run
    wins over the company's latest import). Purely a label on the usage row: it
    never changes drafting, sending or any behaviour."""
    merged = dict(_usage_context.get())
    for key, value in (("domain", domain), ("campaign_id", campaign_id), ("run_id", run_id),
                       ("campaign_run_id", campaign_run_id)):
        if value and not merged.get(key):
            merged[key] = value
    token = _usage_context.set(merged)
    try:
        yield
    finally:
        _usage_context.reset(token)


def campaign_run_id() -> Optional[str]:
    """The research run of the campaign the current block is writing for, when known."""
    return _usage_context.get().get("campaign_run_id")


@contextlib.contextmanager
def campaign_context(conn, campaign_id: Optional[str], *, domain: Optional[str] = None) -> Iterator[None]:
    """``context`` for work done on a campaign's card: the campaign and the research run it was made from. One read
    of the campaign; a read that fails only leaves the run unlabelled."""
    run = None
    try:
        from . import db
        found = db.get_campaign(conn, campaign_id) if campaign_id else None
        run = found.research_run_id if found else None
    except Exception:
        log.debug("usage attribution: campaign %s could not be read", campaign_id, exc_info=True)
    with context(domain=domain, campaign_id=campaign_id, campaign_run_id=run):
        yield


# --- the client -------------------------------------------------------------

def make_gemini_client(api_key: str):
    """Build the Google Cloud Agent Platform Express Mode client."""
    from google import genai

    return genai.Client(enterprise=True, api_key=api_key)


def api_key() -> str:
    """The one credential: ``GEMINI_API_KEY``, nothing else."""
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _sleep(seconds: float) -> None:
    """Indirection so tests can observe and skip the pause."""
    time.sleep(seconds)


# --- Flex, for drafts nobody is waiting for ---------------------------------

FLEX_ENV = "OUTREACH_GEMINI_FLEX"
FLEX_TIMEOUT_ENV = "OUTREACH_GEMINI_FLEX_TIMEOUT_SECONDS"
FLEX_TIMEOUT_SECONDS = 90.0
# Research gives up on an import job that shows no progress for 300 s, and one company can take three
# requests: a longer wait could make a hand-off look stuck.
FLEX_TIMEOUT_MAX_SECONDS = 90.0
FLEX_HEADERS = {"X-Vertex-AI-LLM-Request-Type": "shared", "X-Vertex-AI-LLM-Shared-Request-Type": "flex"}


@dataclass
class _Background:
    """One background job. After a Flex request that failed or was slow, the rest of the job is standard."""

    flex: bool = True


_background: contextvars.ContextVar[Optional[_Background]] = contextvars.ContextVar(
    "outreach_llm_background", default=None)


@contextlib.contextmanager
def background(job: bool = True) -> Iterator[None]:
    """Nobody is waiting for the ``generate`` calls inside the block. ``background(False)`` inside it marks
    a part that must stay quick."""
    token = _background.set(_Background() if job else None)
    try:
        yield
    finally:
        _background.reset(token)


def flex_enabled() -> bool:
    return os.environ.get(FLEX_ENV, "").strip().lower() in {"1", "true", "yes"}


def flex_timeout_seconds() -> float:
    try:
        value = float(os.environ.get(FLEX_TIMEOUT_ENV, "") or FLEX_TIMEOUT_SECONDS)
    except ValueError:
        return FLEX_TIMEOUT_SECONDS
    return min(value, FLEX_TIMEOUT_MAX_SECONDS) if value > 0 else FLEX_TIMEOUT_SECONDS


def _flex_job(label: str) -> Optional[_Background]:
    """The background job whose next request is to be Flex, if it is."""
    job = _background.get()
    return job if job is not None and job.flex and label == "drafting" and flex_enabled() else None


# --- classifying provider errors -------------------------------------------

_TRANSPORT_NAMES = frozenset({
    "TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout",
    "ConnectError", "ReadError", "WriteError", "NetworkError", "TransportError",
    "RemoteProtocolError", "ProtocolError", "ConnectionError", "TimeoutError",
    "ServerDisconnectedError", "ClientConnectionError", "ClientOSError",
    "ConnectionResetError", "ConnectionRefusedError", "ConnectionAbortedError",
})
_PROVIDER_STATUS = re.compile(r"^[A-Z][A-Z_]{2,40}$")


def _http_status(exc: BaseException) -> Optional[int]:
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return value
    return None


def _provider_status(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    return status if isinstance(status, str) and _PROVIDER_STATUS.match(status) else ""


def _error_body(exc: BaseException) -> dict:
    details = getattr(exc, "details", None)
    body = details if isinstance(details, dict) else {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def _daily_quota(exc: BaseException) -> bool:
    """For a 429/RESOURCE_EXHAUSTED: True when the violated quota is per day.

    Same lookup the previous multi-key code used, kept because it was checked
    against real 429 responses: the parsed body can sit top-level or under
    "error", the violations list is sometimes only a generic help link even for
    a genuine daily-quota 429, so the message text is the fallback."""
    for d in _error_body(exc).get("details", []) or []:
        if not isinstance(d, dict):
            continue
        for violation in d.get("violations", []) or []:
            if not isinstance(violation, dict):
                continue
            quota_id = violation.get("quotaId") or ""
            if "PerDay" in quota_id:
                return True
            if "PerMinute" in quota_id:
                return False
    lowered = str(exc).lower()
    return "resource_exhausted" in lowered or "exceeded your current quota" in lowered


def _retry_delay_hint(exc: BaseException) -> Optional[float]:
    """Seconds Gemini asked us to wait (google.rpc.RetryInfo ``retryDelay``), if any."""
    for d in _error_body(exc).get("details", []) or []:
        if isinstance(d, dict) and d.get("retryDelay"):
            m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)s?\s*$", str(d["retryDelay"]))
            if m:
                return float(m.group(1))
    return None


def classify_exception(exc: BaseException) -> tuple[str, Optional[int]]:
    """Map a provider exception to ``(failure code, HTTP status)``. Inspects
    the exception to choose the code and copies none of its text."""
    status = _http_status(exc)
    pstatus = _provider_status(exc)
    lowered = str(exc).lower()

    if status in (401, 403) or pstatus in ("UNAUTHENTICATED", "PERMISSION_DENIED") \
            or "api key not valid" in lowered or "api_key_invalid" in lowered:
        return "auth", status
    if status == 429 or pstatus == "RESOURCE_EXHAUSTED":
        return ("quota_daily" if _daily_quota(exc) else "rate_limited"), status
    if (status is not None and status >= 500) or pstatus in ("UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED"):
        return "unavailable", status
    if status in (400, 404, 413, 422) or pstatus in ("INVALID_ARGUMENT", "FAILED_PRECONDITION", "NOT_FOUND"):
        return "bad_request", status
    if any(c.__name__ in _TRANSPORT_NAMES for c in type(exc).__mro__):
        return "unavailable", status
    return "error", status


# --- the one entry point ----------------------------------------------------

def _request_config(flex: bool = False):
    """Per-request config carrying the timeout (``HttpOptions.timeout`` is in
    milliseconds in google-genai 3.2.0)."""
    from google.genai import types

    if flex:
        return types.GenerateContentConfig(http_options=types.HttpOptions(
            headers=dict(FLEX_HEADERS), timeout=int(flex_timeout_seconds() * 1000)))
    return types.GenerateContentConfig(
        http_options=types.HttpOptions(timeout=int(REQUEST_TIMEOUT_SECONDS * 1000)),
    )


def _log_failure(failure: LlmFailure) -> None:
    # Only fixed vocabulary here: no prompt, no response, no exception text.
    log.warning(
        "llm_failure purpose=%s code=%s http_status=%s attempts=%s model=%s",
        failure.purpose or "-", failure.code, failure.http_status if failure.http_status is not None else "-",
        failure.attempts, GEMINI_MODEL,
    )


def generate(
    prompt: str,
    *,
    purpose: Optional[str] = None,
    stage: Optional[str] = None,
    domain: Optional[str] = None,
    campaign_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> LlmResult:
    """Ask Gemini once (plus at most one retry of a transient failure).

    Never raises for a provider problem: the outcome is an ``LlmResult`` whose
    ``failure`` says what happened, and the same failure is available from
    ``last_failure()`` for the compatibility wrappers. ``BaseException``s that
    are not ``Exception``s (KeyboardInterrupt, a test guard's ``pytest.fail``)
    propagate untouched.

    AI usage monitoring: every physical attempt is recorded via usage_tracker
    (one row per attempt, sharing one ``request_id`` so retries group as
    overhead). ``stage``/``domain``/``campaign_id`` are context from the caller;
    they default to None and tracking never affects the call. The ``no_key``
    short-circuit makes no provider call, so it is not recorded as an attempt."""
    label = purpose or _purpose.get()
    _last_failure.set(None)

    key = api_key()
    if not key:
        failure = LlmFailure(code="no_key", purpose=label)
        _last_failure.set(failure)
        _log_failure(failure)
        return LlmResult(failure=failure)

    import uuid as _uuid
    from . import usage_tracker

    if not spend_limit.allows_request():
        failure = LlmFailure(code="budget_exhausted", purpose=label)
        _last_failure.set(failure)
        _log_failure(failure)
        return LlmResult(failure=failure)

    stage = stage or label
    # Fall back to the ambient usage context (set via `context()`) for attribution
    # the caller did not pass explicitly. Label only -- never affects the call.
    _ctx = _usage_context.get()
    if domain is None:
        domain = _ctx.get("domain")
    if campaign_id is None:
        campaign_id = _ctx.get("campaign_id")
    req_id = request_id or _uuid.uuid4().hex

    attempts = 0
    failure: Optional[LlmFailure] = None
    job = _flex_job(label)
    tries = MAX_RETRIES + 1 + (job is not None)     # a Flex attempt uses up neither of the standard ones
    while attempts < tries:
        attempts += 1
        on_flex = job is not None and attempts == 1
        started = time.monotonic()
        delay_hint: Optional[float] = None
        try:
            with usage_tracker.track(
                "gemini", label or "generate", domain=domain, run_id=_ctx.get("run_id") or _ctx.get("campaign_run_id"),
                model=GEMINI_MODEL, stage=stage, campaign_id=campaign_id,
                request_id=req_id, attempt_no=attempts, prompt=prompt,
            ) as _u:
                model_guard.enforce(GEMINI_MODEL, where="outreach.llm.generate")
                client = make_gemini_client(key)
                resp = client.models.generate_content(
                    model=GEMINI_MODEL, contents=prompt, config=_request_config(flex=True) if on_flex else _request_config())
                if on_flex and time.monotonic() - started > flex_timeout_seconds() / 2:
                    job.flex = False
                _u.record_response_meta(resp)
                spend_limit.add(resp, GEMINI_MODEL)
                text = getattr(resp, "text", None)
                if isinstance(text, str) and text.strip():
                    log.debug("llm_ok purpose=%s attempts=%s model=%s", label or "-", attempts, GEMINI_MODEL)
                    return LlmResult(text=text, attempts=attempts)
                # Empty/blocked answer is not an exception: mark the row so it is
                # not counted as a silent success, then stop retrying.
                _u.mark_failure(error_kind="empty_response")
            failure = LlmFailure(code="empty_response", attempts=attempts, purpose=label)
            break  # asking again for the same prompt rarely changes a blocked/empty answer
        except Exception as exc:  # noqa: BLE001 - classified, never re-raised
            code, status = classify_exception(exc)
            failure = LlmFailure(code=code, http_status=status, attempts=attempts, purpose=label)
            if code in _RETRYABLE:
                delay_hint = _retry_delay_hint(exc)
            if on_flex:
                job.flex = False
                if code != "auth":      # a busy Flex service also answers "resource exhausted"
                    continue
        if failure.code not in _RETRYABLE or attempts >= tries:
            break
        delay = delay_hint if delay_hint is not None else DEFAULT_RETRY_DELAY_SECONDS[failure.code]
        _sleep(max(0.0, min(delay, MAX_RETRY_DELAY_SECONDS)))

    assert failure is not None
    _last_failure.set(failure)
    _log_failure(failure)
    return LlmResult(failure=failure, attempts=attempts)
