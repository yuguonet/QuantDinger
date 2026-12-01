-- qd_agent_cron_jobs / qd_agent_cron_runs → qd_jobs / qd_job_runs 数据搬迁
-- （多形态任务调度执行机摘出；dev 阶段允许重建表，生产另行评估）
--
-- 用法：
--   ① 先执行 qd_jobs_v1_20261128.sql（建新表）
--   ② 执行本文件（幂等：按 name+cron 对不上就再搬会重复，故带 NOT EXISTS 防重）
--   ③ 确认后旧表可弃（勿 DROP 他人流程在用的表；dev 可重建）
--
-- 映射（trigger → trigger_spec，mode → actions，其余列平移）：
--   mode='prompt'   → actions=[{type:'agent_prompt', prompt, session_id}]
--   mode='function' → actions=[{type:'function', function_path}]
--   mode='alert'    → actions=[{type:'alert', channels/targets/user_id 来自 notify}]
--                     condition 原样搬（JSONB → TEXT，alert_eval 仍按 JSON 对象求值）
--   cron_expr       → trigger_spec {"type":"cron","cron":...}
--   ⚠ 已知遗留缺陷平移（M1，不搬坏语义只搬数据）：旧的一次性任务若 cron_expr 是
--     「日期拍扁」形态（如 `25 9 20 7 *`），年份信息在旧表里就已丢失——搬迁后
--     触发点与旧表一致；请用新 API 重建这类任务（once 型带完整 ISO 时间）。
--
-- 来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28

BEGIN;

INSERT INTO qd_jobs
    (name, user_id, owner_kind, schema_version, trigger_spec, "condition", actions,
     risk, trigger_mode, remind_interval_sec, confirm_mode, priority,
     one_shot, enabled, max_fires_per_day, cooldown_sec,
     description, session_id, misfire_grace_time, trading_days_only, timeout_seconds,
     next_run, last_run_at, last_success_at, last_error, error_count, total_runs,
     created_at, updated_at)
SELECT
    j.name,
    NULL::BIGINT,
    'user',
    1,
    jsonb_build_object('schema_version', 1, 'type', 'cron', 'cron', j.cron_expr),
    CASE WHEN j."condition" IS NULL THEN NULL ELSE j."condition"::text END,
    CASE j.mode
        WHEN 'function' THEN
            jsonb_build_array(jsonb_build_object(
                'type', 'function', 'function_path', j.function_path))
        WHEN 'alert' THEN
            jsonb_build_array(jsonb_build_object(
                'type', 'alert',
                'channels', COALESCE(j."notify"->'channels', '["browser"]'::jsonb),
                'targets',   COALESCE(j."notify"->'targets', '{}'::jsonb),
                'user_id',   COALESCE((j."notify"->>'user_id')::int, 1),
                'summary',   COALESCE(j.prompt, '')))
        ELSE
            jsonb_build_array(jsonb_build_object(
                'type', 'agent_prompt', 'prompt', COALESCE(j.prompt, ''),
                'session_id', j.session_id))
    END,
    NULL::jsonb,
    'edge', NULL, 'bar_close', 5,
    j.one_shot, j.enabled, NULL, 0,
    j.description, j.session_id, j.misfire_grace_time, j.trading_days_only,
    j.timeout_seconds,
    j.next_run, j.last_run_at, j.last_success_at, j.last_error,
    j.error_count, j.total_runs,
    j.created_at, j.updated_at
FROM qd_agent_cron_jobs j
WHERE NOT EXISTS (
    SELECT 1 FROM qd_jobs q WHERE q.name = j.name AND q.trigger_spec->>'cron' = j.cron_expr
);

-- 运行史一并搬迁（证据链不丢；旧表无 data_quality/eval_trace/action_results）
INSERT INTO qd_job_runs
    (job_id, job_name, trigger_source, status, is_misfire,
     fire_time, started_at, finished_at, queue_wait_seconds, duration_seconds,
     output_preview, error)
SELECT
    q.id, r.job_name, r.trigger_source, r.status, r.is_misfire,
    r.fire_time, r.started_at, r.finished_at, r.queue_wait_seconds, r.duration_seconds,
    r.output_preview, r.error
FROM qd_agent_cron_runs r
LEFT JOIN qd_jobs q
       ON q.name = r.job_name AND q.trigger_spec->>'cron' IS NOT NULL
WHERE NOT EXISTS (
    SELECT 1 FROM qd_job_runs x
    WHERE x.job_name = r.job_name AND x.started_at = r.started_at AND x.status = r.status
);

COMMIT;
