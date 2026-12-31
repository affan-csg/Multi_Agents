"""Jobs first, monitoring only: what would happen if openings decided who is searched?

Optional (``RESEARCH_JOBS_FIRST_MONITOR=true``, V2 research only, off by default). After the
company's own pages are read and before any search is bought, the ordinary job discovery runs
on a copy of the company. What it finds, and which companies two rules would have held, is
written down; then every company is researched in full exactly as without this switch:

* ``readable_sites``: no opening was confirmed, the company's own site could be read, and even
  the best possible search results could not bring it to Tier C;
* ``all_unconfirmed``: no opening was confirmed, whatever the reason.

Held means "openings not confirmed", never "no openings". Nothing here can skip a company: while
the switch is on, ``RESEARCH_JOBS_FIRST`` does not skip either. The check makes no model call (job
discovery is given no searcher), stores nothing, and keeps what it downloads in a cache of its
own, so the job discovery that follows research reads the web as it would have.

``report`` then compares what the rules would have done with the tiers the run really gave. It
reads saved rows, so a restarted run reports the same. See docs/jobs_first_monitoring.md.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from . import geo_scope, research_gate, scoring
from .config import Config, load_config
from .diagnostics import log_event
from .models import Company

SWITCH = "RESEARCH_JOBS_FIRST_MONITOR"
KEY = "_jobs_first_monitor"
VERSION = 1
RULES = ("readable_sites", "all_unconfirmed")
QUALIFIED = ("A", "B", "C")
CHECK_TIMEOUT_SECONDS = research_gate.CHECK_TIMEOUT_SECONDS

# The job sources were read, but what they showed could not be tied to the company.
_READ_BUT_UNCONFIRMED = frozenset({"roles_unconfirmed", "board_unproven"})
_TECHNICAL = "technical_error"


def enabled() -> bool:
    return os.environ.get(SWITCH, "").strip().lower() in ("1", "true", "yes", "on")


# --- one company, during research -----------------------------------------------------------

def with_page_answers(company: Company, pending: Iterable[dict[str, Any]]) -> Company:
    """A copy holding what its own pages said, as it would stand if research stopped here.

    Values no page check has confirmed yet are kept back until research ends
    (``recovery.hold_model_reported``). They are accepted on the copy by the ordinary rules, in a
    context of its own, so what research is keeping back stays exactly as it was."""
    from . import recovery
    from .discovery import pipeline_v2

    copied = company.model_copy(deep=True)
    answers = list(pending)

    def accept() -> None:
        recovery.hold_model_reported(False)
        for answer in answers:
            pipeline_v2.accept_answer(copied, answer)

    contextvars.copy_context().run(accept)
    return copied


def decide(cfg: Config, checked: Company, result: Any, *, site_readable: bool, settled, now) -> dict[str, Any]:
    """What the job check found, and which rules would have held this company."""
    from . import db

    current = [p for p in result.postings if db.is_validated_current_posting(p)]
    checked.hiring_signal = result.hiring_signal
    before = scoring.evaluate(cfg, checked, current, now)
    best = research_gate.ceiling(cfg, checked, current, settled, now)
    problem = research_gate.unread(result, checked)
    if current:
        why = None
    elif problem == _TECHNICAL:
        why = _TECHNICAL                  # our failure says nothing about the company: never held
    else:
        why = "site_unreadable" if not site_readable else problem or "no_openings_found"
    held = why is not None and why != _TECHNICAL
    return {
        "checked": True, "signal": result.hiring_signal, "outcome": result.outcome,
        "openings": len(current), "site_readable": site_readable, "source_problem": problem,
        "unreadable": not site_readable or (problem is not None and problem not in _READ_BUT_UNCONFIRMED
                                            and problem != _TECHNICAL),
        "why": why, "tier_before_search": before.tier, "score_before_search": before.score,
        "best_possible_tier": best,
        "would_hold": {"readable_sites": held and site_readable and best == "D", "all_unconfirmed": held},
    }


def _not_checked(why: str) -> dict[str, Any]:
    return {"checked": False, "why": why, "would_hold": dict.fromkeys(RULES, False)}


async def observe(company: Company, *, run_id: Optional[str], site_readable: bool, pending: Iterable[dict[str, Any]],
                  settled, state: dict[str, Any], searched: bool, refreshing: bool, spend: Any = None) -> None:
    """Check the openings and note the result on the company. Decides nothing, and never raises
    except on cancellation: research goes on in full whatever happens here."""
    earlier = company.research_outcomes.get(KEY)
    if isinstance(earlier, dict) and earlier.get("run_id") == run_id and earlier.get("version") == VERSION:
        return                                                  # a restarted run already has it
    started, asked = time.monotonic(), getattr(spend, "requests", 0)
    if refreshing:
        record = _not_checked("stored_research_reused")
    elif searched:
        record = _not_checked("searched_before_the_check")
    elif research_gate.full_requested(company):
        record = _not_checked("full_research_requested")
    else:
        try:
            record = await asyncio.wait_for(_check(company, site_readable, pending, settled), CHECK_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"  [WARN] job check (monitoring) for {company.domain} stopped: {type(exc).__name__}: {exc}")
            record = {**_not_checked("check_failed"), "error": type(exc).__name__}
    company.research_outcomes[KEY] = {
        "version": VERSION, "run_id": run_id, "at": datetime.now(timezone.utc).isoformat(), **record,
        "seconds": round(time.monotonic() - started, 1),
        "model_requests": getattr(spend, "requests", 0) - asked,        # always 0: the check is free
        "spent_at_check": _spent(state),
    }
    note_paid(company, state)
    log_event("jobs_first_monitor", domain=company.domain, run_id=run_id, checked=record["checked"],
              why=record["why"], would_hold=[r for r in RULES if record["would_hold"][r]])


async def _check(company: Company, site_readable: bool, pending: Iterable[dict[str, Any]], settled) -> dict[str, Any]:
    from . import db
    from .http import scratch_cache

    with scratch_cache():
        cfg, checked, result = await research_gate.look(with_page_answers(company, pending))
    return decide(cfg, checked, result, site_readable=site_readable, settled=settled, now=db.utcnow())


def _spent(state: dict[str, Any]) -> dict[str, Any]:
    return {"usd": float(state.get("spent_usd") or 0.0), "queries": int(state.get("search_queries") or 0),
            "requests": int(state.get("requests") or 0), "unpriced": int(state.get("unpriced_requests") or 0)}


def note_paid(company: Company, state: dict[str, Any]) -> None:
    """What the company's research cost after the check: what holding it would have saved."""
    record = company.research_outcomes.get(KEY)
    if not isinstance(record, dict) or not isinstance(record.get("spent_at_check"), dict):
        return
    now, then = _spent(state), record["spent_at_check"]
    company.research_outcomes[KEY] = {
        **record, "paid_after_check": {k: round(max(now[k] - then.get(k, 0), 0), 6) for k in now}}


