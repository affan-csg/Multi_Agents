"""The research funnel: companies -> detect ATS -> fetch reqs -> score.

Takes the companies discovery found (see discover.py) and researches each one.
Stages are idempotent. Company status is the checkpoint: a re-run skips
detection for anything already resolved, and the HTTP cache makes re-fetching
free. Kill it mid-run and restart without losing work.

Job discovery is a fallback chain, not a single ATS lookup -- see
jobs_discovery.py's module docstring for the full ATS -> careers_page ->
web_search -> UNKNOWN chain and why an unsupported/undetectable ATS must
never collapse into "zero jobs". `no_ats` (below) now means specifically
"no ATS board found"; it does NOT mean "no job signal" any more -- a company
in that bucket may still have postings from careers_page/web_search, and
even a company where every method failed gets `hiring_signal="unknown"`,
not a confirmed zero.

Every company that reaches scoring gets a score row for this run, whether or
not any job signal was found -- postings-driven dimensions (hiring need,
fill pain, buying signals, delivery fit) simply score as unavailable and get
rescaled out, same treatment scoring.py already gives any other missing
input (see scoring.py's module docstring). A company still ends up in the
pipeline/Companies tab even with a thin, low-tier score, rather than
silently vanishing before a score row is ever written.

Statuses:
  discovered  -- found by discovery, nothing researched yet
  no_ats      -- no ATS board found AND every fallback method also failed
                 (hiring_signal="unknown"; still scored)
  ats_found   -- confirmed job postings exist, from ANY source (ats,
                 careers_page, or web_search -- see company.job_source for
                 which); the name predates the fallback chain but the status
                 itself has always just meant "this company has reqs"
  no_reqs     -- a job source was read (ATS or careers page) but had zero
                 open reqs, OR no ATS was found but a fallback method still
                 ran to completion with nothing (still scored either way)
  suppressed  -- on the suppression list
  disqualified-- failed a hard filter (size/geo/competitor -- not "no reqs")
  scored      -- has a score row for this run
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from . import ats, consistency, db, delivery, js_render, leadership_check, page_confirmation, research_jobs, run_report, snapshots
from .config import Config
from .db import SupabaseConn
from .http import Fetcher
from . import job_intelligence
from .job_search import Searcher
from .jobs_discovery import LEDGER_KEY, discover_jobs
from .models import Company, JobPosting, ScoreResult
from .research_assessment_generation import refresh_company_assessment_safely
from .scoring import evaluate


@dataclass
class Stats:
    companies: int = 0
    suppressed: int = 0
    ats_found: int = 0
    no_ats: int = 0
    # Companies a restart skipped whose "no board detected" fact was never saved (scored before
    # that record existed). When any, the run's no-ATS figure is unknown, not the count above.
    no_ats_unavailable: int = 0
    no_reqs: int = 0
    reqs_fetched: int = 0        # every posting stored: verified openings and unverified leads
    reqs_verified: int = 0       # of those, openings confirmed current (the ones scoring counts)
    reqs_unverified: int = 0     # of those, leads no employer source confirmed (kept, never counted)
    disqualified: int = 0
    failed: int = 0
    company_outcomes: list[dict[str, object]] = field(default_factory=list)
    scored: int = 0
    tiers: dict[str, int] = field(default_factory=lambda: {"A": 0, "B": 0, "C": 0, "D": 0})
    dq_reasons: dict[str, int] = field(default_factory=dict)
    detected_by: dict[str, int] = field(default_factory=dict)
    providers: dict[str, int] = field(default_factory=dict)
    # Job discovery fallback usage -- how many companies landed on each
    # method, and how many ended up with no confirmed signal at all. See
    # jobs_discovery.py's chain; surfaced in the run summary so a run
    # leaning heavily on fallback methods (or UNKNOWN) is visible, not
    # silently indistinguishable from one where ATS coverage was strong.
    job_discovery_methods: dict[str, int] = field(default_factory=dict)
    hiring_signal_unknown: int = 0
    # How each company's job discovery concluded (jobs_discovery.OUTCOMES): verified
    # through which source, no opening found, sources inaccessible, or an error.
    job_discovery_outcomes: dict[str, int] = field(default_factory=dict)
    # Scores saved although their snapshot lineage could not be recorded. They
    # are never qualified or handed to Outreach (see snapshots.lineage_missing).
    lineage_missing: int = 0
    # The second reading for leaders when it waits for the tier (leadership_check): how many were
    # made, left out for a Tier D company, or failed. Empty when it is made during research.
    leadership_checks: dict[str, int] = field(default_factory=dict)

    @property
    def no_ats_reported(self) -> Optional[int]:
        """The run's "no ATS board detected" count, or None when part of it cannot be known.
        Never a partial count presented as the whole."""
        return None if self.no_ats_unavailable else self.no_ats


def _accepted_kwargs(func: Callable, **wanted: object) -> dict[str, object]:
    """The keyword arguments ``func`` takes: a stand-in for job discovery written
    before these existed still works."""
    parameters = inspect.signature(func).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return wanted
    return {key: value for key, value in wanted.items() if key in parameters}


def _discovery_detail(job_result: object) -> dict[str, object]:
    """How job discovery concluded, when it says (a stand-in result may not)."""
    outcome = getattr(job_result, "outcome", None)
    if not outcome:
        return {}
    return {"job_discovery_outcome": outcome, "unverified_postings": getattr(job_result, "unverified", 0)}


def _restore_job_ledger(conn: SupabaseConn, company: Company) -> None:
    """Bring back this company's job-discovery ledger from the database when the
    company object in hand predates it (a resumed job restores the company from
    its research checkpoint, which does not hold what job discovery has saved)."""
    if LEDGER_KEY in (company.research_outcomes or {}):
        return
    try:
        rows = conn.select("companies", domain=f"eq.{company.domain}", select="research_outcomes", limit=1)
    except Exception:
        return
    saved = ((rows[0].get("research_outcomes") or {}) if rows else {}).get(LEDGER_KEY)
    if isinstance(saved, dict):
        company.research_outcomes = {**(company.research_outcomes or {}), LEDGER_KEY: saved}


def label_postings(cfg: Config, postings: list[JobPosting]) -> None:
    """Practice areas and delivery fit, as scoring reads them."""
    for p in postings:
        # The department gives a vague title a second chance, and every
        # match is kept so practice overlap is not thrown away.
        keys = cfg.classify(p.title, p.department or "")
        p.practice_area = keys[0] if keys else None
        p.practice_areas = keys
        p.raw = {**(p.raw or {}), "practice_areas": keys}
        p.delivery_fit = delivery.classify(p.title, p.description, p.location or "")


# A company that was being worked on when the worker died may be what killed it. The job remembers how often that was:
# such companies go last, then one at a time, so that only the one at fault is met again, and at last it is left out.
ATTEMPTS_KEY = "pipeline:attempts"
ALONE_AFTER = 2
GIVE_UP_AFTER = 4


# What a company is called until its result is saved: as it is found, then what job discovery ended in.
UNFINISHED_STATUSES = ("discovered", "no_ats", "no_reqs", "ats_found")


def _scored_in_full(conn: SupabaseConn, run_id: str) -> set[str]:
    """Companies an earlier segment of this run finished. The score is saved first and the company's status (scored or
    disqualified) right after: a worker that died between the two left a company that is scored again, free of charge,
    so that a disqualified one is never taken for an ordinary one."""
    scored = sorted({row["domain"] for row in conn.select("scores", run_id=f"eq.{run_id}", select="domain")})
    half: set[str] = set()
    try:
        for i in range(0, len(scored), 100):
            half |= {row["domain"] for row in conn.select(
                "companies", domain=f"in.({','.join(scored[i:i + 100])})", select="domain,status",
                status=f"in.({','.join(UNFINISHED_STATUSES)})") if row.get("status") in UNFINISHED_STATUSES}
    except db.SupabaseError as exc:
        print(f"  [WARN] could not read how far the scored companies got: {exc}")
    return set(scored) - half


class _Attempts:
    """Companies started and not finished, by how often, in the job's checkpoints (nothing without a job)."""

    def __init__(self, load: Optional[Callable], save: Optional[Callable]) -> None:
        self._save = save
        kept = (load(ATTEMPTS_KEY) if load and save else None) or {}
        found = (kept.get("payload") or {}).get("unfinished")
        self.unfinished: dict[str, int] = dict(found) if isinstance(found, dict) else {}

    def of(self, domain: str) -> int:
        return int(self.unfinished.get(domain) or 0)

    def start(self, domain: str) -> None:
        self.unfinished[domain] = self.of(domain) + 1
        self._store()

    def finish(self, domain: str) -> None:
        self.unfinished.pop(domain, None)       # written with the next start, or by `close`

    def close(self) -> None:
        self._store("done")

    def _store(self, status: str = "started") -> None:
        if not self._save:
            return
        try:
            self._save(ATTEMPTS_KEY, status, {"unfinished": dict(self.unfinished)})
        except Exception as exc:        # a note for a later worker; never a reason to fail a company or the run
            print(f"  [WARN] could not save which companies are unfinished: {type(exc).__name__}: {exc}")


