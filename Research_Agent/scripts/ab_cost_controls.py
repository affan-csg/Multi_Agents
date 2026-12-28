"""Research one company with a chosen set of cost controls, and compare two runs.

Dry run unless ``--apply``: without it nothing is called and nothing is spent.
With it, Gemini is called and billed, under a hard stop (``--cap``). The database
settings are blanked, so nothing is written to Supabase and no company is saved.
Hunter, the other providers and the Outreach hand-off are never reached: this
runs company research only (no discovery, scoring run, qualification or jobs).

    python scripts/ab_cost_controls.py run --domain example.com --name Example --arm control --apply --cap 4
    python scripts/ab_cost_controls.py run --domain example.com --name Example --arm optimized --apply --cap 4
    python scripts/ab_cost_controls.py run --domain example.com --name Example --arm v2 --apply --cap 1
    python scripts/ab_cost_controls.py compare data/ab/example.com_control.json data/ab/example.com_optimized.json

The cap is checked before each request, so a request already in flight can take
the total past it. Grounding is counted at full price (no free allowance).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPACING_SECONDS = 10.0
RATE_IN, RATE_OUT, RATE_CACHED, RATE_QUERY = 1.50 / 1e6, 7.50 / 1e6, 0.15 / 1e6, 14.0 / 1000
_BLANKED = ("RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "HUNTER_API_KEY", "GROQ_API_KEY",
            "TAVILY_API_KEY", "ANTHROPIC_API_KEY", "OUTREACH_API_BASE", "GEMINI_API_KEY_2",
            "GEMINI_API_KEY_3")


def arm_environment(arm: str, flags: str) -> dict[str, str]:
    """The cost-control variables for one arm; the control arm has every one off."""
    from csg import cost_controls

    # Low thinking is left out of the combined arm: it lost evidence in the live test.
    combined = tuple(f for f in cost_controls.FLAGS if f != cost_controls.LOW_THINKING)
    # v2 is the read-first pipeline with every other switch off.
    on = {"control": (), "optimized": combined, "medium_thinking": (), "v2": ()}.get(arm)
    if on is None:
        on = tuple(f"RESEARCH_OPT_{name.strip().upper()}" for name in flags.split(",") if name.strip())
        unknown = [f for f in on if f not in cost_controls.FLAGS]
        if not on or unknown:
            raise SystemExit(f"--arm custom needs --flags from {[f[13:].lower() for f in cost_controls.FLAGS]}")
    return {**{flag: ("true" if flag in on else "") for flag in cost_controls.FLAGS},
            "RESEARCH_GEMINI_THINKING_LEVEL": "medium" if arm == "medium_thinking" else "",
            cost_controls.REASK_STAGES: "",
            "RESEARCH_PIPELINE": "v2" if arm == "v2" else ""}


def call_cost(response: object) -> dict[str, float]:
    meta = getattr(response, "usage_metadata", None)

    def number(name: str) -> int:
        return int(getattr(meta, name, 0) or 0)

    queries = sum(len(getattr(getattr(c, "grounding_metadata", None), "web_search_queries", None) or [])
                  for c in (getattr(response, "candidates", None) or []))
    prompt, cached = number("prompt_token_count"), number("cached_content_token_count")
    output, thinking = number("candidates_token_count"), number("thoughts_token_count")
    tool = number("tool_use_prompt_token_count")
    usd = ((max(prompt - cached, 0) + tool) * RATE_IN + cached * RATE_CACHED
           + (output + thinking) * RATE_OUT + queries * RATE_QUERY)
    return {"prompt": prompt, "output": output, "thinking": thinking, "queries": queries,
            "usd": round(usd, 6)}


def _local_pacing(spacing: float = SPACING_SECONDS) -> None:
    """Stand in for the database-backed scheduler, which refuses requests without one.

    One request every ``spacing`` seconds, from this process only. It shares no
    quota state with production, so do not run it while research jobs are active.
    """
    from csg import gemini_queue

    last = [0.0]

    def reserve() -> dict:
        now = time.monotonic()
        wait = max(0.0, last[0] + spacing - now)
        last[0] = now + wait
        return {"wait_seconds": wait}

    gemini_queue._reserve = reserve
    gemini_queue._record = lambda *args, **kwargs: {"recorded": True}


def _guard(calls: list[dict], cap: float, rows: list[dict], out: Path) -> None:
    """Record every Gemini request and stop the process before one past the cap.

    Each reply is written to disk as it arrives, so a stop loses nothing paid for.
    """
    from google.genai import models

    def before(model: str) -> None:
        if model != "gemini-3.8-flash":
            raise RuntimeError(f"blocked model {model!r}")
        spent = sum(c.get("usd", 0) for c in calls)
        if spent >= cap:
            print(f"STOP: ${spent:.2f} reached the ${cap:.2f} cap", flush=True)
            from csg import usage_tracker
            usage_tracker.flush(10)
            (out / "stopped.json").write_text(json.dumps({"calls": calls, "rows": rows}, indent=1,
                                                         default=str), encoding="utf-8")
            os._exit(3)

    def after(response: object, started: float) -> None:
        calls.append({**call_cost(response), "seconds": round(time.time() - started, 1)})
        with open(out / "replies.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps({"call": calls[-1], "reply": response.model_dump(
                mode="json", exclude_none=True)}, default=str) + "\n")
        print(f"  [call {len(calls)}] ${calls[-1]['usd']:.3f} queries={calls[-1]['queries']}", flush=True)

    sync, async_ = models.Models.generate_content, models.AsyncModels.generate_content

    def wrapped(self, *args, **kwargs):
        before(kwargs.get("model"))
        started = time.time()
        response = sync(self, *args, **kwargs)
        after(response, started)
        return response

    async def wrapped_async(self, *args, **kwargs):
        before(kwargs.get("model"))
        started = time.time()
        response = await async_(self, *args, **kwargs)
        after(response, started)
        return response

    models.Models.generate_content, models.AsyncModels.generate_content = wrapped, wrapped_async


def evidence_summary(outcomes: dict) -> dict[str, dict[str, object]]:
    """Per field: its status, how it was verified, and its value."""
    return {
        field: {"status": o.get("status"), "verification": o.get("verification"), "value": o.get("value")}
        for field, o in outcomes.items() if not field.startswith("_") and isinstance(o, dict)
    }


def supported(fields: dict) -> set[str]:
    """Accepted fields that do not rest on the model's word alone."""
    return {f for f, o in fields.items()
            if o.get("status") in ("accepted_and_mapped", "accepted", "carried_forward")
            and o.get("verification") != "model_reported"}


