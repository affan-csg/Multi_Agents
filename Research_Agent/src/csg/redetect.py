"""Re-detect the job sources of companies whose stored record cannot say why they have no ATS.

A company researched before detection kept its evidence has no ``_ats_detection`` record: nothing says whether
its careers page was blocked, script-drawn, linked an unsupported vendor or simply has no board. This reads
those companies' job sources again, over plain HTTP (and a browser for a script-drawn page, where one is
installed), with the pipeline's own detection and job discovery, and APPENDS what it saw.

What it never does, so it is safe to run on companies whose research, scores and history are final:

* no model call, no Hunter call, no grounded search (job discovery is given no searcher), no email;
* nothing already stored is changed: the result is a new entry in ``research_outcomes["_ats_redetections"]``
  (the newest ``MAX_KEPT`` are kept), beside the old record. ``ats_provider``, ``hiring_signal``, scores,
  qualifications, job postings, contacts and the Outreach hand-off are not touched, so a company never
  gains or loses a score because it was re-detected. The next ordinary run counts what it finds the usual way;
* a company whose source refused or throttled us recently is not asked again until a cool-down has passed
  (``COOLDOWN_HOURS``; a record with no time uses when the company was last checked), and inside a run a host
  that refuses twice is not asked a third time (``ats.diagnostics.host_blocked``). There is no override;
* the same ownership rules as a normal run: a board counts only when the company's own page links it or it
  proves it is the company's, and an opening is listed here only if job discovery verified it.

``source_access`` reads the newest of this record and ``_ats_detection``, so the company page and the audit
explain the company from the latest evidence.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

from . import ats, db, research_jobs, source_access
from .ats import diagnostics
from .job_display import describe_posting
from .jobs_discovery import discover_jobs

KEY = db.REDETECTIONS_KEY
MAX_KEPT = 10
MAX_POSTINGS_KEPT = 25
MAX_NOTE = 400

COOLDOWN_HOURS = source_access.COOLDOWN_HOURS
DEFAULT_COOLDOWN_HOURS = source_access.DEFAULT_COOLDOWN_HOURS

MISSING_EVIDENCE = "missing_evidence"
UNCONFIRMED = "unconfirmed"
# Companies whose careers page links a kind of board Research reads now but was recorded before it could
# (an ADP Workforce Now board, a Gem, JazzHR or TriNet Hire board): ``source_access.audit``'s adapter_available.
ADAPTER_AVAILABLE = "adapter_available"
SCOPES = (MISSING_EVIDENCE, UNCONFIRMED, ADAPTER_AVAILABLE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


history = source_access.redetections
latest_evidence = source_access.latest_evidence


# --------------------------------------------------------------------------
# which companies, and when it is too soon
# --------------------------------------------------------------------------

def select(rows: Iterable[dict[str, Any]], scope: str = MISSING_EVIDENCE) -> list[dict[str, Any]]:
    """The stored companies to re-detect. ``missing_evidence`` (the default): no job signal and no record of what
    detection saw. ``unconfirmed``: every company with no confirmed job signal, whatever its record says.
    ``adapter_available``: of those, the ones whose careers page links a board Research reads now but whose record
    was made before it could (``source_access.audit``)."""
    chosen = []
    for row in rows:
        outcomes = row.get("research_outcomes") or {}
        if row.get("hiring_signal") == "confirmed" or row.get("ats_provider") and row.get("hiring_signal") != "unknown":
            continue
        if scope == MISSING_EVIDENCE and (isinstance(outcomes.get(diagnostics.KEY), dict) or history(outcomes)):
            continue
        if scope == ADAPTER_AVAILABLE:
            found = source_access.audit(row)
            if ADAPTER_AVAILABLE not in (found["category"], *found["also"]):
                continue
        chosen.append(row)
    return chosen


def cooldown_until(row: dict[str, Any], now: Optional[datetime] = None) -> Optional[datetime]:
    """When a source that refused or throttled us may be asked again, or None if none is cooling down.
    From the host's own blocked time when it was recorded; else from when the record was made (a re-detection's
    time, then when the company was last checked)."""
    now = now or _now()
    outcomes = row.get("research_outcomes") or {}
    record = latest_evidence(outcomes) or {}
    recorded_at = _parse(record.get("at")) or _parse(row.get("last_checked"))
    stops: list[tuple[int, Optional[datetime]]] = []
    for entry in (record.get("blocked_hosts") or {}).values():
        if isinstance(entry, dict) and isinstance(entry.get("status"), int):
            stops.append((entry["status"], _parse(entry.get("at")) or recorded_at))
    if not stops:
        # An older record that says only that pages were refused or throttled.
        found = source_access.access_status(outcomes)
        if found and found["status"] in (source_access.BLOCKED_403, source_access.RATE_LIMITED, source_access.ACCESS_DENIED):
            stops.append((found.get("http_status") or 403, recorded_at))
    until = None
    for status, at in stops:
        if at is None:
            continue
        end = at + timedelta(hours=COOLDOWN_HOURS.get(status, DEFAULT_COOLDOWN_HOURS))
        if end > now and (until is None or end > until):
            until = end
    return until


# --------------------------------------------------------------------------
# one company
# --------------------------------------------------------------------------

def _posting_summary(posting: Any) -> dict[str, Any]:
    shown = describe_posting(posting)
    return {k: v for k, v in {
        "title": posting.title, "location": posting.location, "url": posting.url,
        "source_label": shown["source_label"], "url_kind": shown["url_kind"],
        "external_id": posting.external_id, "posted_at": posting.posted_at.isoformat() if posting.posted_at else None,
    }.items() if v}


async def redetect(fetcher: Any, company: Any, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Read one company's job sources again and return the record to append. Works on a copy: the company
    given is not changed, and nothing is written here."""
    work = company.model_copy(deep=True)
    with diagnostics.recording() as log:
        found = await ats.detect_for_company(fetcher, work, lead_urls=research_jobs.lead_urls(work))
        result = await discover_jobs(fetcher, work, found)         # no searcher: no grounded search, no model
    record = diagnostics.summarize(log, ats_result=found, recorded_provider=result.ats_provider,
                                   ledger=getattr(result, "ledger", None))
    counted = [p for p in result.postings
               if (p.raw.get("_csg_validation") or {}).get("current") == "verified"]
    record.update({
        "at": (now or _now()).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "redetect",
        "result": {
            "outcome": getattr(result, "outcome", None), "hiring_signal": result.hiring_signal,
            "method": result.method, "ats_provider": result.ats_provider, "ats_token": result.ats_token,
            "ats_detected_by": result.ats_detected_by, "careers_url": result.careers_url,
            "verified": len(counted), "unverified": result.unverified,
            "postings": [_posting_summary(p) for p in counted[:MAX_POSTINGS_KEPT]],
            "notes": (result.notes or "")[:MAX_NOTE] or None,
            # Why no role was confirmed and what the careers page showed, so this re-check can be explained on its
            # own (the run's ledger describes sources read before it).
            "causes": (getattr(result, "ledger", None) or {}).get("causes") or None,
            "careers_page": {k: v for k, v in (((getattr(result, "ledger", None) or {}).get("stages") or {})
                                               .get("careers_page") or {}).items() if k in ("status", "states_none")}
                            or None,
        },
    })
    record["result"] = {k: v for k, v in record["result"].items() if v not in (None, "", [])}
    return record


