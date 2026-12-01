-- qd_jobs / qd_job_runs / qd_risk_state / qd_action_idem —— 多形态任务调度任务注册表
-- （契约 D；schema_version=1）
--
-- 迁移双路（沿 qd_cron_jobs_v2_20261019.sql 同规则）：
--   ① 本文件手工执行（dev 阶段允许 DROP 重建；生产需另行评估）
--   ② 存量库由 app/tasks/worker._ensure_task_schema() 启动幂等 ensure
--     （_SCHEMA_STATEMENTS 与本文件同源，改动须两处同步）
-- 数据搬迁：qd_agent_cron_jobs → qd_jobs 见 qd_jobs_v1_migrate_20261128.sql。
--
-- 列说明（契约 D 之外的"执行机运营列"以注释标出，来源：claim 互斥/超时/
-- 展示需要，设计 §3"调度核保留"的既有机制）：
--   last_fire_at  兼作 edge/level 触发态位（edge 命中置位、条件复位清空；
--                 level 为上次触发时间）——设计 §13.1#1
--   locked_until / run_token        claim 互斥（附录 A7-1）
--   timeout_seconds / misfire_grace_time / trading_days_only / session_id
--                 执行参数（旧行为平移）
--   last_run_at / last_success_at / last_error / error_count / total_runs
--                 状态展示（旧行为平移）
--
-- 来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28

CREATE TABLE IF NOT EXISTS qd_jobs (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    user_id BIGINT,                                -- NULL=system
    owner_kind TEXT NOT NULL DEFAULT 'user',       -- user|agent|system
    schema_version INT NOT NULL DEFAULT 1,
    trigger_spec JSONB NOT NULL,
    "condition" TEXT,                              -- 结构化 JSON 或表达式 DSL（可空）
    actions JSONB NOT NULL,                        -- [{type,...}] alert|agent_prompt|function|trade
    risk JSONB,                                    -- per-job 风控参数（叠加全局规则）
    trigger_mode TEXT NOT NULL DEFAULT 'edge',     -- edge|level（§13.1#1）
    remind_interval_sec INT,
    confirm_mode TEXT NOT NULL DEFAULT 'bar_close',-- bar_close|realtime（§4）
    priority INT NOT NULL DEFAULT 5,               -- 1 高 ~ 9 低（风暴降载 §13.2#7）
    one_shot BOOLEAN NOT NULL DEFAULT FALSE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    max_fires_per_day INT,
    cooldown_sec INT NOT NULL DEFAULT 0,
    fail_streak INT NOT NULL DEFAULT 0,
    last_fire_at TIMESTAMPTZ,                      -- 兼 edge/level 触发态位
    next_run TIMESTAMPTZ,                          -- 仅展示
    -- ── 执行机运营列（契约 D 补充）──
    description TEXT,
    session_id VARCHAR(128),
    misfire_grace_time INTEGER,
    trading_days_only BOOLEAN NOT NULL DEFAULT FALSE,
    timeout_seconds INTEGER NOT NULL DEFAULT 300,
    locked_until TIMESTAMPTZ,
    run_token VARCHAR(64),
    last_run_at TIMESTAMPTZ,
    last_success_at TIMESTAMPTZ,
    last_error TEXT,
    error_count INT NOT NULL DEFAULT 0,
    total_runs INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS qd_job_runs (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT,
    job_name TEXT,
    trigger_source VARCHAR(24) NOT NULL DEFAULT 'cron',  -- cron|catchup|manual|data_event|agent_event|market_event
    status VARCHAR(24) NOT NULL,
    -- status 词表 = 契约 RunStatus（ok|error|skipped|blocked|undecidable）
    --   + 既有细分（missed|timeout|skipped_lock|skipped_nontrading，前端/测试沿用）
    is_misfire BOOLEAN NOT NULL DEFAULT FALSE,
    data_quality VARCHAR(16),                      -- confirmed|degraded|blocked（§13.4）
    eval_trace JSONB,                              -- 求值快照留痕（§13.3#10）
    action_results JSONB,
    fire_time TIMESTAMPTZ,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    queue_wait_seconds REAL,
    duration_seconds REAL,
    output_preview TEXT,
    error TEXT,
    claimed_by TEXT,
    claim_token VARCHAR(64)
);

CREATE INDEX IF NOT EXISTS idx_qd_jobs_enabled ON qd_jobs(enabled, id);
CREATE INDEX IF NOT EXISTS idx_qd_job_runs_job ON qd_job_runs(job_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_qd_job_runs_started ON qd_job_runs(started_at DESC);

-- 风控状态持久化（§13.2#6：内存态风控=重启即额度重置，资金安全漏洞）
CREATE TABLE IF NOT EXISTS qd_risk_state (
    key TEXT PRIMARY KEY,
    value JSONB,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 动作幂等（§13.5#14：trade 双发防线，C 工作流的 idempotency.py 消费）
CREATE TABLE IF NOT EXISTS qd_action_idem (
    action_key TEXT PRIMARY KEY,
    run_id BIGINT,
    status TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
