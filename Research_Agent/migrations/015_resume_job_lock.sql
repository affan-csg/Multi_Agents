-- 015: atomic admission for domain-scoped resume jobs.
--
-- Why: POST /runs/{id}/resume used to arbitrate overlap from the API process
-- (insert a row as 'reserving', re-read, then promote). PostgREST has no
-- multi-statement transaction, so two requests could each insert before either
-- read, and both would promote -- two pending jobs over the same companies.
-- A settle delay narrowed that window but could never close it.
--
-- This function closes it inside one transaction with transaction-scoped
-- advisory locks, so the check and the insert cannot interleave:
--   * one lock per requested domain (sorted, so overlapping sets can never
--     deadlock each other), and one per Idempotency-Key when supplied;
--   * the overlap predicate and the INSERT run under those locks;
--   * the lock is released by COMMIT/ROLLBACK, so a request that dies leaves
--     nothing behind -- unlike the 'reserving' rows it replaces, there is no
--     stale-lock state to clean up.
--
-- Scope of impact: one new function + EXECUTE grant. No table, column, index
-- or constraint change, and no data is touched. Existing rows are unaffected.
--
-- Rollback: DROP FUNCTION public.enqueue_resume_job(TEXT, TEXT, TEXT[], INTEGER, TEXT);
-- The API detects a missing function (PostgREST PGRST202) and falls back to the
-- previous reserve/arbitrate/promote path, so code and schema can roll back in
-- either order.
--
-- Compatibility: safe on an existing project; the function is additive and
-- only reads agent_jobs rows that the current code already writes. Callers that
-- never resume a subset are unaffected.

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
