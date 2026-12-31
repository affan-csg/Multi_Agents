"""Replay every saved Gemini reply through the real research pipeline and measure the result.

    python scripts/replay_all.py --out data/replay/system/after.json
    python scripts/replay_all.py --src <old checkout>/src --out data/replay/system/before.json
    python scripts/replay_all.py --compare data/replay/system/before.json data/replay/system/after.json

For each saved company the real ``enrich_company_firmographics`` runs, then the
official-site pass, job-board discovery and job intelligence, exactly as a run
does. Only the model is replaced: where a stage would call Gemini it is handed
that stage's saved reply, and a stage with no saved reply fails as a timeout
would.

* No Gemini request, database connection or contact lookup is possible: the
  credentials are blanked and the model host is refused at the HTTP layer.
* Every web response is recorded on first use (``--cassette``), so two versions
  of the code are compared on identical pages.
* ``--facts`` grades the result against facts checked by hand. It is a local
  file used for measurement only; nothing in the research code reads it.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ACCEPTED = {"accepted_and_mapped", "accepted", "carried_forward"}
BLANKED = ("RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "RESEARCH_SUPABASE_SERVICE_ROLE_KEY",
           "HUNTER_API_KEY", "OUTREACH_API_BASE", "TAVILY_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
           "GEMINI_API_KEY_2", "GEMINI_API_KEY_3")


# --- saved replies -------------------------------------------------------------------------

def saved_runs() -> list[dict[str, Any]]:
    """Every (run, company) with saved replies: {run, domain, name, industry, replies: {stage: entry}}."""
    runs: list[dict[str, Any]] = []
    hints: dict[str, dict[str, Any]] = {}
    for name in ("inputs.json", "inputs_phase3.json"):
        path = DATA / "live_validation" / name
        if path.exists():
            hints.update({h["domain"]: h for h in json.loads(path.read_text(encoding="utf-8"))["hints"]})
    for folder in sorted((DATA / "live_validation").glob("live*")):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("replies_*.jsonl")):
            domain = path.stem[len("replies_"):]
            latest: dict[str, Any] = {}
            for line in path.read_text(encoding="utf-8").splitlines():
                record = json.loads(line)
                stage = record["key"].split(":", 2)[2]
                entries = (record.get("payload") or {}).get("replies") or []
                if entries:
                    latest[stage] = max(entries, key=lambda e: e["seq"])
            if latest:
                hint = hints.get(domain, {})
                runs.append({"run": folder.name, "domain": domain, "name": hint.get("name"),
                             "industry": hint.get("industry"), "replies": latest})
    for path in sorted((DATA / "replay").glob("*/fixture.json")):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        companies = fixture.get("companies") or []
        companies = companies.values() if isinstance(companies, dict) else companies
        rows = {c["domain"]: c for c in companies}
        by_domain: dict[str, dict[str, Any]] = {}
        for checkpoint in fixture.get("checkpoints") or []:
            key = checkpoint["checkpoint_key"]
            if not key.startswith("reply:"):
                continue
            _, domain, stage = key.split(":", 2)
            entries = (checkpoint.get("payload") or {}).get("replies") or []
            if entries:
                by_domain.setdefault(domain, {})[stage] = max(entries, key=lambda e: e["seq"])
        for domain, replies in sorted(by_domain.items()):
            row = rows.get(domain, {})
            runs.append({"run": path.parent.name, "domain": domain, "name": row.get("name"),
                         "industry": row.get("industry"), "replies": replies})
    return runs


class SavedReplies:
    """Stands where the reply journal stands, and always has this stage's saved answer if there is one."""

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.used: list[str] = []
        self.asked_without_reply: list[str] = []
        self.prompts: dict[str, str] = {}

    def take(self, stage: str, prompt: str) -> Any:
        from google.genai import types
        self.prompts[stage] = prompt
        entry = self.replies.get(stage)
        if entry is None or stage in self.used:
            self.asked_without_reply.append(stage)
            return None
        self.used.append(stage)
        return types.GenerateContentResponse.model_validate(entry["response"])

    def keep(self, stage: str, prompt: str, response: Any, sources: Any = None) -> None:
        pass

    def settle(self, stage: str) -> None:
        pass


# --- recorded web --------------------------------------------------------------------------

