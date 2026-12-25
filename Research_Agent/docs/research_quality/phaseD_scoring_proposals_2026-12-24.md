# Phase D — Scoring & Qualification review (PROPOSAL ONLY)

**2026-12-24. No formula or threshold was changed. Every number below is computed
offline, read-only, from the stored `scores` rows (zero credits, no writes).**

The user's instruction for this phase: *"Provide evidence-backed improvement
proposals with before/after comparisons, but do not change scoring formulas or
tier thresholds."* Nothing here is applied. Each proposal is a decision for the
owner.

---

## 1. What the data actually shows

Stored distribution (latest score per company, 177 scored):

| Signal | n | min | median | max | Tiers |
|---|---|---|---|---|---|
| **confirmed** | 86 | 0.0 | 46.8 | 75.6 | A6 B32 C24 D24 |
| **unknown** | 89 | 7.3 | 25.5 | **31.7** | **D89** |
| none | 2 | 0.0 | 9.0 | 18.0 | D2 |

Every A/B/C company has a confirmed signal. Every unknown-signal company is
Tier D. The audit named this; Phase D explains *why the ceiling is 31.7* and
whether the scoring is at fault.

---

## 2. The audit's §5.1 proposal is ALREADY implemented

The audit asked: *should unknown (not confirmed-zero) hiring mark the dimension
unavailable and rescale, instead of zeroing it?*

**It already does.** `scoring.py` has two levels of missing-data handling:

1. **Within a dimension** (`_Dimension.finalize`): components with no input are
   skipped and the dimension rescales over what was available, capped at
   `MAX_RESCALE = 1.35`.
2. **Across dimensions** (`evaluate`, lines 655-667): a dimension that is wholly
   blind (`completeness == 0`) has its weight redistributed across the scorable
   dimensions, again capped at `MAX_RESCALE`.

When hiring is unknown, `_hiring_need` (35) and `_csg_delivery_fit` (10) go
wholly blind, so 45 points become `blind_weight`, `scorable = 55`, and the
total is multiplied by `min(100/55, 1.35) = 1.35`. Unknown hiring is **not**
scored as a confirmed zero — it is already treated as "unavailable, rescale,
capped," exactly the policy §5.1 asked for.

A synthetic company with strong firmographics + financials + any buying signal
and unknown hiring reaches **36.8 → Tier C** today. So the path §5.1 wanted is
open; real unknown-signal companies simply do not have the supporting data to
walk it (see §4).

**Conclusion: no change is warranted for §5.1. It would be re-implementing
behaviour that exists.**

---

## 3. The one real lever: the `MAX_RESCALE` cap

The 31.7 ceiling is set by the cap. The top unknown-signal scorers
(secureworks, bakkt, rubicon, sisfirst) all have Firmographic 13.5 + Financial
10.0 + everything else 0, and `23.5 × 1.35 = 31.7`.

Cap sensitivity on the real 89 unknown-signal companies (re-aggregated from
their **stored** dimension scores; no re-research):

| `MAX_RESCALE` | median | max | unknown-signal reaching ≥ Tier C |
|---|---|---|---|
| **1.35 (current)** | 25.5 | 31.7 | **0** |
| 1.5 | 28.3 | 35.2 | 4 |
| 1.82 | 34.4 | 42.7 | 11 |
| uncapped | 34.4 | 42.7 | 11 |

Safety check — does raising the cap disturb companies we *do* understand?

| `MAX_RESCALE` | confirmed-signal companies whose score changes |
|---|---|
| 1.35 → 1.82 | **0 of 86** |

The cap only binds when ≥45 points go blind, which is essentially the
unknown-hiring case. So raising it is more targeted than it first appears: it
moves ~11 unknown-signal companies and touches no confirmed-signal company.

### Proposal P1 (for the owner's decision — NOT applied)

Raise `MAX_RESCALE` from 1.35 to ~1.8.

- **For:** lifts the 11 strongest-firmographic unknown-signal companies out of a
  structural Tier D; does not change any company whose hiring we verified.
- **Against (why I recommend NOT doing this):** it promotes companies to Tier C
  **purely on firmographics + financials, with hiring genuinely unknown** — the
  exact thing the module's own docstring forbids ("never rank a company we never
  got a look at above one we genuinely know"). It raises scores without raising
  evidence. The cleaner path to the same 11 companies is to *get a confirmed
  signal* via the grounded-search fallback (Phase A built it; Phase F validates
  it), which lifts them on real data rather than on a looser cap.

