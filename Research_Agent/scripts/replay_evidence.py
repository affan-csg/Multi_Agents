"""Measure how strong the evidence behind the 12 core facts is, on saved Gemini replies, offline.

    python scripts/replay_evidence.py --out data/replay/evidence/before.json
    python scripts/replay_evidence.py --src <other checkout>/src --out data/replay/evidence/after.json
    python scripts/replay_evidence.py --compare data/replay/evidence/before.json data/replay/evidence/after.json

It replays every saved reply through the real research code (``replay_all.replay``: only the model is
replaced by the saved answer; no model call, no database, no contact lookup; ``--offline`` also refuses
every web request that was not recorded) and then grades each core fact the way the hand-off does
(``evidence_strength.accepted_field_strength``). It changes nothing it measures: the warning thresholds
(``handoff.MIN_CORE_COVERAGE`` / ``MIN_SUPPORTED_SHARE``) are read, never edited, and the number of
companies those warnings would flag is reported beside the evidence counts so a gain in evidence is
never confused with a lower bar.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import replay_all  # noqa: E402  (the scripts folder is not a package)

DATA = replay_all.DATA


def grade_company(done: dict[str, Any]) -> dict[str, Any]:
    from csg import evidence_strength, handoff

    company, item = done["company"], done["item"]
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    status = {k: (v or {}).get("status") for k, v in outcomes.items()
              if not k.startswith("_") and isinstance(v, dict)}
    accepted = [f for f, s in status.items() if s in handoff._ACCEPTED]
    classes = {f: evidence_strength.accepted_field_strength(data, f) for f in accepted}
    core = {}
    for field in evidence_strength.CORE_FIELDS:
        if status.get(field) == "not_applicable":
            core[field] = "not_applicable"
        elif field in classes:
            core[field] = classes[field]
        else:
            core[field] = f"missing:{status.get(field) or 'absent'}"
    applicable = [f for f in core if core[f] != "not_applicable"]
    supported_core = [f for f in applicable if core[f] in evidence_strength.SUPPORTED_CLASSES]
    supported_all = [f for f, c in classes.items() if c in evidence_strength.SUPPORTED_CLASSES]
    reasons = handoff.research_reasons(company)
    detail = {f: _why(data, f, outcomes.get(f) or {}) for f in core if core[f] == "weak"}
    return {
        "run": item["run"], "domain": item["domain"], "error": done["error"],
        "core": core, "why_weak": detail,
        "core_applicable": len(applicable),
        "core_accepted": sum(1 for f in applicable if not core[f].startswith("missing")),
        "core_supported": len(supported_core),
        "accepted_total": len(classes),
        "accepted_supported": len(supported_all),
        "supported_share": round(len(supported_all) / len(classes), 3) if classes else 0.0,
        "classes": dict(Counter(classes.values())),
        "flags": sorted(r["code"] for r in reasons if r["code"] in handoff.ADVISORY_ONLY_CODES),
        "stages_without_reply": sorted(set(done["saved"].asked_without_reply)),
    }


def _why(data: dict[str, Any], field: str, outcome: dict[str, Any]) -> list[dict[str, Any]]:
    """What stands behind one weak core fact: each evidence item, and what keeps it from settling the claim."""
    from csg import evidence_strength as es, source_authority

    owned = (str(data.get("domain") or ""), *es.stored_aliases(data))
    items = []
    for item in es._field_evidence(data, field, outcome):
        url = item.get("source_url")
        tier = es.item_tier(item, data)
        kind = source_authority.kind_of(url, own_hosts=tuple(d for d in owned if d))
        if not isinstance(tier, int) or tier > 3:
            blocker = "source_not_trusted"
        elif item.get("confidence") not in ("high", "medium"):
            blocker = "low_confidence"
        elif item.get("evidence_type") != "direct" and not item.get("grounded_statement"):
            blocker = "no_grounded_statement"
        elif es.page_refuted(item):
            blocker = "page_refuted"
        elif es.item_stale(item, field):
            blocker = "stale"
        elif tier > 2 and not source_authority.settles_alone(kind, field):
            blocker = f"kind_cannot_settle_alone:{kind}"
        else:
            blocker = "none"
        items.append({"host": es._host(url) or None, "redirect": "vertexaisearch" in str(url or ""), "tier": tier,
                      "kind": kind, "confidence": item.get("confidence"), "evidence_type": item.get("evidence_type"),
                      "grounded": bool(item.get("grounded_statement")), "model_reported": bool(item.get("model_reported")),
                      "page_check": (item.get("page_check") or {}).get("result"), "blocker": blocker})
    return items


def totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    core_classes = Counter()
    for row in rows:
        core_classes.update(c for c in row["core"].values() if c != "not_applicable")
    blockers: Counter = Counter()
    for row in rows:
        for field, items in row.get("why_weak", {}).items():
            # one count per weak fact: the best (last-listed "none" wins) reason any of its items shows
            reasons = {i["blocker"] for i in items} or {"no_evidence_item"}
            blockers["|".join(sorted(reasons))] += 1
    return {
        "weak_core_blockers": dict(blockers.most_common()),
        "companies": len(rows),
        "errors": sum(1 for r in rows if r["error"]),
        "core_slots": sum(r["core_applicable"] for r in rows),
        "core_accepted": sum(r["core_accepted"] for r in rows),
        "core_supported": sum(r["core_supported"] for r in rows),
        "accepted_facts": sum(r["accepted_total"] for r in rows),
        "supported_facts": sum(r["accepted_supported"] for r in rows),
        "flagged_evidence_weak": sum("research_evidence_weak" in r["flags"] for r in rows),
        "flagged_coverage_low": sum("research_coverage_low" in r["flags"] for r in rows),
        "core_by_class": dict(sorted(core_classes.items())),
    }


def compare(before: Path, after: Path) -> None:
    old, new = (json.loads(p.read_text(encoding="utf-8")) for p in (before, after))
    print(f"{'measure':26} {'before':>8} {'after':>8}")
    for key, value in new["totals"].items():
        if key != "core_by_class":
            print(f"{key:26} {old['totals'].get(key, '-')!s:>8} {value!s:>8}")
    print("\ncore facts by class:")
    for key in sorted(set(old["totals"]["core_by_class"]) | set(new["totals"]["core_by_class"])):
        print(f"  {key:34} {old['totals']['core_by_class'].get(key, 0):>4} {new['totals']['core_by_class'].get(key, 0):>4}")
    previous = {(r["run"], r["domain"]): r for r in old["companies"]}
    print("\ncore facts that changed class:")
    worse = 0
    for row in new["companies"]:
        was = previous.get((row["run"], row["domain"]))
        if not was:
            continue
        for field, cls in row["core"].items():
            if was["core"].get(field) != cls:
                supported_before = was["core"].get(field) in _SUPPORTED
                supported_now = cls in _SUPPORTED
                mark = "+" if supported_now and not supported_before else ("-" if supported_before and not supported_now else " ")
                worse += mark == "-"
                print(f" {mark} {row['domain']:34} {field:22} {was['core'].get(field)} -> {cls}")
    print(f"\nsupported core facts lost: {worse}")


_SUPPORTED = ("page_confirmed_corroborated", "page_confirmed", "corroborated", "grounded_authoritative")


async def run(args: argparse.Namespace) -> None:
    runs = replay_all.saved_runs()
    if args.only:
        runs = [r for r in runs if r["domain"] in args.only]
    if args.runs:
        runs = [r for r in runs if r["run"] in args.runs]
    gate = asyncio.Semaphore(args.concurrency)

    async def one(item: dict[str, Any]) -> dict[str, Any]:
        async with gate:
            done = await replay_all.replay(item, jobs=False)
            print(f"  {item['run']:22} {item['domain']}", file=sys.stderr, flush=True)
            return done

    finished = await asyncio.gather(*(one(i) for i in runs))
    rows = [grade_company(d) for d in finished]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"totals": totals(rows), "companies": rows}, indent=1, ensure_ascii=False,
                              default=str), encoding="utf-8")
    print(json.dumps(totals(rows), indent=1))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", default=str(replay_all.ROOT / "src"))
    parser.add_argument("--out")
    parser.add_argument("--cassette", default=str(DATA / "replay" / "system" / "cassette"))
    parser.add_argument("--only", nargs="*", help="domains")
    parser.add_argument("--runs", nargs="*", help="run folder names, e.g. production_2026-12")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--offline", action="store_true", help="refuse every web request that was not recorded")
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        compare(Path(args.compare[0]), Path(args.compare[1]))
        return
    if not args.out:
        parser.error("--out is required")
    replay_all.install_cassette(Path(args.cassette), offline=args.offline)
    replay_all._prepare(Path(args.src), split=False)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
