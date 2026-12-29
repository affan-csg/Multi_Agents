"""Would jobs-first research (RESEARCH_JOBS_FIRST) miss a qualified company? Replayed offline.

    python scripts/replay_jobs_first.py --cassette data/jobs_first/cassette --out data/jobs_first/v1.json
    python scripts/replay_jobs_first.py --ckpt run40_checkpoints.json --cassette ... --out ...

Every saved company goes through the real research, job discovery and scoring twice:

* ``full``: the switch off, every saved reply;
* ``gate``: the switch on, only the reply that reads the company's own pages (none for runs
  saved before that step existed: the hardest case, as job discovery then has no research leads).

The gate arm also notes what ``RESEARCH_JOBS_FIRST_NO_SOURCE=limit`` would have decided. No
model, database or Hunter call is possible (see replay_all); web responses are recorded once.
``--ckpt`` reads a run's job checkpoints saved as a JSON list (``checkpoint_key``, ``payload``).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import io
import json
import os
from pathlib import Path
from typing import Any

import replay_all as ra

ROOT = Path(__file__).resolve().parents[1]


def from_checkpoints(path: Path) -> list[dict[str, Any]]:
    """The companies of one saved run: what discovery knew, and each request's last reply."""
    before: dict[str, dict[str, Any]] = {}
    replies: dict[str, dict[str, Any]] = collections.defaultdict(dict)
    read: set[str] = set()      # sites the run itself could read
    for row in json.loads(path.read_text(encoding="utf-8")):
        payload = row["payload"]
        payload = json.loads(payload) if isinstance(payload, str) else payload
        key = row["checkpoint_key"]
        if key.startswith("site:"):
            before[key.split(":", 1)[1]] = payload["company"]
        elif key.startswith("enrich:"):
            saved = (payload.get("company") or {}).get("research_outcomes") or {}
            if (saved.get("_v2") or {}).get("corpus_chars"):
                read.add(key.split(":", 1)[1])
        elif key.startswith("reply:"):
            _, domain, stage = key.split(":")
            replies[domain][stage] = max(payload["replies"], key=lambda e: e["seq"])
    return [{"run": path.stem, "domain": d, "name": c.get("name"), "industry": c.get("industry"),
             "replies": replies.get(d, {}), "site_read": d in read} for d, c in sorted(before.items())]


async def openings(company: Any) -> list[Any]:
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
    if built := job_intelligence.build(current, db.utcnow()):
        company.research_outcomes["_job_intelligence"] = built
    return current


async def one(item: dict[str, Any], arm: str, slots: asyncio.Semaphore) -> dict[str, Any]:
    from csg import db, found_values, scoring
    from csg.config import load_config

    async with slots:
        replies = item["replies"]
        if arm == "gate":
            replies = {k: v for k, v in replies.items() if k == "extract"}
        row: dict[str, Any] = {"run": item["run"], "domain": item["domain"], "error": None}
        try:
            done = await asyncio.wait_for(ra.replay({**item, "replies": replies}, jobs=False), 900)
            company = done["company"]
            postings = await asyncio.wait_for(openings(company), 600)
            result = scoring.evaluate(load_config(), company, postings, db.utcnow())
            row.update(tier=str(result.tier), score=result.score, signal=company.hiring_signal,
                       openings=len(postings), supported=sum(found_values.support(company).values()),
                       gate=company.research_outcomes.get("_jobs_first"), used=done["saved"].used,
                       error=done["error"])
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return row


def note_both_settings(read_in_run: set[str] = frozenset()) -> None:
    """Keep, beside each decision, what the ``limit`` setting would have decided.

    A site the run read can refuse the machine replaying it; the run's own result counts."""
    from csg import research_gate

    decide = research_gate.decide

    def both(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if args[1].domain in read_in_run:
            kwargs["site_readable"] = True
        os.environ[research_gate.NO_SOURCE] = "limit"
        under_limit = decide(*args, **kwargs)
        os.environ.pop(research_gate.NO_SOURCE, None)
        record = decide(*args, **kwargs)
        return {**record, "under_limit": under_limit["limited"]}

    research_gate.decide = both


async def run(items: list[dict[str, Any]], out: Path) -> None:
    rows: dict[str, list[dict[str, Any]]] = {}
    # One arm (and one pipeline) at a time: the switches are read from the environment.
    # A company saved by the v2 pipeline has its request names; an older one the stage names.
    newer = [i for i in items if {"extract", "search", "search_b", "recover"} & i["replies"].keys()]
    groups = [("full", "v2", newer), ("full", "", [i for i in items if i not in newer]), ("gate", "v2", items)]
    for arm, pipeline, chosen in groups:
        os.environ["RESEARCH_PIPELINE"] = pipeline
        os.environ["RESEARCH_JOBS_FIRST"] = "true" if arm == "gate" else ""
        slots = asyncio.Semaphore(4)
        with contextlib.redirect_stdout(io.StringIO()):
            done = await asyncio.gather(*(one(i, arm, slots) for i in chosen))
        rows.setdefault(arm, []).extend(done)
        out.write_text(json.dumps(rows, default=str), encoding="utf-8")
        print(arm, pipeline or "v1", len(done), "errors", sum(bool(r["error"]) for r in done), flush=True)


def report(out: Path) -> None:
    rows = json.loads(out.read_text(encoding="utf-8"))
    full = {r["domain"]: r for r in rows["full"] if "tier" in r}
    gate = {r["domain"]: r for r in rows["gate"] if "tier" in r}
    both = sorted(full.keys() & gate.keys())
    print(f"companies compared: {len(both)}; tiers with full research:",
          dict(collections.Counter(full[d]["tier"] for d in both)))
    for label, limited in (("default", lambda g: bool(g.get("limited"))),
                           ("NO_SOURCE=limit", lambda g: bool(g.get("under_limit")))):
        skipped = [d for d in both if limited(gate[d]["gate"] or {})]
        missed = [(d, full[d]["tier"], full[d]["score"]) for d in skipped if full[d]["tier"] != "D"]
        print(f"{label}: researched in full {len(both) - len(skipped)}, limited {len(skipped)}, "
              f"qualified companies limited {missed}")
    print("why researched in full:", dict(collections.Counter(
        (gate[d]["gate"] or {}).get("full_because") for d in both)))
    lost = [(d, full[d]["tier"]) for d in both if full[d]["signal"] == "confirmed"
            and gate[d]["signal"] != "confirmed"]
    print("openings found with research but not by the job check:", lost)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ckpt", type=Path)
    parser.add_argument("--cassette", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if not args.report_only:
        ra._prepare(ROOT / "src")
        ra.install_cassette(args.cassette)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        items = (from_checkpoints(args.ckpt) if args.ckpt
                 else list({i["domain"]: i for i in ra.saved_runs()}.values()))
        note_both_settings({i["domain"] for i in items if i.get("site_read")})
        asyncio.run(run(items, args.out))
    report(args.out)


if __name__ == "__main__":
    main()
