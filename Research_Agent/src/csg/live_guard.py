"""No test reaches a live database.

Every database request passes ``refuse_in_tests`` (an httpx request hook on ``db.SupabaseConn``). While pytest is loaded
in the process, or started it, only a database on this computer is allowed. The rule sits on the connection and not in a
test fixture, because rows got past the fixtures twice: a background writer that outlived its test, and a test file kept
outside ``tests/``, where no conftest applies. The services never load pytest, so for them nothing changes.

The same file in both agents (``Server/tests/test_cost_parity.py``).
"""

from __future__ import annotations

import os
import sys

import httpx

_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})


class LiveDatabaseBlocked(RuntimeError):
    """A test tried to read or write a database that is not on this computer."""


def in_tests() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def refuse_in_tests(request: httpx.Request) -> None:
    if request.url.host not in _LOCAL and in_tests():
        raise LiveDatabaseBlocked(
            f"a test tried to send {request.method} {request.url.path} to a live database; use a fake connection or a "
            "database on this computer")
