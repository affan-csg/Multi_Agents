-- Migration 020: AI usage & token monitoring columns on api_usage (Research).
--
-- Purely additive. Every column is nullable with no default, so no existing row
-- is rewritten and an old row simply reads NULL for the new fields. The
-- application degrades to "no usage data" if these columns are absent, so code
-- and schema can be applied in either order.
--
-- Apply by hand (never run by a deploy):
--   psql "$RESEARCH_DATABASE_URL" -f migrations/020_api_usage_cost_columns.sql
-- or paste into the Supabase SQL editor for the RESEARCH project.
--
-- Safe to re-run: every ADD COLUMN uses IF NOT EXISTS.

ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS agent              TEXT;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS model              TEXT;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS response_model     TEXT;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS stage              TEXT;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS campaign_id        TEXT;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS request_id         TEXT;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS attempt_no         INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS thinking_tokens    INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS cached_tokens      INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS tool_tokens        INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS grounding_requests INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS prompt_chars       INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS prompt_words       INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS response_chars     INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS response_words     INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS est_input_tokens   INTEGER;
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS est_cost_usd       NUMERIC(12,6);
ALTER TABLE api_usage ADD COLUMN IF NOT EXISTS pricing_version    TEXT;

-- Index for the AI Usage panel's breakdowns (agent/stage over time).
CREATE INDEX IF NOT EXISTS idx_api_usage_agent_stage_time
    ON api_usage(agent, stage, created_at);
