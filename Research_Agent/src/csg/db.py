"""Supabase (Postgres via PostgREST) persistence. Repository functions only --
no business logic. Nothing else in the codebase touches SQL/REST directly;
callers only ever import this module's functions.

Originally SQLite, migrated to Supabase so the data is reachable from a
browser/phone/other machine instead of being a single local file. schema.sql
is the schema actually running on the Supabase project this connects to --
run it once in the Supabase SQL Editor before pointing the app at a new
project.

`connect()` returns a `SupabaseConn` -- a thin httpx wrapper, not a real
DB connection. `commit()`/`close()` are no-ops kept only so callers written
against the old sqlite3.Connection interface (pipeline.py, qualify.py, ...)
did not need to change: PostgREST has no client-side transaction or
connection-lifetime concept, every request is already atomic and stateless.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import httpx
from dotenv import load_dotenv

from . import db_usage, geo_scope, live_guard, recipients
from .config import PROJECT_ROOT
from .dedupe import normalize_domain
from .diagnostics import log_event
from .models import Company, JobPosting, ScoreResult
from .normalization import normalize_company_type_row
from .posting_validation import identity_key, is_current_validated_posting, merge_listing_entries
from .research_assessment import CompanyResearchAssessment

load_dotenv(PROJECT_ROOT / ".env")  # config.py also does this; safe/idempotent, and this
                                     # module must not depend on import order to see .env


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _parse(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


class SupabaseError(RuntimeError):
    pass


def _supabase_headers(api_key: str) -> dict[str, str]:
    """Supabase's new secret/publishable keys are not JWTs.

    Legacy `service_role` / `anon` keys are bearer-token JWTs, but the modern
    `sb_secret_...` / `sb_publishable_...` keys must only be sent on the
    `apikey` header. Sending them as `Authorization: Bearer` causes the 401s
    now seen against newer projects.
    """
    headers: dict[str, str] = {
        "apikey": api_key,
        "Content-Type": "application/json",
    }
    if not api_key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


# What `update_returning` reports a matched row by. A job row can carry a run's whole result.
_KEY_COLUMN = {"agent_jobs": "job_id"}


class SupabaseConn:
    """Thin PostgREST client. One instance per `connect()` call; safe to
    reuse across the lifetime of a CLI command the way the old
    sqlite3.Connection was."""

    def __init__(self, url: str, service_key: str) -> None:
        self.base = url.rstrip("/") + "/rest/v1"
        self._client = httpx.Client(
            base_url=self.base,
            headers=_supabase_headers(service_key),
            timeout=30.0,
            # Only a connection that could not be opened is tried again: nothing was sent, so nothing is written twice.
            transport=httpx.HTTPTransport(retries=2),
            event_hooks={"request": [live_guard.refuse_in_tests]},
        )

    def commit(self) -> None:
        pass  # every PostgREST request is already committed; kept for interface compatibility

    def close(self) -> None:
        self._client.close()

    # -- low-level helpers --------------------------------------------------
    def _check(self, r: httpx.Response) -> httpx.Response:
        db_usage.observe(r)
        if r.status_code >= 400:
            raise SupabaseError(f"{r.request.method} {r.request.url} -> {r.status_code}: {r.text}")
        return r

    def select(self, table: str, **params: Any) -> list[dict[str, Any]]:
        r = self._check(self._client.get(f"/{table}", params=params))
        return r.json()

    def upsert(self, table: str, rows: list[dict[str, Any]], on_conflict: str) -> None:
        """Insert or merge. The stored rows are not sent back: a company is tens of KB and no caller reads them."""
        if not rows:
            return
        self._check(self._client.post(
            f"/{table}",
            params={"on_conflict": on_conflict},
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            json=rows,
        ))

    def insert_if_absent(self, table: str, rows: list[dict[str, Any]], on_conflict: str) -> list[dict[str, Any]]:
        """Atomic insert-or-skip (ON CONFLICT DO NOTHING). Returns ONLY the
        rows this call actually inserted -- an empty list means another writer
        already owned the key. This is the race-safe "claim"."""
        if not rows:
            return []
        r = self._check(self._client.post(
            f"/{table}",
            params={"on_conflict": on_conflict},
            headers={"Prefer": "resolution=ignore-duplicates,return=representation"},
            json=rows,
        ))
        return r.json()

    def update(self, table: str, data: dict[str, Any], **filters: Any) -> None:
        self._check(self._client.patch(
            f"/{table}", params=filters, headers={"Prefer": "return=minimal"}, json=data))

    def update_returning(self, table: str, data: dict[str, Any], **filters: Any) -> list[dict[str, Any]]:
        """A conditional PATCH that reports WHICH rows it matched (none = the condition did not hold). For the tables
        in `_KEY_COLUMN` each row comes back as its key only, which is all a claim or a lease needs to know."""
        key = _KEY_COLUMN.get(table)
        r = self._check(self._client.patch(
            f"/{table}", params={**filters, "select": key} if key else filters,
            headers={"Prefer": "return=representation"}, json=data,
        ))
        return r.json() if r.content else []

    def rpc(self, function: str, payload: dict[str, Any]) -> Any:
        r = self._check(self._client.post(f"/rpc/{function}", json=payload))
        return r.json() if r.content else None

    def delete(self, table: str, **filters: Any) -> None:
        self._check(self._client.delete(f"/{table}", params=filters))


def connect(url: Optional[str] = None, service_key: Optional[str] = None) -> SupabaseConn:
    url = url or os.environ.get("RESEARCH_SUPABASE_URL")
    service_key = service_key or os.environ.get("RESEARCH_SUPABASE_SERVICE_KEY")
    if not url or not service_key:
        raise SupabaseError(
            "RESEARCH_SUPABASE_URL and RESEARCH_SUPABASE_SERVICE_KEY must be set in .env (see .env.example)."
        )
    return SupabaseConn(url, service_key)


# --- paged reads ---------------------------------------------------------------

# PostgREST answers one request with at most the project's `db-max-rows` rows
# (1000 by default), silently truncating anything larger. The real cap is not
# visible from here, so nothing below depends on it.
SELECT_PAGE_SIZE = 1000


def select_all(conn: Any, table: str, *, key: str, select: str = "*",
               page_size: int = SELECT_PAGE_SIZE, **filters: Any) -> list[dict[str, Any]]:
    """Every row of `table` matching `filters`, read a page at a time.

    Keyset paging on `key` (`order=key.asc`, then `key=gt.<last value>`), so rows
    inserted or deleted while the scan runs can neither be skipped nor repeated
    -- offset paging cannot promise that. The scan ends only on an EMPTY page,
    never on a short one: a short page can just mean the server's row cap is
    lower than `page_size`, and stopping there would silently drop the rest.

    `key` must be a column of `select`, must not already be filtered (the cursor
    needs it), and should be unique among the matching rows. With a non-unique
    key, rows that share the last value of a page can be skipped, which is
    harmless when the caller only wants the set of key values.
    """
    if key in filters:
        raise ValueError(f"select_all cannot page on {key!r}: it is already filtered")
    if select != "*" and key not in [c.strip() for c in select.split(",")]:
        raise ValueError(f"select_all needs the paging key {key!r} in select={select!r}")
    rows: list[dict[str, Any]] = []
    last: Any = None
    while True:
        params: dict[str, Any] = {**filters, "select": select, "order": f"{key}.asc", "limit": page_size}
        if last is not None:
            params[key] = f"gt.{last}"
        page = conn.select(table, **params)
        if not page:
            return rows
        rows.extend(page)
        following = page[-1].get(key)
        if following is None or following == last:
            raise SupabaseError(
                f"paged read of {table} stopped advancing at {key}={following!r}")
        last = following


# --- runs ------------------------------------------------------------------

def start_run(conn: SupabaseConn, run_id: str, profile: str, seed_count: int, label: Optional[str] = None) -> None:
    """Create or re-open a run row. On an existing run_id (resume), the
    original `started_at` and `label` are preserved rather than clobbered --
    a resume continues the same run, it does not start a new one."""
    existing = conn.select("runs", run_id=f"eq.{run_id}", limit=1)
    started_at = existing[0]["started_at"] if existing else _iso(utcnow())
    if existing and label is None:
        label = existing[0].get("label")
    conn.upsert("runs", [{
        "run_id": run_id, "started_at": started_at, "profile": profile, "seed_count": seed_count,
        "label": label, "finished_at": None,
    }], on_conflict="run_id")


def finish_run(conn: SupabaseConn, run_id: str, notes: str = "") -> None:
    conn.update("runs", {"finished_at": _iso(utcnow()), "notes": notes}, run_id=f"eq.{run_id}")


def rename_run(conn: SupabaseConn, run_id: str, label: str) -> None:
    conn.update("runs", {"label": label}, run_id=f"eq.{run_id}")


def _utc_naive(value: Optional[str]) -> Optional[datetime]:
    """An ISO timestamp as naive UTC, or None when it cannot be read."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


# A bounded batch for `in.(...)` lookups: keeps the request short and the answer
# well inside any server row cap.
_LOOKUP_CHUNK = 50
_ENRICH_CHECKPOINT_PREFIX = "enrich:"
# A job in one of these states can still claim, score or resume work for its run:
# `pending` has not started, `running` may be reclaimed by a worker even when its
# lease has lapsed, and `quota_blocked` is resumed later.
_ACTIVE_JOB_STATES = frozenset({"pending", "running", "quota_blocked"})


@dataclass
class RunDeletePlan:
    """What deleting one run would do to the companies it touched.

    `scored` and `unscored` are removed; `kept` maps every other domain the run
    touched to why it stays. Nothing here is a write.
    """
    run_id: str
    scored: list[str] = field(default_factory=list)
    unscored: list[str] = field(default_factory=list)
    kept: dict[str, str] = field(default_factory=dict)


class RunActiveError(RuntimeError):
    """Deleting a run was refused because one of its jobs can still do work.

    Raised before anything is written, so a refused delete changes nothing."""

    def __init__(self, run_id: str, states: list[str]):
        self.run_id = run_id
        self.states = states
        super().__init__(
            f"Research run {run_id} still has work in progress ({', '.join(states)}). "
            "Wait for it to finish, or cancel it, before deleting the run.")


def _active_job_states(conn: Any, run_id: str) -> list[str]:
    """The distinct active states among this run's jobs (empty: none is active)."""
    return sorted({j["status"] for j in select_all(
        conn, "agent_jobs", key="job_id", select="job_id,status", run_id=f"eq.{run_id}")
        if j.get("status") in _ACTIVE_JOB_STATES})


def _run_is_active(conn: Any, run_id: str) -> bool:
    return bool(_active_job_states(conn, run_id))


def _on_suppression_list(conn: Any, domain: str) -> bool:
    return bool(conn.select("suppression", domain=f"eq.{domain}", select="domain", limit=1))


