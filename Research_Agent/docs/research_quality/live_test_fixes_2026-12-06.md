# Five-company live run: findings, fixes and the Abnormal rerun

Date: 2026-12-06. Uncommitted and undeployed. The fixes were made with no Gemini
or Hunter call and no production access. Scoring formulas, gate thresholds
(coverage 0.75, supported share 0.40) and qualification criteria are unchanged.
What counts as evidence is stricter in two places (customers, hiring fit) and
wider in one (publisher ranking).

## The run (2026-12-05)

27 of 35 requests, all HTTP 200. Vanta 6, Anyscale 5, Starburst 7, W&B 5,
Abnormal 4. Four companies finished; Abnormal did not. Only Anyscale passed the
research gate. Original files: `data/live_test/original_run_2026-12-05/`.

## Root causes and fixes

### Customer names
Any short line after a "Customers" or "Trusted by" heading was a customer, and
anything read from a company's own site is graded page-confirmed.
- Now (`site_profile._extract_customers`, `official_site_v3`) a name needs an
  image naming it **and** a link to that organisation's case study on the page.
- Stored lists without that proof grade `weak`. Records are not edited.
- Same public pages: Anyscale gives runway, Physical Intelligence, Coinbase,
  attentive, Bonsai, coactive; Vanta gives Duolingo and Ramp; Starburst gives
  none (logos but no case-study links). "13x" and "Browse the case studies" are
  gone.

### Hiring fit
Any grounded sentence in the field counted.
- `claim_quality.hiring_fit_problem`: it must name hiring in a specific
  function, or a staffing arrangement. Remote/on-site role counts and careers
  copy are rejected at research time.
- Stored ones grade `not_meaningful`: not covered, not supported, and not given
  to the assessment.

### Publisher ranking
Fortune was missing from the established-publisher list.
- Added fortune.com, nytimes.com, washingtonpost.com, apnews.com, bbc.com,
  bbc.co.uk, economist.com, theinformation.com. Criterion: an editorial staff
  that reports, edits and corrects.
- Sponsored, council, brand, commentary and opinion paths on any established
  publisher are tier 4.
- Not changed, to be decided: zoominfo, owler, g2, capterra and glassdoor are
  still tier 3 although they do not meet that criterion.

### Anyscale and Nscale
The run had only an aggregator (multiples.vc), so `parent_company` stays weak;
the ownership flag now says so (`verified: false`). Checked outside the product:
Nscale's own release, PR Newswire and Reuters report a definitive agreement
announced 30 July 2026, expected to close in the second half of 2026. No closing
announcement was found. Anyscale passes the gate, which has no ownership rule:
a person should review it before any outreach.

### Replies without search grounding
18 stages were sent; 9 needed the retry; 4 recovered, 4 failed twice, 1 retry
reply was lost to the token expiry.
- The retry fires only when grounding metadata arrived empty or unmappable, so
  all 9 first replies had no usable sources.
- Where the shape survived (W&B gap call, Abnormal financials) Gemini ran 10 and
  8 searches and returned no chunks and no supports. Starburst's three failed
  stages returned claims (23 fields rejected as ungrounded); their shape was
  overwritten by the later grounded call.
- **Why the provider omitted sources is not established.** Raw replies were only
  in the destroyed database. The same symptom is reported publicly, notably with
  structured output (not a mode this code uses); 13 of 18 stages grounded with
  the same prompt format, so format alone does not explain it.
- Why retries failed: one retry resends the identical request 2 s later; it
  recovered 4 of 8.
- Changed: every reply is saved, and each stage records per-attempt shape
  (chunks, supports, searches, finish reason, length). Grounding rules and the
  prompt are unchanged. No change here is expected to raise the grounding rate.

### Lost and masked work
| Cause | Fix |
|---|---|
| Test database token expired after 1 hour (`tests/pg_harness.py`) | 7 days |
| A reply was thrown away when recording its success failed (`gemini_queue`) | returned; the next reservation still fails closed |
| A company reported only its first stage failure, so an ungrounded stage hid two unsent ones and it was saved as finished | unanswered stages outrank; saved records are re-read by stage |
| Replies lived in memory until the stage was recorded | `discovery/reply_journal.py` saves each on arrival; a resume replays unused ones |
| A stage regrounded on resume stayed listed as ungrounded; a finished gap call was repeated | both fixed |
| A saved site pass from older extraction rules was restored | read again |
| The ledger replaced checkpoints | earlier ones kept |
| Offline rehearsals shared the live page cache (34 fake 404s) | per mode; the live run read no cache, so it was unaffected |

## Saved results under the new rules

No model calls. "Reread" applies the new ranking to a copy and re-reads cited
public pages.

| Company | At the run | Regraded | Regraded + reread |
|---|---|---|---|
| Vanta | 11/12, 24%, fails | 10/12, 24%, fails | 10/12, 34%, fails |
| Anyscale | 10/12, 59%, passes | 10/12, 55%, passes | same |
| Starburst | 5/12, 44%, fails coverage | 5/12, 33%, fails both | same |
| W&B | 10/12, 31%, fails | 9/12, 28%, fails | same |

## Abnormal-only rerun (not run; needs approval)

    set CSG_TEST_PG_BIN, CSG_TEST_POSTGREST
    python scripts/live_gemini_test.py --live --approved --resume

Rehearsed twice offline on a copy of the live ledger:
- Only Abnormal runs. The identity stage (completed and grounded) is reused;
  financials, profile and the gap call are requested again. The ungrounded and
  unsent work is not reused. The site is read again.
- 3 requests if every stage grounds first time (30 of 35). **Abnormal can use
  only 5 of the 8 remaining** (9 per company, 4 used). If every stage needs its
  retry it wants 6, and the last is refused (32 of 35).
- Reused identity facts are grounded but mostly from weak sources.
- Compare its result with the regraded column, not the run's.

## Limits

- Customer proof is markup-based: real customers shown only as logos are missed,
  and names take the caption's spelling.
- The hiring-fit rule is rule-based English and can reject unusual phrasing.
- An unsourced reply whose JSON is empty is still recorded as a completed stage
  (nothing is accepted from it), so a resume does not ask again.
- A failed retry is recorded but, as before, the first reply is then judged.
- In production the reply journal writes raw model replies to
  `agent_job_checkpoints` (no migration; removed with the job). This adds
  storage, and resume lookups that read all of a job's checkpoints get larger.
- `postgrest.exe` for the local database sits in a temporary folder and may need
  downloading again.
