"""Single Gemini API key management.

All AI operations use one GEMINI_API_KEY. When the key hits its daily quota,
the shared Gemini queue pauses affected jobs until quota resets. Callers
create their own client per call via `make_gemini_client`, which pins the
connection to IPv4 to route around networks where IPv6 routes to Google but
the TLS handshake silently fails. `is_connection_error` lets callers
distinguish transport failures from application-layer errors.

Usage:

    from .gemini_keys import GeminiKeyPool, make_gemini_client

    pool = GeminiKeyPool.from_env()
    for attempt in pool.attempts():
        client = make_gemini_client(attempt.key)
        ... make the call ...
        break
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Iterator, Optional

_KEY_VAR = "GEMINI_API_KEY"

# Fail fast on a dead connect path instead of hanging on the default (much
# longer) httpx timeout -- a broken IPv6 route to Google can otherwise stall
# each key attempt for tens of seconds before the caller's fallback kicks in.
_CONNECT_TIMEOUT_S = 10.0


def make_ipv4_httpx_clients() -> tuple:
    """Build a sync+async httpx.Client pair pinned to IPv4.

    Some networks have a broken/blackholed IPv6 path to a given host that
    still passes ICMP (ping) but fails the TLS handshake for real HTTPS
    traffic -- httpx (via the stdlib resolver) prefers the AAAA record when
    both are present, so every call times out or drops mid-handshake on
    those networks even though the key/quota/target are all fine. Pinning
    the outbound connection to IPv4 sidesteps that broken route entirely.
    Shared by Gemini-backed discovery and enrichment calls to avoid broken
    IPv6 routes without introducing another AI provider.
    """
    import httpx

    timeout = httpx.Timeout(30.0, connect=_CONNECT_TIMEOUT_S)
    transport = httpx.HTTPTransport(local_address="0.0.0.0")
    return (
        httpx.Client(transport=transport, timeout=timeout),
        make_ipv4_async_httpx_client(),
    )


def make_ipv4_async_httpx_client():
    """Build an async IPv4-pinned client for cancellable provider requests."""
    import httpx

    timeout = httpx.Timeout(30.0, connect=_CONNECT_TIMEOUT_S)
    transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
    return httpx.AsyncClient(transport=transport, timeout=timeout)


def make_gemini_client(api_key: str):
    """Build an Express Mode Agent Platform client over IPv4.

    See make_ipv4_httpx_clients for why. Pinning the outbound connection to
    IPv4 sidesteps a broken/blackholed IPv6 route entirely.
    """
    from google import genai
    from google.genai import types

    sync_client, async_client = make_ipv4_httpx_clients()
    http_options = types.HttpOptions(
        httpx_client=sync_client,
        httpx_async_client=async_client,
    )
    return genai.Client(
        enterprise=True,
        api_key=api_key,
        http_options=http_options,
    )


def gemini_client_profile() -> dict:
    """Non-sensitive fingerprint of the client shape used for grounded calls.

    Grounding behaviour depends on the SDK build, the API surface
    (``enterprise=True`` selects Agent Platform Express Mode rather than the
    public Gemini API) and the transport override. Logging this beside each
    response's grounding shape is what lets a deployed zero-grounding run be
    compared with a local run without touching credentials or deployment.
    Never includes the key or any request body.
    """
    try:
        from importlib.metadata import version

        sdk_version = version("google-genai")
    except Exception:  # metadata can be absent in frozen/zip imports
        sdk_version = "unknown"
    return {
        "gemini_sdk": "google-genai",
        "gemini_sdk_version": sdk_version,
        "gemini_api_mode": "enterprise",
        "gemini_user_project_header": False,
        "gemini_ipv4_pinned": True,
    }


def is_connection_error(exc: Exception) -> bool:
    """True for a transport-layer failure (DNS, TCP connect, TLS handshake,
    connect/read timeout) as opposed to an application-layer error (bad
    request, quota 429, safety block, malformed response). Distinguishing
    the two matters for logging/diagnosis: a connection error means the
    network path to the API is broken (e.g. the IPv6/TLS issue
    make_gemini_client works around) and is worth flagging distinctly from
    "Gemini rejected this call", since the former points at the local
    network/runtime rather than at the request itself.
    """
    import httpx

    if isinstance(exc, httpx.TransportError):
        # Covers ConnectError, ConnectTimeout, ReadTimeout, PoolTimeout, etc.
        return True
    # The google-genai SDK can wrap the underlying httpx exception rather
    # than let it propagate directly -- check the cause chain too.
    cause = exc.__cause__
    if isinstance(cause, httpx.TransportError):
        return True
    message = str(exc)
    return "SSL" in message and ("EOF" in message or "handshake" in message.lower())


def _discover_keys() -> list[str]:
    """Read the single GEMINI_API_KEY from the environment."""
    value = os.environ.get(_KEY_VAR, "").strip()
    return [value] if value else []


@dataclass
class KeyAttempt:
    key: str
    index: int          # 1-based position in the pool, for logging
    total: int


@dataclass
class GeminiKeyPool:
    keys: list[str] = field(default_factory=list)
    _exhausted: set[str] = field(default_factory=set)

    @classmethod
    def from_env(cls) -> "GeminiKeyPool":
        return cls(keys=_discover_keys())

    def __bool__(self) -> bool:
        return bool(self.keys)

    def __len__(self) -> int:
        return len(self.keys)

    def attempts(self) -> Iterator[KeyAttempt]:
        """Yield each not-yet-exhausted key in order. A caller that breaks out
        of this loop on success simply stops iterating; a caller that
        exhausts every key falls through to the `else` clause of its `for`
        loop (see module docstring)."""
        total = len(self.keys)
        for i, key in enumerate(self.keys, start=1):
            if key in self._exhausted:
                continue
            yield KeyAttempt(key=key, index=i, total=total)

    def mark_exhausted(self, key: str) -> None:
        self._exhausted.add(key)

    def should_advance(self, exc: Exception) -> bool:
        """Always False — single-key architecture has no second key to try.
        Daily quota exhaustion is handled by the shared Gemini queue which
        pauses affected jobs until quota resets."""
        return False

    def exhausted_message(self) -> str:
        if not self.keys:
            return ("GEMINI_API_KEY is not set -- autonomous discovery cannot run. "
                    "Set it in .env (see .env.example).")
        return ("GEMINI_API_KEY has exhausted its daily quota. "
                "Jobs are queued and will resume when quota resets.")


def is_daily_quota_exhausted(exc: Exception) -> bool:
    """True for a 429 whose violation is specifically a per-day quota (as
    opposed to a per-minute rate limit, which is worth retrying instead of
    burning a key). Handles both the google-genai SDK's APIError shape and
    the raw httpx/ClientError shape web_search.py currently sees.
    """
    return classify_gemini_error(exc) == "daily_quota"


def _error_details(exc: Exception) -> dict:
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        return details
    text = str(exc)
    start = text.find("{")
    if start < 0:
        return {}
    try:
        parsed, _ = json.JSONDecoder().raw_decode(text[start:])
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def classify_gemini_error(exc: Exception) -> str:
    """Classify Gemini quota and overload errors for queue control.

    Structured quota IDs take precedence over message heuristics because
    Gemini can return a generic RESOURCE_EXHAUSTED message for several
    distinct limits. Unknown 429s are treated as temporary capacity, not as
    a reason to rotate keys or switch providers.
    """
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    status = status or getattr(response, "status_code", None)
    body = _error_details(exc)
    error_body = body.get("error", body)
    quota_ids: list[str] = []
    for detail in error_body.get("details", []) or []:
        if not isinstance(detail, dict):
            continue
        for violation in detail.get("violations", []) or []:
            if isinstance(violation, dict):
                quota_id = violation.get("quotaId") or violation.get("quota_id")
                if quota_id:
                    quota_ids.append(str(quota_id).lower())
    quota_text = " ".join(quota_ids)
    message = f"{exc} {error_body.get('message', '')}".lower()

    if "month" in quota_text or "monthly" in message or "per month" in message:
        return "monthly_quota"
    if "day" in quota_text or "daily" in message or "per day" in message:
        return "daily_quota"
    if ("token" in quota_text or "token" in message) and (
        "minute" in quota_text or "minute" in message
    ):
        return "tpm"
    if "minute" in quota_text or "requests per minute" in message or "rpm" in message:
        return "rpm"
    if "exceeded your current quota" in message or "quota exceeded" in message:
        return "daily_quota"
    if status in (429, 503) or "resource_exhausted" in message:
        return "temporary_capacity"
    return "other"
