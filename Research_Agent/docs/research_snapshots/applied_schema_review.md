# Snapshot history: production verification and backfill proposal

Date: 2026-12-05, after the owner reported applying 017 and 018. Production was
only read (GET requests) until the approved backfill below.

## Backfill executed and verified (2026-12-05, 14:08-14:09 UTC)

Run once, with owner approval, using the reviewed command and manifest. 19
captured, 0 failed, 0 reused.

| Check | Result |
|---|---|
| snapshots / posting versions / links / associations | 19 / 145 / 145 / 19, as expected |
| score records, configs, inputs, purges | 0 |
| duplicates, orphan versions, snapshots without association | 0 |
| associations | all `backfill`, no run, no job, labelled current-state baseline |
| stored content against what the live rows build to | 0 mismatches |
| scoring reproduced from stored snapshots | 19 of 19 |
| contact identifiers, Hunter fields, email addresses in history | 0 |
| 18 existing tables, row-by-row hash before and after | all identical |

Sections below are the record from before execution. Do not run the backfill again.

## Current status: verification passed, backfill GO, awaiting approval

2026-12-05. The owner ran [verify_017_018_readonly.sql](verify_017_018_readonly.sql)
in production and reported: 199 facts expected, 199 found, 0 differing; the access
list of `purge_research_history` is `postgres=X/postgres` only; the 10 pre-017
scores present and unchanged; 0 `preserved_prior` records. The raw result rows
were reported in summary and are not stored here.

This settles the items marked unverified in sections 0 and 1, which are kept as
the record of the earlier reads. The REST description still lists the purge
function although no application role can execute it, so production's listing is
not evidence of privileges.

Limits of the protection: the `scores` trigger covers `UPDATE` and `DELETE`
(cascades included), not `TRUNCATE`, which the REST API does not offer; the
database owner can disable triggers or purge. The query covers the objects of 017
and 018 only.

Pre-flight read after the report: manifest unchanged, history tables empty, no
unfinished job. **The backfill has not run.**

## 0. After the owner's REVOKE (second read, 2026-12-05)

The owner reported running the `REVOKE` shown below in the SQL editor.
**It is not verified, and the backfill is not yet cleared.**

| Check | Result |
|---|---|
| production REST description | `purge_research_history` is **still listed** for `service_role`; the description is unchanged from the previous read |
| same statement on a disposable database | privilege gone for `anon`, `authenticated`, `service_role`; calls denied; listing disappears at once, without a schema reload; verification query `199 / 0` |
| grant inherited through another role (disposable) | survives the `REVOKE`; the query reports it and names the role |
| `openapi-mode = ignore-privileges` (disposable) | the function stays listed although no role can execute it |

So the production listing does not decide the question: either `service_role`
still holds the privilege, or production's listing ignores privileges. The
earlier inference below ("appears able to execute it") rested on the listing and
is withdrawn as a conclusion. Only the verification query settles it.

Re-read at the same time: history tables empty; live row counts unchanged; the 10
pre-017 scores identical in all eight columns; no unfinished job. A fresh dry run
gave the same manifest and per-company figures. Rehearsal and privacy checks
passed again. Tests: Research 1083, Server 120.

## 1. Production verification

### Not verified
The verification query could not be run: the only credential available is the REST
service key, which cannot run SQL. **Indexes, check and unique constraints,
composite foreign keys, immutability triggers, row security, grants, function
bodies, and whether 018 is present at all are unverified.** Nothing 018 adds is
visible over REST.

Run [verify_017_018_readonly.sql](verify_017_018_readonly.sql) in the SQL editor.
It is one SELECT over system catalogs plus row counts of `scores` and the ledger.
A matching database returns only `info` rows, with `facts expected / found /
differing` = `199` and `199 / 0`. On a disposable database it reports a missing
018, a disabled `scores` trigger and any extra purge grant.

### Seen over REST

| Check | Result |
|---|---|
| 8 history tables: columns, types, defaults, primary and single-column foreign keys | identical to local 017+018 |
| `record_research_snapshot`, `record_research_score` available to `service_role` | yes, as intended |
| `purge_research_history` listed for `service_role` | **yes: difference** |
| REST description before and after 018 | identical |
| history tables | all empty |
| unfinished research jobs | 0 |
| the 10 pre-017 scores | all present; score, tier, dimensions, explanation, metrics and time identical to the earlier read |
| ledger copies of those scores | none yet (018 copies a score only when it is changed or deleted) |

### `purge_research_history`

| Role | Finding |
|---|---|
| `service_role` | **appears able to execute it.** Locally the function is not listed after 017+018, and is listed again after a grant to `service_role` or to `PUBLIC`. This assumes production uses PostgREST's default `openapi-mode`, which could not be confirmed for Supabase. The function was not called. |
| `PUBLIC`, `anon`, `authenticated` | cannot be determined over REST |

The query's rows for this function settle all four, and its `access list` info row
shows who holds the grant. If it is confirmed, the statement that removes it is:

```sql
REVOKE ALL ON FUNCTION public.purge_research_history(text, text, boolean)
    FROM PUBLIC, anon, authenticated, service_role;
```

That is a write for the owner to decide; it is not a re-run of either migration.

