# Proposal: a bounded live test for revenue, funding, headcount and classification sources (2026-12-17)

**Status: a proposal. Nothing in it has been run. No Gemini call is made until it is approved.**

## The problem, in numbers

The weak core facts of the 47 real Tier A/B companies are mostly a matter of *which page Gemini cites*, not of how
the hand-off grades it (`core_evidence_replay_2026-12-17.md`). For the four families this test is about, across 47
companies:

| fact | weak | what keeps it weak (items cited) |
|---|---|---|
| employee count | 33 (10 more are *contradicted*) | 56 untrusted aggregator pages, 4 database pages, 2 low confidence |
| funding | 24 | 18 untrusted, 6 low confidence |
| revenue | 14 (31 more are "searched, not found") | 11 untrusted, 3 low confidence |
| industry | 26 | 15 untrusted, 5 database, 3 editorial |
| company type (classification) | 45 of 47 | 22 untrusted, 16 database, 9 low confidence |
| business category | 41 of 47 | 22 untrusted, 11 database, 8 low confidence, 2 editorial |

"Untrusted" is a cited page of a kind the system does not accept alone (aggregators such as Graphiq, Tracxn,
Multiples.vc, Dealroom); "database" is Crunchbase/PitchBook-style listings, which never settle a claim by themselves.
Two honest limits: most private companies publish **no revenue**, so revenue will stay "not found" for most of them
whatever the prompt says; and classification ("Startup", "SMB") is a judgement, so a better source can only be the
company's own description of itself.

## What the prompt does today (read from the code, not changed)

`discovery/research.py`: four staged grounded calls per company. The test needs two of them: **identity**
(company type, business category) and **financials** (employee count, revenue, funding, industry). The source
ranking is already in the prompt ("official site, then filings and press releases, then reputable business sources,
then others"); the field rules for revenue, employee count, industry and the two classification fields are one
sentence each and do not say *which kind of page* to cite for that fact or to avoid estimate aggregators.

## The change to test (candidate prompt, test harness only)

Only the field rules (`_FIELD_RULES`) of those fields, in an experiment-only override. Grounding, the JSON shape,
validation, evidence grading and every acceptance rule stay exactly as they are; a value is still accepted only
through the ordinary grounded rules.

* **employee_range**: take it from the company's own About, Careers or press pages, its LinkedIn company page or a
  filing; quote the source's wording ("201-500 employees"); do not use estimate aggregators (Tracxn, Growjo,
  ZoomInfo, CB Insights, Owler); if only an aggregator states it, return null.
* **funding**: prefer the company's own announcement, the lead investor's release, an SEC Form D, or major business
  press; a Crunchbase/PitchBook page only if nothing above states the round; quote round and amount as written.
