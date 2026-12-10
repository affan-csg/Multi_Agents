"""Replay saved Gemini replies offline and measure what each one yields.

    python scripts/replay_saved_replies.py --job <job_id> --out data/replay/final_test.json
    python scripts/replay_saved_replies.py --fixture data/replay/<run>/fixture.json --out data/replay/<run>/after.json
    python scripts/replay_saved_replies.py --job <job_id> --recover --out data/replay/final_test_recovered.json

The raw replies of a cloud job are kept in ``agent_job_checkpoints`` under
``reply:<domain>:<stage>``. This script reads them (GET only), feeds the last
reply of every stage through the same code a live run uses
(``research._interpret_response`` then ``research._apply_stage``) and counts
the outcome of every researched field.

* No Gemini request is made and no Hunter call is made.
* Nothing is written to Supabase: the diagnostic sink is replaced before any
  research code runs, and ``.env`` is read without being loaded into the
  environment, so the database client has no credentials.
* ``--recover`` additionally lets the page-verification step fetch the public
  pages that rejected claims cite (plain HTTP GET). Without it the run is the
  baseline: what the stored rules accepted from the same replies.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

if "--fixture" in sys.argv:
    # A fixture replay needs no credentials; blank them so nothing can reach a database or a provider.
    for _name in ("RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "GEMINI_API_KEY",
                  "HUNTER_API_KEY", "OUTREACH_API_BASE"):
        os.environ[_name] = ""

from csg import diagnostics  # noqa: E402

diagnostics._write_event = lambda row: None  # replay must never write an event

from dotenv import dotenv_values  # noqa: E402
import httpx  # noqa: E402

from csg.discovery import research  # noqa: E402
from csg.models import Company  # noqa: E402

PAGE = 1000
ACCEPTED = {"accepted_and_mapped", "accepted"}


class ReadOnly:
    """GET-only PostgREST access. There is no method that sends anything else."""

    def __init__(self) -> None:
        env = dotenv_values(ROOT / ".env")
        self.base = env["RESEARCH_SUPABASE_URL"].rstrip("/") + "/rest/v1/"
        key = env["RESEARCH_SUPABASE_SERVICE_KEY"]
        self.headers = {"apikey": key, "Authorization": f"Bearer {key}"}

    def rows(self, table: str, **params: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        while True:
            response = httpx.get(self.base + table, headers=self.headers, timeout=120,
                                 params={"select": "*", **params, "limit": str(PAGE), "offset": str(offset)})
            response.raise_for_status()
            batch = response.json()
            out += batch
            if len(batch) < PAGE:
                return out
            offset += PAGE


def _rebuild(saved: dict[str, Any]) -> Any:
    from google.genai import types
    return types.GenerateContentResponse.model_validate(saved)


def _cache_redirects(path: Path) -> None:
    """Resolve each grounding redirect once and keep the answer beside the fixture.

    Redirect links expire, so without this two replays of the same replies could
    disagree only because a link stopped resolving between them.
    """
    cache: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    real = research._resolve_grounding_redirect

    def cached(client: Any, url: str) -> Any:
        if url not in cache:
            cache[url] = real(client, url)
            path.write_text(json.dumps(cache, indent=1), encoding="utf-8")
        return cache[url]

    research._resolve_grounding_redirect = cached


def _field_values(company: Company) -> dict[str, Any]:
    """What each field ended up holding, and the people accepted or kept aside."""
    out: dict[str, Any] = {}
    for field, outcome in company.research_outcomes.items():
        if field.startswith("_") or not isinstance(outcome, dict):
            continue
        value = outcome.get("value")
        attribute = research._PROVENANCE_OUTCOME_FIELDS.get(field)
        if value is None and attribute and getattr(company, attribute, None) is not None:
            value = getattr(company, attribute).value
        if value is None and field in ("description", "industry"):
            value = getattr(company, field, None)
        if value is None:
            value = [e.get("claim") for e in company.research_evidence
                     if isinstance(e, dict) and e.get("field") == field] or None
        candidate = outcome.get("candidate") or {}
        out[field] = {"status": outcome.get("status"), "verification": outcome.get("verification"),
                      "value": value, "reason": outcome.get("reason"),
                      "candidate_value": candidate.get("value")}
    return out


def _people(company: Company) -> list[dict[str, Any]]:
    return [{"name": (e.get("claim") or {}).get("name"), "title": (e.get("claim") or {}).get("title"),
             "grounded": bool(e.get("grounded_statement")), "model_reported": bool(e.get("model_reported")),
             "source_url": e.get("source_url")}
            for e in company.research_evidence if isinstance(e, dict) and e.get("field") == "leadership"]


def _tracked_fields() -> tuple[str, ...]:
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


def _gap_fields(stored: dict[str, Any]) -> tuple[str, ...]:
    attempts = (stored.get("research_outcomes") or {}).get("_gap_attempts") or {}
    stamped = {f: a.get("last_attempt_at") for f, a in attempts.items() if isinstance(a, dict)}
    latest = max((v for v in stamped.values() if v), default=None)
    return tuple(f for f, v in stamped.items() if v and v == latest)


async def replay_company(domain: str, stored: dict[str, Any], hint: dict[str, Any],
                         replies: dict[str, list[dict[str, Any]]], *, recover: bool) -> dict[str, Any]:
    company = Company(domain=domain, name=stored.get("name"), region=stored.get("region"),
                      industry=hint.get("industry"))
    research._mark_research_not_searched(company, "replay")
    log: list[dict[str, Any]] = []
    documents: list[Any] = []
    read = None
    if recover:
        from csg import claim_matching
        from csg.discovery import site_profile
        read = await site_profile.read_site(company)
        if read is not None:
            documents = [claim_matching.read_document(pg.url, pg.body, truncated=pg.truncated)
                         for pg in read.pages if pg.body]
            log.append({"stage": "own_site", "status": read.metadata.get("status"),
                        "pages_read": len(read.pages), "redirects_to": read.metadata.get("redirects_to"),
                        "challenge": [a.get("marker") for a in read.metadata.get("attempts", []) if a.get("marker")],
                        "kinds": sorted({p.get("kind") for p in read.metadata.get("pages", [])
                                         if p.get("kind") and p.get("status") == 200})})
    stage_plan = [(s, research._STAGE_FIELDS[s]) for s in research._STAGE_ORDER]
    gap = _gap_fields(stored)
    if gap:
        stage_plan.append((research.GAP_FILL_STAGE, gap))
    for stage, fields in stage_plan:
        entries = replies.get(stage) or []
        if not entries:
            log.append({"stage": stage, "replies": 0, "result": "no saved reply (stage failed or timed out)"})
            continue
        if stage == research.GAP_FILL_STAGE:
            # A live run only asks about fields still unsettled at that point.
            fields = tuple(f for f in fields if _status_of(company.research_outcomes.get(f)) != "accepted")
        entry = sorted(entries, key=lambda e: e["seq"])[-1]
        response = _rebuild(entry["response"])
        fetched = await research._interpret_response(
            company, stage, response, run_id=None, replies=[], retry_error=None, attempts_used=len(entries))
        result = research._apply_stage(company, stage, fields, fetched, run_id=None)
        log.append({"stage": stage, "replies": len(entries), "grounded": fetched.get("grounding_available"),
                    "reason": result.get("reason")})
        if recover:
            from csg import recovery
            report = await recovery.recover_candidates(company, run_id=None, stage=stage, documents=documents)
            log[-1]["recovery"] = report
    if recover:
        from csg import recovery
        report = await recovery.recover_candidates(company, run_id=None, stage="final", documents=documents)
        log.append({"stage": "final", "recovery": report})
    if recover and read is not None:
        # The profiling pass that follows the model in a live run, on the crawl already read.
        await site_profile.profile_official_site(company, site=read)
    tracked = _tracked_fields()
    statuses = {f: _status_of(company.research_outcomes.get(f)) for f in tracked}
    candidates = []
    for field, outcome in company.research_outcomes.items():
        if isinstance(outcome, dict) and outcome.get("candidate"):
            c = outcome["candidate"]
            candidates.append({"field": field, "reason_code": c.get("reason_code"),
                               "value": json.dumps(c.get("value"), default=str)[:140],
                               "source_url": c.get("source_url"), "verification": c.get("verification")})
    accepted_by_page = [f for f, o in company.research_outcomes.items()
                        if isinstance(o, dict) and o.get("verification") == "page_verified"]
    audit = []
    for f in accepted_by_page:
        o = company.research_outcomes[f]
        ev = [e for e in company.research_evidence if isinstance(e, dict) and e.get("field") == f
              and e.get("verification_path") == "page_verified"]
        audit.append({"field": f, "page": (o.get("page_verified") or {}).get("url"),
                      "own_site": (o.get("page_verified") or {}).get("own_site"),
                      "value": json.dumps(o.get("value") if o.get("value") is not None else
                                          (ev[0].get("claim") if ev else None), default=str)[:200],
                      "passage": (ev[0].get("excerpt") if ev else "")[:260],
                      "page_check": (ev[0].get("page_check") or {}).get("result") if ev else None})
    by_path: Counter[str] = Counter()
    for f in tracked:
        o = company.research_outcomes.get(f)
        if isinstance(o, dict) and o.get("status") in ACCEPTED:
            by_path[o.get("verification") or "grounded"] += 1
    return {"domain": domain, "log": log, "statuses": statuses, "candidates": candidates,
            "page_verified_fields": accepted_by_page, "page_verified_audit": audit, "accepted_by_path": dict(by_path),
            "stored_statuses": {f: _status_of((stored.get("research_outcomes") or {}).get(f)) for f in tracked},
            "values": _field_values(company), "people": _people(company),
            "company": company}


def summarise(results: list[dict[str, Any]]) -> dict[str, Any]:
    table = []
    totals: Counter[str] = Counter()
    stored_totals: Counter[str] = Counter()
    path_totals: Counter[str] = Counter()
    for item in results:
        counts = Counter(item["statuses"].values())
        stored = Counter(item["stored_statuses"].values())
        totals.update(counts)
        stored_totals.update(stored)
        table.append({"domain": item["domain"], "replayed": dict(counts), "stored_in_database": dict(stored),
                      "accepted_by_path": item.get("accepted_by_path", {})})
        path_totals.update(item.get("accepted_by_path", {}))
    return {"companies": table, "replayed_total": dict(totals), "stored_total": dict(stored_totals),
            "accepted_by_path": dict(path_totals)}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job")
    parser.add_argument("--fixture", help="local JSON with checkpoints and company rows; no database access")
    parser.add_argument("--out", required=True)
    parser.add_argument("--recover", action="store_true", help="page-verify rejected claims (public GETs)")
    parser.add_argument("--domains", nargs="*")
    args = parser.parse_args()
    if not args.job and not args.fixture:
        parser.error("give --job or --fixture")
    fixture: dict[str, Any] = {}
    db = None
    if args.fixture:
        path = Path(args.fixture)
        fixture = json.loads(path.read_text(encoding="utf-8"))
        args.job = fixture.get("job_id")
        _cache_redirects(path.with_name("redirects.json"))
        checkpoints = fixture["checkpoints"]
    else:
        db = ReadOnly()
        checkpoints = db.rows("agent_job_checkpoints", job_id=f"eq.{args.job}")
    discovery = next((c["payload"] for c in checkpoints if c["checkpoint_key"] == "discovery"), {})
    hints = {c["domain"]: c for c in (discovery.get("candidates") or [])}
    by_domain: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in checkpoints:
        key = row["checkpoint_key"]
        if key.startswith("reply:"):
            _, domain, stage = key.split(":", 2)
            by_domain.setdefault(domain, {})[stage] = (row.get("payload") or {}).get("replies") or []
    domains = args.domains or sorted(by_domain)
    rows = fixture["companies"] if args.fixture else db.rows("companies", domain="in.(" + ",".join(domains) + ")")
    stored = {c["domain"]: c for c in rows}
    results = []
    for domain in domains:
        print(f"replaying {domain} ...", flush=True)
        results.append(await replay_company(domain, stored.get(domain, {}), hints.get(domain, {}),
                                            by_domain.get(domain, {}), recover=args.recover))
    summary = summarise(results)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    detail = [{k: v for k, v in item.items() if k != "company"} for item in results]
    out.write_text(json.dumps({"job": args.job, "recover": args.recover, "summary": summary, "detail": detail},
                              indent=1, default=str), encoding="utf-8")
    print(json.dumps(summary["replayed_total"]), "<- replayed")
    print(json.dumps(summary["stored_total"]), "<- stored in database")
    print(json.dumps(summary["accepted_by_path"]), "<- accepted fields by evidence path")
    for row in summary["companies"]:
        print(f'{row["domain"]:18} replayed={row["replayed"]}')


if __name__ == "__main__":
    asyncio.run(main())
