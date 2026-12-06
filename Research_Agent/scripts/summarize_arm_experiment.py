"""Tables from a finished arm experiment (reads saved results only; no network)."""
import json
import sys
from pathlib import Path

folder = Path(sys.argv[1] if len(sys.argv) > 1 else
              "data/live_test/arm_experiment_2026-12-06/live")
rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*/result.json"))]
rows.sort(key=lambda r: (r["arm"], r["domain"]))
head = ("arm", "company", "req", "1st grounded", "retried", "ended grounded", "profile cov", "strong",
        "unsupported", "contradicted", "core cov (full)", "think tok", "answer tok", "prompt tok", "sec", "gate")
print("| " + " | ".join(head) + " |\n|" + "---|" * len(head))
for r in rows:
    t = r["tokens"]
    print("| " + " | ".join(str(x) for x in (
        r["arm"], r["domain"].split(".")[0], r["requests"], r["first_attempt_grounded"], r["retried"],
        r["ended_grounded"], f'{len(r["profile_accepted"])}/{len(r["profile_fields"])}',
        f'{r["strong_evidence_share"]:.0%}', len(r["unsupported_claims"]), len(r["contradicted_claims"]),
        f'{r["full_company_core_coverage"]:.0%}', t["thinking_tokens"], t["answer_tokens"], t["prompt_tokens"],
        round(r["seconds"]), "pass" if r["gate_passes_evidence_test"] else ",".join(r["gate_reasons"]))) + " |")
print("\nPer arm")
for arm in "ABC":
    sel = [r for r in rows if r["arm"] == arm]
    if not sel:
        continue
    n = len(sel)
    print(f'{arm}: runs={n} requests={sum(r["requests"] for r in sel)} '
          f'first-attempt grounded={sum(r["first_attempt_grounded"] for r in sel)}/{n} '
          f'retried={sum(r["retried"] for r in sel)} ended grounded={sum(r["ended_grounded"] for r in sel)}/{n} '
          f'mean profile coverage={sum(len(r["profile_accepted"])/len(r["profile_fields"]) for r in sel)/n:.0%} '
          f'mean strong={sum(r["strong_evidence_share"] for r in sel)/n:.0%} '
          f'tokens={sum(sum(r["tokens"].values()) for r in sel)} sec={sum(r["seconds"] for r in sel):.0f}')
