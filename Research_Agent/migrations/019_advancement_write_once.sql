-- 019: a run's Top-N advancement selection is write-once.
--
-- The selection that decides which companies advance to Outreach is stored as
-- the job checkpoint 'advancement' (csg/handoff.py). Until now nothing in the
-- database stopped a second writer from replacing it: save_agent_job_checkpoint
-- upserts, and two `csg select-top` runs (or a resumed job) each created their
-- own record, the newest silently winning. This trigger makes the FIRST recorded
-- selection of a run immutable, whichever job or process records it:
--
--   * A second 'advancement' checkpoint for the same run, under any other job,
--     is refused (SQLSTATE 23505, which PostgREST answers with HTTP 409).
--   * An existing 'advancement' checkpoint cannot be changed. An identical
--     rewrite (a retry) is accepted and changes no selection.
--   * Concurrent writers are serialized per run by an advisory lock, so there is
--     exactly one winner and it does not depend on timing.
--   * Every other checkpoint key, the owner/lease check in
--     save_agent_job_checkpoint, and DELETE (a job row, and with it its
--     checkpoints, being removed) are untouched.
--
-- Safe to run more than once. It changes no existing row.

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