def better_with_other_headcount(cfg: Config, company: Company, postings: list[JobPosting], now: datetime,
                                result: ScoreResult) -> dict[str, object]:
    """For the run's record only: the better tier a disputed headcount would give, so that a prospect lost to one
    of two published figures is seen. The score, the tier and the selection are what the stored value gives."""
    if company.employee_count is None or consistency.HEADCOUNTS_KEY not in (company.research_outcomes or {}):
        return {}
    best, found = result.tier, {}
    for figure in consistency.headcount_conflict(company) or ():
        other = company.model_copy(update={
            "employee_count": company.employee_count.model_copy(update={"value": figure["low"]})})
        tier = evaluate(cfg, other, postings, now).tier
        if tier < best:
            best, found = tier, {"tier_if_other_headcount": {
                "tier": tier, "headcount": figure["text"], "source_url": figure.get("source_url")}}
    if found:
        print(f"  [NOTE] {company.domain}: sources disagree about headcount; Tier {result.tier} as stored, "
              f"Tier {best} with the other figure")
    return found


def _research_is_incomplete(company: Company) -> bool:
    """Research that ended with nothing verified or reported."""
    summary = company.research_outcomes.get("_summary") or {}
    counts = summary.get("counts") or {}
    verified = counts.get("verified", -1)
    if verified == 0:
        # Values the model reported with a source URL are research, not an absence of it.
        verified = counts.get("model_reported", 0)
    return summary.get("status", "") in {"research_incomplete", "needs_review", "partial"} and verified == 0