* **revenue**: unchanged, plus "state the reporting period in the excerpt".
* **industry, company_type, business_category**: quote how the company describes itself (About page, the "About
  <Company>" boilerplate of its press releases, its LinkedIn tagline) and cite that page; a third-party description
  only when the company has none.

The risk is real and is what the test measures: a stricter instruction can make Gemini return **null** instead of an
aggregator's number, which lowers coverage (`research_coverage_low` fires under 75% core coverage). A better
evidence share bought with lost values would not be an improvement.

## Scope: at most 3 companies, 6 fields

Chosen from the 47 saved companies because every field is weak or missing today and they show the three different
blockers (offline baseline from the saved replies):

| company | revenue | funding | employees | industry | type | category | blocker |
|---|---|---|---|---|---|---|---|
| root.com | weak | weak | weak | weak | weak | weak | aggregators and a database |
| stockx.com | supported | supported | weak | weak | weak | weak | database pages only |
| maymobility.com | weak | weak | weak | missing | weak | weak | low-confidence answers from the company's own site, plus aggregators |

Baseline: **2 of 18 slots supported**, 15 weak, 1 missing.

## Calls, quota and cost

Two stage calls per company (identity, financials). Averages and maxima are measured on the 47 companies' saved
replies (`usage_metadata`), not assumed:

| stage | tokens per call, average (max) | of which model "thinking" | grounded search queries per call |
|---|---|---|---|
| identity | 24,100 (36,000) | 16,500 | 17 |
| financials | 28,500 (48,400) | 19,800 | 13 |

| option | planned calls | hard cap | tokens (planned) | search queries (planned) |
|---|---|---|---|---|
| **A. candidate prompt only** (compare with the saved replies, which cost nothing) | 6 | 10 | about 158,000 | about 90 |
| **B. candidate prompt + a live control with today's prompt** (recommended) | 12 | 18 | about 316,000 | about 180 |

The control in B matters: Gemini does not answer the same question the same way twice, so without it a difference
between the saved replies and the candidate could be noise. Retries (one per stage when a reply has no usable
answer) are inside the cap, never above it.

**Cost.** I do not state a dollar figure: I cannot verify the current rate card for the model in use
(`gemini-3.8-flash` in `research.py`) or the grounded-search charge, and a guessed price would look more certain
than it is. The charge is `input tokens x input rate + (output + thinking tokens) x output rate + grounded
queries x grounding rate`, with the volumes above (about 3,000 input tokens per call, the rest output and
thinking). Give me the three rates or your billing figure and the table is filled in before anything runs. It is a
single paid key (`GEMINI_API_KEY`), no other provider.

## How the requests are bounded

The existing request ledger (`scripts/call_budget.py`): every request to a Google host is written to disk and
committed **before** it leaves, a slot is never given back, and a retry by any layer draws from the same total. The
cap is fixed when the ledger is created (10 or 18) and cannot be raised by the run; the run stops if fewer than two
requests remain or the accounting looks wrong. The same ledger refuses Hunter, Tavily, Groq, Anthropic, OpenAI and
every Supabase host at the transport, so nothing else can be reached by accident.

## How existing saved research stays untouched

* The test builds each company in memory from its saved name and domain; **no production or local database is read
  or written**, and the production reply journals are not touched (reads were done once, with GET, to build the
  offline corpus).
* Replies, evidence and results are written only under a new folder
  (`data/live_test/evidence_2026-12-xx/`), which is git-ignored.
* Production's `ENRICH_REQUEST_VERSION` is not changed, so no stored company is re-opened for a paid call. The
  candidate rules are applied only through an experiment switch the harness sets; they are not the default.
* No contacts, qualification, scoring, Outreach hand-off or email: only the two research stages run.

## How the URLs and evidence are checked

1. **Offline grading, as already done for the 47 companies** (`scripts/replay_evidence.py`): each of the six facts is
   graded with the hand-off's own function (`evidence_strength.accepted_field_strength`) and the blocker is named
   (untrusted source, database, low confidence, ...). Same grader for the control and the candidate.
2. **Every cited URL is fetched once with an ordinary public GET** (`csg/source_links.py`: 404/410 marked), and the
   quoted excerpt is searched for in the page's text. A citation whose page does not say it is counted as unsupported
   whatever Gemini reported.
3. **Source kind per URL** (`source_authority.kind_of`): own site, filing, press release, business press, database,
   aggregator. The result is a table of how many citations moved from aggregator or database to a first-party or
   regulatory source.
4. **A hand check** of the 18 values against each company's own site by a person (it is three companies); each
   mismatch is listed with both values.

## What counts as a success (stated before running)

* Supported facts among the 18 slots rise from 2 to **at least 6**, with the control (B) not rising by more than 1.
* **No value that was accepted becomes rejected or contradicted**, and no value the hand check finds wrong.
* Accepted values do not fall by more than 1 of the 16 that exist today (a rise in "supported" bought with nulls is a
  failure, not a result).
* Every cited URL answers and its excerpt appears on the page; a candidate with more than one unreadable citation fails.

If it fails, nothing changes in production; if it succeeds, the next step is a separate proposal to change the prompt
and `ENRICH_REQUEST_VERSION`, with its own decision about re-opening stored research. The evidence-warning threshold
and the scoring formulas are not part of this and are not touched.

## What I need from you

A yes or no on option A or B, and the rate card (or a budget ceiling in dollars) so the cap can be fixed in money as
well as in requests. Until then the test is not built into a runnable script and nothing is sent to Gemini.
