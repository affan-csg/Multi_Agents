# Comprehensive Research Agent Audit — 2026-12-24

**Scope:** read-only audit of all production research runs, to find the root cause
of the low Tier A/B/C yield and propose an evidence-driven, system-wide improvement.

**Method:** zero credits spent, no production writes, no provider calls. Data pulled
GET-only from the Research Supabase project via `scripts/research_quality_report.py
--live` and direct PostgREST reads. Replay fixtures already on disk were used for the
quality grading.

---

## 1. The real numbers (your estimates, verified)

There are **6** production runs (you said ~5), **186** companies, **177** scores,
**62** qualifications.

| Run (date, seed) | n scored | A | B | C | D |
|---|---|---|---|---|---|
| disc-31dc… (17 Dec, 25) | 23 | 1 | 6 | 4 | 12 |
| disc-e0c8… (18 Dec, 35) | 33 | 0 | 8 | 5 | 20 |
| disc-f72e… (21 Dec, 15) | 11 | 2 | 4 | 0 | 5 |
| disc-258e… (22 Dec, 35) | 35 | 2 | 7 | 6 | 20 |
| disc-d1f5… (23 Dec, 35) | 35 | 1 | 6 | 5 | 23 |
| **disc-364c… (24 Dec, 40)** | **40** | **0** | **1** | **4** | **35** |
| **Total** | **177** | **6** | **32** | **24** | **115** |

- **62 companies reached A/B/C** — exactly your figure.
- **115 of 177 (65%) are Tier D.**
- The 24 Dec run (A=0, B=1, C=4, D=35, ~27 incomplete) matches your description of the
  "particularly poor" latest run almost exactly.

Your estimate of "~177 companies, 62 A/B/C" was accurate.

---

## 2. Root cause (proven, not inferred)

### 2a. 55% of the score is requisition-derived, and missing job data zeroes it

The ICP score (`config/icp.yaml`, `scoring.py`) weights:

| Dimension | Weight | Input |
|---|---|---|
| **Hiring Need** | **35** | open requisitions (count, practice-area relevance, reqs/100 emp) |
| **Fill Pain** | **20** | requisition age, stale share, urgency language |
| Firmographic Fit | 15 | size, industry, geo |
| Financial Strength | 10 | revenue, funding |
| Buying Signals | 10 | multi-location, contract language, growth language |
| CSG Delivery Fit | 10 | role classification of reqs |

When `hiring_signal == "unknown"` (every discovery method ran but read nothing),
`_hiring_need` **skips all three of its components**, so `available = 0` and the
dimension returns **0 of 35** (`scoring.py:81-82`). `_fill_pain` likewise collapses to
≈0 of 20. The rescale cap `MAX_RESCALE = 1.35` cannot rescue a dimension with zero
available points.

**Net effect: a company with no verified job data loses ~55 points off the top.** The
remaining 45 points (firmographic 15 + financial 10 + buying 10 + delivery 10) are the
entire achievable ceiling.

### 2b. The data confirms it exactly

| Metric | Confirmed signal | Unknown signal |
|---|---|---|
| Companies | 86 | 89 |
| **Median score** | **46.8** | **25.5** |
| **Max score** | **75.6** | **31.7** |

**No unknown-signal company has ever scored above 31.7** (Tier C starts at 35). The
cross-tab is a clean separation:

- Every Tier A, B and C company (6+32+24 = 62) has `hiring_signal == "confirmed"`.
- **All 89 unknown-signal companies are Tier D.**

**So the Tier-D flood is incomplete job discovery, not poor company fit.** This is the
`structurally_unreachable_readiness` issue the quality report already flags (40/40 on
the 24 Dec run).

*(Caveat: confirmed signal is necessary, not sufficient — 24 confirmed-signal companies
are still Tier D on genuine low fit. The scoring is doing real work; it is the
missing-data path that is the problem.)*

### 2c. Why job discovery returns "unknown" — the failure anatomy

Of the **89 `incomplete_sources_inaccessible`** outcomes (recorded causes, a company can
have several):

| Cause | Count | Meaning |
|---|---|---|
| **`web_search_not_run`** | **89 (100%)** | the grounded-search last resort is OFF in prod |
| `roles_unconfirmed` | 69 | roles seen but not verifiable on an employer page |
| `ats_not_detected` | 57 | no ATS board found |
| `careers_pages_unreachable` | 21 | careers page did not respond |
| `source_unreadable` | 19 | 403 / 429 / JS-only |
| `no_careers_page` | 18 | only the home page / 404s |

Supporting facts:
- **ATS detected on only 70/186 companies (62% have none).**
- JS rendering (Playwright) **already runs** on the 89 (13 js-shell pages) — JS is not
  the main gap.
- **42 of 89 unknown companies already have a `careers_url`** we found but could not
  extract verified roles from — an extraction gap, not a discovery gap.
- **29 of 89** had a board that "lists no open positions," but it was a *guessed* or
  *ownership-unproven* board, so it is correctly treated as unknown (not a trustworthy
  zero) — some of these may be genuine no-openings cases.

**The single biggest lever: `RESEARCH_JOB_SEARCH` is OFF** (`job_search.py:42`,
deliberately, so a deploy never auto-spends). When ATS and careers both fail, there is
**no fallback at all** — 100% of stuck companies never got a last-resort search.

---

## 3. Discovery relevance is OK (item #2 is not the problem)

- Company size: median **116 employees**; **148 of 178 (83%) in the 30–3000 sweet
  band**; only 27 below 30. Discovery is finding appropriately-sized companies.
- All runs are GA-scoped and the companies are GA tech/security/fintech startups —
  on-ICP.

