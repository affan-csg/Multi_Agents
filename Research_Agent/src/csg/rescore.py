"""Phase 1: standalone rescoring after a safe re-research (see re_research.py).

A re-research call updates `companies`/`job_postings` with freshly verified
data but never touches `scores` -- the score row from the company's original
discovery run goes stale the moment re-research changes what's known about
it. This module closes that gap without overwriting history:

* every rescore writes a brand-new `scores` row under a fresh synthetic
  `run_id` (``rescore-<uuid4>``) -- the original run's score row is left
  exactly as it was, so historical reports and the per-run Companies view
  are unaffected;
* no row is ever written to `runs` for a rescore -- `GET /runs`, the CLI's
  `latest_run_id()` default, and the resume flow all only know about real
  discovery runs, so a rescore cannot be resumed or hijack another command's
  "most recent run" default;
* `latest_scores_per_domain()` (db.py) already collapses to the newest
  `scored_at` per domain with no join to `runs`, so the Dashboard's "All
  research" view and `company_detail()`'s "all" tab pick up a rescore
  automatically, no extra wiring needed;
* qualification is opt-in and separate (`qualify=True`) -- rescoring alone
  never qualifies a company for outreach hand-off;
* a domain that has never been scored is skipped, not treated as an error --
  rescoring presumes a baseline score already exists to refresh.

Scoring math (scoring.py) and qualification criteria (qualify.py) are not
touched here; this module only decides *when* and *under what run_id* they
run again.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from . import db, qualify as qualify_mod
from .config import Config
from .models import ScoreResult
from .scoring import rescore_company

RESCORE_PREFIX = "rescore-"


def new_rescore_run_id() -> str:
    """A collision-proof id for one rescore, distinct from every discovery
    run_id. Each call to `rescore_domain` mints one of these; a qualification
    retry against the same rescore reuses it instead of minting another."""
    return f"{RESCORE_PREFIX}{uuid.uuid4()}"


async def rescore_domain(
    conn: db.SupabaseConn,
    cfg: Config,
    domain: str,
    *,
    run_id: Optional[str] = None,
    qualify: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Rescore one already-researched company under a new run_id.

    Returns a dict with ``outcome`` one of:

    * ``"never_scored"`` -- the domain has no prior score row at all, so
      there is nothing to refresh; skipped rather than treated as a failure
      (a caller re-researching many domains should not have this abort the
      batch -- see re_research.py's per-company isolation).
    * ``"missing_company"`` -- the domain isn't in `companies`.
    * ``"scored"`` -- a new score row was written under ``run_id``
      (freshly minted if not supplied). ``qualification`` is included only
      when ``qualify=True`` was requested.
    * ``"score_failed"`` -- scoring raised; nothing was written. The research
      already saved by the caller (e.g. re_research.py) is untouched either
      way, since this function never writes to `companies`/`job_postings`.

    ``run_id``, when supplied, lets a qualification retry reuse the same
    rescore id instead of minting a new one and duplicating the score row.
    """
    now = now or datetime.now(timezone.utc)
    company = db.get_company(conn, domain)
    if company is None:
        return {"outcome": "missing_company", "domain": domain, "run_id": None}

    baseline = db.latest_score_for_domain(conn, domain)
    if baseline is None:
        return {"outcome": "never_scored", "domain": domain, "run_id": None}

    resolved_run_id = run_id or new_rescore_run_id()
    postings = db.get_validated_postings(conn, domain, run_id=None)

    try:
        result: ScoreResult = rescore_company(cfg, company, postings, now)
    except Exception as exc:
        return {
            "outcome": "score_failed",
            "domain": domain,
            "run_id": resolved_run_id,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }

    db.save_score(conn, resolved_run_id, result)
    conn.commit()

    report: dict[str, Any] = {
        "outcome": "scored",
        "domain": domain,
        "run_id": resolved_run_id,
        "score": result.score,
        "tier": result.tier,
        "disqualified": result.disqualified,
        "research_incomplete": bool(result.metrics.get("research_incomplete")),
    }

    if qualify:
        report["qualification"] = await _qualify_one(conn, resolved_run_id, domain, result)

    return report


async def _qualify_one(
    conn: db.SupabaseConn, run_id: str, domain: str, result: ScoreResult,
) -> dict[str, Any]:
    """Qualify exactly this one domain under its rescore run_id, reusing
    qualify.py's existing gating (tier A/B, not disqualified) rather than
    duplicating it. A failure here never rolls back the score row saved by
    the caller just above -- qualify_run's own per-domain commit handles
    that isolation already (see qualify.py)."""
    if result.disqualified:
        return {"outcome": "skipped", "reason": "disqualified"}
    if result.tier not in {"A", "B"}:
        return {"outcome": "skipped", "reason": f"tier_{result.tier}_not_qualifying"}
    if result.metrics.get("research_incomplete"):
        return {"outcome": "skipped", "reason": "research_incomplete"}

    stats = await qualify_mod.qualify_run(conn, run_id, domains=[domain])
    if stats["qualified"]:
        return {"outcome": "qualified"}
    if stats["errors"]:
        detail = stats["error_details"].get(domain, "qualification failed")
        return {"outcome": "failed", "reason": detail}
    return {"outcome": "skipped", "reason": "already_qualified"}
