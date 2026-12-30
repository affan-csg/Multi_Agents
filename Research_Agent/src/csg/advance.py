"""Continue a finished research run: choose who advances, then qualify them, find their contacts and hand them to
Outreach. For a run that stopped after scoring (Top N 0), or one that selected but did not finish.

Nothing is discovered, researched or scored again. The steps are the ones an automatic run takes
(``discover._auto_qualify_and_contact`` and ``discover._handoff_to_outreach``), so an already qualified company is not
qualified twice, a company already searched is not searched twice, and a company that already has a campaign card
gets no second one. A run records one selection, once: after that, continuing it works on exactly those companies.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from . import contacts as contacts_mod
from . import db, discover, handoff, jobs, recipients, refill, run_budget
from .config import load_config

ProgressFn = Callable[[str, int, int, str], None]


class AdvanceError(ValueError):
    """The run cannot be continued as asked; nothing was written or spent."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _request(tiers: Optional[str], limit: Optional[int]) -> tuple[int, Optional[str], Optional[int]]:
    """``(top_n, tiers, cap)`` for ``handoff.select_run``. "A/B with a limit" is an ordinary Top N count (so it can
    still be refilled); "A" or "A/B/C" with a limit is that tier mode capped."""
    if tiers == "AB" and limit is not None:
        return limit, None, None
    return 0, tiers, limit


def _candidates(conn: Any, run_id: str, rows: list[dict[str, Any]], chosen: Any = ()) -> dict[str, Any]:
    """The run's Tier A/B/C companies as a selection sees them: ``available`` counts the ones it can take, and
    ``outside_region`` names the ones it leaves out for where they are (``handoff.select_run``), in rank order."""
    found = [r for r in rows if handoff.advances(r, handoff.SELECTABLE_TIERS)]
    outside = db.outside_marks(conn, run_id, [r["domain"] for r in found if r["domain"] not in set(chosen)])
    return {
        "available": {t: sum(1 for r in found if r["tier"] == t and r["domain"] not in outside)
                      for t in handoff.SELECTABLE_TIERS},
        "outside_region": [{"domain": r["domain"], "tier": r["tier"], "reason": outside[r["domain"]]}
                           for r in found if r["domain"] in outside],
    }


def overview(conn: Any, run_id: str) -> dict[str, Any]:
    """What the Companies page needs to offer "Continue run": no company record is read."""
    rows = db.get_scores(conn, run_id)
    payload = (handoff.recorded_checkpoint(conn, run_id, strict=True) or {}).get("payload") or {}
    domains = payload.get("domains")
    return {"run_id": run_id, "original_tiers": handoff.run_tiers(conn, run_id),
            "recorded": isinstance(domains, list), "selected": len(domains) if isinstance(domains, list) else 0,
            **_candidates(conn, run_id, rows, domains if isinstance(domains, list) else ())}


