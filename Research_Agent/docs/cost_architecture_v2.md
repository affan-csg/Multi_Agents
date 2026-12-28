# Research cost redesign (proposal, 2026-12-27)

**Status (2026-12-27): built behind `RESEARCH_PIPELINE=v2`, off by default,
not committed, never run against the real model.** No saving here is validated.
"Implementation" below says what was built, what differs from the proposal and
what the offline replay showed; where it disagrees with the proposal, it wins.

## Implementation

Code: `src/csg/discovery/pipeline_v2.py`; tests: `tests/test_pipeline_v2.py`.
Unset the variable to return to today's pipeline. No migration.

| Phase | Built |
|---|---|
| 0 Collect | The existing site reader (up to 24 pages); no new crawler. Cause of missing pages found, see below |
| 1 Extract and check | One no-search, low-thinking JSON request; quotes checked by the existing page-check rules |
| 2 Search and recovery | One search for up to 14 open fields; recovery only for scoring fields whose search failed |
| 3 Controls | Per-company cap (`RESEARCH_MAX_USD_PER_COMPANY` 1.00, 6 requests), field age limits, restart without paying twice, stages `enrich_extract`, `enrich_search`, `enrich_recover` in usage records |
| 4 Flex | `RESEARCH_GEMINI_FLEX` adds the header. Untested; cost estimates still use standard prices |
| 5 Discovery | Unchanged. The two existing discovery switches stay separate, since they change which companies are found |

Differences from the proposal:

- **Recovery is narrower.** "Searched and not found" is final, as in the staged
  pipeline, so a value a search failed to find is not searched for again.
- **ATS data is not fed to extraction.** Job discovery still runs afterwards,
  unchanged. Openings are searched for only when the site shows no careers page.
- Field age limits apply when a company is re-researched; they trigger nothing.
- The cap covers company research under v2 only, not discovery or qualification.
  A request in flight can exceed it, and a failed request with no usage data
  counts as $0.

### Offline replay, 62 saved companies, no model

The model was replaced by saved values, so this checks the plumbing and the
page rules, **not** how well Gemini extracts or searches.

- No errors. Final status: 59 complete with gaps, 2 complete, 1 needs review.
- **Readable sites: 39 of 62.** 18 were blocked by bot protection, 3 redirect to
  another organisation's domain, 2 returned too little text.
- Readable companies: median 23 pages, 103k characters (extraction prompt about
  30k tokens, $0.05).
- Page check confirmed **6.9 fields per readable company**. Today's pipeline backs
  about 10 to 21. The search must supply the difference, and whether one search
  can is the main open question.

### Revised estimate (list price)

| Company type | Share in replay | Estimated cost |
|---|---|---|
| Readable site: extract + 1 search | 63% | $0.32–0.56 |
| Unreadable site: 2 searches | 37% | $0.44–0.76 |
| Average, with qualification and discovery | | about $0.50 ($0.36–0.63) |

100 companies: $36–63. 500: $180–315. 1,000: $360–630.
The target is **not** met for companies whose site cannot be read.

### Live validation, each step approved separately

No step saves a company or writes to the database. Run while no research job is active.

```bash
python scripts/ab_cost_controls.py run --domain aptos.com --name Aptos --arm v2 --apply --cap 1
python scripts/ab_cost_controls.py compare data/ab/aptos.com_control.json data/ab/aptos.com_v2.json
```

| Step | Companies | Budget | Continue only if |
|---|---|---|---|
| 1 | Aptos (readable) | $1 cap | costs ≤ $0.60, quotes are confirmed on pages, no cut-off reply |
| 2 | OneTrust (readable), CallRail (unreadable) | $1 cap each | acceptance criteria below, values checked by hand |
| 3 | 10 companies including 3 unreadable | $10 | all criteria |

Saved results for these three exist, so no control run has to be bought again.
The Flex probe is separate: one request with `RESEARCH_GEMINI_FLEX=true`.

## Verdict

An average of **$0.50 per company looks reachable but not safely so**. The
estimate is **$0.40–0.65**. It cannot be guaranteed per company: Google offers no
setting that limits search queries (one saved request ran 40, which is $0.56 in
searches alone). Whether quality holds can only be shown by live tests.

## Where the money goes today

Measured on 925 saved replies (83 runs, 62 companies), estimated at $1.50/M
input, $7.50/M output and $14 per 1,000 search queries:

