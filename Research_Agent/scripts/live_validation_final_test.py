"""Capped live validation of the Final Test companies (no database, no scoring).

    python scripts/live_validation_final_test.py --rehearse --cap 3 --domains pindrop.com   # no model spend
    python scripts/live_validation_final_test.py --live --approved                          # real Gemini requests

What it does, per company, two companies at a time (``--concurrency``):
  1. builds the Company in memory from the discovery hint (name, industry, region),
  2. runs ``research.enrich_company_firmographics`` exactly as the worker does
     (site first, four stages, two follow-ups), with the same per-request timeout
     and late-reply grace,
  3. runs the official-site profiling pass that follows enrichment in a live run,
  4. finds the job board and reads its openings (HTTP only; ``--jobs`` in a rehearsal),
  5. measures every tracked field and writes the company, replies and events to disk.

What it never does: score, qualify, look up contacts, hand off to Outreach, write a
database row, run a migration, or call any provider except the Gemini host.

Safeguards (all enforced in this process, below the research code):
  * the Supabase, Hunter, Groq, Tavily, Anthropic and extra Gemini variables are blanked
    before ``csg`` is imported, and ``call_budget`` refuses those hosts at the HTTP layer;
  * every request to a googleapis.com host takes a slot in a durable on-disk ledger
    *before* it is sent; a request past the cap is refused and never leaves the machine;
  * the shared Gemini scheduler (a production Supabase row) is replaced by a local stub;
  * the diagnostic and api_usage sinks write to local files, not Supabase.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

from dotenv import dotenv_values  # noqa: E402

OUT = ROOT / "data" / "live_validation"
ORDER = ("onetrust.com", "beyondtrust.com", "pindrop.com", "secureworks.com",
         "apptega.com", "cyble.com", "fullstory.com")  # the Final Test's own order
APPROVED_CAP = 64
PER_COMPANY = 8  # four stages + two follow-ups, and room for two of them to be asked again
MARKET = ("products", "customers", "partnerships", "recent_news", "initiatives", "stated_challenges")
ACCEPTED = {"accepted_and_mapped", "accepted"}
# An accepted value is in exactly one of these classes. "model_reported" is accepted on the model's word
# with a source URL and is NOT verified: it is never counted with the grounded or verified classes.
PATHS = ("page_verified", "own_site", "grounded", "model_reported")
MODEL_REPORTED_LABEL = "reported by the model \u2014 not verified"


def _environment(live: bool) -> None:
    """Set before ``csg`` is imported: its own .env loading never overrides a variable already set."""
    key = "offline-fake"
    if live:
        key = (dotenv_values(ROOT / ".env").get("GEMINI_API_KEY") or "").strip()
        if not key:
            raise SystemExit("GEMINI_API_KEY is not set in Research_Agent/.env")
    for name in ("RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "HUNTER_API_KEY",
                 "OUTREACH_API_BASE", "TAVILY_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
                 "GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
        os.environ[name] = ""
    os.environ["GEMINI_API_KEY"] = key


class HardStop(RuntimeError):
    """A request was refused by the cap: stop researching that company."""


def _reground_report(company: Any) -> dict[str, Any]:
    """What the independent re-ask did for this company, from the records it keeps."""
    outcomes = company.research_outcomes
    records = outcomes.get("_reground") or {}
    fields: dict[str, dict[str, Any]] = {}
    for field, outcome in outcomes.items():
        if field.startswith("_") or not isinstance(outcome, dict):
            continue
        if outcome.get("regrounded"):
            fields[field] = {"result": "accepted", "first_candidate": outcome["regrounded"].get("replaced_candidate")}
        elif outcome.get("reground"):
            again = outcome["reground"]
            fields[field] = {"result": again.get("result"), "second_candidate": again.get("second_candidate"),
                             "first_candidate": (outcome.get("candidate") or {}).get("value")}
    return {"records": records, "fields": fields,
            "requests": sum(int((r or {}).get("calls") or 0) for r in records.values()),
            "asked": sum(len((r or {}).get("fields") or []) for r in records.values()),
            "accepted": sum(1 for f in fields.values() if f["result"] == "accepted")}


def _install_local_sinks(folder: Path) -> None:
    """Nothing the research code logs may reach a production table."""
    from csg import db, diagnostics, gemini_queue, usage_tracker

    lock = threading.Lock()
    events = folder / "events.jsonl"

    def write(row: dict[str, Any]) -> None:
        with lock, events.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, default=str) + chr(10))

    diagnostics._write_event = write
    diagnostics._persist_event = write
    usage_tracker._write_row = lambda row: write({"event": "api_usage", **row})
    usage_tracker._persist_row = usage_tracker._write_row
    gemini_queue._reserve = lambda: {"wait_seconds": 0.0, "current_rpm": 0.0}
    gemini_queue._record = lambda *a, **k: {"current_rpm": 0.0}

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("this validation never opens a database connection")

    db.connect = refuse
    db.SupabaseConn.__init__ = refuse


BLOCKED_ATTEMPTS: list[str] = []   # every network attempt a rehearsal refused (never used in live mode)


def _refused(kind: str, target: Any) -> str:
    message = f"rehearsal is network-isolated: {kind} {target} refused"
    BLOCKED_ATTEMPTS.append(f"{kind} {target}")
    return message


def _offline_transport():
    """Rehearsal only: the model host answers with an empty JSON object and every other host is
    refused (an unreachable site, exactly as a dead host looks to the research code). Nothing leaves
    the process. Live mode never calls this."""
    import httpx
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def canned(request):
        return httpx.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "{}"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"totalTokenCount": 1}}, request=request)

    def handle(transport, request):
        if request.url.host.endswith("googleapis.com"):
            return canned(request)
        raise httpx.ConnectError(_refused("http", request.url.host), request=request)

    async def handle_async(transport, request):
        if request.url.host.endswith("googleapis.com"):
            return canned(request)
        raise httpx.ConnectError(_refused("http", request.url.host), request=request)

    httpx.HTTPTransport.handle_request = handle
    httpx.AsyncHTTPTransport.handle_async_request = handle_async


def _block_network() -> None:
    """Rehearsal only: refuse every outbound socket, whatever library opens it (httpx, requests, aiohttp,
    urllib, raw sockets) and every name lookup, so no host can be reached even by code that bypasses the
    httpx transport. Only the loopback pair the event loop makes for itself (socket.socketpair) is allowed."""
    import socket
    import threading

    own = threading.local()
    real_socketpair = socket.socketpair
    real_connect, real_connect_ex, real_sendto = socket.socket.connect, socket.socket.connect_ex, socket.socket.sendto

    def socketpair(*args, **kwargs):
        own.inside = True
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            own.inside = False

    def getaddrinfo(host, *args, **kwargs):
        raise socket.gaierror(11001, _refused("lookup", host))

    def internet(sock) -> bool:
        return sock.family in (socket.AF_INET, socket.AF_INET6) and not getattr(own, "inside", False)

    def connect(sock, address):
        if internet(sock):
            raise OSError(_refused("connect", address))
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if internet(sock):
            _refused("connect_ex", address)
            return 10061
        return real_connect_ex(sock, address)

    def sendto(sock, *args):
        if internet(sock):
            raise OSError(_refused("sendto", args[-1]))
        return real_sendto(sock, *args)

    socket.socketpair, socket.getaddrinfo = socketpair, getaddrinfo
    socket.socket.connect, socket.socket.connect_ex, socket.socket.sendto = connect, connect_ex, sendto


def _tracked_fields() -> tuple[str, ...]:
    from csg.discovery import research
    seen: dict[str, None] = {}
    for fields in research._STAGE_FIELDS.values():
        for field in fields:
            seen[field] = None
    return tuple(seen)


def _status_of(outcome: Any) -> str:
    if not isinstance(outcome, dict):
        return "absent"
    status = outcome.get("status") or "absent"
    if status in ACCEPTED:
        return "accepted"
    if status == "found_but_rejected" and outcome.get("candidate"):
        return "candidate"
    return status


def _value_text(value: Any, limit: int = 220) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)[:limit]


def measure(company: Any, *, seconds: float, reason: Any, requests: list[dict[str, Any]]) -> dict[str, Any]:
    outcomes = company.research_outcomes
    tracked = _tracked_fields()
    statuses = {f: _status_of(outcomes.get(f)) for f in tracked}
    path: dict[str, str] = {}
    for field in tracked:
        outcome = outcomes.get(field)
        if statuses[field] == "accepted" and isinstance(outcome, dict):
            verification = outcome.get("verification") or ""
            path[field] = ("page_verified" if verification == "page_verified"
                           else "own_site" if verification == "official_site_fetch"
                           else "model_reported" if verification == "model_reported" else "grounded")
    candidates = []
    for field, outcome in outcomes.items():
        if isinstance(outcome, dict) and outcome.get("candidate"):
            c = outcome["candidate"]
            candidates.append({"field": field, "reason_code": c.get("reason_code"),
                               "value": _value_text(c.get("value"), 160), "source_url": c.get("source_url")})
    audit = []
    for field, how in path.items():
        if how != "page_verified":
            continue
        outcome = outcomes[field]
        evidence = [e for e in company.research_evidence if isinstance(e, dict) and e.get("field") == field
                    and e.get("verification_path") == "page_verified"]
        audit.append({"field": field, "page": (outcome.get("page_verified") or {}).get("url"),
                      "own_site": (outcome.get("page_verified") or {}).get("own_site"),
                      "value": _value_text(outcome.get("value") if outcome.get("value") is not None
                                           else (evidence[0].get("claim") if evidence else None)),
                      "passage": (evidence[0].get("excerpt") if evidence else "")[:300],
                      "page_check": (evidence[0].get("page_check") or {}).get("result") if evidence else None})
    reported = []
    for field, how in path.items():
        if how != "model_reported":
            continue
        outcome = outcomes[field]
        detail = outcome.get("model_reported") if isinstance(outcome.get("model_reported"), dict) else {}
        evidence = [e for e in company.research_evidence if isinstance(e, dict) and e.get("field") == field
                    and e.get("model_reported")]
        reported.append({"field": field, "label": MODEL_REPORTED_LABEL, "confidence": outcome.get("confidence"),
                         "value": _value_text(outcome.get("value") if outcome.get("value") is not None
                                              else (evidence[0].get("claim") if evidence else None)),
                         "source_url": detail.get("source_url") or (evidence[0].get("source_url") if evidence else None),
                         "excerpt": (evidence[0].get("excerpt") if evidence else "")[:300],
                         "grounding_reason_code": detail.get("grounding_reason_code")})
    by_path = {name: sum(1 for how in path.values() if how == name) for name in PATHS}
    market = {}
    for field in MARKET:
        outcome = outcomes.get(field)
        market[field] = {"status": statuses[field], "path": path.get(field),
                         "value": _value_text(outcome.get("value")) if isinstance(outcome, dict) and
                         statuses[field] == "accepted" else None,
                         "candidate": _value_text(outcome["candidate"].get("value")) if isinstance(outcome, dict)
                         and outcome.get("candidate") else None}
    metrics = outcomes.get("_metrics") or {}
    stages = []
    for item in metrics.get("stage_metrics") or []:
        replies = item.get("replies") or []
        stages.append({"stage": item.get("stage"), "calls": item.get("calls"), "reason": item.get("reason"),
                       "seconds": round((item.get("elapsed_ms") or 0) / 1000, 1),
                       "replies": [{k: r.get(k) for k in ("grounded", "chunks", "supports", "queries",
                                                         "finish_reasons", "text_length", "thinking_tokens",
                                                         "answer_tokens", "prompt_tokens", "replayed")
                                    if k in r} for r in replies],
                       "retry_error": item.get("retry_error")})
    site = outcomes.get("_site_profile") or {}
    return {
        "domain": company.domain, "seconds": round(seconds, 1), "enrich_reason": reason,
        "requests": requests, "request_count": len(requests),
        "counts": dict(Counter(statuses.values())), "statuses": statuses,
        "accepted": sum(1 for s in statuses.values() if s == "accepted"),
        "accepted_by_path": by_path, "accepted_path_by_field": path,
        "model_reported": {"label": MODEL_REPORTED_LABEL, "count": by_path["model_reported"], "fields": reported},
        "candidates": candidates, "page_verified_audit": audit, "reground": _reground_report(company), "market": market, "stages": stages,
        "gap_attempts": metrics.get("gap_attempts"),
        "site": {"status": site.get("status"), "pages": site.get("pages_read") or site.get("pages"),
                 "redirects_to": (outcomes.get("_identity") or {}).get("redirects_to")},
        "summary": {k: (outcomes.get("_summary") or {}).get(k) for k in ("status", "counts", "stage_failures")},
    }


async def research_job_boards(company: Any) -> dict[str, Any]:
    """The job-board step a live run takes after research. Public pages only, no model call."""
    from csg import ats, db, job_intelligence
    from csg.http import Fetcher
    from csg.jobs_discovery import discover_jobs

    async with Fetcher(user_agent="CSGResearchBot/1.0 (company research)") as fetcher:
        found = await ats.detect_for_company(fetcher, company)
        result = await discover_jobs(fetcher, company, found)
    company.ats_provider, company.ats_token = result.ats_provider, result.ats_token
    company.careers_url = result.careers_url or company.careers_url
    company.hiring_signal = result.hiring_signal
    current = [p for p in result.postings if db.is_validated_current_posting(p)]
    intelligence = job_intelligence.build(current, db.utcnow())
    if intelligence:
        company.research_outcomes["_job_intelligence"] = intelligence
    return {"provider": result.ats_provider, "board": result.ats_token, "method": result.method,
            "hiring_signal": result.hiring_signal, "careers_url": company.careers_url,
            "current_openings": len(current), "titles": [p.title for p in current][:25], "notes": result.notes}


async def run_company(hint: dict[str, Any], ledger: Any, folder: Path, call_budget: Any,
                      jobs: bool = False) -> dict[str, Any]:
    from csg import discover, gemini_queue
    from csg.discovery import research, reply_journal
    from csg.models import Company

    domain = hint["domain"]
    company = Company(domain=domain, name=hint.get("name"), region="GA", industry=hint.get("industry"),
                      status="discovered")
    store: dict[str, dict[str, Any]] = {}
    replies_file = folder / f"replies_{domain}.jsonl"

    def load(key: str) -> Any:
        return store.get(key)

    def save(key: str, status: str, payload: dict[str, Any]) -> bool:
        store[key] = {"status": status, "payload": payload}
        with replies_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": key, "status": status, "payload": payload,
                                     "at": datetime.now(timezone.utc).isoformat()}, default=str) + chr(10))
        return True

    journal = reply_journal.ReplyJournal(domain, load, save, research.ENRICH_REQUEST_VERSION)
    started = time.monotonic()
    marks: list[tuple[str, float, int]] = []

    def on_stage(stage: str, reason: Any) -> None:
        marks.append((stage, time.monotonic() - started, ledger.used(domain)))
        print(f"    {domain}: stage {stage} done, reason={reason}, requests so far "
              f"{ledger.used(domain)} (run {ledger.used()}/{ledger.cap})", flush=True)
        if ledger.refused(domain):
            raise HardStop(f"request cap reached ({ledger.used()}/{ledger.cap}) during {domain}/{stage}")

    reason: Any = None
    stopped: str | None = None
    with call_budget.for_company(domain):
        try:
            with reply_journal.use(journal):
                reason = await research.enrich_company_firmographics(
                    company, run_id=None, timeout_seconds=discover.ENRICH_TIMEOUT_SECONDS,
                    late_grace_seconds=gemini_queue.LATE_RESPONSE_GRACE_SECONDS,
                    resume_stages=[], stage_callback=on_stage)
        except HardStop as exc:
            stopped = str(exc)
        except (asyncio.TimeoutError, TimeoutError):
            reason = "timeout"
        except Exception as exc:  # recorded, never retried here
            reason = f"{type(exc).__name__}: {exc}"[:300]
        if stopped is None:
            await discover._profile_official_site(company, None, None, None, failure_reason=reason,
                                                   checkpoint_load=None)
    job_report: dict[str, Any] | None = None
    if jobs:
        try:
            job_report = await asyncio.wait_for(research_job_boards(company), 240)
        except Exception as exc:  # recorded; the research already gathered is kept
            job_report = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    seconds = time.monotonic() - started
    with ledger._open() as db:
        rows = db.execute("SELECT seq, host, reserved_at, outcome FROM calls WHERE company = ? ORDER BY seq",
                          (domain,)).fetchall()
    requests = [{"seq": r[0], "host": r[1], "outcome": r[3]} for r in rows]
    result = measure(company, seconds=seconds, reason=reason, requests=requests)
    result["stage_marks"] = [{"stage": s, "at_seconds": round(t, 1), "requests_so_far": n} for s, t, n in marks]
    result["jobs"] = job_report
    if stopped:
        result["hard_stop"] = stopped
    (folder / f"company_{domain}.json").write_text(
        json.dumps(company.model_dump(mode="json"), indent=1, default=str), encoding="utf-8")
    return result


async def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)   # --liv / --app must not stand for --live / --approved
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--approved", action="store_true", help="required with --live")
    parser.add_argument("--rehearse", action="store_true", help="canned model replies, no spend")
    parser.add_argument("--cap", type=int, default=APPROVED_CAP)
    parser.add_argument("--domains", nargs="*")
    parser.add_argument("--inputs", default=str(OUT / "inputs.json"),
                        help="companies to research: {\"hints\": [{domain, name, industry}]}, in order")
    parser.add_argument("--tag", default="", help="suffix for the output folder (a separate ledger)")
    parser.add_argument("--per-company", type=int, default=PER_COMPANY,
                        help="requests one company may use")
    parser.add_argument("--concurrency", type=int, default=2,
                        help="companies researched at the same time (a live run uses 2)")
    parser.add_argument("--jobs", action="store_true",
                        help="read job boards in a rehearsal too (a live run always does)")
    args = parser.parse_args()
    if args.live == args.rehearse:
        raise SystemExit("choose exactly one of --live and --rehearse")
    if args.live and not args.approved:
        raise SystemExit("--live needs --approved")
    if not 0 < args.cap <= APPROVED_CAP:
        raise SystemExit(f"--cap must be between 1 and {APPROVED_CAP}")
    if not re.fullmatch(r"[A-Za-z0-9_-]*", args.tag):   # a tag may not steer output out of its own folder
        raise SystemExit("--tag may contain only letters, digits, '_' and '-'")
    folder = OUT / (("live" if args.live else "rehearsal") + args.tag)
    folder.mkdir(parents=True, exist_ok=True)
    os.environ["CSG_RUNTIME_DIR"] = str(folder / "runtime")
    _environment(args.live)

    import call_budget
    call_budget.HARD_CEILING = APPROVED_CAP  # the approved total for this test, applied in this process only
    inputs = json.loads(Path(args.inputs).read_text(encoding="utf-8"))
    hints = {h["domain"]: h for h in inputs["hints"]}
    domains = args.domains or [*(d for d in ORDER if d in hints), *(d for d in hints if d not in ORDER)]
    _install_local_sinks(folder)
    if args.rehearse:
        _offline_transport()
        _block_network()
    ledger = call_budget.Ledger(folder / "ledger.sqlite", create=True, cap=args.cap, per_company=args.per_company)
    finished: dict[str, dict[str, Any]] = {}
    started = time.monotonic()
    print(f"{'LIVE' if args.live else 'rehearsal'}: {len(domains)} companies, cap {ledger.cap} requests, "
          f"{ledger.per_company} per company", flush=True)
    gate = asyncio.Semaphore(max(1, args.concurrency))

    def in_order() -> list[dict[str, Any]]:
        return [finished[d] for d in domains if d in finished]

    async def one(domain: str) -> None:
        async with gate:
            if ledger.used() >= ledger.cap:
                print(f"cap reached; {domain} not researched", flush=True)
                finished[domain] = {"domain": domain, "skipped": "request cap reached before this company"}
                return
            print(f"researching {domain} ...", flush=True)
            result = await run_company(hints[domain], ledger, folder, call_budget, jobs=args.live or args.jobs)
            finished[domain] = result
            (folder / "results.json").write_text(json.dumps({"partial": True, "results": in_order()}, indent=1,
                                                            default=str), encoding="utf-8")
            jobs = result.get("jobs") or {}
            print(f"  {domain}: {result['accepted']} accepted, {result['accepted_by_path']} "
                  f"({result['model_reported']['count']} {MODEL_REPORTED_LABEL}), "
                  f"{len(result['candidates'])} candidates, {jobs.get('current_openings', 0)} job openings, "
                  f"{result['request_count']} requests, {result['seconds']}s", flush=True)
            if result.get("hard_stop"):
                print("HARD STOP:", result["hard_stop"], flush=True)

    with call_budget.enforced(ledger):
        await asyncio.gather(*(one(domain) for domain in domains))
    results = in_order()
    summary = ledger.summary()
    (folder / "results.json").write_text(json.dumps({
        "partial": False, "live": args.live, "wall_seconds": round(time.monotonic() - started, 1),
        "ledger": summary, "network_refused": dict(Counter(BLOCKED_ATTEMPTS)) if args.rehearse else None,
        "request_version": __import__("csg.discovery.research", fromlist=["x"]).ENRICH_REQUEST_VERSION,
        "results": results}, indent=1, default=str), encoding="utf-8")
    print("ledger:", json.dumps(summary), flush=True)
    if args.rehearse:
        print("network attempts refused:", json.dumps(dict(Counter(BLOCKED_ATTEMPTS))), flush=True)
    print(f"wall time {round(time.monotonic() - started)}s", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