def _keep_reading(conn: SupabaseConn, company: Company, before: dict, load: Optional[Callable],
                  save: Optional[Callable]) -> None:
    """Save what a paid reading added the moment it is made, where a restart will read this company from: its research
    checkpoint, else its stored record. (On 2027-01-02 six restarts bought one company's reading again.) Only what the
    reading changed is written, so that what job discovery has put on the company is found anew, as always."""
    key = f"enrich:{company.domain}"
    kept = load(key) if load and save else None
    payload = (kept or {}).get("payload") or {}
    if not kept or not save or not isinstance(payload.get("company"), dict):
        db.upsert_company(conn, company)
        conn.commit()
        return
    after = company.model_dump(mode="json")
    saved = {**payload["company"], **{k: v for k, v in after.items() if k != "research_outcomes" and v != before.get(k)}}
    was, now = before.get("research_outcomes") or {}, after.get("research_outcomes") or {}
    outcomes = {k: v for k, v in (saved.get("research_outcomes") or {}).items() if k in now or k not in was}
    saved["research_outcomes"] = {**outcomes, **{k: v for k, v in now.items() if v != was.get(k)}}
    if not save(key, kept["status"], {**payload, "company": saved}):
        raise asyncio.CancelledError("Research job ownership was lost")


async def _check_leaders(cfg: Config, company: Company, postings: list[JobPosting], now: datetime, run_id: str,
                         job_result: object, keep: Optional[Callable[[dict], None]] = None) -> dict[str, str]:
    """{"leadership_check": status} when this company's second reading for leaders was still to be decided.
    ``keep`` is called after a reading that was paid for, with the company as it was before."""
    if not leadership_check.record(company):
        return {}
    result = evaluate(cfg, company, postings, now)
    wanted, why = leadership_check.owed(
        result.tier, better_tier=bool(better_with_other_headcount(cfg, company, postings, now, result)),
        unverified=_research_is_incomplete(company), job_outcome=getattr(job_result, "outcome", None),
        signal=getattr(job_result, "hiring_signal", ""))
    before = company.model_dump(mode="json") if wanted and keep else {}
    status = await leadership_check.settle(company, run_id, wanted, why)
    if before and keep and status == leadership_check.DONE:
        keep(before)
    return {"leadership_check": status} if status else {}


