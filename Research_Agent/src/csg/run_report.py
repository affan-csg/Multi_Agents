"""A run's counters are about the whole run, not about the segment that finished it.

A worker that stops partway leaves its scored companies behind, and the worker that
takes over skips them (``pipeline.run``: ``already_scored_in_this_run``). Its own
counters then describe only what it did itself: a run of 20 scored companies reported
``scored: 1``, no ATS and one job-discovery outcome.

``recover_prior_results`` adds what those skipped companies contributed, read from the
rows the earlier segment persisted (their score, their job-discovery ledger, their
postings), by the same rules ``pipeline._process_one`` counts a company by. It only
reads. A run no one interrupted skips nothing, so nothing is added and the counters
are exactly what they were.

Nothing is estimated. Every figure here is a fact the earlier segment saved. One that was
not saved (the "no ATS board detected" fact of a company scored before detection recorded
it) is counted as unavailable (``Stats.no_ats_unavailable``) and the run reports that
figure as unavailable, never as a partial count or a guess from another field.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from . import db

LEDGER_KEY = "_job_discovery"
DETECTION_KEY = "_ats_detection"
_CHUNK = 40
# Only the two records the counters need are asked for: research_outcomes is far too large to read whole.
_LEDGER_COLUMN = f"ledger:research_outcomes->{LEDGER_KEY}"
_DETECTED_COLUMN = f"detected:research_outcomes->{DETECTION_KEY}->board_detected"


def _chunks(items: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(items), _CHUNK):
        yield items[start:start + _CHUNK]


def _stored(row: dict[str, Any], alias: str, key: str) -> dict[str, Any]:
    """A sub-record of ``research_outcomes``: projected under ``alias`` when the database
    can, else read from the whole column."""
    value = row.get(alias)
    if not isinstance(value, dict):
        outcomes = row.get("research_outcomes")
        value = outcomes.get(key) if isinstance(outcomes, dict) else None
    return value if isinstance(value, dict) else {}


def _board_detected(row: dict[str, Any]) -> Optional[bool]:
    """Whether detection found a board for this company, as saved with its detection record;
    None when the record does not say (an older company)."""
    value = row.get("detected")
    if not isinstance(value, bool):
        outcomes = row.get("research_outcomes")
        record = outcomes.get(DETECTION_KEY) if isinstance(outcomes, dict) else None
        value = record.get("board_detected") if isinstance(record, dict) else None
    return value if isinstance(value, bool) else None


def _read(conn: Any, table: str, domains: list[str], select: str, **filters: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for part in _chunks(domains):
        for row in conn.select(table, domain=f"in.({','.join(part)})", select=select, **filters):
            found[row["domain"]] = row
    return found


def recover_prior_results(conn: Any, run_id: str, domains: list[str], stats: Any) -> int:
    """Count, into ``stats``, the companies an earlier segment of this run already scored.

    Returns how many were counted. ``stats`` is a ``pipeline.Stats``: its scored, tier,
    disqualification, job-discovery, ATS and requisition counters gain what these
    companies contributed, and each one's ``already_scored_in_this_run`` placeholder in
    ``company_outcomes`` is replaced by the outcome it had when it was scored."""
    wanted = list(dict.fromkeys(domains))
    if not wanted:
        return 0
    scores = _read(conn, "scores", wanted, "domain,score,tier,metrics", run_id=f"eq.{run_id}")
    columns = ("domain,status,dq_reason,ats_provider,ats_detected_by,job_discovery_method,hiring_signal")
    try:
        companies = _read(conn, "companies", list(scores), f"{columns},{_LEDGER_COLUMN},{_DETECTED_COLUMN}")
    except db.SupabaseError:
        # A database that cannot project inside the record: read the record whole instead.
        companies = _read(conn, "companies", list(scores), f"{columns},research_outcomes")
    placeholders = {o.get("domain") for o in stats.company_outcomes
                    if o.get("outcome") == "skipped" and o.get("reason") == "already_scored_in_this_run"}
    recovered: list[dict[str, Any]] = []
    counted = 0
    for domain in wanted:
        score, company = scores.get(domain), companies.get(domain)
        if score is None or company is None:
            continue        # nothing was persisted for it: the placeholder stays, and says so
        ledger = _stored(company, "ledger", LEDGER_KEY)
        method = company.get("job_discovery_method") or "unknown"
        signal = company.get("hiring_signal") or "unknown"
        postings = [p for p in db.get_postings(conn, domain) if db.seen_by_run(p, run_id)]
        current = [p for p in postings if db.is_validated_current_posting(p)]

        stats.job_discovery_methods[method] = stats.job_discovery_methods.get(method, 0) + 1
        outcome = ledger.get("outcome")
        if outcome:
            stats.job_discovery_outcomes[outcome] = stats.job_discovery_outcomes.get(outcome, 0) + 1
        if signal == "unknown":
            stats.hiring_signal_unknown += 1
        # "No board detected" is what detection itself said, saved with its record. The recorded
        # provider is not a stand-in: job discovery may settle on a board detection did not find.
        # A company saved before that fact was recorded is counted as unavailable, never guessed.
        detected = _board_detected(company)
        if detected is None:
            stats.no_ats_unavailable += 1
        elif not detected:
            stats.no_ats += 1
        if method == "ats":
            # The same test the live count uses: the method job discovery settled on.
            stats.ats_found += 1
            origin = company.get("ats_detected_by") or "?"
            stats.detected_by[origin] = stats.detected_by.get(origin, 0) + 1
            provider = company.get("ats_provider")
            stats.providers[provider] = stats.providers.get(provider, 0) + 1
        stats.reqs_fetched += len(postings)
        stats.reqs_verified += len(current)
        stats.reqs_unverified += len(postings) - len(current)
        if signal != "unknown" and not postings:
            stats.no_reqs += 1

        job_data_reason = None
        if not current:
            if signal == "unknown":
                job_data_reason = "no_confirmed_job_signal"
            elif not postings:
                job_data_reason = "no_open_postings"
            else:
                job_data_reason = "no_validated_current_postings"
        entry: dict[str, Any] = {
            "domain": domain,
            "job_data_available": bool(current),
            "job_data_reason": job_data_reason,
            "job_discovery_method": method,
            "hiring_signal": signal,
            "posting_count": len(current),
            "scored_before_restart": True,
        }
        if outcome:
            entry["job_discovery_outcome"] = outcome
            entry["unverified_postings"] = ledger.get("unverified", len(postings) - len(current))
        if company.get("status") == "disqualified":
            reason = company.get("dq_reason") or "icp_disqualification"
            stats.disqualified += 1
            key = reason.split("(")[0].strip()
            stats.dq_reasons[key] = stats.dq_reasons.get(key, 0) + 1
            entry.update({"outcome": "disqualified", "reason": reason})
        else:
            stats.scored += 1
            tier = score.get("tier")
            if tier in stats.tiers:
                stats.tiers[tier] += 1
            entry.update({"outcome": "scored", "reason": "score_created"})
            if (score.get("metrics") or {}).get("research_incomplete"):
                entry["research_incomplete"] = True
        recovered.append(entry)
        counted += 1

    if recovered:
        done = {entry["domain"] for entry in recovered}
        stats.company_outcomes[:] = [o for o in stats.company_outcomes
                                     if not (o.get("domain") in done and o.get("domain") in placeholders)]
        stats.company_outcomes.extend(recovered)
    return counted