def install_cassette(folder: Path, *, offline: bool = False) -> None:
    """Record each response once; later runs read the recording. The model host is always refused."""
    import httpx

    folder.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def path_for(request: Any) -> Path:
        # The crawler may connect to an address and name the site in a header, so two
        # sites behind one address share a URL: the host name is part of the key.
        host = request.headers.get("host", "")
        name = request.extensions.get("sni_hostname", "")
        key = f"{request.method} {request.url} {host} {name}"
        return folder / (hashlib.sha256(key.encode()).hexdigest()[:40] + ".json")

    def refuse_model(request: Any) -> None:
        host = request.url.host or ""
        if host.endswith("googleapis.com"):
            raise httpx.ConnectError("replay never calls the model", request=request)

    def recorded(request: Any) -> Any:
        path = path_for(request)
        if not path.exists():
            if offline:
                raise httpx.ConnectError("not recorded", request=request)
            return None
        saved = json.loads(path.read_text(encoding="utf-8"))
        if "error" in saved:
            raise httpx.ConnectError(saved["error"], request=request)
        return httpx.Response(saved["status"], headers=saved["headers"],
                              content=base64.b64decode(saved["body"]), request=request)

    def store(request: Any, payload: dict[str, Any]) -> None:
        with lock:
            path_for(request).write_text(json.dumps({"url": str(request.url), **payload}), encoding="utf-8")

    def keep(request: Any, response: Any, body: bytes) -> Any:
        headers = [(k, v) for k, v in response.headers.items()
                   if k.lower() not in {"content-encoding", "content-length", "transfer-encoding"}]
        store(request, {"status": response.status_code, "headers": headers,
                        "body": base64.b64encode(body[:3_000_000]).decode()})
        return httpx.Response(response.status_code, headers=headers, content=body[:3_000_000], request=request)

    def handle(transport: Any, request: Any) -> Any:
        refuse_model(request)
        if (held := recorded(request)) is not None:
            return held
        try:
            response = sync_send(transport, request)
            return keep(request, response, response.read())
        except httpx.HTTPError as exc:
            store(request, {"error": type(exc).__name__})
            raise

    async def handle_async(transport: Any, request: Any) -> Any:
        refuse_model(request)
        if (held := recorded(request)) is not None:
            return held
        try:
            response = await async_send(transport, request)
            return keep(request, response, await response.aread())
        except httpx.HTTPError as exc:
            store(request, {"error": type(exc).__name__})
            raise

    httpx.HTTPTransport.handle_request = handle
    httpx.AsyncHTTPTransport.handle_async_request = handle_async


# --- one company ---------------------------------------------------------------------------

