"""Flex PayGo: the same Gemini model and request at half the token price, answered more slowly.

``RESEARCH_GEMINI_FLEX`` covers the research requests (``discovery.research``).
``RESEARCH_GEMINI_FLEX_STAGES`` (empty by default) adds other stages by name:
``discovery`` (the company search and the Google headquarters question) and ``qualify``.
It has no effect unless ``RESEARCH_GEMINI_FLEX`` is on, so one switch still turns all of it off.

For those stages only the FIRST attempt of a request is Flex. Whatever ends it (busy, too slow,
a dropped connection), the next attempt is a standard request, so nothing is lost for having
been asked the cheap way first. Searches are billed as before.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Optional

FLEX_SWITCH = "RESEARCH_GEMINI_FLEX"
FLEX_TIMEOUT = "RESEARCH_GEMINI_FLEX_TIMEOUT_SECONDS"
FLEX_STAGES = "RESEARCH_GEMINI_FLEX_STAGES"
FLEX_TIMEOUT_DEFAULT = 900.0
FLEX_TIMEOUT_MAX = 1800.0       # the longest request Flex PayGo serves
HEADERS = {"X-Vertex-AI-LLM-Request-Type": "shared", "X-Vertex-AI-LLM-Shared-Request-Type": "flex"}
STAGES = frozenset({"discovery", "qualify"})


def flex_enabled() -> bool:
    return os.environ.get(FLEX_SWITCH, "").strip().lower() in {"1", "true", "yes"}


def flex_timeout_seconds() -> float:
    """How long a Flex request is waited for. Flex answers can take many minutes; giving up
    early would pay for the request, then pay again for the retry."""
    try:
        value = float(os.environ.get(FLEX_TIMEOUT, "") or FLEX_TIMEOUT_DEFAULT)
    except ValueError:
        return FLEX_TIMEOUT_DEFAULT
    return min(value, FLEX_TIMEOUT_MAX) if value > 0 else FLEX_TIMEOUT_DEFAULT


def flex_deadline(seconds: float) -> float:
    """The queue's deadline for a request: under Flex, never less than the Flex wait."""
    return max(seconds, flex_timeout_seconds()) if flex_enabled() else seconds


def http_options(seconds: float = 0.0) -> dict[str, Any]:
    """Header and client limit of one Flex request. The limit is past the wait itself, so Google
    or the queue ends a request, not the connection."""
    from .gemini_queue import LATE_RESPONSE_GRACE_SECONDS

    return {"headers": dict(HEADERS), "timeout": int((flex_deadline(seconds) + LATE_RESPONSE_GRACE_SECONDS) * 1000)}


# --- stages outside research -------------------------------------------------------------

def covers(stage: str) -> bool:
    """Whether a stage's requests are tried as Flex first."""
    asked = {s.strip().lower() for s in os.environ.get(FLEX_STAGES, "").split(",")}
    return flex_enabled() and stage in STAGES and stage in asked


_tries: "ContextVar[Optional[list[bool]]]" = ContextVar("flex_tries", default=None)


@contextmanager
def request() -> Iterator[None]:
    """One request and all its attempts; ``next_attempt`` counts inside it."""
    token = _tries.set([])
    try:
        yield
    finally:
        _tries.reset(token)


def next_attempt(stage: str) -> Optional[dict[str, Any]]:
    """The ``http_options`` of the attempt about to be sent, or None for a standard one. Called
    as each attempt is sent, so a repeat made by the queue itself is a standard request too."""
    tries = _tries.get()
    if tries is None:
        return None
    first = not tries
    tries.append(first and covers(stage))
    return http_options() if tries[-1] else None


def failed_attempt() -> bool:
    """Whether the attempt that just ended was the Flex one."""
    tries = _tries.get()
    return bool(tries) and tries[-1]
