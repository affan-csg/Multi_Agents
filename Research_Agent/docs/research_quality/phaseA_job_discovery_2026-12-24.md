# Phase A — Job-discovery reliability (offline, no credits spent)

**Mandate:** improve job-discovery reliability, ATS detection and careers-page
extraction; add ApplicantPro and Paylocity adapters with reliable extraction,
employer verification, error handling and regression tests; prepare the
grounded-search fallback for Phase F; measure before/after on both the 89
unknown-signal and 47 known-good companies; preserve scoring formulas, evidence
standards and existing functionality; no Gemini/Hunter credits, no production
writes, no commit/push/deploy.

**Status:** complete, uncommitted, reported here. Stopping before Phase B.

---

## How this was measured (zero Gemini/Hunter credits)

- One **online recording pass** (public HTTP GETs only; the replay cassette
  hard-refuses `googleapis.com`, so **no Gemini and no Hunter** calls) captured
  each company's careers pages and ATS board endpoints into a frozen cassette.
- All before/after runs then ran **fully offline** against that frozen cassette:
  the real `ats.detect_for_company` + `discover_jobs` execute; only the pages are
  replayed, identically for both code versions. Playwright is installed, so the
  JS-render path ran where applicable.
- **Before** = pristine `src` at git HEAD (no Phase-A code). **After** = Phase-A
  code. Same cassette, same conditions → the delta is attributable to the code.
- Sets: **89 stuck** unknown-signal companies from the 6 production runs
  (`data/replay/stuck_2026-12/`, exported GET-only, gitignored) and **47
  known-good** companies (`data/replay/production_2026-12/`).
- Harness: `measure_jobs.py` (reuses `scripts/replay_all.py`'s cassette).

---

## What changed

### Three new ATS adapters (previously detection-only / unreadable)

| Provider | File | Public source | Token | Live check |
|---|---|---|---|---|
| **Pinpoint** | `csg/ats/pinpoint.py` | `{token}.pinpointhq.com/postings.json` (clean JSON API) | sub-domain | eptura → 7 postings |
| **ApplicantPro** | `csg/ats/applicantpro.py` | `{token}.applicantpro.com/sitemap.xml` → each `/jobs/<id>` page's JSON-LD `JobPosting` (the listing page is JS-rendered, so these two server-rendered sources are used) | sub-domain | carnow → 13 postings |
| **Paylocity** | `csg/ats/paylocity.py` | `recruiting.paylocity.com/recruiting/jobs/All/{guid}` — parses the `window.pageData.Jobs` blob the board server-renders (no public JSON API exists; the `/v2/api/...` paths return only the SPA shell) | company GUID | itential → 8 postings |

All three are **link-only** (token read off a board link on the company's own
page, never guessed — not in `PROBEABLE_PROVIDERS`, like SmartRecruiters).
`verify` confirms the board exists before acceptance; `fetch` returns a
`Listing` with the board's own count and marks a refusal/outage `unreachable`
(never "no openings") and a wrong-shape answer `malformed`. Registered in
`models.KnownAtsProvider`, `ats.ADAPTERS`, `ats.BOARD_LINK_PATTERNS`; removed
from `diagnostics.UNSUPPORTED_VENDORS` where present.

### Detection fix for opaque-token boards (`ats/_board_token_related`)

Paylocity keys a board by a company **GUID**, which can never resemble the
company's domain/name — so the existing "token must resemble the company" guard
dropped every Paylocity board as "unmatched". Added `OPAQUE_TOKEN_PROVIDERS`:
for these, a board link **on the company's own page** is the attribution (the
adapter still verifies the API), mirroring how `TENANT_ASSIGNED` (Workday/UKG)
boards are handled. Without this fix Paylocity never resolved end-to-end.

### Re-detection of existing records (`source_access._READABLE_HOSTS`)

Pinpoint, ApplicantPro and Paylocity were added to the "now-readable vendor"
list, so a company already stored with one of these as a *vendor hint* (from a
run before the adapter existed) is flagged for `csg redetect-ats` — the existing
production companies benefit without a re-research.

**Untouched:** scoring formulas, tiering, evidence/grounding standards,
Verified/Not-Found display, Hunter discovery, hand-off, Learning/Outreach,
de-duplication. All changes are additive.

---

## Measured before/after

### Stuck set (89 unknown-signal) — the improvement target

| metric | before | after |
|---|---|---|
| **signal_confirmed** | **2** | **4** |
| signal_unknown | 87 | 85 |
| ats_detected | 5 | 7 |
| **total_counted_openings** | **15** | **36** |
| outcome `verified_ats` | 2 | 4 |

Signal transitions (unknown → confirmed): **carnow.com (+13 openings, via
ApplicantPro)**, **itential.com (+8 openings, via Paylocity)**. No company
regressed.

