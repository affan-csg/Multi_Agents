# Research Agent improvement — consolidated report (Phases A–F)

**2026-12-24. Offline-only engagement: no live Gemini or Hunter credit spent, no
production data changed, no email sent, no commit/push/deploy. All Phase A
improvements and existing functionality (Tier A/B/C advancement, Hunter
discovery, Research→Outreach→Campaign hand-off, Learning/Outreach, de-dup,
grounding/evidence safeguards) are preserved.**

> Status note (2026-12-25): the statement above describes the engagement as it
> stood on 2026-12-24, before the later 20-company live trial
> (`phaseF_trial_results_2026-12-24.md`, $0.02) and
> `alt_sources_and_discovery_2026-12-24.md`. The work was released to `main`
> on 2026-12-25.

This report consolidates the audit and Phases A–E, and hands over the Phase F
live-validation plan. Per-phase detail is in the sibling docs:
`comprehensive_audit_2026-12-24.md`, `phaseA_job_discovery_2026-12-24.md`,
`phaseD_scoring_proposals_2026-12-24.md`, `phaseF_live_validation_plan_2026-12-24.md`.

---

## 1. Root cause (proven, read-only)

6 production runs, 186 companies, 177 scored, 62 reached Tier A/B/C, 115 Tier D.

**Every Tier A/B/C company has a confirmed hiring signal; all 89 unknown-signal
companies are Tier D.** 55% of the ICP score is requisition-derived (Hiring Need
35 + Fill Pain 20), plus CSG Delivery Fit (10) is posting-derived — so when job
discovery returns "unknown", 45–65 points go blind and the score is capped at
**31.7** (Tier C starts at 35). The Tier-D flood is **incomplete job discovery,
not poor company fit** — discovery itself is healthy (median 116 employees, 83%
in the sweet band, all on-ICP).

The single biggest cause: the grounded-search fallback (`RESEARCH_JOB_SEARCH`)
is OFF, so when ATS + careers both fail there is no last resort — 89/89 stuck
companies recorded `web_search_not_run`.

---

## 2. What changed (code), by phase — all offline, all tested

### Phase A — job-discovery reliability
- **3 ATS adapters** added and registered: **Pinpoint**, **ApplicantPro**,
  **Paylocity**, each with live-validated extraction, employer verification and
  error handling (20 unit tests).
- **Opaque-token detection fix**: `OPAQUE_TOKEN_PROVIDERS` lets a GUID-token
  board (Paylocity) linked from the company's own page be detected, which the
  token-resemblance guard previously rejected.
- **Re-detection flagging**: `source_access._READABLE_HOSTS` updated so stored
  records of these vendors are eligible for `csg redetect-ats`.

### Phase B — correctness (none vs unknown, field quality)
- **technology_stack website-tag filter** (`claim_quality.WEBSITE_TAGS`, now the
  single source of truth; `evidence_strength` re-exports it). Recovery drops
  marketing-site instrumentation (tag managers, CMS, analytics, CDN) from
  `technology_stack`; an all-tags list is recorded as not-found, never accepted
  as the engineering stack.
- **`empty_ats_board_accepted` detector** no longer over-fires when a company's
  confirmed signal came from a non-ATS source and a detected ATS board happened
  to list nothing.

### Phase C — pipeline robustness
- **`job_postings` ON CONFLICT 500 fixed**: `db._dedupe_posting_rows` collapses
  rows sharing the DB conflict key before upsert (the DB key is coarser than
  `identity_key`, so two leads can collide); keeps the richer row, carries
  description/posted_at forward. A write-guard only — does not change opening
  counts.
- **`Invalid IPv6 URL` crash fixed**: `http.safe_urlparse`/`safe_host` tolerate a
  malformed scraped href (the `ValueError` is not an `httpx.HTTPError`, so it had
  been crashing a whole company). Guarded at the origin (`job_links` anchor
  builder) and at every read-side callsite (job_links, posting_validation,
  ats/ownership, http host bucketing).

### Phase D — scoring review (PROPOSAL ONLY, nothing applied)
- See §4.

### Phase E — research depth
- The one measurable, formula-neutral depth win is the Phase B technology_stack
  filter. A completeness audit proved depth is otherwise **not** the gap (§3).

**Tests added:** `test_ats_pinpoint.py`, `test_ats_applicantpro.py`,
`test_ats_paylocity.py` (20), `test_pipeline_robustness.py` (9),
`test_phase_b_correctness.py` (9).

