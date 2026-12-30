"""FastAPI backend for the Outreach Agent frontend.

Same shape as Research_Agent/src/csg/api.py: thin HTTP/WebSocket plumbing
over the ingest/pipeline modules, no business logic here. Job state is
in-process memory (see `_JOBS`), same as Research -- a server restart loses
progress tracking, not the actual data (that's in this project's Supabase).

Never touches the Research Agent's database directly -- only its HTTP API,
via research_client.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .automation.routes import router as automation_router
from . import (db, db_usage, draft_quality, draft_review, export_excel, ingest, llm, manual_contact, personalize, pipeline, positioning, verified, prospect_delete,
               recipient_change, recipients)
from .calendly import db as calendly_db
from .calendly.routes import router as calendly_router
from .config import load_config
from .conversation.routes import router as conversation_router
from . import jobs, scheduled_send
from .analytics import router as analytics_router
from .learning.routes import router as learning_router
from .learning.feedback_routes import router as learning_feedback_router
from .models import STAGE_ORDER
from .optimization.routes import router as optimization_router
from .research_client import ResearchClient, ResearchClientError

_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None
# A new job starts at once in the process that took the request; this scan is only the backstop for one whose
# process died, and a dead job becomes recoverable only when its 10-minute lease lapses.
_RECOVERY_INTERVAL_SECONDS = 60
logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    global _MAIN_LOOP
    _MAIN_LOOP = asyncio.get_running_loop()
    recovery_task = asyncio.create_task(_recover_jobs_forever())
    try:
        yield
    finally:
        recovery_task.cancel()
        try:
            await recovery_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="CSG Outreach Agent API", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1):5\d{3}",
    allow_methods=["*"],
    allow_headers=["*"],
)

# Conversation Agent (Agent 3) -- owns sent -> waiting -> replied -> booked.
# Self-contained in conversation/; this mount is its only hook into this app.
# See src/outreach/conversation/__init__.py.
app.include_router(conversation_router)

# Feedback Learning / Optimization Agent -- read-only against everything but
# its own three tables. Self-contained in learning/; this mount is its only
# hook into this app. See src/outreach/learning/__init__.py.
app.include_router(learning_router)
app.include_router(learning_feedback_router)   # the email lifecycle / examples / prompt-use views (read-only)

# Analytics dashboard (overall / per sending account / per campaign /
# bookings, with prospect drill-down) -- read-only over the existing tables.
# Self-contained in analytics/; this mount is its only hook into this app.
# The pre-existing GET /analytics below is unchanged.
app.include_router(analytics_router)

# Campaign-Level Optimization layer -- read-only against everything but its
# own two tables (plus one opt-in adoption-recording write). Self-contained
# in optimization/; this mount is its only hook into this app. Independent
# of, and does not modify, the Feedback Learning Agent above. See
# src/outreach/optimization/__init__.py.
app.include_router(optimization_router)

# Calendly integration -- real API sync + webhook receiver, layered on top of
# the pre-existing classifier-only booking detection. Self-contained in
# calendly/; this mount is its only hook into this app (GET /bookings below
# is extended separately to surface its data). See
# src/outreach/calendly/__init__.py.
app.include_router(calendly_router)

# Automatic polling status / interval / run-now. The scheduler itself is
# started by Server/app.py (opt-in via AUTO_SYNC_ENABLED), not here, so the
# standalone and serverless entry points never run a background loop.
app.include_router(automation_router)


# ----------------------------------------------------------------------------
# Local subscribers are only a delivery optimization; the authoritative
# snapshot is in Supabase so status survives restarts and instance changes.
# ----------------------------------------------------------------------------

@dataclass
class Job:
    job_id: str
    kind: str  # "import" | "send"
    campaign_id: Optional[str] = None
    status: str = "pending"
    done: int = 0
    total: int = 0
    current_domain: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    loop: Optional[asyncio.AbstractEventLoop] = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id, "kind": self.kind, "campaign_id": self.campaign_id,
            "status": self.status, "done": self.done, "total": self.total,
            "current_domain": self.current_domain, "result": self.result, "error": self.error,
        }

    def publish(self) -> None:
        conn = db.connect()
        try:
            jobs.update(
                conn, self.job_id, status=self.status, campaign_id=self.campaign_id,
                done=self.done, total=self.total, current_domain=self.current_domain,
                result=self.result, error=self.error,
            )
        finally:
            conn.close()
        snap = self.snapshot()
        for q in list(self.subscribers):
            if self.loop is not None:
                self.loop.call_soon_threadsafe(q.put_nowait, snap)


_JOBS: dict[str, Job] = {}


async def _recover_jobs_forever() -> None:
    while True:
        try:
            await asyncio.to_thread(_recover_jobs_once)
        except Exception:
            logger.exception("Outreach durable job recovery scan failed")
        await asyncio.sleep(_RECOVERY_INTERVAL_SECONDS)


def _recover_jobs_once() -> None:
    conn = db.connect()
    try:
        rows = jobs.recoverable(conn)
    finally:
        conn.close()

    for row in rows:
        job_id = row["job_id"]
        job = _JOBS.get(job_id)
        if job is None:
            job = Job(
                job_id=job_id, kind=row["kind"], campaign_id=row.get("campaign_id"),
                status=row.get("status", "pending"), done=row.get("done", 0),
                total=row.get("total", 0), current_domain=row.get("current_domain"),
                result=row.get("result"), error=row.get("error"), loop=_MAIN_LOOP,
            )
            _JOBS[job_id] = job
        if job.status in ("done", "error"):
            continue
        if row["kind"] == "send" and row.get("status") == "running":
            job.status = "error"
            job.error = "Worker lease expired; send outcome needs manual reconciliation to avoid duplicate email."
            job.publish()
        elif row["kind"] == "import":
            _MAIN_LOOP.run_in_executor(None, _run_import_job, job, ImportRequest.model_validate(row.get("request_payload") or {}))
        elif row["kind"] == "send":
            campaign_id = row.get("campaign_id") or (row.get("request_payload") or {}).get("campaign_id")
            _MAIN_LOOP.run_in_executor(None, _run_send_job, job, campaign_id)
        else:
            job.status = "error"
            job.error = f"Unsupported recovered Outreach job kind: {row['kind']}"
            job.publish()


def _new_job(kind: str, campaign_id: Optional[str] = None, payload: Optional[dict[str, Any]] = None,
             idempotency_key: Optional[str] = None) -> Job:
    conn = db.connect()
    try:
        row = jobs.create(conn, kind=kind, payload=payload or {}, campaign_id=campaign_id,
                          idempotency_key=idempotency_key)
    finally:
        conn.close()
    job = Job(job_id=row["job_id"], kind=kind, campaign_id=row.get("campaign_id") or campaign_id,
              status=row.get("status", "pending"), loop=_MAIN_LOOP)
    job.start_allowed = row.get("_created", True)
    _JOBS[job.job_id] = job
    return job


# ----------------------------------------------------------------------------
# request models
# ----------------------------------------------------------------------------

class ImportRequest(BaseModel):
    run_id: str
    # None: the configured qualified tiers (outreach.yaml, A/B/C). Tier D is never imported either way.
    tiers: Optional[list[str]] = None
    min_score: Optional[float] = None
    limit: Optional[int] = None
    # The Research run's Top-N selection. When given, exactly these companies
    # are imported and no other, so the cap is applied once, by Research.
    domains: Optional[list[str]] = None
    # The campaign the imported companies belong to. Given, every eligible company the import brings in also gets a
    # Manual Review card in THAT campaign (a person names it: nothing is ever assigned to a campaign by guess).
    # Omitted, the import only fills the prospect cache, as it always did.
    campaign_id: Optional[str] = None


class CampaignCreateRequest(BaseModel):
    campaign_id: Optional[str] = None
    name: Optional[str] = None
    research_run_id: Optional[str] = None
    limit: Optional[int] = None
    tiers: Optional[list[str]] = None
    # The same selection: only these cached prospects are prepared.
    domains: Optional[list[str]] = None


class AddProspectsRequest(BaseModel):
    """Which cached prospects to put into the campaign named in the URL: exactly these ``domains``, or every cached
    prospect imported from ``run_id``. One of the two is required, so nothing is added by default."""
    domains: Optional[list[str]] = None
    run_id: Optional[str] = None
    tiers: Optional[list[str]] = None
    # Also add companies another campaign has already contacted (they are otherwise held back and reported).
    confirm_engaged: bool = False


class SetStageRequest(BaseModel):
    stage: str  # waiting | replied | booked | not_interested | bounced -- see item_app.set-stage in cli.py


class ScheduleRequest(BaseModel):
    scheduled_at: Optional[str] = None  # ISO datetime; null clears the schedule


class ReviseRequest(BaseModel):
    instruction: str  # free-text description of what to change, e.g. "make it shorter"


class DraftRequest(BaseModel):
    subject: str  # the person's own wording, saved as typed
    body: str


class RecipientRequest(BaseModel):
    email: str  # one of the company's stored contacts


class ManualContactRequest(BaseModel):
    """A contact a person types in for a company, and optionally the email written by hand. Every field is
    optional on its own: contact fields all together add a contact, subject/body save the email as typed (either
    may be left empty while it is still being written); neither approves anything."""
    name: Optional[str] = None
    position: Optional[str] = None
    email: Optional[str] = None
    linkedin_url: Optional[str] = None
    source_detail: Optional[str] = None   # where the contact came from (a page, a referral ...), said by the person
    notes: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    select: Optional[bool] = None   # None: becomes the recipient only when the item has none yet


class CompanyContactRequest(BaseModel):
    """A contact added to a company itself (no campaign needed)."""
    name: Optional[str] = None
    position: Optional[str] = None
    email: Optional[str] = None
    linkedin_url: Optional[str] = None
    source_detail: Optional[str] = None
    notes: Optional[str] = None
    make_default: bool = False


class DefaultContactRequest(BaseModel):
    email: str  # one of the company's contacts


class RenameRequest(BaseModel):
    name: str


# ----------------------------------------------------------------------------
# background job runners
# ----------------------------------------------------------------------------

def _reconcile_campaign(
    conn: "db.SupabaseConn", campaign_id: str, *, selected: Optional[list[str]],
    fetch_failed: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Compare a run's selection against the cards actually in ``campaign_id`` now.

    Read-only: it writes nothing, it only reports. ``carded`` is every company
    with an item in THIS campaign (any stage -- a card is a card). ``missing`` is
    every selected company that has no card here and is not explained by a fetch
    failure; ``complete`` is true only when nothing is missing. A hand-off (or a
    person reading the import result) uses this to know whether the campaign
    really holds every eligible company, instead of trusting an import that
    reported ``done`` after silently skipping some. With no ``selected`` list
    (a cache-only import, or one with no recorded selection to compare against)
    there is nothing to reconcile and ``complete`` is true.
    """
    items = db.list_items(conn, campaign_id=campaign_id)
    carded = {i.research_domain for i in items}
    sel = [d for d in (selected or []) if d]
    failed = set(fetch_failed or [])
    missing = [d for d in sel if d not in carded and d not in failed]
    in_scope = set(sel) if sel else carded
    return {
        "campaign_id": campaign_id,
        "selected": sel,
        "carded": sorted(carded & set(sel)) if sel else sorted(carded),
        "missing": missing,
        "fetch_failed": sorted(failed),
        # Carded companies that have no recipient yet: they wait in Manual Review as
        # "Contact needed" (authoritative and cumulative -- read from the items now,
        # so it is right whether a card was made this pass or an earlier one).
        "awaiting_contact": sorted({i.research_domain for i in items
                                    if not i.to_email and i.research_domain in in_scope}),
        "complete": not missing and not failed,
    }


