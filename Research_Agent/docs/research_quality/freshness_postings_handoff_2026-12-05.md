# Evidence freshness, active postings, contact withholding and the live test

Date: 2026-12-05. Uncommitted and undeployed. No Gemini or Hunter call and no
production read or write: measurements use the local Phase 0 export and public
pages. This supersedes the grade counts, score table and 14-day section of
[page_confirmation_2026-12-05.md](page_confirmation_2026-12-05.md).

Scoring formulas, gate thresholds (coverage 0.75, supported share 0.40) and
qualification criteria are unchanged. Which evidence and postings qualify as
inputs is stricter.

## 1. Evidence freshness (`csg/freshness.py`)

Each checked value records `currency` (current, historical, date_unknown),
`claim_kind` (current_state, historical_fact), `date_basis`, `evidence_date`
and `valid_until`; the page check records the page's publication and update
dates.

Date used, in order: what the sentence says ("as of 2023", "170 (2023)"); for
an article, its publication date (a later edit does not refresh it); for other
third-party pages, the update date, else publication; the company's own undated
standing page, read now; the company's own current postings.

| Present-tense claim | Evidence may be this old |
|---|---|
| leadership, headcount, revenue, ARR, total funding | 365 days |
| headquarters, legal name, website, funding with no round named, technology | 730 days |
| hiring statements | 180 days |
| open roles | 45 days (14 when taken from current postings) |

Historical facts do not expire: founders, funding rounds, acquisitions, a
funding claim naming its round, any claim naming its own year, a former role.

New grades: `historical` and `date_unknown`; neither is page-confirmed. A field
whose evidence is all out of date is `historical_only`: kept, still counted as
a fact on record (coverage), not counted as supported, not cited to
qualification, and marked inferred in the assessment. An old page cannot
contradict a present claim; having left a role stays a contradiction. A dated
URL counts even when the page cannot be read. A confirmation lapses when its
window ends, without rereading. A date-unknown page neither confirms nor
removes the standing that grounding already gave.

## 2. Verified active postings (`csg/posting_validation.py`)

`activity()` returns verified_active, uncertain or closed, with the reason and
the evidence (source, listing URL, real fetch time, board identity, age). Only
verified_active postings are counted anywhere.

- Every posting needs a reading of its source within 14 days, whatever its age.
- The reading time is when the response came off the network. Job discovery
  refetches anything cached for more than 6 hours. Earlier records, which did
  not keep this, are assumed up to 7 days older than their stamp.
- Older than 45 days also needs: an applicant-tracking board linked from the
  company's own site, or naming the company; and a recorded direct reading.
- Older than 365 days: uncertain.
- General applications, talent pools and "future opportunities": uncertain.
- Closed status, passed deadline or removal from a full listing: closed.

A live listing shows the employer still advertises the role and has not closed
it. It cannot show that anyone is actively interviewing.

| Postings across the 10 companies (read today) | Count |
|---|---|
| listed | 403 |
| previous rule | 403 |
| new rule | 345 |
| 45-day limit alone | 148 |
| new rule, 15 days later without a rescan | 0 |

