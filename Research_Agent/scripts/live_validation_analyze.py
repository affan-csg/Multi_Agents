"""Tables for the live validation report, from the saved live run (no network, no model)."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
V = ROOT / "data" / "live_validation"
R = ROOT / "data" / "replay"
ORDER = ("onetrust.com", "beyondtrust.com", "pindrop.com", "secureworks.com", "apptega.com", "cyble.com", "fullstory.com")
MARKET = ("products", "customers", "partnerships", "recent_news", "initiatives", "stated_challenges")
MISSING = {"absent", "not_searched", "searched_but_not_found", "not_returned", "discovery_hint_unverified", "not_applicable"}


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    live = {x["domain"]: x for x in load(V / "live" / "results.json")["results"]}
    rerun = {x["domain"]: x for x in load(V / "live_cyble_rerun" / "results.json")["results"]}
    base = load(R / "final_test_baseline.json")
    after = load(R / "final_test_recovered_final.json")
    inputs = load(V / "inputs.json")["baseline_metrics"]
    base_fields = set(next(iter(base["detail"]))["statuses"])
    stored = {x["domain"]: x["stored_statuses"] for x in after["detail"]}
    replay = {x["domain"]: x["statuses"] for x in after["detail"]}

    def acc(statuses: dict, fields) -> int:
        return sum(1 for f in fields if statuses.get(f) == "accepted")

    all_fields = set(next(iter(after["detail"]))["statuses"])
    print("## coverage (accepted fields)")
    print("domain | final-test 35 | offline-replay 35 | live 35 | final-test 41 | offline-replay 41 | live 41")
    tot = Counter()
    samples = {"first": dict(live), "rerun": {**live, "cyble.com": rerun["cyble.com"]}}
    for name, sample in samples.items():
        for d in ORDER:
            s = sample[d]["statuses"]
            tot[(name, "35")] += acc(s, base_fields)
            tot[(name, "41")] += acc(s, all_fields)
    for d in ORDER:
        s, r2 = live[d]["statuses"], rerun.get(d, {}).get("statuses")
        extra = f"  (cyble rerun 35/41: {acc(r2, base_fields)}/{acc(r2, all_fields)})" if r2 else ""
        print(f"{d} | {acc(stored[d], base_fields)} | {acc(replay[d], base_fields)} | {acc(s, base_fields)} | "
              f"{acc(stored[d], all_fields)} | {acc(replay[d], all_fields)} | {acc(s, all_fields)}{extra}")
    print("TOTAL final-test 35/41:", sum(acc(stored[d], base_fields) for d in ORDER), sum(acc(stored[d], all_fields) for d in ORDER),
          "| offline replay 35/41:", sum(acc(replay[d], base_fields) for d in ORDER), sum(acc(replay[d], all_fields) for d in ORDER))
    for name in samples:
        print(f"LIVE ({name}) 35/41:", tot[(name, '35')], tot[(name, '41')])

    for label, sample in (("first sample", live), ("Cyble re-measured", {**live, "cyble.com": rerun["cyble.com"]})):
        print(f"\n## per-company live detail ({label})")
        print("domain | accepted | grounded | page | own-site | candidates | not_returned | not_found/absent/n.a. | requests | seconds | stage failures")
        for d in ORDER:
            x = sample[d]
            c = x["counts"]
            path = x["accepted_by_path"]
            gone = sum(v for k, v in c.items() if k in MISSING and k != "not_returned")
            fails = [f"{s['stage']}:{s['reason']}" for s in x["stages"] if s["reason"]]
            print(f"{d} | {x['accepted']} | {path.get('grounded', 0)} | {path.get('page_verified', 0)} | {path.get('own_site', 0)} | "
                  f"{c.get('candidate', 0)} | {c.get('not_returned', 0)} | {gone} | {x['request_count']} | {x['seconds']} | {', '.join(fails) or '-'}")

    print("\n## replies: grounding on first attempts (every live reply is a first attempt; no blind retry)")
    for label, sample in (("first sample", live), ("Cyble re-measured", {**live, "cyble.com": rerun["cyble.com"]})):
        replies = [(d, s["stage"], r) for d in ORDER for s in sample[d]["stages"] for r in s["replies"]]
        text = [r for r in replies if (r[2].get("text_length") or 0) > 0]
        grounded = [r for r in text if r[2].get("grounded")]
        by_stage: Counter = Counter()
        tot_stage: Counter = Counter()
        for d, st, r in text:
            tot_stage[st] += 1
            by_stage[st] += bool(r.get("grounded"))
        empty = [(d, st) for d, st, r in replies if not (r.get("text_length") or 0)]
        recit = [(d, st) for d, st, r in replies if "RECITATION" in (r.get("finish_reasons") or [])]
        print(f"{label}: replies with text {len(text)}, grounded {len(grounded)} ({100*len(grounded)//max(1,len(text))}%); "
              f"empty {len(empty)}, RECITATION {len(recit)}; by stage " +
              ", ".join(f"{k} {by_stage[k]}/{tot_stage[k]}" for k in tot_stage))
    fb = load(V / "baseline_replies.json")
    fa = [r for r in fb["first"] if (r.get("text_length") or 0) > 0]
    print(f"Final Test: first attempts with text {len(fa)}, grounded {sum(bool(r['grounded']) for r in fa)}; "
          f"all replies with text {sum(1 for r in fb['all'] if (r.get('text_length') or 0) > 0)}, "
          f"grounded {sum(bool(r['grounded']) for r in fb['all'])}; RECITATION {sum('RECITATION' in (r.get('finish_reasons') or []) for r in fb['all'])}")

    print("\n## recovery (candidates created by ungrounded replies -> confirmed on a page)")
    ev = []
    for f in ("live", "live_cyble_rerun"):
        ev += [json.loads(l) for l in (V / f / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    rec = [e for e in ev if e.get("event") == "research_recovery"]
    print("events", len(rec), "| claims attempted", sum(e["details"].get("attempted", 0) for e in rec),
          "| verified", sum(e["details"].get("verified", 0) for e in rec), "| of which own site", sum(e["details"].get("own_site", 0) for e in rec),
          "| pages read", sum(e["details"].get("pages", 0) for e in rec), "| seconds", round(sum(e["details"].get("seconds", 0) for e in rec), 1))
    for label, sample in (("first sample", live), ("Cyble re-measured", {**live, "cyble.com": rerun["cyble.com"]})):
        pv = sum(sample[d]["accepted_by_path"].get("page_verified", 0) for d in ORDER)
        osf = sum(sample[d]["accepted_by_path"].get("own_site", 0) for d in ORDER)
        cand = sum(len(sample[d]["candidates"]) for d in ORDER)
        print(f"{label}: page-verified {pv}, own-site {osf}, candidates still unverified {cand}; "
              f"recovered share of values ungrounded replies carried = {pv}/{pv + cand} = {100*pv//max(1,pv+cand)}%")

    print("\n## market stage")
    for d in ORDER:
        s = live[d]["statuses"]
        print(d, {f: s[f] for f in MARKET})
    for label, sample in (("first sample", live), ("Cyble re-measured", {**live, "cyble.com": rerun["cyble.com"]})):
        c: Counter = Counter()
        for d in ORDER:
            for f in MARKET:
                c[(f, sample[d]["statuses"][f])] += 1
        print(label, {f: {k[1]: v for k, v in c.items() if k[0] == f} for f in MARKET})
        mk = [sample[d]["stages"] for d in ORDER]
        print("  market-stage reply grounded:", [next((r.get("grounded") for s in st if s["stage"] == "market" for r in s["replies"]), None) for st in mk])

    print("\n## latency and requests")
    print("domain | final-test seconds | final-test requests | live seconds | live requests")
    for d in ORDER:
        m = inputs[d]
        calls = sum(s.get("calls") or 0 for s in m["stage_metrics"])
        print(f"{d} | {round((m['elapsed_ms'] or 0)/1000)} | {calls} | {live[d]['seconds']} | {live[d]['request_count']}")
    print("Cyble re-measured:", rerun["cyble.com"]["seconds"], "s,", rerun["cyble.com"]["request_count"], "requests")
    st: Counter = Counter()
    n: Counter = Counter()
    for d in ORDER:
        for s in live[d]["stages"]:
            if d == "cyble.com" and s["stage"] == "gap_fill":
                continue  # host was asleep
            st[s["stage"]] += s["seconds"]
            n[s["stage"]] += 1
    print("mean seconds by stage (live, Cyble gap-fill excluded):", {k: round(v / n[k]) for k, v in st.items()})

    print("\n## fields accepted in Final Test but not in the live run (35-field set)")
    for d in ORDER:
        lost = sorted(f for f in base_fields if stored[d].get(f) == "accepted" and live[d]["statuses"].get(f) != "accepted")
        won = sorted(f for f in base_fields if stored[d].get(f) != "accepted" and live[d]["statuses"].get(f) == "accepted")
        print(f"{d}: lost {len(lost)} {lost}")
        print(f"{d}: gained {len(won)} {won}")
    print("\n## unique candidate reasons (live)")
    rc: Counter = Counter()
    for d in ORDER:
        for c in live[d]["candidates"]:
            rc[c["reason_code"]] += 1
    print(dict(rc))


if __name__ == "__main__":
    main()
