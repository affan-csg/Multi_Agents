-- Read-only check that migration 019 (write-once Top-N advancement record) is applied and active.
-- One SELECT over the system catalogs plus one count of `agent_job_checkpoints` grouped by run.
-- It returns no application data (no run ids, domains or payloads) and changes nothing.
-- Run it in the Supabase SQL editor. Every row must show ok = true.
--
--   guard function / trigger : present, on public.agent_job_checkpoints, BEFORE INSERT OR UPDATE, per row
--   trigger enabled          : 'O' = enabled in every session ('D' = disabled, 'R'/'A' = replica-only)
--   function body            : takes the per-run advisory lock and raises SQLSTATE 23505
--   save_agent_job_checkpoint: the owner-fenced function it protects is still there
--   runs with 2+ records     : 0. Rows written BEFORE 019 are not checked by the trigger; a run that
--                              already holds more than one `advancement` checkpoint needs a person's look.
SELECT * FROM (
    SELECT 1 AS n, 'guard function exists' AS check_name, '1' AS expected,
           (SELECT count(*)::text FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
             WHERE ns.nspname = 'public' AND p.proname = 'guard_advancement_checkpoint') AS actual
    UNION ALL
    SELECT 2, 'trigger exists on agent_job_checkpoints', '1',
           (SELECT count(*)::text FROM pg_trigger t
             WHERE t.tgname = 'trg_guard_advancement_checkpoint'
               AND t.tgrelid = 'public.agent_job_checkpoints'::regclass AND NOT t.tgisinternal)
    UNION ALL
    SELECT 3, 'trigger enabled in every session', 'O',
           COALESCE((SELECT t.tgenabled::text FROM pg_trigger t
             WHERE t.tgname = 'trg_guard_advancement_checkpoint'
               AND t.tgrelid = 'public.agent_job_checkpoints'::regclass), 'missing')
    UNION ALL
    SELECT 4, 'trigger is BEFORE INSERT OR UPDATE, per row', 'true',
           COALESCE((SELECT ((t.tgtype & 1) = 1 AND (t.tgtype & 2) = 2 AND (t.tgtype & 4) = 4
                             AND (t.tgtype & 16) = 16 AND (t.tgtype & 8) = 0)::text FROM pg_trigger t
             WHERE t.tgname = 'trg_guard_advancement_checkpoint'
               AND t.tgrelid = 'public.agent_job_checkpoints'::regclass), 'missing')
    UNION ALL
    SELECT 5, 'function takes the per-run lock and raises 23505', 'true',
           COALESCE((SELECT (position('pg_advisory_xact_lock' IN p.prosrc) > 0
                             AND position('23505' IN p.prosrc) > 0
                             AND position('advancement' IN p.prosrc) > 0)::text
             FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
             WHERE ns.nspname = 'public' AND p.proname = 'guard_advancement_checkpoint'), 'missing')
    UNION ALL
    SELECT 6, 'save_agent_job_checkpoint still present', '1',
           (SELECT count(*)::text FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
             WHERE ns.nspname = 'public' AND p.proname = 'save_agent_job_checkpoint')
    UNION ALL
    SELECT 7, 'runs holding 2+ advancement records (count)', '0',
           (SELECT count(*)::text FROM (
                SELECT j.run_id FROM public.agent_job_checkpoints c
                  JOIN public.agent_jobs j ON j.job_id = c.job_id
                 WHERE c.checkpoint_key = 'advancement' AND j.run_id IS NOT NULL
                 GROUP BY j.run_id HAVING count(*) > 1) dup)
) checks
CROSS JOIN LATERAL (SELECT (checks.actual = checks.expected) AS ok) verdict
ORDER BY n;