Excluded: 31 listed over a year (23 of them Scale's); 27 of Vanta's, older than
45 days on a board whose token was guessed.

| Company | Stored score today | Stored postings: previous / new rule | Fresh jobs: previous / new rule | Fresh, 45-day limit |
|---|---|---|---|---|
| abnormalsecurity.com | 0.0 D | 0.0 D / 0.0 D | 71.0 A / 71.0 A | 64.2 B |
| anyscale.com | 53.2 B | 73.5 A / 51.0 B | 73.5 A / 73.3 A | 51.0 B |
| axonius.com | 0.0 D | 0.0 D / 0.0 D | 65.8 B / 65.8 B | 49.7 C |
| dataiku.com | 47.8 C | 57.8 B / 44.6 C | 57.8 B / 56.0 B | 44.6 C |
| datarobot.com | 21.0 D | 21.0 D / 21.0 D | 25.5 D / 25.5 D | 25.5 D |
| huggingface.co | 43.1 C | 69.8 B / 49.4 C | 69.8 B / 60.0 B | 49.4 C |
| scale.com | 20.1 D | 20.1 D / 20.1 D | 78.8 A / 78.5 A | 58.6 B |
| starburst.io | 52.6 B | 60.6 B / 48.0 C | 61.2 B / 60.8 B | 48.9 C |
| vanta.com | 69.5 B | 75.3 A / 64.6 B | 75.3 A / 64.6 B | 64.6 B |
| wandb.ai | 18.2 D | 18.2 D / 18.2 D | 18.2 D / 18.2 D | 18.2 D |

Tiers A/B/C/D: stored scores 0/3/2/5; stored postings 2/3/0/5 before and 0/2/3/5
now; fresh 4/4/0/2 before and 3/5/0/2 now. Nothing was saved. Stored postings
lose old openings because their records show neither the board's identity nor
the fetch time; a rescan records both.

## Evidence and gate after freshness

94 pages. Claim values: 88 page-confirmed (114 before freshness), 14
historical, 1 date-unknown, 151 grounded-only, 12 unsupported, 1 contradicted.
Page results vary a little between runs (blocked and slow sites).

| Company | Supported share: no page reading -> now (page reading without freshness) | Gate now |
|---|---|---|
| abnormalsecurity.com | 7% -> 21% (36%) | evidence weak |
| anyscale.com | 39% -> 46% (46%) | menu text |
| axonius.com | 36% -> 36% (36%) | coverage, evidence |
| dataiku.com | 27% -> 32% (32%) | coverage, evidence |
| datarobot.com | 23% -> 23% (23%) | evidence, menu text |
| huggingface.co | 7% -> 11% (14%) | coverage, evidence |
| scale.com | 33% -> 27% (36%) | evidence, contradicted, menu text |
| starburst.io | 46% -> 46% (50%) | menu text |
| vanta.com | 44% -> 48% (48%) | passes |
| wandb.ai | 39% -> 39% (39%) | evidence |

Still 1 of 10 passes. Examples now labelled historical: Hugging Face headcount
170 (2023 article); Abnormal ARR and total funding (August 2024); Scale revenue
(2024); a Starburst hiring statement (2022).

## 3. Contact withholding (`handoff.release`)

- `GET /runs/{run}/companies/{domain}` carries contacts only for a ready
  company. Otherwise `contacts` is empty, `handoff_blocked` gives the reasons
  and count, and the addresses are removed from the rest of the response (the
  research assessment repeated looked-up addresses).
- `GET .../review-contacts` (new) returns them as `review_contacts` with
  `outreach_eligible`. The Dashboard shows them as review only.
- CSV and JSONL exports follow the same rule. Excel and PDF reports still list
  contacts for review, with readiness marked in Excel.
- Outreach is unchanged. Its own import and campaign code is tested against
  these answers with both settings (`Server/tests/test_handoff_selection.py`).

Limits: with `require_contact_email: false`, Outreach still imports a held
company, and re-importing one it cached earlier overwrites its cached address
with nothing (Outreach's own upsert; tested). With the default `true` the
cached record is untouched. Nothing retracts addresses already queued in a
campaign.

## 4. History

- A posting seen again keeps every earlier run in `run_history`; earlier runs
  still list it.
- A rescore takes postings from one research run (the newest, or
  `research_run_id`) and records that run, the posting ids and their hash in
  the score's metrics, beside the snapshot lineage.
- It refuses, writing nothing: a run id that is not a rescore id; an unknown
  research run; postings not read within 14 days (`postings_need_rescan`);
  postings tied to no run. Reusing a rescore id returns the stored score.
- Consequence: re-research does not refetch jobs, so `re-research --rescore`
  on a company not scanned within 14 days reports `postings_need_rescan`.

## Five-company live test (not run; needs approval)

| Company | Question |
|---|---|
| vanta.com | control: still passes? |
| anyscale.com | first-attempt research without menu text |
| starburst.io | same, and current evidence |
| wandb.ai | can fresh research reach 40%? |
| abnormalsecurity.com | rebrand; current-dated evidence |

    set CSG_TEST_PG_BIN, CSG_TEST_POSTGREST
    python scripts/live_gemini_test.py --live --approved
    python scripts/live_gemini_test.py --live --approved --resume   # only after an interruption

Real research, job discovery, page confirmation and scoring, from name and
domain, into a disposable local database. No qualification, contacts, Hunter or
hand-off. Each result file keeps the research, postings, score, page checks,
gate reasons, time and requests. Compared with the earlier research: accepted
core facts, supported share, claim grades and currency, leadership found, menu
text, postings by activity, gate result, requests.

Expected about 25 requests (earlier runs: 4 to 7 per company, median 5).

### How the 35-request ceiling is enforced (`scripts/call_budget.py`)

- Counted at the HTTP transport: every request to a `googleapis.com` host,
  including SDK retries, connection retries and queue retries.
- A slot is committed to an on-disk ledger (synchronous SQLite, one writer at a
  time) before the request is sent, and never returned. A failure, timeout or
  killed process has already paid.
- A resume reopens the same ledger. Without it the script refuses; a second
  fresh start is refused; the stored cap cannot be raised, and 35 is fixed in
  code. A live run cannot use another folder.
- 9 per company, so one company cannot take the whole budget. At the worst
  case the last companies are cut short; their results say so.
- Hunter, hosted Supabase and other providers are refused outright.
- Tested without real requests: the 36th request, failures and retries, the
  real Google SDK retrying, a process killed mid-request, resume, parallel
  callers (`tests/test_call_budget.py`). An offline dry run of the whole script
  through the real pipeline was interrupted and resumed: 22 of 35 used.

What it does not do: it caps requests, not cost (one grounded request can run
several searches, which may be billed separately); deleting the ledger and its
marker by hand resets it; these calls are not in production `api_usage`, and
the local rate limiter does not coordinate with the production worker, so run
it while that is idle.

## Other limits

- Date reading is rule-based English; pages that block reading stay grounded
  only, and their age is known only if the URL carries a date.
- A funding figure stored without its round or year is treated as a present
  claim.
- A company's undated standing page is taken as current even if neglected.
- Ashby, Lever and others publish no board name, so a guessed token there
  cannot vouch for postings older than 45 days (Vanta).
- Excel and PDF still contain held contacts.
