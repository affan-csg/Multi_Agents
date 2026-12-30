# Cost per company: what can realistically be reduced (2026-12-29)

**Correction:** the Level 1 estimate in "Realistic targets" did not survive the replay; see the last
section. Analysis only. No model calls, no code changes to the pipeline. Data: the 40-company Georgia V2 run
`disc-172d589f6db9445983c2ec4b76789ef3` (usage records, saved replies, offline replays).

## Where $0.555 per company goes (list prices)

| Stage | Cost | Per company | Share | Of which search queries |
|---|---|---|---|---|
| Discovery | $0.82 | $0.021 | 4% | $0.71 |
| Extraction (own pages, no search) | $1.46 | $0.036 | 7% | - |
| Search | $12.38 | $0.310 | 56% | $8.48 |
| Second search | $1.89 | $0.047 | 9% | $1.13 |
| Recovery | $5.62 | $0.141 | 25% | $2.66 |
| **Total** | **$22.18** | **$0.555** | | **$12.99 (928 queries)** |

Tokens are $9.19: output $4.12, thinking $4.00, input $1.07.

The first 5,000 search queries a month are free and then cost $14 per 1,000. Under that volume
(about 330 companies at 23 queries each) the billed cost is close to tokens only, about $0.23 per
company. Do not report this as an optimization.

## Findings

1. **Searches return little usable evidence.** 31 of 40 search replies and 8 of 31 recovery replies
   had queries billed but no grounding support.
2. **Verified facts mostly come from the company's own site:** 287 of 379 (76%). 32 cite a third
   party; 60 keep no address.
3. **Without any search** (extraction and job discovery only) 2 of 40 companies drop a tier
   (ceretax.com C to D, versprite.com B to C) and 97 of 258 verified fields are lost. Both tier drops
   came from employee count and funding. Of the 97, 59 cite the company's own site, 18 only a third
   party, 20 no address.
4. **Without recovery only:** no tier changes, 22 of 258 verified fields lost (description 7,
   headquarters 5, revenue, hiring fit, funding, total funding 2 each, leadership and headcount 1),
   largest score change 12.8 points. 12 of 31 recovery runs added a verified field.
5. **Duplicate queries are not the problem:** 30 near-duplicates of 877 (3%). A search call runs
   about 15 queries.
