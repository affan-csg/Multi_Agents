"""Nothing is bought for a job that may no longer be this worker's.

A worker that was paused (or cut off from the database) for longer than its lease goes on exactly where it stood, and
by then another worker may have taken the job: on 2027-01-02 one bought a search in its first second awake. So every
paid request asks here first (``usage_tracker.track``, which wraps each attempt of every provider, and
``gemini_queue``, once a request's wait is over). The answer needs no database: a lease not renewed for its whole
length is over. Outside a job (the command line, tests) there is nothing to ask and nothing is ever refused.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import Callable, Optional

_OVER: "ContextVar[Optional[Callable[[], bool]]]" = ContextVar("job_lease_over", default=None)


def watch(over: Optional[Callable[[], bool]]) -> None:
    """The job worked on from here, by a function that says whether its lease is over; None when it has ended."""
    _OVER.set(over)


def check() -> None:
    """Stop, as every other loss of the job does, when the lease is over."""
    over = _OVER.get()
    if over is not None and over():
        raise asyncio.CancelledError("Research job ownership was lost; nothing more is bought for it")