def _touched_by_another_run(conn: Any, domain: str, run_id: str) -> bool:
    """True when a job of some OTHER run enriched this company and that run still
    matters.

    That run may hold research on it (it re-researched a company it did not
    create, or lost the race to create it), so it is not this run's alone. It
    still matters when it has a `runs` row, or when any of its jobs can still do
    work: a run in its enrichment stage has a job but no `runs` row yet. Jobs of
    a run that no longer exists and cannot resume are ignored: they stay behind
    after a delete."""
    holders = sorted({r["job_id"] for r in select_all(
        conn, "agent_job_checkpoints", key="job_id", select="job_id",
        checkpoint_key=f"eq.{_ENRICH_CHECKPOINT_PREFIX}{domain}")})
    others: set[str] = set()
    for i in range(0, len(holders), _LOOKUP_CHUNK):
        for job in conn.select("agent_jobs", job_id=f"in.({','.join(holders[i:i + _LOOKUP_CHUNK])})",
                               select="job_id,run_id,status"):
            if job.get("run_id") and job["run_id"] != run_id:
                if job.get("status") in _ACTIVE_JOB_STATES:
                    return True
                others.add(job["run_id"])
    ordered = sorted(others)
    return any(conn.select("runs", run_id=f"in.({','.join(ordered[i:i + _LOOKUP_CHUNK])})",
                           select="run_id", limit=1)
               for i in range(0, len(ordered), _LOOKUP_CHUNK))


def _scored_by_another_run(conn: Any, domain: str, run_id: str) -> bool:
    return any(r.get("run_id") != run_id
               for r in conn.select("scores", domain=f"eq.{domain}", select="run_id"))


def plan_run_delete(conn: Any, run_id: str) -> RunDeletePlan:
    """Decide, without writing, which companies go with this run.

    A company goes only when no other run owns its research:

    * **Scored by this run**: removed unless another run also scored it.
    * **Never scored** (the pipeline failed, was cancelled, or lost its lineage
      after the company row was claimed): removed only when this run is shown to
      have created it. All of these must hold:
        - an `enrich:<domain>` checkpoint on one of this run's jobs (a job's
          checkpoints are the only durable record of what an unscored company
          belongs to, so a run with no job, such as a command-line run, leaves
          its unscored companies alone);
        - a `first_seen` no earlier than this run's first job, so a company that
          existed before the run is never taken;
        - no score, qualification or qualification attempt in any run;
        - no other run that still exists has enriched it too, since that run may
          hold research on it;
        - the run has no job that can still do work (pending, running or
          quota-blocked): a company it has claimed but not yet scored is in flight,
          not abandoned.
    * **Suppression-listed** companies are never removed: the listing is a
      do-not-contact restriction and must outlive the run.

    Anything unclear keeps the company. Leaving an orphan is the smaller harm.
    """
    plan = RunDeletePlan(run_id=run_id)
    scored = sorted({r["domain"] for r in select_all(
        conn, "scores", key="domain", select="domain", run_id=f"eq.{run_id}")})
    suppressed = load_suppression(conn)

    for domain in scored:
        if _scored_by_another_run(conn, domain, run_id):
            plan.kept[domain] = "scored_by_another_run"
        elif domain in suppressed:
            plan.kept[domain] = "suppression_listed"
        else:
            plan.scored.append(domain)

    jobs = select_all(conn, "agent_jobs", key="job_id", select="job_id,created_at,status", run_id=f"eq.{run_id}")
    started = [_utc_naive(j.get("created_at")) for j in jobs]
    enriched: set[str] = set()
    for job in jobs:
        for row in select_all(conn, "agent_job_checkpoints", key="checkpoint_key",
                              select="checkpoint_key", job_id=f"eq.{job['job_id']}"):
            name = row.get("checkpoint_key") or ""
            if name.startswith(_ENRICH_CHECKPOINT_PREFIX):
                enriched.add(name[len(_ENRICH_CHECKPOINT_PREFIX):])
    unscored = sorted(enriched - set(scored))
    if not unscored:
        return plan
    if any(j.get("status") in _ACTIVE_JOB_STATES for j in jobs):
        for domain in unscored:
            plan.kept[domain] = "run_active"
        return plan
    if not jobs or any(moment is None for moment in started):
        for domain in unscored:
            plan.kept[domain] = "ownership_unclear"
        return plan
    first_job = min(m for m in started if m is not None)

    first_seen: dict[str, Optional[str]] = {}
    for i in range(0, len(unscored), _LOOKUP_CHUNK):
        chunk = unscored[i:i + _LOOKUP_CHUNK]
        for row in conn.select("companies", domain=f"in.({','.join(chunk)})", select="domain,first_seen"):
            first_seen[row["domain"]] = row.get("first_seen")

    for domain in unscored:
        if domain not in first_seen:
            continue  # no company record: nothing to remove
        seen = _utc_naive(first_seen[domain])
        if seen is None:
            plan.kept[domain] = "ownership_unclear"
        elif seen < first_job:
            plan.kept[domain] = "existed_before_run"
        elif conn.select("scores", domain=f"eq.{domain}", select="run_id", limit=1):
            plan.kept[domain] = "scored_by_another_run"
        elif (conn.select("qualifications", domain=f"eq.{domain}", select="run_id", limit=1)
              or conn.select("qualification_attempts", domain=f"eq.{domain}", select="run_id", limit=1)):
            plan.kept[domain] = "qualified_by_another_run"
        elif _touched_by_another_run(conn, domain, run_id):
            plan.kept[domain] = "touched_by_another_run"
        elif domain in suppressed:
            plan.kept[domain] = "suppression_listed"
        else:
            plan.unscored.append(domain)
    return plan


def delete_run(conn: SupabaseConn, run_id: str) -> int:
    """Delete a run and fully tear down everything that belongs to it alone.

    `plan_run_delete` decides which companies go with it (see there for the
    rules). Removing a company cascades (ON DELETE CASCADE, see schema.sql) to
    job_postings, discovery_sources, contacts, saved_companies, scores,
    qualifications, qualification_attempts, research assessments and
    run_company_matches. Anything else this run touched keeps its company row;
    only this run's own scores, qualifications and matches are removed.

    The research history tables (`research_*`, migration 017) have no foreign
    key to `companies` and are never touched.

    Order matters for a retry: companies first, the run's own rows next, the
    `runs` row last. A failure part-way leaves the run (and so the plan) intact.
    Each company is re-checked right before it is deleted, so a run that scored
    it, or a suppression added since the plan was made, still protects it.

    A run with a job that can still do work (pending, running or quota-blocked)
    is refused with `RunActiveError` before anything is read for deletion or
    written: such a run may still score, qualify or resume, so deleting it would
    take companies it is working on. The check is repeated once the plan is made,
    just before the first write, to cover a job queued in between.

    Returns the number of companies (and everything under them) fully removed.
    """
    active = _active_job_states(conn, run_id)
    if active:
        raise RunActiveError(run_id, active)
    plan = plan_run_delete(conn, run_id)
    active = _active_job_states(conn, run_id)
    if active:
        raise RunActiveError(run_id, active)
    removed_scored = removed_unscored = 0
    for domain in plan.scored:
        if _scored_by_another_run(conn, domain, run_id) or _on_suppression_list(conn, domain):
            continue
        conn.delete("companies", domain=f"eq.{domain}")
        removed_scored += 1
    # A job that started after the plan was made could be claiming these right now.
    unscored = [] if not plan.unscored or _run_is_active(conn, run_id) else plan.unscored
    for domain in unscored:
        if (conn.select("scores", domain=f"eq.{domain}", select="run_id", limit=1)
                or _on_suppression_list(conn, domain) or _touched_by_another_run(conn, domain, run_id)):
            continue
        conn.delete("companies", domain=f"eq.{domain}")
        removed_unscored += 1

    conn.delete("scores", run_id=f"eq.{run_id}")
    conn.delete("qualifications", run_id=f"eq.{run_id}")
    conn.delete("run_company_matches", run_id=f"eq.{run_id}")  # matches never keep a company alive
    conn.delete("runs", run_id=f"eq.{run_id}")
    log_event("run_deleted", run_id=run_id, removed_scored=removed_scored,
              removed_unscored=removed_unscored, kept=plan.kept)
    return removed_scored + removed_unscored


# --- deleting one company ------------------------------------------------------

# A job checkpoint that carries one company's research, saved replies or lookup state.
# `reply:<domain>:<stage>` is matched by prefix; the rest are exact keys.
_COMPANY_CHECKPOINT_KEYS = ("enrich:{}", "site:{}", "contacts:{}", "auto:contacts:{}")
_REPLY_CHECKPOINT_PREFIX = "reply:{}:"


class CompanyDeleteRefused(RuntimeError):
    """A company delete that was refused before anything was written."""


def _company_run_ids(conn: Any, domain: str, outcomes: Any) -> set[str]:
    """Every run that scored, matched or saved this company."""
    ids = set(run_claims(outcomes))
    for table in ("scores", "run_company_matches"):
        ids |= {r["run_id"] for r in conn.select(table, domain=f"eq.{domain}", select="run_id")}
    return ids


def _refuse_company_delete(conn: Any, domain: str, outcomes: Any) -> None:
    if _on_suppression_list(conn, domain):
        raise CompanyDeleteRefused(
            f"{domain} is on the do-not-contact (suppression) list, and deleting it would remove that "
            "restriction. Remove it from Settings > Suppression first if you really want it deleted.")
    active = select_all(conn, "agent_jobs", key="job_id", select="job_id,kind,run_id,status",
                        status=f"in.({','.join(sorted(_ACTIVE_JOB_STATES | {'reserving'}))})")
    if not active:
        return
    runs = _company_run_ids(conn, domain, outcomes)
    holders = {r["job_id"] for r in conn.select(
        "agent_job_checkpoints", checkpoint_key=f"eq.{_ENRICH_CHECKPOINT_PREFIX}{domain}", select="job_id")}
    for job in active:
        # A discovery in progress may hold this company as a match it has not saved yet, which
        # nothing stored says, so any running one blocks.
        searching = job.get("kind") == "discover" and job.get("status") == "running"
        if searching or job.get("run_id") in runs or job["job_id"] in holders:
            raise CompanyDeleteRefused(
                f"A research job is still in progress ({job.get('status')}) and could use {domain}. "
                "Wait for it to finish, or cancel it, then delete the company.")


def _also_claimed_by(conn: Any, domain: str) -> list[str]:
    """Other stored companies that have proven `domain` to be one of their own addresses."""
    try:
        rows = select_all(conn, "companies", key="domain", select="domain,identity:research_outcomes->_identity")
    except SupabaseError:
        rows = select_all(conn, "companies", key="domain", select="domain,research_outcomes")
    wanted = normalize_domain(domain)
    found = []
    for row in rows:
        identity = row.get("identity") or (row.get("research_outcomes") or {}).get("_identity")
        aliases = identity.get("aliases") if isinstance(identity, dict) else None
        if row["domain"] != domain and any(normalize_domain(a) == wanted for a in aliases or []
                                           if isinstance(a, str)):
            found.append(row["domain"])
    return sorted(found)


def find_stored_company(conn: Any, domain: str) -> Optional[dict[str, Any]]:
    """The stored `companies` row (domain, name, research_outcomes) for a domain or a URL spelling of it."""
    for candidate in dict.fromkeys((domain, normalize_domain(domain))):
        rows = conn.select("companies", domain=f"eq.{candidate}", select="domain,name,research_outcomes", limit=1)
        if rows:
            return rows[0]
    return None


# What a company delete removes, by table, for the confirmation a person reads first.
_PLAN_TABLES = (
    ("scores", "scores"), ("qualifications", "qualifications"), ("job_postings", "job_postings"),
    ("contacts", "contacts"), ("saved_companies", "saved_companies"),
)