def run(args: argparse.Namespace) -> None:
    sys.path.insert(0, str(ROOT / "src"))
    environment = arm_environment(args.arm, args.flags)
    on = [f"{flag}={value}" for flag, value in environment.items() if value]
    print(f"arm={args.arm} domain={args.domain} cap=${args.cap:.2f} flags={on or 'none'}")
    if not args.apply:
        print("Dry run: nothing called, nothing spent. Add --apply to run it.")
        return
    for key in _BLANKED:       # an empty value wins: .env never overrides a set variable
        os.environ[key] = ""
    os.environ.update(environment)

    from csg.discovery import research
    from csg.models import Company

    from csg import usage_tracker

    out = ROOT / "data" / "ab" / f"{args.domain}_{args.arm}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "replies.jsonl").unlink(missing_ok=True)
    rows: list[dict] = []      # one per attempt, with its stage, kept here instead of the database
    usage_tracker._write_row = rows.append
    calls: list[dict] = []
    _guard(calls, args.cap, rows, out)
    _local_pacing()
    company = Company(domain=args.domain, name=args.name)
    started = time.time()
    failure = asyncio.run(research.enrich_company_firmographics(
        company, run_id="ab-test",
        timeout_seconds=float(os.environ.get("RESEARCH_ENRICH_TIMEOUT_SECONDS", "300"))))
    usage_tracker.flush(20)
    # Production runs the free site-profile step after research; what the Dashboard shows as
    # Verified includes what it reads.
    from csg import found_values
    from csg.discovery import site_profile
    asyncio.run(site_profile.profile_official_site(company))
    verified = sorted(f for f, ok in found_values.support(company).items() if ok)
    result = {
        "arm": args.arm, "flags": on, "domain": args.domain, "failure": failure,
        "seconds": round(time.time() - started), "calls": calls,
        "usd": round(sum(c["usd"] for c in calls), 4),
        "fields": evidence_summary(company.research_outcomes), "verified": verified, "rows": rows,
        "outcomes": company.research_outcomes,
        "evidence": company.research_evidence,
    }
    target = ROOT / "data" / "ab" / f"{args.domain}_{args.arm}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    print(f"calls={len(calls)} cost=${result['usd']:.2f} supported={len(supported(result['fields']))}"
          f" dashboard_verified={len(verified)}"
          f" -> {target}")


def compare(args: argparse.Namespace) -> None:
    a, b = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (args.control, args.other))
    for label, data in (("control", a), ("other", b)):
        totals = {k: sum(c.get(k, 0) for c in data["calls"]) for k in ("queries", "thinking", "output")}
        print(f"{label}: ${data['usd']:.2f} calls={len(data['calls'])} {totals} seconds={data['seconds']}"
              f" supported={len(supported(data['fields']))}")
    lost = sorted(supported(a["fields"]) - supported(b["fields"]))
    print("supported only in control:", lost or "none")
    print("supported only in other:", sorted(supported(b["fields"]) - supported(a["fields"])) or "none")
    for field in sorted(supported(a["fields"]) & supported(b["fields"])):
        if a["fields"][field]["value"] != b["fields"][field]["value"]:
            print(f"value differs, check by hand: {field}: {a['fields'][field]['value']!r}"
                  f" | {b['fields'][field]['value']!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("run")
    one.add_argument("--domain", required=True)
    one.add_argument("--name", required=True)
    one.add_argument("--arm", choices=("control", "optimized", "medium_thinking", "custom", "v2"), required=True)
    one.add_argument("--flags", default="", help="for --arm custom: skip_reask,low_thinking,...")
    one.add_argument("--cap", type=float, default=4.0)
    one.add_argument("--apply", action="store_true")
    one.set_defaults(func=run)
    two = sub.add_parser("compare")
    two.add_argument("control")
    two.add_argument("other")
    two.set_defaults(func=compare)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
