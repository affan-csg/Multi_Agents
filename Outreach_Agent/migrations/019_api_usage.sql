-- Migration 019: AI usage & token monitoring table (Outreach).
--
-- Outreach had no usage tracking; this creates the api_usage table so every
-- Gemini drafting/revision/repair/redraft/conversation attempt is recorded. The
-- shape matches Research's api_usage (plus Research's migration 020 columns) so
-- the Dashboard reads both agents the same way.
--
-- Apply by hand (never run by a deploy):
--   psql "$OUTREACH_DATABASE_URL" -f migrations/019_api_usage.sql
-- or paste into the Supabase SQL editor for the OUTREACH project.
--
-- Safe to re-run: CREATE TABLE IF NOT EXISTS + CREATE INDEX IF NOT EXISTS. The
-- application degrades to "no usage data" (never a 500) if this table is absent,
-- so code and schema can be applied in either order.

CREATE TABLE IF NOT EXISTS api_usage (
    id            BIGSERIAL PRIMARY KEY,
    provider      TEXT NOT NULL,          -- 'gemini' (Outreach has no other LLM provider)
    call_kind     TEXT NOT NULL,          -- e.g. 'draft_message', 'revision', 'reply_classify'
    run_id        TEXT,
    domain        TEXT,                   -- the prospect/company this call was for, if any
    success       BOOLEAN NOT NULL,
    status_code   INTEGER,
    error_kind    TEXT,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    latency_ms    INTEGER,
    prompt_tokens     INTEGER,
    completion_tokens INTEGER,
    total_tokens      INTEGER,
    error_details JSONB,
    created_at    TIMESTAMPTZ NOT NULL,
    -- AI usage & token monitoring columns (all nullable; NULL = unavailable).
    agent              TEXT,              -- always 'outreach' here
    model              TEXT,              -- requested model id
    response_model     TEXT,              -- model/version Gemini echoed back
    stage              TEXT,              -- finer than call_kind (e.g. 'drafting_repair')
    campaign_id        TEXT,
    request_id         TEXT,              -- groups a logical call with its retries/repairs
    attempt_no         INTEGER,           -- 1 = first try, 2+ = retry/repair/redraft
    thinking_tokens    INTEGER,
    cached_tokens      INTEGER,
    tool_tokens        INTEGER,
    grounding_requests INTEGER,           -- Outreach does not ground today; stays NULL/0
    prompt_chars       INTEGER,
    prompt_words       INTEGER,
    response_chars     INTEGER,
    response_words     INTEGER,
    est_input_tokens   INTEGER,           -- chars/4 heuristic (ESTIMATE)
    est_cost_usd       NUMERIC(12,6),     -- from config/pricing.yaml (ESTIMATE)
    pricing_version    TEXT
);

CREATE INDEX IF NOT EXISTS idx_api_usage_provider_time    ON api_usage(provider, created_at);
CREATE INDEX IF NOT EXISTS idx_api_usage_created_at       ON api_usage(created_at);
CREATE INDEX IF NOT EXISTS idx_api_usage_agent_stage_time ON api_usage(agent, stage, created_at);
