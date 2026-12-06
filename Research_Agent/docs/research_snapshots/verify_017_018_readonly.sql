-- Read-only comparison of an applied database with migrations 017 and 018.
-- One SELECT. It reads the system catalogs and row counts of `scores` and the
-- score ledger; it returns no application data and changes nothing. Run it in
-- the Supabase SQL editor.
--
-- Result: rows marked 'info' always appear. Every other row is a difference
-- between the database and the migration files; no such row means they match on
-- columns, constraints, indexes, triggers (the one on `scores` included), row
-- security, privileges and function bodies. Definition text can differ slightly
-- between PostgreSQL major versions (generated on PostgreSQL 17).
WITH expected AS (
    SELECT * FROM jsonb_to_recordset($expected$
[
{
"kind": "column",
"name": "research_history_purges.counts",
"value": "jsonb not null"
},
{
"kind": "column",
"name": "research_history_purges.domain",
"value": "text not null"
},
{
"kind": "column",
"name": "research_history_purges.purge_id",
"value": "bigint not null identity"
},
{
"kind": "column",
"name": "research_history_purges.purged_at",
"value": "timestamp with time zone not null default now()"
},
{
"kind": "column",
"name": "research_history_purges.reason",
"value": "text not null"
},
{
"kind": "column",
"name": "research_posting_versions.ats_provider",
"value": "text"
},
{
"kind": "column",
"name": "research_posting_versions.department",
"value": "text"
},
{
"kind": "column",
"name": "research_posting_versions.description",
"value": "text"
},
{
"kind": "column",
"name": "research_posting_versions.domain",
"value": "text not null"
},
{
"kind": "column",
"name": "research_posting_versions.employment_type",
"value": "text"
},
{
"kind": "column",
"name": "research_posting_versions.external_id",
"value": "text not null"
},
{
"kind": "column",
"name": "research_posting_versions.listing_state",
"value": "jsonb not null default '{}'::jsonb"
},
{
"kind": "column",
"name": "research_posting_versions.location",
"value": "text"
},
{
"kind": "column",
"name": "research_posting_versions.posted_at",
"value": "timestamp with time zone"
},
{
"kind": "column",
"name": "research_posting_versions.posting_version_id",
"value": "text not null"
},
{
"kind": "column",
"name": "research_posting_versions.recorded_at",
"value": "timestamp with time zone not null default now()"
},
{
"kind": "column",
"name": "research_posting_versions.source",
"value": "text not null"
},
{
"kind": "column",
"name": "research_posting_versions.title",
"value": "text"
},
{
"kind": "column",
"name": "research_posting_versions.url",
"value": "text"
},
{
"kind": "column",
"name": "research_score_inputs.posting_version_id",
"value": "text not null"
},
{
"kind": "column",
"name": "research_score_inputs.score_record_id",
"value": "uuid not null"
},
{
"kind": "column",
"name": "research_score_inputs.snapshot_id",
"value": "uuid not null"
},
{
"kind": "column",
"name": "research_score_records.as_of",
"value": "timestamp with time zone"
},
{
"kind": "column",
"name": "research_score_records.baseline_record_id",
"value": "uuid"
},
{
"kind": "column",
"name": "research_score_records.baseline_run_id",
"value": "text"
},
{
"kind": "column",
"name": "research_score_records.code_version",
"value": "text not null"
},
{
"kind": "column",
"name": "research_score_records.dimensions",
"value": "jsonb not null"
},
{
"kind": "column",
"name": "research_score_records.disqualified",
"value": "boolean"
},
{
"kind": "column",
"name": "research_score_records.domain",
"value": "text not null"
},
{
"kind": "column",
"name": "research_score_records.dq_reason",
"value": "text"
},
{
"kind": "column",
"name": "research_score_records.explanation",
"value": "jsonb not null"
},
{
"kind": "column",
"name": "research_score_records.job_id",
"value": "text"
},
{
"kind": "column",
"name": "research_score_records.kind",
"value": "text not null"
},
{
"kind": "column",
"name": "research_score_records.metrics",
"value": "jsonb not null"
},
{
"kind": "column",
"name": "research_score_records.recorded_at",
"value": "timestamp with time zone not null default now()"
},
{
"kind": "column",
"name": "research_score_records.score",
"value": "real not null"
},
{
"kind": "column",
"name": "research_score_records.score_record_id",
"value": "uuid not null default gen_random_uuid()"
},
{
"kind": "column",
"name": "research_score_records.score_run_id",
"value": "text not null"
},
{
"kind": "column",
"name": "research_score_records.scored_at",
"value": "timestamp with time zone not null"
},
{
"kind": "column",
"name": "research_score_records.scoring_config_sha256",
"value": "text"
},
{
"kind": "column",
"name": "research_score_records.snapshot_id",
"value": "uuid"
},
{
"kind": "column",
"name": "research_score_records.tier",
"value": "text not null"
},
{
"kind": "column",
"name": "research_scoring_configs.config",
"value": "jsonb not null"
},
{
"kind": "column",
"name": "research_scoring_configs.config_sha256",
"value": "text not null"
},
{
"kind": "column",
"name": "research_scoring_configs.recorded_at",
"value": "timestamp with time zone not null default now()"
},
{
"kind": "column",
"name": "research_snapshot_associations.associated_at",
"value": "timestamp with time zone not null default now()"
},
{
"kind": "column",
"name": "research_snapshot_associations.association_id",
"value": "bigint not null identity"
},
{
"kind": "column",
"name": "research_snapshot_associations.code_version",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshot_associations.domain",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshot_associations.job_id",
"value": "text"
},
{
"kind": "column",
"name": "research_snapshot_associations.reason",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshot_associations.run_id",
"value": "text"
},
{
"kind": "column",
"name": "research_snapshot_associations.snapshot_id",
"value": "uuid not null"
},
{
"kind": "column",
"name": "research_snapshot_postings.current_validated",
"value": "boolean not null"
},
{
"kind": "column",
"name": "research_snapshot_postings.delivery_fit",
"value": "text"
},
{
"kind": "column",
"name": "research_snapshot_postings.first_seen",
"value": "timestamp with time zone"
},
{
"kind": "column",
"name": "research_snapshot_postings.last_seen",
"value": "timestamp with time zone"
},
{
"kind": "column",
"name": "research_snapshot_postings.posting_version_id",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshot_postings.practice_area",
"value": "text"
},
{
"kind": "column",
"name": "research_snapshot_postings.practice_areas",
"value": "text[] not null default '{}'::text[]"
},
{
"kind": "column",
"name": "research_snapshot_postings.snapshot_id",
"value": "uuid not null"
},
{
"kind": "column",
"name": "research_snapshot_postings.validation",
"value": "jsonb not null default '{}'::jsonb"
},
{
"kind": "column",
"name": "research_snapshots.assessment",
"value": "jsonb"
},
{
"kind": "column",
"name": "research_snapshots.assessment_id",
"value": "text"
},
{
"kind": "column",
"name": "research_snapshots.capture_code_version",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshots.captured_at",
"value": "timestamp with time zone not null default now()"
},
{
"kind": "column",
"name": "research_snapshots.company",
"value": "jsonb not null"
},
{
"kind": "column",
"name": "research_snapshots.content_sha256",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshots.domain",
"value": "text not null"
},
{
"kind": "column",
"name": "research_snapshots.payload_schema_version",
"value": "integer not null default 1"
},
{
"kind": "column",
"name": "research_snapshots.posting_count",
"value": "integer not null"
},
{
"kind": "column",
"name": "research_snapshots.research_finished_at",
"value": "timestamp with time zone"
},
{
"kind": "column",
"name": "research_snapshots.research_status",
"value": "text"
},
{
"kind": "column",
"name": "research_snapshots.snapshot_id",
"value": "uuid not null default gen_random_uuid()"
},
{
"kind": "column",
"name": "research_snapshots.snapshot_seq",
"value": "integer not null"
},
{
"kind": "column",
"name": "research_snapshots.source_urls",
"value": "text[] not null default '{}'::text[]"
},
{
"kind": "constraint",
"name": "research_history_purges.research_history_purges_pkey",
"value": "PRIMARY KEY (purge_id)"
},
{
"kind": "constraint",
"name": "research_posting_versions.research_posting_versions_pkey",
"value": "PRIMARY KEY (posting_version_id)"
},
{
"kind": "constraint",
"name": "research_posting_versions.research_posting_versions_posting_version_id_check",
"value": "CHECK ((posting_version_id ~ '^[0-9a-f]{64}$'::text))"
},
{
"kind": "constraint",
"name": "research_score_inputs.research_score_inputs_pkey",
"value": "PRIMARY KEY (score_record_id, posting_version_id)"
},
{
"kind": "constraint",
"name": "research_score_inputs.research_score_inputs_score_record_id_snapshot_id_fkey",
"value": "FOREIGN KEY (score_record_id, snapshot_id) REFERENCES research_score_records(score_record_id, snapshot_id)"
},
{
"kind": "constraint",
"name": "research_score_inputs.research_score_inputs_snapshot_id_posting_version_id_fkey",
"value": "FOREIGN KEY (snapshot_id, posting_version_id) REFERENCES research_snapshot_postings(snapshot_id, posting_version_id)"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_baseline_record_id_fkey",
"value": "FOREIGN KEY (baseline_record_id) REFERENCES research_score_records(score_record_id)"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_check",
"value": "CHECK ((((kind = 'preserved_prior'::text) AND (snapshot_id IS NULL)) OR ((kind <> 'preserved_prior'::text) AND (snapshot_id IS NOT NULL) AND (as_of IS NOT NULL) AND (scoring_config_sha256 IS NOT NULL))))"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_kind_check",
"value": "CHECK ((kind = ANY (ARRAY['discovery'::text, 'resume'::text, 'rescore'::text, 'preserved_prior'::text])))"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_pkey",
"value": "PRIMARY KEY (score_record_id)"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_score_record_id_snapshot_id_key",
"value": "UNIQUE (score_record_id, snapshot_id)"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_scoring_config_sha256_fkey",
"value": "FOREIGN KEY (scoring_config_sha256) REFERENCES research_scoring_configs(config_sha256)"
},
{
"kind": "constraint",
"name": "research_score_records.research_score_records_snapshot_id_fkey",
"value": "FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id)"
},
{
"kind": "constraint",
"name": "research_scoring_configs.research_scoring_configs_config_sha256_check",
"value": "CHECK ((config_sha256 ~ '^[0-9a-f]{64}$'::text))"
},
{
"kind": "constraint",
"name": "research_scoring_configs.research_scoring_configs_pkey",
"value": "PRIMARY KEY (config_sha256)"
},
{
"kind": "constraint",
"name": "research_snapshot_associations.research_snapshot_associations_pkey",
"value": "PRIMARY KEY (association_id)"
},
{
"kind": "constraint",
"name": "research_snapshot_associations.research_snapshot_associations_reason_check",
"value": "CHECK ((reason = ANY (ARRAY['pre_overwrite'::text, 'research'::text, 'scoring'::text, 'rescore'::text, 'backfill'::text])))"
},
{
"kind": "constraint",
"name": "research_snapshot_associations.research_snapshot_associations_snapshot_id_fkey",
"value": "FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id)"
},
{
"kind": "constraint",
"name": "research_snapshot_postings.research_snapshot_postings_pkey",
"value": "PRIMARY KEY (snapshot_id, posting_version_id)"
},
{
"kind": "constraint",
"name": "research_snapshot_postings.research_snapshot_postings_posting_version_id_fkey",
"value": "FOREIGN KEY (posting_version_id) REFERENCES research_posting_versions(posting_version_id)"
},
{
"kind": "constraint",
"name": "research_snapshot_postings.research_snapshot_postings_snapshot_id_fkey",
"value": "FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id)"
},
{
"kind": "constraint",
"name": "research_snapshots.research_snapshots_content_sha256_check",
"value": "CHECK ((content_sha256 ~ '^[0-9a-f]{64}$'::text))"
},
{
"kind": "constraint",
"name": "research_snapshots.research_snapshots_domain_snapshot_seq_key",
"value": "UNIQUE (domain, snapshot_seq)"
},
{
"kind": "constraint",
"name": "research_snapshots.research_snapshots_payload_schema_version_check",
"value": "CHECK ((payload_schema_version > 0))"
},
{
"kind": "constraint",
"name": "research_snapshots.research_snapshots_pkey",
"value": "PRIMARY KEY (snapshot_id)"
},
{
"kind": "constraint",
"name": "research_snapshots.research_snapshots_posting_count_check",
"value": "CHECK ((posting_count >= 0))"
},
{
"kind": "constraint",
"name": "research_snapshots.research_snapshots_snapshot_seq_check",
"value": "CHECK ((snapshot_seq > 0))"
},
{
"kind": "function",
"name": "csg_forbid_history_change()",
"value": "security_definer false, config search_path=public, pg_temp, body 0e4942544b8c7402fbef1a96331dfd54"
},
{
"kind": "function",
"name": "csg_preserve_score()",
"value": "security_definer true, config search_path=public, pg_temp, body f8f8e19e08bd7382ae6c5ea13ed2380e"
},
{
"kind": "function",
"name": "purge_research_history(p_domain text, p_reason text, p_confirm boolean)",
"value": "security_definer true, config search_path=public, pg_temp, body a0fff71b05b90a00029afc94b0f6b76b"
},
{
"kind": "function",
"name": "record_research_score(p_record jsonb, p_posting_version_ids text[])",
"value": "security_definer true, config search_path=public, pg_temp, body 520dd33a075cee493e68ef48e9ff2c26"
},
{
"kind": "function",
"name": "record_research_snapshot(p_snapshot jsonb, p_postings jsonb, p_association jsonb)",
"value": "security_definer true, config search_path=public, pg_temp, body f4563cc9e97310e530db4fb6582aa453"
},
{
"kind": "function_execute",
"name": "csg_forbid_history_change() PUBLIC",
"value": "false"
},
{
"kind": "function_execute",
"name": "csg_forbid_history_change() anon",
"value": "false"
},
{
"kind": "function_execute",
"name": "csg_forbid_history_change() authenticated",
"value": "false"
},
{
"kind": "function_execute",
"name": "csg_forbid_history_change() service_role",
"value": "true"
},
{
"kind": "function_execute",
"name": "csg_preserve_score() PUBLIC",
"value": "false"
},
{
"kind": "function_execute",
"name": "csg_preserve_score() anon",
"value": "false"
},
{
"kind": "function_execute",
"name": "csg_preserve_score() authenticated",
"value": "false"
},
{
"kind": "function_execute",
"name": "csg_preserve_score() service_role",
"value": "false"
},
{
"kind": "function_execute",
"name": "purge_research_history(p_domain text, p_reason text, p_confirm boolean) PUBLIC",
"value": "false"
},
{
"kind": "function_execute",
"name": "purge_research_history(p_domain text, p_reason text, p_confirm boolean) anon",
"value": "false"
},
{
"kind": "function_execute",
"name": "purge_research_history(p_domain text, p_reason text, p_confirm boolean) authenticated",
"value": "false"
},
{
"kind": "function_execute",
"name": "purge_research_history(p_domain text, p_reason text, p_confirm boolean) service_role",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_score(p_record jsonb, p_posting_version_ids text[]) PUBLIC",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_score(p_record jsonb, p_posting_version_ids text[]) anon",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_score(p_record jsonb, p_posting_version_ids text[]) authenticated",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_score(p_record jsonb, p_posting_version_ids text[]) service_role",
"value": "true"
},
{
"kind": "function_execute",
"name": "record_research_snapshot(p_snapshot jsonb, p_postings jsonb, p_association jsonb) PUBLIC",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_snapshot(p_snapshot jsonb, p_postings jsonb, p_association jsonb) anon",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_snapshot(p_snapshot jsonb, p_postings jsonb, p_association jsonb) authenticated",
"value": "false"
},
{
"kind": "function_execute",
"name": "record_research_snapshot(p_snapshot jsonb, p_postings jsonb, p_association jsonb) service_role",
"value": "true"
},
{
"kind": "index",
"name": "research_history_purges.research_history_purges_pkey",
"value": "CREATE UNIQUE INDEX research_history_purges_pkey ON public.research_history_purges USING btree (purge_id)"
},
{
"kind": "index",
"name": "research_posting_versions.idx_research_posting_versions_posting",
"value": "CREATE INDEX idx_research_posting_versions_posting ON public.research_posting_versions USING btree (domain, source, external_id)"
},
{
"kind": "index",
"name": "research_posting_versions.research_posting_versions_pkey",
"value": "CREATE UNIQUE INDEX research_posting_versions_pkey ON public.research_posting_versions USING btree (posting_version_id)"
},
{
"kind": "index",
"name": "research_score_inputs.idx_research_score_inputs_posting",
"value": "CREATE INDEX idx_research_score_inputs_posting ON public.research_score_inputs USING btree (snapshot_id, posting_version_id)"
},
{
"kind": "index",
"name": "research_score_inputs.research_score_inputs_pkey",
"value": "CREATE UNIQUE INDEX research_score_inputs_pkey ON public.research_score_inputs USING btree (score_record_id, posting_version_id)"
},
{
"kind": "index",
"name": "research_score_records.idx_research_score_records_run",
"value": "CREATE INDEX idx_research_score_records_run ON public.research_score_records USING btree (score_run_id)"
},
{
"kind": "index",
"name": "research_score_records.idx_research_score_records_score",
"value": "CREATE INDEX idx_research_score_records_score ON public.research_score_records USING btree (domain, score_run_id, recorded_at DESC)"
},
{
"kind": "index",
"name": "research_score_records.idx_research_score_records_snapshot",
"value": "CREATE INDEX idx_research_score_records_snapshot ON public.research_score_records USING btree (snapshot_id)"
},
{
"kind": "index",
"name": "research_score_records.research_score_records_pkey",
"value": "CREATE UNIQUE INDEX research_score_records_pkey ON public.research_score_records USING btree (score_record_id)"
},
{
"kind": "index",
"name": "research_score_records.research_score_records_score_record_id_snapshot_id_key",
"value": "CREATE UNIQUE INDEX research_score_records_score_record_id_snapshot_id_key ON public.research_score_records USING btree (score_record_id, snapshot_id)"
},
{
"kind": "index",
"name": "research_scoring_configs.research_scoring_configs_pkey",
"value": "CREATE UNIQUE INDEX research_scoring_configs_pkey ON public.research_scoring_configs USING btree (config_sha256)"
},
{
"kind": "index",
"name": "research_snapshot_associations.idx_research_snapshot_associations_job",
"value": "CREATE INDEX idx_research_snapshot_associations_job ON public.research_snapshot_associations USING btree (job_id) WHERE (job_id IS NOT NULL)"
},
{
"kind": "index",
"name": "research_snapshot_associations.idx_research_snapshot_associations_run",
"value": "CREATE INDEX idx_research_snapshot_associations_run ON public.research_snapshot_associations USING btree (run_id, domain)"
},
{
"kind": "index",
"name": "research_snapshot_associations.research_snapshot_associations_pkey",
"value": "CREATE UNIQUE INDEX research_snapshot_associations_pkey ON public.research_snapshot_associations USING btree (association_id)"
},
{
"kind": "index",
"name": "research_snapshot_associations.uq_research_snapshot_associations",
"value": "CREATE UNIQUE INDEX uq_research_snapshot_associations ON public.research_snapshot_associations USING btree (snapshot_id, reason, COALESCE(run_id, ''::text), COALESCE(job_id, ''::text))"
},
{
"kind": "index",
"name": "research_snapshot_postings.idx_research_snapshot_postings_version",
"value": "CREATE INDEX idx_research_snapshot_postings_version ON public.research_snapshot_postings USING btree (posting_version_id)"
},
{
"kind": "index",
"name": "research_snapshot_postings.research_snapshot_postings_pkey",
"value": "CREATE UNIQUE INDEX research_snapshot_postings_pkey ON public.research_snapshot_postings USING btree (snapshot_id, posting_version_id)"
},
{
"kind": "index",
"name": "research_snapshots.idx_research_snapshots_captured",
"value": "CREATE INDEX idx_research_snapshots_captured ON public.research_snapshots USING btree (captured_at)"
},
{
"kind": "index",
"name": "research_snapshots.idx_research_snapshots_domain_hash",
"value": "CREATE INDEX idx_research_snapshots_domain_hash ON public.research_snapshots USING btree (domain, content_sha256)"
},
{
"kind": "index",
"name": "research_snapshots.idx_research_snapshots_sources",
"value": "CREATE INDEX idx_research_snapshots_sources ON public.research_snapshots USING gin (source_urls)"
},
{
"kind": "index",
"name": "research_snapshots.research_snapshots_domain_snapshot_seq_key",
"value": "CREATE UNIQUE INDEX research_snapshots_domain_snapshot_seq_key ON public.research_snapshots USING btree (domain, snapshot_seq)"
},
{
"kind": "index",
"name": "research_snapshots.research_snapshots_pkey",
"value": "CREATE UNIQUE INDEX research_snapshots_pkey ON public.research_snapshots USING btree (snapshot_id)"
},
{
"kind": "row_security",
"name": "research_history_purges",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_posting_versions",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_score_inputs",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_score_records",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_scoring_configs",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_snapshot_associations",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_snapshot_postings",
"value": "true, policies 0"
},
{
"kind": "row_security",
"name": "research_snapshots",
"value": "true, policies 0"
},
{
"kind": "table_privileges",
"name": "research_history_purges anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_history_purges authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_history_purges service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_posting_versions anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_posting_versions authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_posting_versions service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_score_inputs anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_score_inputs authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_score_inputs service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_score_records anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_score_records authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_score_records service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_scoring_configs anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_scoring_configs authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_scoring_configs service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_snapshot_associations anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_snapshot_associations authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_snapshot_associations service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_snapshot_postings anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_snapshot_postings authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_snapshot_postings service_role",
"value": "SELECT"
},
{
"kind": "table_privileges",
"name": "research_snapshots anon",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_snapshots authenticated",
"value": "none"
},
{
"kind": "table_privileges",
"name": "research_snapshots service_role",
"value": "SELECT"
},
{
"kind": "trigger",
"name": "research_history_purges.research_history_purges_append_only",
"value": "O CREATE TRIGGER research_history_purges_append_only BEFORE DELETE OR UPDATE ON public.research_history_purges FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_history_purges.research_history_purges_no_truncate",
"value": "O CREATE TRIGGER research_history_purges_no_truncate BEFORE TRUNCATE ON public.research_history_purges FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_posting_versions.research_posting_versions_append_only",
"value": "O CREATE TRIGGER research_posting_versions_append_only BEFORE DELETE OR UPDATE ON public.research_posting_versions FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_posting_versions.research_posting_versions_no_truncate",
"value": "O CREATE TRIGGER research_posting_versions_no_truncate BEFORE TRUNCATE ON public.research_posting_versions FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_score_inputs.research_score_inputs_append_only",
"value": "O CREATE TRIGGER research_score_inputs_append_only BEFORE DELETE OR UPDATE ON public.research_score_inputs FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_score_inputs.research_score_inputs_no_truncate",
"value": "O CREATE TRIGGER research_score_inputs_no_truncate BEFORE TRUNCATE ON public.research_score_inputs FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_score_records.research_score_records_append_only",
"value": "O CREATE TRIGGER research_score_records_append_only BEFORE DELETE OR UPDATE ON public.research_score_records FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_score_records.research_score_records_no_truncate",
"value": "O CREATE TRIGGER research_score_records_no_truncate BEFORE TRUNCATE ON public.research_score_records FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_scoring_configs.research_scoring_configs_append_only",
"value": "O CREATE TRIGGER research_scoring_configs_append_only BEFORE DELETE OR UPDATE ON public.research_scoring_configs FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_scoring_configs.research_scoring_configs_no_truncate",
"value": "O CREATE TRIGGER research_scoring_configs_no_truncate BEFORE TRUNCATE ON public.research_scoring_configs FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_snapshot_associations.research_snapshot_associations_append_only",
"value": "O CREATE TRIGGER research_snapshot_associations_append_only BEFORE DELETE OR UPDATE ON public.research_snapshot_associations FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_snapshot_associations.research_snapshot_associations_no_truncate",
"value": "O CREATE TRIGGER research_snapshot_associations_no_truncate BEFORE TRUNCATE ON public.research_snapshot_associations FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_snapshot_postings.research_snapshot_postings_append_only",
"value": "O CREATE TRIGGER research_snapshot_postings_append_only BEFORE DELETE OR UPDATE ON public.research_snapshot_postings FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_snapshot_postings.research_snapshot_postings_no_truncate",
"value": "O CREATE TRIGGER research_snapshot_postings_no_truncate BEFORE TRUNCATE ON public.research_snapshot_postings FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_snapshots.research_snapshots_append_only",
"value": "O CREATE TRIGGER research_snapshots_append_only BEFORE DELETE OR UPDATE ON public.research_snapshots FOR EACH ROW EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "research_snapshots.research_snapshots_no_truncate",
"value": "O CREATE TRIGGER research_snapshots_no_truncate BEFORE TRUNCATE ON public.research_snapshots FOR EACH STATEMENT EXECUTE FUNCTION csg_forbid_history_change()"
},
{
"kind": "trigger",
"name": "scores.scores_preserve_history",
"value": "O CREATE TRIGGER scores_preserve_history BEFORE DELETE OR UPDATE ON public.scores FOR EACH ROW EXECUTE FUNCTION csg_preserve_score()"
}
]
$expected$::jsonb) AS e(kind TEXT, name TEXT, value TEXT)
),
    tables AS (
        SELECT c.oid, c.relname, c.relrowsecurity
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname IN ('research_snapshots', 'research_posting_versions', 'research_snapshot_postings', 'research_snapshot_associations', 'research_scoring_configs', 'research_score_records', 'research_score_inputs', 'research_history_purges')
    ),
    funcs AS (
        SELECT p.oid, p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')' AS sig,
               p.prosecdef, p.proconfig, p.prosrc, p.proacl, p.proowner
          FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public' AND p.proname IN ('csg_forbid_history_change', 'csg_preserve_score', 'record_research_snapshot', 'record_research_score', 'purge_research_history')
    ),
    roles(role) AS (VALUES ('anon'), ('authenticated'), ('service_role')),
    actual(kind, name, value) AS (
        SELECT 'column', t.relname || '.' || a.attname,
               format_type(a.atttypid, a.atttypmod) || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END
               || COALESCE(' default ' || pg_get_expr(d.adbin, d.adrelid), '')
               || CASE WHEN a.attidentity <> '' THEN ' identity' ELSE '' END
          FROM tables t
          JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
          LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        UNION ALL
        SELECT 'constraint', t.relname || '.' || c.conname, pg_get_constraintdef(c.oid)
          FROM tables t JOIN pg_constraint c ON c.conrelid = t.oid
        UNION ALL
        SELECT 'index', i.tablename || '.' || i.indexname, i.indexdef
          FROM pg_indexes i WHERE i.schemaname = 'public' AND i.tablename IN ('research_snapshots', 'research_posting_versions', 'research_snapshot_postings', 'research_snapshot_associations', 'research_scoring_configs', 'research_score_records', 'research_score_inputs', 'research_history_purges')
        UNION ALL
        SELECT 'trigger', t.relname || '.' || g.tgname, g.tgenabled::text || ' ' || pg_get_triggerdef(g.oid)
          FROM tables t JOIN pg_trigger g ON g.tgrelid = t.oid AND NOT g.tgisinternal
        UNION ALL
        SELECT 'trigger', 'scores.' || g.tgname, g.tgenabled::text || ' ' || pg_get_triggerdef(g.oid)
          FROM pg_trigger g WHERE g.tgrelid = 'public.scores'::regclass AND NOT g.tgisinternal
        UNION ALL
        SELECT 'row_security', t.relname,
               t.relrowsecurity::text || ', policies ' || (SELECT COUNT(*) FROM pg_policy p WHERE p.polrelid = t.oid)
          FROM tables t
        UNION ALL
        SELECT 'table_privileges', t.relname || ' ' || r.role,
               COALESCE((SELECT string_agg(v.priv, ',' ORDER BY v.priv)
                           FROM (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) v(priv)
                          WHERE has_table_privilege(r.role, t.oid, v.priv)), 'none')
          FROM tables t CROSS JOIN roles r
        UNION ALL
        SELECT 'function', f.sig,
               'security_definer ' || f.prosecdef || ', config ' || COALESCE(array_to_string(f.proconfig, ';'), 'none')
               || ', body ' || md5(btrim(regexp_replace(f.prosrc, '\s+', ' ', 'g')))
          FROM funcs f
        UNION ALL
        SELECT 'function_execute', f.sig || ' ' || r.role, has_function_privilege(r.role, f.oid, 'EXECUTE')::text
          FROM funcs f CROSS JOIN roles r
        UNION ALL
        SELECT 'function_execute', f.sig || ' PUBLIC',
               EXISTS (SELECT 1 FROM aclexplode(COALESCE(f.proacl, acldefault('f', f.proowner))) x
                        WHERE x.grantee = 0 AND x.privilege_type = 'EXECUTE')::text
          FROM funcs f
    ),