6. **Correction:** the replies are not padded. 39% of a search reply is the prose findings section
   the prompt asks for on purpose (Google's grounding attaches to it); JSON whitespace is about 6%.
7. **7 of 40 companies were outside Georgia** and still cost $3.40 in search and recovery.
8. **Caching and deterministic extraction have little to give.** All input is $1.07; the extraction
   call is $0.036 per company.
9. **Thinking:** $4.00. Low thinking lost grounding in the only test (run with other switches on);
   medium is untested. No saving is counted.

## Options

| Change | Saving per company | Evidence | Quality risk |
|---|---|---|---|
| A. Skip recovery unless a score input is missing and could change the tier | up to $0.14 | Replayed, 40 companies | Up to 22 of 258 verified fields |
| B. Stop before search when the own site proves an out-of-state headquarters | $0.04-0.06 | Counted from the run | zerorisk.io: extraction said Dublin, search said Georgia. Require a quoted address and no conflicting one |
| C. Flex processing (half price tokens) | $0.07-0.11 | Documented price only | None to content; slower; may not work with our key |
| D. Compact answers | $0.01-0.02 | Character counts | Needs a live check |
| E. Read more own pages (about, news, customers, products) | offsets A | Source addresses | None expected; more input tokens |
| F. Replace grounded search with a search API, page fetch and a no-search Gemini read, with one grounded fallback for headcount and funding | about $0.25-0.35 instead of A | **Not tested** | Database sites (tracxn, pitchbook, leadiq) may refuse fetching |

Savings overlap and must not be added up.

## Realistic targets

| Level | What it takes | Per company | Confidence |
|---|---|---|---|
| 1 | A, B, D, E | about $0.35 | Fair: mostly replayed |
| 2 | Level 1 + C | about $0.28 | Needs one probe call |
| 3 | F (+ B) | $0.18-0.23 | Low until tested |
| 4 | F + B + C | $0.12-0.17 | Low until tested |

$0.10 is not a sound promise. $0.10-0.20 is possible only through F. With Tavily (key already
configured, $8 per 1,000 list, 1,000 free a month) the result sits at the top of each range; with
Serper ($0.30-1 per 1,000, new vendor, snippets only) at the bottom. Gemini stays the only model in
both.

## Plan

1. **Free:** build B, D and E behind switches (off), replay the 40 and the 61 older companies.
2. **Paid probe, under $1:** one Flex request.
3. **Paid test of F, about $3, stop at $5:** 10 companies that already have baselines, including
   ceretax.com and versprite.com.
4. **Pass mark for F:** no lost Tier A/B/C company, verified fields not below baseline, headcount and
   funding found wherever the baseline had a source. Otherwise drop F and stay at level 1 or 2.
5. **Then A:** enable, keeping recovery for companies whose tier a missing value could change.

## Separate billing question

Google's pricing page lists $0.75 input and $3.75 output per million until 31 December 2026. The
November-December bill charged $1.50 and $7.50 on about $757 of tokens. Worth asking Google billing.
From 1 January 2027 the listed price is $1.50 and $7.50, so the estimates above do not change.

## Limits

One run, one state. Replays read today's web from a laptop some sites refuse. Search prices are list
prices checked 2026-12-29.

## Level 1 replay (correction)

Replayed on the 40 companies (31 had a recovery search). No pipeline code was changed: no Level 1
item paid off enough to build. "Lost" is verified fields, of 258. No option changed a tier.

| Option | Per company | With Flex | Lost |
|---|---|---|---|
| Today | $0.555 | $0.440 | 0 |
| Skip recovery when Tier C is out of reach, job sources read completely | $0.542 | $0.430 | 4 |
| Skip recovery when no score input is missing | $0.459 | $0.369 | 10 (1 on a Tier B company) |
| Never run recovery | $0.414 | $0.336 | 22 |

- The tier-based rule saves $0.089 only if unreadable or unfound job sources are treated as no
  openings, which the standing rule forbids. With the rule respected, 3 companies are skipped.
- Out-of-state skip: the own site showed an out-of-state headquarters for 1 of 7 (weakly) and a
  non-US one for 1. No saving to build on.
- Reading more own pages and compact answers change what the model receives or returns, so saved
  replies cannot measure them.

**Level 1 does not reach $0.28-0.35.** Flex is the only item that cuts cost without removing content.

### Flex

Google documents 50% off for `gemini-3.8-flash`, global endpoint only, requests up to 30 minutes
(Flex PayGo page, read 2026-12-29). Search queries are not discounted. Before enabling:

1. One probe call: confirm our express-mode key returns `trafficType: ON_DEMAND_FLEX`.
2. A longer research timeout for Flex calls (now 300 s), or a slow call is abandoned, retried and
   possibly billed twice.
3. Cost tracking must halve token prices when the reply says Flex (`cost.py`, same file in both
   agents); today it would overstate.

`RESEARCH_GEMINI_FLEX` already adds the header to research calls. Item 2 and 3 are not built.

## Flex, built and probed (2026-12-29)

- `RESEARCH_GEMINI_FLEX` (off by default) now waits up to 900 s for a Flex reply
  (`RESEARCH_GEMINI_FLEX_TIMEOUT_SECONDS`) and the usage row is priced at half token rates only when
  the reply itself says `ON_DEMAND_FLEX` (`pricing_version` ends `+flex`).
- One live request with Google Search returned `ON_DEMAND_FLEX` in 17 s (`scripts/probe_flex.py`).
  This shows the key and the request shape work; it says nothing about waiting time or throttling
  across a real run.
- Projected on the 40-company run: $0.555 to **$0.441** per company.

## Further token and search checks (offline)

| Change | Result | Decision |
|---|---|---|
| Compact answers (`RESEARCH_COMPACT_ANSWERS`: no excerpts, no evidence arrays) | 15 verified fields lost, polygon.io C to D | **Do not enable** |
| Drop excerpts only | 0 verified fields, 0 tiers lost; about $0.01 per company; excerpts are also shown to people | Not worth it |
| Second search only for scoring and hiring fields (`RESEARCH_OPT_RETRY_KEY_FIELDS`, off) | Needs new replies | Test live |

The prompt asks for an alternate query for every field not found and also for at most 12 queries.
Search replies report about 9 fields not found and average 15 queries; 21 of 40 went over. Queries
above budget cost about $0.05 per company across all stages, which is a guide to the possible saving,
not a measurement.

## Five-company live comparison (2026-12-29, $1.95 spent)

V2 with Flex and the narrower retry rule, against the same five companies in the 40-company run.
Both sets of replies were scored by the same offline replay.

| | Before | After |
|---|---|---|
| Cost, five companies | $2.53 | $1.95 (-23%); the same replies at standard price would be $2.52 |
| Search queries | 98 | 98 |
| Model time | 822 s | 996 s (+21%); 200-367 s wall time per company |
| Accepted fields | 160 | 158 |
| Verified fields | 74 | 68 |
| Tiers and scores | B, C, C, D, D | identical |

- **Narrower search: rejected.** No query or cost saving. Keep `RESEARCH_OPT_RETRY_KEY_FIELDS` unset.
- **Flex: all of the saving.** Every reply reported `ON_DEMAND_FLEX`; none was refused.
- The verified-field difference cannot be attributed: one run per arm, and both switches were on.
  aodocs.com's search returned 72 grounding segments before and none this time.
- Found and fixed: a `research_evidence` item whose `claim` was a bare number raised `TypeError` and
  discarded the paid reply (raxis.com recovery). It did not happen in the 40-company run.

## Further architecture check (offline, 2026-12-29)

Same 40-company run (saved copy: `Research_Agent/data/jobs_first/run40/`, git-ignored). No model calls.

- **31 of 40 main searches returned no source records** (`grounding_chunks` absent) although 465 queries
  were billed. Recovery searches: 8 of 31. This leaves values "model reported" and triggers recovery.
- Developers report the same when the answer holds JSON (Google AI forum, unconfirmed by Google). Every
  saved reply of ours holds a fenced JSON block, and 49% of 290 are still grounded, so it is a lead, not a
  proven cause.
- JSON is 63% of a search reply and largely repeats the prose: 93% of its source addresses and about 95% of
  its values (evidence and recent-change arrays excluded) are already in the prose.
- **Candidate design, not built:** search answers in prose only; a second request with no search tool
  turns the prose into JSON; acceptance rules unchanged, using the search's source records. Token cost is
  about the same. Any saving comes from fewer recovery runs: about $0.44 to $0.37 with Flex, $0.34 at best.
- **Leadership searches:** median about 4 of a search's queries name executive titles. `leadership` is
  displayed only; scoring, qualification, contacts and drafting do not read it. Asking less would save up to
  about $0.04 per company and lower displayed depth. Prompt query limits are not reliably obeyed.
- **$0.20-0.30 at list price is not reachable** with Gemini search grounding as it behaves today.
- **Billed cost differs from list price.** With Flex and about 23 queries per company, after 5,000 free
  queries a month: about $0.115 up to ~215 companies, $0.24 at 350, $0.27 at 400, $0.30 at 500.

**Proposed probe (needs approval, about $2.30, stop at $3):** prose-only search for 10 companies whose saved
search had no source records. Pass: at least 6 of 10 return them, with no fewer fields in the prose.

### Probe result (2026-12-29, live, $2.72): did not pass

Tested as a switch, `RESEARCH_V2_PROSE_SEARCH`; the code was removed afterwards and never committed. Flex, saved page
extraction reused, database blanked. The $2.70 stop fired in the eighth company: 7 of 10 completed.
Results: `Research_Agent/data/ab/prose10/` (git-ignored; its `run.py` needs the removed code). Baseline: the stored production
records and usage of the same companies; both arms scored with the same job postings.

| 7 companies | Stored baseline | Prose search |
|---|---|---|
| Main searches with source records (8 started) | 0 of 8 | 4 of 8 |
| Accepted fields | 217 | 218 |
| Verified fields | 59 | 55 |
| Tiers | - | 7 of 7 identical |
| Search queries | 128 | 131 |
| Cost per company (Flex) | $0.360 (converted) | $0.365 |

- Pass mark (6 of 10 with source records) not met. Plain-text answers still lost sources 4 times, so JSON
  is not the only cause.
- Verified fields: loyalhealth.com 16 to 5 (its site could not be read during the test, so it is not
  comparable). Without it, 43 to 50.
- Fewer recovery searches (3 runs, baseline 7) did not lower the total.
- Companies were chosen because their search had no sources, which favours the test. One run per arm.
- The $0.37 estimate above is **not supported**. The recommendation is V2 with Flex, about $0.44 (projected).

## Architecture review (offline, 2026-12-30; nothing built, no model calls)

Same 40-company run. Baseline: $0.555 list, $0.441 projected with Flex ($0.325 search queries, $0.115 tokens).

Measured:
- Main and second searches ran 687 queries; 205 name an executive role, 163 beyond one per call.
  `research.py` tells the search to look up each missing role by name.
- Leadership names: 181 from the company's own pages (no search), 116 from searches, 40 found only by
  searches (5 citing the company's own domain).
- The sources the main search cites for headcount, revenue and funding (companies that needed recovery) are
  largely aggregators (PitchBook, Tracxn, CB Insights, LeadIQ). Replacing recovery with our own page fetch
  is unlikely to work; their fetchability was not measured.
- Without any search, this count is 109 of 258 verified fields lost (97 earlier): 36 cite the company's own
  site, 19 a third party, 54 keep no address.

| Approach | Per company | Complexity | Quality risk | Decision |
|---|---|---|---|---|
| Flex on (built) | $0.555 to $0.441 | none | none to content; slower | do, if not already on |
| One leadership query, no per-role searching | -$0.03 to -$0.06 | low | fewer leader names (at most the 40); not scored | probe |
| Medium thinking, recovery only | up to -$0.01 | low | unknown | probe later |
| Read more own pages into extraction | about +$0.01 | medium | should add facts | quality only |
| Batch | $0 beyond Flex (same 50%, queries not discounted) | high | none | no |
| Explicit caching, reuse across runs | about $0 (companies are never researched twice) | medium | - | no |
| Merge extraction and search | under $0.02 | medium | grounding of page facts | no |
| Own pages + one narrow search for headcount, revenue, funding | $0.15-0.20 (estimate) | high | high: third-party and search-only facts lost | not recommended |
| No search | under $0.10 | low | tiers drop, about 100 verified fields lost | no |

First two together: about $0.38-0.41 (estimate). $0.20-0.30 at list price is not reachable without losing
content. Google's Developer API page says response metadata can omit queries that are still billed, so
reconcile our query counts with the Vertex SKU units.

## Second architecture pass (offline, 2026-12-30; leadership research unchanged; nothing built)

Target $0.20-0.30 per company needs about 6-13 search queries per company, against 23 today.

- **Asking for less does not reliably cut queries.** Over 34 readable companies, the number of fields the
  own-page extraction left open and the main search's query count do not correlate (r = -0.12; observational,
  open fields are a proxy for what was asked). The narrower-retry live test agreed (98 queries vs 98).
- **Own-page facts are already reused:** an accepted extraction value is not searched again. Extraction
  rarely gives the scoring inputs: headcount 3 of 40, funding 9, revenue 0.
- Of 109 verified fields lost without search, 59 had an extraction value; 44 of the 109 are page-confirmed
  after a search said what to look for and where.
- Vertex lists $14 per 1,000 queries for Gemini 3, for both Search grounding and Web Grounding for
  Enterprise: no cheaper Google variant.
- Recovery averages 6.1 queries with a budget line of 6; the main search averages 15 with a line of 12.

| Candidate | Per company, at most | Risk |
|---|---|---|
| Recovery query budget 6 to 4 (`RESEARCH_V2_RECOVERY_QUERIES`, no code) | $0.022 | verified fields recovery adds (22 of 258 in total) |
| Stop re-asking `hiring_trends` in recovery (verified 0 of 40; main search still asks) | $0.013 | low; saving may not appear |
| One search instead of two for unreadable sites (6 of 40) | $0.028 | medium: those companies depend on search |
| Medium thinking on recovery | $0.01 | unknown |

The first two overlap. Together at most about $0.06: $0.441 to about $0.38. $0.20-0.30 is not supported by
the data with per-query grounding. Billed cost differs from list price (see above).

## Main and recovery searches (offline, 2026-12-30; nothing built)

- **The main search prompt conflicts with itself.** `coverage.question_block` says "For each, run its own
  search" for every open point; the budget line says at most 12. Main searches average 15 queries: about 5
  name an executive role, 10 do not. This may explain why the budget and the narrower retry rule had no
  effect; not proven.
- **Page reading cannot replace search.** 442 cited claims (headcount, money, headquarters, investors,
  founders) from the 40 main searches: our fetcher could not read any cited page for 385, read it without
  finding the value for 30, found it for 27. One attempt from a laptop; some timeouts may be queueing.
- **Recovery replay** (243 verified fields with it, 206 without): 37 lost across 13 companies, 15 of them
  polygon.io (renamed; 9 cite massive.com). Elsewhere 22.
- All 31 recovery runs followed a main search with no source records. 13 added a verified field: 13 of 27
  where the company's site was readable, 0 of 4 where it was not.

| Change | Per company | Evidence | Risk |
|---|---|---|---|
| Grouped query plan in place of one search per point; leadership wording unchanged | up to -$0.07 | query counts only | unknown until tested |
| No recovery when the company's site is unreadable | about -$0.01 | 4 runs | small sample |
| Extraction reads the new domain of a renamed company | under -$0.01 | one company | low |

Best case about $0.36 from $0.441. $0.20-0.30 is not supported.

### Grouped-search test (2026-12-30, live, $3.54): rejected

Tested as a switch, `RESEARCH_V2_GROUPED_SEARCH`: five grouped searches in place of one search per point;
leadership rules, recovery and acceptance rules unchanged. Flex, saved page extraction reused, database blanked.
Removed afterwards, never committed. Patch and results: `Research_Agent/data/ab/grouped10/` (git-ignored).
The $3.45 stop fired in the tenth company: 9 attempted, 8 completed (getfocalpoint.com's main search returned
504; that request may have been billed and is not counted). Baseline: stored production records; both arms
scored with the same job postings.

| 8 companies | Baseline | Grouped |
|---|---|---|
| Search queries | 140 | 177 |
| Search and recovery cost (Flex) | $2.69 | $3.41 |
| Accepted fields | 258 | 255 |
| Verified fields | 84 | 63 |
| Verified hiring fields | 7 | 2 |
| Leader names (kept from baseline) | 44 | 40 (36) |
| Tiers and scores | - | 8 of 8 identical |

- In the 6 companies whose site was as readable as in the baseline: queries 106 to 123, verified 64 to 63,
  verified hiring fields 5 to 2, leader names 37 to 33. Most of the verified-field fall is loyalhealth.com and
  askaridefense.com, whose sites needed two searches in this test.
- The query target (at least 4 fewer per company) failed: queries rose. A grouped-search instruction does not
  control how many searches Gemini runs.
- Limits: one run per arm; the sent prompts were not logged, so the switch is confirmed by the startup check
  and the pipeline test.
- **Recommendation: keep V2 with Flex.** Prompt instructions have now failed three times to cut queries (search
  budget, narrower retry, grouped plan).
