-- CSG Research/ICP Agent -- Postgres (Supabase) schema.
-- Run this once in the Supabase SQL Editor (Dashboard -> SQL Editor ->
-- New query -> paste -> Run) to provision the schema before pointing the
-- app at a (new) Supabase project. Originally SQLite; migrated so the data
-- is reachable from a browser/phone/other machine instead of a local file.
--
-- JSON payloads (dimensions/explanation/metrics/raw_json) are JSONB --
-- native, queryable JSON. Timestamps are TIMESTAMPTZ. RLS is left disabled:
-- this schema is accessed only via the service_role key from a trusted
-- backend script, never from a browser, so table-level RLS policies are not
-- needed here.
--
-- Every other table's `domain` column is a foreign key into companies.domain
-- with ON DELETE CASCADE: if a company row is ever deleted -- through the
-- app or directly in Supabase -- every row referencing it (job postings,
-- scores, qualifications, saved-list entries, contacts, suppression) is
-- deleted automatically by Postgres. This is enforced at the database level
-- specifically so it holds no matter how the deletion happens, not just
-- through whatever cleanup code a specific API endpoint remembers to run.

CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    label       TEXT,             -- optional human-given name, e.g. "CSG research"
    started_at  TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    profile     TEXT,
    seed_count  INTEGER,
    notes       TEXT
);

-- Researched facts (employee_count/revenue/funding) are JSONB provenance
-- envelopes, never bare scalars -- see models.ProvenanceValue:
--   {"value": 250, "source": "gemini_grounded_search", "url": "...",
--    "fetched_at": "2026-09-16T...", "method": "estimated"|"reported"|"unknown",
--    "confidence": "high"|"medium"|"low"}
-- `method` is what keeps an LLM estimate distinguishable from a reported
-- figure, which the ICP brief requires for every financial number.
CREATE TABLE IF NOT EXISTS companies (
    domain          TEXT PRIMARY KEY,
    name            TEXT,
    website         JSONB,
    headquarters    JSONB,
    company_type    JSONB,         -- ownership/maturity (startup, SMB, ...)
    business_category JSONB,       -- what the company does (Cybersecurity, SaaS, ...)
    employee_count  JSONB,         -- provenance envelope (see above)
    revenue         JSONB,         -- provenance envelope (see above)
    funding         JSONB,         -- provenance envelope (see above)
    classification_evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
    research_evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
    research_outcomes JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (
            jsonb_typeof(research_outcomes) = 'object'
            AND (
                NOT (research_outcomes ? '_missing_response_fields')
                OR jsonb_typeof(research_outcomes->'_missing_response_fields') = 'object'
            )
        ),
    description     TEXT,
    region          TEXT,          -- discovery region, e.g. 'GA', 'East Coast'
    industry        TEXT,
    hq_state        TEXT,
    ats_provider    TEXT,
    ats_token       TEXT,
    ats_detected_by TEXT,          -- 'careers_page' | 'token_probe' | NULL
    careers_url     TEXT,
    first_seen      TIMESTAMPTZ NOT NULL,
    last_checked    TIMESTAMPTZ,
    status          TEXT NOT NULL DEFAULT 'discovered',
    dq_reason       TEXT
);

CREATE TABLE IF NOT EXISTS discovery_sources (
    domain        TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    provider_name TEXT NOT NULL,
    url           TEXT,
    discovered_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (domain, provider_name)
);

CREATE TABLE IF NOT EXISTS job_postings (
    domain          TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    ats_provider    TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    title           TEXT,
    location        TEXT,
    department      TEXT,
    employment_type TEXT,
    url             TEXT,
    posted_at       TIMESTAMPTZ,    -- from ATS; NULL when provider omits it
    first_seen      TIMESTAMPTZ NOT NULL, -- our own observation; age fallback
    last_seen       TIMESTAMPTZ NOT NULL,
    description     TEXT,
    raw_json        JSONB,
    delivery_fit    TEXT,           -- 'US' | 'LATAM' | 'Pakistan' | NULL (see delivery.py)
    practice_area   TEXT,           -- key from icp.yaml practice_areas
    PRIMARY KEY (domain, ats_provider, external_id)
);

CREATE INDEX IF NOT EXISTS idx_postings_domain ON job_postings(domain);
-- Indexes on the newer columns live in the migration section at the bottom,
-- after the ALTER TABLE statements that add those columns -- on a database
-- created before them, indexing here would fail with "column does not exist".

CREATE TABLE IF NOT EXISTS scores (
    domain        TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    run_id        TEXT NOT NULL,
    score         REAL NOT NULL,
    tier          TEXT NOT NULL,
    dimensions    JSONB NOT NULL,   -- {dim: points}
    explanation   JSONB NOT NULL,   -- [str]
    metrics       JSONB NOT NULL,   -- raw computed metrics
    scored_at     TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (domain, run_id)
);

CREATE TABLE IF NOT EXISTS suppression (
    domain   TEXT PRIMARY KEY REFERENCES companies(domain) ON DELETE CASCADE,
    reason   TEXT,
    added_at TIMESTAMPTZ NOT NULL
);

-- Step 4: LLM qualification layer. One row per (domain, run_id) -- separate
-- from scores so the deterministic score is never mixed with LLM output, and
-- so qualification can be re-run (different model/prompt) without rescoring.
CREATE TABLE IF NOT EXISTS qualifications (
    domain             TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    run_id             TEXT NOT NULL,
    pain_summary       TEXT NOT NULL,
    recommended_angle  TEXT NOT NULL,
    model              TEXT NOT NULL,
    qualified_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (domain, run_id)
);

-- Per-(domain, run_id) qualification attempt ledger -- see migrations/004 for
-- the full rationale. `qualifications` above only ever gets a row on success;
-- this table records every attempt, success or failure, so a failed
-- qualification is queryable and retryable instead of looking identical to
-- "never attempted".
CREATE TABLE IF NOT EXISTS qualification_attempts (
    domain             TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    run_id             TEXT NOT NULL,
    status             TEXT NOT NULL,  -- 'failed' | 'succeeded'
    error_reason       TEXT,           -- classify_error() bucket; NULL when status='succeeded'
    error_detail       TEXT,           -- human-readable exception text for the last attempt
    attempt_count      INT NOT NULL DEFAULT 1,
    last_attempted_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (domain, run_id)
);

-- Saved companies ("saved lists" in the UI). Keyed by domain only, not
-- run_id: a save is a human judgement about the company itself, so it
-- outlives the run that surfaced it and stays valid across re-scores.
-- saved_from_run records which run prompted the save, for provenance.
CREATE TABLE IF NOT EXISTS saved_companies (
    domain        TEXT PRIMARY KEY REFERENCES companies(domain) ON DELETE CASCADE,
    saved_from_run TEXT,
    note          TEXT,
    saved_at      TIMESTAMPTZ NOT NULL
);

-- Contact discovery (Hunter.io). Keyed by domain only, not run_id -- a
-- person's email doesn't change between scoring runs, and Hunter's free tier
-- is a hard 25 searches/MONTH, so a domain is looked up at most once ever
-- unless explicitly forced.
CREATE TABLE IF NOT EXISTS contacts (
    domain        TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    email         TEXT NOT NULL,
    first_name    TEXT,
    last_name     TEXT,
    position      TEXT,
    seniority     TEXT,
    department    TEXT,
    linkedin_url  TEXT,
    confidence    INTEGER,          -- Hunter's 0-100 match confidence
    verification  TEXT,             -- Hunter's email-deliverability status
    target_decision_maker_type TEXT,
    source        TEXT NOT NULL,    -- 'hunter'
    found_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (domain, email)
);


