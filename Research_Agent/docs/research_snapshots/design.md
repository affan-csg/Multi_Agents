# Phase 5 design: append-only research snapshots

Status (2026-12-05): approved. The project owner reports migrations
[017](../../migrations/017_company_research_snapshots.sql) and
[018](../../migrations/018_research_history_protection.sql) applied to production;
production is not yet verified from its catalogs (see
[applied_schema_review.md](applied_schema_review.md)). The application code
described here exists locally and is **not deployed**. The backfill has not run.
Privacy: [privacy_rules.md](privacy_rules.md).

## 1. Problem

| What happens today | Where | Consequence |
|---|---|---|
| Research overwrites the single `companies` row | `discover.py` (seeds from the stored row, upserts after research), `re_research.py` | what a run produced is lost on the next pass; four of five Queuing Testing companies were overwritten two days later |
| Postings are upserted per `(domain, provider, external_id)` | `db.upsert_postings` | title, description and validation stamp are replaced |
| Scores are upserted on `(domain, run_id)` | `db.save_score` | re-scoring under the same id replaces the earlier score |
| A score does not record its inputs | `pipeline._process_one`, `rescore.py` | cannot say which facts, jobs, time or ICP config produced it |
| Deleting a run can delete the company, cascading to postings and assessments | `db.delete_run` | history disappears |

## 2. Structure

```
research_snapshots (one distinct research state of a company)
 |-- research_snapshot_postings --> research_posting_versions (content-addressed)
 |-- research_snapshot_associations (which run / job, and why)
 `-- research_score_records (append-only score ledger) --> research_scoring_configs
       `-- research_score_inputs (exact posting versions scored)

research_history_purges (audit of deliberate erasure)
```

| Table | One row per | Holds |
|---|---|---|
| `research_snapshots` | distinct state per domain (`snapshot_seq`) | research facts with provenance, outcomes, evidence, source URLs, assessment copy, content hash |
| `research_posting_versions` | distinct posting content | title, department, location, URL, posted date, description, full provider payload (`listing_state.raw`) |
| `research_snapshot_postings` | posting in a snapshot | first/last seen, validation stamp, classification at capture, whether it passed the current-posting rule |
| `research_snapshot_associations` | capture event | reason, `run_id`, `job_id`, code version, time |
| `research_score_records` | score computation | snapshot, `as_of`, ICP config hash, code version, full result, rescore baseline |
| `research_score_inputs` | posting fed to a score | enforced by composite keys to belong to that score's snapshot |
| `research_scoring_configs` | distinct ICP config | the config JSON (the ICP is editable at runtime) |
| `research_history_purges` | erasure | domain, reason, counts |

Contacts are not snapshotted. Qualification and Outreach lineage belong to Phase 4;
a qualification can later reference `score_record_id` without changing these tables.

### Relationships and deliberate omissions
- No foreign keys to `companies`, `runs`, `agent_jobs` or assessments. History must
  survive `delete_run`, and research happens before the `runs` row is created.
- Foreign keys exist **inside** the history tables, so a score cannot point at a
  posting that is not in its snapshot.

### Identity and de-duplication
- `posting_version_id` = SHA-256 of canonical JSON of domain, source, provider,
  external id, title, department, location, employment type, URL, posted date,
  description and the provider payload, plus the posted date exactly as scored. Observation times and run stamps are excluded, so an
  unchanged posting is stored once.
- `content_sha256` = SHA-256 of canonical JSON of the research fields, the assessment
  and, per posting, version id, first seen, validation ownership/current/source,
  classification and current-validated flag. Excluded: `last_checked`, `status`,
  `dq_reason`, `last_seen`, validation `retrieved_at` and `run_id`.
- If the hash equals the domain's **latest** snapshot, no new snapshot is written; only
  an association is added. A state that returns after a change gets a new snapshot.
- Consequence: for a reused snapshot, per-posting `retrieved_at` is from the first
  capture; the later observation is dated by its association.

## 3. Capture points

| Reason | When | Code location | Captures |
|---|---|---|---|
| `pre_overwrite` | before research changes a stored company | `discover._enrich_all` (where `existing` is loaded), `resume_stalled`, `re_research.execute` (load) | stored company, postings, latest assessment |
| `scoring` | after the assessment refresh, immediately before `evaluate` | `pipeline._process_one` | the in-memory company and postings that scoring receives, and `now` |
| `research` | after re-research saves | `re_research.execute` | saved state |
| `rescore` | before scoring | `rescore.rescore_domain` | stored company and `get_validated_postings` |
| `backfill` | optional one-off | new script, separate approval | state at backfill time |

Failed or partial research is captured too, with its `research_status`; a snapshot
records what was known, it does not certify it.

## 4. Score and rescore lineage

1. Capture the snapshot (returns `snapshot_id`).
2. Score from the same in-memory objects.
3. `record_research_score(...)` writes, in one transaction: the ledger record, the
   input posting versions, the ICP config if new, and the `scores` row.

- A rescore keeps its synthetic `rescore-<uuid>` run id, stores `baseline_run_id` and
  `baseline_record_id`, and never touches the baseline score.
- If a `scores` row is about to be replaced and has no ledger record (any score from
  before this change), it is first copied as `preserved_prior`, without lineage.
- Qualification stays separate and unchanged. Scoring math is unchanged.
- Reproducing a historical score = snapshot + listed posting versions + `as_of` +
  stored config + code version.

