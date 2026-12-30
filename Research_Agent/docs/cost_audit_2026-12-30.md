# Independent cost audit of company research (2026-12-30)

**Outcome: the recommended design was tested live the same day and rejected; see "Paid test result" at the end.** What
follows up to that section is the analysis as written before the test, with no model calls. Costs use Flex token prices and $14 per 1,000 search
queries. Earlier reports: `cost_reduction_options_2026-12-29.md`, `cost_architecture_v2.md`.

## Result

- **Recommended:** replace the one broad search plus recovery with **two small searches**, each with its own query
  limit. Estimate **about $0.36 per company (range $0.33-0.43)**, from $0.428 measured today. The top of the range
  is no saving, so it needs a paid test.
- **$0.20-0.30 at list price is still not supported** without losing content. With Google's 5,000 free queries a
  month, the billed cost could reach about $0.22 at 500 companies a month and $0.29 at 1,000.

## Data

| Source | Use |
|---|---|
| Run of 2026-12-28, 40 companies (`disc-172d...`) | main analysis, offline replay |
| Run of 2026-12-30, 40 companies, Flex on (`disc-fc7f...`), not in earlier reports | independent check |
| 961 older saved replies that ran a search | sourcing pattern |

Cost per company, 2026-12-30 (measured): discovery $0.033, page extraction $0.016, main search $0.245, second
search $0.059, recovery $0.073, qualification $0.002. **Total $0.428**, 22.6 queries.

## Finding 1: small searches keep their limit and return sources more often

| | Main search (about 41 fields, limit 12) | Recovery (up to 8 fields, limit 6) |
|---|---|---|
| Within the limit, 28 Dec | 19 of 40 | 29 of 31 |
| Within the limit, 30 Dec | 15 of 37 | 18 of 22 (highest 8) |
| Returned sources, 28 Dec | 9 of 40 | 23 of 31 |
| Returned sources, 30 Dec | 14 of 37 | 14 of 22 |
| Cost per call | $0.265 | $0.133 |

- Older replies agree: 72-75% returned sources when 6 or fewer fields were answered, 32% at 12-16. Within one stage
  the gap is smaller (none to 22 points), so size is only part of the cause.
- This corrects the earlier conclusion that prompt instructions cannot control query counts. A numeric limit works
  on a narrow request. The three failed tests all kept one broad request.
- Recovery ran only where the main search had failed, so the comparison is not a controlled one.

## Finding 2: about a fifth of paid queries search the company's own site

22% of queries at companies whose site we had read do not name the company (`OR OR`, `"team" OR "leadership"`);
4% where we had not (30 Dec). On 28 Dec, 169 of 171 such queries were at readable sites. The likely reason is a
`site:` filter removed from Google's log; this is inferred, not confirmed.

## Offline replay

28 Dec run, saved replies, no network.

| 31 companies that had a recovery search | Today | Recovery-type search only | Main search only | No search |
|---|---|---|---|---|
| Scoring and hiring fields verified (10 fields) | 54 | 44 | 32 | 24 |
| All fields verified | 155 | 128 | 133 | 108 |
| All fields accepted | 756 | 382 | 729 | 273 |
| Leader names | 103 | 63 | 97 | 74 |

- **Tiers:** rescored with the stored job postings, all 8 Tier A/B/C companies that had a recovery search keep their
  tier with the small search alone. Without any search, 6 of the 11 Tier A/B/C companies drop a tier.
- **One small search is not enough:** 49 leader names and half the accepted fields come only from the main search.
  That is why a second small search is needed.
- Limits: pages not recorded count as unreadable, so verified totals are below production (155 against 287). The
  recovery requests were written after the main search had answered, so they are not fully independent of it.

## Strategies

| # | New strategy | Per company | Feasibility | Quality risk |
|---|---|---|---|---|
| 1 | **Two small searches.** A: 8 scoring and hiring fields, limit 6. B: leadership, market and the rest, limit 8. No repeat of A at first | about -$0.09 (0 to -$0.11) | Medium: request plan in `pipeline_v2.py`, behind a switch | Medium: B is still broad and may exceed its limit; leaders and market lists at risk |
| 2 | **Exclude the company's own domain from search** once its site was read (`exclude_domains`, a Google setting, not wording) | $0 counted; frees about a fifth of queries for outside sources | Low effort | Low to medium: own pages we did not read are hidden. Use only when enough pages were read |
| 3 | **Second no-search read of pages already held**, for scoring fields still open | +$0.015 | Low effort | None expected. 15 of 27 verified fields that recovery was asked for sit on pages already read, mostly headquarters |
| 4 | **Google page reader (`url_context`) for sites we cannot read** (9 of 40). No search fee documented; pages are billed as input tokens | Not counted | Needs a probe: support in our API mode is not documented | Policy decision: today a site's refusal is respected |

Strategies 1 to 3 belong together: 2 and 3 protect the depth that 1 puts at risk.

### How the estimate is built

| | Low | Expected | High |
|---|---|---|---|
| Discovery, extraction, qualification | $0.042 | $0.046 | $0.051 |
| Search A | $0.133 | $0.133 | $0.133 |
| Search B (6, 8 or 10 queries) | $0.139 | $0.163 | $0.190 |
| Second read of held pages (strategy 3) | $0.015 | $0.015 | $0.015 |
| Repeat of A when unsourced (about 30%) | - | - | $0.040 |
| **Total** | **$0.33** | **$0.36** | **$0.43** |

If the test shows that A has to be repeated to keep the verified fields, the expected cost is about $0.40.

### Billed cost after the free 5,000 queries a month

