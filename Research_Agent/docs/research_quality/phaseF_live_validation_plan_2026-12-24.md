# Phase F — Live-validation plan (for the owner's approval)

**Nothing in this plan has been run. No live Gemini or Hunter call has been made
in Phases A–E. This document proposes a single, hard-capped live run so the
owner can approve an exact scope and budget before any credit is spent.**

---

## 1. What Phase F validates

Phases A–E proved offline that the Tier-D flood is **incomplete job discovery**,
and that the one lever that converts `unknown → confirmed` at scale is the
**grounded-search fallback** (`RESEARCH_JOB_SEARCH`), which is built, tested and
currently gated OFF so a deploy never auto-spends. It is the last resort when
ATS + careers both fail: it fetches the board URL the search returns directly,
bypassing the 403 bot-blocking that defeats 46 of the 89 stuck companies.

Phase F measures, on live data, how many of the 89 stuck companies the fallback
actually converts, and at what real cost — the one thing offline replay cannot
tell us (there is no recorded grounded-search reply on disk).

## 2. Exact scope

| Parameter | Value |
|---|---|
| Company set | the **89 unknown-signal companies** (`data/replay/stuck_2026-12/fixture.json`), or a first tranche of **20** if the owner prefers a smaller trial |
| Stage run | **grounded job search only** — not a full re-research. ATS + careers are re-attempted from cache first; the grounded call fires only where they still fail |
| Calls per company | **1** (`job_search.MAX_CALLS_PER_COMPANY = 1`, hard-coded) |
| Run cap | `RESEARCH_JOB_SEARCH_MAX_CALLS` — set explicitly per run. For the full 89, set to **89**; for the 20-company trial, **20** |
| Model | `gemini-3.8-flash` with Google Search grounding, Enterprise Express Mode (`enterprise=True`) — the account's existing path |
| Hunter | **none** — Phase F touches job discovery only; no contact lookups, so zero Hunter credits |
| Writes | the owner decides: **dry-run to a results dir first** (no production write), then a reviewed apply. Default: dry-run. |

## 3. Cost estimate

Basis (from the 2026-12-10 cost review in memory): a **full** 6-stage research
pass on Enterprise Express Mode ran ≈ **$1.75–3.75 per company** (8 companies ≈
$14, worst ≈ $30). The grounded-search fallback is **one** grounded call, not a
full pass — materially cheaper per company than a full research pass, but a
grounded (Google Search) call is at the dearer end of a single call because of
the search tool surcharge.

Conservative single-grounded-call estimate: **$0.15–0.40 per company** (one
flash call + one grounding/search unit; uses the worst-case end of the Express
per-call basis, no free tier assumed).

| Scope | Calls (worst case) | Estimated cost |
|---|---|---|
| **20-company trial** | ≤ 20 | **$3 – $8** |
| **Full 89** | ≤ 89 | **$13 – $36** |

The cap makes this a **hard ceiling**: the run cannot exceed one call per
company, and the `RESEARCH_JOB_SEARCH_MAX_CALLS` value you set is the absolute
maximum number of grounded calls, enforced by a shared per-run counter.

Ongoing production impact if you later enable `RESEARCH_JOB_SEARCH=true`: at most
`RESEARCH_JOB_SEARCH_MAX_CALLS` (default 10) extra grounded calls per discovery
run — **≈ $1.50–4.00 added per run**, capped, only for companies ATS + careers
could not resolve.

## 4. Expected improvement (offline projection, to be confirmed live)

From the Phase A anatomy of the 89:

- **46** have a careers page that is reachable but 403/JS-blocked to our
  fetcher — the grounded call fetches the board URL directly and is expected to
  convert a large share of these.
- **18** have no careers page at all — grounded search is their only shot.
- The remaining ~25 split between genuinely-not-hiring (should resolve to a
  trustworthy `none`) and hard cases.

**Offline projection: 30–50 of 89 convert `unknown → confirmed` (or a trustworthy
`none`).** Each conversion lifts that company out of the structural Tier-D cap
(§Phase D) because it restores the 45 req-derived points. Phase A already
demonstrated the mechanism live on 3 companies (eptura 7 openings, carnow 13,
itential 8). Phase F measures the real conversion rate across the full set.

**This projection is explicitly unconfirmed** until the live run; it will be
reported as measured conversions, not claimed.

## 5. Safeguards (unchanged, preserved)

- One grounded call per company, shared per-run cap, usage tracked in
  `api_usage` — the same accounting every other call uses.
- A grounded lead counts only if the search's own grounding returned the job's
  address (`source=web_search`, never scored until an employer page confirms
  it) — the evidence standard is **not** weakened to raise yield.
- Single `GEMINI_API_KEY`; no key rotation introduced.
- Dry-run first; production write only on a second, reviewed pass.
- No Outreach change, no email, no commit/push/deploy as part of this.

## 6. What I need from you to proceed

1. **Scope:** 20-company trial first, or the full 89?
2. **Budget ceiling:** approve the estimate above (or set your own cap).
3. **Write mode:** dry-run to a results dir for review, then apply? (recommended)

On your approval I will set `RESEARCH_JOB_SEARCH=true` and
`RESEARCH_JOB_SEARCH_MAX_CALLS=<n>` for that one run only, run it against the
stuck set, and report measured `unknown→confirmed` conversion, actual call count
and cost, and projected tier movement — before any production write.