**Recommendation: do not raise the cap. Fix the input (confirmed signal), not
the rescale.** P1 is documented only so the trade-off is explicit and the
owner can overrule.

---

## 4. Why real unknown-signal companies sit below even the capped ceiling

Median unknown-signal score is 25.5, not 31.7 — most do not even reach the
capped ceiling. The gap is **research depth, not scoring**:

- **Buying Signals = 0** on the top scorers despite the dimension being
  available: no growth language or multi-location signal was in the stored
  research text. That is a Phase E extraction gap.
- **Geo is posting-derived**: `firmographic_fit`'s geo component reads
  `metrics["states"]`, computed from posting locations. With zero postings it is
  blind even when `company.hq_state` is known. (Candidate Phase E/para-scoring
  note: geo could also read `hq_state` — but that touches the firmographic
  formula, so it is deferred to an explicit decision, not changed here.)

These are addressed in Phase E (research depth), which raises the *inputs* the
existing formula rewards — the sanctioned way to raise scores.

---

## 5. §5.2 — trustworthy "confirmed none" for empty boards

Only **2** companies carry `hiring_signal = none` today, both scoring low on
genuine weak fit. The population that would be reclassified from unknown→none
(the ~29 "empty but ownership-unproven board" cases from the audit) is small and
would score *lower*, not higher (a confirmed zero earns the low end of the
hiring bands, not a skip-and-rescale). So §5.2 is a **correctness** item, not a
tier-yield item, and its tier impact is ≈0. The Phase B work already tightened
the none/unknown boundary (ownership-proven empty boards only). No formula
change needed.

---

## 5a. Proposal P2 — read growth language from already-collected fields (REJECTED on evidence)

Phase E's completeness audit found research depth is **not** the gap: on the 89
unknown-signal companies, accepted coverage is 80–100% for every intelligence
field (initiatives 87%, recent_news 85%, hiring_trends 97%, stated_challenges
80%, products/leadership/locations 100%). The data is there.

But `_buying_signals`' growth-language component reads only
`company.description` (9/89 contain growth language), while the same signal sits
in the accepted `initiatives` / `recent_news` / `hiring_trends` /
`stated_challenges` fields (55/89 contain it). So the obvious proposal: let
growth-language scan those fields too — raising a *real, already-grounded input*,
not the scale.

Modeled offline on the real population:

| | median | max | unknown-signal ≥ Tier C | confirmed-signal scores changed |
|---|---|---|---|---|
| before | 25.5 | 31.7 | 0 | — |
| after P2 | 25.5 | 31.7 | **0** | **8 of 86** |

**Rejected.** `growth_signal_points` is only 3; after the `MAX_RESCALE` cap it
moves **zero** unknown-signal companies across Tier C, yet it *does* perturb 8
confirmed-signal companies we already rank. No Tier-D upside, real churn on
companies we understand. Not worth applying. (Documented so the dead end is on
record and not re-attempted.)

**Combined P1+P2 note:** only by *both* raising the cap *and* widening the
growth input do a handful more move — and that still rests on unverified hiring.
The evidence converges on one answer: raising Tier-D yield honestly requires a
confirmed hiring signal, not any re-reading or re-scaling of what we already
have.

## 6. Qualification review

Qualification (`qualify.py`) gates on evidence adequacy and a recorded score +
qualification in the run; it never depends on Hunter or contacts. The audit
found `qualified_without_verified_assessment` on 5 companies — a sequencing/
assessment-state issue, not a scoring one. It does not inflate or deflate
scores and is tracked as a quality-report diagnostic. No qualification-threshold
change is proposed.

---

## 7. Phase D bottom line

- The scoring already applies the fair missing-data policy the audit asked for.
- The 31.7 ceiling is the `MAX_RESCALE` cap doing its intended job.
- The only formula change that would raise Tier-D yield (raising the cap)
  promotes unverified companies and is **not recommended**.
- The genuine, principled path to lifting these companies is a **confirmed
  hiring signal** (Phase A's grounded-search fallback, validated in Phase F) and
  **deeper research** (Phase E) — both raise real inputs, not the scale.

**No scoring formula or tier threshold was changed in this phase.**