---

## 3. Measured before/after (offline, same fixtures, zero credits)

### Job discovery (Phase A adapters), 89 stuck + 47 known-good
| Set | metric | before | after |
|---|---|---|---|
| **Stuck 89** | confirmed signal | 2 | **4** |
| | openings found | 15 | **36** |
| | ats detected | 5 | **7** |
| **Known-good 47** | confirmed | 40 | 40 (no regression) |
| | openings | 960 | 960 (no regression) |

Conversions: carnow.com +13 openings (ApplicantPro), itential.com +8
(Paylocity). Honest magnitude: the offline adapters convert **+2 of 89** —
because 46 of the 89 are 403 bot-blocked (a browser UA does not bypass it) and
87/89 never reach the disabled grounded search. **The adapters are correct and
prospective; the binding constraint is the blocking layer + disabled grounded
search, which Phase F addresses.**

### Field quality (Phase B), whole population
- technology_stack: **8** stored companies have website-instrumentation tags
  (jQuery, Next.js, Cloudflare) that the filter now strips on future research;
  **0** all-tags cases (no company loses its whole stack).

### Research depth (Phase E completeness audit), 89 stuck
- Accepted coverage is **80–100%** for every intelligence field (initiatives
  87%, recent_news 85%, hiring_trends 97%, stated_challenges 80%,
  products/leadership/locations 100%). **Depth is not the binding constraint.**

---

## 4. Scoring — reviewed, no change made or recommended

Full analysis in `phaseD_scoring_proposals_2026-12-24.md`. Headlines:

- The audit's §5.1 proposal ("let unknown hiring rescale instead of zero") is
  **already implemented** — `evaluate()` redistributes blind-dimension weight,
  capped at `MAX_RESCALE = 1.35`. The 31.7 ceiling is the cap doing its job.
- Raising the cap (1.35→1.82) would move ~11 unknown-signal companies to Tier C
  and touch **0 of 86** confirmed-signal companies — but it promotes companies
  **whose hiring we never verified**, contradicting the module's core principle.
  **Not recommended.**
- A growth-language proposal (read accepted initiatives/news fields, not just
  description) was **rejected on evidence**: it moves **0** unknown-signal
  companies across Tier C (growth points are only 3, below the cap) yet perturbs
  8 confirmed-signal companies. No upside.

**Evidence converges: raising Tier-D yield honestly requires a confirmed hiring
signal (Phase A/F) or deeper inputs — not a looser scale. No formula or
threshold was changed.**

---

## 5. Tests

- New: 38 tests across the 5 new test files, all passing.
- Full Research suite: **4103 passed, 157 skipped, 0 failed** (the 157 skips need
  a real Postgres). Run after all Phase A–E changes.
- Two Phase-A test files were updated for the now-supported Paylocity vendor.

---

## 6. Remaining limitations (stated plainly)

- **Offline adapters alone convert only +2 of 89.** The real lever (grounded
  search) needs a live run — Phase F.
- **9 unscored companies** (7 `discovered`, 2 `error`) are recovered with
  `csg resume-run RUN_ID`, which writes production data — left as an operator
  action, not run here.
- **46 of 89 careers pages are 403 bot-blocked**; a browser UA does not bypass
  them. Grounded search (fetching the board URL directly) is the path, not more
  adapters.
- Prompt-level depth tweaks are unmeasurable offline and were **not** applied
  blind.

---

## 7. Estimated API cost impact

- **This engagement (audit + Phases A–E): $0** — read-only + public HTTP GETs;
  Gemini/Hunter never called.
- **Phase F (proposed, not run):** grounded search on the stuck set, 1 call/
  company, hard-capped. Enterprise Express pricing (no free-tier assumption):
  **$3–8** for a 20-company trial, **$13–36** for the full 89.
- **Ongoing, if `RESEARCH_JOB_SEARCH=true` later:** at most
  `RESEARCH_JOB_SEARCH_MAX_CALLS` (default 10) extra grounded calls per run,
  ≈ **$1.50–4.00/run**, capped.

---

## 8. What needs your decision

**Phase F live validation** (`phaseF_live_validation_plan_2026-12-24.md`):
1. Scope — 20-company trial first, or the full 89?
2. Budget ceiling — approve the estimate, or set your own cap.
3. Write mode — dry-run to a results dir for review first (recommended), then apply.

No live call, commit, push or deploy will happen without your approval.
