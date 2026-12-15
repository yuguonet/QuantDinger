-- P4-4 第一步：拆 qd_brew_state / qd_run_locks 两表（收窄方案，2026-12-15）
-- 依据：docs/P4-4_weights表拆分_设计方案_20261215.md（方案已确认，按收窄施工）
--
-- 背景：qd_agent_weights 表 layer='brew_state'/'run_lock' 行是**状态机行非权重行**：
--   · brew_state：weight 列复用为 fail_streak（get_brew_states :693 注释自曝）
--   · run_lock：租约锁行（acquire/release :1201/:1226）
-- 目标：weights 表 layer 回归"权重"单义（skill/factor/tool/chain/domain）。
--
-- 纪律（方案 §4）：
--   ① 新表落位 → 存量行迁移（INSERT SELECT）→ 代码读写切新表 → 旧行**冻结不删**
--     （无读方即静默退役；停写后旧行永不再变）；
--   ② 幂等：存量迁移 INSERT ... WHERE NOT EXISTS（可重跑）；
--   ③ 回滚 = 新表停写（旧行冻结未删）。

-- ── 新表 1：酿造状态机（键=name——酿造节拍行 name=<chain> 与修订状态行
--    name='revise:<skill>' 同表承载，两者都是状态机行非权重行；列语义：
--    weight=fail_streak（酿造节拍行）/ sample_count=revision（修订行）——
--    weight 列在新表仍复用 fail_streak？否——新表拆分 fail_streak 专列，
--    修订行新表 sample_count 语义保留（两列语义各自的专列）。
CREATE TABLE IF NOT EXISTS qd_brew_state (
    key          VARCHAR(128) PRIMARY KEY,   -- 原 name（<chain> 或 revise:<skill>）
    last_brew_date TIMESTAMP,               -- 原 last_updated
    fail_streak INT NOT NULL DEFAULT 0,     -- 原 weight（酿造节拍行专用）
    revision       INT NOT NULL DEFAULT 0,    -- 原 sample_count（修订行专用）
    updated_at   TIMESTAMP NOT NULL DEFAULT NOW()
);

-- ── 新表 2：run 级租约锁 ──
CREATE TABLE IF NOT EXISTS qd_run_locks (
    lock_name    VARCHAR(128) PRIMARY KEY,  -- 原 name
    locked_at    TIMESTAMP NOT NULL,       -- 原 last_updated（TTL 运行时算，不落 lease 列）
    lease_seconds INT NOT NULL DEFAULT 1800 -- 默认 TTL（acquire 入参可短于）
);

-- ── 存量行迁移（幂等）──
INSERT INTO qd_brew_state (key, last_brew_date, fail_streak, revision, updated_at)
SELECT name, last_updated, COALESCE(weight, 0), COALESCE(sample_count, 0), last_updated
FROM qd_agent_weights
WHERE layer = 'brew_state'
  AND NOT EXISTS (SELECT 1 FROM qd_brew_state s WHERE s.key = qd_agent_weights.name);

INSERT INTO qd_run_locks (lock_name, locked_at, lease_seconds)
SELECT name, last_updated, 1800
FROM qd_agent_weights
WHERE layer = 'run_lock'
  AND NOT EXISTS (SELECT 1 FROM qd_run_locks s WHERE s.lock_name = qd_agent_weights.name);

-- 注：旧表 brew_state/run_lock 行**冻结不删**（本迁移不执行 DELETE）；
-- 读取侧切新表后冻结行零引用即退役。