def append(conn: Any, domain: str, record: dict[str, Any]) -> int:
    """Add one re-detection to a stored company, keeping every earlier one (the newest ``MAX_KEPT``). Only
    ``research_outcomes`` is written, and only its ``_ats_redetections`` entry changes: the row is read just
    before, so whatever else a run saved meanwhile is kept. Returns how many are stored now."""
    rows = conn.select("companies", domain=f"eq.{domain}", select="research_outcomes", limit=1)
    if not rows:
        raise LookupError(f"{domain} is not a stored company")
    outcomes = dict(rows[0].get("research_outcomes") or {})
    kept = [*history(outcomes), record][-MAX_KEPT:]
    outcomes[KEY] = {"entries": kept}
    conn.update("companies", {"research_outcomes": outcomes}, domain=f"eq.{domain}")
    return len(kept)


# --------------------------------------------------------------------------
# the batch
# --------------------------------------------------------------------------

async def run(
    fetcher: Any, conn: Any, rows: list[dict[str, Any]], *, apply: bool = False, limit: Optional[int] = None,
    now: Optional[datetime] = None, report: Optional[Callable[[dict[str, Any]], None]] = None,
) -> list[dict[str, Any]]:
    """Re-detect ``rows`` (``select``'s answer, with ``domain`` and ``research_outcomes``), one at a time so no
    host sees two requests at once. A company cooling down is reported and skipped. Nothing is written unless
    ``apply``; a failure on one company is reported and the rest go on."""
    now = now or _now()
    summary: list[dict[str, Any]] = []
    for row in rows[:limit]:
        domain = row["domain"]
        item: dict[str, Any] = {"domain": domain}
        cool = cooldown_until(row, now)
        if cool is not None:
            item.update(state="cooling_down", retry_after=cool.strftime("%Y-%m-%dT%H:%M:%SZ"))
        else:
            try:
                company = db.get_company(conn, domain)
                if company is None:
                    raise LookupError("not a stored company")
                record = await redetect(fetcher, company, now=now)
            except Exception as exc:
                item.update(state="failed", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            else:
                result = record.get("result") or {}
                item.update(state="applied" if apply else "found", record=record, outcome=result.get("outcome"),
                            provider=result.get("ats_provider"), verified=result.get("verified", 0))
                if apply:
                    try:
                        item["stored"] = append(conn, domain, record)
                    except Exception as exc:
                        item.update(state="failed", error=f"could not store: {type(exc).__name__}: {str(exc)[:200]}")
        summary.append(item)
        if report:
            report(item)
    return summary