def _run_import_job(job: Job, req: ImportRequest) -> None:
    conn = db.connect()
    try:
        if not jobs.claim(conn, job.job_id, jobs.worker_id()):
            return
        cfg = load_config()
        job.status = "running"
        job.publish()
        imported, excluded, blocked, fetch_failed = ingest.import_prospects_detailed(
            conn, cfg, req.run_id, tiers=req.tiers, min_score=req.min_score, limit=req.limit,
            domains=req.domains,
        )
        job.result = {
            "imported": len(imported),
            "domains": [p.research_domain for p in imported],
            "excluded_no_contact": excluded,
            # Tier-matching companies the run's recorded Top-N selection does not include.
            "blocked_outside_top_n": blocked,
            # Selected companies whose Research detail could not be fetched (a timeout or
            # error) even after retries: not imported, surfaced for a safe idempotent retry.
            # The import is still "done" -- one slow company never fails the batch.
            "fetch_failed": fetch_failed,
            "campaign_id": req.campaign_id,
        }
        if req.campaign_id:
            # The import itself is done and kept. Putting the companies into the named campaign is a second step
            # that reports its own outcome (and can be repeated: a company that already has a card is left alone),
            # so a failure here never loses or undoes the import.
            job.campaign_id = req.campaign_id
            job.total, job.done = len(imported), 0
            job.publish()

            def progress(done: int, total: int, domain: str) -> None:
                job.done, job.total, job.current_domain = done, total, domain
                job.publish()

            try:
                job.result["campaign"] = ingest.add_prospects_to_campaign(
                    conn, cfg, req.campaign_id, domains=[p.research_domain for p in imported], tiers=req.tiers,
                    on_progress=progress)
            except ingest.AddProspectsError as exc:
                job.result["campaign_error"] = str(exc)
            except Exception as exc:
                logger.exception("could not add the imported prospects to campaign %s", req.campaign_id)
                job.result["campaign_error"] = f"{type(exc).__name__}: {exc}"
            # End-to-end reconciliation, computed from what is actually in the
            # database now (not from this call's return value), so a caller can
            # tell whether every selected company really reached THIS campaign
            # as a card. ``missing`` is what the selection still lacks: a company
            # that is neither carded here nor explained by a fetch failure
            # (surfaced above for a safe, idempotent retry). A hand-off treats a
            # non-empty ``missing`` as "not done yet" instead of reporting success.
            job.result["reconciliation"] = _reconcile_campaign(
                conn, req.campaign_id, selected=req.domains,
                fetch_failed=[f["domain"] for f in fetch_failed])
        job.status = "done"
        job.publish()
    except ResearchClientError as exc:
        job.status = "error"
        job.error = str(exc)
        job.publish()
    except Exception as exc:
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        job.publish()
    finally:
        conn.close()


def _run_send_job(job: Job, campaign_id: str) -> None:
    conn = db.connect()
    try:
        if not jobs.claim(conn, job.job_id, jobs.worker_id()):
            return
        cfg = load_config()
        job.status = "running"
        job.publish()

        def progress(done: int, total: int, domain: str) -> None:
            job.done, job.total, job.current_domain = done, total, domain
            job.publish()

        stats = pipeline.send_campaign(conn, cfg, campaign_id, on_progress=progress)
        job.status = "done"
        job.result = stats.as_dict()
        job.publish()
    except Exception as exc:
        job.status = "error"
        job.error = f"{type(exc).__name__}: {exc}"
        job.publish()
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# routes: research connection
# ----------------------------------------------------------------------------

@app.get("/research/runs")
def research_runs() -> list[dict[str, Any]]:
    """Research Agent runs available to import from -- lets the frontend
    offer a run picker without the user typing a run_id by hand."""
    cfg = load_config()
    client = ResearchClient(cfg)
    try:
        return client.list_runs()
    except ResearchClientError as exc:
        raise HTTPException(502, str(exc))
    finally:
        client.close()


@app.delete("/research/runs/{run_id}")
def delete_research_run(run_id: str) -> dict[str, Any]:
    """Called by the Research Agent when it deletes a run, so Outreach's own
    copy of that run's data doesn't outlive it -- cascade-deletes every
    campaign (and its items/events) created from this run, plus the cached
    prospects themselves. Idempotent: a run_id with nothing imported just
    returns zero counts, so the Research Agent can call this unconditionally
    on every run delete without checking whether a hand-off ever happened."""
    conn = db.connect()
    try:
        return {"status": "ok", **db.delete_by_research_run(conn, run_id)}
    finally:
        conn.close()


@app.post("/import")
def start_import(req: ImportRequest, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    if req.campaign_id:
        # Refuse an unknown (or the synthetic test) campaign before anything is imported or queued.
        conn = db.connect()
        try:
            try:
                ingest._campaign_for_adding(conn, req.campaign_id)
            except ingest.AddProspectsError as exc:
                raise HTTPException(exc.status, str(exc))
            running = jobs.active_import(conn, req.model_dump())
        finally:
            conn.close()
        if running:
            return {"job_id": running["job_id"]}      # the same import is under way: wait for that one
    job = _new_job(kind="import", payload=req.model_dump(), campaign_id=req.campaign_id, idempotency_key=idempotency_key)
    if job.start_allowed:
        _MAIN_LOOP.run_in_executor(None, _run_import_job, job, req)
    return {"job_id": job.job_id}


@app.get("/db-usage")
def database_usage() -> dict[str, Any]:
    """What this server process has asked of the Outreach database since it started (requests and bytes per table),
    and what a month at that rate would be against the Free Plan's limits. In memory only: reading it costs nothing."""
    return db_usage.snapshot()


# --- AI usage & token monitoring --------------------------------------------

_USAGE_GROUP_KEYS = {
    "agent": "agent", "stage": "stage", "model": "model",
    "company": "domain", "run": "run_id", "campaign": "campaign_id",
    "provider": "provider", "day": None,
}
_USAGE_SUM_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens", "thinking_tokens",
    "cached_tokens", "tool_tokens", "grounding_requests", "est_cost_usd",
)


def _usage_rows_for_window(since: Optional[str], until: Optional[str], hours: Optional[int],
                           run_id: Optional[str] = None):
    from datetime import datetime, timedelta, timezone

    if since is None and hours is not None:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    try:
        conn = db.connect()
        try:
            rows = db.api_usage_between(conn, since, until, **({"run_id": run_id} if run_id else {}))
        finally:
            conn.close()
    except db.SupabaseError:
        rows = []
    return rows, since


def _is_full_month_window(since: Optional[str], until: Optional[str]) -> bool:
    """True when the window is a single calendar month, so the monthly grounding
    free allowance applies exactly once. Conservatively False otherwise."""
    from datetime import datetime, timezone

    if not since or not until:
        return False
    try:
        a = datetime.fromisoformat(since.replace("Z", "+00:00"))
        b = datetime.fromisoformat(until.replace("Z", "+00:00"))
    except ValueError:
        return False
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return (a.year == b.year and a.month == b.month
            and a.day == 1 and a.hour == 0 and a.minute == 0)


def _usage_breakdown(rows: list[dict[str, Any]], group_by: Optional[str]) -> Optional[list[dict[str, Any]]]:
    if not group_by or group_by not in _USAGE_GROUP_KEYS:
        return None
    key = _USAGE_GROUP_KEYS[group_by]
    buckets: dict[str, dict[str, Any]] = {}
    for r in rows:
        label = (r.get("created_at") or "")[:10] if group_by == "day" else (r.get(key) or "(none)")
        b = buckets.setdefault(str(label), {"group": str(label), "requests": 0, "failures": 0,
                                            "retry_attempts": 0, **{f: 0 for f in _USAGE_SUM_FIELDS}})
        b["requests"] += 1
        if not r.get("success"):
            b["failures"] += 1
        if (r.get("attempt_no") or 1) > 1:
            b["retry_attempts"] += 1
        for f in _USAGE_SUM_FIELDS:
            v = r.get(f)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                b[f] += v
    ordered = sorted(buckets.values(),
                     key=lambda b: (b.get("est_cost_usd") or 0.0, b.get("requests") or 0), reverse=True)
    for b in ordered:
        b["est_cost_usd"] = round(b.get("est_cost_usd") or 0.0, 6)
    return ordered


@app.get("/settings/usage")
def get_usage(hours: Optional[int] = None, since: Optional[str] = None,
              until: Optional[str] = None, group_by: Optional[str] = None,
              run_id: Optional[str] = None, tz_offset: Optional[int] = None) -> dict[str, Any]:
    """Gemini token/cost rollup for the AI Usage panel. Observational: a missing
    api_usage table degrades to 'no data', never a 500. Cost is an ESTIMATE."""
    from . import cost as _cost, usage_insights, usage_tracker

    rows, since = _usage_rows_for_window(since, until, hours, run_id)
    rows = usage_insights.to_local(usage_insights.fill_costs(rows), tz_offset)
    s = {"requests": 0, "successes": 0, "failures": 0, "retries": 0, "retry_attempts": 0,
         "avg_latency_ms": None, **{f: 0 for f in _USAGE_SUM_FIELDS}}
    latencies: list[int] = []
    daily: dict[str, dict[str, Any]] = {}
    grounding_by_month: dict[str, int] = {}
    for r in rows:
        if r.get("provider") != "gemini":
            continue
        g = r.get("grounding_requests")
        if isinstance(g, (int, float)) and not isinstance(g, bool):
            month = (r.get("created_at") or "")[:7] or "unknown"
            grounding_by_month[month] = grounding_by_month.get(month, 0) + int(g)
        s["requests"] += 1
        s["successes" if r.get("success") else "failures"] += 1
        s["retries"] += r.get("retry_count") or 0
        if (r.get("attempt_no") or 1) > 1:
            s["retry_attempts"] += 1
        for f in _USAGE_SUM_FIELDS:
            v = r.get(f)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                s[f] += v
        if r.get("latency_ms") is not None:
            latencies.append(r["latency_ms"])
        day = (r.get("created_at") or "")[:10]
        if day:
            d = daily.setdefault(day, {"requests": 0, "failures": 0, "total_tokens": 0, "est_cost_usd": 0.0,
                                       "grounding_requests": 0})
            d["requests"] += 1
            if not r.get("success"):
                d["failures"] += 1
            d["total_tokens"] += r.get("total_tokens") or 0
            d["est_cost_usd"] += r.get("est_cost_usd") or 0.0
            d["grounding_requests"] += r.get("grounding_requests") or 0
    if latencies:
        s["avg_latency_ms"] = round(sum(latencies) / len(latencies))
    s["est_cost_usd"] = round(s["est_cost_usd"], 6)
    # Grounding: per-query charge with a free allowance granted PER CALENDAR
    # MONTH, so cost is computed month-by-month (the allowance applies once per
    # month, not once per window).
    g_rates = _cost.grounding_rates()
    per_query = (g_rates or {}).get("per_thousand_after", 14.0) / 1000.0
    grounding_block = None
    if g_rates is not None:
        # One run is priced at list price: the free allowance belongs to the account and month.
        free = 0 if run_id else g_rates["free_requests_per_month"]
        n_months = max(len(grounding_by_month), 1)
        billable_total = sum(max(c - free, 0) for c in grounding_by_month.values())
        grounding_block = {
            "requests": s.get("grounding_requests", 0),
            "free_requests_per_month": free,
            "per_thousand_after": g_rates["per_thousand_after"],
            "months_covered": len(grounding_by_month),
            "free_allowance_total": free * n_months,
            "billable_requests": billable_total,
            "est_cost_usd": round(s.get("grounding_requests", 0) * per_query, 6),   # list price
            # What the same searches would cost if the whole monthly allowance were still free. The
            # allowance is the account's, so it says nothing about one run, and this is not the bill.
            "after_allowance_usd": None if run_id else _cost.grounding_cost_by_month(grounding_by_month),
            "by_month": [
                {"month": m, "requests": c, "billable": max(c - free, 0)}
                for m, c in sorted(grounding_by_month.items())
            ],
            "full_month_window": _is_full_month_window(since, until),
        }
    return {
        "window_hours": hours, "since": since, "until": until,
        "units": usage_insights.units(rows, per_query),
        "history": usage_insights.history(rows),
        "alerts": usage_insights.alerts(rows, per_query),
        "filter_options": usage_insights.filter_options(rows),
        "cost_is_estimate": True, "pricing_version": _cost.pricing_version(),
        "dropped_records": usage_tracker.dropped_records(),
        "grounding": grounding_block,
        "group_by": group_by if group_by in _USAGE_GROUP_KEYS else None,
        "breakdown": _usage_breakdown([r for r in rows if r.get("provider") == "gemini"], group_by),
        "providers": {"gemini": {**s, "daily": [
            {"date": day, **c, "est_cost_usd": round(c.get("est_cost_usd", 0.0), 6)}
            for day, c in sorted(daily.items())]}},
    }


@app.get("/settings/usage/log")
def get_usage_log(since: Optional[str] = None, until: Optional[str] = None,
                  before_id: Optional[int] = None, limit: int = 100,
                  provider: Optional[str] = None, agent: Optional[str] = None,
                  stage: Optional[str] = None, model: Optional[str] = None,
                  domain: Optional[str] = None, run_id: Optional[str] = None,
                  campaign_id: Optional[str] = None,
                  success: Optional[bool] = None) -> dict[str, Any]:
    """One keyset-paginated page of usage rows, newest first. No bodies stored."""
    try:
        conn = db.connect()
        try:
            rows = db.api_usage_log_page(
                conn, since_iso=since, until_iso=until, before_id=before_id, limit=limit,
                provider=provider, agent=agent, stage=stage, model=model,
                domain=domain, run_id=run_id, campaign_id=campaign_id, success=success)
        finally:
            conn.close()
    except db.SupabaseError:
        rows = []
    from . import usage_insights
    rows = usage_insights.fill_costs(rows)
    next_before = rows[-1]["id"] if rows and "id" in rows[-1] else None
    return {"rows": rows, "next_before_id": next_before,
            "has_more": len(rows) >= max(1, min(int(limit), 500)), "cost_is_estimate": True}


