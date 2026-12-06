"""Three Gemini configurations, same companies, one shared request ledger.

    python scripts/live_arm_experiment.py --dry-run
    python scripts/live_arm_experiment.py --live --approved
    python scripts/live_arm_experiment.py --live --approved --resume

Companies: Vanta, Starburst, Abnormal. Arms: A current settings, B compact
answers only, C lower thinking level only. Each (company, arm) is its own
child process with its own disposable local database, runtime/cache folder and
reply journal, run one after another, never concurrently.

Only the *profile* stage is researched. A full company costs about six
requests; nine full runs cannot fit in 30. The profile stage is the heaviest
reply and the one that failed to ground in the saved run. Identity and
financials are taken from the saved (already paid for) research and are the
same input to every arm; no gap-fill call is made. Nothing else is called:
no Hunter, no qualification, no Outreach, no production database.

One ledger (``calls.sqlite``) counts every request to a Google host at the HTTP
transport, committed before the request leaves, never given back, and
shared by every child. Its cap is fixed when it is created and cannot be
raised or reset. The run stops if the accounting looks wrong or fewer than two
requests remain (one attempt and one retry).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests"), str(ROOT / "src")]

import call_budget  # noqa: E402

SAVED = ROOT / "data" / "live_test" / "live" / "results"
SNAPSHOT = ROOT / "data" / "quality_fixtures" / "production_snapshot_2026-12-05.json"   # a local file, not a database
BASE = ROOT / "data" / "live_test" / "arm_experiment_2026-12-06"
TOTAL_CAP = 30
PER_RUN_CAP = 4          # one attempt, its grounding retry, and two spare
MIN_REMAINING = 2
# Latin square: every arm runs first, second and third once, so a drifting
# provider or a cold cache cannot favour one configuration.
SCHEDULE = (
    ("vanta.com", "Vanta", ("A", "B", "C")),
    ("starburst.io", "Starburst", ("B", "C", "A")),
    ("abnormalsecurity.com", "Abnormal Security", ("C", "A", "B")),
)
# Phase 2 (approved 2026-12-06): A against B only, four companies that were not in phase 1, both arms
# each, order counterbalanced (A first for two companies, B first for the other two). Identity and
# financials come from the saved snapshot; only the profile stage is researched.
AB_SCHEDULE = (
    ("anyscale.com", "Anyscale", ("A", "B")),
    ("wandb.ai", "Weights & Biases", ("B", "A")),
    ("dataiku.com", "Dataiku", ("A", "B")),
    ("datarobot.com", "DataRobot", ("B", "A")),
)
AB_REQUESTS = 16          # everything that is left of the 30; it is never extended
AB_PER_RUN_CAP = 2        # one attempt and one retry
AB_BASELINE = 14          # requests already spent by phase 1
AB_TIMEOUT = 300.0        # seconds, the same for both arms
ARMS = {
    "A": "current settings",
    "B": "compact answers only (RESEARCH_COMPACT_ANSWERS=true)",
    "C": "lower thinking only (RESEARCH_GEMINI_THINKING_LEVEL=low)",
}
_FLAGS = ("RESEARCH_COMPACT_ANSWERS", "RESEARCH_GEMINI_THINKING_LEVEL")


def key_of(domain: str, arm: str) -> str:
    return f"{domain}|{arm}"


# --------------------------------------------------------------------- child
def _strip_profile(company, fields) -> None:
    """The saved company without its profile-stage answers, so the stage has to be researched."""
    from csg.models import Company

    blank = Company(domain=company.domain)
    for name in fields:
        if name in Company.model_fields:
            setattr(company, name, getattr(blank, name))
    company.research_evidence = [e for e in company.research_evidence
                                 if not (isinstance(e, dict) and e.get("field") in fields)]
    out = company.research_outcomes
    for name in list(out):
        if name in fields or name in ("_summary", "_metrics", "_gap_attempts", "_reconciliation",
                                      "_page_confirmation", "_missing_response_fields"):
            out.pop(name, None)
    grounding = out.get("_grounding")
    if isinstance(grounding, dict) and grounding.get("unavailable_stages"):
        grounding["unavailable_stages"] = [s for s in grounding["unavailable_stages"] if s != "profile"]


def _measure(company, ledger, key: str, journal, seconds: float, fields) -> dict:
    from csg import evidence_strength, handoff
    from csg.discovery import reply_journal, research

    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    accepted_status = ("accepted_and_mapped", "carried_forward")
    status = {f: (outcomes.get(f) or {}).get("status") for f in fields}
    accepted = [f for f, s in status.items() if s in accepted_status]
    classes = {f: evidence_strength.accepted_field_strength(data, f) for f in accepted}
    strong = [f for f, c in classes.items() if c in evidence_strength.SUPPORTED_CLASSES]
    core = [f for f in evidence_strength.CORE_FIELDS if f in fields]
    replies = []
    for entry in journal.entries("profile"):
        try:
            replies.append(research._reply_summary(reply_journal._rebuild(entry["response"]), replayed=False))
        except Exception as exc:  # a reply that cannot be read is reported, not hidden
            replies.append({"unreadable": f"{type(exc).__name__}: {exc}"})
    full_status = {n: (r or {}).get("status") for n, r in outcomes.items()
                   if not n.startswith("_") and isinstance(r, dict)}
    applicable = [f for f in evidence_strength.CORE_FIELDS if full_status.get(f) != "not_applicable"]
    covered = [f for f in applicable if full_status.get(f) in accepted_status
               and not evidence_strength.page_refutation(data, f)]
    refuted = {f: evidence_strength.page_refutation(data, f) for f in full_status
               if full_status[f] in accepted_status and evidence_strength.page_refutation(data, f)}
    tokens = {k: sum(r.get(k, 0) for r in replies) for k in ("thinking_tokens", "answer_tokens", "prompt_tokens")}
    return {
        "key": key, "seconds": round(seconds, 1),
        "requests": ledger.used(key), "requests_refused": ledger.refused(key),
        "replies": replies, "replies_received": len(replies),
        "first_attempt_grounded": bool(replies and replies[0].get("grounded")),
        "retried": ledger.used(key) > 1,
        "grounded_after_retry": bool(len(replies) > 1 and any(r.get("grounded") for r in replies[1:])),
        "ended_grounded": any(r.get("grounded") for r in replies),
        "tokens": tokens,
        "profile_fields": list(fields), "profile_status": status,
        "profile_accepted": accepted, "profile_coverage": round(len(accepted) / len(fields), 3),
        "profile_core_fields": core, "profile_core_accepted": [f for f in core if f in accepted],
        "evidence_classes": classes,
        "strong_evidence_share": round(len(strong) / len(accepted), 3) if accepted else 0.0,
        "unsupported_claims": sorted({f for f, c in classes.items()
                                      if c in ("unsupported", "partly_unsupported", "navigation_text",
                                               "not_meaningful")}
                                     | {f for f, why in refuted.items() if why in ("unsupported", "not_meaningful")}),
        # only a page that states something different is a contradiction; a page that
        # does not state the claim is "unsupported" (it was mislabelled before)
        "contradicted_claims": sorted({f for f, c in classes.items() if c == "contradicted"}
                                      | {f for f, why in refuted.items() if why == "contradicted"}),
        "full_company_core_coverage": round(len(covered) / len(applicable), 3) if applicable else 0.0,
        "gate_reasons": [r["code"] for r in handoff.research_reasons(company)],
        "gate_passes_evidence_test": not handoff.research_reasons(company),
        "stage_metrics": [m for m in (outcomes.get("_metrics") or {}).get("stage_metrics", [])
                          if m.get("stage") == "profile"],
        "research": data,
    }


async def _child_async(domain: str, name: str, arm: str, ledger, workdir: Path, live: bool,
                       source: str = "saved", timeout: float = 180.0) -> dict:
    from csg import page_confirmation
    from csg.discover import ENRICH_REQUEST_VERSION
    from csg.discovery import reply_journal, research
    from csg.models import Company

    if source == "snapshot":
        rows = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["companies"]
        saved = next(r for r in rows if r.get("domain") == domain)
    else:
        saved = json.loads((SAVED / f"{domain}.json").read_text(encoding="utf-8"))["research"]
    company = Company.model_validate(saved)
    fields = research._STAGE_FIELDS["profile"]
    _strip_profile(company, fields)
    research.RESEARCH_GAP_CALL_BUDGET = 0          # the profile stage only
    key = key_of(domain, arm)
    journal = reply_journal.ReplyJournal(f"{domain}@{arm}", ledger.load_checkpoint, ledger.save_checkpoint,
                                         ENRICH_REQUEST_VERSION)
    started = time.monotonic()
    with call_budget.for_company(key), reply_journal.use(journal):
        reason = await research.enrich_company_firmographics(
            company, run_id=f"arm-{arm}", resume_stages=("identity", "financials"), timeout_seconds=timeout)
        seconds = time.monotonic() - started
        async with page_confirmation.PageReader() as reader:
            await page_confirmation.confirm_safely(company, reader, postings=())
    report = _measure(company, ledger, key, journal, seconds, fields)
    report.update(domain=domain, arm=arm, arm_name=ARMS[arm], stage_reason=reason, live=live,
                  source=source, timeout_seconds=timeout)
    return report


def child(args) -> None:
    import live_gemini_test as base
    import pg_harness

    live = args.live
    folder = Path(args.folder)
    for flag in _FLAGS:
        os.environ.pop(flag, None)
    if args.arm == "B":
        os.environ["RESEARCH_COMPACT_ANSWERS"] = "true"
    if args.arm == "C":
        os.environ["RESEARCH_GEMINI_THINKING_LEVEL"] = "low"
    ledger = call_budget.Ledger(Path(args.ledger), create=False,        # reads the fixed cap
                                lower_per_company=args.max_per_run)
    run = folder / f"{args.domain}__{args.arm}"
    run.mkdir(parents=True, exist_ok=True)
    pg_bin, postgrest = os.environ["CSG_TEST_PG_BIN"], os.environ["CSG_TEST_POSTGREST"]
    with pg_harness.disposable_cluster(run, Path(pg_bin), postgrest=Path(postgrest)) as cluster:
        base._environment(cluster, live, run)                         # also isolates CSG_RUNTIME_DIR
        if not live:
            base._offline()
        with call_budget.enforced(ledger):
            base._local_database()
            base._preflight()
            report = asyncio.run(_child_async(args.domain, args.name, args.arm, ledger, run, live,
                                                      args.source or "saved", args.timeout or 180.0))
    (run / "result.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")


# ------------------------------------------------------------- orchestrator
def orchestrate(args) -> dict:
    folder = BASE / ("live" if args.live else "dry")
    ledger_path = folder / "calls.sqlite"
    cap = args.cap
    if cap > TOTAL_CAP:
        raise SystemExit(f"the cap is {TOTAL_CAP} and cannot be raised")
    ledger = call_budget.Ledger(ledger_path, create=not args.resume, cap=cap, per_company=PER_RUN_CAP)
    folder.mkdir(parents=True, exist_ok=True)
    stopped = None
    for domain, name, arms in SCHEDULE:
        for arm in arms:
            done = folder / f"{domain}__{arm}" / "result.json"
            if done.exists():
                continue
            remaining = ledger.cap - ledger.used()
            if remaining < MIN_REMAINING:
                stopped = f"only {remaining} request(s) left; not starting {domain} arm {arm}"
                break
            if ledger.used(key_of(domain, arm)):
                stopped = f"{domain} arm {arm} already spent requests but has no result; refusing to repeat it"
                break
            print(f"{domain} arm {arm}: {ledger.used()}/{ledger.cap} used, starting", flush=True)
            cmd = [sys.executable, __file__, "--child", "--domain", domain, "--name", name, "--arm", arm,
                   "--folder", str(folder), "--ledger", str(ledger_path)] + (["--live", "--approved"] if args.live else [])
            code = subprocess.run(cmd, cwd=ROOT).returncode
            summary = ledger.summary()
            unsettled = summary["outcomes"].get("sent, no result recorded", 0)
            if code != 0:
                stopped = f"{domain} arm {arm} exited with {code}"
            elif summary["requests"] > ledger.cap or unsettled:
                stopped = f"accounting inconsistent: {summary}"
            if stopped:
                break
        if stopped:
            break
    summary = ledger.summary()
    summary["stopped"] = stopped
    summary["finished"] = sorted(p.parent.name for p in folder.glob("*/result.json"))
    (folder / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def orchestrate_ab(args) -> dict:
    """Phase 2: A against B on four new companies, inside what is left of the one ledger."""
    folder = BASE / ("live" if args.live else "ab_dry")
    ledger_path = folder / "calls.sqlite"
    if args.live:
        # The same ledger as phase 1: never recreated, never reset, its cap untouched.
        ledger = call_budget.Ledger(ledger_path, create=False, lower_per_company=AB_PER_RUN_CAP)
        if ledger.cap != TOTAL_CAP:
            raise SystemExit(f"the ledger cap is {ledger.cap}, expected {TOTAL_CAP}")
    else:
        ledger = call_budget.Ledger(ledger_path, create=not args.resume, cap=TOTAL_CAP, per_company=AB_PER_RUN_CAP)
        ledger = call_budget.Ledger(ledger_path, create=False, lower_per_company=AB_PER_RUN_CAP)
    ab_keys = {key_of(d, a) for d, _, arms in AB_SCHEDULE for a in arms}
    summary0 = ledger.summary()
    spent_ab = sum(n for k, n in summary0["by_company"].items() if k in ab_keys)
    baseline = summary0["requests"] - spent_ab
    if args.live and baseline != AB_BASELINE:
        raise SystemExit(f"the ledger shows {baseline} requests outside phase 2, expected {AB_BASELINE}: not starting")
    folder.mkdir(parents=True, exist_ok=True)
    stopped = None
    for domain, name, arms in AB_SCHEDULE:
        for arm in arms:
            done = folder / f"{domain}__{arm}" / "result.json"
            if done.exists():
                continue
            used_ab = ledger.used() - baseline
            if args.live and used_ab + AB_PER_RUN_CAP > AB_REQUESTS:
                stopped = f"phase 2 has used {used_ab} of {AB_REQUESTS}; another run could exceed it"
                break
            if ledger.cap - ledger.used() < MIN_REMAINING:
                stopped = f"only {ledger.cap - ledger.used()} request(s) left; not starting {domain} arm {arm}"
                break
            if ledger.used(key_of(domain, arm)):
                stopped = f"{domain} arm {arm} already spent requests but has no result; refusing to repeat it"
                break
            print(f"{domain} arm {arm}: {ledger.used()}/{ledger.cap} used, starting", flush=True)
            cmd = [sys.executable, __file__, "--child", "--domain", domain, "--name", name, "--arm", arm,
                   "--folder", str(folder), "--ledger", str(ledger_path), "--source", "snapshot",
                   "--timeout", str(AB_TIMEOUT), "--max-per-run", str(AB_PER_RUN_CAP)] \
                + (["--live", "--approved"] if args.live else [])
            code = subprocess.run(cmd, cwd=ROOT).returncode
            summary = ledger.summary()
            unsettled = summary["outcomes"].get("sent, no result recorded", 0)
            if code != 0:
                stopped = f"{domain} arm {arm} exited with {code}"
            elif summary["requests"] > ledger.cap or unsettled:
                stopped = f"accounting inconsistent: {summary}"
            elif any(n > AB_PER_RUN_CAP for k, n in summary["by_company"].items() if k in ab_keys):
                stopped = f"a run exceeded its {AB_PER_RUN_CAP} requests: {summary['by_company']}"
            if stopped:
                break
        if stopped:
            break
    summary = ledger.summary()
    summary["stopped"] = stopped
    summary["phase2_requests"] = summary["requests"] - baseline
    summary["finished"] = sorted(p.parent.name for p in folder.glob("*/result.json") if p.parent.name.split("__")[0]
                                 in {d for d, _, _ in AB_SCHEDULE})
    (folder / "summary_ab.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--approved", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--cap", type=int, default=TOTAL_CAP)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--ab", action="store_true", help="phase 2: A against B on four new companies")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--max-per-run", type=int, dest="max_per_run")
    for name in ("domain", "name", "arm", "folder", "ledger", "source"):
        parser.add_argument(f"--{name}")
    args = parser.parse_args()
    if args.live and not args.approved:
        raise SystemExit("--live spends real Gemini calls and needs --approved")
    if not (args.live or args.dry_run or args.child):
        raise SystemExit("choose --dry-run or --live --approved")
    if not os.environ.get("CSG_TEST_PG_BIN") or not os.environ.get("CSG_TEST_POSTGREST"):
        raise SystemExit("set CSG_TEST_PG_BIN and CSG_TEST_POSTGREST")
    if args.child:
        child(args)
    else:
        print(json.dumps(orchestrate_ab(args) if args.ab else orchestrate(args), indent=1))


if __name__ == "__main__":
    main()