differences AS (
    SELECT COALESCE(e.kind, a.kind) AS kind, COALESCE(e.name, a.name) AS name,
           e.value AS expected, a.value AS actual
      FROM expected e FULL OUTER JOIN actual a ON a.kind = e.kind AND a.name = e.name
     WHERE e.value IS DISTINCT FROM a.value
),
info(name, expected, actual) AS (
    SELECT 'postgres version', NULL::text, current_setting('server_version')
    UNION ALL
    SELECT 'facts expected / found / differing', (SELECT COUNT(*) FROM expected)::text,
           (SELECT COUNT(*) FROM actual)::text || ' / ' || (SELECT COUNT(*) FROM differences)::text
    UNION ALL
    SELECT 'scores rows', NULL, (SELECT COUNT(*) FROM public.scores)::text
    UNION ALL
    SELECT 'scores not yet in the ledger (copied only when changed or deleted)', NULL,
           (SELECT COUNT(*) FROM public.scores s WHERE NOT EXISTS (
                SELECT 1 FROM public.research_score_records r
                 WHERE r.domain = s.domain AND r.score_run_id = s.run_id AND r.scored_at = s.scored_at))::text
    UNION ALL
    SELECT 'ledger records of kind preserved_prior', NULL,
           (SELECT COUNT(*) FROM public.research_score_records WHERE kind = 'preserved_prior')::text
    UNION ALL
    SELECT 'access list: ' || sig, NULL,
           'owner ' || pg_get_userbyid(proowner) || ', acl ' || COALESCE(proacl::text, '(default: PUBLIC may execute)')
      FROM funcs
    UNION ALL
    SELECT 'roles service_role belongs to', NULL,
           COALESCE((SELECT string_agg(pg_get_userbyid(roleid), ',') FROM pg_auth_members
                      WHERE member = 'service_role'::regrole), 'none')
)
SELECT 'info' AS kind, name, expected, actual FROM info
UNION ALL
SELECT kind, name, expected, actual FROM differences
ORDER BY kind, name;