@app.get("/settings/usage/export")
def export_usage(format: str = "csv", kind: str = "log", since: Optional[str] = None,
                 until: Optional[str] = None, hours: Optional[int] = None,
                 group_by: Optional[str] = None, provider: Optional[str] = None,
                 agent: Optional[str] = None, stage: Optional[str] = None,
                 model: Optional[str] = None, domain: Optional[str] = None,
                 run_id: Optional[str] = None, campaign_id: Optional[str] = None,
                 success: Optional[bool] = None, tz_offset: Optional[int] = None) -> Response:
    """Download usage as CSV or Excel (kind=log | summary). Cost cols are estimates."""
    from . import usage_export

    fmt = (format or "csv").lower()
    if fmt not in ("csv", "xlsx"):
        raise HTTPException(status_code=400, detail="format must be csv or xlsx")
    filters = dict(provider=provider, agent=agent, stage=stage, model=model,
                   domain=domain, run_id=run_id, campaign_id=campaign_id, success=success)
    if kind == "summary":
        gb = group_by if group_by in _USAGE_GROUP_KEYS else "stage"
        rows, _ = _usage_rows_for_window(since, until, hours, run_id)
        from . import usage_insights
        rows = usage_insights.to_local(usage_insights.fill_costs(rows), tz_offset)
        summary_rows = _usage_breakdown(usage_insights.filter_rows(rows, **filters), gb) or []
        content = (usage_export.summary_xlsx(summary_rows, gb) if fmt == "xlsx"
                   else usage_export.summary_csv(summary_rows, gb))
        base = f"ai-usage-by-{gb}"
    else:
        if since is None and hours is not None:
            from datetime import datetime, timedelta, timezone
            since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        content = (usage_export.log_xlsx(since=since, until=until, tz_offset=tz_offset, **filters) if fmt == "xlsx"
                   else usage_export.log_csv(since=since, until=until, tz_offset=tz_offset, **filters))
        base = "ai-usage-log"
    if fmt == "xlsx":
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{base}.xlsx"
    else:
        media, filename = "text/csv", f"{base}.csv"
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/prospects")
def list_prospects(run_id: Optional[str] = None, assessment: bool = True) -> list[dict[str, Any]]:
    """Every cached prospect (or those imported from ``run_id``), best score first, for the Prospects table.

    ``open_reqs`` names the first five open roles only. ``raw_prospect`` carries only Research's hand-off decision and ``research_assessment`` (the Targeting column and
    its filters), never the whole research record; ``assessment=false`` leaves the assessment out, which is all the
    campaign board needs."""
    conn = db.connect()
    try:
        keys = ("handoff", "research_assessment") if assessment else ("handoff",)
        return [p.model_dump(mode="json") for p in db.prospect_cards(conn, run_id=run_id, raw_keys=keys)]
    finally:
        conn.close()


@app.get("/prospects/count")
def count_prospects(run_id: Optional[str] = None) -> dict[str, int]:
    """How many prospects are cached (or were imported from ``run_id``): for a badge or a tile, without the list."""
    conn = db.connect()
    try:
        return {"count": db.count_prospects(conn, run_id=run_id)}
    finally:
        conn.close()


@app.get("/prospects/{domain}/delete-plan")
def prospect_delete_plan(domain: str) -> dict[str, Any]:
    """What deleting this prospect would remove (its campaign items, drafts, conversation and audit rows),
    counted, and what is kept. Reads only: the Dashboard's confirmation shows it before anything is deleted."""
    conn = db.connect()
    try:
        return prospect_delete.plan(conn, domain)
    except prospect_delete.ProspectDeleteRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    finally:
        conn.close()


@app.delete("/prospects/{domain}")
def delete_prospect(domain: str, acknowledge_engaged: bool = False) -> dict[str, Any]:
    """Permanently delete one prospect from the active Outreach system: the prospect, every campaign item for
    it, and those items' drafts, conversation, follow-up ledger and audit events. Calendly bookings are kept
    (un-linked); campaigns and every other company are untouched. See `prospect_delete`.

    Idempotent: a company with nothing here answers 200 with `found: false`. An item that was already sent or
    answered refuses with 409 unless `acknowledge_engaged=true`. Used by the Prospects page's Delete button and
    by the Research Agent's Delete company."""
    conn = db.connect()
    try:
        result = prospect_delete.delete(conn, domain, acknowledge_engaged=acknowledge_engaged)
    except prospect_delete.ProspectDeleteRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    finally:
        conn.close()
    return {"status": "ok", **result}


# ----------------------------------------------------------------------------
# routes: campaigns
# ----------------------------------------------------------------------------

@app.get("/campaigns")
def list_campaigns() -> list[dict[str, Any]]:
    """Every campaign, newest first, with ``item_count``: the companies it holds now. A campaign's name is written
    once (and can be edited), so the count is what stays true when companies are added or removed."""
    conn = db.connect()
    try:
        counts = db.item_counts(conn)
        return [{**c.model_dump(mode="json"), "item_count": counts.get(c.campaign_id, 0)}
                for c in db.list_campaigns(conn)]
    finally:
        conn.close()


@app.post("/campaigns")
def create_campaign(req: CampaignCreateRequest) -> dict[str, Any]:
    conn = db.connect()
    try:
        existing = None
        if req.campaign_id:
            existing = db.get_campaign(conn, req.campaign_id)
            if existing:
                if existing.research_run_id != req.research_run_id:
                    raise HTTPException(409, "campaign_id is already assigned to another research run")
        elif req.name:
            # No explicit id: a repeat of "create a campaign for this run named N"
            # must return the campaign the first call made, not 400, even once
            # every prospect already has its card (so `create_*` raises "nothing
            # eligible"). This is the read side of the idempotent-create guard in
            # ingest.create_campaign_from_prospects.
            existing = db.find_campaign_by_run_and_name(conn, req.research_run_id, req.name)

        cfg = load_config()
        try:
            campaign, excluded = ingest.create_campaign_from_prospects(
                conn, cfg, name=req.name, research_run_id=req.research_run_id,
                campaign_id=req.campaign_id, limit=req.limit, tiers=req.tiers,
                domains=req.domains,
            )
        except ValueError as exc:
            if existing:
                items = db.list_items(conn, campaign_id=existing.campaign_id)
                return {
                    "campaign": existing.model_dump(mode="json"),
                    "item_count": len(items),
                    "excluded_no_contact": [],
                }
            raise HTTPException(400, str(exc))
        items = db.list_items(conn, campaign_id=campaign.campaign_id)
        return {
            "campaign": campaign.model_dump(mode="json"),
            "item_count": len(items),
            "excluded_no_contact": excluded,
            # Tier A/B items prepared without a contact email: held in
            # needs_review, not sendable until a contact exists.
            "awaiting_contact": [
                {"domain": i.research_domain} for i in items if not i.to_email
            ],
        }
    finally:
        conn.close()


def _plan_view(plan: ingest.AddPlan) -> dict[str, Any]:
    """Every company in a plan with its status, for the "Add prospects" list. Reads only."""
    rows: list[dict[str, Any]] = []
    for p in plan.addable:
        rows.append({"domain": p.research_domain, "name": p.name or p.research_domain, "tier": p.tier, "score": p.score,
                     "contact_email": p.contact_email, "region": p.region, "status": "addable",
                     "other_campaigns": plan.elsewhere.get(p.research_domain, []),
                     "engaged_elsewhere": plan.engaged_elsewhere(p.research_domain)})
    for status, group in (("already_in_campaign", plan.already_in_campaign), ("not_eligible", plan.not_eligible)):
        rows += [{**r, "status": status} for r in group]
    return {"campaign_id": plan.campaign.campaign_id, "campaign_name": plan.campaign.name or plan.campaign.campaign_id,
            "prospects": rows}


@app.get("/campaigns/{campaign_id}/addable-prospects")
def addable_prospects(campaign_id: str, run_id: Optional[str] = None) -> dict[str, Any]:
    """The cached prospects (of one run, or all of them) sorted by what adding them to THIS campaign would do:
    ``addable`` (would become a Manual Review card; ``other_campaigns`` lists the company's cards elsewhere and
    ``engaged_elsewhere`` says whether another campaign already contacted it), ``already_in_campaign`` or
    ``not_eligible`` (with the reason). Reads only: nothing is written, drafted or sent."""
    conn = db.connect()
    try:
        try:
            plan = ingest.plan_add_to_campaign(conn, load_config(), campaign_id, run_id=run_id, all_cached=not run_id,
                                               preview=True)
        except ingest.AddProspectsError as exc:
            raise HTTPException(exc.status, str(exc))
        return _plan_view(plan)
    finally:
        conn.close()


@app.post("/campaigns/{campaign_id}/prospects")
def add_prospects(campaign_id: str, req: AddProspectsRequest) -> dict[str, Any]:
    """Put cached prospects into this (existing) campaign as Manual Review cards. Each eligible company that has no
    card here gets one; a company that already has one is left exactly as it is, and one not selected by Research or of
    a tier that is not qualified is reported, not added. A company that also has cards in other campaigns is added
    (each card has its own recipient and draft) with those cards listed, unless another campaign already contacted
    it: that needs ``confirm_engaged``. Repeating the call adds nothing twice. Nothing is approved, moved to Pending or sent."""
    conn = db.connect()
    try:
        try:
            return ingest.add_prospects_to_campaign(
                conn, load_config(), campaign_id, domains=req.domains, run_id=req.run_id, tiers=req.tiers,
                confirm_engaged=req.confirm_engaged)
        except ingest.AddProspectsError as exc:
            raise HTTPException(exc.status, str(exc))
    finally:
        conn.close()


@app.get("/runs/{run_id}/campaign")
def run_campaign(run_id: str) -> dict[str, Any]:
    """The campaign this research run is ALREADY handing off to, if any.

    A run may have one or more campaigns tagged with its ``research_run_id`` --
    the automatic hand-off's deterministic campaign, a manual "New campaign"
    made for the run (a different, name-based id), or both. This tells Research
    which one a run is actually using, so recovery (the automatic hand-off and
    ``csg complete-handoff``) reconciles THAT campaign instead of minting a
    second one under a different id and splitting the run's cards across two.

    When several exist, the chosen one is the campaign that already holds the
    most of the run's cards (an in-use campaign wins over an empty twin), oldest
    first on a tie -- a deterministic, idempotent answer. ``campaign_id`` is
    null when the run has no campaign yet (the ordinary first hand-off), and the
    caller then falls back to its deterministic id. Reads only."""
    conn = db.connect()
    try:
        campaigns = db.campaigns_for_run(conn, run_id)
        if not campaigns:
            return {"run_id": run_id, "campaign_id": None, "campaign_name": None,
                    "item_count": 0, "candidates": []}
        # Count each candidate's cards now, so a campaign that is actually in use
        # is preferred over an empty same-run twin. campaigns_for_run is already
        # oldest-first, so Python's stable sort keeps the oldest on a tie.
        counts = [(c, len(db.list_items(conn, campaign_id=c.campaign_id))) for c in campaigns]
        counts.sort(key=lambda cn: cn[1], reverse=True)
        chosen, chosen_count = counts[0]
        return {
            "run_id": run_id,
            "campaign_id": chosen.campaign_id,
            "campaign_name": chosen.name or chosen.campaign_id,
            "item_count": chosen_count,
            "candidates": [{"campaign_id": c.campaign_id, "campaign_name": c.name or c.campaign_id,
                            "item_count": n} for c, n in counts],
        }
    finally:
        conn.close()


@app.post("/campaigns/test")
def create_test_campaign() -> dict[str, Any]:
    """Create a fixed Test Campaign with two synthetic prospects (never real
    Research Agent data) for QA'ing the full send/review pipeline safely --
    see ingest.create_test_campaign for the exact fixture contents. Nothing
    is sent automatically; a person still has to click Send on the pending
    item, and the needs_review item stays put until manually approved."""
    cfg = load_config()
    conn = db.connect()
    try:
        campaign = ingest.create_test_campaign(conn, cfg)
        items = db.list_items(conn, campaign_id=campaign.campaign_id)
        return {"campaign": campaign.model_dump(mode="json"), "item_count": len(items)}
    finally:
        conn.close()


@app.post("/campaigns/{campaign_id}/rename")
def rename_campaign(campaign_id: str, req: RenameRequest) -> dict[str, Any]:
    conn = db.connect()
    try:
        if not db.get_campaign(conn, campaign_id):
            raise HTTPException(404, f"{campaign_id} not found")
        name = req.name.strip()
        if not name:
            raise HTTPException(400, "name cannot be empty")
        db.rename_campaign(conn, campaign_id, name)
        return {"campaign_id": campaign_id, "name": name}
    finally:
        conn.close()


@app.delete("/campaigns/{campaign_id}")
def delete_campaign(campaign_id: str) -> dict[str, str]:
    conn = db.connect()
    try:
        if not db.get_campaign(conn, campaign_id):
            raise HTTPException(404, f"{campaign_id} not found")
        db.delete_campaign(conn, campaign_id)
        return {"status": "ok"}
    finally:
        conn.close()