# --- the run, afterwards --------------------------------------------------------------------

_COLUMNS = (f"domain,status,hiring_signal,monitor:research_outcomes->{KEY},"
            f"outside:research_outcomes->{geo_scope.OUTSIDE_KEY}")


def _rows(conn: Any, run_id: str) -> list[dict[str, Any]]:
    """One row per company this run scored: its real result beside what the check noted."""
    from . import db
    from .run_report import _read, _stored

    scores = {r["domain"]: r for r in conn.select("scores", run_id=f"eq.{run_id}", select="domain,score,tier")}
    try:
        companies = _read(conn, "companies", list(scores), _COLUMNS)
    except db.SupabaseError:        # a database that cannot project inside the record
        companies = _read(conn, "companies", list(scores), "domain,status,hiring_signal,research_outcomes")
    rows = []
    for domain, score in scores.items():
        company = companies.get(domain) or {}
        record = _stored(company, "monitor", KEY)
        rows.append({
            "run_id": run_id, "domain": domain, "tier": score.get("tier") or "D", "score": score.get("score"),
            "qualified": score.get("tier") in QUALIFIED and company.get("status") != "disqualified",
            "outside_run": bool(_stored(company, "outside", geo_scope.OUTSIDE_KEY).get(run_id)),
            "openings_confirmed": company.get("hiring_signal") == "confirmed",
            # A record another run left says nothing about this one.
            "check": record if record.get("run_id") == run_id else {},
        })
    return rows


