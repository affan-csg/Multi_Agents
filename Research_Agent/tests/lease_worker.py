"""One Research worker as its own process, for test_worker_leases_postgres.py: it takes the job it is given and may be
killed on the way. The job runner, the checkpoints, the research restore, job discovery, scoring and the database are
the real ones; the web is empty and the paid reading for leaders is a stand-in that notes each purchase.

    python lease_worker.py NOTES_FILE JOB_ID [DIE_AT DOMAIN]     (CSG_TEST_REST_URL, CSG_TEST_REST_KEY)
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "src")]

from csg import api, db, discover, leadership_check, pipeline, snapshots  # noqa: E402
from csg.config import load_config  # noqa: E402
from csg.discovery.base import CompanyCandidate  # noqa: E402
from jobweb import Web  # noqa: E402

DOMAINS = [f"{name}.example" for name in ("alpha", "bravo", "charlie", "delta", "echo")]
URL, KEY = os.environ.get("CSG_TEST_REST_URL", ""), os.environ.get("CSG_TEST_REST_KEY", "")


def connect(*_args, **_kwargs):
    assert URL.startswith("http://127.0.0.1:")
    conn = db.SupabaseConn(URL, KEY)
    conn._client = httpx.Client(base_url=URL, headers=db._supabase_headers(KEY), timeout=30,
                                transport=httpx.HTTPTransport(retries=2, verify=False))
    return conn


def main(notes: Path, job_id: str, die_at: str = "", victim: str = "") -> None:
    def note(what: str, domain: str) -> None:
        with notes.open("a", encoding="utf-8") as out:
            out.write(f"{what} {domain}\n")
        if (what, domain) == (die_at, victim):
            os._exit(9)         # as a killed container: no cleanup, no hand-back, nothing written after this

    async def paid_reading(company, _run_id, wanted, why):
        if leadership_check.record(company).get("status") != leadership_check.PENDING:
            return None
        assert wanted
        company.research_outcomes["leadership"] = {"status": "accepted_and_mapped", "bought_by": os.getpid()}
        company.research_outcomes["_v2"][leadership_check.KEY] = {"status": leadership_check.DONE, "why": why}
        note("bought", company.domain)
        return leadership_check.DONE

    confirm, save_score = pipeline.refresh_company_assessment_safely, snapshots.save_pipeline_score

    def assessment(conn, domain, run_id):
        note("saved", domain)
        return confirm(conn, domain, run_id)

    def score(conn, run_id, result, *args, **kwargs):
        answer = save_score(conn, run_id, result, *args, **kwargs)
        note("scored", result.domain)
        return answer

    async def run_discovery(cfg, *, conn, run_id, checkpoint_load, checkpoint_save, ensure_owned, on_progress, **_kw):
        found = [CompanyCandidate(domain=d, name=d.split(".")[0].title(), source="test",
                                  discovered_at=datetime.now(timezone.utc)) for d in DOMAINS]
        pairs, reused, _failures = await discover._enrich_all(
            conn, found, "GA", None, checkpoint_load, checkpoint_save, ensure_owned, run_id)
        assert reused == len(DOMAINS), "research was asked for again"
        cfg.raw["page_confirmation"] = {"enabled": False}
        stats = discover.DiscoveryStats(region="GA", run_id=run_id)
        stats.pipeline = await pipeline.run(
            cfg, [c for _f, c in pairs], conn, run_id, skip_scored=True, ensure_owned=ensure_owned, leaders=True,
            checkpoint_load=checkpoint_load, checkpoint_save=checkpoint_save)
        return stats

    db.connect = connect
    leadership_check.settle = paid_reading
    leadership_check.owed = lambda *_a, **_k: (True, "tier_c")
    pipeline.refresh_company_assessment_safely = assessment
    snapshots.save_pipeline_score = score
    pipeline.Fetcher = lambda **_kw: Web(pages={}, default=(404, ""))
    api.load_config = load_config
    api.discover_mod.run_discovery = run_discovery
    conn = connect()
    row = conn.select("agent_jobs", job_id=f"eq.{job_id}", limit=1)[0]
    job = api.Job(job_id=job_id, kind="discover", run_id=row["run_id"], status=row["status"])
    api._run_discover_job(job, api.DiscoverRequest.model_validate(row["request_payload"]))


if __name__ == "__main__":
    main(Path(sys.argv[1]), *sys.argv[2:])