def _schedule_time(value: Optional[str]) -> Optional[str]:
    """The chosen send time, refused when unreadable or already past. None clears a schedule."""
    if value is None:
        return None
    when = scheduled_send.naive_utc(value)
    if when is None:
        raise HTTPException(400, "scheduled_at must be an ISO date and time")
    if when < db.utcnow() - timedelta(minutes=2):
        raise HTTPException(400, "that time has already passed; choose a later one")
    return value


@app.post("/campaigns/{campaign_id}/schedule")
def schedule_campaign(campaign_id: str, req: ScheduleRequest) -> dict[str, Any]:
    """Set (or clear, with scheduled_at=null) when every approved (``pending``) email of the
    campaign is sent automatically -- the kebab menu's "Schedule campaign". Cards still
    waiting for approval are not scheduled. See ``scheduled_send``."""
    when = _schedule_time(req.scheduled_at)
    conn = db.connect()
    try:
        if not db.get_campaign(conn, campaign_id):
            raise HTTPException(404, f"{campaign_id} not found")
        count = db.schedule_campaign(conn, campaign_id, when)
        if when:
            for item in db.list_items(conn, campaign_id=campaign_id, stage="pending"):
                scheduled_send.arm(conn, item.item_id, when)
        return {"status": "ok", "items_updated": count, "sender_checked_at": scheduled_send.last_checked(conn)}
    finally:
        conn.close()


def _aggregate_analytics(campaigns: list, items: list, prospects_by_domain: dict) -> dict[str, Any]:
    """Shared aggregation for the analytics page -- same arithmetic whether
    scoped to one campaign or 'all'. Mirrors the Research Agent's
    _aggregate_analytics shape/conventions (see csg/api.py) so the two
    analytics pages feel like the same product."""
    from collections import defaultdict

    stage_counts: dict[str, int] = {
        s: 0 for s in ("needs_review", "pending", "sent", "waiting", "replied", "booked",
                       "not_interested", "bounced", "failed")
    }
    tiers: dict[str, int] = {"A": 0, "B": 0, "C": 0, "D": 0}
    industries: dict[str, dict[str, Any]] = {}
    personalized_from: dict[str, int] = {}
    sends_by_day: dict[str, int] = defaultdict(int)
    channel_counts: dict[str, int] = defaultdict(int)

    for item in items:
        stage_counts[item.stage] = stage_counts.get(item.stage, 0) + 1
        channel_counts[item.channel] = channel_counts.get(item.channel, 0) + 1

        source = item.personalized_from or "not_drafted"
        personalized_from[source] = personalized_from.get(source, 0) + 1

        if item.sent_at:
            day = item.sent_at.date().isoformat()
            sends_by_day[day] += 1

        prospect = prospects_by_domain.get(item.research_domain)
        if prospect:
            tier = prospect.tier or "D"
            tiers[tier] = tiers.get(tier, 0) + 1
            ind = prospect.industry or "Unknown"
            bucket = industries.setdefault(ind, {"industry": ind, "count": 0})
            bucket["count"] += 1

    total = len(items)
    # sent_total is every item past Sent, including the terminal outcomes
    # (Booked, Not Interested/Failed, and Bounced) -- all are items that were
    # sent and got a resolution. A bounced delivery still left our server, so
    # it belongs in the denominator, but it is NOT a reply (see `replied`).
    sent_total = (
        stage_counts["sent"] + stage_counts["waiting"] + stage_counts["replied"]
        + stage_counts["booked"] + stage_counts["not_interested"] + stage_counts["bounced"]
    )
    booked = stage_counts["booked"]
    not_interested = stage_counts["not_interested"]
    bounced = stage_counts["bounced"]
    # replied counts any item that got a human reply at all, positive or
    # negative -- booked and not_interested both imply a reply happened, same
    # convention the Learning/Optimization agents' outcome_summary() already
    # uses (see optimization/db.py and learning/db.py). A bounce is NOT a
    # reply: nobody read the email, so it is excluded here.
    replied = stage_counts["replied"] + stage_counts["booked"] + stage_counts["not_interested"]

    top_industries = sorted(industries.values(), key=lambda x: x["count"], reverse=True)[:8]

    return {
        "campaign_id": campaigns[0].campaign_id if len(campaigns) == 1 else "all",
        "campaign_count": len(campaigns),
        "total_items": total,
        "sent_total": sent_total,
        "reply_rate": round((replied / sent_total) * 100, 1) if sent_total else 0.0,
        "booking_rate": round((booked / sent_total) * 100, 1) if sent_total else 0.0,
        # Share of sent items that ended in a clear rejection -- a negative
        # campaign-outcome metric alongside booking_rate, not a replacement
        # for reply_rate (which still counts a rejection as "replied").
        "failure_rate": round((not_interested / sent_total) * 100, 1) if sent_total else 0.0,
        # Share of sent items whose delivery bounced -- a delivery-health
        # metric, distinct from failure_rate (a prospect declined) and from
        # the `failed` stage (our own server never accepted it).
        "bounce_rate": round((bounced / sent_total) * 100, 1) if sent_total else 0.0,
        "stage_funnel": [{"stage": s, "count": stage_counts[s]} for s in STAGE_ORDER],
        "failed_count": stage_counts["failed"],
        "not_interested_count": not_interested,
        "bounced_count": bounced,
        "needs_review_count": stage_counts["needs_review"],
        "tiers": [{"tier": k, "count": v} for k, v in sorted(tiers.items())],
        "industries": top_industries,
        "personalized_from": [{"source": k, "count": v} for k, v in sorted(personalized_from.items(), key=lambda kv: -kv[1])],
        "sends_over_time": [{"date": d, "count": c} for d, c in sorted(sends_by_day.items())],
        "channels": [{"channel": k, "count": v} for k, v in sorted(channel_counts.items(), key=lambda kv: -kv[1])],
    }


@app.get("/analytics")
def analytics(campaign_id: str = "all") -> dict[str, Any]:
    """Pre-aggregated chart data for the Outreach analytics page.
    campaign_id == 'all' aggregates across every campaign's items combined,
    otherwise scoped to one campaign -- same 'all' convention as the Research
    Agent's /runs/{run_id}/analytics."""
    conn = db.connect()
    try:
        all_campaigns = db.list_campaigns(conn)
        if campaign_id == "all":
            campaigns = all_campaigns
            items = db.list_items(conn)
        else:
            campaign = db.get_campaign(conn, campaign_id)
            if not campaign:
                raise HTTPException(404, f"{campaign_id} not found")
            campaigns = [campaign]
            items = db.list_items(conn, campaign_id=campaign_id)

        domains = sorted({i.research_domain for i in items})
        prospects_by_domain = {p.research_domain: p for p in db.prospect_cards(conn, domains=domains)}
        return _aggregate_analytics(campaigns, items, prospects_by_domain)
    finally:
        conn.close()


@app.get("/bookings")
def list_bookings(
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    search: Optional[str] = None,
    sort: str = "booked_at",
    order: str = "desc",
    page: int = 1,
    page_size: Optional[int] = None,
) -> Any:
    """Every prospect currently in the `booked` stage, across every
    campaign, for the Bookings page -- the Conversation Agent's (or a
    person's) end result: a prospect who agreed to a call. Plus any Calendly
    booking synced/webhooked in that could not be matched to a pipeline item
    at all (a booking made through some channel outside this agent's
    outreach) -- these still appear, per the Bookings page's requirement to
    show every real booking, matched or not.

    Each matched entry pairs the pipeline item with the campaign it belongs
    to, the cached prospect/contact it's for, and the exact stage-change
    event that moved it to `booked` (see db.set_stage -- every transition is
    recorded in outreach_events, so this is the same audit trail the item
    drawer already reads from, not a separate booking record). `booked_at`
    and `booked_detail` come from that event and are None only for a booking
    made before this endpoint existed. When a real calendly_events row is
    also matched to the item (see calendly/sync.py), its event-specific
    fields (meeting_starts_at/ends_at, join location, source) are merged in,
    replacing the one-size-fits-all account-wide `calendly_url` with the
    booking's own real data where available.

    All query params are optional and strictly additive: calling this with
    none of them reproduces the exact pre-Phase-1 behavior (flat array,
    active-only, most-recently-booked first) -- see test_bookings.py's
    test_bookings_default_matches_current_behavior_exactly, a regression pin
    written before this signature grew params, specifically to guarantee
    that.

    `status`: 'active' (default omitted-behavior) or 'canceled'. A matched
    item that got reverted off `booked` on cancellation is normally skipped
    entirely (see the `continue` below) since it's no longer a live booking
    -- but status=canceled explicitly opts into seeing those, which is the
    whole point of being able to look at canceled bookings at all.
    `date_from`/`date_to`: ISO date strings, filtered against
    meeting_starts_at falling back to booked_at (the same `whenOf` semantics
    the Bookings page already used client-side pre-Phase-1).
    `search`: substring match against company/contact/email/campaign name.
    `sort`/`order`: 'booked_at' (default) or 'meeting_starts_at'; 'desc'
    (default) or 'asc'.
    `page`/`page_size`: pagination is opt-in -- passing `page_size` switches
    the response from a flat list to a `{items, total, page, page_size}`
    envelope; omitting it keeps the flat-array shape today's one real
    consumer (Dashboard's listBookings()) depends on."""
    conn = db.connect()
    try:
        items = db.list_items(conn, stage="booked")

        # The account's own Calendly scheduling page -- the fallback link for
        # any booking that has no matched calendly_events row (e.g. the
        # classifier's email-heuristic path, or the sync/webhook integration
        # not being configured at all). A matched calendly_events row's own
        # `location` (its real join/meeting link) takes precedence per-entry.
        calendly_url = load_config().calendly_url or None

        calendly_events_by_item = {
            e.item_id: e for e in calendly_db.list_events(conn) if e.item_id
        }
        want_canceled = status == "canceled"

        entries: list[dict[str, Any]] = []
        if items:
            campaigns_by_id = {c.campaign_id: c for c in db.list_campaigns(conn)}
            domains = sorted({i.research_domain for i in items})
            prospects_by_domain = {p.research_domain: p for p in db.prospect_cards(conn, domains=domains)}

            for item in items:
                campaign = campaigns_by_id.get(item.campaign_id)
                prospect = prospects_by_domain.get(item.research_domain)

                # The event that actually moved this item to `booked` -- may
                # not be the LAST event on the item (a person could add a
                # note-like event afterward in the future), so this finds the
                # most recent transition landing on `booked` specifically,
                # not just the latest event of any kind.
                booked_event = next(
                    (e for e in reversed(db.list_events(conn, item.item_id))
                     if e.event_type == "stage_change" and e.to_stage == "booked"),
                    None,
                )
                cal_event = calendly_events_by_item.get(item.item_id)
                # A matched item's own calendly_events row can be canceled
                # even while the item itself is still `booked` (a cancel
                # made moments ago hasn't reverted the stage yet, or the
                # revert legitimately doesn't happen for every actor path) --
                # keep the default (active) view showing only non-canceled
                # meetings, matching what "currently booked" should mean.
                if (cal_event.status if cal_event else "active") != ("canceled" if want_canceled else "active"):
                    continue

                entries.append({
                    "item_id": item.item_id,
                    "campaign_id": item.campaign_id,
                    "campaign_name": campaign.name if campaign else None,
                    "research_domain": item.research_domain,
                    "company_name": prospect.name if prospect else None,
                    "contact_name": prospect.contact_name if prospect else None,
                    "contact_email": prospect.contact_email if prospect else item.to_email,
                    "contact_position": prospect.contact_position if prospect else None,
                    "industry": prospect.industry if prospect else None,
                    "sent_at": item.sent_at.isoformat() if item.sent_at else None,
                    "booked_at": booked_event.created_at.isoformat() if booked_event and booked_event.created_at else None,
                    # 'reason' from db.set_stage's detail (e.g. "reply classified
                    # as booked") and, when the Conversation Agent made the move,
                    # the classified intent and the inbound message's provider_message_id.
                    "booked_detail": booked_event.detail if booked_event else {},
                    "booked_by": booked_event.actor if booked_event else None,
                    "calendly_url": (cal_event.location if cal_event else None) or calendly_url,
                    "meeting_starts_at": cal_event.starts_at.isoformat() if cal_event and cal_event.starts_at else None,
                    "meeting_ends_at": cal_event.ends_at.isoformat() if cal_event and cal_event.ends_at else None,
                    "meeting_status": cal_event.status if cal_event else None,
                    "booking_source": cal_event.source if cal_event else None,
                    "event_uri": cal_event.event_uri if cal_event else None,
                    "no_show": cal_event.no_show if cal_event else False,
                    "matched": True,
                })

        # Real Calendly bookings that never matched any pipeline item --
        # someone booked through a channel outside this agent's outreach
        # (e.g. the account-wide scheduling link shared elsewhere). Still
        # shown, per the requirement that unmatched bookings must appear.
        matched_item_ids = {e["item_id"] for e in entries}
        for cal_event in calendly_db.list_events(conn):
            if cal_event.item_id and cal_event.item_id in matched_item_ids:
                continue
            if cal_event.item_id:
                # Matched to an item, but that item isn't in this view's
                # entries -- either its stage isn't `booked` at all, or (see
                # the `continue` above the matched-loop's append) its status
                # doesn't match what this call is asking for. A reverted
                # matched booking still needs to surface when the caller
                # explicitly asked for status=canceled -- that's the entire
                # point of the filter -- so only skip it in the active
                # (default) view.
                if not (want_canceled and cal_event.status == "canceled"):
                    continue
                # Unlike a genuinely unmatched booking, this one still has a
                # real item/campaign/prospect to show -- a canceled booking
                # a caller explicitly asked to see should keep its context,
                # not collapse to a bare "unmatched" row.
                reverted_item = db.get_item(conn, cal_event.item_id)
                reverted_campaign = db.list_campaigns(conn) if reverted_item else []
                campaign = next((c for c in reverted_campaign if c.campaign_id == reverted_item.campaign_id), None) if reverted_item else None
                prospect = next(iter(db.prospect_cards(conn, domains=[reverted_item.research_domain])), None) if reverted_item else None
                entries.append({
                    "item_id": reverted_item.item_id if reverted_item else None,
                    "campaign_id": reverted_item.campaign_id if reverted_item else None,
                    "campaign_name": campaign.name if campaign else None,
                    "research_domain": reverted_item.research_domain if reverted_item else None,
                    "company_name": prospect.name if prospect else None,
                    "contact_name": prospect.contact_name if prospect else cal_event.invitee_name,
                    "contact_email": prospect.contact_email if prospect else cal_event.invitee_email,
                    "contact_position": prospect.contact_position if prospect else None,
                    "industry": prospect.industry if prospect else None,
                    "sent_at": reverted_item.sent_at.isoformat() if reverted_item and reverted_item.sent_at else None,
                    "booked_at": cal_event.created_at.isoformat() if cal_event.created_at else None,
                    "booked_detail": {"event_uri": cal_event.event_uri},
                    "booked_by": "calendly",
                    "calendly_url": cal_event.location or calendly_url,
                    "meeting_starts_at": cal_event.starts_at.isoformat() if cal_event.starts_at else None,
                    "meeting_ends_at": cal_event.ends_at.isoformat() if cal_event.ends_at else None,
                    "meeting_status": cal_event.status,
                    "booking_source": cal_event.source,
                    "event_uri": cal_event.event_uri,
                    "no_show": cal_event.no_show,
                    "matched": reverted_item is not None,
                })
                continue
            elif cal_event.status != ("canceled" if want_canceled else "active"):
                continue
            entries.append({
                "item_id": None,
                "campaign_id": None,
                "campaign_name": None,
                "research_domain": None,
                "company_name": None,
                "contact_name": cal_event.invitee_name,
                "contact_email": cal_event.invitee_email,
                "contact_position": None,
                "industry": None,
                "sent_at": None,
                "booked_at": cal_event.created_at.isoformat() if cal_event.created_at else None,
                "booked_detail": {"event_uri": cal_event.event_uri},
                "booked_by": "calendly",
                "calendly_url": cal_event.location or calendly_url,
                "meeting_starts_at": cal_event.starts_at.isoformat() if cal_event.starts_at else None,
                "meeting_ends_at": cal_event.ends_at.isoformat() if cal_event.ends_at else None,
                "meeting_status": cal_event.status,
                "booking_source": cal_event.source,
                "event_uri": cal_event.event_uri,
                "no_show": cal_event.no_show,
                "matched": False,
            })

        if date_from:
            entries = [e for e in entries if (e["meeting_starts_at"] or e["booked_at"] or "") >= date_from]
        if date_to:
            # A bare date (no time) as an inclusive upper bound must still
            # catch a same-day timestamp with a later time-of-day -- compare
            # against the end of that day rather than its start.
            date_to_bound = date_to if len(date_to) > 10 else f"{date_to}T23:59:59"
            entries = [e for e in entries if (e["meeting_starts_at"] or e["booked_at"] or "") <= date_to_bound]
        if search:
            needle = search.strip().lower()
            if needle:
                def _matches(e: dict[str, Any]) -> bool:
                    haystack = " ".join(str(e.get(f) or "") for f in (
                        "company_name", "research_domain", "contact_name", "contact_email", "campaign_name",
                    )).lower()
                    return needle in haystack
                entries = [e for e in entries if _matches(e)]

        # Stable sort. `enumerate` breaks ties on identical sort-key values
        # by insertion order rather than leaving Python's sort to (stably,
        # but silently) leave same-timestamp entries in whatever order
        # db.list_items returned them -- two bookings can legitimately land
        # in the same tick and end up with an identical timestamp down to
        # the microsecond (observed on this machine: two back-to-back
        # db.set_stage calls can resolve to the same wall-clock reading), so
        # relying on strict inequality alone is not safe.
        sort_field = "meeting_starts_at" if sort == "meeting_starts_at" else "booked_at"
        reverse = order != "asc"
        indexed = list(enumerate(entries))
        indexed.sort(key=lambda pair: (pair[1][sort_field] or "", -pair[0] if reverse else pair[0]), reverse=reverse)
        sorted_entries = [entry for _, entry in indexed]

        if page_size is None:
            return sorted_entries

        page = max(page, 1)
        page_size = max(page_size, 1)
        start = (page - 1) * page_size
        return {
            "items": sorted_entries[start:start + page_size],
            "total": len(sorted_entries),
            "page": page,
            "page_size": page_size,
        }
    finally:
        conn.close()