| Companies a month | Today | Two small searches (about 16 queries) |
|---|---|---|
| 300 | $0.20 | $0.14 |
| 500 | $0.29 | $0.22 |
| 1,000 | $0.36 | $0.29 |

Not an optimization by itself. The allowance is shared by every Gemini 3 use on the account. Google also says replies
can omit queries that are billed, so check our counts against the billing console.

## New ideas checked and rejected

| Idea | Why |
|---|---|
| Open the pages the main search cited instead of a recovery search | Most addresses the model writes are dead. Own site: 85 of 138 return 404. Third party: about 60-70% of those that gave a clear answer |
| Follow links from the company's own pages to outside articles | At most 59 of 495 cited outside pages are linked |
| Recovery-type search only, main search removed | Loses 49 leader names and half the accepted fields |
| Citation records Google returns outside grounding | Present in 6 of 28 unsourced companies: small quality gain, no saving |
| SEC Form D (funding) and Labor Department Form 5500 (staff numbers) | Both sites refused our anonymous client. SEC asks for a declared company contact. Not measured |

## Also found: lost searches under Flex

On 30 Dec, 5 of 104 research calls ended with a 504 after about 10 minutes, although our own limit is 15.
axle.insure, financial-cents.com and solopulse.com were left without a main search, and it was not repeated. This
lowers quality whatever is decided above. Whether Google billed those calls is unknown.

## Proposed paid test (needs approval)

- 10 companies from the 30 Dec run, including every Tier A/B/C company up to that number. Saved page extraction
  reused, database blanked. About $3.10, stop at $3.50.
- Strategies 1 to 3 on. Strategy 4 stays out.
- **Pass, all required:** average research cost at least 15% below the same companies' baseline; search A within 7
  queries and B within 9 on average; every tier unchanged; verified and hiring fields not below baseline; at least
  95% of baseline leader names.
- If it fails, keep V2 with Flex.

## Paid test result (30 December 2026): REJECTED

Strategies 1 to 3 were built behind `RESEARCH_V2_SPLIT_SEARCH` (off by default) and run live on ten companies from the
30 December run. Measured spend: $3.12, plus one call that timed out without usage data (billing unknown), under the
$3.50 cap. The code was removed; the patch, its tests, replies and comparison are in `data/ab/split10/` (git-ignored).

**Which companies count.** Six give a fair comparison (banyansoftware.com, zinnia.com, worthai.com, fetcherr.io,
solainsurance.com, cognira.com). Two (getrightdata.com, chroniccareiq.com) refused our reader during the test but not
in the baseline. Two did not finish: eriasventures.com needed recovery and safe-guardproducts.com timed out, and the
cap refused their next request.

| Six comparable companies | Today (stored) | Two small searches | Pass mark | Met |
|---|---|---|---|---|
| Research cost per company | $0.354 | $0.324 (-8%) | at least -15% | no |
| Tiers unchanged | 6 | 6 | all | yes |
| Verified fields | 66 | 62 | not below | no |
| Verified hiring fields | 3 | 3 | not below | yes |
| Leader names kept | 23 | 16 (70%) | 95% | no |
| Queries, small scoring search (10 calls) | - | 6.3 on average | 7 | yes |
| Queries, second search (6 calls) | - | 8.7 on average | 9 | yes |

Cost rose for two of the six: worthai.com $0.228 to $0.362, zinnia.com $0.258 to $0.357. All the net saving came from
companies that had needed recovery. Extraction, discovery and qualification are the same in both and are left out.

**Why it failed.** The query limits held, as predicted. The second search did not bring sources back: 3 of 9 answers had
source records, against 8 of 10 for the scoring search. Asking about many topics in one request loses the sources
even with a small limit. That is where the verified fields and leaders went (banyansoftware.com lost all five leaders).
Recovering that search too would cost more than today's design.

Tests do not separate the parts: leaving out the company's domain worked as documented (no own-site source came back
where it was applied), and the second page reading cost $0.007 to $0.031 a company and probably explains newly verified
descriptions. Neither has a measured saving on its own.

**Limits.** One run per company, so ordinary variation between two runs of the same design is not measured. Stored
records also had a few steps the test did not (which can favour them slightly); replaying both sides the same way gives
60 to 62 verified fields, but the cost and leader marks still fail.

## The five timed-out calls

axle.insure, financial-cents.com and solopulse.com (main search), m2sys.com (unreadable-site search) and
privacybee.com (recovery) ended with `504 DEADLINE_EXCEEDED` at 608 to 611 seconds. They started within six minutes of
each other (09:11 to 09:17 UTC). Our own limit is 945 seconds, and in this test one call did run the full 945 seconds
before we gave up, so the 10-minute cut-off most likely comes from Google. The deployed worker's timeout setting was
not checked.

Our code made it worse: `usage_tracker.classify_error` filed a 504 under "other", which is not in
`_RETRYABLE_STAGE_REASONS`, so the search was never asked again.

**Fixed afterwards** (`usage_tracker.is_deadline_exceeded`, `tests/test_deadline_retry.py`; tested offline only). A 504
DEADLINE_EXCEEDED is a timeout and is asked once more, never twice, whatever `RESEARCH_STAGE_RETRIES` says (0 switches
it off). It covers every V2 request, including extraction and recovery, which are still not repeated for other
failures, and qualification and discovery. The V2 limit of six requests a company still holds. Both attempts are
recorded under one request id: the ended one with status 504, no cost and `cost_unknown`, the repeat with its own
measured cost and `retry_reason: deadline_exceeded`. `_v2.unpriced_requests` counts requests that ended without usage
data. Whether Google bills an ended request is not documented, so a repeat may be paid for twice.
