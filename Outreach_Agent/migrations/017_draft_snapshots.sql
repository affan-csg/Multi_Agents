-- 017: the email lifecycle (draft_snapshots) and which prompts the learning layer entered (learning_prompt_uses).
--
-- ADDITIVE ONLY. Nothing here alters, re-keys, or reads from an existing table's data; a database without this
-- migration keeps working exactly as before (the application notices the tables are absent, logs one warning, and
-- records nothing). Safe to re-run: every statement is IF NOT EXISTS / CREATE OR REPLACE.
--
-- NOT applied by a deploy. A person applies it once, in the Outreach Supabase project's SQL editor, BEFORE relying on
-- the lifecycle capture or the "backfill" of the existing human-written emails (see Outreach_Agent/README.md,
-- "Human feedback and learning").
--
-- draft_snapshots: one row per version of an email's TEXT, append-only. A snapshot is never updated (a trigger refuses
-- it); the only way a row disappears is the whole outreach item being deleted (ON DELETE CASCADE, the same rule as
-- draft_versions and every other table that names an item -- see CLAUDE.md "Deleting one company").
--
--   kind = ai_draft     text the model (or the static template) wrote and stored on the item: campaign creation,
--                       a redraft, the quality gate's one redraft, a send-time draft
--          revision     the model's rewrite of an existing draft FOLLOWING a person's instruction (/items/{id}/revise)
--          human_edit   text a person typed (/items/{id}/draft, /items/{id}/contact with a draft)
--          system_edit  code changed the greeting after a recipient change; not a person's wording
--          approved     the text a person approved (POST /items/{id}/approve)
--          sent         the text that actually left (written by the send pipeline right after a successful send)
--
--   backfilled = true marks a row written LATER from what the database already held (migrations/017 + the
--   `outreach learning-backfill` command). Such a row says "this is the text the item holds today"; it never claims to
--   be the original AI draft: original_ai_available is false whenever the first AI text was not kept.
CREATE TABLE IF NOT EXISTS draft_snapshots (
    snapshot_id           TEXT PRIMARY KEY,
    item_id               TEXT NOT NULL REFERENCES outreach_items(item_id) ON DELETE CASCADE,
    campaign_id           TEXT NOT NULL,
    research_domain       TEXT NOT NULL,
    to_email              TEXT,
    contact_name          TEXT,
    kind                  TEXT NOT NULL,
    source                TEXT NOT NULL,
    actor                 TEXT NOT NULL DEFAULT 'system',
    personalized_from     TEXT,
    subject               TEXT,
    body                  TEXT,
    instruction           TEXT,
    prev_snapshot_id      TEXT,
    seq                   BIGINT NOT NULL,
    backfilled            BOOLEAN NOT NULL DEFAULT false,
    original_ai_available BOOLEAN,
    detail                JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_draft_snapshots_item     ON draft_snapshots(item_id, seq);
CREATE INDEX IF NOT EXISTS idx_draft_snapshots_campaign ON draft_snapshots(campaign_id);
CREATE INDEX IF NOT EXISTS idx_draft_snapshots_kind     ON draft_snapshots(kind);
CREATE INDEX IF NOT EXISTS idx_draft_snapshots_domain   ON draft_snapshots(research_domain);

-- Append-only: a snapshot is history. Refuse every UPDATE (DELETE stays possible only through the item's cascade).
CREATE OR REPLACE FUNCTION draft_snapshots_refuse_update() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'draft_snapshots is append-only: snapshot % cannot be changed', OLD.snapshot_id
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_draft_snapshots_no_update ON draft_snapshots;
CREATE TRIGGER trg_draft_snapshots_no_update
    BEFORE UPDATE ON draft_snapshots
    FOR EACH ROW EXECUTE FUNCTION draft_snapshots_refuse_update();

-- learning_prompt_uses: one row each time the learning layer put guidance into a Gemini prompt (which active
-- insights, which human-written examples). It answers "is this insight actually reaching Gemini?" -- it does NOT
-- claim the guidance changed the draft. No foreign key: this is a log and must outlive nothing it does not need to.
CREATE TABLE IF NOT EXISTS learning_prompt_uses (
    use_id              TEXT PRIMARY KEY,
    purpose             TEXT NOT NULL,            -- campaign_creation | revise | redraft | redraft_generic | ...
    item_id             TEXT,
    campaign_id         TEXT,
    research_domain     TEXT,
    insight_keys        JSONB NOT NULL DEFAULT '[]'::jsonb,
    optimization_keys   JSONB NOT NULL DEFAULT '[]'::jsonb,
    example_item_ids    JSONB NOT NULL DEFAULT '[]'::jsonb,
    context_chars       INT NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_learning_prompt_uses_created ON learning_prompt_uses(created_at);
CREATE INDEX IF NOT EXISTS idx_learning_prompt_uses_item    ON learning_prompt_uses(item_id);
