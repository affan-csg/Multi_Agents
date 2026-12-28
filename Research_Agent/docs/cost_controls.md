# Gemini cost controls

Optional switches, all **off by default**. With every one unset, requests
and decisions are unchanged. The code is `src/csg/cost_controls.py`; tests are
`tests/test_cost_controls.py` and `tests/test_page_first.py`. None changes the model (`gemini-3.8-flash`),
scoring, qualification or the rules that accept evidence.

> **Do not enable these as a set.** The one live comparison (Aptos, 2026-12-27,
> all five on) cost $1.89 against $5.25, but fields backed by grounding fell from
> 11 to 1. See "First live result" below.

The "saving expected" column is the estimate made before that test.

| Variable (set to `true`) | What it does | Saving expected | Quality risk |
|---|---|---|---|
| `RESEARCH_OPT_SKIP_REASK` | Skips the repeat of an ungrounded reply when the company's own pages state everything it answered | Small; it rarely applies | Low |
| `RESEARCH_OPT_LOW_THINKING` | Research calls use the low thinking level (`RESEARCH_GEMINI_THINKING_LEVEL`, if set, wins) | Largest likely | Thinner answers |
| `RESEARCH_OPT_SEARCH_BUDGET` | Adds a per-stage search-query budget to the prompt | Uncertain: an instruction, not an API limit | Fewer sources |
| `RESEARCH_OPT_DISCOVERY_ON_DEMAND` | One discovery query asks for enough; the second runs only if it is short | None at 10 companies or fewer | Fewer hiring-focused candidates |
| `RESEARCH_OPT_OUTPUT_LIMIT` | Caps output tokens, thinking included | None normally; guards against runaways | A reply cut off is retried and billed again |

Two more, added after the offline analysis:

| Variable | What it does |
|---|---|
| `RESEARCH_OPT_PAGE_FIRST=true` | Reads the cited page and the company's own pages **before** a value is kept on the model's word. Only a full match is upgraded; a value a page contradicts stays a candidate. No model call; saves nothing |
| `RESEARCH_OPT_REASK_STAGES=profile,market` | Only the listed stages repeat an ungrounded request. Unset: all of them |

**Keep `LOW_THINKING` off.** Settings: `RESEARCH_SEARCH_BUDGETS="identity=10,profile=14"` (defaults:
identity 10, financials 8, profile 14, market 10, gap_people 8, gap_fill 8,
discovery 15) and `RESEARCH_MAX_OUTPUT_TOKENS` (default 40000; the largest reply
measured used about 28,400).

## Why skipping the repeat rarely applies

A value taken from an ungrounded reply is stored as `model_reported` and never
counts as supported evidence. The repeat is therefore skipped only when:

1. every core field of the stage is already verified or answered by the reply, and
2. every value the reply gave is stated, item for item, by the company's own pages.

Those values are then accepted as `page_verified`. Private-company revenue and
funding are seldom on a company's site, and the company classification cannot be
page-confirmed, so most stages are still repeated. Turning repeats off outright
(`RESEARCH_EMPTY_GROUNDING_RETRIES=0`) saves more and loses evidence.

## Discovery

Discovery already stops after the first query once it has enough companies, and a
run of 10 or fewer is satisfied by that first query. The switch matters only for
larger runs. The second query asks specifically for companies hiring engineers,
so check the candidate mix before keeping it on.

## A/B validation

`scripts/ab_cost_controls.py` researches one company with a chosen set of
switches. It is a dry run without `--apply`, saves no company, writes nothing to
Supabase, and stops before the request after its cap. It paces itself at one
request per 10 seconds and shares no quota state with production, so run it only
when no research job is active.

It covers company research only. Discovery, job search, tiering and
qualification are outside it.

Each plan changes one thing, needs its own approval, and is compared with the
saved Aptos control (`data/ab/aptos.com_control.json`), so only the new arm is
billed. A single saved control is a weak baseline: replies vary between runs. A
change that passes on Aptos still needs about ten companies before production.

**Plan A: search budget only.** About $3-5, hard stop $5.

```bash
python scripts/ab_cost_controls.py run --domain aptos.com --name Aptos --arm custom --flags search_budget --apply --cap 5
python scripts/ab_cost_controls.py compare data/ab/aptos.com_control.json data/ab/aptos.com_custom.json
```

**Plan B: medium thinking only.** About $4-5, hard stop $5. The saving is unknown;
thinking was about a quarter of the control's cost.