_SEND_BLOCK_REASON = {"recipient_changed": "recipient_changed"}


def _recipient_view(item: Any, prospect: Any, moves: Optional[list[Any]] = None,
                    events: Optional[list[Any]] = None, quality: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """For an unsent item: who Send would write to, how sure that address is, and -- when it is
    held -- every reason why. Worked out on each read; nothing is stored.

    ``recipient_status`` is valid / unverified / missing; ``verification`` is Hunter's own word for the
    address (valid, accept_all, unknown, invalid ...). A ``pending`` item Send would hold back (an
    unconfirmed address nobody approved, an address that changed, none that can be used) says so with
    ``send_blocked`` and the same reasons a ``needs_review`` item shows. ``moves`` are the item's moves
    into ``pending`` (``db.pending_moves_by_item``), which say whether a person approved the address."""
    if item.stage not in ("needs_review", "pending"):
        return {}
    prospect = recipients.for_item(prospect, item)         # this campaign's own recipient, not the company default
    state = recipients.status(prospect)
    address = recipients.address(prospect)
    reason = recipients.recipient_reason(prospect)
    reasons: list[str] = []
    blocked = False
    if item.stage == "needs_review":
        if reason:
            reasons.append(reason)
        if prospect is not None and prospect.needs_evidence_review:
            reasons.append("weak_research")
        if recipients.recipient_unsuitable(prospect):
            reasons.append(recipients.UNSUITABLE_RECIPIENT)
        if draft_review.unresolved(item, events or []):
            reasons.append("generic_draft")
        if quality and draft_quality.unresolved_in(quality.get("issues") or []):
            # The automatic check still finds something after the retries: an unsupported claim, repeated wording, or
            # writing that is generic or says little about this company. The card is NOT "Awaiting approval"; the
            # reasons are the check's own issues (``draft_quality``). A person can still approve it.
            reasons.append("draft_quality")
        reasons = reasons or ["awaiting_approval"]
    else:
        block = recipients.send_block(prospect, item, moves or [])
        if block is not None:
            blocked = True
            reasons.append(_SEND_BLOCK_REASON.get(block.code) or reason or "needs_contact")
    approved = (state == recipients.UNVERIFIED
                and recipients.same_address(recipients.approved_address(moves or []), address))
    fit = recipients.suitability(prospect)
    return {"recipient": address, "recipient_status": state,
            "verification": recipients.verification_of(prospect, prospect.contact_email) if prospect else None,
            "recipient_approved": approved, "send_blocked": blocked, "hold_reasons": reasons,
            "recipient_name": prospect.contact_name if prospect else None,
            "recipient_position": prospect.contact_position if prospect else None,
            "recipient_suitable": fit.suitable if fit else None, "recipient_why": fit.why if fit else None,
            "recipient_chosen_by_person": bool(
                prospect and isinstance((prospect.raw_prospect or {}).get("recipient_override"), dict)
                and recipients.same_address((prospect.raw_prospect["recipient_override"]).get("email"), prospect.contact_email))}


@app.get("/campaigns/{campaign_id}/items")
def campaign_items(campaign_id: str) -> list[dict[str, Any]]:
    """The pipeline board's data: every item in a campaign with its stage."""
    conn = db.connect()
    try:
        items = db.list_items(conn, campaign_id=campaign_id)
        # Only an unsent card is judged against its company (`_recipient_view` answers {} for every other stage), so
        # the full research records of cards already sent are not read.
        prospects = db.prospects_by_domain(
            conn, sorted({i.research_domain for i in items if i.stage in ("needs_review", "pending")}))
        moves = db.pending_moves_by_item(conn, [i.item_id for i in items if i.stage == "pending"])
        # Only a held draft someone has edited needs its history to say whether personalization is
        # still what holds it; every other item is read without it.
        edited = [i.item_id for i in items
                  if i.stage == "needs_review" and i.personalized_from in draft_review.EDITED_SOURCES]
        # An unsent item still on the generic template also reads its history: the recorded reason the
        # model could not personalize it (``draft_failure``: no key, quota, auth, outage, no research ...).
        generic = [i.item_id for i in items
                   if i.stage in ("needs_review", "pending") and i.personalized_from == "template_only"]
        history = db.events_by_item(conn, edited + generic) if (edited or generic) else {}
        # The recorded automatic quality check of every unsent draft (one batched read of only those events):
        # warnings shown beside the draft. Information only -- it holds, approves and sends nothing.
        quality = draft_quality.quality_by_item(
            conn, [i.item_id for i in items if i.stage in ("needs_review", "pending")])
        return [{**i.model_dump(mode="json"),
                 **_recipient_view(i, prospects.get(i.research_domain), moves.get(i.item_id), history.get(i.item_id),
                                   quality.get(i.item_id)),
                 **({"draft_failure": draft_review.latest_draft_failure(history.get(i.item_id, []))}
                    if i.item_id in generic else {}),
                 **({"draft_quality": quality[i.item_id]} if quality.get(i.item_id) else {})}
                for i in items]
    finally:
        conn.close()


@app.get("/campaigns/export/excel")
def export_all_campaigns_excel() -> Response:
    """Download every campaign as one Excel workbook, a worksheet per campaign.

    Each sheet is the same layout, formatting and data as the single-campaign export
    (`GET /campaigns/{id}/export/excel`), so this is that export for all campaigns at
    once; it stays in step as campaigns are added or removed because it reads whatever
    `list_campaigns` returns now. Read-only: reads only the campaigns' own records,
    writes nothing, sends nothing. With no campaigns the workbook has a single empty
    sheet with only the headings."""
    conn = db.connect()
    try:
        campaigns = db.list_campaigns(conn)
        try:
            content = export_excel.all_campaigns_to_bytes(conn, campaigns)
        except Exception as exc:
            logger.exception("all-campaigns export failed")
            raise HTTPException(500, f"the export could not be built ({type(exc).__name__}); nothing was changed") from exc
    finally:
        conn.close()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{export_excel.all_campaigns_filename()}"',
                 "Access-Control-Expose-Headers": "Content-Disposition"},
    )


@app.get("/campaigns/{campaign_id}/export/excel")
def export_campaign_excel(campaign_id: str) -> Response:
    """Download one campaign as an Excel workbook: a row per company/contact with the email, its stage and
    verification, and dates. Read-only; reads only this campaign's own records, writes nothing, sends nothing.
    A campaign with no items still gets a workbook with the headings only."""
    conn = db.connect()
    try:
        campaign = db.get_campaign(conn, campaign_id)
        if not campaign:
            raise HTTPException(404, f"{campaign_id} not found")
        try:
            content = export_excel.to_bytes(conn, campaign_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("campaign export failed")
            raise HTTPException(500, f"the export could not be built ({type(exc).__name__}); nothing was changed") from exc
    finally:
        conn.close()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{export_excel.filename(campaign)}"',
                 "Access-Control-Expose-Headers": "Content-Disposition"},
    )