| Part of a reply ($0.39 average) | Share |
|---|---|
| Search queries (17 per reply) | 62% |
| Thinking tokens (14.7k) | 28% |
| Output tokens (4.8k) | 9% |
| Input tokens (2.8k) | 1% |

About 11 replies per company run, $4.39 on average. Half of replies returned no
sources. Repeats of an unsourced request are 52% of the total cost. The bill
agrees on the order: grounding $1,062 and output $734 of $1,820 (Nov–Dec).

What earlier experiments ruled out:

| Tried | Result |
|---|---|
| All five switches at once | $1.89, backed fields 11 → 1. Rejected |
| Low thinking on searching requests | 1 of 12 replies sourced. Rejected for searching |
| Search budget (3 companies) | -40%, backed fields 62 → 61, per company 29 → 18 at worst |
| Dropping one repeat stage | Only `gap_fill` is nearly free (5%) |
| Page check first (62 companies) | Backed fields 769 → 883 at no model cost |

## The change in approach

Today Gemini **searches** for each group of fields, then we try to check the
answer. Proposed: we **fetch** the pages ourselves for free, Gemini **reads**
them without searching, and search is used only for what pages do not say.
Reading is cheap: a company's pages are about 40–50k tokens, about $0.07.

### What the company's own site can give

Model values found word for word in the pages the current reader fetched, for
the 41 of 62 companies where it captured any page:

| Field | Found on own site |
|---|---|
| Headquarters | 86% |
| Products | 84% |
| Leaders | 76% |
| Legal name | 76% |
| Industry | 65% |
| Founding year | 57% |
| Customers | 52% |
| Revenue | 10% |
| Funding, total funding | 4–11% |
| Employee count and range | 2–10% |
| News, partnerships, challenges, initiatives | 1–4% (exact wording, so understated) |

Limits of this figure: it is word-for-word matching against earlier model
answers, not an extraction test. **No page was captured for 21 of 62 companies**;
the cause has not been checked. With no model at all, the current reader backs
4.0 fields per company (5.9 where it captured pages).

## Current and proposed workflow

```
NOW   site read -> identity* -> financials* -> profile* -> market* -> gap_people* -> gap_fill* -> page check
      (* searching request, repeated when it returns no sources)

NEW   1 collect   site pages, sitemap, news, team, careers, ATS, JSON-LD      free
      2 extract   one request over those pages, no search, quotes required    $0.10-0.14
      3 verify    code finds each quote in the fetched page                   free
      4 search    one request, only the fields still missing                  $0.19-0.34
      5 verify    fetch the cited pages, check quotes                         free
      6 recover   at most one more search, scoring fields only (~30%)         $0.05-0.10 average
      plus qualification and a share of discovery                             $0.05-0.08
```

