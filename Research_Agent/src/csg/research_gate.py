"""Jobs first: look for openings before paying for searches.

Optional (``RESEARCH_JOBS_FIRST=true``, V2 research only, off by default). After the company's own
pages are read, the existing job discovery runs on a copy of the company (no model call, nothing
stored). The searches are left out only when the company cannot reach Tier C:

* its job sources were read completely, and even with the best possible value in every research
  field still open, ``scoring.evaluate`` gives Tier D; or
* only with ``RESEARCH_JOBS_FIRST_NO_SOURCE=limit`` (off by default): no job source was found at
  all, nothing refused or failed, and the same ceiling is Tier D. This is not proof: research
  sometimes finds a careers page the site does not show.

"No openings" is taken only from a careers page that says so in words: an empty job board, or a
page on which no job was recognised, is researched in full.

A source that was refused, unreachable, half-read or unconfirmed is never read as "no openings":
the company is researched in full. So is one whose own site could not be read, and one any step
of this check fails for. Scoring formulas and tier thresholds are used as they are.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Optional

from . import scoring, source_access
from .config import Config, load_config
from .models import Company, JobPosting, ProvenanceValue

SWITCH = "RESEARCH_JOBS_FIRST"
NO_SOURCE = "RESEARCH_JOBS_FIRST_NO_SOURCE"
KEY = "_jobs_first"
CHECK_TIMEOUT_SECONDS = 300.0

# Why the searches were left out.
NO_OPENINGS = "no_open_jobs"                  # the company's careers page says it has none
BELOW_TIER_C = "openings_cannot_reach_tier_c"
NO_SOURCE_FOUND = "no_job_source_found"       # only under the "limit" setting

LABELS = {
    NO_OPENINGS: "Limited research: the company's careers page says it has no openings",
    BELOW_TIER_C: "Limited research: its current openings cannot bring it to Tier C",
    NO_SOURCE_FOUND: "Limited research: no job source was found (openings are not ruled out)",
}


def _on(name: str, wanted: tuple[str, ...]) -> bool:
    return os.environ.get(name, "").strip().lower() in wanted


def enabled() -> bool:
    return _on(SWITCH, ("1", "true", "yes", "on"))


def full_requested(company: Optional[Company]) -> bool:
    """A person asked for this company to be researched in full."""
    record = (company.research_outcomes or {}).get(KEY) if company is not None else None
    return bool(isinstance(record, dict) and record.get("full_requested"))


def is_limited(outcomes: Any) -> bool:
    record = (outcomes or {}).get(KEY)
    return bool(isinstance(record, dict) and record.get("limited"))


def ceiling(cfg: Config, company: Company, postings: list[JobPosting], settled, now) -> str:
    """The best tier this company could get if every research field still open came back ideal.

    ``settled(company, field)`` says a value is already accepted: research would not search it
    again, so it is kept as it is."""
    best = company.model_copy(deep=True)

    def ideal(value: Any) -> ProvenanceValue:
        return ProvenanceValue(value=value, source="ceiling")

    size = cfg.size
    if not settled(company, "employee_range"):
        best.employee_count = ideal((int(size["sweet_min"]) + int(size["sweet_max"])) // 2)
    targets = cfg.raw.get("target_industries") or []
    if targets and not settled(company, "industry"):
        best.industry = str(targets[0])
    if not settled(company, "revenue"):
        best.revenue = ideal("$1 billion")
    if not settled(company, "funding"):
        best.funding = ideal("$100 million")
    if not settled(company, "description"):
        best.description = "Raised Series B funding, expanding, opening a new office and hiring rapidly."
    return str(scoring.evaluate(cfg, best, postings, now).tier)


def unread(result: Any, checked: Company) -> Optional[str]:
    """Why this look at the job sources is not complete, or None when it is."""
    ledger = result.ledger or {}
    if ledger.get("inaccessible"):
        return "source_unreadable"
    if result.outcome == "failed_technical_error":
        return "technical_error"
    for name, stage in (ledger.get("stages") or {}).items():
        if isinstance(stage, dict) and stage.get("status") in ("failed", "unreachable", "error", "unreadable"):
            return f"{name}_{stage['status']}"
    for cause in ledger.get("causes") or []:
        if cause in ("careers_pages_unreachable", "board_unproven", "roles_unconfirmed", "careers_moved"):
            return cause
    if "incomplete:" in (result.notes or ""):
        return "listing_incomplete"
    if source_access.access_status(checked.research_outcomes):
        return "access_refused_or_script"
    return None


def decide(cfg: Config, checked: Company, result: Any, *, site_readable: bool, settled, now) -> dict[str, Any]:
    """The record kept on the company: ``limited`` and why, or why it is researched in full."""
    from . import db

    current = [p for p in result.postings if db.is_validated_current_posting(p)]
    record: dict[str, Any] = {"limited": False, "signal": result.hiring_signal, "openings": len(current)}
    if not site_readable:
        return {**record, "full_because": "site_unreadable"}
    problem = unread(result, checked)
    if problem:
        return {**record, "full_because": problem}
    checked.hiring_signal = result.hiring_signal
    if result.hiring_signal == "confirmed":
        reason = BELOW_TIER_C
    elif result.hiring_signal == "none":
        # An empty job board is not proof: a company can list its openings on its own pages instead.
        careers = (result.ledger or {}).get("stages", {}).get("careers_page") or {}
        if not careers.get("states_none"):
            return {**record, "full_because": "no_openings_not_stated"}
        reason = NO_OPENINGS
    elif _on(NO_SOURCE, ("limit",)):
        reason = NO_SOURCE_FOUND
    else:
        return {**record, "full_because": "no_job_source_found"}
    if ceiling(cfg, checked, current, settled, now) != "D":
        return {**record, "full_because": "could_reach_tier_c"}
    return {**record, "limited": True, "reason": reason, "label": LABELS[reason]}


async def check(company: Company, *, site_readable: bool, settled) -> dict[str, Any]:
    """Run job discovery on a copy of ``company`` and decide. Never raises except on cancellation;
    any failure means the company is researched in full."""
    try:
        return await asyncio.wait_for(_check(company, site_readable, settled), CHECK_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"  [WARN] job check for {company.domain} stopped: {type(exc).__name__}: {exc}")
        return {"limited": False, "full_because": "job_check_failed"}


async def _check(company: Company, site_readable: bool, settled) -> dict[str, Any]:
    from . import db

    cfg, checked, result = await look(company)
    return decide(cfg, checked, result, site_readable=site_readable, settled=settled, now=db.utcnow())


async def look(company: Company) -> tuple[Config, Company, Any]:
    """Job discovery on a copy of ``company``: the copy, and what was found, labelled as scoring
    expects. No model call (no searcher is handed over) and nothing stored."""
    from . import ats, js_render, research_jobs
    from .http import Fetcher
    from .jobs_discovery import discover_jobs
    from .pipeline import label_postings

    cfg = load_config()
    h = cfg.http
    checked = company.model_copy(deep=True)
    async with js_render.session(), Fetcher(
        user_agent=h["user_agent"], per_host_delay=float(h["per_host_delay_seconds"]),
        timeout=float(h["timeout_seconds"]), cache_ttl_hours=float(h["cache_ttl_hours"]),
        max_concurrency=int(h["max_concurrency"]),
    ) as fetcher:
        with ats.diagnostics.recording() as log:
            found = await ats.detect_for_company(fetcher, checked, lead_urls=research_jobs.lead_urls(checked))
            result = await discover_jobs(fetcher, checked, found)
        ats.diagnostics.attach(checked, log, ats_result=found, ledger=result.ledger)
    label_postings(cfg, result.postings)
    return cfg, checked, result