def _prepare(src: Path, *, split: bool = False) -> None:
    for name in BLANKED:
        os.environ[name] = ""
    os.environ["GEMINI_API_KEY"] = "replay-no-key"
    # Replay asks the follow-ups the way the saved run did: one combined question, or two.
    os.environ["RESEARCH_SPLIT_FOLLOWUP"] = "true" if split else "false"
    os.environ["CSG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="csg_replay_")
    sys.path.insert(0, str(src))
    from csg import db, diagnostics, gemini_queue, usage_tracker
    from csg.discovery import gemini_keys

    diagnostics._write_event = lambda row: None
    diagnostics._persist_event = lambda row: None
    usage_tracker._write_row = lambda row: None
    usage_tracker._persist_row = lambda row: None
    gemini_queue._reserve = lambda: {"wait_seconds": 0.0, "current_rpm": 0.0}
    gemini_queue._record = lambda *a, **k: {"current_rpm": 0.0}

    def no_database(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("replay never opens a database connection")

    db.connect = no_database

    def no_model(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("no saved reply for this stage")

    gemini_keys.make_gemini_client = no_model


async def replay(item: dict[str, Any], *, jobs: bool) -> dict[str, Any]:
    from csg import discover
    from csg.discovery import reply_journal, research
    from csg.models import Company

    company = Company(domain=item["domain"], name=item.get("name"), industry=item.get("industry"),
                      status="discovered")
    saved = SavedReplies(item["replies"])
    error = None
    with reply_journal.use(saved):
        try:
            await research.enrich_company_firmographics(
                company, run_id=None, timeout_seconds=30, late_grace_seconds=0, resume_stages=[])
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
        await discover._profile_official_site(company, None, None, None, failure_reason=None, checkpoint_load=None)
    if jobs:
        try:
            await _jobs(company)
        except Exception as exc:
            error = error or f"jobs: {type(exc).__name__}: {exc}"[:300]
    return {"item": item, "company": company, "saved": saved, "error": error}


async def _jobs(company: Any) -> None:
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


# --- measuring -----------------------------------------------------------------------------

def measure(done: dict[str, Any]) -> dict[str, Any]:
    from csg import dossier
    from csg.discovery import research

    company, item = done["company"], done["item"]
    outcomes = company.research_outcomes
    tracked = list(dict.fromkeys(f for fields in research._STAGE_FIELDS.values() for f in fields))
    status = {f: (outcomes.get(f) or {}).get("status") or "absent" for f in tracked}
    filled = [f for f in tracked if status[f] in ACCEPTED]
    shown = dossier._people(company)
    leadership = outcomes.get("leadership") or {}
    held = [((e.get("claim") or {}).get("name")) for e in leadership.get("unconfirmed_people") or []]
    changes = (outcomes.get("_recent_changes") or {}).get("items") or []
    sources = [e.get("source_url") for e in company.research_evidence
               if isinstance(e, dict) and e.get("source_url") and status.get(e.get("field")) in ACCEPTED]
    reasons = Counter()
    for field in tracked:
        outcome = outcomes.get(field) or {}
        if status[field] not in ACCEPTED:
            reasons[f"{status[field]}: {str(outcome.get('reason') or '')[:90]}"] += 1
    built = dossier.build_dossier(company)
    display = {}
    for section in built.get("sections") or []:
        for entry in section.get("entries") or section.get("fields") or []:
            if isinstance(entry, dict) and entry.get("field"):
                display[entry["field"]] = entry.get("display")
    values = {}
    for field in filled:
        stored = getattr(company, research._PROVENANCE_OUTCOME_FIELDS.get(field, ""), None)
        value = getattr(stored, "value", None) or (outcomes[field].get("value"))
        if value in (None, "", [], {}):
            value = [e.get("claim") for e in company.research_evidence if e.get("field") == field]
        values[field] = value
    return {
        "run": item["run"], "domain": item["domain"], "error": done["error"],
        "stages_replayed": done["saved"].used, "stages_without_reply": sorted(set(done["saved"].asked_without_reply)),
        "filled": len(filled), "tracked": len(tracked), "filled_fields": filled,
        "missing": {f: status[f] for f in tracked if f not in filled},
        "not_filled_reasons": dict(reasons),
        "leaders": [{"name": p.get("name"), "title": p.get("title"), "status": p.get("status"),
                     "appointed": p.get("appointed"), "source_url": p.get("source_url")} for p in shown],
        "held_leaders": held,
        "changes": [{k: c.get(k) for k in ("type", "person", "role", "date", "verification", "source_url")}
                    for c in changes],
        "sources": len(sources),
        "unopenable_sources": sum(1 for u in sources if "vertexaisearch." in u or not u.startswith("http")),
        "ats": f"{company.ats_provider}:{company.ats_token}" if company.ats_provider else None,
        "live_openings": (outcomes.get("_job_intelligence") or {}).get("open_roles"),
        "site_status": (outcomes.get("_site_profile") or {}).get("status"),
        "values": values, "display": display,
        "outcomes_keys": sorted(k for k in outcomes if k.startswith("_")),
    }


def grade(rows: list[dict[str, Any]], facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each fact: {run, domain, kind, ...}. kinds: leader, not_current_leader, change, field_has,
    field_lacks, shown_has, shown_lacks."""
    by_key = {(r["run"], r["domain"]): r for r in rows}
    results = []
    for fact in facts:
        row = by_key.get((fact["run"], fact["domain"]))
        if row is None:
            continue
        kind, ok = fact["kind"], False
        if kind in ("leader", "not_current_leader"):
            match = [p for p in row["leaders"] if fact["name"].casefold() in str(p["name"]).casefold()
                     and re.search(fact.get("role", ""), str(p["title"]), re.I)]
            current = [p for p in match if p.get("status") not in ("incoming", "former")]
            ok = bool(current) if kind == "leader" else not current
        elif kind == "change":
            ok = any(c["type"] == fact["type"] and re.search(fact.get("match", ""), json.dumps(c), re.I)
                     for c in row["changes"])
        elif kind in ("field_has", "field_lacks"):
            text = json.dumps(row["values"].get(fact["field"]), ensure_ascii=False, default=str)
            found = bool(re.search(fact["match"], text, re.I))
            ok = found if kind == "field_has" else not found
        elif kind in ("shown_has", "shown_lacks"):
            found = bool(re.search(fact["match"], str(row["display"].get(fact["field"]) or ""), re.I))
            ok = found if kind == "shown_has" else not found
        results.append({**fact, "pass": ok})
    return results


def totals(rows: list[dict[str, Any]], graded: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "companies_replayed": len(rows),
        "fields_filled": sum(r["filled"] for r in rows),
        "fields_possible": sum(r["tracked"] for r in rows),
        "leaders_shown": sum(len(r["leaders"]) for r in rows),
        "leaders_held_back": sum(len(r["held_leaders"]) for r in rows),
        "findings_kept": sum(len(r["changes"]) for r in rows),
        "sources": sum(r["sources"] for r in rows),
        "unopenable_sources": sum(r["unopenable_sources"] for r in rows),
        "job_boards_found": sum(1 for r in rows if r["ats"]),
        "facts_checked": len(graded),
        "facts_passed": sum(1 for g in graded if g["pass"]),
        "errors": sum(1 for r in rows if r["error"]),
    }


def compare(before: Path, after: Path) -> None:
    old, new = (json.loads(p.read_text(encoding="utf-8")) for p in (before, after))
    print(f"{'measure':22} {'before':>8} {'after':>8}")
    for key, value in new["totals"].items():
        print(f"{key:22} {old['totals'].get(key, '-')!s:>8} {value!s:>8}")
    previous = {(r["run"], r["domain"]): r for r in old["companies"]}
    print("\nfields filled before and no longer:")
    for row in new["companies"]:
        was = previous.get((row["run"], row["domain"]))
        if was:
            lost = sorted(set(was["filled_fields"]) - set(row["filled_fields"]))
            if lost:
                print(f"  {row['run']}/{row['domain']}: {lost}")
    held = {(g["run"], g["domain"], json.dumps({k: v for k, v in g.items() if k != "pass"}, sort_keys=True)): g["pass"]
            for g in old.get("facts", [])}
    print("\nfacts that changed:")
    for fact in new.get("facts", []):
        key = (fact["run"], fact["domain"], json.dumps({k: v for k, v in fact.items() if k != "pass"}, sort_keys=True))
        if key in held and held[key] != fact["pass"]:
            print(f"  {'FIXED ' if fact['pass'] else 'BROKEN'} {fact['domain']}: {fact.get('note') or fact}")
    print("\nfacts still failing:")
    for fact in new.get("facts", []):
        if not fact["pass"]:
            print(f"  {fact['domain']}: {fact.get('note') or fact}")


async def run(args: argparse.Namespace) -> None:
    runs = saved_runs()
    if args.only:
        runs = [r for r in runs if r["domain"] in args.only]
    if args.runs:
        runs = [r for r in runs if r["run"] in args.runs]
    gate = asyncio.Semaphore(args.concurrency)

    async def one(item: dict[str, Any]) -> dict[str, Any]:
        async with gate:
            with contextlib.redirect_stdout(open(os.devnull, "w", encoding="utf-8")) if args.quiet else contextlib.nullcontext():
                done = await replay(item, jobs=not args.no_jobs)
            print(f"  {item['run']:22} {item['domain']}", file=sys.stderr, flush=True)
            return done

    finished = await asyncio.gather(*(one(item) for item in runs))
    rows = [measure(done) for done in finished]
    facts_path = Path(args.facts)
    facts = json.loads(facts_path.read_text(encoding="utf-8")) if facts_path.exists() else []
    graded = grade(rows, facts)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"totals": totals(rows, graded), "companies": rows, "facts": graded},
                              indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    if args.companies_out:
        folder = Path(args.companies_out)
        folder.mkdir(parents=True, exist_ok=True)
        for done in finished:
            name = f"{done['item']['run']}__{done['item']['domain']}.json"
            (folder / name).write_text(json.dumps(done["company"].model_dump(mode="json"), indent=1, default=str),
                                       encoding="utf-8")
    print(json.dumps(totals(rows, graded), indent=1))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", default=str(ROOT / "src"), help="source tree to measure")
    parser.add_argument("--out")
    parser.add_argument("--companies-out", help="also write each replayed company record here")
    parser.add_argument("--cassette", default=str(DATA / "replay" / "system" / "cassette"))
    parser.add_argument("--facts", default=str(DATA / "replay" / "system" / "facts.json"))
    parser.add_argument("--only", nargs="*", help="domains")
    parser.add_argument("--runs", nargs="*", help="run folder names")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--no-jobs", action="store_true")
    parser.add_argument("--split", action="store_true", help="the saved run asked two follow-up questions")
    parser.add_argument("--offline", action="store_true", help="use only recorded responses")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        compare(Path(args.compare[0]), Path(args.compare[1]))
        return
    if not args.out:
        parser.error("--out is required")
    install_cassette(Path(args.cassette), offline=args.offline)
    _prepare(Path(args.src), split=args.split)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
