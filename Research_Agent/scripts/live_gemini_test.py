"""The five-company live research test, against a disposable local database.

    python scripts/live_gemini_test.py --dry-run          # offline; fake model replies
    python scripts/live_gemini_test.py --live --approved  # spends real Gemini calls
    python scripts/live_gemini_test.py --live --approved --resume

Each company starts from its name and domain only and goes through the real
research, job discovery, page confirmation and scoring code. Nothing is
qualified, no contacts are looked up and nothing is handed to Outreach. The
database is a PostgreSQL cluster this script creates and destroys; production
settings are never read. Requests are capped by ``call_budget``.

Needs CSG_TEST_PG_BIN and CSG_TEST_POSTGREST (see tests/pg_harness.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests"), str(ROOT / "src")]

import httpx  # noqa: E402
from dotenv import dotenv_values  # noqa: E402

import call_budget  # noqa: E402
import pg_harness  # noqa: E402

COMPANIES = (
    ("vanta.com", "Vanta"),
    ("anyscale.com", "Anyscale"),
    ("starburst.io", "Starburst"),
    ("wandb.ai", "Weights & Biases"),
    ("abnormalsecurity.com", "Abnormal Security"),
)
WORKDIR = ROOT / "data" / "live_test"


def _environment(cluster: pg_harness.Cluster, live: bool, folder: Path) -> None:
    """Everything csg may read from the environment, set before it is imported:
    its own .env loading never overrides a variable that is already set."""
    key = "offline-fake"
    if live:
        key = (dotenv_values(ROOT / ".env").get("GEMINI_API_KEY") or "").strip()
        if not key:
            raise SystemExit("GEMINI_API_KEY is not set in Research_Agent/.env")
    for name in ("HUNTER_API_KEY", "OUTREACH_API_BASE", "TAVILY_API_KEY", "GROQ_API_KEY",
                 "ANTHROPIC_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
        os.environ[name] = ""
    os.environ["GEMINI_API_KEY"] = key
    os.environ["RESEARCH_SUPABASE_URL"] = cluster.rest_url
    os.environ["RESEARCH_SUPABASE_SERVICE_KEY"] = cluster.service_key
    # Per mode and work folder: a rehearsal's fake pages never reach a live run's cache.
    os.environ["CSG_RUNTIME_DIR"] = str(folder / "runtime")


def _local_database() -> None:
    """Point csg's database client at the bare local PostgREST, which serves its
    tables at the root where Supabase serves them under /rest/v1."""
    from csg import db

    def init(self, url: str, service_key: str) -> None:
        if not url.startswith("http://127.0.0.1"):
            raise RuntimeError("this test only ever opens the local database")
        self.base = url.rstrip("/")
        self._client = httpx.Client(base_url=self.base, headers=db._supabase_headers(service_key),
                                    timeout=30.0)

    db.SupabaseConn.__init__ = init


def _preflight() -> None:
    """Everything a model request depends on, checked before any is allowed."""
    from csg import db, gemini_queue

    conn = db.connect()
    try:
        conn.select("companies", limit=1)
    finally:
        conn.close()
    gemini_queue._reserve()


def _offline():
    """Dry run: the local database answers, the model host gets a canned reply,
    and every other address is a 404. Installed beneath the call guard."""
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def fake(request):
        if request.url.host.endswith("googleapis.com"):
            return httpx.Response(200, json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "{}"}]},
                                "finishReason": "STOP"}],
                "usageMetadata": {"totalTokenCount": 1}}, request=request)
        return httpx.Response(404, request=request)

    def local(request):
        return request.url.host in ("127.0.0.1", "localhost")

    def handle_request(transport, request):
        return sync_send(transport, request) if local(request) else fake(request)

    async def handle_async_request(transport, request):
        return await async_send(transport, request) if local(request) else fake(request)

    httpx.HTTPTransport.handle_request = handle_request
    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request


def _result(conn, cfg, domain: str, run_id: str, seconds: float) -> dict:
    from csg import db, evidence_strength, handoff, posting_validation

    company = db.get_company(conn, domain)
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    accepted = [f for f, row in outcomes.items() if not f.startswith("_")
                and isinstance(row, dict) and row.get("status") == "accepted_and_mapped"]
    classes = {f: evidence_strength.accepted_field_strength(data, f) for f in accepted}
    score = db.score_row(conn, domain, run_id) or {}
    stored = db.get_postings(conn, domain)
    states: dict[str, int] = {}
    for posting in stored:
        status = posting_validation.activity(posting).status
        states[status] = states.get(status, 0) + 1
    leaders = (outcomes.get("leadership") or {}).get("value")
    return {
        "domain": domain, "seconds": round(seconds),
        "core_accepted": sorted(set(accepted) & set(evidence_strength.CORE_FIELDS)),
        "core_total": len(evidence_strength.CORE_FIELDS),
        "supported_share": round(sum(c in evidence_strength.SUPPORTED_CLASSES for c in classes.values())
                                 / len(classes), 3) if classes else 0.0,
        "evidence_classes": classes,
        "page_confirmation": outcomes.get("_page_confirmation"),
        "leadership_entries": len(leaders) if isinstance(leaders, list) else 0,
        "postings": states,
        "score": score.get("score"), "tier": score.get("tier"),
        "held_because": handoff.hold_reasons(conn, company, score or None, run_id),
        # The database is destroyed when the run ends: keep what was paid for.
        # No contacts are looked up, so none can be in here.
        "research": data,
        "stored_postings": [p.model_dump(mode="json") for p in stored],
        "score_record": score,
    }


async def _research(conn, cfg, ledger, domain: str, name: str, run_id: str) -> None:
    from csg import db, discover, pipeline
    from csg.discovery.base import CompanyCandidate

    candidate = CompanyCandidate(domain=domain, name=name, source="live_test",
                                 discovered_at=datetime.now(timezone.utc))
    pairs, _, _ = await discover._enrich_all(
        conn, [candidate], cfg.resolve_region(None), None,
        checkpoint_load=ledger.load_checkpoint, checkpoint_save=ledger.save_checkpoint, run_id=run_id)
    for _, company in pairs:
        db.claim_company(conn, company)
    conn.commit()
    await pipeline.run(cfg, [c for _, c in pairs], conn, run_id, label="five-company test",
                       use_cache=False)


def run(*, live: bool, resume: bool, cap: int, workdir: Path = WORKDIR) -> dict:
    pg_bin, postgrest = os.environ.get("CSG_TEST_PG_BIN"), os.environ.get("CSG_TEST_POSTGREST")
    if not pg_bin or not postgrest:
        raise SystemExit("set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST")
    mode = "live" if live else "dry"
    folder = workdir / mode
    ledger = call_budget.Ledger(folder / "calls.sqlite", create=not resume, cap=cap)
    results = folder / "results"
    results.mkdir(parents=True, exist_ok=True)
    cluster_dir = folder / f"db-{int(time.time())}"
    cluster_dir.mkdir()
    run_id = f"livetest-{mode}"
    with pg_harness.disposable_cluster(cluster_dir, Path(pg_bin), postgrest=Path(postgrest)) as cluster:
        _environment(cluster, live, folder)
        if not live:
            _offline()
        with call_budget.enforced(ledger):
            from csg import db
            from csg.config import load_config

            _local_database()
            _preflight()
            cfg = load_config()
            conn = db.connect()
            for domain, name in COMPANIES:
                target = results / f"{domain}.json"
                if target.exists():
                    continue                       # finished before an interruption
                if ledger.used() >= ledger.cap:
                    break
                started = time.monotonic()
                with call_budget.for_company(domain):
                    try:
                        asyncio.run(_research(conn, cfg, ledger, domain, name, run_id))
                        report = _result(conn, cfg, domain, run_id, time.monotonic() - started)
                    except Exception as exc:
                        # Stop: whatever broke would spend the next company's
                        # requests too. A resume takes this company up again.
                        error = {"domain": domain, "error": f"{type(exc).__name__}: {exc}"[:500],
                                 "requests": ledger.used(domain)}
                        (results / f"{domain}.error").write_text(json.dumps(error, indent=1),
                                                                 encoding="utf-8")
                        print(f"{domain}: stopped after an error: {error['error']}")
                        break
                report["requests"] = ledger.used(domain)
                report["requests_refused"] = ledger.refused(domain)   # above 0: cut short
                partial = target.with_suffix(".tmp")
                partial.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
                partial.replace(target)
                print(f"{domain}: {report['requests']} request(s), {ledger.used()}/{ledger.cap} used")
    summary = ledger.summary()
    summary["companies_finished"] = sorted(p.stem for p in results.glob("*.json"))
    summary["companies_with_errors"] = sorted(p.stem for p in results.glob("*.error"))
    (folder / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--dry-run", action="store_true")
    which.add_argument("--live", action="store_true")
    parser.add_argument("--approved", action="store_true", help="required with --live")
    parser.add_argument("--resume", action="store_true", help="continue an interrupted run")
    parser.add_argument("--cap", type=int, default=call_budget.HARD_CEILING)
    parser.add_argument("--workdir", type=Path, default=WORKDIR)
    args = parser.parse_args()
    if args.live and not args.approved:
        raise SystemExit("--live spends real Gemini calls and needs --approved")
    if args.live and args.workdir != WORKDIR:
        raise SystemExit("a live run keeps its ledger in the fixed location")
    print(json.dumps(run(live=args.live, resume=args.resume, cap=args.cap, workdir=args.workdir), indent=1))


if __name__ == "__main__":
    main()