-- ---------------------------------------------------------------------------
-- Upgrade path for databases created before the autonomous-discovery work.
--
-- The CREATE TABLE statements above are all IF NOT EXISTS, so on an existing
-- database they are skipped entirely -- which means columns added later would
-- never appear. These ALTERs close that gap, so this file is safe to run
-- against both a brand-new and an existing database.
--
-- Identical to migrations/001_autonomous_discovery.sql; either one is enough.
-- ---------------------------------------------------------------------------

-- Firmographics researched by the enrichment step.
ALTER TABLE companies ADD COLUMN IF NOT EXISTS revenue     JSONB;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS funding     JSONB;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS classification_evidence JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS research_evidence JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS research_outcomes JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS description TEXT;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS region      TEXT;
-- What the company does, kept separate from company_type (ownership/maturity).
ALTER TABLE companies ADD COLUMN IF NOT EXISTS business_category JSONB;

-- Req classification feeding the CSG Delivery Fit score.
ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS delivery_fit  TEXT;
ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS practice_area TEXT;

-- employee_count: bare integer -> JSONB provenance envelope. Existing scalars
-- are wrapped and marked 'legacy_import'; already-JSONB columns are untouched.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'companies'
          AND column_name = 'employee_count'
          AND data_type <> 'jsonb'
    ) THEN
        ALTER TABLE companies
            ALTER COLUMN employee_count TYPE JSONB
            USING CASE
                WHEN employee_count IS NULL THEN NULL
                ELSE jsonb_build_object(
                    'value', employee_count,
                    'source', 'legacy_import',
                    'method', 'reported',
                    'confidence', 'medium')
            END;
    END IF;
END $$;