### Known-good set (47) — regression guard

| metric | before | after |
|---|---|---|
| ats_detected | 40 | 40 |
| signal_confirmed | 40 | 40 |
| signal_unknown | 7 | 7 |
| total_counted_openings | 960 | 960 |

**No regression** — identical on every metric, zero signal transitions; the 40
working companies and 960 openings are unchanged.

### Honest read of the magnitude

The adapters convert **+2 of 89** stuck companies on this sample. That is the
real, measured lift — genuine (CarNow 13 real openings, Itential 8) and safe,
with prospective value on future runs. It is deliberately not larger, and the
report does not inflate it, because the binding constraints on the other 85 are
elsewhere (below). Pinpoint converted 0 **in this sample** only because the one
Pinpoint company (eptura.com) has a **403-blocked** careers page, so the pipeline
never reaches its board link; the adapter is correct and will convert readable
Pinpoint companies on other runs.

Two other stuck companies link a *supported* board on a readable page but stay
unknown — **todyl.com** (`jobs.ashbyhq.com/Todyl`) and **oxos.com**
(`greenhouse/oxosmedical`): both board slugs **404 live** (stale links; the
companies moved off those ATSs). Detection correctly declines a board it cannot
verify — that precision is a feature, not a miss.

---

## Why the other 85 stay unknown (measured, not assumed)

Failure causes across the 89 stuck companies:

| Cause | Count | Addressable by |
|---|---|---|
| `web_search_not_run` | 87 | **grounded search (Phase F)** |
| `ats_not_detected` | ~70 | adapters (done) / grounded search |
| bot-blocked / unreachable careers (403) | 46 | grounded search / stealth fetch |
| JS-only careers, no static board link | some of 36 | js_render (runs) / grounded search |
| stale/dead board links | ≥2 | nothing — correctly declined |

**The dominant lever remains the grounded-search fallback** (87/89), which a
403/JS-only careers page cannot block because the search returns the board URL
directly.

---

## Grounded-search fallback — prepared for Phase F

- The code path is **built and tested** (`csg/job_search.py`,
  `jobs_discovery.discover_jobs(searcher=...)`,
  `tests/test_job_sources_pipeline.py` exercises `verified_grounded_search`),
  wired through `discover.py → pipeline._process_one`, and gated by the
  `RESEARCH_JOB_SEARCH` env switch (OFF by default so a deploy never auto-spends).
- A per-run cap already exists (`RESEARCH_JOB_SEARCH_MAX_CALLS`, default 10).
- It is **ready to enable**; enabling spends live Gemini, so it is proposed as
  Phase F with a budget (below), not switched on here.

---

## Tests

- New adapter tests: `tests/test_ats_pinpoint.py` (7),
  `tests/test_ats_applicantpro.py` (6), `tests/test_ats_paylocity.py` (7) —
  verify, fetch, employer/shape verification, error handling (refusal →
  unreadable, wrong shape → malformed), location/remote parsing, stale-entry drop.
- Updated for the now-supported Paylocity:
  `tests/test_ats_discovery_and_verification.py`,
  `tests/test_ats_failure_classification.py`.
- **Full Research suite: `pytest tests/` → 4085 passed, 157 skipped, 0 failed**
  (the 157 skips are the DB-dependent tests that need a real Postgres).

---

## Remaining limitations

1. **Bot-blocked careers pages (46/89)** — plain HTTP (and even a browser UA)
   gets 403; only grounded search (Phase F) or a stealth-fetch/proxy (new infra)
   reaches these.
2. **Paylocity** depends on the `window.pageData` blob staying server-rendered;
   if Paylocity moves to a pure client API the adapter would need a JS render.
   (`verify`/`fetch` fail safe: a shape change → `malformed`/`unreadable`, never
   a false "no openings".)
3. **ApplicantPro** reads one page per job (bounded at `MAX_JOBS=60`); a board
   above that is marked incomplete rather than wrong.
4. The +2 sample lift is small; the Tier-D fix at scale needs Phase F.

## Estimated live-validation cost (Phase F, proposed — not run)

- Phase A itself: **$0** (public HTTP GETs only).
- Grounded search adds at most `RESEARCH_JOB_SEARCH_MAX_CALLS` (default 10)
  grounded Gemini calls per run — one paid call per otherwise-stuck company,
  capped. On Gemini Enterprise Express pricing (the model this app uses), prior
  measurements put a grounded call in the same band as an enrichment call
  (~$0.03–0.10 each), so a 40-company run with ~25 stuck companies hitting the
  fallback is on the order of **$1–3 extra per run** at the default cap of 10
  calls (the cap, not the company count, bounds it). A precise, capped live
  validation plan (fixed companies, hard call cap, measured cost) will be
  proposed for your approval before any live run.
