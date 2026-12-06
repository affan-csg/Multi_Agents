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