### Run and job association
- `run_id`: the discovery run id (or the rescore id) is already known at every capture point.
- `job_id`: the durable job runner passes it into `run_discovery` and `pipeline.run`
  as a new optional argument; CLI runs leave it empty.
- One snapshot can carry many associations, so "what did run X see for company Y" is
  one indexed lookup.

## 5. Integrity and access
- Triggers reject `UPDATE`, `DELETE` and `TRUNCATE` on all history tables.
- RLS is on; `service_role` has `SELECT` only. Writes go through two
  `SECURITY DEFINER` functions, so the application cannot insert partial history.
- Per-domain advisory locks serialize sequence numbers; retried captures are no-ops.
- A database owner can still disable triggers. This protects against application bugs,
  not against an administrator.

## 6. Indexes

| Index | Query it serves |
|---|---|
| unique `(domain, snapshot_seq)` | latest or full history of a company |
| `(domain, content_sha256)` | de-duplication and lookup by state |
| `captured_at` | retention and size review |
| GIN `source_urls` | which snapshots cite a source (for example a source later found unreliable) |
| associations `(run_id, domain)`, `(job_id)` | run and job views |
| posting versions `(domain, source, external_id)` | history of one posting: reposts, long-open roles |
| snapshot postings `(posting_version_id)` | snapshots containing a version |
| score records `(domain, score_run_id, recorded_at)`, `(score_run_id)`, `(snapshot_id)` | score history and lineage |
| score inputs `(snapshot_id, posting_version_id)` | scores that used a posting |

## 7. Retention and storage

Estimate from 18 researched companies in the local export, so treat it as rough:

| Component | Raw size | zlib-compressed |
|---|---|---|
| company research payload | about 40 KB | about 8 KB |
| assessment with its evidence | about 25 KB | not measured |
| one posting description | about 5 KB | about 2.4 KB |
| postings per researched company | 8 on average (21 where any exist, max 56) | |

At 100 newly researched companies a day this is roughly 11 MB a day raw. With Postgres
compression and indexes, plan for **about 1 to 4 GB a year**. Re-observing unchanged
research costs an association row only. Please check the database size limit of your
Supabase plan before applying.

Proposed policy:
- No automatic pruning in 017. Review size after 30 days of real data.
- If pruning is needed later, only snapshots that are neither a domain's latest nor
  referenced by any score record, older than an agreed age. That would be a separate,
  reviewed function.
- Erasure: `purge_research_history(domain, reason, confirm)`; dry-run by default,
  owner-only, audited.
- `delete_run` keeps working as today and leaves history in place.
- Personal data: see [privacy_rules.md](privacy_rules.md).

## 8. Implementation (local, not deployed)

| Area | Behaviour |
|---|---|
| `csg/snapshots.py` | payload building (version 2), privacy rules, hashing, capture and score recording, the failure policy |
| `pipeline.py` | snapshots exactly what scoring receives, then records score, ledger and inputs atomically |
| `rescore.py` | snapshot and record are required; stores the baseline |
| `discover.py` | records stored research before anything can overwrite it (`pre_overwrite`) |
| `re_research.py`, `cli.py` | same before research, and records the result after saving |
| `qualify.py`, `discover.py`, `api.py`, `export*.py` | a score marked lineage-missing is never qualified or handed off |
| `api.py` | job id attached to captures and scores |

A fix was needed along the way: `rescore_domain` passed a timezone-aware `now`
into scoring, so every rescore of a company with a dated posting failed. The
time is now normalized; no formula changed.

### Failure policy (as approved)

| Situation | Behaviour |
|---|---|
| snapshot or score record fails for a company's first score in a run | score saved, `metrics.lineage.status = "missing"`, counted in run notes and job result |
| same, but the run already has a score for the company | earlier score kept; company reported `lineage_unavailable` |
| research would overwrite a stored company that cannot be snapshotted | not researched, no provider call |
| rescore without snapshot or record | `lineage_unavailable`, nothing written, nothing qualified |
| re-research saved but the new state cannot be recorded | `enriched_lineage_missing`, no rescore |
| score marked missing | excluded from qualification (also with `force`) and retry, from automatic contact lookup, and from hand-off: the company-detail API and JSONL/CSV exports carry no contacts and `outreach_ready` is false |
| functions not installed | the same as a failed record; there is no silent fallback |

Scores written before 017 carry no marker and behave as before.

## 9. Limits
- History starts when 017 is applied; research already overwritten (such as the
  12-02 state of Queuing Testing) cannot be recovered.
- The block is per score. A company with an earlier recorded score in another run
  stays eligible through that run, while showing its current stored research.
- Scores written before 017 are not in the ledger until changed or deleted, when
  the 018 trigger on `scores` copies them first. Confirm the trigger exists in
  production before deleting a run.
- Raw Gemini responses are still not stored, so a research call cannot be replayed.
- The Dashboard does not yet display `lineage_missing` or `handoff_blocked`, and a
  matched company can still be handed off: see
  [phase4_requirements.md](../research_quality/phase4_requirements.md).

## 10. Running the database tests

    set CSG_TEST_PG_BIN=C:\Program Files\PostgreSQL\17\bin
    set CSG_TEST_POSTGREST=<path to a PostgREST 14 executable>
    pytest tests/test_snapshots_postgres.py

They create and destroy their own cluster and read no database URL or key.