def plan_company_delete(conn: Any, domain: str) -> Optional[dict[str, Any]]:
    """What `delete_company` would remove, counted, and whether it would refuse. Reads only.

    None when no such company is stored. `refusal` is the reason a delete would be refused right now
    (suppression list, unfinished job), or None."""
    stored = find_stored_company(conn, domain)
    if stored is None:
        return None
    domain = stored["domain"]
    counts = {label: len(conn.select(table, domain=f"eq.{domain}", select="domain"))
              for label, table in _PLAN_TABLES}
    try:
        _refuse_company_delete(conn, domain, stored.get("research_outcomes"))
        refusal = None
    except CompanyDeleteRefused as exc:
        refusal = str(exc)
    return {"domain": domain, "name": stored.get("name"), "refusal": refusal,
            "runs": len(_company_run_ids(conn, domain, stored.get("research_outcomes"))), **counts}


def check_company_deletable(conn: Any, domain: str) -> Optional[str]:
    """The stored domain when `delete_company` would go ahead; None when no such company is stored.
    Raises CompanyDeleteRefused (nothing written) for a suppression-listed company or unfinished work. The
    API runs this before it asks Outreach to forget the company, so a refusal changes nothing anywhere."""
    stored = find_stored_company(conn, domain)
    if stored is None:
        return None
    _refuse_company_delete(conn, stored["domain"], stored.get("research_outcomes"))
    return stored["domain"]


def delete_company(conn: SupabaseConn, domain: str) -> Optional[dict[str, Any]]:
    """Permanently delete one company and everything the research system keeps about it.

    Returns None when no such company is stored. Otherwise deletes:

    * the `companies` row, which cascades (ON DELETE CASCADE, see schema.sql) to job postings,
      discovery sources, scores, qualifications and their attempts, contacts, saved-list entry,
      run matches, research assessments and evidence;
    * the job checkpoints that hold this company's research, so no resume can reuse it.

    With the row gone, nothing de-duplicates against the domain, so a later run can discover and
    research it again.

    Kept: the append-only `research_*` history (migration 017; scores are copied into it by the
    018 trigger as they are deleted), a run's write-once `advancement` selection, job results and
    usage telemetry. This function never reaches Outreach: the API (`DELETE /companies/{domain}`) asks
    Outreach to forget the company first (`prospect_delete`), then calls this.

    Refused (`CompanyDeleteRefused`, nothing written) for a suppression-listed company, and while a
    job that could use the company is unfinished.

    Order matters for a retry: checkpoints first, the company row last, so a failure part-way
    leaves the company listed and deletable again.
    """
    stored = find_stored_company(conn, domain)
    if stored is None:
        return None
    domain, outcomes = stored["domain"], stored.get("research_outcomes")

    _refuse_company_delete(conn, domain, outcomes)
    also_claimed_by = _also_claimed_by(conn, domain)
    # Again just before the first write: a job or a suppression may have appeared meanwhile.
    _refuse_company_delete(conn, domain, outcomes)

    for key in _COMPANY_CHECKPOINT_KEYS:
        conn.delete("agent_job_checkpoints", checkpoint_key=f"eq.{key.format(domain)}")
    prefix = _REPLY_CHECKPOINT_PREFIX.format(domain).replace("_", r"\_")
    conn.delete("agent_job_checkpoints", checkpoint_key=f"like.{prefix}*")
    conn.delete("companies", domain=f"eq.{domain}")
    _PENDING_CLASSIFICATION_EVIDENCE.pop(domain, None)
    log_event("company_deleted", domain=domain, also_claimed_by=also_claimed_by)
    return {"domain": domain, "also_claimed_by": also_claimed_by}


# --- companies ---------------------------------------------------------------

_COALESCE_FIELDS = (
    "name", "website", "headquarters", "company_type", "business_category",
    "employee_count", "revenue", "funding",
    "classification_evidence", "research_evidence", "research_outcomes", "description", "region",
    "industry", "hq_state",
    "ats_provider", "ats_token", "ats_detected_by", "careers_url",
    "job_discovery_method", "job_source", "hiring_signal", "job_discovery_notes",
)

# Researched facts stored as JSONB provenance envelopes (value + source +
# confidence), not bare scalars -- see models.ProvenanceValue.
_PROVENANCE_FIELDS = (
    "website", "headquarters", "company_type", "business_category",
    "employee_count", "revenue", "funding",
)
_PENDING_CLASSIFICATION_EVIDENCE: dict[str, list[dict[str, Any]]] = {}
_EVIDENCE_DEFAULTS: dict[str, Any] = {
    "classification_evidence": [],
    "research_evidence": [],
    "research_outcomes": {},
}


def _empty_evidence_value(field: str) -> Any:
    return {} if field == "research_outcomes" else []


# PostgREST signals a genuinely absent column this way. Any other error that
# merely mentions a column name (a CHECK constraint on research_outcomes, for
# example) must never be treated as "column missing": doing that silently
# dropped the research ledger from an otherwise successful write.
_MISSING_COLUMN_MARKERS = ("pgrst204", "42703", "does not exist", "could not find the")


def _missing_column_from_error(
    exc: SupabaseError, candidates: tuple[str, ...],
) -> Optional[str]:
    text = str(exc).lower()
    if not any(marker in text for marker in _MISSING_COLUMN_MARKERS):
        return None
    return next((field for field in candidates if field.lower() in text), None)


def upsert_company(conn: SupabaseConn, c: Company) -> None:
    """Insert or update, preserving existing values for _COALESCE_FIELDS when
    the incoming value is None -- mirrors the SQLite version's
    `COALESCE(excluded.x, companies.x)` ON CONFLICT clause, which PostgREST's
    merge-duplicates (a full-row overwrite) does not do on its own."""
    now = _iso(utcnow())
    existing = get_company(conn, c.domain)
    existing_first_seen = None
    if existing is not None:
        prior = conn.select("companies", domain=f"eq.{c.domain}", select="first_seen", limit=1)
        existing_first_seen = prior[0]["first_seen"] if prior else None

    row: dict[str, Any] = {
        "domain": c.domain,
        "last_checked": now,
        "status": c.status,
        "dq_reason": c.dq_reason,
        "first_seen": existing_first_seen or now,  # preserved across updates; set once on insert
    }
    # mode="json" so ProvenanceValue envelopes (and their datetimes) serialize
    # to JSONB-safe primitives rather than Python objects.
    incoming = c.model_dump(mode="json")
    for field in _COALESCE_FIELDS:
        value = incoming.get(field)
        preserve_empty = field in _EVIDENCE_DEFAULTS
        if (value is None or (preserve_empty and not value)) and existing is not None:
            prior_value = getattr(existing, field)
            if field in _PROVENANCE_FIELDS and prior_value is not None:
                prior_value = prior_value.model_dump(mode="json")
            value = prior_value
        if field in _EVIDENCE_DEFAULTS and value is None:
            value = _empty_evidence_value(field)
        row[field] = value

    # Which runs saved the company is never lost to a writer that holds an older copy of its
    # research (one restored from a checkpoint, rebuilt from a snapshot): runs only accumulate.
    if existing is not None and isinstance(row.get("research_outcomes"), dict):
        saved_runs = run_claims(existing.research_outcomes)
        if saved_runs:
            incoming_runs = run_claims(row["research_outcomes"])
            row["research_outcomes"] = {
                **row["research_outcomes"],
                RUN_CLAIMS_KEY: {"run_ids": saved_runs + [i for i in incoming_runs if i not in saved_runs]},
            }

        # What another run recorded about the company's place is that run's, not this writer's to lose.
        saved_marks = (existing.research_outcomes or {}).get(geo_scope.OUTSIDE_KEY)
        if isinstance(saved_marks, dict):
            incoming_marks = row["research_outcomes"].get(geo_scope.OUTSIDE_KEY)
            row["research_outcomes"] = {
                **row["research_outcomes"],
                geo_scope.OUTSIDE_KEY: {**saved_marks, **(incoming_marks if isinstance(incoming_marks, dict) else {})},
            }

    _PENDING_CLASSIFICATION_EVIDENCE[c.domain] = row["classification_evidence"]
    optional_fields = ("classification_evidence", "research_evidence", "research_outcomes")
    last_error: Optional[SupabaseError] = None
    for _ in range(len(optional_fields) + 1):
        try:
            conn.upsert("companies", [row], on_conflict="domain")
            return
        except SupabaseError as exc:
            # Older Supabase projects may not have applied the additive JSONB
            # evidence migrations yet. Keep core company updates working there,
            # but never drop a field for any other reason and never drop it
            # silently.
            last_error = exc
            missing_field = _missing_column_from_error(exc, optional_fields)
            if missing_field is None or missing_field not in row:
                raise
            row.pop(missing_field)
            log_event(
                "company_write_column_unavailable", domain=c.domain,
                field=missing_field, error=str(exc)[:400],
            )
    if last_error is not None:
        raise last_error


# Which runs saved a company, kept on the company row itself. A run that stops after saving
# its researched companies but before scoring them leaves nothing else that names it: scores
# do not exist yet, and job checkpoints exist only for a job (a command-line run has none).
# The record is bookkeeping about runs, not research: it is never a fact about the company,
# carries no top-level status/source_url/candidate (so every other reader of
# research_outcomes ignores it) and is left out of a snapshot's content hash.
RUN_CLAIMS_KEY = "_run_claims"
# What ``csg redetect-ats`` appends: ``{"entries": [...]}``, later readings of the company's job sources, kept beside the
# run's own record and never part of a snapshot's content (see ``csg/redetect.py``).
REDETECTIONS_KEY = "_ats_redetections"
_CLAIMS_COLUMN = f"claims:research_outcomes->{RUN_CLAIMS_KEY}"
_CLAIMS_CHUNK = 40


def run_claims(outcomes: Any) -> list[str]:
    """The runs recorded as having saved this company, oldest first."""
    record = outcomes.get(RUN_CLAIMS_KEY) if isinstance(outcomes, dict) else None
    ids = record.get("run_ids") if isinstance(record, dict) else None
    return [i for i in ids if isinstance(i, str) and i] if isinstance(ids, list) else []


def with_run_claim(outcomes: Any, run_id: str) -> dict[str, Any]:
    """`outcomes` with `run_id` added to the runs that saved the company. Earlier runs stay:
    a company a later run re-entered is still the earlier run's."""
    current = dict(outcomes) if isinstance(outcomes, dict) else {}
    ids = run_claims(current)
    if run_id not in ids:
        ids.append(run_id)
    current[RUN_CLAIMS_KEY] = {"run_ids": ids}
    return current


def record_run_claim(conn: SupabaseConn, domain: str, run_id: str) -> bool:
    """Record on an already-stored company that `run_id` saved it. Touches that one key of
    `research_outcomes` and nothing else; returns whether anything was written."""
    rows = conn.select("companies", domain=f"eq.{domain}", select="research_outcomes", limit=1)
    if not rows:
        return False
    outcomes = rows[0].get("research_outcomes")
    if run_id in run_claims(outcomes):
        return False
    conn.update("companies", {"research_outcomes": with_run_claim(outcomes, run_id)}, domain=f"eq.{domain}")
    return True