async def _process_one(
    fetcher: Fetcher, conn: SupabaseConn, cfg: Config, company: Company,
    stats: Stats, now: datetime, run_id: str, force: bool,
    ensure_owned: Optional[Callable[[], None]] = None,
    reader: Optional[page_confirmation.PageReader] = None,
    searcher: Optional[Searcher] = None,
    leaders: bool = False,
    checkpoint_load: Optional[Callable[[str], Optional[dict]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict], bool]] = None,
) -> None:
    # A grounded search an interrupted run already paid for is reused, not repeated.
    _restore_job_ledger(conn, company)
    # --- stage 1: detect ATS (cheap, cached, highest precision) ---
    # Stored tokens are hints only: the source page and owner token are
    # revalidated on every run before any board postings are admitted. Addresses
    # research cited for this company's hiring are leads for it (Workday, UKG, ...).
    with ats.diagnostics.recording() as detection_log:
        ats_result: Optional[tuple] = await ats.detect_for_company(
            fetcher, company, lead_urls=research_jobs.lead_urls(company))
    if ensure_owned:
        ensure_owned()

    if not ats_result:
        stats.no_ats += 1

    # --- stages 2-4 of the fallback chain: careers_page -> web_search -> UNKNOWN.
    # discover_jobs() re-fetches ATS postings itself when ats_result is set, and
    # never lets one stage's failure abort the rest -- see jobs_discovery.py. ---
    def checkpoint(ledger: dict, _postings: list) -> None:
        """Keep the search answer (the one stage that costs a paid call) before it is checked."""
        if ensure_owned:
            ensure_owned()
        company.research_outcomes = {**(company.research_outcomes or {}), LEDGER_KEY: ledger}
        db.upsert_company(conn, company)
        conn.commit()

    # The same record continues through job discovery: the board scans of job pages and the board
    # reads it does are what finds (or fails to find) a board detection did not.
    with ats.diagnostics.recording(detection_log):
        job_result = await discover_jobs(
            fetcher, company, ats_result,
            **_accepted_kwargs(discover_jobs, searcher=searcher, run_id=run_id, checkpoint=checkpoint))
    if ensure_owned:
        ensure_owned()

    company.ats_provider = job_result.ats_provider
    company.ats_token = job_result.ats_token
    company.ats_detected_by = job_result.ats_detected_by
    company.careers_url = job_result.careers_url
    company.job_discovery_method = job_result.method
    company.job_source = job_result.source
    company.hiring_signal = job_result.hiring_signal
    company.job_discovery_notes = job_result.notes
    # What detection tried and saw, and any board seen but not confirmed (a label for a person to
    # read; it is not an ATS, is never counted and changes nothing recorded above).
    ats.diagnostics.attach(company, detection_log, ats_result=ats_result, ledger=getattr(job_result, "ledger", None))

    stats.job_discovery_methods[job_result.method] = stats.job_discovery_methods.get(job_result.method, 0) + 1
    outcome = getattr(job_result, "outcome", None)
    if outcome:
        stats.job_discovery_outcomes[outcome] = stats.job_discovery_outcomes.get(outcome, 0) + 1
    if job_result.hiring_signal == "unknown":
        stats.hiring_signal_unknown += 1

    postings = job_result.postings
    if job_result.method == "ats":
        stats.ats_found += 1
        stats.detected_by[company.ats_detected_by or "?"] = stats.detected_by.get(company.ats_detected_by or "?", 0) + 1
        stats.providers[company.ats_provider] = stats.providers.get(company.ats_provider, 0) + 1

    if postings:
        label_postings(cfg, postings)
        for p in postings:
            validation = p.raw.get("_csg_validation") or {}
            if validation:
                validation["run_id"] = run_id
                p.raw["_csg_validation"] = validation
        if ensure_owned:
            ensure_owned()
        db.upsert_postings(conn, postings)
        if job_result.method == "ats" and job_result.ats_provider:
            db.mark_delisted_postings(conn, company.domain, job_result.ats_provider,
                                      [p.external_id for p in postings])
        stats.reqs_fetched += len(postings)
    scoring_postings = [p for p in postings if db.is_validated_current_posting(p)]
    stats.reqs_verified += len(scoring_postings)
    stats.reqs_unverified += len(postings) - len(scoring_postings)
    # What the employer's own current postings state, without a provider call.
    outcomes = dict(company.research_outcomes or {})
    intelligence = job_intelligence.build(scoring_postings, db.utcnow())
    if intelligence:
        outcomes["_job_intelligence"] = intelligence
    else:
        outcomes.pop("_job_intelligence", None)
    company.research_outcomes = outcomes
    job_data_reason = None
    if not scoring_postings:
        if job_result.hiring_signal == "unknown":
            job_data_reason = "no_confirmed_job_signal"
        elif not postings:
            job_data_reason = "no_open_postings"
        else:
            job_data_reason = "no_validated_current_postings"

    if job_result.hiring_signal == "unknown":
        company.status = "no_ats" if not ats_result else "no_reqs"
    elif not postings:
        company.status = "no_reqs"
        stats.no_reqs += 1
    else:
        company.status = "ats_found"

    # Who leads the company is no scoring input, so the tier can be read before the second reading for
    # leaders is bought, or left out for Tier D (leadership_check; nothing is owed unless it was held back).
    checked = await _check_leaders(
        cfg, company, scoring_postings, now, run_id, job_result,
        keep=lambda before: _keep_reading(conn, company, before, checkpoint_load, checkpoint_save)) if leaders else {}
    for status in checked.values():
        stats.leadership_checks[status] = stats.leadership_checks.get(status, 0) + 1
    if checked and ensure_owned:
        ensure_owned()

    # What the pages cited by high-value claims actually say, recorded before
    # the research is saved and snapshotted. It annotates; scoring is unchanged.
    if reader is not None:
        await page_confirmation.confirm_safely(company, reader, postings=scoring_postings)

    if ensure_owned:
        ensure_owned()
    db.upsert_company(conn, company)
    if ats_result is None and not company.ats_provider:
        conn.update("companies", {
            "ats_provider": None, "ats_token": None, "ats_detected_by": None,
        }, domain=f"eq.{company.domain}")
    conn.commit()

    refresh_company_assessment_safely(conn, company.domain, run_id)
    if ensure_owned:
        ensure_owned()
    # Re-read so first_seen (our own age fallback) is populated.
    # --- stages 3+4: filter and score ---
    research_is_incomplete = _research_is_incomplete(company)
    # Snapshot exactly what scoring is about to receive.
    snapshot, lineage_error = None, None
    try:
        snapshot = snapshots.capture(
            conn, company, postings, reason="scoring", run_id=run_id, as_of=now,
        )
    except snapshots.LineageError as exc:
        lineage_error = str(exc)
    result: ScoreResult = evaluate(cfg, company, scoring_postings, now)
    if research_is_incomplete:
        result.metrics["research_incomplete"] = True
    if ensure_owned:
        ensure_owned()
    lineage = snapshots.save_pipeline_score(
        conn, run_id, result, snapshot, scoring_postings, cfg,
        as_of=now, capture_error=lineage_error,
    )
    unrecorded: dict[str, object] = better_with_other_headcount(cfg, company, scoring_postings, now, result)
    if lineage == snapshots.MISSING:
        stats.lineage_missing += 1
        unrecorded["lineage"] = snapshots.MISSING

    if result.disqualified:
        company.status = "disqualified"
        company.dq_reason = result.dq_reason
        db.upsert_company(conn, company)
        stats.disqualified += 1
        key = (result.dq_reason or "").split("(")[0].strip()
        stats.dq_reasons[key] = stats.dq_reasons.get(key, 0) + 1
        stats.company_outcomes.append({
            "domain": company.domain,
            "outcome": "disqualified",
            "reason": result.dq_reason or "icp_disqualification",
            "job_data_available": bool(scoring_postings),
            "job_data_reason": job_data_reason,
            "job_discovery_method": job_result.method,
            "hiring_signal": job_result.hiring_signal,
            "posting_count": len(scoring_postings),
            **_discovery_detail(job_result),
            **checked,
            **unrecorded,
        })
    else:
        company.status = "scored"
        db.upsert_company(conn, company)
        stats.scored += 1
        stats.tiers[result.tier] += 1
        scored_outcome: dict[str, object] = {
            "domain": company.domain,
            "outcome": "scored",
            "reason": "score_created",
            "job_data_available": bool(scoring_postings),
            "job_data_reason": job_data_reason,
            "job_discovery_method": job_result.method,
            "hiring_signal": job_result.hiring_signal,
            "posting_count": len(scoring_postings),
            **_discovery_detail(job_result),
            **checked,
        }
        if research_is_incomplete:
            scored_outcome["research_incomplete"] = True
        scored_outcome.update(unrecorded)
        stats.company_outcomes.append(scored_outcome)

    # Contact discovery deliberately does NOT run here. Hunter's free tier is a
    # hard 25 domain searches per MONTH, and this function runs concurrently
    # under asyncio.gather -- calling it per company would fire parallel
    # requests with no shared quota accounting and could burn a month of quota
    # in one run. It is a separate, serial, quota-aware stage:
    # contacts.discover_run(), invoked by `csg contacts` / the /contacts route.

    if ensure_owned:
        ensure_owned()
    conn.commit()