-- Durable background-job snapshots and worker leases for Cloud Run.
CREATE TABLE IF NOT EXISTS agent_jobs (
    job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, run_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending', done INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0, current_domain TEXT,
    request_payload JSONB NOT NULL DEFAULT '{}'::jsonb, result JSONB, error TEXT,
    idempotency_key TEXT UNIQUE, worker_id TEXT, lease_until TIMESTAMPTZ,
    quota_blocked_until TIMESTAMPTZ,
    started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_jobs_status ON agent_jobs(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_agent_jobs_run ON agent_jobs(run_id);
CREATE INDEX IF NOT EXISTS idx_agent_jobs_quota_blocked ON agent_jobs(status, quota_blocked_until);

-- Atomic admission for domain-scoped resume jobs (identical to migration 015).
-- One transaction-scoped advisory lock per requested domain (sorted) plus one
-- per Idempotency-Key, so the overlap check and the INSERT cannot interleave:
-- two simultaneous requests can never both queue work over the same company.
CREATE OR REPLACE FUNCTION enqueue_resume_job(
    p_job_id TEXT,
    p_run_id TEXT,
    p_domains TEXT[],
    p_total INTEGER,
    p_idempotency_key TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    existing JSONB;
    conflicting JSONB;
BEGIN
    -- Same key twice (concurrently or not): the first committed row wins.
    IF p_idempotency_key IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('csg:resume-key:' || p_idempotency_key, 0));

        SELECT to_jsonb(j) INTO existing
          FROM public.agent_jobs j
         WHERE j.idempotency_key = p_idempotency_key;
        IF existing IS NOT NULL THEN
            RETURN jsonb_build_object('status', 'existing', 'job', existing);
        END IF;
    END IF;

    -- Sorted acquisition: two requests sharing a domain serialize on it, and
    -- two requests with overlapping-but-different sets cannot deadlock.
    PERFORM pg_advisory_xact_lock(hashtextextended('csg:resume:' || keys.d, 0))
       FROM (SELECT DISTINCT d FROM unnest(p_domains) AS d ORDER BY d) AS keys;

    SELECT jsonb_agg(jsonb_build_object(
               'job_id', j.job_id,
               'status', j.status,
               'domains', COALESCE(j.request_payload->'domains', '[]'::jsonb)))
      INTO conflicting
      FROM public.agent_jobs j
     WHERE j.run_id = p_run_id
       AND j.kind = 'discover'
       AND j.status IN ('pending', 'running', 'quota_blocked')
       AND EXISTS (
           SELECT 1
             FROM jsonb_array_elements_text(COALESCE(j.request_payload->'domains', '[]'::jsonb)) AS d
            WHERE d = ANY (p_domains)
       );
    IF conflicting IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'conflict', 'jobs', conflicting);
    END IF;

    INSERT INTO public.agent_jobs
        (job_id, kind, run_id, status, done, total, request_payload,
         idempotency_key, created_at, updated_at)
    VALUES
        (p_job_id, 'discover', p_run_id, 'pending', 0, p_total,
         jsonb_build_object('run_id', p_run_id, 'domains', to_jsonb(p_domains)),
         p_idempotency_key, NOW(), NOW());

    RETURN jsonb_build_object('status', 'queued', 'job_id', p_job_id);
END;
$$;

REVOKE ALL ON FUNCTION enqueue_resume_job(TEXT, TEXT, TEXT[], INTEGER, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION enqueue_resume_job(TEXT, TEXT, TEXT[], INTEGER, TEXT)
    TO service_role;

CREATE TABLE IF NOT EXISTS agent_job_checkpoints (
    job_id TEXT NOT NULL REFERENCES agent_jobs(job_id) ON DELETE CASCADE,
    checkpoint_key TEXT NOT NULL,
    status TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, checkpoint_key)
);
CREATE INDEX IF NOT EXISTS idx_agent_job_checkpoints_job ON agent_job_checkpoints(job_id);

ALTER TABLE agent_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE agent_jobs FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE agent_jobs TO service_role;
ALTER TABLE agent_job_checkpoints ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE agent_job_checkpoints FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE agent_job_checkpoints TO service_role;

CREATE OR REPLACE FUNCTION save_agent_job_checkpoint(
    p_job_id TEXT,
    p_checkpoint_key TEXT,
    p_worker_id TEXT,
    p_status TEXT,
    p_payload JSONB
) RETURNS BOOLEAN
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
        current_worker TEXT;
        current_status TEXT;
        current_lease TIMESTAMPTZ;
BEGIN
        SELECT worker_id, status, lease_until
            INTO current_worker, current_status, current_lease
            FROM public.agent_jobs
         WHERE job_id = p_job_id
         FOR UPDATE;

        IF current_worker IS DISTINCT FROM p_worker_id
             OR current_status <> 'running'
             OR current_lease IS NULL
             OR current_lease <= NOW() THEN
                RETURN FALSE;
        END IF;

    INSERT INTO public.agent_job_checkpoints (job_id, checkpoint_key, status, worker_id, payload, updated_at)
        VALUES (p_job_id, p_checkpoint_key, p_status, p_worker_id,
                        COALESCE(p_payload, '{}'::jsonb), NOW())
    ON CONFLICT (job_id, checkpoint_key) DO UPDATE
       SET status = EXCLUDED.status,
           worker_id = EXCLUDED.worker_id,
           payload = EXCLUDED.payload,
           updated_at = EXCLUDED.updated_at;
    RETURN TRUE;
END;
$$;

REVOKE ALL ON FUNCTION save_agent_job_checkpoint(TEXT, TEXT, TEXT, TEXT, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION save_agent_job_checkpoint(TEXT, TEXT, TEXT, TEXT, JSONB)
    TO service_role;

-- A run's Top-N advancement selection is write-once (identical to migration 019):
-- the first recorded 'advancement' checkpoint of a run cannot be replaced or changed.
CREATE OR REPLACE FUNCTION guard_advancement_checkpoint()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_run TEXT;
    v_other TEXT;
BEGIN
    IF NEW.checkpoint_key <> 'advancement' THEN
        RETURN NEW;
    END IF;

    IF TG_OP = 'UPDATE' AND OLD.checkpoint_key = 'advancement' THEN
        IF NEW.job_id IS DISTINCT FROM OLD.job_id
           OR NEW.checkpoint_key IS DISTINCT FROM OLD.checkpoint_key
           OR NEW.payload IS DISTINCT FROM OLD.payload THEN
            RAISE EXCEPTION 'the advancement selection of job % is already recorded and cannot be changed', OLD.job_id
                USING ERRCODE = '23505';
        END IF;
        RETURN NEW;   -- an identical retry: the selection is unchanged
    END IF;

    SELECT run_id INTO v_run FROM public.agent_jobs WHERE job_id = NEW.job_id;
    IF v_run IS NULL THEN
        RETURN NEW;   -- not tied to a run: nothing for it to compete with
    END IF;

    -- One writer at a time per run; the others wait, then see the winner below
    -- (a new statement snapshot is taken after the lock is acquired).
    PERFORM pg_advisory_xact_lock(hashtextextended('csg:advancement:' || v_run, 0));

    SELECT c.job_id INTO v_other
      FROM public.agent_job_checkpoints c
      JOIN public.agent_jobs j ON j.job_id = c.job_id
     WHERE j.run_id = v_run
       AND c.checkpoint_key = 'advancement'
       AND c.job_id <> NEW.job_id
     LIMIT 1;
    IF v_other IS NOT NULL THEN
        RAISE EXCEPTION 'run % already has a recorded advancement selection (job %)', v_run, v_other
            USING ERRCODE = '23505';
    END IF;

    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION guard_advancement_checkpoint() FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS trg_guard_advancement_checkpoint ON agent_job_checkpoints;
CREATE TRIGGER trg_guard_advancement_checkpoint
    BEFORE INSERT OR UPDATE ON agent_job_checkpoints
    FOR EACH ROW EXECUTE FUNCTION guard_advancement_checkpoint();

-- ---------------------------------------------------------------------------
-- Company-level ICP targeting and evidence (identical to migration 006).
-- Kept separate from job_postings.delivery_fit: these records describe
-- company segments, company hiring-model openness, and research readiness.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS company_research_assessments (
    assessment_id              TEXT PRIMARY KEY,
    domain                     TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    assessment_version         INTEGER NOT NULL CHECK (assessment_version > 0),
    schema_version             INTEGER NOT NULL DEFAULT 1,
    source_run_id              TEXT,
    readiness_status           TEXT NOT NULL CHECK (readiness_status IN (
                                   'unverified_pipeline', 'contact_enrichment_pending',
                                   'fully_researched', 'rejected')),
    prospecting_disposition    TEXT NOT NULL CHECK (prospecting_disposition IN (
                                   'eligible', 'needs_review', 'excluded_existing_client', 'rejected')),
    rejection_reason           TEXT,
    category_assessments       JSONB NOT NULL DEFAULT '[]'::jsonb,
    hiring_model_assessments   JSONB NOT NULL DEFAULT '[]'::jsonb,
    criteria_assessments       JSONB NOT NULL DEFAULT '[]'::jsonb,
    decision_makers            JSONB NOT NULL DEFAULT '[]'::jsonb,
    assessed_at                TIMESTAMPTZ NOT NULL,
    UNIQUE (domain, assessment_version)
);

CREATE TABLE IF NOT EXISTS company_evidence (
    evidence_id          TEXT NOT NULL,
    assessment_id        TEXT NOT NULL REFERENCES company_research_assessments(assessment_id) ON DELETE CASCADE,
    domain               TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    criterion            TEXT NOT NULL,
    subject              TEXT,
    claim                JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence_status      TEXT NOT NULL CHECK (evidence_status IN ('verified', 'inferred', 'unavailable')),
    confidence           TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    source_name          TEXT,
    source_type          TEXT CHECK (source_type IS NULL OR source_type IN (
                            'official_company', 'official_job_board', 'linkedin', 'third_party', 'aggregator', 'other')),
    source_url           TEXT,
    source_published_at  TIMESTAMPTZ,
    retrieved_at         TIMESTAMPTZ,
    excerpt              TEXT,
    conflict_group       TEXT,
    unavailable_reason   TEXT,
    CHECK (
        (evidence_status = 'unavailable' AND unavailable_reason IS NOT NULL)
        OR
        (evidence_status <> 'unavailable' AND source_name IS NOT NULL
         AND source_type IS NOT NULL AND source_url IS NOT NULL)
    ),
    PRIMARY KEY (assessment_id, evidence_id)
);

CREATE INDEX IF NOT EXISTS idx_research_assessments_domain_version
    ON company_research_assessments(domain, assessment_version DESC);
CREATE INDEX IF NOT EXISTS idx_company_evidence_assessment
    ON company_evidence(assessment_id);
CREATE INDEX IF NOT EXISTS idx_company_evidence_domain_criterion
    ON company_evidence(domain, criterion);

-- Indexes last, after every column they reference is guaranteed to exist.
CREATE INDEX IF NOT EXISTS idx_companies_region ON companies(region);
CREATE INDEX IF NOT EXISTS idx_scores_run       ON scores(run_id);

-- API usage/quota tracking (Settings > Usage tab). One row per outbound call
-- to Gemini, Groq, or Tavily -- written best-effort by usage_tracker.py,
-- which never raises into the calling research/qualify/discovery code, so a
-- failure to log a row can never break or slow down an actual run. Not an
-- FK into anything: it must keep recording even for calls made outside any
-- run_id (e.g. a resumed/ad-hoc enrichment) and must survive a run being
-- deleted, since usage history is a cost/ops record, not research output.
CREATE TABLE IF NOT EXISTS api_usage (
    id            BIGSERIAL PRIMARY KEY,
    provider      TEXT NOT NULL,       -- 'gemini' | 'groq' | 'tavily' | 'hunter'
    call_kind     TEXT NOT NULL,       -- e.g. 'discovery_search', 'enrich_firmographics', 'qualify', 'groq_parse', 'tavily_search'
    run_id        TEXT,                -- best-effort context; NULL when not run-scoped
    domain        TEXT,                -- best-effort context; the company this call was for, if any
    success       BOOLEAN NOT NULL,
    status_code   INTEGER,             -- HTTP/API status when known (e.g. 429, 500)
    error_kind    TEXT,                -- short classification: 'quota_exhausted' | 'rate_limited' | 'connection_error' | 'parse_error' | 'other'
    worker_version TEXT,
    error_details JSONB,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    latency_ms    INTEGER,
    prompt_tokens     INTEGER,         -- Gemini/Groq only; NULL for Tavily (search API, no token usage)
    completion_tokens INTEGER,
    total_tokens      INTEGER,
    created_at    TIMESTAMPTZ NOT NULL,
    -- AI usage & token monitoring (migration 020; all nullable, measured where
    -- the provider reports them, NULL = unavailable, never fabricated 0).
    agent              TEXT,            -- 'research' | 'outreach'
    model              TEXT,            -- requested model id, e.g. 'gemini-3.8-flash'
    response_model     TEXT,            -- model/version Gemini echoed back
    stage              TEXT,            -- finer than call_kind (e.g. 'enrich_market')
    campaign_id        TEXT,            -- Outreach campaign, when applicable
    request_id         TEXT,            -- groups a logical call with its retries/repairs
    attempt_no         INTEGER,         -- 1 = first try, 2+ = retry/repair/redraft
    thinking_tokens    INTEGER,         -- thoughts_token_count (billed at output rate)
    cached_tokens      INTEGER,         -- cached_content_token_count (subset of prompt)
    tool_tokens        INTEGER,         -- tool_use_prompt_token_count (additive input)
    grounding_requests INTEGER,         -- Google Search requests (web_search_queries)
    prompt_chars       INTEGER,
    prompt_words       INTEGER,
    response_chars     INTEGER,
    response_words     INTEGER,
    est_input_tokens   INTEGER,         -- chars/4 heuristic (ESTIMATE)
    est_cost_usd       NUMERIC(12,6),   -- from config/pricing.yaml (ESTIMATE)
    pricing_version    TEXT             -- which price list produced est_cost_usd
);

CREATE INDEX IF NOT EXISTS idx_api_usage_provider_time ON api_usage(provider, created_at);
CREATE INDEX IF NOT EXISTS idx_api_usage_created_at    ON api_usage(created_at);
CREATE INDEX IF NOT EXISTS idx_api_usage_agent_stage_time ON api_usage(agent, stage, created_at);

CREATE TABLE IF NOT EXISTS research_diagnostic_events (
    event_id BIGSERIAL PRIMARY KEY,
    event TEXT NOT NULL,
    run_id TEXT,
    job_id TEXT,
    worker_id TEXT,
    worker_version TEXT NOT NULL,
    provider TEXT,
    call_kind TEXT,
    domain TEXT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_diagnostic_events_time
    ON research_diagnostic_events(created_at);
CREATE INDEX IF NOT EXISTS idx_research_diagnostic_events_run
    ON research_diagnostic_events(run_id, created_at);
ALTER TABLE research_diagnostic_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE research_diagnostic_events FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE research_diagnostic_events TO service_role;

-- Cross-worker adaptive Gemini admission state. Request work remains in
-- agent_jobs; this singleton only coordinates pacing, quota pauses and metrics.
CREATE TABLE IF NOT EXISTS gemini_scheduler_state (
    scheduler_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (scheduler_id = 1),
    current_rpm DOUBLE PRECISION NOT NULL DEFAULT 2.0,
    next_slot_at TIMESTAMPTZ,
    blocked_until TIMESTAMPTZ,
    blocked_reason TEXT,
    successful_calls BIGINT NOT NULL DEFAULT 0,
    rate_limited_calls BIGINT NOT NULL DEFAULT 0,
    quota_blocked_jobs BIGINT NOT NULL DEFAULT 0,
    retry_count BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO gemini_scheduler_state (scheduler_id) VALUES (1) ON CONFLICT DO NOTHING;
ALTER TABLE gemini_scheduler_state ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE gemini_scheduler_state FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE gemini_scheduler_state TO service_role;

CREATE OR REPLACE FUNCTION reserve_gemini_request_slot()
RETURNS TABLE(wait_seconds DOUBLE PRECISION, current_rpm DOUBLE PRECISION,
              queue_depth BIGINT, blocked_reason TEXT)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    state gemini_scheduler_state%ROWTYPE;
    slot_time TIMESTAMPTZ;
BEGIN
    INSERT INTO public.gemini_scheduler_state (scheduler_id) VALUES (1) ON CONFLICT DO NOTHING;
    SELECT * INTO state FROM public.gemini_scheduler_state WHERE scheduler_id = 1 FOR UPDATE;
    IF state.blocked_reason IS NOT NULL AND
       (state.blocked_until IS NULL OR state.blocked_until > NOW()) THEN
        RETURN QUERY SELECT
            (CASE WHEN state.blocked_until IS NULL THEN -1.0
                  ELSE EXTRACT(EPOCH FROM state.blocked_until - NOW()) END)::DOUBLE PRECISION,
            state.current_rpm,
            (SELECT COUNT(*) FROM public.agent_jobs WHERE status IN ('pending', 'running', 'quota_blocked')),
            state.blocked_reason;
        RETURN;
    END IF;
    IF state.blocked_until IS NOT NULL AND state.blocked_until <= NOW() THEN
        UPDATE public.gemini_scheduler_state
           SET blocked_until = NULL, blocked_reason = NULL, updated_at = NOW()
         WHERE scheduler_id = 1;
    END IF;
    slot_time := GREATEST(COALESCE(state.next_slot_at, NOW()), NOW());
     UPDATE public.gemini_scheduler_state AS scheduler
         SET next_slot_at = slot_time + make_interval(secs => 60.0 / GREATEST(scheduler.current_rpm, 0.1)),
           updated_at = NOW()
     WHERE scheduler_id = 1;
    RETURN QUERY SELECT
        GREATEST(0.0, EXTRACT(EPOCH FROM slot_time - NOW()))::DOUBLE PRECISION,
        state.current_rpm,
        (SELECT COUNT(*) FROM public.agent_jobs WHERE status IN ('pending', 'running', 'quota_blocked')),
        NULL::TEXT;
END;
$$;

-- Drop the pre-016 4-argument overload so re-running this file on an
-- existing project doesn't leave two record_gemini_request_result
-- functions coexisting (the old one with no RPM ceiling enforcement).
DROP FUNCTION IF EXISTS record_gemini_request_result(BOOLEAN, TEXT, DOUBLE PRECISION, BIGINT);

CREATE OR REPLACE FUNCTION record_gemini_request_result(
    p_success BOOLEAN, p_classification TEXT DEFAULT NULL,
    p_retry_after_seconds DOUBLE PRECISION DEFAULT NULL, p_total_tokens BIGINT DEFAULT NULL,
    p_max_rpm DOUBLE PRECISION DEFAULT 20.0
) RETURNS TABLE(current_rpm DOUBLE PRECISION, queue_depth BIGINT)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    INSERT INTO public.gemini_scheduler_state (scheduler_id) VALUES (1) ON CONFLICT DO NOTHING;
    IF p_success THEN
        UPDATE public.gemini_scheduler_state AS scheduler
           SET current_rpm = LEAST(
                   GREATEST(p_max_rpm, 0.1),
                   scheduler.current_rpm + 0.05
               ),
               successful_calls = scheduler.successful_calls + 1,
               total_tokens = scheduler.total_tokens + COALESCE(p_total_tokens, 0),
               updated_at = NOW()
         WHERE scheduler_id = 1;
    ELSE
        UPDATE public.gemini_scheduler_state AS scheduler
           SET current_rpm = CASE WHEN p_classification IN ('rpm', 'tpm', 'temporary_capacity')
                                  THEN GREATEST(0.1, scheduler.current_rpm / 2.0) ELSE scheduler.current_rpm END,
               rate_limited_calls = scheduler.rate_limited_calls +
                   CASE WHEN p_classification IN ('rpm', 'tpm', 'temporary_capacity') THEN 1 ELSE 0 END,
               quota_blocked_jobs = scheduler.quota_blocked_jobs +
                   CASE WHEN p_classification IN ('daily_quota', 'monthly_quota') THEN 1 ELSE 0 END,
               retry_count = scheduler.retry_count + 1,
               blocked_until = CASE
                   WHEN p_classification IN ('daily_quota', 'monthly_quota') AND p_retry_after_seconds IS NULL THEN NULL
                   WHEN p_classification IN ('daily_quota', 'monthly_quota') THEN
                       NOW() + make_interval(secs => GREATEST(0.0, p_retry_after_seconds))
                   WHEN p_classification IN ('rpm', 'tpm', 'temporary_capacity') THEN
                       NOW() + make_interval(secs => GREATEST(2.0, COALESCE(p_retry_after_seconds, 2.0)))
                   ELSE scheduler.blocked_until END,
               blocked_reason = CASE
                   WHEN p_classification IN ('rpm', 'tpm', 'temporary_capacity', 'daily_quota', 'monthly_quota')
                   THEN p_classification ELSE blocked_reason END,
               updated_at = NOW()
         WHERE scheduler_id = 1;
    END IF;
        RETURN QUERY SELECT state.current_rpm,
        (SELECT COUNT(*) FROM public.agent_jobs WHERE status IN ('pending', 'running', 'quota_blocked'))
            FROM public.gemini_scheduler_state AS state WHERE scheduler_id = 1;
END;
$$;

CREATE OR REPLACE FUNCTION resume_gemini_quota()
RETURNS TABLE(status TEXT, current_rpm DOUBLE PRECISION)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
        UPDATE public.gemini_scheduler_state AS scheduler
       SET blocked_until = NULL, blocked_reason = NULL,
                     current_rpm = GREATEST(0.1, scheduler.current_rpm / 2.0), updated_at = NOW()
     WHERE scheduler_id = 1;
        RETURN QUERY SELECT 'resumed'::TEXT, scheduler.current_rpm
            FROM public.gemini_scheduler_state AS scheduler WHERE scheduler_id = 1;
END;
$$;

REVOKE ALL ON FUNCTION reserve_gemini_request_slot() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION record_gemini_request_result(BOOLEAN, TEXT, DOUBLE PRECISION, BIGINT, DOUBLE PRECISION)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION resume_gemini_quota() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION reserve_gemini_request_slot() TO service_role;
GRANT EXECUTE ON FUNCTION record_gemini_request_result(BOOLEAN, TEXT, DOUBLE PRECISION, BIGINT, DOUBLE PRECISION)
    TO service_role;
GRANT EXECUTE ON FUNCTION resume_gemini_quota() TO service_role;

-- ---------------------------------------------------------------------------
-- Multi-level job discovery fallback (see jobs_discovery.py). "No ATS
-- detected" must never be indistinguishable from "confirmed zero jobs" --
-- these columns are how that distinction is stored. Identical to
-- migrations/003_job_discovery_fallback.sql; either one is enough.
-- ---------------------------------------------------------------------------
ALTER TABLE companies ADD COLUMN IF NOT EXISTS job_discovery_method TEXT;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS job_source TEXT;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS hiring_signal TEXT;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS job_discovery_notes TEXT;
ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'ats';

-- ---------------------------------------------------------------------------
-- Global company de-duplication (identical to migrations/005_company_dedup.sql)
-- ---------------------------------------------------------------------------
-- Companies matched (not created) by a later research run. Lets a run list a
-- company it found that already exists, without inserting it again, scoring
-- it again, or handing it to Outreach as a new prospect/campaign. See
-- csg/dedupe.py and discover.run_discovery. ON DELETE CASCADE: if the company
-- is deleted, its match rows go with it (so it can be rediscovered as new).
CREATE TABLE IF NOT EXISTS run_company_matches (
    run_id     TEXT NOT NULL,
    domain     TEXT NOT NULL REFERENCES companies(domain) ON DELETE CASCADE,
    matched_by TEXT NOT NULL,          -- 'domain' | 'name'
    matched_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (run_id, domain)
);
CREATE INDEX IF NOT EXISTS idx_run_matches_domain ON run_company_matches(domain);

-- New writes must use the canonical bare-host form (see dedupe.normalize_domain).
-- NOT VALID: enforced for new/updated rows only, so any legacy row that does
-- not comply is left untouched instead of failing this statement.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'companies_domain_normalized') THEN
        ALTER TABLE companies ADD CONSTRAINT companies_domain_normalized
            CHECK (domain = lower(domain) AND domain !~ '^www\.' AND domain !~ '[/:\s]') NOT VALID;
    END IF;
END $$;

-- 017: append-only research snapshots and score lineage.
--
-- Applied to production by the project owner (reported 2026-12-05). Do not
-- re-run it there. Compare an applied database with this file using
-- docs/research_snapshots/verify_017_readonly.sql.
--
-- Why: the `companies` row holds only the latest research, a later pass
-- silently replaces what a run produced, `scores` is upserted on
-- (domain, run_id), and db.delete_run cascades from companies into postings,
-- assessments and evidence. None of that can answer "which facts and which
-- jobs produced this score?".
--
-- Scope of impact: new tables, functions and triggers only. No existing table,
-- column, index, constraint or row is altered. record_research_score() writes
-- the `scores` row it records, exactly as db.save_score does today.
--
-- Deliberately NO foreign keys to companies, runs, agent_jobs or assessments:
-- history must survive db.delete_run and must be recordable before the runs
-- row exists (pipeline.run creates it after research).
--
-- Rollback (loses recorded history):
--   DROP FUNCTION record_research_snapshot(JSONB, JSONB, JSONB);
--   DROP FUNCTION record_research_score(JSONB, TEXT[]);
--   DROP FUNCTION purge_research_history(TEXT, TEXT, BOOLEAN);
--   DROP TABLE research_score_inputs, research_score_records, research_scoring_configs,
--       research_snapshot_associations, research_snapshot_postings,
--       research_posting_versions, research_snapshots, research_history_purges;
--   DROP FUNCTION csg_forbid_history_change();
-- The application treats missing functions as "snapshots unavailable", so code
-- and schema can be applied or rolled back in either order.

BEGIN;

-- ---------------------------------------------------------------------------
-- One distinct research state of one company.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS research_snapshots (
    snapshot_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    domain                 TEXT NOT NULL,
    snapshot_seq           INTEGER NOT NULL CHECK (snapshot_seq > 0),
    content_sha256         TEXT NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    payload_schema_version INTEGER NOT NULL DEFAULT 1 CHECK (payload_schema_version > 0),
    -- Research facts: firmographics with provenance, research_outcomes,
    -- research_evidence, classification_evidence, ATS and hiring fields.
    -- Pipeline outcomes (status, dq_reason) belong to score records instead.
    company                JSONB NOT NULL,
    source_urls            TEXT[] NOT NULL DEFAULT '{}',
    research_status        TEXT,
    research_finished_at   TIMESTAMPTZ,
    -- Copy of the assessment and its evidence as of capture (contact email
    -- addresses removed by the application).
    assessment_id          TEXT,
    assessment             JSONB,
    posting_count          INTEGER NOT NULL CHECK (posting_count >= 0),
    captured_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    capture_code_version   TEXT NOT NULL,
    UNIQUE (domain, snapshot_seq)
);
CREATE INDEX IF NOT EXISTS idx_research_snapshots_domain_hash
    ON research_snapshots (domain, content_sha256);
CREATE INDEX IF NOT EXISTS idx_research_snapshots_captured
    ON research_snapshots (captured_at);
CREATE INDEX IF NOT EXISTS idx_research_snapshots_sources
    ON research_snapshots USING GIN (source_urls);

-- ---------------------------------------------------------------------------
-- Content-addressed posting versions: an unchanged posting is stored once.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS research_posting_versions (
    posting_version_id TEXT PRIMARY KEY CHECK (posting_version_id ~ '^[0-9a-f]{64}$'),
    domain             TEXT NOT NULL,
    source             TEXT NOT NULL,
    ats_provider       TEXT,
    external_id        TEXT NOT NULL,
    title              TEXT,
    department         TEXT,
    location           TEXT,
    employment_type    TEXT,
    url                TEXT,
    posted_at          TIMESTAMPTZ,
    description        TEXT,
    -- Only the raw listing-state fields posting_validation reads
    -- (status, isActive, validThrough, ...), not the whole provider payload.
    listing_state      JSONB NOT NULL DEFAULT '{}'::jsonb,
    recorded_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_research_posting_versions_posting
    ON research_posting_versions (domain, source, external_id);

CREATE TABLE IF NOT EXISTS research_snapshot_postings (
    snapshot_id        UUID NOT NULL REFERENCES research_snapshots (snapshot_id),
    posting_version_id TEXT NOT NULL REFERENCES research_posting_versions (posting_version_id),
    first_seen         TIMESTAMPTZ,
    last_seen          TIMESTAMPTZ,
    validation         JSONB NOT NULL DEFAULT '{}'::jsonb,
    practice_area      TEXT,
    practice_areas     TEXT[] NOT NULL DEFAULT '{}',
    delivery_fit       TEXT,
    -- Result of the production current-posting rule at capture time.
    current_validated  BOOLEAN NOT NULL,
    PRIMARY KEY (snapshot_id, posting_version_id)
);
CREATE INDEX IF NOT EXISTS idx_research_snapshot_postings_version
    ON research_snapshot_postings (posting_version_id);

-- ---------------------------------------------------------------------------
-- Which runs and jobs produced or used a snapshot.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS research_snapshot_associations (
    association_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id    UUID NOT NULL REFERENCES research_snapshots (snapshot_id),
    domain         TEXT NOT NULL,
    reason         TEXT NOT NULL CHECK (reason IN
                       ('pre_overwrite', 'research', 'scoring', 'rescore', 'backfill')),
    run_id         TEXT,
    job_id         TEXT,
    code_version   TEXT NOT NULL,
    associated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Makes a retried capture a no-op.
CREATE UNIQUE INDEX IF NOT EXISTS uq_research_snapshot_associations
    ON research_snapshot_associations
       (snapshot_id, reason, COALESCE(run_id, ''), COALESCE(job_id, ''));
CREATE INDEX IF NOT EXISTS idx_research_snapshot_associations_run
    ON research_snapshot_associations (run_id, domain);
CREATE INDEX IF NOT EXISTS idx_research_snapshot_associations_job
    ON research_snapshot_associations (job_id) WHERE job_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Append-only score ledger: every score computation and its exact inputs.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS research_scoring_configs (
    config_sha256 TEXT PRIMARY KEY CHECK (config_sha256 ~ '^[0-9a-f]{64}$'),
    config        JSONB NOT NULL,
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS research_score_records (
    score_record_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    domain                TEXT NOT NULL,
    score_run_id          TEXT NOT NULL,            -- scores.run_id
    kind                  TEXT NOT NULL CHECK (kind IN
                              ('discovery', 'resume', 'rescore', 'preserved_prior')),
    snapshot_id           UUID REFERENCES research_snapshots (snapshot_id),
    -- Rescores: the score this one refreshes (never modified by the rescore).
    baseline_run_id       TEXT,
    baseline_record_id    UUID REFERENCES research_score_records (score_record_id),
    job_id                TEXT,
    as_of                 TIMESTAMPTZ,              -- the `now` passed to scoring
    scoring_config_sha256 TEXT REFERENCES research_scoring_configs (config_sha256),
    code_version          TEXT NOT NULL,
    score                 REAL NOT NULL,
    tier                  TEXT NOT NULL,
    disqualified          BOOLEAN,
    dq_reason             TEXT,
    dimensions            JSONB NOT NULL,
    explanation           JSONB NOT NULL,
    metrics               JSONB NOT NULL,
    scored_at             TIMESTAMPTZ NOT NULL,     -- equals scores.scored_at
    recorded_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (score_record_id, snapshot_id),
    -- Only a copy of a pre-lineage score may lack lineage.
    CHECK (
        (kind = 'preserved_prior' AND snapshot_id IS NULL)
        OR
        (kind <> 'preserved_prior' AND snapshot_id IS NOT NULL
         AND as_of IS NOT NULL AND scoring_config_sha256 IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_research_score_records_score
    ON research_score_records (domain, score_run_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_research_score_records_run
    ON research_score_records (score_run_id);
CREATE INDEX IF NOT EXISTS idx_research_score_records_snapshot
    ON research_score_records (snapshot_id);

-- The posting versions actually passed to scoring. The composite keys force
-- them to belong to the very snapshot the score record names.
CREATE TABLE IF NOT EXISTS research_score_inputs (
    score_record_id    UUID NOT NULL,
    snapshot_id        UUID NOT NULL,
    posting_version_id TEXT NOT NULL,
    PRIMARY KEY (score_record_id, posting_version_id),
    FOREIGN KEY (score_record_id, snapshot_id)
        REFERENCES research_score_records (score_record_id, snapshot_id),
    FOREIGN KEY (snapshot_id, posting_version_id)
        REFERENCES research_snapshot_postings (snapshot_id, posting_version_id)
);
CREATE INDEX IF NOT EXISTS idx_research_score_inputs_posting
    ON research_score_inputs (snapshot_id, posting_version_id);

CREATE TABLE IF NOT EXISTS research_history_purges (
    purge_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    domain    TEXT NOT NULL,
    reason    TEXT NOT NULL,
    counts    JSONB NOT NULL,
    purged_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- Append-only enforcement.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION csg_forbid_history_change() RETURNS TRIGGER
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('csg.history_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'research history is append-only: % on % is not allowed', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END;
$$;

DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'research_snapshots', 'research_posting_versions', 'research_snapshot_postings',
        'research_snapshot_associations', 'research_scoring_configs',
        'research_score_records', 'research_score_inputs', 'research_history_purges'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON public.%I', t || '_append_only', t);
        EXECUTE format(
            'CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON public.%I '
            'FOR EACH ROW EXECUTE FUNCTION public.csg_forbid_history_change()',
            t || '_append_only', t);
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON public.%I', t || '_no_truncate', t);
        EXECUTE format(
            'CREATE TRIGGER %I BEFORE TRUNCATE ON public.%I '
            'FOR EACH STATEMENT EXECUTE FUNCTION public.csg_forbid_history_change()',
            t || '_no_truncate', t);
        -- The service role may read; it writes only through the functions below.
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated, service_role', t);
        EXECUTE format('GRANT SELECT ON TABLE public.%I TO service_role', t);
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- Atomic snapshot capture. PostgREST has no multi-request transaction.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION record_research_snapshot(
    p_snapshot JSONB,
    p_postings JSONB,
    p_association JSONB
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_domain      TEXT := p_snapshot->>'domain';
    v_hash        TEXT := p_snapshot->>'content_sha256';
    v_latest_id   UUID;
    v_latest_seq  INTEGER;
    v_latest_hash TEXT;
    v_id          UUID;
    v_seq         INTEGER;
    v_reused      BOOLEAN := FALSE;
BEGIN
    IF v_domain IS NULL OR v_hash IS NULL OR p_association->>'reason' IS NULL THEN
        RAISE EXCEPTION 'snapshot requires domain, content_sha256 and an association reason';
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended('csg:snapshot:' || v_domain, 0));

    SELECT s.snapshot_id, s.snapshot_seq, s.content_sha256
      INTO v_latest_id, v_latest_seq, v_latest_hash
      FROM public.research_snapshots s
     WHERE s.domain = v_domain
     ORDER BY s.snapshot_seq DESC
     LIMIT 1;

    IF v_latest_hash = v_hash THEN
        -- Nothing changed since the latest state: record only the association.
        v_id := v_latest_id;
        v_seq := v_latest_seq;
        v_reused := TRUE;
    ELSE
        v_seq := COALESCE(v_latest_seq, 0) + 1;
        INSERT INTO public.research_snapshots (
            domain, snapshot_seq, content_sha256, payload_schema_version, company,
            source_urls, research_status, research_finished_at, assessment_id,
            assessment, posting_count, capture_code_version)
        VALUES (
            v_domain, v_seq, v_hash,
            COALESCE((p_snapshot->>'payload_schema_version')::INTEGER, 1),
            p_snapshot->'company',
            ARRAY(SELECT jsonb_array_elements_text(COALESCE(p_snapshot->'source_urls', '[]'::jsonb))),
            p_snapshot->>'research_status',
            (p_snapshot->>'research_finished_at')::TIMESTAMPTZ,
            p_snapshot->>'assessment_id',
            NULLIF(p_snapshot->'assessment', 'null'::jsonb),
            jsonb_array_length(COALESCE(p_postings, '[]'::jsonb)),
            p_association->>'code_version')
        RETURNING snapshot_id INTO v_id;

        INSERT INTO public.research_posting_versions (
            posting_version_id, domain, source, ats_provider, external_id, title,
            department, location, employment_type, url, posted_at, description, listing_state)
        SELECT p.posting_version_id, v_domain, p.source, p.ats_provider, p.external_id, p.title,
               p.department, p.location, p.employment_type, p.url, p.posted_at, p.description,
               COALESCE(p.listing_state, '{}'::jsonb)
          FROM jsonb_to_recordset(COALESCE(p_postings, '[]'::jsonb)) AS p(
               posting_version_id TEXT, source TEXT, ats_provider TEXT, external_id TEXT,
               title TEXT, department TEXT, location TEXT, employment_type TEXT, url TEXT,
               posted_at TIMESTAMPTZ, description TEXT, listing_state JSONB)
        ON CONFLICT (posting_version_id) DO NOTHING;

        INSERT INTO public.research_snapshot_postings (
            snapshot_id, posting_version_id, first_seen, last_seen, validation,
            practice_area, practice_areas, delivery_fit, current_validated)
        SELECT v_id, p.posting_version_id, p.first_seen, p.last_seen,
               COALESCE(p.validation, '{}'::jsonb), p.practice_area,
               COALESCE(p.practice_areas, '{}'), p.delivery_fit, p.current_validated
          FROM jsonb_to_recordset(COALESCE(p_postings, '[]'::jsonb)) AS p(
               posting_version_id TEXT, first_seen TIMESTAMPTZ, last_seen TIMESTAMPTZ,
               validation JSONB, practice_area TEXT, practice_areas TEXT[],
               delivery_fit TEXT, current_validated BOOLEAN);
    END IF;

    INSERT INTO public.research_snapshot_associations (
        snapshot_id, domain, reason, run_id, job_id, code_version)
    VALUES (
        v_id, v_domain, p_association->>'reason', p_association->>'run_id',
        p_association->>'job_id', p_association->>'code_version')
    ON CONFLICT DO NOTHING;

    RETURN jsonb_build_object('snapshot_id', v_id, 'snapshot_seq', v_seq, 'reused', v_reused);
END;
$$;

-- ---------------------------------------------------------------------------
-- Atomic score write with lineage. Replaces db.save_score when available.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION record_research_score(
    p_record JSONB,
    p_posting_version_ids TEXT[]
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_domain    TEXT := p_record->>'domain';
    v_run       TEXT := p_record->>'score_run_id';
    v_snapshot  UUID := (p_record->>'snapshot_id')::UUID;
    v_scored_at TIMESTAMPTZ := COALESCE((p_record->>'scored_at')::TIMESTAMPTZ, NOW());
    v_id        UUID;
BEGIN
    IF v_domain IS NULL OR v_run IS NULL OR v_snapshot IS NULL THEN
        RAISE EXCEPTION 'score record requires domain, score_run_id and snapshot_id';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.research_snapshots s
                    WHERE s.snapshot_id = v_snapshot AND s.domain = v_domain) THEN
        RAISE EXCEPTION 'snapshot % does not belong to %', v_snapshot, v_domain;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended('csg:score:' || v_domain || '|' || v_run, 0));

    -- Never overwrite a score nobody has recorded: copy it first.
    INSERT INTO public.research_score_records (
        domain, score_run_id, kind, code_version, score, tier, dimensions,
        explanation, metrics, scored_at)
    SELECT s.domain, s.run_id, 'preserved_prior', 'unknown', s.score, s.tier, s.dimensions,
           s.explanation, s.metrics, s.scored_at
      FROM public.scores s
     WHERE s.domain = v_domain AND s.run_id = v_run
       AND NOT EXISTS (
           SELECT 1 FROM public.research_score_records r
            WHERE r.domain = s.domain AND r.score_run_id = s.run_id
              AND r.scored_at = s.scored_at);

    INSERT INTO public.research_scoring_configs (config_sha256, config)
    VALUES (p_record->>'scoring_config_sha256', p_record->'scoring_config')
    ON CONFLICT (config_sha256) DO NOTHING;

    INSERT INTO public.research_score_records (
        domain, score_run_id, kind, snapshot_id, baseline_run_id, baseline_record_id,
        job_id, as_of, scoring_config_sha256, code_version, score, tier, disqualified,
        dq_reason, dimensions, explanation, metrics, scored_at)
    VALUES (
        v_domain, v_run, p_record->>'kind', v_snapshot, p_record->>'baseline_run_id',
        (SELECT r.score_record_id FROM public.research_score_records r
          WHERE r.domain = v_domain AND r.score_run_id = p_record->>'baseline_run_id'
          ORDER BY r.scored_at DESC LIMIT 1),
        p_record->>'job_id', (p_record->>'as_of')::TIMESTAMPTZ,
        p_record->>'scoring_config_sha256', p_record->>'code_version',
        (p_record->>'score')::REAL, p_record->>'tier', (p_record->>'disqualified')::BOOLEAN,
        p_record->>'dq_reason', p_record->'dimensions', p_record->'explanation',
        p_record->'metrics', v_scored_at)
    RETURNING score_record_id INTO v_id;

    INSERT INTO public.research_score_inputs (score_record_id, snapshot_id, posting_version_id)
    SELECT DISTINCT v_id, v_snapshot, ids.posting_version_id
      FROM unnest(COALESCE(p_posting_version_ids, '{}')) AS ids(posting_version_id);

    INSERT INTO public.scores (
        domain, run_id, score, tier, dimensions, explanation, metrics, scored_at)
    VALUES (
        v_domain, v_run, (p_record->>'score')::REAL, p_record->>'tier', p_record->'dimensions',
        p_record->'explanation', p_record->'metrics', v_scored_at)
    ON CONFLICT (domain, run_id) DO UPDATE SET
        score = EXCLUDED.score, tier = EXCLUDED.tier, dimensions = EXCLUDED.dimensions,
        explanation = EXCLUDED.explanation, metrics = EXCLUDED.metrics,
        scored_at = EXCLUDED.scored_at;

    RETURN jsonb_build_object('score_record_id', v_id);
END;
$$;

-- ---------------------------------------------------------------------------
-- Deliberate erasure of one company's history (owner-run, never the app).
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION purge_research_history(
    p_domain TEXT,
    p_reason TEXT,
    p_confirm BOOLEAN DEFAULT FALSE
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_counts JSONB;
BEGIN
    IF COALESCE(p_domain, '') = '' OR COALESCE(p_reason, '') = '' THEN
        RAISE EXCEPTION 'purge requires a domain and a reason';
    END IF;

    SELECT jsonb_build_object(
        'snapshots', (SELECT COUNT(*) FROM public.research_snapshots WHERE domain = p_domain),
        'posting_versions', (SELECT COUNT(*) FROM public.research_posting_versions WHERE domain = p_domain),
        'score_records', (SELECT COUNT(*) FROM public.research_score_records WHERE domain = p_domain))
      INTO v_counts;

    IF NOT p_confirm THEN
        RETURN jsonb_build_object('dry_run', TRUE, 'counts', v_counts);
    END IF;

    PERFORM set_config('csg.history_purge', 'on', TRUE);

    DELETE FROM public.research_score_inputs i
     USING public.research_score_records r
     WHERE i.score_record_id = r.score_record_id AND r.domain = p_domain;
    DELETE FROM public.research_score_records WHERE domain = p_domain;
    DELETE FROM public.research_snapshot_postings sp
     USING public.research_snapshots s
     WHERE sp.snapshot_id = s.snapshot_id AND s.domain = p_domain;
    DELETE FROM public.research_snapshot_associations WHERE domain = p_domain;
    DELETE FROM public.research_snapshots WHERE domain = p_domain;
    DELETE FROM public.research_posting_versions WHERE domain = p_domain;

    PERFORM set_config('csg.history_purge', 'off', TRUE);

    INSERT INTO public.research_history_purges (domain, reason, counts)
    VALUES (p_domain, p_reason, v_counts);

    RETURN jsonb_build_object('dry_run', FALSE, 'counts', v_counts);
END;
$$;

REVOKE ALL ON FUNCTION csg_forbid_history_change() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION record_research_snapshot(JSONB, JSONB, JSONB) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION record_research_snapshot(JSONB, JSONB, JSONB) TO service_role;
REVOKE ALL ON FUNCTION record_research_score(JSONB, TEXT[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION record_research_score(JSONB, TEXT[]) TO service_role;
REVOKE ALL ON FUNCTION purge_research_history(TEXT, TEXT, BOOLEAN)
    FROM PUBLIC, anon, authenticated, service_role;

COMMIT;

-- 018: protect research history.
--
-- Applied to production by the project owner (reported 2026-12-05). Do not
-- re-run it there. Whether production matches is checked with
-- docs/research_snapshots/verify_017_018_readonly.sql.
--
-- 1. Privileges. In production, purge_research_history() is visible to
--    service_role through PostgREST, which 017 intends to revoke. This
--    re-asserts 017's privileges. It is idempotent.
-- 2. Scores written before 017 are not in the ledger, so deleting their run
--    (or their company) destroys them, and re-scoring by older code replaces
--    them. A trigger on `scores` copies such a row into the ledger first.
--
-- Impact on existing objects: one trigger on `scores`. No row or column is
-- changed. If the copy fails, the UPDATE or DELETE fails with it.
--
-- Rollback:
--   DROP TRIGGER scores_preserve_history ON scores;
--   DROP FUNCTION csg_preserve_score();

BEGIN;

REVOKE ALL ON FUNCTION public.purge_research_history(TEXT, TEXT, BOOLEAN)
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.record_research_snapshot(JSONB, JSONB, JSONB) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_research_snapshot(JSONB, JSONB, JSONB) TO service_role;
REVOKE ALL ON FUNCTION public.record_research_score(JSONB, TEXT[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_research_score(JSONB, TEXT[]) TO service_role;
REVOKE ALL ON FUNCTION public.csg_forbid_history_change() FROM PUBLIC, anon, authenticated;

DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'research_snapshots', 'research_posting_versions', 'research_snapshot_postings',
        'research_snapshot_associations', 'research_scoring_configs',
        'research_score_records', 'research_score_inputs', 'research_history_purges'
    ] LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated, service_role', t);
        EXECUTE format('GRANT SELECT ON TABLE public.%I TO service_role', t);
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION csg_preserve_score() RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW IS NOT DISTINCT FROM OLD THEN
            RETURN NEW;
        END IF;
    END IF;

    INSERT INTO public.research_score_records (
        domain, score_run_id, kind, code_version, score, tier, dimensions,
        explanation, metrics, scored_at)
    SELECT OLD.domain, OLD.run_id, 'preserved_prior', 'unknown', OLD.score, OLD.tier,
           OLD.dimensions, OLD.explanation, OLD.metrics, OLD.scored_at
     WHERE NOT EXISTS (
           SELECT 1 FROM public.research_score_records r
            WHERE r.domain = OLD.domain AND r.score_run_id = OLD.run_id
              AND r.scored_at = OLD.scored_at);

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.csg_preserve_score() FROM PUBLIC, anon, authenticated, service_role;

DROP TRIGGER IF EXISTS scores_preserve_history ON public.scores;
CREATE TRIGGER scores_preserve_history
    BEFORE UPDATE OR DELETE ON public.scores
    FOR EACH ROW EXECUTE FUNCTION public.csg_preserve_score();

COMMIT;