## 2. Privacy

See [privacy_rules.md](privacy_rules.md). Checked against real production records
held in memory: 0 contact identifiers and 0 Hunter fields in any payload; every
retained person has a role and a source URL; scoring the filtered payload equals
scoring the stored rows for 19 of 19 companies. All 7 stored decision makers come
from Hunter, none with public evidence, so none is retained. The only person
records removed otherwise are 3 copies of one non-executive entry
("Manager, Engineering", starburst.io).

## 3. Backfill proposal

### Exact operation

    cd Research_Agent
    python scripts/backfill_snapshots.py --execute \
        --expect-companies 19 \
        --expect-manifest c6840e6c547338bb346651b97492456e4318c0cfbf3fbe0a7de6761168600eb7

Privacy rules `snapshot-privacy-v1`, payload version 2.
Two dry runs gave the same manifest. For each company it reads the row, postings,
latest assessment and contact records, then calls `record_research_snapshot` once.

### Expected database changes

| Table | Change |
|---|---|
| `research_snapshots` | +19 |
| `research_posting_versions` | +145 |
| `research_snapshot_postings` | +145 |
| `research_snapshot_associations` | +19 |
| `research_scoring_configs`, `research_score_records`, `research_score_inputs`, `research_history_purges` | none |
| `companies`, `job_postings`, `scores`, `runs`, assessments, evidence, `contacts` | none |
| `research_diagnostic_events` | a row only if a capture fails |

No Gemini or Hunter call. About 2.0 MB sent, about 1.8 MB stored.

### Snapshot contents

| | Count |
|---|---|
| companies (with an assessment) | 19 (11) |
| postings (current today) | 145 (63) |
| company evidence records / assessment evidence records | 308 / 255 |
| public executives retained (distinct per company) | 33 |
| contact records copied | 0 of 7 |
| decision makers removed / kept | 7 / 0 |
| other person records removed | 3 |
| email addresses / profile links / phone numbers removed | 9 / 1 / 0 |
| contact identifiers remaining | 0 |

Each snapshot holds the company's research fields with outcomes and evidence,
source URLs, the latest assessment with evidence, and every posting with all
stored fields and the provider payload.

### Attribution

Association `reason = 'backfill'`, `run_id` NULL, `job_id` NULL, `code_version =
'current-state-baseline;gemini-only-shared-queue-v1'`; the payload carries
`_snapshot_label` (current-state baseline, not any run's state) and `_privacy`.
Run ids and times inside stored content are copied as current values. Research
overwritten earlier is not reconstructed. No score is copied or attributed.

### Idempotency and non-overwrite (rehearsal)

On a disposable database with 017 and 018, loaded from production reads with
contact identities replaced by placeholders, then destroyed:

- its manifest equalled the production manifest;
- first run: 19 captured, 0 failed, row counts as in the table above;
- second run: all 19 reused, no new row anywhere;
- companies, postings, scores, runs, assessments, evidence and contacts were
  byte-for-byte unchanged, and no score ledger row appeared.

### Safeguards and risks

- Refuses unless company count and manifest match, and while any job is
  unfinished. Do not start a run during execution.
- Which postings count as current is evaluated at execution time (45-day rule), so
  that flag, not covered by the manifest, can differ from 63 if run later.
- The application cannot undo it. Only the owner's purge can, for a whole company.
- Resolve the purge permission first: otherwise the app's key may be able to erase
  what the backfill records.

### Companies

| Domain | Postings | Current | Assessment | Company evidence | Assessment evidence | Executives kept | Decision makers removed | Person records removed | Emails removed | Scores (not copied) |
|---|---|---|---|---|---|---|---|---|---|---|
| abnormalsecurity.com | 2 | 2 | yes | 32 | 20 | 4 | 0 | 0 | 0 | 1 |
| anyscale.com | 24 | 8 | yes | 38 | 27 | 4 | 0 | 0 | 0 | 1 |
| axonius.com | 1 | 0 | yes | 14 | 7 | 0 | 0 | 0 | 0 | 1 |
| dataiku.com | 17 | 9 | yes | 23 | 30 | 0 | 0 | 0 | 9 | 1 |
| datarobot.com | 0 | 0 | yes | 35 | 12 | 3 | 0 | 0 | 0 | 1 |
| firemon.com | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| huggingface.co | 9 | 4 | yes | 31 | 13 | 3 | 0 | 0 | 0 | 1 |
| huntress.com | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| lumu.io | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| pendo.io | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| pinecone.io | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| ramp.com | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| sailpoint.com | 0 | 0 | yes | 0 | 5 | 0 | 0 | 0 | 0 | 0 |
| scale.com | 0 | 0 | yes | 38 | 15 | 2 | 0 | 0 | 0 | 1 |
| scalecomputing.com | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| starburst.io | 36 | 12 | yes | 31 | 40 | 6 | 2 | 3 | 0 | 1 |
| vanta.com | 56 | 28 | yes | 27 | 68 | 4 | 5 | 0 | 0 | 1 |
| velsera.com | 0 | 0 | no | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| wandb.ai | 0 | 0 | yes | 39 | 18 | 7 | 0 | 0 | 0 | 1 |