async def run(
    cfg: Config,
    companies: list[Company],
    conn: SupabaseConn,
    run_id: str,
    limit: Optional[int] = None,
    force: bool = False,
    use_cache: bool = True,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    label: Optional[str] = None,
    skip_scored: bool = False,
    ensure_owned: Optional[Callable[[], None]] = None,
    job_searcher: Optional[Searcher] = None,
    leaders: bool = False,
    checkpoint_load: Optional[Callable[[str], Optional[dict]]] = None,
    checkpoint_save: Optional[Callable[[str, str, dict], bool]] = None,
) -> Stats:
    """``leaders`` lets the second reading for leaders that research held back be made here
    (``leadership_check``, a paid request). ``job_searcher`` is the grounded-search source of last resort for job
    discovery (see job_search). Only the discovery entry points pass one: a caller
    that does not gets every other source and never a model call."""
    if ensure_owned:
        ensure_owned()
    if limit:
        companies = companies[:limit]

    stats = Stats(companies=len(companies))
    suppressed = db.load_suppression(conn)
    already_scored = _scored_in_full(conn, run_id) if skip_scored else set()
    now = db.utcnow()
    h = cfg.http

    db.start_run(conn, run_id, cfg.raw.get("profile", "default"), len(companies), label=label)

    work = []
    scored_before: list[str] = []
    for c in companies:
        if ensure_owned:
            ensure_owned()
        if c.domain in already_scored:
            scored_before.append(c.domain)
            stats.company_outcomes.append({
                "domain": c.domain,
                "outcome": "skipped",
                "reason": "already_scored_in_this_run",
            })
            continue
        # The first save of a company replaces its stored research outcomes: bring back what job
        # discovery saved (a paid search answer) before that save, not after it.
        _restore_job_ledger(conn, c)
        if c.domain in suppressed:
            c.status = "suppressed"
            db.upsert_company(conn, c)
            stats.suppressed += 1
            stats.company_outcomes.append({
                "domain": c.domain,
                "outcome": "skipped",
                "reason": "suppressed",
            })
            continue
        db.upsert_company(conn, c)
        work.append(c)
    if ensure_owned:
        ensure_owned()
    conn.commit()

    confirming = (cfg.raw.get("page_confirmation") or {}).get("enabled", True)
    async with js_render.session(), page_confirmation.PageReader() as pages, Fetcher(
        user_agent=h["user_agent"],
        per_host_delay=float(h["per_host_delay_seconds"]),
        timeout=float(h["timeout_seconds"]),
        cache_ttl_hours=float(h["cache_ttl_hours"]),
        max_concurrency=int(h["max_concurrency"]),
        use_cache=use_cache,
    ) as fetcher:
        sem = asyncio.Semaphore(int(h["max_concurrency"]))
        done = 0
        attempts = _Attempts(checkpoint_load, checkpoint_save)
        work.sort(key=lambda c: attempts.of(c.domain))      # stable: the usual order, unfinished ones last

        async def guarded(c: Company) -> None:
            nonlocal done
            async with sem:
                tried = attempts.of(c.domain)
                try:
                    if tried >= GIVE_UP_AFTER:
                        raise RuntimeError(f"the worker stopped {tried} times while reading this company")
                    attempts.start(c.domain)
                    await _process_one(
                        fetcher, conn, cfg, c, stats, now, run_id, force,
                        ensure_owned=ensure_owned, reader=pages if confirming else None,
                        searcher=job_searcher, leaders=leaders,
                        checkpoint_load=checkpoint_load, checkpoint_save=checkpoint_save,
                    )
                except snapshots.LineageError as exc:
                    # The earlier score and company status are left in place.
                    if ensure_owned:
                        ensure_owned()
                    stats.failed += 1
                    stats.company_outcomes.append({
                        "domain": c.domain,
                        "outcome": "failed",
                        "reason": "lineage_unavailable",
                        "error": str(exc)[:1000],
                    })
                    conn.commit()
                except Exception as exc:  # keep one bad domain from killing the run
                    if ensure_owned:
                        ensure_owned()
                    error_detail = f"{type(exc).__name__}: {exc}"
                    db.set_status(conn, c.domain, "error", error_detail)
                    stats.failed += 1
                    stats.company_outcomes.append({
                        "domain": c.domain,
                        "outcome": "failed",
                        "reason": "pipeline_error",
                        "error": error_detail[:1000],
                    })
                    conn.commit()
                attempts.finish(c.domain)
                done += 1
                if on_progress:
                    on_progress(done, len(work), c.domain)

        await asyncio.gather(*(guarded(c) for c in work if attempts.of(c.domain) < ALONE_AFTER))
        for c in [c for c in work if attempts.of(c.domain) >= ALONE_AFTER]:
            await guarded(c)
        attempts.close()

    # A restart skips what an earlier segment of this run already scored. The run's counters are
    # about the whole run, so what those companies contributed is read back from what they saved.
    if scored_before:
        run_report.recover_prior_results(conn, run_id, scored_before, stats)

    incomplete = sum(
        1 for o in stats.company_outcomes
        if o.get("outcome") == "scored"
        and (o.get("research_incomplete") or False)
    )
    if stats.failed and stats.failed == len(work):
        outcome = "failed"
    elif stats.failed or incomplete or stats.lineage_missing:
        outcome = "completed_with_gaps"
    else:
        outcome = "completed"
    notes_parts = [
        f"outcome={outcome}",
        f"scored={stats.scored}",
        f"failed={stats.failed}",
        f"research_incomplete={incomplete}",
        f"lineage_missing={stats.lineage_missing}",
        f"cache hits={fetcher.stats['hits']} misses={fetcher.stats['misses']}",
    ]
    db.finish_run(conn, run_id, notes="; ".join(notes_parts))
    return stats
