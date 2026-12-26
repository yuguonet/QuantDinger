-- qd_agent_weights — 统一权重表（skill + tool + factor + chain + domain/domain_calib）
-- 替代原 qd_skill_weights + qd_factor_weights
-- ★ 2026-12-21：layer 由 VARCHAR(10) 扩到 VARCHAR(20)，与 chain_evaluation.sql 对齐
--   （根因：`domain_calib` 12 字符写不进 10 宽列 ⇒ 域校准长期静默失效）。
--   既有库需手工执行一次：
--   ALTER TABLE qd_agent_weights ALTER COLUMN layer TYPE VARCHAR(20);

CREATE TABLE IF NOT EXISTS qd_agent_weights (
    layer           VARCHAR(20)   NOT NULL,  -- 'skill'/'tool'/'factor'/'chain'/'domain'/'domain_calib'
    name            VARCHAR(100)  NOT NULL,  -- skill_name 或 factor_name
    skill_name      VARCHAR(100),           -- factor 所属 skill（skill 层为 NULL）
    weight          FLOAT         NOT NULL DEFAULT 1.0,
    win_rate        FLOAT,
    sample_count    INT           NOT NULL DEFAULT 0,
    -- skill 专用
    avg_pnl_pct     FLOAT,
    avg_hold_days   FLOAT,
    return_per_day  FLOAT,
    -- factor 专用
    decay_half_life FLOAT,
    -- 通用
    last_updated    TIMESTAMP     NOT NULL DEFAULT NOW(),
    PRIMARY KEY (layer, name, skill_name)
);

CREATE INDEX IF NOT EXISTS idx_agent_weights_layer ON qd_agent_weights(layer);