So discovery is not filling the count with junk. Tightening discovery prompts would be a
minor gain; the leverage is downstream.

---

## 4. Secondary quality issues (from the quality report diagnostics)

On the 24 Dec run (40 companies), issue counts:

| Issue | Affected | Note |
|---|---|---|
| `structurally_unreachable_readiness` | 40 | = §2 above |
| `hiring_data_missing` | 18 | = §2c |
| `contradicted_field` | 13 | conflicting values stored |
| `parent_or_acquirer_present` | 11 | company conflated with its acquirer |
| `unconfirmed_postings_scored` | 6 | unverified postings reached scoring |
| `qualified_without_verified_assessment` | 5 | |
| `website_tags_as_tech_stack` | 5 | marketing tags read as the stack |
| `empty_ats_board_accepted` | 3 | |
| Evidence grounding ("Supported") | most 0.1–0.5 | research depth is thin on many |

**Pipeline bugs found in `dq_reason`** (companies erroring out, not truly disqualified):
- A Supabase **500 `ON CONFLICT DO UPDATE … affect row a second time`** on the
  `job_postings` upsert (`on_conflict=domain,ats_provider,external_id`) — duplicate
  rows in one batch.
- A **`ValueError: Invalid IPv6 URL`** crashing one company's research.
- **9 companies unscored** (7 stuck in `discovered`, 2 in `error`).

---

## 5. Scoring & qualification review (item #5)

The scoring design is *correct in intent* — it refuses to treat "we never got a look"
as "no hiring need," and it rescales missing firmographics sensibly. The problem is that
**job data is the one input with no graceful-degradation path**: when it is missing, 55%
of the score is simply gone, and a genuinely strong company is indistinguishable from a
dead one.

Two defensible, **proposal-only** scoring questions (no change applied without your
approval, per your standing rule):

1. **Should a confirmed strong firmographic/growth profile with *unknown* (not
   confirmed-zero) hiring be able to reach Tier C** on the strength of the other 45
   points — e.g. by not letting "unknown" hiring zero the dimension, but instead marking
   it unavailable and rescaling (capped), the same policy every other dimension already
   uses? This would stop punishing a company purely for a discovery miss while still
   ranking it below a company with confirmed hiring.
2. **Lower the bar for a trustworthy "confirmed none"** so the 29 empty-board cases that
   are genuinely not hiring are scored as a real (low) signal rather than unknown.

Neither inflates scores: #1 applies the *existing* missing-data policy to the one
dimension exempted from it; #2 is a correctness fix. Both are proposals for your review,
not decisions.

---

## 6. Proposed phased plan (offline first; each phase stops for your approval)

Ordered by impact-per-risk. **Nothing below is implemented yet.** Per your standing
rules I will do each phase offline against the saved fixtures, report, and wait.

**Phase A — Job-discovery reliability (biggest lever, lowest risk).**
- Strengthen careers-page extraction for the 42 companies that *have* a `careers_url`
  but yielded no verified roles.
- Improve ATS/embedded-board/redirect detection for the 57 `ats_not_detected`.
- Wire the grounded-search fallback so it is *ready* to run (still env-gated), and tune
  its ownership/grounding acceptance.
- Measure offline against `data/replay/production_2026-12/fixture.json` and the saved
  replies. No scoring change. No credits.

**Phase B — Correctness of "none" vs "unknown".**
- Classify ownership-proven empty boards as confirmed-none; keep guessed/unproven boards
  as unknown. Fix `parent_or_acquirer_present`, `unconfirmed_postings_scored`,
  `empty_ats_board_accepted`, `website_tags_as_tech_stack`, `contradicted_field`.

**Phase C — Pipeline robustness.**
- Fix the `job_postings` ON CONFLICT batch dedupe (dedupe within a batch before upsert).
- Fix the `Invalid IPv6 URL` crash. Recover the 9 unscored companies.

**Phase D — Scoring proposals (proposal-only; no change without approval).**
- Write up §5.1 and §5.2 with a before/after impact preview computed from the stored
  score rows, for your decision. Apply nothing until approved.

**Phase E — Research depth.**
- Improve grounding/"Supported" coverage, leadership/decision-maker extraction, and the
  thin-evidence companies, reusing the Phase-3 mechanisms already built.

**Phase F — Live validation (requires your approval + a budget).**
- A proposed live run: a fixed set of the stuck companies, a hard Gemini call cap, and
  an estimated cost (using the Enterprise Express pricing you specified), handed to you
  to approve. No live call before then.

### Measurement (item #7)
Every phase is measured offline with the existing harnesses (`replay_all.py`,
`replay_saved_replies.py`, the 12.9 MB production fixture) and the quality report, with
before/after tables on: ATS detection rate, verified-job rate, `unknown→confirmed` signal
conversion, field completeness, grades, and projected tier movement. No improvement
claimed without the numbers.

### Preserved throughout
Tier A/B/C advancement, Hunter discovery, auto prospect-finding & campaign hand-off,
Learning/Outreach, de-duplication, grounding/evidence safeguards, Verified/Not-Found
display, and all existing production data and campaign history. Single `GEMINI_API_KEY`.
No Outreach changes.

### Estimated API cost impact
- **This audit: $0** (read-only).
- **Phases A–E: $0** (offline replay only).
- **Phase F (live): proposed separately** with a hard cap before any run. Enabling
  `RESEARCH_JOB_SEARCH` in production later adds at most `RESEARCH_JOB_SEARCH_MAX_CALLS`
  (default 10) grounded searches per run — one extra paid call per stuck company, capped.
