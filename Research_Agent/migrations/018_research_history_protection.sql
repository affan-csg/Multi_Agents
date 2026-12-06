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