def _paid(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    total: Counter = Counter()
    for row in rows:
        total.update(row["check"].get("paid_after_check") or {})
    return {"usd": round(total["usd"], 4), "queries": int(total["queries"]), "requests": int(total["requests"]),
            "unpriced": int(total["unpriced"])}


def _brief(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("domain", "run_id", "tier", "score")} | {"why": row["check"].get("why")}


def _rule(rule: str, rows: list[dict[str, Any]], paid: dict[str, Any]) -> dict[str, Any]:
    held = [r for r in rows if r["check"]["would_hold"].get(rule)]
    after = {id(r): r["check"]["tier_before_search"] if r["check"]["would_hold"].get(rule) else r["tier"] for r in rows}
    # A company outside the run's states is never selected from it, so holding it loses no prospect.
    missed = [r for r in held if r["qualified"] and not r["outside_run"]]
    saving = _paid(held)
    by_tier = Counter(r["tier"] for r in missed)
    return {
        "would_hold": len(held), "would_research": len(rows) - len(held), "saving": saving,
        "saving_percent": round(100 * saving["usd"] / paid["usd"], 1) if paid["usd"] else None,
        "qualified_kept": sum(r["qualified"] and not r["outside_run"] for r in rows) - len(missed),
        "missed_qualified": [_brief(r) for r in missed],
        "missed_by_tier": {t: by_tier[t] for t in QUALIFIED if by_tier[t]},
        "tiers": _tiers(after.values()),
        "tier_changes": dict(sorted(Counter(
            f"{r['tier']}->{after[id(r)]}" for r in rows if r["tier"] != after[id(r)]).items())),
        # The bar agreed for turning a rule on: no Tier A or B company lost, at most one Tier C.
        "within_pass_mark": not by_tier["A"] and not by_tier["B"] and by_tier["C"] <= 1,
    }


def _tiers(tiers: Iterable[str]) -> dict[str, int]:
    counted = Counter(tiers)
    return {t: counted[t] for t in ("A", "B", "C", "D")}


def report(conn: Any, run_ids: Iterable[str], *, companies: bool = False) -> dict[str, Any]:
    """Compare both rules with what these runs really produced. Reads only.

    Costs are the recorded estimates at list price, free monthly searches not deducted."""
    ids = list(dict.fromkeys(run_ids))
    rows = [row for run_id in ids for row in _rows(conn, run_id)]
    checked = [r for r in rows if r["check"].get("checked")]
    paid = _paid(checked)
    unreadable = [r for r in checked if r["check"].get("unreadable")]
    seconds = [float(r["check"].get("seconds") or 0) for r in checked]
    summary: dict[str, Any] = {
        "runs": ids, "scored": len(rows), "checked": len(checked),
        "not_checked": dict(Counter(r["check"].get("why") or "not_monitored" for r in rows if r not in checked)),
        "qualified": sum(r["qualified"] and not r["outside_run"] for r in checked),
        "qualified_not_checked": sum(r["qualified"] and not r["outside_run"] for r in rows if r not in checked),
        "tiers": _tiers(r["tier"] for r in checked),
        "paid_after_check": paid,
        "check": {"model_requests": sum(int(r["check"].get("model_requests") or 0) for r in rows),
                  "seconds_total": round(sum(seconds), 1), "seconds_longest": max(seconds, default=0.0)},
        "rules": {rule: _rule(rule, checked, paid) for rule in RULES},
        "unreadable": {"count": len(unreadable),
                       "by_reason": dict(Counter("site_unreadable" if not r["check"].get("site_readable")
                                                 else r["check"].get("source_problem") for r in unreadable)),
                       "companies": [_brief(r) for r in unreadable]},
        # The check's blind spot: openings only the ordinary workflow, after its searches, confirmed.
        "openings_found_only_later": [_brief(r) for r in checked
                                      if not r["check"].get("openings") and r["openings_confirmed"]],
    }
    if companies:
        summary["companies"] = rows
    return summary


def run_summary(conn: Any, run_id: str) -> Optional[dict[str, Any]]:
    """The report for a run that just finished, or None when the switch is off. Never stops the run."""
    if not enabled():
        return None
    try:
        return report(conn, [run_id])
    except Exception as exc:
        print(f"  [WARN] jobs-first monitoring report for {run_id} failed: {type(exc).__name__}: {exc}")
        return {"runs": [run_id], "error": type(exc).__name__}
