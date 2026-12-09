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

* a rescore is tied to one research run (the newest, or the one named) and
  scores only the postings that run saw and that still verify as open; the run
  and the exact posting set are recorded with the score. Where those postings
  have not been read recently enough the rescore stops and asks for a rescan
  rather than writing a score that reads their age as a lack of hiring;
* an existing score is never rewritten: only a rescore id can be reused, and
  reusing one qualifies the score already stored.

Scoring math (scoring.py) and qualification criteria (qualify.py) are not
touched here; this module only decides *when* and *under what run_id* they
run again.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from . import db, qualify as qualify_mod, snapshots
from .config import Config
from .models import JobPosting, ScoreResult
from .posting_validation import activity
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
    research_run_id: Optional[str] = None,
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
    * ``"lineage_unavailable"`` -- the snapshot or score record could not be
      established; nothing was written and nothing is qualified.
    * ``"invalid_run_id"`` -- ``run_id`` is not a rescore id; writing under it
      would replace that run's score.
    * ``"unknown_research_run"`` -- no research run to score from, or the one
      named never scored this company.
    * ``"postings_need_rescan"`` / ``"postings_unassociated"`` -- the research
      run's postings cannot be verified now, or stored postings cannot be tied
      to any run; nothing was written.

    ``run_id``, when supplied, names an earlier rescore. If its score exists it
    is kept as it is (a qualification retry), never recalculated over.
    """
    # Scoring subtracts naive UTC datetimes (see db.utcnow); an aware `now`
    # made every rescore of a company with a dated posting fail.
    now = now or db.utcnow()
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    company = db.get_company(conn, domain)
    if company is None:
        return {"outcome": "missing_company", "domain": domain, "run_id": None}

    baseline = db.latest_score_for_domain(conn, domain)
    if baseline is None:
        return {"outcome": "never_scored", "domain": domain, "run_id": None}

    if run_id is not None:
        if not run_id.startswith(RESCORE_PREFIX):
            return {"outcome": "invalid_run_id", "domain": domain, "run_id": run_id,
                    "error": "only a rescore id can be reused; a research run's score is never replaced"}
        stored = db.score_row(conn, domain, run_id)
        if stored is not None:
            return await _reuse(conn, domain, run_id, stored, qualify)

    resolved_run_id = run_id or new_rescore_run_id()
    source_run = research_run_id or db.latest_research_run(conn, domain, RESCORE_PREFIX)
    if source_run is None or (research_run_id and (
            research_run_id.startswith(RESCORE_PREFIX)
            or db.score_row(conn, domain, research_run_id) is None)):
        return {"outcome": "unknown_research_run", "domain": domain, "run_id": None,
                "research_run_id": research_run_id,
                "error": "no research run of this company to take postings from"}
    postings = db.get_validated_postings(conn, domain, run_id=source_run)
    if not postings:
        problem = _unusable(conn, domain, source_run, now)
        if problem:
            return {"domain": domain, "run_id": None, "research_run_id": source_run, **problem}

    def unavailable(exc: snapshots.LineageError) -> dict[str, Any]:
        return {
            "outcome": "lineage_unavailable",
            "domain": domain,
            "run_id": resolved_run_id,
            "error": str(exc)[:300],
        }

    try:
        snapshot = snapshots.capture_stored(
            conn, company, reason="rescore", run_id=resolved_run_id, as_of=now,
        )
    except snapshots.LineageError as exc:
        return unavailable(exc)

    try:
        result: ScoreResult = rescore_company(cfg, company, postings, now)
        result.metrics["inputs"] = _inputs(source_run, postings)
    except Exception as exc:
        return {
            "outcome": "score_failed",
            "domain": domain,
            "run_id": resolved_run_id,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }

    try:
        snapshots.record_score(
            conn, resolved_run_id, result, snapshot, postings, cfg, as_of=now,
            kind="rescore", baseline_run_id=baseline.get("run_id"),
        )
    except snapshots.LineageError as exc:
        return unavailable(exc)
    conn.commit()

    report: dict[str, Any] = {
        "outcome": "scored",
        "domain": domain,
        "run_id": resolved_run_id,
        "score": result.score,
        "tier": result.tier,
        "disqualified": result.disqualified,
        "research_incomplete": bool(result.metrics.get("research_incomplete")),
        "research_run_id": source_run,
        "postings_scored": len(postings),
    }

    if qualify:
        report["qualification"] = await _qualify_one(conn, resolved_run_id, domain, result)

    return report


def _inputs(research_run_id: str, postings: list[JobPosting]) -> dict[str, Any]:
    """The research run and the exact posting set a rescore was computed from."""
    keys = sorted(f"{p.source}:{p.external_id}" for p in postings)
    return {"research_run_id": research_run_id, "posting_count": len(keys), "postings": keys,
            "posting_set_sha256": hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()}


def _unusable(conn: db.SupabaseConn, domain: str, research_run_id: str,
              now: datetime) -> Optional[dict[str, Any]]:
    """Why an empty validated set would misstate the run, or None when the run
    really found no current opening."""
    stored = db.get_owned_postings(conn, domain)
    from_run = [p for p in stored if db.seen_by_run(p, research_run_id)]
    lapsed = sum(activity(p, now).needs_rescan for p in from_run)
    if lapsed:
        return {"outcome": "postings_need_rescan",
                "error": f"{lapsed} posting(s) from this research run have not been read on their "
                         "source recently enough to count; rescan the company before rescoring"}
    if not from_run and any(not (p.raw.get("_csg_validation") or {}).get("run_id") for p in stored):
        return {"outcome": "postings_unassociated",
                "error": "stored postings are not tied to any research run; rescan the company"}
    return None


async def _reuse(conn: db.SupabaseConn, domain: str, run_id: str, stored: dict[str, Any],
                 qualify: bool) -> dict[str, Any]:
    metrics = stored.get("metrics") or {}
    result = ScoreResult(domain=domain, score=stored.get("score") or 0.0, tier=stored.get("tier") or "D",
                         metrics=metrics, disqualified=bool(stored.get("disqualified")
                                                            or metrics.get("disqualified")))
    report: dict[str, Any] = {
        "outcome": "scored", "reused": True, "domain": domain, "run_id": run_id,
        "score": result.score, "tier": result.tier, "disqualified": result.disqualified,
        "research_incomplete": bool(metrics.get("research_incomplete")),
        "research_run_id": (metrics.get("inputs") or {}).get("research_run_id"),
    }
    if qualify:
        if snapshots.lineage_missing(stored):
            report["qualification"] = {"outcome": "skipped", "reason": "score_lineage_missing"}
        else:
            report["qualification"] = await _qualify_one(conn, run_id, domain, result)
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
    # Tier A/B advances whatever the research looked like (handoff.advances);
    # `research_incomplete` stays on the score as a note and is reported by
    # the caller, it no longer skips qualification.

    stats = await qualify_mod.qualify_run(conn, run_id, domains=[domain])
    if stats["qualified"]:
        return {"outcome": "qualified"}
    if stats["errors"]:
        detail = stats["error_details"].get(domain, "qualification failed")
        return {"outcome": "failed", "reason": detail}
    return {"outcome": "skipped", "reason": "already_qualified"}