| Stage | Requests | Thinking | Cap | Estimated cost |
|---|---|---|---|---|
| Extract | 1 | low (untested for this) | 40k input, 8k output | $0.10–0.14 |
| Targeted search | 1 | medium (today's default) | prompt budget about 12 queries | $0.19–0.34 |
| Recovery | 0–1 | medium | scoring fields only | $0.05–0.10 |
| Qualification | 1 | unchanged | 2,048 output (today) | $0.01–0.02 |
| Discovery share | about 1 per run | unchanged | unchanged | $0.04–0.06 |
| **Total** | **3–4** | | | **$0.39–0.66** |

Unchanged: ATS detection, job discovery, hiring signal, scoring formulas, tiers,
contacts, hand-off, Dashboard, evidence classes. Job search stays off.

## Cost at volume

List price, before the 5,000 free search queries a month:

| Companies per month | Today ($4) | Search budget ($2.40) | Proposed ($0.40–0.65) |
|---|---|---|---|
| 100 | $400 | $240 | $40–65 |
| 500 | $2,000 | $1,200 | $200–325 |
| 1,000 | $4,000 | $2,400 | $400–650 |

The free queries are worth up to $70 a month and are shared with anything else
in the project.

**Flex** (documented at half the token price for this model, searches unchanged)
could remove about $0.11 per company. It needs the global endpoint and can take
up to 30 minutes per request. Google's pages disagree about whether this model
works with our express-mode key, so it needs a one-call probe.

**Price check for the team lead:** Google's Vertex pricing page lists an
introductory $0.75 / $3.75 until 31 December 2026, but our bill charged
$1.50 / $7.50. Worth raising with Google billing. From 1 January 2027 the listed
price is $1.50 / $7.50, so the estimates above are unaffected.

## Quality risks and safeguards

| Risk | Safeguard | Fallback (same model) |
|---|---|---|
| Site blocked, script-drawn or thin | Count pages before extracting | Skip extraction; two targeted searches |
| Model quotes text that is not there | Code requires the quote in the fetched page | Value stays a candidate |
| Own site is out of date | Existing freshness rules | Search that field |
| Revenue, funding, headcount live on database sites that refuse fetching | Kept as Unverified, never promoted | None: accept the gap |
| One search request covers too much and returns no sources | Page check on cited URLs | One recovery request |
| News and challenges come out thinner | Read newsroom and blog pages | Add them to the targeted search |
| Scores move because a value changed | Compare tier on identical postings | Keep the old pipeline |

Acceptance rules are not loosened anywhere.

## Reuse and cost control

- Existing reuse stays (stored research, saved replies, de-duplication).
- Per-field age limits before re-researching: headquarters, legal name, founding
  year 12 months; headcount, revenue, funding, leaders 6 months; news 90 days.
- Unchanged pages (same content hash) are not extracted again.
- Reuse does little for 1,000 **new** companies a month; the saving must come
  from the first pass.
- `RESEARCH_MAX_USD_PER_COMPANY` (proposed, default $1.00): no further request
  once reached. A request in flight can exceed it. Fields not asked for are
  marked `not_searched`, never "searched but not found", so a later run can fill them.

## Phases

All behind `RESEARCH_PIPELINE=v2`, off by default. No database migration expected.

| Phase | Work | Files | Paid calls |
|---|---|---|---|
| 0 | Page collector; find why 21 sites gave no page | `discovery/site_profile.py`, `discovery/page_selection.py`, `js_render.py` | none |
| 1 | Extraction request and quote check | new `discovery/extraction.py`, `page_confirmation.py`, `research_fields.py` | probe |
| 2 | Targeted search and recovery | `discovery/research.py`, `coverage.py`, `recovery.py` | test A |
| 3 | Cost cap, field age, stage labels | `cost.py`, `usage_tracker.py`, `cost_controls.py`, `discover.py` | none |
| 4 | Flex, if the probe works | `gemini_queue.py`, `discovery/gemini_keys.py` | probe |
| 5 | Discovery query trimming, separately | `discovery/web_search.py` | own test |

## Validation

**Offline (free):** collect pages for the 62 companies and report coverage; feed
saved values through the new quote check; unit tests for the cap and freshness.
Offline work cannot show how well extraction performs.

**Live, each step approved separately:**

| Step | What | Cap | Stop if |
|---|---|---|---|
| Probe | Extraction on one company; one Flex call | $1 | quotes not found in pages |
| A | Aptos, CallRail, OneTrust, against saved results | $3 | any criterion below fails |
| B | 10 companies including 3 with unreadable sites, against saved research | $10 | any criterion below fails |

## Acceptance criteria

| Area | Requirement |
|---|---|
| Cost | mean ≤ $0.50, 9 in 10 companies ≤ $0.75, no new request after $1.00 |
| Evidence | backed fields ≥ 90% of baseline mean; no company below 75% |
| Completeness | accepted fields and named leaders ≥ 90% of baseline |
| Accuracy | every headquarters, headcount band, revenue, funding and industry checked by hand, none wrong; ≥ 95% of a sample of other values correct |
| Scoring | same tier on identical postings, or the difference explained by a checked value |
| Model | only `gemini-3.8-flash` |

The same company has given 11 and 21 backed fields on different runs, so a
three-company test can reject the design but cannot prove it.

## Live test 1: Aptos, 2026-12-27 (approved, $1 limit)

One run, `--arm v2`, request stop at $0.65. No database writes.

| | Control | Search budget | v2 |
|---|---|---|---|
| Estimated cost | $5.25 | $2.45 | $0.34 |
| Requests / search queries | 10 / 257 | 7 / 109 | 2 / 12 |
| Thinking / other output tokens | 166,348 / 48,431 | 94,106 / 24,956 | 6,504 / 12,701 |
| Accepted / evidence-backed fields | 32 / 11 | 31 / 21 | 22 / 8 |

Cost target met; **quality criterion failed**. Causes seen:

- The search request made 12 queries and returned no sources, so all it said is `model_reported`.
- `/leadership` and `/contact` return only the menu to a plain fetch, so extraction could not read
  them. The earlier "readable" count in the offline replay overstates what is readable.
- Fields beyond the 14-field search limit that the pages did not state were never searched
  (founded year, investors, business model, target customers and others).
- A menu slogan ("Almost 1,000 colleagues") was accepted as headcount over the search's 714. Both
  are inside the sweet size band.
- Lost against earlier runs: total funding ($25.3M), revenue (control only), hiring fit, open roles
  (this harness does not run job discovery), 3 of 9 leaders.

## Changes after live test 1 (built locally, not run live)

- **Script-drawn pages** (`discovery/rendered_pages.py`): a page whose own text (not the menu most
  pages share) is under 200 characters is drawn once in the existing guarded browser, up to 5 per
  company, legal and form pages excluded. Only pages already fetched with status 200; a site that
  refused us is never opened. Pages still empty are listed in `research_outcomes._site_render`.
- **Coverage:** the search asks for every open field (was 14), scoring then hiring fields first.
  `_v2.not_searched` lists anything no request asked about.
- **Recovery:** besides lost answers, when a search returns no source records, up to 8 scoring and
  hiring fields still resting on the model's word are searched once more (6 queries). Earlier values
  are not shown. "Searched and not found" stays final. Acceptance rules are unchanged.
- The test harness now runs the free site-profile step, as production does, and records
  Dashboard-Verified fields.

### Offline evidence (Aptos, saved replies replayed; nothing called)

Fields the Dashboard would show as Verified: control 8, search budget 17, live v2 8; replay with the
fixes and profile step 11 (adds headquarters, leadership, LinkedIn). The saved runs were scored
without a fresh profile step, so the comparison is indicative. Drawing alone added none: the page
check needs a name and title together, and the leadership page puts them on separate lines. Whether
the recovery search returns sources cannot be tested offline.

## True cost per company (estimate, unvalidated, list price)

| Part | Basis | Cost |
|---|---|---|
| Research, readable site | extraction $0.04 (measured once) + search $0.31-0.36 + recovery $0.14 about half the time | $0.35-0.55, average $0.44 |
| Research, unreadable site (37% in the replay) | two searches + recovery about half the time | $0.60-0.75 |
| **Research average** | | **about $0.53** |
| Discovery share | one request measured $0.63 (40 queries); 1-2 per run of 10 or more | $0.03-0.13 |
| Qualification | not measured | $0.01-0.02 |
| **Gemini total** | | **about $0.62 (0.50-0.80)** |

Infrastructure: the deployment guide keeps one worker (2 vCPU, 2 GiB, instance-based) always on,
about $100 a month at [Cloud Run list prices](https://cloud.google.com/run/pricing) after the free
tier. The live service settings were not checked. API service, egress, Supabase, Vercel and Hunter
are not included.

| Companies per month | Gemini + worker, per company | With the 5,000 free search queries |
|---|---|---|
| 100 | $1.62 | $1.30 |
| 500 | $0.82 | $0.68 |
| 1,000 | $0.72 | $0.65 |

**The $0.50 average is not met on these estimates.** These replace the earlier table above.

Plumbing replay after these changes (62 saved companies, stand-in model, drawing off): no errors;
recovery ran for all 62 because the stand-in returns no sources. If that happens live every time, the
research average rises from about $0.53 to about $0.60.

## Live test 2: Aptos, updated pipeline (2026-12-27)

One approved run, Gemini 3.8 Flash only, nothing written to the database.
Cost $0.544 (extract $0.055, search $0.338 with 16 queries, recovery $0.152 with 6), 354 s.

| Measure | Original baseline | Search budget | V2 first run | V2 updated |
|---|---|---|---|---|
| Estimated cost | $5.25 | $2.45 | $0.34 | $0.54 |
| Search queries | 257 | 109 | 12 | 22 |
| Accepted fields | 32 | 31 | 22 | 32 |
| Accepted, not on the model's word | 11 | 21 | 8 | 12 |
| Shows as Verified | 8 | 17 | 8 | 12 |

Saved runs' Verified counts were computed without a fresh site-profile step: indicative only.

- The first search again returned no sources; the targeted recovery search returned six.
- Against the original baseline, products, customers, partnerships, recent news, initiatives and
  stated challenges are found but show Unverified (they were Verified).
- Missing: chief product officer and a product VP, hiring fit, revenue (the baseline's figure was
  fiscal 2021-22). Open roles are left to job discovery, which this test does not run.
- Not accepted as matching the baseline; no further companies run without approval.

## Live test 3: OneTrust and CallRail (2026-12-28)

Two approved runs, Gemini 3.8 Flash only, nothing written to the database.

| | OneTrust: original / budget / V2 | CallRail: original / budget / V2 |
|---|---|---|
| Estimated cost | $2.97 / $2.14 / $0.60 | $3.79 / $2.60 / $0.47 |
| Accepted fields | 34 / 36 / 37 | 37 / 35 / 38 |
| Accepted, not on the model's word | 22 / 22 / 14 | 29 / 18 / 13 |
| Shows as Verified | 8 / 10 / 7 | 8 / 7 / 7 |

- In every V2 run so far (four: Aptos twice, OneTrust, CallRail) the first search returned
  no sources; the three runs with a recovery search got sources from it.
- Outreach's fact sheet (`outreach/context.py`) does not read `field_support`, so an Unverified description
  or industry can reach a draft. Open; needs approval to change.

## Production readiness (2026-12-28)

**Not ready to be the default.** `RESEARCH_PIPELINE` stays unset.

| Item | State |
|---|---|
| Cost | $0.47-0.60 research per company in three live runs |
| Evidence | Fewer values backed than the current pipeline; first search returned no sources in every run |
| Cost cap | Research only, checked before a request; discovery is not capped |
| End to end | Never run from discovery to campaign draft |
| Outreach | Now uses verified facts only (offline tests; not deployed) |

### End-to-end validation (needs approval: paid, and writes to the live databases)

Run locally with the uncommitted code: Server on :8000 with `OUTREACH_API_BASE` pointing at it and
`AUTO_SYNC_ENABLED=false`, then the Research command line (in process, so the deployed worker does not take it):

    RESEARCH_PIPELINE=v2 RESEARCH_MAX_USD_PER_COMPANY=0.70 csg discover <region> --limit 5 --auto-qualify-top 3 --label v2-e2e

- Writes: one run, up to 5 companies, qualifications, contacts (Hunter credits), one campaign with drafts.
  Every card stays in Manual Review; nothing is approved or sent.
- Estimated $2.50-4.00 of Gemini. The per-company cap does not cover discovery, so watch the Usage page.
- Selection takes Tier A/B only: with none, there are no drafts to check.
- Pass: each company at or under $0.80; no draft states a claim its company page shows as Unverified;
  every selected company has a card; scores and tiers explainable from the stored data.

## Live test 4: end to end, three Georgia companies (2026-12-28)

Run `disc-20261228-010213`, local uncommitted code, live databases, Gemini 3.8 Flash only. No email sent.

| Stage | Result |
|---|---|
| Gemini, estimated | $2.33: discovery $0.57, research $1.71, qualification $0.01, drafting $0.04 |
| Companies | ninety.io (D 31.7, Research records HQ in Utah), aptos.com (D 18, live-tested before), sundayapp.com (C 43.4) |
| Research per company | $0.62, $0.56, $0.52 |
| Jobs | ninety.io unreadable; aptos.com Workday board empty (confirmed); sundayapp.com 5 verified, 4 unverified |
| Hand-off | 1 qualified, 2 contacts (none confirmed), 1 campaign, 1 draft in Manual Review |

Open before V2 can be the default:
- All three ended `partial`: omitted response keys are recorded as blocking.
- sundayapp.com: 4 of 34 accepted fields show as Verified.
- Discovery returned a company outside Georgia.
- The draft pitches technology staffing against a sales role; its title, place and age are correct.
- Without the qualification notes, the drafter no longer sees which role fits CSG.

## Production blockers: fixes (2026-12-28, offline, not deployed)

No paid call was made. Effects below were measured by replaying the three companies of live test 4.

| Blocker | Change | Measured on the replay |
|---|---|---|
| All companies "partial" | V2 no longer counts a key Gemini omitted as a schema failure when that field has its own recorded answer (value, or "not found"). Failed or capped requests still block. | All three: `partial` -> `complete_with_gaps`, no blocking fields, not reopenable |
| Headquarters unverified | The company's own page, read by code, confirms a headquarters when city and state match, even if the one cited URL does not repeat it. A contradicting page still wins. | ninety.io gains headquarters. Sunday (site refuses requests) gains nothing |
| Out-of-state companies | Discovery drops a candidate it places in a state outside the run. After research, an accepted out-of-run headquarters is marked per run; marked companies are not selected, qualified, searched in Hunter or handed over. | ninety.io (Utah) is marked |
| Irrelevant roles in drafts | Only technology openings reach the fact sheet, the template and reply context. The opening qualification named leads (title only, none of its wording). | Sunday has no technology opening, so no role is offered |
| Weak draft accepted | New error `irrelevant_role`; hiring truisms count as `generic_language`. Checker version 4. | The live test 4 draft now fails with both |

Not addressed: evidence for a company whose website refuses requests (Sunday stays at 4 verified fields),
and low-authority sources for headcount and classification stay Unverified on purpose. No search was added.
Cost per company is therefore unchanged in code ($0.78 measured in live test 4, discovery included); a
discovery round that drops out-of-state candidates can trigger one more top-up search (about $0.5), which
has not been measured. None of these changes has had a live run.

## End-to-end run after the blocker fixes (2026-12-28, run `disc-20261228-142938`, GA, 3 companies)

Measured from the saved Gemini replies at list price (the free grounding allowance is not deducted).

| Stage | Gemini calls | Cost |
|---|---|---|
| Discovery (one call, 64 searches) | 1 | $1.01 |
| Research, 3 companies | 7 | $1.72 |
| Qualification | 1 | $0.01 |
| Drafting and one redraft | 3 | $0.06 |
| Total | 12 | $2.81 ($0.94 a company; $0.60 without discovery) |

Hunter: 1 search used. All three companies are in Georgia. itential.com: Tier B (64.8), 8 openings from Paylocity, valid HR
contact, handed off, draft held in Manual Review. profisee.com: Tier D, its site answered 403. polygon.io: Tier D, 1 verified
field; the domain now redirects to massive.com and research did not notice the rename. Qualification was first blocked by the
test harness's own research cap and was run separately, followed by a re-import and redraft.

Open: cost above the $0.80 target, discovery's search count is uncapped, blocked sites leave no hiring data, renamed
companies are not detected. V2 stays off by default.

## Production blockers, second round (2026-12-28; offline, not yet run live)

**Discovery searches.** The last live run's discovery made 64 searches to find 3 companies ($1.01): broad queries,
then one per company to confirm headquarters, headcount, revenue and funding, which research checks again anyway.
V2 now asks for at most `RESEARCH_V2_DISCOVERY_QUERIES` (12) broad searches and no company-by-company checks. The
API has no hard limit on searches, so this is an instruction. Eligible companies a search returns beyond the request
are kept with the job's discovery checkpoint and used first by the next run of the same region (45 days), judged by
the same exclusion rules.

**Moved, renamed and duplicate companies** (`site_screen.py`, V2, no model call). Before research, one home-page
request per candidate. A permanent redirect to another domain's front page is: a duplicate, when that domain is
already stored or in the batch; a rename, when the new site states it (research then records the new name); otherwise
the company is left out and listed in `moved_domains`. Rename detection now handles names containing dots and reads
announcement posts listed in the new site's sitemap. Checked live without Gemini: polygon.io is recognised as renamed
to Massive; itential.com and profisee.com are unchanged. Companies already stored are not re-screened.

**Blocked websites.** A refusal is not worked around. When a site cannot be read, V2's searches are now told to look
for what the company publishes elsewhere (newswire releases, its job board, filings, other official domains).

**Run spending limit** (`run_budget.py`; optional and off by default since 2026-12-28, as is the per-company limit). Discovery, research, job search and qualification all pass the request
queue, which now refuses a request that would pass the run's limit, counting requests still in flight. Outreach has
its own daily limit for drafting and replies. Both work from list-price estimates, and a reply larger than expected
can pass a limit by the difference. Re-research commands keep their own call budget and per-company limit.

**Outreach.** Hybrid roles are judged by responsibilities; drafts claiming hiring is hard or slow are rejected, and
the drafting prompt no longer asks for, or demonstrates, such a sentence.
