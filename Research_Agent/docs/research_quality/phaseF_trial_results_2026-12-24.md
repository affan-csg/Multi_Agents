# Phase F — 20-company live trial results + extraction fixes

**2026-12-24. Live grounded-search trial on 20 representative unknown-signal
companies, hard $8 ceiling. Then the extraction/robustness gaps the trial
exposed were fixed offline (no further credits). No production data changed, no
commit/push/deploy.**

Artifacts (local, for review): `data/phaseF_trial/phaseF_20_results.json`,
`phaseF_run1_full.log`, `selected_20.json`.

---

## 1. Trial cost — far below the ceiling

| | value |
|---|---|
| Companies | 20 (stratified: 2 ATS-empty, 4 blocked-403, 7 careers-no-roles, 7 no-careers) |
| Grounded Gemini calls | 18 (2 companies confirmed via ATS before a search was needed) |
| **Total cost** | **$0.02** |
| Ceiling | $8.00 (≈ 400× headroom) |
| Hunter calls | 0 |

Why so cheap: **Gemini 3.8 Flash** intro pricing ($0.75/$3.75 per 1M in/out)
and **Grounding with Google Search gives 5,000 queries/month free** — 18
queries cost $0 in grounding and a fraction of a cent each in tokens. My earlier
$3–8 estimate was ~400× conservative; actual is ~$0.001/company.

## 2. Conversion result — and the real reason it is low

- **Unknown → confirmed: 3 of 20** — carnow.com (12 openings), dataseers.ai
  (14), aderant.com (1). **All three via ATS detection; grounded search
  verified nothing.**
- **Grounded search found leads for ~11 companies but confirmed 0.** Every lead
  was correctly set aside: the model wrote URLs the search's own grounding did
  not return (`not_among_the_search_sources`), or the employer page could not be
  read (403). **The strict evidence gate held — exactly as required.**
- **Tier movement: 0.** No company crossed into A/B/C.

The projected "30–50 of 89 convert" from the Phase A anatomy is **not supported
by this trial.** The reason is structural: the 46 blocked companies' own careers
pages are 403 to our fetcher, and that *same* blocking defeats the grounded
leads' verification — a grounded lead on the company's own (blocked) site cannot
be confirmed, so it is correctly not counted.

## 3. The decisive finding: verified openings → Tier D is (mostly) CORRECT

The trial asked "why do verified openings still produce Tier D?" The answer, from
the real data:

**carnow.com's 12 confirmed openings are all "Regional Sales Manager."** CSG is a
*technical* recruiter. A company hiring only sales staff has **no reqs in enabled
practice areas** and is correctly disqualified → Tier D. The scoring did its job;
carnow being Tier D is **accurate, not a bug.** Re-scored offline with its real
titles, it stays disqualified; re-scored with *fabricated technical* titles it
reaches Tier B — proving the mechanism works and the signal is the titles.

So the trial's "0 tier movements" is largely **correct behaviour**: the companies
that could be verified are genuinely hiring non-technical roles or are not
reachable, not strong CSG prospects right now.

## 4. Two real bugs the trial exposed — fixed offline

### 4a. Engineering-leadership titles were unclassified (universal fix)
`config.classify`'s fallback matched the whole word **"engineer"** but not
**"engineering"**, so **"Engineering Manager", "VP/Director/Head of
Engineering"** mapped to no practice area — a company hiring only engineering
*leaders* was read as hiring nothing technical and disqualified.

**Fix:** added `"engineering"` to the `software_dev` fallback keywords
(whole-word, so "reverse-engineering" prose cannot false-positive — there is no
such standalone word). Applies to **every** company and every supported ATS,
not just the three.

**Targeted, not a yield-inflator (verified):** carnow (12 sales roles) stays
disqualified → Tier D after the fix; a synthetic company hiring engineering
managers is no longer disqualified for "no technical reqs." Scoring weights,
bands and thresholds are unchanged — only the classifier's coverage improved.

### 4b. Naive/aware datetime mix crashed scoring (robustness fix)
`JobPosting.age_days` and `research_quality`'s age calc normalised only one side
of the subtraction. A live tz-aware ATS/JSON-LD posting date against a tz-aware
`now` raised `TypeError: can't subtract offset-naive and offset-aware` — which
crashed the whole company's score/report. (Production's `db.utcnow()` is naive
so it had not bitten in prod, but a rescore or future caller passing an aware
`now` would.) This is the same class as the Phase C IPv6 crash.

**Fix:** normalise both sides to naive UTC before subtracting. No age changes;
no formula change.

## 5. Grounded-search verification — reviewed, correctly left strict

The trial's set-aside leads were genuinely ungrounded model output or on
403-blocked employer pages. A lead on the company's own domain or a verified ATS
host is *already* accepted (the `owner.owns`/`_cited_board` paths). Accepting a
lead the grounding did **not** return would weaken the evidence standard the
engagement must preserve, so it was **deliberately not changed.**

## 6. Tests

- New: `tests/test_phase_f_extraction.py` — 21 tests (engineering-leadership
  classification, the sales-only-hirer stays D, the engineering-leadership hirer
  is not disqualified, mixed-tz never crashes).
- Relevant suites (scoring, delivery, quality, robustness): **234 passed.**
- Full Research suite: **4124 passed, 157 skipped, 0 failed** (the 157 skips
  need a real Postgres). Run after the classification + tz fixes.

## 7. Recommendation on expanding to the 89

**Hold.** This trial shows grounded search alone will not meaningfully raise
Tier-A/B/C yield, because (a) the blocked companies' pages defeat verification,
and (b) several "stuck" companies that *can* be verified are genuinely not
technical-hiring right now. Running the full 89 would cost only ≈ $0.10 and is
safe, but on this evidence it would convert few and move few tiers.

The higher-leverage next steps, on evidence:
1. **The engineering-leadership classification fix (shipped)** — rescues any
   genuinely-technical hirer the old classifier missed, across all 186 companies
   on their next rescore, at no API cost.
2. A **bot-blocking bypass** for the 46 blocked careers pages (a rendering/proxy
   change) — larger, separate work; this, not grounded search, is the real
   ceiling.

The full 89 run remains available on your word; the recommendation is to weigh it
against (2) first.