def claimed_by_run(conn: SupabaseConn, run_id: str, domains: list[str]) -> set[str]:
    """Which of `domains` this run saved, by the record each company carries."""
    wanted = list(dict.fromkeys(domains))
    found: set[str] = set()
    for start in range(0, len(wanted), _CLAIMS_CHUNK):
        part = f"in.({','.join(wanted[start:start + _CLAIMS_CHUNK])})"
        try:
            rows = conn.select("companies", domain=part, select=f"domain,{_CLAIMS_COLUMN}")
        except SupabaseError:
            rows = conn.select("companies", domain=part, select="domain,research_outcomes")
        for row in rows:
            claims = row.get("claims")
            ids = (claims.get("run_ids") if isinstance(claims, dict)
                   else run_claims(row.get("research_outcomes")))
            if run_id in (ids or []):
                found.add(row["domain"])
    return found


def outside_marks(conn: SupabaseConn, run_id: str, domains: Iterable[str]) -> dict[str, str]:
    """``{domain: reason}`` for the companies among ``domains`` that this run recorded as outside its states
    (``geo_scope.record``). Asks only for that small record, never the whole research."""
    wanted = list(dict.fromkeys(domains))
    found: dict[str, str] = {}
    for start in range(0, len(wanted), _CLAIMS_CHUNK):
        part = f"in.({','.join(wanted[start:start + _CLAIMS_CHUNK])})"
        try:
            rows = conn.select("companies", domain=part, select=f"domain,marks:research_outcomes->{geo_scope.OUTSIDE_KEY}")
        except SupabaseError:
            rows = conn.select("companies", domain=part, select="domain,research_outcomes")
        for row in rows:
            marks = row.get("marks")
            if not isinstance(marks, dict):
                marks = (row.get("research_outcomes") or {}).get(geo_scope.OUTSIDE_KEY)
            if isinstance(marks, dict) and marks.get(run_id):
                found[row["domain"]] = marks[run_id]
    return found


# The three parts of ``research_outcomes`` that say why a company's job sources gave no confirmed answer
# (``source_access.explain``): detection's record, the re-detections appended after it, and job discovery's
# ledger. Asked for by name so a list of companies does not carry every company's whole research record.
_JOB_SOURCE_PARTS = {"_ats_detection": "det", REDETECTIONS_KEY: "redet", "_job_discovery": "jobs"}
_JOB_SOURCE_COLUMNS = ",".join(f"{alias}:research_outcomes->{key}" for key, alias in _JOB_SOURCE_PARTS.items())


def job_source_evidence(conn: SupabaseConn, domains: list[str]) -> dict[str, dict[str, Any]]:
    """``{domain: {"_ats_detection": ..., "_ats_redetections": ..., "_job_discovery": ...}}`` for the stored
    companies among ``domains`` (a part the company does not have is left out). Read only, in batches; where the
    database cannot project inside the record, the whole ``research_outcomes`` is read and cut down here."""
    wanted = list(dict.fromkeys(d for d in domains if d))
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(wanted), _CLAIMS_CHUNK):
        part = f"in.({','.join(wanted[start:start + _CLAIMS_CHUNK])})"
        try:
            rows = conn.select("companies", domain=part, select=f"domain,{_JOB_SOURCE_COLUMNS}")
            for row in rows:
                found[row["domain"]] = {key: row[alias] for key, alias in _JOB_SOURCE_PARTS.items()
                                        if isinstance(row.get(alias), dict)}
        except SupabaseError:
            rows = conn.select("companies", domain=part, select="domain,research_outcomes")
            for row in rows:
                outcomes = row.get("research_outcomes") if isinstance(row.get("research_outcomes"), dict) else {}
                found[row["domain"]] = {key: outcomes[key] for key in _JOB_SOURCE_PARTS
                                        if isinstance(outcomes.get(key), dict)}
    return found


def run_saved_domains(conn: SupabaseConn, run_id: str) -> set[str]:
    """Every company this run recorded saving, scored or not: one paged read of the table,
    asking only for the small run record of each company (the whole record when the database
    cannot project inside it)."""
    try:
        rows = select_all(conn, "companies", key="domain", select=f"domain,{_CLAIMS_COLUMN}")
    except SupabaseError:
        rows = select_all(conn, "companies", key="domain", select="domain,research_outcomes")
    saved: set[str] = set()
    for row in rows:
        claims = row.get("claims")
        ids = claims.get("run_ids") if isinstance(claims, dict) else run_claims(row.get("research_outcomes"))
        if run_id in (ids or []):
            saved.add(row["domain"])
    return saved


def unscored_run_companies(conn: SupabaseConn, run_id: str) -> list[str]:
    """Companies this run saved that it never scored, found from the run's own record on
    each company: no job or checkpoint is needed, so a run that had none (a command-line run)
    can be resumed from what it saved. Read-only; hand the result to ``discover.resume_stalled``
    to finish them from their stored research."""
    saved = run_saved_domains(conn, run_id)
    if not saved:
        return []
    scored = {r["domain"] for r in select_all(
        conn, "scores", key="domain", select="domain", run_id=f"eq.{run_id}")}
    return sorted(saved - scored)


def claim_company(conn: SupabaseConn, c: Company) -> bool:
    """Atomically insert `c` only if no company with this domain exists.
    Returns True if this call created the row, False if it already existed
    (including one created a moment ago by a concurrent run). Never touches
    an existing row -- that is what makes concurrent/repeated discovery unable
    to duplicate or overwrite a company."""
    now = _iso(utcnow())
    row: dict[str, Any] = {
        "domain": c.domain, "last_checked": now, "first_seen": now,
        "status": c.status, "dq_reason": c.dq_reason,
    }
    incoming = c.model_dump(mode="json")
    for field in _COALESCE_FIELDS:
        value = incoming.get(field)
        if field in _EVIDENCE_DEFAULTS and not value:
            value = _empty_evidence_value(field)
        row[field] = value
    optional_fields = tuple(_EVIDENCE_DEFAULTS)
    last_error: Optional[SupabaseError] = None
    for _ in range(len(optional_fields) + 1):
        try:
            return bool(conn.insert_if_absent("companies", [row], on_conflict="domain"))
        except SupabaseError as exc:
            # Keep inserts compatible with projects that have not yet applied
            # an additive evidence migration, as upsert_company() does.
            last_error = exc
            missing_field = _missing_column_from_error(exc, optional_fields)
            if missing_field is None or missing_field not in row:
                raise
            row.pop(missing_field)
            log_event(
                "company_write_column_unavailable", domain=c.domain,
                field=missing_field, error=str(exc)[:400],
            )
    if last_error is not None:
        raise last_error
    return False


def get_company(conn: SupabaseConn, domain: str) -> Optional[Company]:
    rows = conn.select("companies", domain=f"eq.{domain}", limit=1)
    return _row_to_company(rows[0]) if rows else None


def all_companies(conn: SupabaseConn) -> list[Company]:
    """Every company, paged past PostgREST's server-side row cap.

    A single unpaged select is silently truncated at the project's
    ``db-max-rows`` (1000 by default), which would hide most of the table from
    the bulk re-research planner. See `select_all` for how the pages are read.
    """
    return [_row_to_company(r) for r in select_all(conn, "companies", key="domain")]


def _row_to_company(row: dict[str, Any]) -> Company:
    return Company(
        domain=row["domain"], name=row.get("name"), website=row.get("website"),
        headquarters=row.get("headquarters"),
        # Rows written before write-time canonicalization still hold raw
        # wordings ("small business"); normalize on read so they classify
        # without a data migration.
        company_type=normalize_company_type_row(row.get("company_type")),
        business_category=row.get("business_category"),
        employee_count=row.get("employee_count"),
        revenue=row.get("revenue"), funding=row.get("funding"),
        classification_evidence=(row.get("classification_evidence")
                     or _PENDING_CLASSIFICATION_EVIDENCE.get(row["domain"], [])),
        research_evidence=row.get("research_evidence") or [],
        research_outcomes=(
            row.get("research_outcomes")
            if row.get("research_outcomes") is not None else {}
        ),
        description=row.get("description"), region=row.get("region"),
        industry=row.get("industry"), hq_state=row.get("hq_state"),
        ats_provider=row.get("ats_provider"), ats_token=row.get("ats_token"),
        ats_detected_by=row.get("ats_detected_by"), careers_url=row.get("careers_url"),
        status=row.get("status", "discovered"), dq_reason=row.get("dq_reason"),
        job_discovery_method=row.get("job_discovery_method"), job_source=row.get("job_source"),
        hiring_signal=row.get("hiring_signal"), job_discovery_notes=row.get("job_discovery_notes"),
    )


def set_status(conn: SupabaseConn, domain: str, status: str, dq_reason: Optional[str] = None) -> None:
    conn.update("companies", {"status": status, "dq_reason": dq_reason, "last_checked": _iso(utcnow())},
                domain=f"eq.{domain}")