def plan(conn: Any, run_id: str, tiers: Optional[str] = None, limit: Optional[int] = None) -> dict[str, Any]:
    """What continuing ``run_id`` would do. Read-only: nothing is written and no provider is called.

    ``tiers`` defaults to the run's own recorded choice; a run with no record needs one from the caller (never
    guessed). For a run that already recorded a selection, that selection is shown and ``tiers``/``limit`` are not
    accepted if they differ from it."""
    if tiers is not None and tiers not in handoff.TIER_MODES:
        raise AdvanceError(f"tiers must be one of {', '.join(handoff.TIER_MODES)}", 400)
    if limit is not None and limit < 1:
        raise AdvanceError("the limit must be at least 1", 400)
    if not conn.select("runs", run_id=f"eq.{run_id}", limit=1):
        raise AdvanceError(f"run {run_id!r} not found", 404)
    rows = db.get_scores(conn, run_id)
    if not rows:
        raise AdvanceError("this run has no scored companies")

    original = handoff.run_tiers(conn, run_id)
    checkpoint = handoff.recorded_checkpoint(conn, run_id, strict=True)
    kept = ((checkpoint or {}).get("payload") or {}).get("domains")
    recorded = isinstance(kept, list)
    out: dict[str, Any] = {
        "run_id": run_id, "original_tiers": original, "recorded": recorded,
        **_candidates(conn, run_id, rows, kept if recorded else ()),
        "tiers": original if recorded else (tiers or original), "limit": limit, "companies": [],
        "unresearched": len(db.stalled_companies(conn, run_id)),
    }
    if recorded:
        selection = handoff.select_run(conn, run_id, 0, recorded=checkpoint)
        if tiers is not None and tiers != original:
            raise AdvanceError(f"this run already selected its companies (tiers {original}); a selection is "
                               "recorded once. Continue it without choosing tiers or a limit.")
        if limit is not None and limit != len(selection.domains):
            raise AdvanceError(f"this run already selected {len(selection.domains)} companies; a selection is "
                               "recorded once. Continue it without choosing tiers or a limit.")
    elif out["tiers"] is None:
        return {**out, "needs_tiers": True, "max_hunter_searches": 0, "to_qualify": 0, "hunter": None}
    else:
        top_n, mode, cap = _request(out["tiers"], limit)
        selection = handoff.select_run(conn, run_id, top_n, rows=rows, tiers=mode, limit=cap)

    by_domain = {r["domain"]: r for r in rows}
    stored = db.contacts_by_domain(conn, selection.domains)
    done = set(db.get_qualifications(conn, run_id))
    searches = 0
    for domain in selection.domains:
        row = by_domain.get(domain) or {}
        usable = recipients.has_usable(stored.get(domain, []))
        searched = usable or bool(contacts_mod.completed_lookup(conn, domain))
        searches += 0 if searched else len(contacts_mod.SEARCH_STEPS)
        out["companies"].append({"domain": domain, "name": row.get("name"), "tier": row.get("tier"),
                                 "score": row.get("score"), "qualified": domain in done, "has_contact": usable})
    return {**out, "needs_tiers": False, "to_qualify": len(set(selection.domains) - done),
            "max_hunter_searches": searches, "hunter": refill.hunter_budget(conn)}


def check(conn: Any, run_id: str, tiers: Optional[str], limit: Optional[int]) -> dict[str, Any]:
    """``plan``, refused when there is nothing to start: an empty selection would be recorded for good."""
    current = plan(conn, run_id, tiers, limit)
    if current["needs_tiers"]:
        raise AdvanceError("this run records no tier choice; choose A, AB or ABC", 400)
    if not current["companies"]:
        raise AdvanceError(f"no company of tiers {current['tiers']} can be selected in this run; "
                           "nothing was recorded")
    return current


async def run(
    conn: Any, run_id: str, tiers: Optional[str] = None, limit: Optional[int] = None, *,
    on_progress: Optional[ProgressFn] = None,
    checkpoint_load: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict[str, Any]], bool]] = None,
    ensure_owned: Optional[Callable[[], None]] = None,
    attempt_id: Optional[str] = None,
) -> "discover.DiscoveryStats":
    """Do what ``plan`` shows. A selection already recorded is simply continued: the choice was checked when the
    work was asked for, and a restarted job must not be refused over the selection it recorded itself (a limit
    larger than the companies there were)."""
    recorded = (handoff.recorded_checkpoint(conn, run_id, strict=True) or {}).get("payload") or {}
    if isinstance(recorded.get("domains"), list):
        tiers = limit = None
    current = check(conn, run_id, tiers, limit)
    cfg = load_config()
    stats = discover.DiscoveryStats(run_id=run_id)
    discover.describe_run(conn, run_id, stats)
    top_n, mode, cap = _request(current["tiers"], limit)
    stats.auto_qualify_tiers = mode

    def save(key: str, status: str, payload: dict[str, Any]) -> bool:
        # The selection is a run-level record, where every later reader of the run looks for it.
        if key == handoff.ADVANCEMENT_KEY:
            jobs.record_run_checkpoint(conn, run_id, key, payload)
            return True
        return checkpoint_save(key, status, payload) if checkpoint_save else True

    with run_budget.scope(conn, run_id, len(current["companies"])):
        await discover._auto_qualify_and_contact(
            conn, run_id, top_n, stats, on_progress, ensure_owned=ensure_owned,
            checkpoint_load=checkpoint_load, checkpoint_save=save, tiers=mode, limit=cap)
        if stats.advancement_recorded:
            await discover._handoff_to_outreach(
                cfg, run_id, stats, on_progress, checkpoint_load=checkpoint_load, checkpoint_save=checkpoint_save,
                ensure_owned=ensure_owned, attempt_id=attempt_id)
    return stats