@app.post("/campaigns/{campaign_id}/send")
def start_send(campaign_id: str, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
    conn = db.connect()
    try:
        pending = [i for i in db.list_items(conn, campaign_id=campaign_id) if i.stage == "pending"]
        if not pending:
            return {"job_id": None, "message": "nothing pending to send"}
    finally:
        conn.close()

    job = _new_job(kind="send", campaign_id=campaign_id, payload={"campaign_id": campaign_id},
                   idempotency_key=idempotency_key)
    job.total = len(pending)
    if job.start_allowed:
        _MAIN_LOOP.run_in_executor(None, _run_send_job, job, campaign_id)
    return {"job_id": job.job_id, "items": len(pending)}


# ----------------------------------------------------------------------------
# routes: items -- manual stage advancement past 'sent'
# ----------------------------------------------------------------------------

@app.get("/items/{item_id}")
def item_detail(item_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        events = db.list_events(conn, item_id)
        return {"item": item.model_dump(mode="json"), "events": [e.model_dump(mode="json") for e in events]}
    finally:
        conn.close()


@app.get("/items/{item_id}/preview")
def item_preview(item_id: str) -> dict[str, Any]:
    """Return the subject/body this item will send -- drafted exactly once, at campaign-creation time (see
    ingest.create_campaign_from_prospects). Purely READS the stored draft: it never regenerates it, never calls a model and
    never writes, so what a person reviews here is what `campaign send` sends. A card with no stored email (a row from before
    drafts were stored) says so (``no_stored_draft``) and shows nothing; its email is written by an explicit re-draft, or by
    Send, which checks it and hands it to a person instead of sending it (``pipeline._draft_for_review``)."""
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        quality = draft_quality.quality_by_item(conn, [item_id]).get(item_id)
        # A draft a person started by hand (a subject without a body, or the reverse) is shown as it is.
        return {"subject": item.subject or "", "body": item.body or "", "personalized_from": item.personalized_from,
                "draft_quality": quality,
                **({"no_stored_draft": True} if not ((item.subject or "").strip() and (item.body or "").strip())
                   and item.personalized_from != draft_review.MANUAL else {})}
    finally:
        conn.close()


@app.post("/items/{item_id}/revise")
def revise_item(item_id: str, req: ReviseRequest) -> dict[str, Any]:
    """Edit the already-drafted email per a free-text instruction, in place
    -- e.g. "mention our AI hiring experience" or "make it shorter". Updates
    the stored subject/body so the drawer preview and the actual send both
    reflect the edit; does not regenerate the email from scratch."""
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        if item.stage not in ("pending", "needs_review"):
            raise HTTPException(400, "only pending or needs-review items can be revised")
        if not item.subject or not item.body:
            raise HTTPException(400, "this item has no draft yet to revise")
        prospect = db.get_prospect(conn, item.research_domain)
        if not prospect:
            raise HTTPException(404, f"no cached prospect for {item.research_domain}")
        cfg = load_config()
        # Insights + a few human-written examples for THIS company; every failure is logged and the revision
        # proceeds without that guidance (learning never blocks a revision).
        from .learning.context import learning_context_for
        combined_ctx = learning_context_for(conn, cfg, prospect, purpose="revise", item_id=item_id,
                                            campaign_id=item.campaign_id)
        try:
            with llm.campaign_context(conn, item.campaign_id):
                draft = personalize.revise_message(
                    cfg, prospect, current_subject=item.subject, current_body=item.body,
                    instruction=req.instruction, learning_context=combined_ctx,
                    siblings=draft_quality.siblings_for(conn, item.campaign_id, exclude_item_id=item_id),
                )
        except RuntimeError as exc:
            # The revision failed: the draft is untouched. Keep the reason on the item's trail.
            failure = llm.last_failure()
            if failure:
                draft_review.record_draft_failure(conn, item_id, failure, source="revise", kept_existing_draft=True)
            raise HTTPException(502, str(exc))
        if not getattr(draft, "applied", True):
            # The requested change would have added a claim the research or the approved CSG positioning does not
            # support: nothing was changed, and the reviewer is told why. Not an error, not an edit.
            return {"subject": item.subject, "body": item.body, "personalized_from": item.personalized_from,
                    "applied": False, "note": draft.note, "stage": item.stage,
                    "draft_quality": draft_quality.quality_by_item(conn, [item_id]).get(item_id)}
        before_subject, before_body = item.subject, item.body
        _snapshot_before_overwrite(conn, item)
        db.update_item_fields(
            conn, item_id, subject=draft.subject, body=draft.body,
            personalized_from=draft.personalized_from,
        )
        from .learning import db as learning_db, snapshots as lifecycle
        learning_db.safe_record_draft_edit(
            conn, item_id=item_id, campaign_id=item.campaign_id, source="revise",
            before_subject=before_subject, before_body=before_body,
            after_subject=draft.subject, after_body=draft.body,
            instruction=req.instruction, prospect=prospect.model_dump(mode="json"),
        )
        lifecycle.capture(conn, item_id, lifecycle.REVISION, source="revise", actor="user", instruction=req.instruction)
        settled = draft_review.settle_after_edit(
            conn, cfg, item, prospect, subject=draft.subject, body=draft.body, source="revise")
        _record_quality(conn, cfg, item_id, prospect, draft, source="revise")
        return {"subject": draft.subject, "body": draft.body, "personalized_from": draft.personalized_from,
                "applied": True, "note": getattr(draft, "note", "") or "",
                **_edit_result(conn, item_id, prospect, settled)}
    finally:
        conn.close()


def _snapshot_before_overwrite(conn: Any, item: Any) -> None:
    """Keep what the item holds right now, before a write replaces it, when no snapshot has recorded it yet (a card
    made before the lifecycle was kept). If the stored text is the model's, it is the AI draft the person is about to
    change, and is recorded as such; if it was already a person's text (typed, or a directed revision) its origin is
    unknown and it is recorded as that, flagged ``original_ai_available=False`` -- never as an AI draft. A no-op once
    the item has any snapshot."""
    if not ((item.subject or "").strip() or (item.body or "").strip()):
        return
    from .learning import snapshots as lifecycle
    try:
        if lifecycle.latest(conn, item.item_id) is not None:
            return
        if item.personalized_from == draft_review.MANUAL:
            kind, original = lifecycle.HUMAN_EDIT, False
        elif item.personalized_from == draft_review.REVISION:
            kind, original = lifecycle.REVISION, False
        else:
            kind, original = lifecycle.AI_DRAFT, True
        lifecycle.capture(conn, item.item_id, kind, source="before_edit", actor="system", original_ai_available=original,
                          detail={"basis": "stored_text_before_first_snapshot"})
    except Exception as exc:                       # noqa: BLE001 - logged and audited like every capture failure
        lifecycle._note_failure(conn, item.item_id, "before_edit", "before_edit", exc)


def _edit_result(conn: Any, item_id: str, prospect: Any, settled: draft_review.Settled) -> dict[str, Any]:
    """What the Dashboard needs right after a draft changed: the item's stage now, whether this edit moved
    it, why it stays when it does, and its current hold reasons -- so the card is right without a reload."""
    item = db.get_item(conn, item_id)
    all_events = db.list_events(conn, item_id)
    events = all_events if item.personalized_from in draft_review.EDITED_SOURCES else []
    moves = db.pending_moves_by_item(conn, [item_id]).get(item_id) if item.stage == "pending" else None
    latest_quality = draft_quality.latest(all_events)
    return {**settled.as_dict(), "to_email": item.to_email, "draft_quality": latest_quality,
            **_recipient_view(item, prospect, moves, events, latest_quality)}


def _record_quality(conn: Any, cfg: Any, item_id: str, prospect: Any, draft: Any, *, source: str) -> None:
    """Keep the automatic quality check of the draft now stored on the item. Uses the check the drafter already made
    (it saw the campaign's other drafts), or makes one for text that did not come from the drafter. Information only;
    a failure here never fails the edit."""
    try:
        item = db.get_item(conn, item_id)
        report = getattr(draft, "quality", None)
        styles = getattr(draft, "styles", None)
        if report is None or getattr(draft, "personalized_from", None) == "revision":
            draft_quality.check_and_record(conn, cfg, item, prospect, item.subject, item.body, source=source)
        else:
            draft_quality.record(conn, item_id, report, source=source, evidence=verified.EVIDENCE_MARK, repaired=bool(getattr(draft, "repaired", False)),
                                 **({"opening_style": styles[0], "cta_style": styles[1]} if styles else {}))
    except Exception:  # pragma: no cover - bookkeeping must never fail an edit
        logger.exception("could not record the draft quality check for %s", item_id)


def _recheck_quality(conn: Any, item: Any, prospect: Any, *, source: str) -> Optional[dict[str, Any]]:
    """Run the automatic quality check on the draft now stored on ``item`` and return the recorded result (the same
    shape the board reads), or the most recent earlier one when the check cannot run. Deterministic: no model, no
    network; information only. Used wherever the text OR the person it is addressed to changed without a redraft."""
    try:
        if item is not None and prospect is not None and item.stage in ("needs_review", "pending") \
                and (item.subject or "").strip() and (item.body or "").strip():
            draft_quality.check_and_record(conn, load_config(), item, prospect, item.subject, item.body, source=source)
    except Exception:  # pragma: no cover - bookkeeping must never fail the change that triggered it
        logger.exception("could not record the draft quality check for %s", getattr(item, "item_id", "?"))
    return draft_quality.quality_by_item(conn, [item.item_id]).get(item.item_id) if item is not None else None


def _redraft_context(conn: Any, item: Any) -> tuple[Any, Any]:
    """(styles to avoid, previous draft) for a redraft: the opening/ask styles recorded for the draft being replaced
    and its text, so the new one reads differently. (None, None) when nothing was recorded or there is no real draft."""
    last = draft_quality.latest(db.events_by_item(conn, [item.item_id], event_type=draft_quality.QUALITY_EVENT)
                                .get(item.item_id, []))
    avoid = (last.get("opening_style"), last.get("cta_style")) if last and last.get("opening_style") else None
    previous = ((item.subject, item.body) if (item.subject or "").strip() and (item.body or "").strip()
                and item.personalized_from != "template_only" else None)
    return avoid, previous


@app.post("/items/{item_id}/draft")
def save_draft(item_id: str, req: DraftRequest) -> dict[str, Any]:
    """Save an email the person wrote or corrected by hand, exactly as typed.

    The same rules as every other way of changing a draft (``draft_review.settle_after_edit``): an item held
    in ``needs_review`` only because personalization failed moves to ``pending`` when this text is a real,
    company-specific message; any other reason it is held keeps it where it is. Nothing is sent."""
    subject, body = req.subject.strip(), req.body.strip()
    if not subject or not body:
        raise HTTPException(400, "a subject and a message are both needed")
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        if item.stage not in ("pending", "needs_review"):
            raise HTTPException(400, "only pending or needs-review items can be edited")
        prospect = db.get_prospect(conn, item.research_domain)
        if not prospect:
            raise HTTPException(404, f"no cached prospect for {item.research_domain}")
        settled = _store_typed_draft(conn, item, prospect, subject, body)
        return {"subject": subject, "body": body, "personalized_from": draft_review.MANUAL,
                **_edit_result(conn, item_id, prospect, settled)}
    finally:
        conn.close()


def _store_typed_draft(conn: Any, item: Any, prospect: Any, subject: str, body: str) -> draft_review.Settled:
    """Store the email a person typed, exactly as typed, and settle the item by the one rule every edit follows
    (``draft_review.settle_after_edit``). Never approves and never sends; an item whose recipient is missing or
    unconfirmed stays in ``needs_review`` whatever the text says."""
    cfg = load_config()
    before_subject, before_body = item.subject, item.body
    _snapshot_before_overwrite(conn, item)
    db.update_item_fields(conn, item.item_id, subject=subject, body=body, personalized_from=draft_review.MANUAL)
    from .learning import db as learning_db, snapshots as lifecycle
    # A typed edit is the most direct signal there is: keep the before/after pair AND the lifecycle snapshot. A
    # failure of either is logged and audited (learning_capture_failed) but never fails the save.
    learning_db.safe_record_draft_edit(
        conn, item_id=item.item_id, campaign_id=item.campaign_id, source="manual",
        before_subject=before_subject, before_body=before_body, after_subject=subject, after_body=body,
        prospect=prospect.model_dump(mode="json"),
    )
    lifecycle.capture(conn, item.item_id, lifecycle.HUMAN_EDIT, source="manual", actor="user")
    settled = draft_review.settle_after_edit(conn, cfg, item, prospect, subject=subject, body=body, source="manual")
    try:
        draft_quality.check_and_record(conn, cfg, db.get_item(conn, item.item_id), prospect, subject, body, source="manual")
    except Exception:  # pragma: no cover - bookkeeping must never fail a save
        logger.exception("could not record the draft quality check for %s", item.item_id)
    return settled


@app.post("/items/{item_id}/contact")
def add_manual_contact(item_id: str, req: ManualContactRequest) -> dict[str, Any]:
    """Add a contact by hand to a campaign item (for a company with no contact, or one more), and/or save the email
    exactly as typed. The contact is unverified, and adding it or saving the draft never approves or sends anything:
    the item stays in Manual Review until a person approves it (``POST /items/{id}/approve``), which still refuses
    an item with no usable address and still records which unconfirmed address the person agreed to.

    Updates the existing prospect and item in place (no new item, no duplicate), so the contact and the draft belong
    to this company and this campaign."""
    typed_contact = any((v or "").strip() for v in (req.name, req.position, req.email, req.linkedin_url,
                                                    req.source_detail, req.notes))
    subject = (req.subject or "").strip()
    body = (req.body or "").strip()
    if not typed_contact and not subject and not body:
        raise HTTPException(400, "give a contact, an email, or both")
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        if item.stage not in ("pending", "needs_review") or item.sent_at is not None:
            raise HTTPException(400, "only an email that has not been sent can be edited")
        if db.get_prospect(conn, item.research_domain) is None:
            raise HTTPException(404, f"no cached prospect for {item.research_domain}")
        result: dict[str, Any] = {"item_id": item_id}
        if typed_contact:
            try:
                result.update(manual_contact.add_contact(
                    conn, item_id, name=req.name, position=req.position, email=req.email,
                    linkedin_url=req.linkedin_url, source_detail=req.source_detail, notes=req.notes,
                    select=req.select))
            except (manual_contact.ManualContactError, recipient_change.RecipientChangeError) as exc:
                raise HTTPException(exc.status, str(exc))
        item = db.get_item(conn, item_id)
        prospect = db.get_prospect(conn, item.research_domain)
        settled: Optional[draft_review.Settled] = None
        if subject or body:
            settled = _store_typed_draft(conn, item, prospect, subject, body)
            item = db.get_item(conn, item_id)
        events = db.list_events(conn, item_id) if item.personalized_from in draft_review.EDITED_SOURCES else []
        moves = db.pending_moves_by_item(conn, [item_id]).get(item_id) if item.stage == "pending" else None
        if settled is None and (result.get("selected") or result.get("greeting_updated")):
            # The contact became the recipient and the greeting followed it, with no new text: check the draft as it now
            # stands. (Typed text is checked by ``_store_typed_draft``.)
            _recheck_quality(conn, item, prospect, source="recipient_change")
        latest_quality = draft_quality.quality_by_item(conn, [item_id]).get(item_id)
        return {**result, **(settled.as_dict() if settled else {}), "stage": item.stage, "to_email": item.to_email,
                "subject": item.subject, "body": item.body, "personalized_from": item.personalized_from,
                "draft_quality": latest_quality,
                **_recipient_view(item, prospect, moves, events, latest_quality)}
    finally:
        conn.close()


@app.post("/campaigns/{campaign_id}/check-drafts")
def check_campaign_drafts(campaign_id: str) -> dict[str, Any]:
    """Run the automatic quality check on every unsent draft of the campaign that has none recorded (drafts made before
    the check existed). No model call; nothing about an item changes; drafts already checked are left alone."""
    conn = db.connect()
    try:
        if not db.get_campaign(conn, campaign_id):
            raise HTTPException(404, f"{campaign_id} not found")
        return draft_quality.check_unchecked(conn, load_config(), campaign_id)
    finally:
        conn.close()


@app.post("/campaigns/{campaign_id}/refresh-quality")
def refresh_campaign_quality(campaign_id: str, apply: bool = False) -> dict[str, Any]:
    """Re-check every unsent draft of the campaign whose recorded quality result is out of date (made under an older
    checker or positioning guide, or before results carried a version) or no longer true of the campaign (a sibling
    changed). A DRY RUN unless ``apply=true``: it then reports each draft's old and new result and writes nothing.
    Applying only appends ``draft_checked`` events: no model call, no stage, approval, recipient, subject or body
    change. Reading the board (GET) never does this."""
    conn = db.connect()
    try:
        if not db.get_campaign(conn, campaign_id):
            raise HTTPException(404, f"{campaign_id} not found")
        return draft_quality.refresh_stale(conn, load_config(), campaign_id, apply=apply, also_changed=True)
    finally:
        conn.close()


@app.get("/positioning/status")
def positioning_status() -> dict[str, Any]:
    """Whether the CSG positioning guide (``config/csg_positioning.yaml``) loads. When it does not, no claim about CSG is
    confirmed and drafts say only that CSG is a recruiting firm; this is how that is made visible."""
    return positioning.status()


@app.post("/items/{item_id}/recheck")
def recheck_draft(item_id: str) -> dict[str, Any]:
    """Check the draft that is already stored, without changing it: for a card whose message a person fixed
    before this check existed. Moves it to ``pending`` only under the rules of ``draft_review``."""
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        if item.stage != "needs_review":
            raise HTTPException(400, "only needs-review items can be checked")
        if not item.subject or not item.body:
            raise HTTPException(400, "this item has no draft yet to check")
        prospect = db.get_prospect(conn, item.research_domain)
        if not prospect:
            raise HTTPException(404, f"no cached prospect for {item.research_domain}")
        cfg = load_config()
        settled = draft_review.settle_after_edit(
            conn, cfg, item, prospect, subject=item.subject, body=item.body, source="recheck")
        try:
            draft_quality.check_and_record(conn, cfg, item, recipients.for_item(prospect, item), item.subject, item.body,
                                           source="recheck")
        except Exception:  # pragma: no cover - bookkeeping must never fail a re-check
            logger.exception("could not record the draft quality check for %s", item_id)
        return {"subject": item.subject, "body": item.body, "personalized_from": item.personalized_from,
                **_edit_result(conn, item_id, prospect, settled)}
    finally:
        conn.close()


def _place_after_redraft(conn: Any, item: Any, prospect: Any, personalized_from: str,
                         subject: Optional[str] = None, body: Optional[str] = None, *,
                         keep_recipient: bool = False) -> str:
    """Put the current recipient on a redrafted item and keep its stage safe; returns the stage.

    A redraft never moves an item to ``pending``, whatever the new text or the recipient: only a person's
    approval does (``POST /items/{id}/approve``). An item already ``pending`` falls back to ``needs_review``
    when its recipient disappeared or changed, or when the new draft is not the text that was approved; any
    other item stays where it is.

    ``keep_recipient``: a failed redraft left the previous draft untouched, and that draft is addressed to the
    previous recipient -- so ``to_email`` is not rewritten either (the board keeps showing "recipient changed"
    until a person re-drafts or changes the recipient). The safety fall-back to ``needs_review`` still applies."""
    recipient = recipients.address(prospect)
    changed = bool(item.to_email) and (recipient is None or not recipients.same_address(item.to_email, recipient))
    if not keep_recipient:
        db.update_item_fields(conn, item.item_id, to_email=recipient)
    if item.stage == "pending" and (recipient is None or changed):
        db.set_stage(conn, item.item_id, "needs_review", actor="system",
                     detail={"reason": "the recipient has no usable contact email any more" if recipient is None
                             else "the recipient changed", "previous_recipient": item.to_email})
        return "needs_review"
    if draft_review.send_back_if_edited(conn, item, subject=subject, body=body, source="redraft"):
        return "needs_review"
    return item.stage


def _failure_of(draft: Any) -> Any:
    """The ``llm.LlmFailure`` explaining a template draft, or None (also for a draft object without one)."""
    return getattr(draft, "failure", None)


def _failure_detail(draft: Any) -> Optional[dict[str, Any]]:
    failure = _failure_of(draft)
    return failure.as_detail() if failure else None


def _keeps_existing_draft(item: Any, draft: Any) -> bool:
    """True when a redraft FAILED (the model could not answer: no key, rejected key, quota, rate limit, outage,
    empty or unparseable answer) and the item already has a subject and body. The previous text is then kept
    exactly as it is -- a temporary provider failure must never replace a useful draft with the generic
    template. An item with no draft yet (a first draft), or a prospect with no research to write from
    (``no_research_data``, which is not a provider failure), still gets the template as before."""
    failure = _failure_of(draft)
    return bool(failure and failure.code != "no_research_data"
                and (item.subject or "").strip() and (item.body or "").strip())


@app.post("/items/{item_id}/redraft")
def redraft_item(item_id: str) -> dict[str, Any]:
    """Fully regenerate this item's draft from its CURRENT cached prospect
    data, overwriting whatever was drafted before -- unlike /revise, this
    throws away the old wording rather than editing it. Meant for an item
    that was drafted as a generic 'template_only' email because the prospect
    had no usable research data at all at campaign-creation time (see
    personalize.draft_message), and has since gained some -- e.g.
    `csg qualify` ran after the campaign was created, or a re-import picked
    up a freshly-enriched description/open_reqs -- re-running the draft now
    can produce a personalized one.

    It works only from what Research cached for the company (there is no
    web-search tier: nothing is looked up that Research did not record). When
    the model cannot answer (no key, exhausted quota, an outage ...) the item's
    existing subject and body are KEPT exactly as they were (``kept_existing_draft``
    is true) and the response says why in ``draft_failure``; a temporary provider
    failure never replaces a useful draft with the generic template.

    A redraft never approves the item and never moves it to pending, however
    good the new draft is: an item in needs_review stays there until a person
    approves it (POST /items/{id}/approve). It also
    refreshes to_email/contact_name from the current cached prospect: a
    contact can legitimately appear after the item was created (e.g. a
    re-import after Hunter.io contact discovery finds someone), and the item
    must not stay stuck on its stale "no contact" snapshot from creation
    time forever."""
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        if item.stage not in ("pending", "needs_review"):
            raise HTTPException(400, "only pending or needs-review items can be redrafted")
        prospect = db.get_prospect(conn, item.research_domain)
        if not prospect:
            raise HTTPException(404, f"no cached prospect for {item.research_domain}")
        prospect = recipients.for_item(prospect, item)           # written to this campaign's recipient
        cfg = load_config()
        from .learning.context import learning_context_for
        combined_ctx = learning_context_for(conn, cfg, prospect, purpose="redraft", item_id=item_id,
                                            campaign_id=item.campaign_id)
        before_subject, before_body = item.subject, item.body
        avoid, previous = _redraft_context(conn, item)
        with llm.campaign_context(conn, item.campaign_id):
            draft = personalize.draft_message(
                cfg, prospect, learning_context=combined_ctx, avoid=avoid, previous=previous,
                siblings=draft_quality.siblings_for(conn, item.campaign_id, exclude_item_id=item_id))
        if _keeps_existing_draft(item, draft):
            # Failed redraft: the previous subject, body and source stay exactly as they were; only the reason
            # is recorded (event) and returned. Stage safeguards are unchanged (nothing is approved or promoted).
            draft_review.record_draft_failure(conn, item_id, draft.failure, source="redraft", kept_existing_draft=True)
            stage = _place_after_redraft(conn, item, prospect, item.personalized_from or "",
                                         item.subject, item.body, keep_recipient=True)
            return {
                "subject": item.subject, "body": item.body, "personalized_from": item.personalized_from,
                "to_email": item.to_email, "stage": stage,
                "draft_failure": _failure_detail(draft), "kept_existing_draft": True,
            }
        _snapshot_before_overwrite(conn, item)
        db.update_item_fields(
            conn, item_id, subject=draft.subject, body=draft.body,
            personalized_from=draft.personalized_from,
        )
        if _failure_of(draft):
            draft_review.record_draft_failure(conn, item_id, draft.failure, source="redraft")
        from .learning import db as learning_db, snapshots as lifecycle
        learning_db.safe_record_draft_edit(
            conn, item_id=item_id, campaign_id=item.campaign_id, source="redraft",
            before_subject=before_subject, before_body=before_body,
            after_subject=draft.subject, after_body=draft.body,
            prospect=prospect.model_dump(mode="json"),
        )
        lifecycle.capture(conn, item_id, lifecycle.AI_DRAFT, source="redraft", actor="user")
        stage = _place_after_redraft(conn, item, prospect, draft.personalized_from, draft.subject, draft.body)
        _record_quality(conn, cfg, item_id, prospect, draft, source="redraft")
        fresh = db.get_item(conn, item_id)
        moves = db.pending_moves_by_item(conn, [item_id]).get(item_id) if fresh.stage == "pending" else None
        return {
            "subject": draft.subject, "body": draft.body, "personalized_from": draft.personalized_from,
            "to_email": recipients.address(prospect),
            "stage": stage,
            "draft_failure": _failure_detail(draft),
            "kept_existing_draft": False,
            # What the card shows beside the new text -- the check of THIS text and why the item is (still) held --
            # so the board is right the moment the redraft returns, without a reload.
            "draft_quality": (redraft_quality := draft_quality.quality_by_item(conn, [item_id]).get(item_id)),
            **_recipient_view(fresh, prospect, moves, db.list_events(conn, item_id), redraft_quality),
        }
    finally:
        conn.close()


@app.post("/campaigns/{campaign_id}/redraft-generic")
def redraft_generic_items(campaign_id: str) -> dict[str, Any]:
    """Bulk version of /items/{item_id}/redraft: re-drafts every pending or
    needs-review item in the campaign that's still on a 'template_only'
    generic draft, using each item's current cached prospect data (the same
    single-model drafting as the single-item redraft; nothing is looked up
    that Research did not record). Items that are already personalized (or
    already sent) are left untouched, so a model call is only ever spent on
    items that are still stuck on the static template -- not the whole
    campaign. No item is ever moved to pending by a redraft, however good its
    new draft is: a person approves each one (see /items/{item_id}/redraft's
    docstring). A failed redraft leaves that item's existing text untouched
    (counted in ``kept_existing``). Returns how many were upgraded vs. still generic, and
    ``failures``: why the still-generic ones stayed generic, as a count per
    failure code (no_key, quota_daily, auth, rate_limited, unavailable,
    unparseable, no_research_data ...) with one readable ``failure_message``
    per code."""
    conn = db.connect()
    try:
        if not db.get_campaign(conn, campaign_id):
            raise HTTPException(404, f"{campaign_id} not found")
        items = [
            i for i in db.list_items(conn, campaign_id=campaign_id)
            if i.stage in ("pending", "needs_review") and i.personalized_from == "template_only"
        ]
        cfg = load_config()
        from .learning.context import ContextBuilder
        context_builder = ContextBuilder(conn, cfg, purpose="redraft_generic", campaign_id=campaign_id)
        upgraded = 0
        still_generic = 0
        failures: dict[str, int] = {}
        failure_message: dict[str, str] = {}
        kept_existing = 0
        for item in items:
            prospect = recipients.for_item(db.get_prospect(conn, item.research_domain), item)
            if not prospect:
                continue
            before_subject, before_body = item.subject, item.body
            avoid, previous = _redraft_context(conn, item)
            with llm.campaign_context(conn, item.campaign_id):
                draft = personalize.draft_message(
                    cfg, prospect, learning_context=context_builder.for_prospect(prospect, item_id=item.item_id),
                    avoid=avoid, previous=previous,
                    siblings=draft_quality.siblings_for(conn, item.campaign_id, exclude_item_id=item.item_id))
            if _keeps_existing_draft(item, draft):
                # Failed redraft: leave this item's text exactly as it was; record why.
                draft_review.record_draft_failure(conn, item.item_id, draft.failure, source="redraft_generic",
                                                  kept_existing_draft=True)
                _place_after_redraft(conn, item, prospect, item.personalized_from or "",
                                     item.subject, item.body, keep_recipient=True)
                kept_existing += 1
                still_generic += 1
                failures[draft.failure.code] = failures.get(draft.failure.code, 0) + 1
                failure_message.setdefault(draft.failure.code, draft.failure.message)
                continue
            _snapshot_before_overwrite(conn, item)
            db.update_item_fields(
                conn, item.item_id, subject=draft.subject, body=draft.body,
                personalized_from=draft.personalized_from,
            )
            if _failure_of(draft):
                draft_review.record_draft_failure(conn, item.item_id, draft.failure, source="redraft_generic")
            _place_after_redraft(conn, item, prospect, draft.personalized_from, draft.subject, draft.body)
            _record_quality(conn, cfg, item.item_id, prospect, draft, source="redraft_generic")
            from .learning import db as learning_db, snapshots as lifecycle
            learning_db.safe_record_draft_edit(      # one item's failure is logged and never stops the batch
                conn, item_id=item.item_id, campaign_id=campaign_id, source="redraft_generic",
                before_subject=before_subject, before_body=before_body,
                after_subject=draft.subject, after_body=draft.body,
                prospect=prospect.model_dump(mode="json"),
            )
            lifecycle.capture(conn, item.item_id, lifecycle.AI_DRAFT, source="redraft_generic", actor="user")
            if draft.personalized_from == "template_only":
                still_generic += 1
                if _failure_of(draft):
                    failures[draft.failure.code] = failures.get(draft.failure.code, 0) + 1
                    failure_message.setdefault(draft.failure.code, draft.failure.message)
            else:
                upgraded += 1
        return {"checked": len(items), "upgraded": upgraded, "still_generic": still_generic,
                "failures": failures, "failure_message": failure_message, "kept_existing": kept_existing}
    finally:
        conn.close()


@app.get("/items/{item_id}/contacts")
def item_contacts(item_id: str) -> dict[str, Any]:
    """Everyone the company holds (Research's and the ones a person typed), best recipient first, each with why they
    rank where they do, who this campaign's email is written to, and who the company default is. Read from the
    contacts cached with the prospect: nothing is fetched and nothing is spent."""
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        try:
            return manual_contact.contacts_view(conn, item.research_domain, item_id)
        except manual_contact.ManualContactError as exc:
            raise HTTPException(exc.status, str(exc))
    finally:
        conn.close()


@app.get("/prospects/{domain}/contacts")
def prospect_contacts(domain: str, item_id: Optional[str] = None) -> dict[str, Any]:
    """The company's contact manager: every contact it holds with its source, notes and verification, the company
    default, and the record of who was chosen when. With ``item_id``, also who that campaign's email is written to."""
    conn = db.connect()
    try:
        try:
            return manual_contact.contacts_view(conn, domain, item_id)
        except manual_contact.ManualContactError as exc:
            raise HTTPException(exc.status, str(exc))
    finally:
        conn.close()


@app.post("/prospects/{domain}/contacts")
def add_prospect_contact(domain: str, req: CompanyContactRequest) -> dict[str, Any]:
    """Add a contact to the company by hand (unverified; a duplicate address adds nothing). It changes no campaign
    item, approves nothing and sends nothing; ``make_default`` also makes it the company's default contact."""
    conn = db.connect()
    try:
        try:
            return manual_contact.add_company_contact(
                conn, domain, name=req.name, position=req.position, email=req.email, linkedin_url=req.linkedin_url,
                source_detail=req.source_detail, notes=req.notes, make_default=req.make_default)
        except manual_contact.ManualContactError as exc:
            raise HTTPException(exc.status, str(exc))
    finally:
        conn.close()


@app.post("/prospects/{domain}/default-contact")
def set_prospect_default_contact(domain: str, req: DefaultContactRequest) -> dict[str, Any]:
    """Make one of the company's contacts its default (what the Prospects page shows and a new item starts with).
    A campaign item that already has its own recipient keeps it; nothing is approved or sent."""
    conn = db.connect()
    try:
        try:
            return manual_contact.set_default_contact(conn, domain, req.email)
        except manual_contact.ManualContactError as exc:
            raise HTTPException(exc.status, str(exc))
    finally:
        conn.close()


@app.post("/items/{item_id}/recipient")
def change_item_recipient(item_id: str, req: RecipientRequest) -> dict[str, Any]:
    """Make another stored contact the recipient of an unsent item. Updates the existing prospect and item in place,
    keeps the original draft in the audit trail, drops any earlier approval and puts the item in ``needs_review``.
    It never moves the item to ``pending`` and never sends anything."""
    conn = db.connect()
    try:
        try:
            result = recipient_change.change_recipient(conn, item_id, req.email, actor="user")
        except recipient_change.RecipientChangeError as exc:
            raise HTTPException(exc.status, str(exc))
        item = db.get_item(conn, item_id)
        prospect = db.get_prospect(conn, item.research_domain) if item else None
        # The greeting (and so the text the check read) may have changed with the person: check the draft as it now
        # stands, so the chip and the warnings never describe the email that was addressed to the previous recipient.
        quality = _recheck_quality(conn, item, prospect, source="recipient_change") if item else None
        events = db.list_events(conn, item_id) if item else []
        return {**result, "to_email": item.to_email if item else None,
                "subject": item.subject if item else None, "body": item.body if item else None,
                "stage": item.stage if item else result.get("stage"),
                "draft_quality": quality,
                **(_recipient_view(item, prospect, None, events, quality) if item else {})}
    finally:
        conn.close()


@app.post("/items/{item_id}/approve")
def approve_item(item_id: str) -> dict[str, str]:
    """Manually move a needs_review item into pending -- the escape hatch
    for a prospect that will never get real research data (e.g. Research
    Agent qualification isn't going to run for it) but a person has read the
    generic draft and is fine sending it anyway. Requires a person's
    deliberate action; nothing does this automatically.

    The approval records which address was approved and what Hunter said about it: Send writes to an
    address Hunter has not confirmed only with that record. A ``pending`` item whose unconfirmed address
    has no such record (approved before it was kept) is approved the same way, in place."""
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        prospect = recipients.for_item(db.get_prospect(conn, item.research_domain), item)
        if item.stage == "pending":
            block = recipients.send_block(prospect, item, db.pending_moves_by_item(conn, [item_id]).get(item_id, []))
            if block is None or block.code != "approval_required":
                raise HTTPException(400, "only needs-review items can be approved")
        elif item.stage != "needs_review":
            raise HTTPException(400, "only needs-review items can be approved")
        recipient = recipients.address(prospect)
        if recipient is None:
            raise HTTPException(
                400, "this item has no contact email that can be used; it can be approved once a contact is found")
        if item.to_email and not recipients.same_address(item.to_email, recipient):
            # What the person looked at is not who Send would write to: show the new one first.
            db.update_item_fields(conn, item_id, to_email=recipient)
            raise HTTPException(
                409, f"the recipient changed to {recipient}; check the draft, then approve again")
        db.update_item_fields(conn, item_id, to_email=recipient)
        db.set_stage(conn, item_id, "pending", actor="user", detail={
            "reason": "manually approved from needs review" if item.stage == "needs_review"
                      else "approved the unconfirmed recipient",
            "recipient": recipient, "verification": recipients.verification_of(prospect, recipient)})
        # The text the person approved, kept as its own snapshot (a later edit sends the card back to review and
        # needs a new approval, so this is the text that will be sent unless it is approved again).
        from .learning import snapshots as lifecycle
        lifecycle.capture(conn, item_id, lifecycle.APPROVED, source="approve", actor="user",
                          detail={"recipient": recipient})
        return {"status": "ok"}
    finally:
        conn.close()


@app.post("/items/{item_id}/schedule")
def schedule_item(item_id: str, req: ScheduleRequest) -> dict[str, Any]:
    """Set (or clear, with scheduled_at=null) when this approved email is sent automatically."""
    when = _schedule_time(req.scheduled_at)
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if not item:
            raise HTTPException(404, f"{item_id} not found")
        if when and item.stage != "pending":
            raise HTTPException(409, "approve this email before scheduling it")
        db.update_item_fields(conn, item_id, scheduled_at=when)
        if when:
            scheduled_send.arm(conn, item_id, when)
        return {"status": "ok", "sender_checked_at": scheduled_send.last_checked(conn)}
    finally:
        conn.close()


@app.delete("/items/{item_id}")
def delete_item(item_id: str) -> dict[str, str]:
    """Remove a single prospect from its campaign. The campaign and the
    cached prospect row are untouched."""
    conn = db.connect()
    try:
        if not db.get_item(conn, item_id):
            raise HTTPException(404, f"{item_id} not found")
        db.delete_item(conn, item_id)
        return {"status": "ok"}
    finally:
        conn.close()


@app.post("/items/{item_id}/stage")
def set_item_stage(item_id: str, req: SetStageRequest) -> dict[str, str]:
    """Manually advance (or re-open) an item past 'sent', as a person.

    The Outreach Agent never calls this itself -- pending/sent/failed are the
    only stages it sets (see pipeline.send_campaign). waiting/replied/booked/
    not_interested belong to the Conversation Agent when it is switched on
    for the campaign (see conversation/engine.py), and to a person otherwise.

    This route stays available either way, deliberately: dragging a card by
    hand is exactly how you drive the pipeline with the agent switched off,
    and an `actor="user"` move is always allowed to override the agent's --
    including moving a card OUT of not_interested or bounced (e.g. a
    misclassified rejection, or a bounce fixed by correcting the address)
    since this route is not bound by CONVERSATION_TRANSITIONS, only the
    Conversation Agent's own automated moves are."""
    if req.stage not in ("waiting", "replied", "booked", "not_interested", "bounced"):
        raise HTTPException(400, "only waiting/replied/booked/not_interested/bounced can be set via this route")
    conn = db.connect()
    try:
        db.set_stage(conn, item_id, req.stage, actor="user")
        return {"status": "ok"}
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# job status + progress streaming
# ----------------------------------------------------------------------------

@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict[str, Any]:
    job = _JOBS.get(job_id)
    if job:
        return job.snapshot()
    conn = db.connect()
    try:
        row = jobs.get(conn, job_id)
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, "job not found")
    return {"job_id": row["job_id"], "kind": row["kind"], "campaign_id": row.get("campaign_id"),
            "status": row["status"], "done": row.get("done", 0), "total": row.get("total", 0),
            "current_domain": row.get("current_domain"), "result": row.get("result"),
            "error": row.get("error")}


@app.websocket("/jobs/{job_id}/ws")
async def job_progress_ws(websocket: WebSocket, job_id: str) -> None:
    await websocket.accept()
    job = _JOBS.get(job_id)
    if not job:
        conn = db.connect()
        try:
            row = jobs.get(conn, job_id)
        finally:
            conn.close()
        if not row:
            await websocket.close(code=4404)
            return
        while True:
            snap = await asyncio.to_thread(job_status, job_id)
            await websocket.send_text(json.dumps(snap))
            if snap["status"] in ("done", "error"):
                return
            await asyncio.sleep(3)

    queue: asyncio.Queue = asyncio.Queue()
    job.subscribers.append(queue)

    try:
        await websocket.send_text(json.dumps(job.snapshot()))
        while True:
            snap = await queue.get()
            await websocket.send_text(json.dumps(snap))
            if snap["status"] in ("done", "error"):
                break
    except WebSocketDisconnect:
        pass
    finally:
        if queue in job.subscribers:
            job.subscribers.remove(queue)