def save_discovery_sources(conn: SupabaseConn, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    conn.upsert("discovery_sources", rows, on_conflict="domain,provider_name")
    return len(rows)


# --- run <-> existing-company matches ------------------------------------------

def save_run_matches(conn: SupabaseConn, run_id: str, matches: list[dict[str, str]]) -> None:
    """Record that `run_id` found companies that already exist (each
    {"domain", "matched_by"}). Idempotent; creates no company, score, or
    prospect."""
    now = _iso(utcnow())
    conn.upsert("run_company_matches", [
        {"run_id": run_id, "domain": m["domain"], "matched_by": m["matched_by"], "matched_at": now}
        for m in matches
    ], on_conflict="run_id,domain")


def get_run_matches(conn: SupabaseConn, run_id: str) -> list[dict[str, Any]]:
    """Companies this run matched (not created), shaped like get_scores() rows
    -- each company's most recent score row, flagged `existing_match` -- so the
    run's Companies list can show them. A matched company with no score yet
    comes back with score 0 and tier "-"."""
    matches = conn.select("run_company_matches", run_id=f"eq.{run_id}")
    if not matches:
        return []
    domains = sorted({m["domain"] for m in matches})
    latest: dict[str, dict[str, Any]] = {}
    for sc in conn.select("scores", domain=f"in.({','.join(domains)})"):
        cur = latest.get(sc["domain"])
        if cur is None or sc["scored_at"] > cur["scored_at"]:
            latest[sc["domain"]] = sc
    base = [latest.get(d) or {"domain": d, "run_id": None, "score": 0.0, "tier": "-",
                              "dimensions": {}, "explanation": [], "metrics": {}, "scored_at": None}
            for d in domains]
    joined = {r["domain"]: r for r in _join_companies(conn, base)}
    return [{**joined[m["domain"]], "existing_match": True,
             "matched_from_run": joined[m["domain"]].get("run_id"),
             "matched_by": m["matched_by"]} for m in matches if m["domain"] in joined]


# --- job postings ------------------------------------------------------------

# The most rows the database API returns for one query, and writes sent at once.
POSTING_READ_PAGE = 1000
POSTING_WRITE_BATCH = 500


def select_postings(conn: SupabaseConn, **filters: Any) -> list[dict[str, Any]]:
    """Every matching job_postings row. One query stops at the page size, so a
    large employer's rows are read a page at a time."""
    rows = conn.select("job_postings", **filters)
    if len(rows) < POSTING_READ_PAGE:
        return rows
    found: dict[tuple, dict[str, Any]] = {}
    offset = 0
    while True:
        page = conn.select("job_postings", order="domain.asc,ats_provider.asc,external_id.asc",
                           limit=POSTING_READ_PAGE, offset=offset, **filters)
        before = len(found)
        found.update(((r.get("domain"), r.get("ats_provider"), r.get("external_id")), r) for r in page)
        offset += len(page)
        if len(page) < POSTING_READ_PAGE or len(found) == before:
            return list(found.values())


def upsert_postings(conn: SupabaseConn, postings: Iterable[JobPosting]) -> int:
    """Insert new reqs, refresh last_seen on known ones.

    first_seen is preserved on conflict -- that is what makes run 2+ able to
    compute req age for providers that omit a posting date, and (later) repost
    and velocity signals. posted_at is also preserved when a later fetch omits
    it (some providers drop the field intermittently). Because PostgREST's
    merge-duplicates overwrites the whole row, both are fetched once up front
    (a single batch query for this domain) and carried forward explicitly --
    mirrors the SQLite version's `COALESCE(excluded.x, table.x)` ON CONFLICT
    clause, which PostgREST does not provide on its own.
    """
    postings = list(postings)
    if not postings:
        return 0

    now = _iso(utcnow())
    domain = postings[0].domain
    existing = {
        (r["domain"], r["ats_provider"], r["external_id"]): r
        for r in select_postings(conn, domain=f"eq.{domain}",
                                 select="domain,ats_provider,external_id,first_seen,posted_at,raw_json,description")
    }

    rows = []
    for p in postings:
        # job_postings.ats_provider is NOT NULL (it's part of the primary
        # key) -- a posting found via careers_page/web_search has no real
        # AtsProvider, so the row stores its `source` value there instead.
        # `source` is the field everything (scoring, UI, provenance) should
        # actually read; this is purely to satisfy the DB's key constraint.
        db_ats_provider = p.ats_provider or p.source
        prior = existing.get((p.domain, db_ats_provider, p.external_id))
        rows.append({
            "domain": p.domain, "ats_provider": db_ats_provider, "external_id": p.external_id,
            "title": p.title, "location": p.location, "department": p.department,
            "employment_type": p.employment_type, "url": p.url,
            "posted_at": _iso(p.posted_at) or (prior["posted_at"] if prior else None),
            "first_seen": prior["first_seen"] if prior else now, "last_seen": now,
            # A large board's full descriptions are not all read every time:
            # one read before is kept.
            "description": p.description or (prior or {}).get("description") or "",
            # practice_areas rides inside raw_json (no schema change); the
            # single practice_area column stays the primary label.
            "raw_json": {
                **_with_run_history(p.raw or {}, (prior or {}).get("raw_json")),
                "practice_areas": (
                    p.practice_areas
                    or list((p.raw or {}).get("practice_areas") or [])
                ),
            },
            "delivery_fit": p.delivery_fit, "practice_area": p.practice_area,
            "source": p.source,
        })

    # PostgREST's bulk upsert raises 500 "ON CONFLICT DO UPDATE command cannot
    # affect row a second time" if one request carries two rows with the same
    # (domain, ats_provider, external_id). That happens because the DB primary
    # key is coarser than posting_validation.identity_key: two genuinely
    # distinct openings can share it when both lack an external_id and the same
    # source (e.g. two grounded-search leads with external_id=""). Collapse
    # same-key rows before writing, keeping the richer record, so the batch
    # never presents one key twice.
    rows = _dedupe_posting_rows(rows)

    # A large board is thousands of rows, too much for one request.
    for start in range(0, len(rows), POSTING_WRITE_BATCH):
        conn.upsert("job_postings", rows[start:start + POSTING_WRITE_BATCH],
                    on_conflict="domain,ats_provider,external_id")
    return len(rows)


def _posting_row_richness(row: dict[str, Any]) -> tuple[int, int, int, int]:
    """Prefer the fuller record when two rows share the DB conflict key:
    a description, a posting date, a location, then a longer title. Never
    invents data -- only chooses which of two already-built rows to keep."""
    return (
        1 if (row.get("description") or "").strip() else 0,
        1 if row.get("posted_at") else 0,
        1 if (row.get("location") or "").strip() else 0,
        len((row.get("title") or "")),
    )


def _dedupe_posting_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per (domain, ats_provider, external_id), the richest kept, in
    first-seen order. Carries a poorer row's description/posted_at onto the
    keeper when the keeper lacks them, so collapsing never drops known data."""
    chosen: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []
    for row in rows:
        key = (row["domain"], row["ats_provider"], row["external_id"])
        prior = chosen.get(key)
        if prior is None:
            chosen[key] = row
            order.append(key)
            continue
        richer, poorer = (
            (row, prior)
            if _posting_row_richness(row) > _posting_row_richness(prior)
            else (prior, row)
        )
        if not (richer.get("description") or "").strip():
            richer["description"] = poorer.get("description") or richer.get("description") or ""
        if not richer.get("posted_at"):
            richer["posted_at"] = poorer.get("posted_at")
        chosen[key] = richer
    return [chosen[key] for key in order]


def _with_run_history(raw: dict[str, Any], stored: Any) -> dict[str, Any]:
    """Keep every research run a stored posting was seen by. The row holds the
    latest reading; earlier runs' association with it is never overwritten."""
    new = dict(raw.get("_csg_validation") or {})
    old = (stored or {}).get("_csg_validation") if isinstance(stored, dict) else None
    if not isinstance(old, dict):
        return raw
    history = [h for h in old.get("run_history") or [] if isinstance(h, dict)]
    previous = old.get("run_id")
    if previous and previous != new.get("run_id") and previous not in {h.get("run_id") for h in history}:
        history.append({"run_id": previous, "current": old.get("current"),
                        "active_source": old.get("active_source"),
                        "observed_at": old.get("listing_fetched_at") or old.get("retrieved_at")})
    if not history:
        return raw
    return {**raw, "_csg_validation": {**new, "run_history": history}}


def seen_by_run(posting: JobPosting, run_id: str) -> bool:
    validation = (posting.raw or {}).get("_csg_validation") or {}
    return validation.get("run_id") == run_id or any(
        h.get("run_id") == run_id for h in validation.get("run_history") or [])


def _row_to_posting(r: dict[str, Any]) -> JobPosting:
    source = r.get("source") or "ats"
    raw = r.get("raw_json") or r.get("raw") or {}
    practice_areas = raw.get("practice_areas") if isinstance(raw, dict) else None
    # The DB's ats_provider column holds a source sentinel ("careers_page" /
    # "web_search") for non-ATS postings (see upsert_postings) -- translate
    # that back to a real AtsProvider|None on the model.
    ats_provider = r["ats_provider"] if source == "ats" else None
    return JobPosting(
        domain=r["domain"], ats_provider=ats_provider, source=source, external_id=r["external_id"],
        title=r.get("title") or "", location=r.get("location"), department=r.get("department"),
        employment_type=r.get("employment_type"), url=r.get("url"),
        posted_at=_parse(r.get("posted_at")), first_seen=_parse(r.get("first_seen")),
        description=r.get("description") or "",
        raw=raw,
        delivery_fit=r.get("delivery_fit"), practice_area=r.get("practice_area"),
        practice_areas=[k for k in (practice_areas or []) if isinstance(k, str)],
    )


# Boards whose public API returns every open posting in one response, so a
# posting missing from a successful, non-empty listing has been taken down.
COMPLETE_LISTING_PROVIDERS = ("greenhouse", "ashby", "lever", "workable")


def mark_delisted_postings(conn: SupabaseConn, domain: str, provider: str,
                           listed_ids: Iterable[str]) -> int:
    """Withdraw confirmation from stored postings the board no longer lists.

    The rows are kept; only their validation stops saying they are current.
    """
    listed = {str(value) for value in listed_ids}
    if provider not in COMPLETE_LISTING_PROVIDERS or not listed:
        return 0
    changed = []
    for row in select_postings(conn, domain=f"eq.{domain}", ats_provider=f"eq.{provider}"):
        posting = _row_to_posting(row)
        validation = (posting.raw or {}).get("_csg_validation") or {}
        if posting.external_id in listed or validation.get("current") != "verified":
            continue
        posting.raw = {**posting.raw, "_csg_validation": {
            **validation, "current": "delisted", "delisted_at": _iso(utcnow()),
            "reason": f"no longer listed on the {provider} board"}}
        changed.append({**row, "raw_json": posting.raw})
    if changed:
        conn.upsert("job_postings", changed, on_conflict="domain,ats_provider,external_id")
    return len(changed)


def get_postings(conn: SupabaseConn, domain: str) -> list[JobPosting]:
    rows = select_postings(conn, domain=f"eq.{domain}")
    return [_row_to_posting(r) for r in rows]


def is_validated_current_posting(posting: JobPosting) -> bool:
    return is_current_validated_posting(posting)


def get_owned_postings(conn: SupabaseConn, domain: str, run_id: str | None = None) -> list[JobPosting]:
    """Evidence may include owned but inferred/stale postings; scoring may not."""
    postings = [
        posting for posting in get_postings(conn, domain)
        if (posting.raw.get("_csg_validation") or {}).get("ownership") == "verified"
    ]
    if run_id is not None:
        postings = [posting for posting in postings if seen_by_run(posting, run_id)]
    return postings


def get_validated_postings(
    conn: SupabaseConn, domain: str, run_id: str | None = None,
) -> list[JobPosting]:
    """Current app-facing roles only; legacy rows remain stored for history."""
    postings = [posting for posting in get_postings(conn, domain) if is_validated_current_posting(posting)]
    if run_id is not None:
        postings = [posting for posting in postings if seen_by_run(posting, run_id)]
    # The same identity rule job discovery counted by: a stored view that merged openings
    # the pipeline kept apart would score them differently on a rescore.
    unique: dict[tuple[str, str], JobPosting] = {}
    for posting in postings:
        unique.setdefault(identity_key(posting), posting)
    # A careers page's listing text and the job's own page are one opening (the pipeline merged them
    # the same way; records stored before that rule are read the same way now).
    return merge_listing_entries(list(unique.values()))


def postings_by_domain(conn: SupabaseConn, domains: list[str]) -> dict[str, list[JobPosting]]:
    """Batch form of get_postings() -- one request for every domain instead
    of one request per domain, same pattern as contacts_by_domain()."""
    if not domains:
        return {}
    rows = select_postings(conn, domain=f"in.({','.join(domains)})")
    out: dict[str, list[JobPosting]] = {}
    for r in rows:
        posting = _row_to_posting(r)
        if is_validated_current_posting(posting):
            out.setdefault(r["domain"], []).append(posting)
    return out


def companies_by_domain(conn: SupabaseConn, domains: list[str]) -> dict[str, Company]:
    """Batch form of get_company() -- one request for every domain instead
    of one request per domain."""
    if not domains:
        return {}
    rows = conn.select("companies", domain=f"in.({','.join(domains)})")
    return {r["domain"]: _row_to_company(r) for r in rows}


# --- scores --------------------------------------------------------------

def save_score(conn: SupabaseConn, run_id: str, res: ScoreResult) -> None:
    conn.upsert("scores", [{
        "domain": res.domain, "run_id": run_id, "score": res.score, "tier": res.tier,
        "dimensions": res.dimensions, "explanation": [str(r) for r in res.reasons],
        "metrics": _jsonable(res.metrics), "scored_at": _iso(utcnow()),
    }], on_conflict="domain,run_id")


def _jsonable(obj: Any) -> Any:
    """metrics can contain e.g. a set() (scoring.py's `states`) -- JSONB needs
    plain JSON-serializable values, unlike sqlite3 which stored it as an
    opaque TEXT blob via json.dumps(default=str)."""
    import json
    return json.loads(json.dumps(obj, default=str))


# Company columns joined onto score rows for the report/analytics views.
_SCORE_JOIN_SELECT = ("domain,name,employee_count,revenue,funding,region,"
                      "industry,hq_state,description,ats_provider,ats_token,"
                      "job_discovery_method,job_source,hiring_signal,job_discovery_notes")
_SCORE_JOIN_FIELDS = ("name", "employee_count", "revenue", "funding", "region",
                      "industry", "hq_state", "description",
                      "ats_provider", "ats_token",
                      "job_discovery_method", "job_source", "hiring_signal", "job_discovery_notes")


def _join_companies(conn: SupabaseConn, scores: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach company firmographics to score rows. Shared by get_scores() and
    all_scores() so the two views never drift apart."""
    domains = sorted({s["domain"] for s in scores})
    companies = {
        c["domain"]: c
        for c in conn.select("companies", domain=f"in.({','.join(domains)})",
                              select=_SCORE_JOIN_SELECT)
    }
    out = []
    for s in scores:
        c = companies.get(s["domain"], {})
        out.append({**s, **{f: c.get(f) for f in _SCORE_JOIN_FIELDS}})
    return out


def get_scores(conn: SupabaseConn, run_id: str) -> list[dict[str, Any]]:
    scores = conn.select("scores", run_id=f"eq.{run_id}", order="score.desc")
    if not scores:
        return []
    return _join_companies(conn, scores)


def all_scores(conn: SupabaseConn) -> list[dict[str, Any]]:
    """Every score row across every run, enriched the same way get_scores()
    enriches a single run -- used for the "all runs" analytics view. One
    domain can appear more than once here (once per run it was scored in)."""
    scores = conn.select("scores", order="score.desc")
    if not scores:
        return []
    return _join_companies(conn, scores)


def latest_scores_per_domain(conn: SupabaseConn) -> list[dict[str, Any]]:
    """all_scores(), collapsed to one row per domain -- whichever run scored
    it most recently -- so the "All research" Companies view shows each
    company once instead of once per run it appeared in."""
    best: dict[str, dict[str, Any]] = {}
    for s in all_scores(conn):
        current = best.get(s["domain"])
        if current is None or s["scored_at"] > current["scored_at"]:
            best[s["domain"]] = s
    return sorted(best.values(), key=lambda r: -r["score"])


def latest_run_id(conn: SupabaseConn) -> Optional[str]:
    rows = conn.select("runs", order="started_at.desc", limit=1)
    return rows[0]["run_id"] if rows else None


def latest_score_for_domain(conn: SupabaseConn, domain: str) -> Optional[dict[str, Any]]:
    """The domain's most recent score row, across every run_id (discovery or
    rescore) -- used to find the baseline a standalone rescore replaces, and
    to confirm a domain has been scored at least once before rescoring it."""
    rows = conn.select("scores", domain=f"eq.{domain}", order="scored_at.desc", limit=1)
    return rows[0] if rows else None


def score_row(conn: SupabaseConn, domain: str, run_id: str) -> Optional[dict[str, Any]]:
    rows = conn.select("scores", domain=f"eq.{domain}", run_id=f"eq.{run_id}", limit=1)
    return rows[0] if rows else None


def latest_research_run(conn: SupabaseConn, domain: str, derived_prefix: str) -> Optional[str]:
    """The newest run that actually researched the company: scores written by a
    rescore (their ids start with ``derived_prefix``) are not research runs."""
    rows = conn.select("scores", domain=f"eq.{domain}", order="scored_at.desc",
                       select="run_id,scored_at", limit=1000)
    return next((r["run_id"] for r in rows
                 if r.get("run_id") and not r["run_id"].startswith(derived_prefix)), None)


# What decides whether a saved research attempt is stalled, asked for by name. A checkpoint's payload is the whole
# company as researched (tens to hundreds of KB) and a run also holds one per official-site read and per model reply;
# only these few fields of the ``enrich:`` ones are ever looked at.
_STAGE_METRICS = "payload->company->research_outcomes->_metrics->stage_metrics"
# The stages of one attempt are read by position, only their name and reason (each also carries its replies' details).
# An attempt has four stages, two follow-ups and at most a few more; one with more than this is read again in full.
_STAGE_SLOTS = 12
_STALL_COLUMNS = ",".join([
    "job_id,checkpoint_key,status,updated_at,reason:payload->reason,completeness_status:payload->completeness->status",
    *(f"{count}:payload->completeness->counts->{count}" for count in ("verified", "model_reported")),
    *(f"stage{i}:{_STAGE_METRICS}->{i}->stage,reason{i}:{_STAGE_METRICS}->{i}->reason" for i in range(_STAGE_SLOTS)),
    f"more:{_STAGE_METRICS}->{_STAGE_SLOTS}->stage",
])
_STALL_COLUMNS_FULL = "job_id,checkpoint_key,status,payload,updated_at"
_STALL_PAGE = 1000


def _enrich_checkpoints(conn: SupabaseConn, job_filter: str) -> list[dict[str, Any]]:
    """The ``enrich:`` checkpoints of the jobs matching ``job_filter`` (a PostgREST condition on ``job_id``), without
    the research they carry. Where the database cannot project inside the payload, the whole payload is read."""
    for columns in (_STALL_COLUMNS, _STALL_COLUMNS_FULL):
        rows: list[dict[str, Any]] = []
        try:
            while True:
                page = conn.select(
                    "agent_job_checkpoints", job_id=job_filter, checkpoint_key=f"like.{_ENRICH_CHECKPOINT_PREFIX}*",
                    select=columns, order="job_id.asc,checkpoint_key.asc", limit=_STALL_PAGE, offset=len(rows),
                )
                rows.extend(page)
                if len(page) < _STALL_PAGE:
                    return rows if columns == _STALL_COLUMNS_FULL else [_with_stages(conn, r) for r in rows]
        except SupabaseError:
            if columns == _STALL_COLUMNS_FULL:
                raise
    return []  # pragma: no cover - the loop returns or raises


def _with_stages(conn: SupabaseConn, row: dict[str, Any]) -> dict[str, Any]:
    """A light checkpoint row with its values put back where `_checkpoint_is_stalled` looks for them."""
    counts = {k: v for k in ("verified", "model_reported") if (v := row.pop(k, None)) is not None}
    row["completeness"] = {"status": row.pop("completeness_status", None) or "", "counts": counts}
    stages = [{"stage": row.pop(f"stage{i}", None), "reason": row.pop(f"reason{i}", None)} for i in range(_STAGE_SLOTS)]
    if row.pop("more", None) is not None:
        found = conn.select("agent_job_checkpoints", job_id=f"eq.{row['job_id']}",
                            checkpoint_key=f"eq.{row['checkpoint_key']}", select=f"stage_metrics:{_STAGE_METRICS}")
        stages = (found[0].get("stage_metrics") if found else None) or stages
    row["stage_metrics"] = [s for s in stages if s.get("stage")]
    return row


def _checkpoint_is_stalled(checkpoint: dict[str, Any], job_status: str) -> bool:
    """Whether a company's newest research attempt left work that a resume should do again."""
    from .discovery.research import is_field_level_enrichment_reason, operational_stage_failures

    if "payload" in checkpoint:
        payload = checkpoint.get("payload") or {}
        outcomes = (payload.get("company") or {}).get("research_outcomes")
    else:
        payload = checkpoint
        outcomes = {"_metrics": {"stage_metrics": checkpoint.get("stage_metrics")}}
    status = checkpoint.get("status")
    reason = payload.get("reason")
    operational = (bool(reason) and not is_field_level_enrichment_reason(reason)) or bool(
        operational_stage_failures(outcomes))
    completeness = payload.get("completeness") or {}
    completeness_status = completeness.get("status", "")
    counts = completeness.get("counts") or {}
    verified = counts.get("verified", -1)
    if verified == 0:
        verified = counts.get("model_reported", 0)
    # A done checkpoint with zero verified evidence and an incomplete
    # summary is research that finished but produced nothing useful.
    # It must be resumable so a later attempt can try again.
    zero_evidence_incomplete = (
        status == "done"
        and not reason
        and verified == 0
        and completeness_status in {
            "needs_review", "research_incomplete", "partial",
        }
    )
    return bool(
        status == "queued"
        or (status == "failed" and (operational or not reason))
        or (status == "done" and operational)
        or (status == "started" and job_status in {"done", "error", "cancelled"})
        or zero_evidence_incomplete
    )


def _stalled_from_checkpoints(jobs: list[dict[str, Any]],
                              checkpoints: dict[str, list[dict[str, Any]]]) -> Optional[list[str]]:
    """The stalled domains of one run, from its jobs (newest first) and their checkpoints. None when the run has no
    research checkpoint at all (an older run)."""
    latest: dict[str, tuple[dict[str, Any], str]] = {}
    for job in jobs:
        for checkpoint in checkpoints.get(job.get("job_id") or "", []):
            key = checkpoint.get("checkpoint_key") or ""
            if key.startswith(_ENRICH_CHECKPOINT_PREFIX):
                latest.setdefault(key.removeprefix(_ENRICH_CHECKPOINT_PREFIX), (checkpoint, job.get("status", "")))
    if not latest:
        return None
    return sorted(domain for domain, (checkpoint, status) in latest.items()
                  if _checkpoint_is_stalled(checkpoint, status))


def stalled_companies(conn: SupabaseConn, run_id: str) -> list[str]:
    """Return domains whose latest enrichment checkpoint records a failure.

    ATS discovery is independent of firmographic enrichment, so it must not
    exclude a company from resume. Successful checkpoints remain untouched.
    Older runs without enrichment checkpoints retain the conservative legacy
    heuristic.
    """
    jobs = conn.select(
        "agent_jobs", run_id=f"eq.{run_id}",
        select="job_id,status,created_at", order="created_at.desc", limit=1000,
    )
    checkpoints = {job["job_id"]: _enrich_checkpoints(conn, f"eq.{job['job_id']}")
                   for job in jobs if job.get("job_id")}
    stalled = _stalled_from_checkpoints(jobs, checkpoints)
    return _stalled_without_checkpoints(conn, run_id) if stalled is None else stalled


def stalled_by_run(conn: SupabaseConn, run_ids: list[str]) -> dict[str, list[str]]:
    """``stalled_companies`` for several runs at once (the run list), in a few batched reads instead of one per run
    and one per job."""
    wanted = list(dict.fromkeys(r for r in run_ids if r))
    jobs_of: dict[str, list[dict[str, Any]]] = {r: [] for r in wanted}
    for start in range(0, len(wanted), _LOOKUP_CHUNK):
        for job in select_all(conn, "agent_jobs", key="job_id", select="job_id,run_id,status,created_at",
                              run_id=f"in.({','.join(wanted[start:start + _LOOKUP_CHUNK])})"):
            jobs_of.setdefault(job.get("run_id"), []).append(job)
    ids = [j["job_id"] for jobs in jobs_of.values() for j in jobs]
    checkpoints: dict[str, list[dict[str, Any]]] = {}
    for start in range(0, len(ids), _LOOKUP_CHUNK):
        for row in _enrich_checkpoints(conn, f"in.({','.join(ids[start:start + _LOOKUP_CHUNK])})"):
            checkpoints.setdefault(row["job_id"], []).append(row)
    out: dict[str, list[str]] = {}
    for run_id in wanted:
        newest_first = sorted(jobs_of[run_id], key=lambda j: str(j.get("created_at") or ""), reverse=True)
        stalled = _stalled_from_checkpoints(newest_first, checkpoints)
        out[run_id] = _stalled_without_checkpoints(conn, run_id) if stalled is None else stalled
    return out


def _stalled_without_checkpoints(conn: SupabaseConn, run_id: str) -> list[str]:
    """The conservative rule for a run that kept no research checkpoints: scored zero and nothing is known."""
    scored = conn.select("scores", run_id=f"eq.{run_id}", select="domain,score")
    if not scored:
        return []
    zero_domains = sorted({r["domain"] for r in scored if not r.get("score")})
    if not zero_domains:
        return []
    stalled = []
    for i in range(0, len(zero_domains), 50):
        batch = zero_domains[i:i + 50]
        in_list = ",".join(batch)
        rows = conn.select(
            "companies", domain=f"in.({in_list})",
            select="domain,ats_provider,employee_count,revenue",
        )
        for r in rows:
            if not r.get("ats_provider") and not r.get("employee_count") and not r.get("revenue"):
                stalled.append(r["domain"])
    return sorted(stalled)


# --- qualifications (step 4, LLM) -----------------------------------------

def save_qualification(
    conn: SupabaseConn, run_id: str, domain: str,
    pain_summary: str, recommended_angle: str, model: str,
) -> None:
    conn.upsert("qualifications", [{
        "domain": domain, "run_id": run_id, "pain_summary": pain_summary,
        "recommended_angle": recommended_angle, "model": model, "qualified_at": _iso(utcnow()),
    }], on_conflict="domain,run_id")


def get_qualification(conn: SupabaseConn, domain: str, run_id: str) -> Optional[dict[str, Any]]:
    rows = conn.select("qualifications", domain=f"eq.{domain}", run_id=f"eq.{run_id}", limit=1)
    return rows[0] if rows else None


def get_qualifications(conn: SupabaseConn, run_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.select("qualifications", run_id=f"eq.{run_id}")
    return {r["domain"]: r for r in rows}


# How scoring words a disqualification that rests only on the openings it saw that day. Staffing competitors and
# companies of the wrong size are worded otherwise: those reasons hold in every region.
OPENINGS_DISQUALIFICATIONS = ("no reqs in enabled practice areas", "no US presence detected")


def settled_domains(conn: SupabaseConn, domains: list[str], away: Iterable[str] = ()) -> set[str]:
    """Of `domains`, those a later run must NOT pick up again: already
    successfully qualified in ANY run, or terminal (suppressed/disqualified,
    or on the suppression list). Merely discovered/scored/errored companies
    are not settled -- they never won a top-N slot and stay eligible.

    ``away`` names those only a run of another region has judged (``RunScope.found_away_from_home``). Disqualified
    there for the openings of that day alone, a company is not settled for its own region, which reads its openings
    again; qualified or suppressed it is settled everywhere, since it may already have been written to.

    Looked up in bounded batches, so neither the request nor the answer can
    reach a server row cap."""
    if not domains:
        return set()
    settled: set[str] = set()
    away = set(away)
    for i in range(0, len(domains), _LOOKUP_CHUNK):
        in_list = f"in.({','.join(domains[i:i + _LOOKUP_CHUNK])})"
        settled |= {r["domain"] for r in conn.select("qualifications", domain=in_list, select="domain")}
        for r in conn.select("companies", domain=in_list, select="domain,status,dq_reason"):
            if r.get("status") not in ("suppressed", "disqualified"):
                continue
            if (r["status"] == "disqualified" and r["domain"] in away
                    and str(r.get("dq_reason") or "").startswith(OPENINGS_DISQUALIFICATIONS)):
                continue
            settled.add(r["domain"])
    settled |= set(domains) & load_suppression(conn)
    return settled


def save_qualification_attempt(
    conn: SupabaseConn, run_id: str, domain: str, status: str,
    error_reason: Optional[str] = None, error_detail: Optional[str] = None,
) -> None:
    """Record one qualification attempt (success or failure). `status` is
    'succeeded' or 'failed'. Upserts on (domain, run_id) and bumps
    attempt_count by reading the current row first -- attempts are rare
    enough (bounded by MAX_RETRIES worth of backoff, one call per qualify_run
    pass) that the extra read is not worth a raw SQL increment here."""
    existing = get_qualification_attempt(conn, domain, run_id)
    attempt_count = (existing["attempt_count"] + 1) if existing else 1
    conn.upsert("qualification_attempts", [{
        "domain": domain, "run_id": run_id, "status": status,
        "error_reason": error_reason, "error_detail": error_detail,
        "attempt_count": attempt_count, "last_attempted_at": _iso(utcnow()),
    }], on_conflict="domain,run_id")


def get_qualification_attempt(conn: SupabaseConn, domain: str, run_id: str) -> Optional[dict[str, Any]]:
    rows = conn.select("qualification_attempts", domain=f"eq.{domain}", run_id=f"eq.{run_id}", limit=1)
    return rows[0] if rows else None


def get_qualification_attempts(conn: SupabaseConn, run_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.select("qualification_attempts", run_id=f"eq.{run_id}")
    return {r["domain"]: r for r in rows}


def get_failed_qualifications(conn: SupabaseConn, run_id: str) -> list[dict[str, Any]]:
    """Domains whose most recent qualification attempt for this run failed
    and have no successful qualification row -- i.e. still need a retry.
    A domain that later succeeds after a prior failure is excluded here
    (save_qualification_attempt('succeeded') overwrites the failed row)."""
    rows = conn.select("qualification_attempts", run_id=f"eq.{run_id}", status="eq.failed")
    return rows


def failed_qualification_reasons(conn: SupabaseConn, run_ids: list[str]) -> dict[str, list[str]]:
    """``{run_id: [error reason, ...]}`` of the failed qualifications of several runs, in one short read per batch."""
    out: dict[str, list[str]] = {r: [] for r in run_ids}
    for start in range(0, len(run_ids), _LOOKUP_CHUNK):
        part = run_ids[start:start + _LOOKUP_CHUNK]
        offset = 0
        while True:
            page = conn.select("qualification_attempts", run_id=f"in.({','.join(part)})", status="eq.failed",
                               select="run_id,domain,error_reason", order="run_id.asc,domain.asc",
                               limit=SELECT_PAGE_SIZE, offset=offset)
            for row in page:
                out.setdefault(row["run_id"], []).append(row.get("error_reason") or "other")
            offset += len(page)
            if len(page) < SELECT_PAGE_SIZE:
                break
    return out


# --- contacts (Hunter.io) --------------------------------------------------

def save_contacts(conn: SupabaseConn, domain: str, contacts: list[dict[str, Any]], source: str) -> int:
    if not contacts:
        return 0
    now = _iso(utcnow())
    rows = [{
        "domain": domain, "email": c["email"], "first_name": c.get("first_name"),
        "last_name": c.get("last_name"), "position": c.get("position"),
        "seniority": c.get("seniority"), "department": c.get("department"),
        "linkedin_url": c.get("linkedin_url"), "confidence": c.get("confidence"),
        "verification": c.get("verification"), "source": source, "found_at": now,
    } for c in contacts]
    conn.upsert("contacts", rows, on_conflict="domain,email")
    return len(rows)


def get_contacts(conn: SupabaseConn, domain: str) -> list[dict[str, Any]]:
    rows = conn.select("contacts", domain=f"eq.{domain}")
    return sorted(rows, key=_contact_priority, reverse=True)


def _contact_priority(contact: dict[str, Any]) -> tuple:
    """Most suitable first for a recruiting email (the same order Outreach uses to pick the recipient); never
    discards lower-ranked results. See ``contact_relevance``."""
    from . import contact_relevance
    return contact_relevance.sort_key(contact)


def has_contacts(conn: SupabaseConn, domain: str) -> bool:
    """Whether a contact that can actually be written to is stored (``recipients.usable``). A
    company holding only unusable addresses is looked up again by the next contact search."""
    return recipients.has_usable(conn.select("contacts", domain=f"eq.{domain}", select="email,verification"))


def has_acceptable_contact(conn: SupabaseConn, domain: str) -> bool:
    """Whether a contact is stored that can be written to and is not known to be unsuitable for a recruiting
    email (``contact_relevance.has_acceptable``). A company holding only a Benefits Manager is looked up again; one
    whose contact has no title on record is not (that is no evidence against the person)."""
    from . import contact_relevance
    return contact_relevance.has_acceptable(conn.select(
        "contacts", domain=f"eq.{domain}", select="email,verification,position,department,seniority,first_name,last_name"))


def contacts_by_domain(conn: SupabaseConn, domains: list[str]) -> dict[str, list[dict[str, Any]]]:
    if not domains:
        return {}
    rows = conn.select("contacts", domain=f"in.({','.join(domains)})", order="domain.asc,confidence.desc")
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["domain"], []).append(r)
    return out


def all_contacts(conn: SupabaseConn) -> list[dict[str, Any]]:
    """Every discovered contact, enriched with the company name/industry so
    the Contacts page can render a full table without a second round trip
    per row."""
    rows = conn.select("contacts", order="found_at.desc")
    if not rows:
        return []
    domains = sorted({r["domain"] for r in rows})
    companies = {
        c["domain"]: c
        for c in conn.select("companies", domain=f"in.({','.join(domains)})",
                              select="domain,name,industry,ats_provider")
    }
    out = []
    for r in rows:
        c = companies.get(r["domain"], {})
        out.append({**r, "company_name": c.get("name"), "industry": c.get("industry")})
    return out


# --- company research assessments ------------------------------------------

def next_research_assessment_version(conn: SupabaseConn, domain: str) -> int:
    rows = conn.select(
        "company_research_assessments", domain=f"eq.{domain}",
        select="assessment_version", order="assessment_version.desc", limit=1,
    )
    return int(rows[0]["assessment_version"]) + 1 if rows else 1


def save_research_assessment(conn: SupabaseConn, assessment: CompanyResearchAssessment) -> None:
    """Persist a versioned assessment and its evidence without changing core company fields."""
    row = assessment.model_dump(mode="json")
    evidence = row.pop("evidence")
    conn.upsert("company_research_assessments", [row], on_conflict="assessment_id")
    evidence_rows = [{
        **record,
        "assessment_id": assessment.assessment_id,
        "domain": assessment.domain,
    } for record in evidence]
    conn.upsert("company_evidence", evidence_rows, on_conflict="assessment_id,evidence_id")


def get_research_assessment(
    conn: SupabaseConn, assessment_id: str,
) -> Optional[CompanyResearchAssessment]:
    rows = conn.select("company_research_assessments", assessment_id=f"eq.{assessment_id}", limit=1)
    if not rows:
        return None
    row = rows[0]
    evidence = conn.select(
        "company_evidence", assessment_id=f"eq.{assessment_id}", order="retrieved_at.asc",
    )
    for record in evidence:
        record.pop("domain", None)
        record.pop("assessment_id", None)
    return CompanyResearchAssessment.model_validate({**row, "evidence": evidence})


def latest_research_assessment(
    conn: SupabaseConn, domain: str,
) -> Optional[CompanyResearchAssessment]:
    rows = conn.select(
        "company_research_assessments", domain=f"eq.{domain}",
        order="assessment_version.desc", limit=1,
    )
    return get_research_assessment(conn, rows[0]["assessment_id"]) if rows else None


def latest_research_assessment_summaries(
    conn: SupabaseConn, domains: list[str],
) -> dict[str, dict[str, Any]]:
    """Fetch only the latest assessment fields used by company-list filters."""
    unique_domains = list(dict.fromkeys(domains))
    if not unique_domains:
        return {}

    rows = conn.select(
        "company_research_assessments",
        domain=f"in.({','.join(unique_domains)})",
        select=(
            "assessment_id,domain,assessment_version,schema_version,source_run_id,"
            "readiness_status,assessed_at,category_assessments,hiring_model_assessments"
        ),
    )
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        domain = row["domain"]
        current = latest.get(domain)
        if current is None or int(row["assessment_version"]) > int(current["assessment_version"]):
            latest[domain] = row
    return latest


# --- suppression ---------------------------------------------------------

def load_suppression(conn: SupabaseConn) -> set[str]:
    return {r["domain"] for r in select_all(conn, "suppression", key="domain", select="domain")}


def add_suppression(conn: SupabaseConn, domain: str, reason: str) -> None:
    """suppression.domain has an FK into companies, so manually suppressing a
    domain that was never discovered/scored (the common case from Settings) would
    otherwise violate that constraint -- stub a minimal companies row first."""
    if get_company(conn, domain) is None:
        conn.upsert("companies", [{
            "domain": domain, "first_seen": _iso(utcnow()), "status": "suppressed",
        }], on_conflict="domain")
    conn.upsert("suppression", [{
        "domain": domain, "reason": reason, "added_at": _iso(utcnow()),
    }], on_conflict="domain")


def list_suppression(conn: SupabaseConn) -> list[dict[str, Any]]:
    """Every suppressed domain with its reason/date, enriched with the
    company name when known -- what the Settings page renders."""
    rows = conn.select("suppression", order="added_at.desc")
    if not rows:
        return []
    domains = sorted({r["domain"] for r in rows})
    companies = {
        c["domain"]: c["name"]
        for c in conn.select("companies", domain=f"in.({','.join(domains)})", select="domain,name")
    }
    return [{**r, "company_name": companies.get(r["domain"])} for r in rows]


def remove_suppression(conn: SupabaseConn, domain: str) -> None:
    conn.delete("suppression", domain=f"eq.{domain}")


# --- saved companies -----------------------------------------------------

def saved_domains(conn: SupabaseConn) -> set[str]:
    return {r["domain"] for r in conn.select("saved_companies", select="domain")}


def get_saved(conn: SupabaseConn) -> list[dict[str, Any]]:
    return conn.select("saved_companies", order="saved_at.desc")


def add_saved(conn: SupabaseConn, domain: str, run_id: Optional[str], note: Optional[str]) -> None:
    conn.upsert("saved_companies", [{
        "domain": domain, "saved_from_run": run_id, "note": note, "saved_at": _iso(utcnow()),
    }], on_conflict="domain")


def remove_saved(conn: SupabaseConn, domain: str) -> None:
    conn.delete("saved_companies", domain=f"eq.{domain}")


# --- API usage tracking (Settings > Usage tab) ----------------------------

def insert_api_usage(conn: SupabaseConn, rows: list[dict[str, Any]]) -> None:
    """Plain insert, not upsert -- every call is its own row, there is no
    natural conflict key to dedupe on. Called only by usage_tracker.py."""
    if not rows:
        return
    conn._check(conn._client.post("/api_usage", json=rows))


def insert_diagnostic_event(conn: SupabaseConn, row: dict[str, Any]) -> None:
    conn._check(conn._client.post("/research_diagnostic_events", json=row))


# What the Usage tab adds up. error_details, the one large column, is not among them.
# The added cost/token columns are included so the AI Usage panel can total and
# break them down; still no prompt/response text column exists to read.
_API_USAGE_COLUMNS = ("id,created_at,provider,success,error_kind,retry_count,prompt_tokens,completion_tokens,"
                      "total_tokens,latency_ms,agent,model,response_model,stage,campaign_id,request_id,"
                      "attempt_no,thinking_tokens,cached_tokens,tool_tokens,grounding_requests,"
                      "est_input_tokens,est_cost_usd,pricing_version,call_kind,domain,run_id")

# The detail columns the paginated request log shows (adds domain/run; still no bodies).
_API_USAGE_LOG_COLUMNS = _API_USAGE_COLUMNS + ",status_code,prompt_chars,response_chars"


def api_usage_since(conn: SupabaseConn, since_iso: str, run_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Every call recorded since `since_iso`, oldest first. Read in pages: one request is cut at the server's row
    cap (1000), which used to make the totals stop at the first thousand calls."""
    return select_all(conn, "api_usage", key="id", select=_API_USAGE_COLUMNS, created_at=f"gte.{since_iso}",
                      **_run_filter(run_id))


def _run_filter(run_id: Optional[str]) -> dict[str, str]:
    return {"run_id": f"eq.{run_id}"} if run_id else {}


def api_usage_between(conn: SupabaseConn, since_iso: Optional[str], until_iso: Optional[str],
                      run_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Every call in the [since, until) window, oldest first, paged. Either bound
    may be None (open-ended). Used by the AI Usage panel's date-range filter."""
    filters: dict[str, Any] = _run_filter(run_id)
    if since_iso and until_iso:
        # PostgREST AND of two bounds on one column.
        filters["and"] = f"(created_at.gte.{since_iso},created_at.lt.{until_iso})"
    elif since_iso:
        filters["created_at"] = f"gte.{since_iso}"
    elif until_iso:
        filters["created_at"] = f"lt.{until_iso}"
    return select_all(conn, "api_usage", key="id", select=_API_USAGE_COLUMNS, **filters)


def api_usage_log_page(
    conn: SupabaseConn,
    *,
    since_iso: Optional[str] = None,
    until_iso: Optional[str] = None,
    before_id: Optional[int] = None,
    limit: int = 100,
    provider: Optional[str] = None,
    agent: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    domain: Optional[str] = None,
    run_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    success: Optional[bool] = None,
) -> list[dict[str, Any]]:
    """One page of the request log, newest first, keyset-paginated on id (never
    OFFSET on a growing table). Pass the previous page's smallest id as
    ``before_id`` for the next page. Bounded page size keeps egress small."""
    limit = max(1, min(int(limit), 500))
    filters: dict[str, Any] = {
        "order": "id.desc",
        "limit": str(limit),
        "select": _API_USAGE_LOG_COLUMNS,
    }
    conds: list[str] = []
    if since_iso:
        conds.append(f"created_at.gte.{since_iso}")
    if until_iso:
        conds.append(f"created_at.lt.{until_iso}")
    if before_id is not None:
        conds.append(f"id.lt.{int(before_id)}")
    if conds:
        filters["and"] = "(" + ",".join(conds) + ")"
    from .usage_insights import provider_filters
    filters.update(provider_filters(provider))
    if agent:
        filters["agent"] = f"eq.{agent}"
    if stage:
        filters["stage"] = f"eq.{stage}"
    if model:
        filters["model"] = f"eq.{model}"
    if domain:
        filters["domain"] = f"eq.{domain}"
    if run_id:
        filters["run_id"] = f"eq.{run_id}"
    if campaign_id:
        filters["campaign_id"] = f"eq.{campaign_id}"
    if success is not None:
        filters["success"] = f"is.{str(success).lower()}"
    return conn.select("api_usage", **filters)


def hunter_searches_since(conn: SupabaseConn, domain: str, since_iso: str) -> list[str]:
    """When Hunter was successfully searched for ``domain`` since ``since_iso``, newest first. Read from
    ``api_usage`` (one row per Hunter call, written best-effort): it is how a later contact search knows a
    company was already looked up, without a table of its own."""
    rows = conn.select("api_usage", provider="eq.hunter", call_kind="eq.domain_search", domain=f"eq.{domain}",
                       select="created_at,success", order="created_at.desc", limit=50)
    cutoff = datetime.fromisoformat(since_iso.replace("Z", "+00:00"))
    found = []
    for row in rows:
        try:
            when = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if row.get("success") and when >= cutoff:
            found.append(str(row["created_at"]))
    return found


def hunter_search_steps_since(conn: SupabaseConn, domain: str, since_iso: str) -> dict[str, int]:
    """Which step of the search ladder each recorded Hunter search was, by its timestamp, for searches that recorded
    one (``contacts._search`` puts it in ``error_details.lookup_step``). Older rows carry none and are absent."""
    rows = conn.select("api_usage", provider="eq.hunter", call_kind="eq.domain_search", domain=f"eq.{domain}",
                       select="created_at,success,error_details", order="created_at.desc", limit=50)
    out: dict[str, int] = {}
    for row in rows:
        details = row.get("error_details")
        step = details.get("lookup_step") if isinstance(details, dict) else None
        if row.get("success") and isinstance(step, int):
            out[str(row["created_at"])] = step
    return out


def hunter_search_count_since(conn: SupabaseConn, since_iso: str) -> int:
    """How many Hunter searches ``api_usage`` has on record since ``since_iso`` (one row per request,
    written best-effort, so it can undercount a search that was never recorded but never invents one).

    Read a page at a time (``select_all``, keyed on the unique ``id``) until an empty page, so a month with
    more rows than one response may carry -- a server cap such as Supabase's default 1,000 -- is counted in
    full. A single capped read would report the cap as the month's usage and make the quota look unspent."""
    # A domain search and a name-based lookup each cost a credit, so both count (two exact reads, each paged).
    total = 0
    for kind in ("domain_search", "email_finder"):
        total += len(select_all(conn, "api_usage", key="id", select="id", provider="eq.hunter",
                                call_kind=f"eq.{kind}", created_at=f"gte.{since_iso}"))
    return total


def api_usage_all(conn: SupabaseConn, run_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Same as api_usage_since but with no lower time bound -- the Usage tab's
    "All Time" filter. Kept as its own function (rather than an Optional
    since_iso on api_usage_since) so every existing call site's signature is
    untouched."""
    return select_all(conn, "api_usage", key="id", select=_API_USAGE_COLUMNS, **_run_filter(run_id))


def usage_runs(conn: SupabaseConn) -> list[dict[str, Any]]:
    """Every saved run, newest first, for the usage filter: names and dates only."""
    rows = select_all(conn, "runs", key="run_id", select="run_id,label,started_at")
    return sorted(rows, key=lambda r: str(r.get("started_at") or ""), reverse=True)
