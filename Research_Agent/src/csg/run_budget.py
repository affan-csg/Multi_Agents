"""One spending limit for a whole run: discovery, research, job search and qualification.

Every Research Gemini request passes ``gemini_queue``, which asks ``reserve`` before it is
sent. A request is refused (``BudgetExceeded``, nothing sent) when what the run has spent,
plus what requests still in flight are expected to cost, plus this request's expected cost,
would pass the limit. A reply larger than expected can still pass it by the difference.

The limit is ``RESEARCH_RUN_MAX_USD``. Unset, the V2 pipeline allows its per-company limit
for each requested company plus one dollar for discovery, and the original pipeline has
none. Spend is the estimate at list price (tokens and every search query), seeded from what
the run already recorded so a restart does not start again from zero.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from . import cost as _cost
from .diagnostics import log_event

ENV_LIMIT = "RESEARCH_RUN_MAX_USD"
# What one request of each kind is expected to cost, from measured runs.
EXPECTED_USD = {"discovery_search": 0.50, "enrich_firmographics": 0.30, "qualify": 0.03}
DEFAULT_EXPECTED_USD = 0.30
# Held back from research for each company, so qualification is not starved by it.
QUALIFY_HEADROOM_USD = 0.02


class BudgetExceeded(RuntimeError):
    """The run's spending limit would be passed. No request was sent."""


@dataclass
class Budget:
    run_id: str
    limit: float
    companies: int = 0
    spent: float = 0.0
    held: float = 0.0
    refused: int = 0
    lock: Any = field(default_factory=threading.Lock)


_ACTIVE: "ContextVar[Optional[Budget]]" = ContextVar("run_budget", default=None)


def limit_for(companies: int) -> Optional[float]:
    raw = os.environ.get(ENV_LIMIT, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    from .discovery import pipeline_v2

    if not pipeline_v2.enabled():
        return None
    return max(1, companies) * pipeline_v2.limits()["usd"] + 1.0


def recorded_spend(conn: Any, run_id: str) -> float:
    """What this run's saved usage rows add up to; 0.0 when they cannot be read."""
    per_query = (_cost.grounding_rates() or {}).get("per_thousand_after", 14.0) / 1000.0
    total, offset = 0.0, 0
    try:
        while True:
            rows = conn.select("api_usage", run_id=f"eq.{run_id}", provider="eq.gemini",
                               select="est_cost_usd,grounding_requests", order="id", limit=1000,
                               offset=offset)
            if not rows:
                return total
            for row in rows:
                total += float(row.get("est_cost_usd") or 0.0) + (row.get("grounding_requests") or 0) * per_query
            if len(rows) < 1000:
                return total
            offset += len(rows)
    except Exception:
        return 0.0


@contextmanager
def scope(conn: Any, run_id: str, companies: int, *, resumes: bool = True) -> Iterator[Optional[Budget]]:
    """Apply one limit to every request made inside the block. An outer block wins.
    ``resumes`` counts what the run already recorded (a discovery run restarting)."""
    active = _ACTIVE.get()
    limit = limit_for(companies)
    if active is not None or limit is None:
        yield active
        return
    budget = Budget(run_id=run_id, limit=limit, companies=max(0, companies),
                    spent=recorded_spend(conn, run_id) if resumes else 0.0)
    token = _ACTIVE.set(budget)
    try:
        yield budget
    finally:
        _ACTIVE.reset(token)
        log_event("run_budget", run_id=run_id, limit_usd=round(limit, 2),
                  spent_usd=round(budget.spent, 4), refused=budget.refused)


@contextmanager
def reserve(call_kind: str) -> Iterator[None]:
    budget = _ACTIVE.get()
    if budget is None:
        yield
        return
    expected = EXPECTED_USD.get(call_kind, DEFAULT_EXPECTED_USD)
    headroom = 0.0 if call_kind == "qualify" else min(budget.companies * QUALIFY_HEADROOM_USD, budget.limit / 10)
    with budget.lock:
        if budget.spent + budget.held + expected > budget.limit - headroom:
            budget.refused += 1
            log_event("run_budget_refused", run_id=budget.run_id, call_kind=call_kind,
                      spent_usd=round(budget.spent, 4), limit_usd=round(budget.limit, 2))
            raise BudgetExceeded(
                f"run spending limit ${budget.limit:.2f} reached (spent ${budget.spent:.2f}); "
                f"no {call_kind} request was sent. Raise {ENV_LIMIT} to continue.")
        budget.held += expected
    try:
        yield
    finally:
        with budget.lock:
            budget.held -= expected


def add(usd: float) -> None:
    budget = _ACTIVE.get()
    if budget is not None:
        with budget.lock:
            budget.spent += usd
