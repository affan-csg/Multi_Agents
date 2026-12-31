# Jobs-first monitoring (2026-12-31)

Status: **built, off by default (`RESEARCH_JOBS_FIRST_MONITOR`), not deployed, no paid run made with it.**

It answers one question before anyone changes the order of research: *if we checked for openings
first and paid for searches only where we find some, what would we save and which prospects would we
lose?* Every company is still researched in full.

## What happens when it is on

1. The company's own pages are read, as today.
2. The ordinary job discovery runs on a copy of the company. No model call, nothing stored, and what
   it downloads goes to a temporary cache so the later, real job discovery is not influenced.
3. What it found is noted in `research_outcomes._jobs_first_monitor`.
4. The paid searches, page checks, scoring and everything after run as they do today.
5. When the run is scored, the notes are compared with the real tiers.

It works only with `RESEARCH_PIPELINE=v2`. If `RESEARCH_JOBS_FIRST` is also on, monitoring wins:
nothing is skipped.

## The two rules compared

| Rule | Would hold a company when |
|---|---|
| `readable_sites` | no opening was confirmed, its own site could be read, and even ideal search results could not bring it to Tier C |
| `all_unconfirmed` | no opening was confirmed, for any reason, unreadable sites included |

"Held" means openings not confirmed. It never means "no openings". A check that failed or hit a
technical error of ours holds nothing.

## Reading the result

`jobs_first_monitor` in the run's result, or for one or several runs together:

    csg jobs-first-report RUN_ID [RUN_ID ...] [--json]

| Field | Meaning |
|---|---|
| `rules.*.saving` | recorded cost of everything bought after the check for the held companies |
| `rules.*.missed_qualified` | held companies that ended in Tier A, B or C (not disqualified, not outside the run's states) |
| `rules.*.tier_changes` | real tier against the tier the company's own pages alone would have given |
| `rules.*.within_pass_mark` | no Tier A or B missed and at most one Tier C |
| `unreadable` | companies with a site or job source that could not be read, by reason |
| `openings_found_only_later` | openings the ordinary workflow confirmed and the early check did not |
| `check.model_requests` | model requests made by the check itself; must be 0 |

Costs are list-price estimates. The free monthly searches are not deducted, and a request that ended
without usage data is counted in `unpriced`, not priced.

## What it costs

No model, search or Hunter calls. It makes extra page requests to each company's public site and job
board, and takes extra time (`check.seconds_total`; one check stops after 300 seconds). Companies are
researched `RESEARCH_ENRICH_CONCURRENCY` (default 2) at a time, so divide by that for the added run time.

## Limits

- Companies whose stored research is reused, or whose searches began before monitoring was switched
  on, are listed under `not_checked`.
- The comparison covers companies the run scored.
- A held company's tier comes from its own pages and the openings found at that moment; a real held
  company would also get the free official-site pass, which this does not simulate.
- The pass mark needs enough prospects to mean something: judge it over about three runs, not one.
