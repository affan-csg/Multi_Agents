-- Adds a configurable ceiling to the Gemini adaptive scheduler's current_rpm
-- growth, and raises the table's default starting RPM for any future fresh
-- init of gemini_scheduler_state. Existing rows (and their current_rpm value)
-- are left untouched by this migration -- only the column DEFAULT changes,
-- which only applies to newly inserted rows.
ALTER TABLE gemini_scheduler_state ALTER COLUMN current_rpm SET DEFAULT 2.0;

-- The new p_max_rpm parameter makes this a distinct overload from the
-- existing 4-argument function; drop the old one so callers using the
-- previous signature fail loudly instead of silently hitting a stale
-- function with no ceiling enforcement.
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

REVOKE ALL ON FUNCTION record_gemini_request_result(BOOLEAN, TEXT, DOUBLE PRECISION, BIGINT, DOUBLE PRECISION)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION record_gemini_request_result(BOOLEAN, TEXT, DOUBLE PRECISION, BIGINT, DOUBLE PRECISION)
    TO service_role;