```bash
python scripts/ab_cost_controls.py run --domain aptos.com --name Aptos --arm medium_thinking --apply --cap 5
python scripts/ab_cost_controls.py compare data/ab/aptos.com_control.json data/ab/aptos.com_medium_thinking.json
```

**Pass, for either plan:** cheaper; no fewer replies that return sources (control
3 of 10); no fewer fields backed by grounding (control 11); no shared value that
is wrong in the new arm; no cut-off reply. **Stop** at the first failure.

`--arm optimized` turns on every switch except low thinking. Do not run it until
each one has passed alone.

## First live result (Aptos, one run per arm)

| | All off | All on |
|---|---|---|
| Estimated cost | $5.25 | $1.89 |
| Requests | 10 | 12 |
| Search queries | 257 | 119 |
| Thinking tokens reported | 166,348 | 0 |
| Replies that returned sources | 3 of 10 | 1 of 12 |
| Fields accepted | 32 | 36 |
| Fields backed by grounding | 11 | 1 |
| Leaders named | 10 | 5 |

The arm failed. The extra accepted fields rest on the model's word alone.
`SKIP_REASK` never applied and `OUTPUT_LIMIT` was never reached, so neither
explains the loss. With all switches on at once, the run cannot say whether low
thinking or the search budget caused it.

## Offline replay across companies (2026-12-27)

Saved replies for 62 companies (83 runs) replayed through the real pipeline, with
pages recorded once. No model call. Script:
`data/ab/analysis/multi_replay.py` (not in git).

**Page check first** (82 comparable runs; one timed out):

| Field instances | Off | On |
|---|---|---|
| Accepted | 2,766 | 2,760 |
| Backed by stored evidence (read as Verified) | 769 (28%) | 883 (32%) |
| Kept on the model's word | 1,213 | 1,064 |
| Page-verified | 10 | 151 |

45 runs gained supported fields and none lost any on balance. It saves no money.
Six headcounts change or disappear because a page read for them states a
different one (not checked by hand).

**Leaving one stage out of `REASK_STAGES`** (page check on; share of the
estimated cost of all 925 saved replies):

| Stage not repeated | Cost share of its repeats | Supported fields | Leaders | Runs worse / better |
|---|---|---|---|---|
| identity | 9.5% | -27 of 580 | +1 | 12 / 2 |
| financials | 8.8% | -6 of 563 | +1 | 5 / 4 |
| profile | 11.7% | -20 of 581 | -13 | 8 / 2 |
| market | 10.1% | -28 of 495 | 0 | 11 / 3 |
| gap_people | 6.8% | -1 of 434 | -27 | 3 / 2 |
| gap_fill | 5.2% | -1 of 529 | 0 | 3 / 3 |

Only the `gap_fill` repeat adds next to nothing. To drop it alone:

```
RESEARCH_OPT_REASK_STAGES=identity,financials,profile,market,gap_people
```

Replay limits: later stages get the replies saved for them, whatever an earlier
stage did, and pages are as they read today.

## Search budget alone (Aptos, 2026-12-27, one run)

| | All off | Search budget only |
|---|---|---|
| Estimated cost | $5.25 | $2.45 |
| Requests | 10 | 7 |
| Search queries | 257 | 109 |
| Thinking tokens | 166,348 | 94,106 |
| Replies that returned sources | 3 of 10 | 5 of 7 |
| Fields accepted | 32 | 31 |
| Fields backed by stored evidence | 11 | 21 |
| Leaders named | 9 | 8 |

Lost: revenue and stated challenges (not found), and one leader. The budget was
exceeded in 3 of 7 requests (identity 18 of 10, financials 33 of 8, profile 25 of
14). Whether replies return sources varies from run to run, so one run does not
show that the budget improves evidence. It meets Plan A's mechanical criteria;
values were not checked by hand. Compare about ten companies before production.

## Search budget, two more companies (2026-12-27, one run per arm)

| Three companies (Aptos, CallRail, OneTrust) | All off | Search budget only |
|---|---|---|
| Estimated cost | $12.01 | $7.19 (-40%) |
| Search queries | 549 | 288 |
| Replies that returned sources | 13 of 28 | 14 of 25 |
| Fields accepted | 103 | 102 |
| Fields backed by stored evidence | 62 | 61 |
| Leaders named | 33 | 35 |

Per company, backed fields went 11 to 21, 29 to 18 and 22 to 22: the total holds
but single companies swing widely. CallRail lost most of its profile stage (both
profile replies came back without sources). Hiring signal, discovery, tiering and
qualification were not tested.

## Turning one on in production

Set the variable on the Research worker service and redeploy. Unset it to revert.
