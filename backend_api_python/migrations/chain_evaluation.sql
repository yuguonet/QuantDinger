-- ═══════════════════════════════════════════════════════════════════════
-- chain_evaluation.sql — Agent 可追责闭环「全新部署」自包含建表入口
-- ═══════════════════════════════════════════════════════════════════════
-- 背景：
--   docker-compose.yml 仅把 init.sql 与本文件挂进 /docker-entrypoint-initdb.d
--   （官方 postgres 镜像首次起容器时执行）。而闭环表散落在多个**未被挂载**的
--   迁移文件里（agent_v3/v4/v5/v6/v7/v8、qd_agent_weights*、qd_agent_decision_calibration）
--   ⇒ 全新 Docker 环境里这些表**一张都不会建**，整条闭环（trace→决策→claim→判定→
--   权重→技能注册/事件）直接断。
--
--   本文件把上述迁移的最终状态**合并**为一份自包含 DDL，幂等可重跑
--   （CREATE TABLE/INDEX IF NOT EXISTS + ON CONFLICT upsert）。已手工建库的存量
--   开发库不会执行本文件（initdb 只在空数据卷首启时跑），两者互不影响。
--
-- 覆盖的「无 Python 侧建表兜底」的表（app 侧只有读写、没有 CREATE）：
--   qd_agent_traces / qd_agent_decisions / qd_agent_claims / qd_agent_resolutions /
--   qd_domain_resolvers / qd_agent_weights / qd_skill_registry / qd_skill_versions /
--   qd_skill_selection_events / qd_skill_feedback / qd_agent_decision_calibration
--
--   （qd_agent_cases / qd_agent_experiences* / qd_agent_decision_snapshots /
--    qd_agent_messages / pgvector / tail 等表在 app 侧已有代码级 CREATE 兜底，
--    不入本文件，避免重复定义。废弃的 qd_skill_weights / qd_factor_weights 也不再建。）
--
-- ⚠ 维护约定：新增/修改上述单表结构时，同步更新本文件的对应块（fresh-install 口径）
--   与各自 feature migration（增量口径）。stock_code/stock_name 列宽须与
--   chain/store.py 的 `[:32]`/`[:64]` 截断保持一致。
-- ═══════════════════════════════════════════════════════════════════════

-- ───────────────────────────────────────────────────────────────────────
-- 1. qd_agent_traces —— 执行追踪树（合并 agent_v3 + qd_traces 的 plan/cached_tokens）
--    stock_code VARCHAR(32) / stock_name VARCHAR(64)：与 store.py 截断宽度对齐
--    （多标的 '600519,000858' 超 varchar(10) 会 StringDataRightTruncation，整棵树丢）。
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_agent_traces (
    id              SERIAL PRIMARY KEY,
    parent_id       INTEGER REFERENCES qd_agent_traces(id) ON DELETE CASCADE,
    root_id         INTEGER REFERENCES qd_agent_traces(id) ON DELETE CASCADE,
    layer           VARCHAR(10) NOT NULL,           -- 'chain' / 'skill' / 'tool'
    step_order      INTEGER DEFAULT 0,

    -- 标的
    exec_date       DATE NOT NULL,
    stock_code      VARCHAR(32),
    stock_name      VARCHAR(64),

    -- 内容
    name            VARCHAR(100) NOT NULL,           -- chain_id / skill_name / tool_name
    score           REAL,
    direction       VARCHAR(20),
    action          VARCHAR(10),
    signal          TEXT,
    confidence      REAL,
    timeframe       VARCHAR(10),
    analysis        TEXT,
    factors         JSONB,

    -- 工具调用
    input_params    JSONB,
    output_summary  JSONB,
    tools_called    TEXT[],
    missing_data    TEXT[],

    -- 执行信息
    status          VARCHAR(20) DEFAULT 'ok',
    error           TEXT,
    elapsed_ms      REAL DEFAULT 0,
    data_source     VARCHAR(50),

    -- 回溯验证（异步回测闭环写入）
    exit_date       DATE,
    exit_reason     VARCHAR(20),
    pnl_pct         REAL,
    hold_days       INTEGER,
    correct         BOOLEAN,
    calibration     REAL DEFAULT 1.0,

    -- 用户反馈（惩罚闭环写入）
    human_reviewed  BOOLEAN DEFAULT FALSE,
    human_verdict   VARCHAR(50),

    -- 元数据
    plan            TEXT,
    session_id      VARCHAR(100),
    user_query      TEXT,
    model           VARCHAR(100),
    total_tokens    INTEGER,
    cached_tokens   INTEGER,                        -- 命中前缀缓存 input token（F10）
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_traces_root    ON qd_agent_traces(root_id);
CREATE INDEX IF NOT EXISTS idx_traces_parent  ON qd_agent_traces(parent_id);
CREATE INDEX IF NOT EXISTS idx_traces_layer   ON qd_agent_traces(layer);
CREATE INDEX IF NOT EXISTS idx_traces_stock   ON qd_agent_traces(stock_code, exec_date);
CREATE INDEX IF NOT EXISTS idx_traces_skill   ON qd_agent_traces(name, exec_date) WHERE layer = 'skill';
CREATE INDEX IF NOT EXISTS idx_traces_pending ON qd_agent_traces(id) WHERE layer = 'chain' AND exit_date IS NULL;
CREATE INDEX IF NOT EXISTS idx_traces_penalty ON qd_agent_traces(stock_code) WHERE human_verdict = 'negative_feedback';

-- ───────────────────────────────────────────────────────────────────────
-- 2. qd_agent_decisions —— 决策头（完全领域无关，agent_v4）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_agent_decisions (
    id              BIGSERIAL PRIMARY KEY,
    session_id      VARCHAR(100),
    trace_root_id   INTEGER,
    run_id          VARCHAR(64),
    domain          VARCHAR(32) NOT NULL,
    intent          VARCHAR(64),
    user_query      TEXT NOT NULL,
    answer          TEXT,
    model           VARCHAR(100),
    total_tokens    INTEGER,
    latency_ms      INTEGER,
    created_at      TIMESTAMPTZ DEFAULT NOW(),

    claim_count     INTEGER DEFAULT 0,
    resolve_status  VARCHAR(16) DEFAULT 'none',
    due_date        DATE,
    resolved_at     TIMESTAMPTZ,

    gate_ver        VARCHAR(16),
    gate_reason     VARCHAR(64)
);
CREATE INDEX IF NOT EXISTS idx_dec_domain_due ON qd_agent_decisions(domain, resolve_status, due_date);
CREATE INDEX IF NOT EXISTS idx_dec_created    ON qd_agent_decisions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_dec_trace      ON qd_agent_decisions(trace_root_id);

-- ───────────────────────────────────────────────────────────────────────
-- 3. qd_agent_claims —— 可验证声明（合并 agent_v4 + agent_v5 重试两列）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_agent_claims (
    id              BIGSERIAL PRIMARY KEY,
    decision_id     BIGINT NOT NULL REFERENCES qd_agent_decisions(id) ON DELETE CASCADE,
    seq             SMALLINT DEFAULT 0,

    claim_type      VARCHAR(24) NOT NULL,
    subject         VARCHAR(128),
    subject_kind    VARCHAR(16),
    horizon         VARCHAR(8) NOT NULL,
    due_date        DATE,

    predicted       JSONB NOT NULL,
    confidence      REAL,
    evidence        TEXT,
    source_quote    TEXT,

    status          VARCHAR(16) DEFAULT 'pending',
    extractor_ver   VARCHAR(16),
    created_at      TIMESTAMPTZ DEFAULT NOW(),

    -- agent_v5 重试治理（暂时性失败可重试，达上限才转 unresolvable）
    verify_fail_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_claim_due        ON qd_agent_claims(status, due_date);
CREATE INDEX IF NOT EXISTS idx_claim_decision   ON qd_agent_claims(decision_id);
CREATE INDEX IF NOT EXISTS idx_claim_subject    ON qd_agent_claims(subject_kind, subject);
CREATE INDEX IF NOT EXISTS idx_claim_due_retry  ON qd_agent_claims(status, due_date, verify_fail_count);

-- ───────────────────────────────────────────────────────────────────────
-- 4. qd_agent_resolutions —— T+N 判定结果（agent_v4）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_agent_resolutions (
    id              BIGSERIAL PRIMARY KEY,
    claim_id        BIGINT NOT NULL REFERENCES qd_agent_claims(id) ON DELETE CASCADE,
    resolved_at     TIMESTAMPTZ DEFAULT NOW(),

    actual          JSONB NOT NULL,
    actual_as_of    DATE,
    data_source     VARCHAR(64),

    verdict         VARCHAR(16) NOT NULL,
    verdict_score   REAL,

    deviation       JSONB,
    attribution     VARCHAR(32),
    attribution_note TEXT,

    resolver_kind   VARCHAR(16) NOT NULL,
    resolver_model  VARCHAR(100),
    resolver_ver    VARCHAR(32),
    judge_raw       TEXT,
    cost_tokens     INTEGER,
    sampled         BOOLEAN DEFAULT FALSE,

    human_verdict   VARCHAR(32),
    human_note      TEXT
);
CREATE INDEX IF NOT EXISTS idx_res_claim   ON qd_agent_resolutions(claim_id);
CREATE INDEX IF NOT EXISTS idx_res_verdict ON qd_agent_resolutions(verdict, resolved_at DESC);

-- ───────────────────────────────────────────────────────────────────────
-- 5. qd_domain_resolvers —— 领域→策略配置（agent_v4，配置驱动，无硬编码域）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_domain_resolvers (
    domain          VARCHAR(32) PRIMARY KEY,
    subject_kinds   TEXT[] NOT NULL,
    claim_types     TEXT[] NOT NULL,
    resolver_kind   VARCHAR(16) NOT NULL,
    fact_source     VARCHAR(128),
    horizon_default VARCHAR(8) DEFAULT 'T+3',
    judge_enabled   BOOLEAN DEFAULT TRUE,
    judge_model     VARCHAR(100),
    enabled         BOOLEAN DEFAULT TRUE,
    note            TEXT
);

-- v1 只启用 finance；其余域 enabled=false 预留（v2 翻开关即可，不改表结构）
INSERT INTO qd_domain_resolvers(domain, subject_kinds, claim_types, resolver_kind,
                                fact_source, judge_enabled, enabled, note) VALUES
 ('finance', ARRAY['stock','index','sector','symbol'],
             ARRAY['direction','range','magnitude','level','ranking'],
             'market_data','CNStock_db.kline_1D_*',TRUE,TRUE,
             'v1 唯一启用域：大盘/个股/板块同一套，只换 subject 不换字段'),
 ('code',    ARRAY['func','file','snippet'], ARRAY['code_run'],
             'test_run','pytest',FALSE,FALSE,
             'v2 启用：跑测试用例即可，纯确定性，不需要 LLM judge'),
 ('general', ARRAY['free'], ARRAY['event','ranking'],
             'llm_judge',NULL,TRUE,FALSE,
             'v2 启用：无客观真值源，标记弱证据，单独出校准报告不与 finance 混算'),
 ('data',    ARRAY['free'], ARRAY[]::TEXT[], 'market_data',NULL,FALSE,FALSE,
             '纯查询类：不产生 claim，闸门直接拦掉，天然不进闭环（不算缺陷）')
ON CONFLICT (domain) DO UPDATE SET
    subject_kinds = EXCLUDED.subject_kinds,
    claim_types   = EXCLUDED.claim_types,
    resolver_kind = EXCLUDED.resolver_kind,
    fact_source   = EXCLUDED.fact_source,
    judge_enabled = EXCLUDED.judge_enabled,
    note          = EXCLUDED.note;
-- ★ enabled 故意不被 UPDATE 覆盖：运维手工关掉的域，重跑不会被翻回来。

-- ───────────────────────────────────────────────────────────────────────
-- 6. qd_agent_weights —— 统一权重表（合并 qd_agent_weights + tool_layer + layer_varchar20）
--    · layer 扩宽 VARCHAR(20)：'calibration'(11 字符) 需存下
--    · skill_name 可空（skill/tool 层），PK 用 UNIQUE INDEX + COALESCE 取代
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_agent_weights (
    layer           VARCHAR(20)   NOT NULL,  -- skill/factor/tool/chain/calibration
    name            VARCHAR(100)  NOT NULL,
    skill_name      VARCHAR(100),
    weight          FLOAT         NOT NULL DEFAULT 1.0,
    win_rate        FLOAT,
    sample_count    INT           NOT NULL DEFAULT 0,
    avg_pnl_pct     FLOAT,
    avg_hold_days   FLOAT,
    return_per_day  FLOAT,
    decay_half_life FLOAT,
    last_updated    TIMESTAMP     NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_weights_key
    ON qd_agent_weights (layer, name, COALESCE(skill_name, ''));
CREATE INDEX IF NOT EXISTS idx_agent_weights_layer ON qd_agent_weights(layer);
CREATE INDEX IF NOT EXISTS idx_agent_weights_tool  ON qd_agent_weights(layer, name) WHERE layer = 'tool';

-- ───────────────────────────────────────────────────────────────────────
-- 7. qd_skill_registry / qd_skill_versions —— 技能治理元数据（agent_v7）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_skill_registry (
    skill_id        VARCHAR(100) PRIMARY KEY,
    display_name    VARCHAR(100) NOT NULL,
    source_kind     VARCHAR(20)  NOT NULL DEFAULT 'auto',
    lifecycle_state VARCHAR(20)  NOT NULL DEFAULT 'active',
    active_version  VARCHAR(80),
    family          VARCHAR(100),
    aliases         JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_skill_registry_state
    ON qd_skill_registry(source_kind, lifecycle_state);

CREATE TABLE IF NOT EXISTS qd_skill_versions (
    skill_id          VARCHAR(100) NOT NULL
        REFERENCES qd_skill_registry(skill_id) ON DELETE CASCADE,
    version           VARCHAR(80)  NOT NULL,
    content_digest    VARCHAR(80)  NOT NULL,
    description       TEXT,
    facets            JSONB,
    declared_tools    JSONB,
    body_uri          TEXT,
    validation_state  VARCHAR(20)  NOT NULL DEFAULT 'validated',
    validation_report JSONB,
    source_chain      VARCHAR(200),
    semver            VARCHAR(20),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (skill_id, version)
);
CREATE INDEX IF NOT EXISTS idx_skill_versions_skill
    ON qd_skill_versions(skill_id, created_at DESC);

-- ───────────────────────────────────────────────────────────────────────
-- 8. qd_skill_selection_events / qd_skill_feedback —— 技能事件链+版本级反馈（agent_v8）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_skill_selection_events (
    event_id           VARCHAR(40) PRIMARY KEY,
    request_id         VARCHAR(80) NOT NULL DEFAULT '',
    session_id         VARCHAR(80) NOT NULL DEFAULT '',
    trace_root_id      INTEGER,
    query_fingerprint  VARCHAR(64) NOT NULL DEFAULT '',
    index_version      VARCHAR(40) NOT NULL DEFAULT '',
    ranker_version     VARCHAR(40) NOT NULL DEFAULT '',
    candidates         JSONB NOT NULL DEFAULT '[]',
    selected_skill_id  VARCHAR(100) NOT NULL DEFAULT '',
    selected_version   VARCHAR(80)  NOT NULL DEFAULT '',
    injected_skill_id  VARCHAR(100) NOT NULL DEFAULT '',
    injected_version   VARCHAR(80)  NOT NULL DEFAULT '',
    injected           BOOLEAN NOT NULL DEFAULT FALSE,
    executed           BOOLEAN NOT NULL DEFAULT FALSE,
    execution_status   VARCHAR(40) NOT NULL DEFAULT '',
    label              VARCHAR(40) NOT NULL DEFAULT '',
    exclusion_reason   VARCHAR(80) NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_skill_events_root
    ON qd_skill_selection_events(trace_root_id);
CREATE INDEX IF NOT EXISTS idx_skill_events_injected
    ON qd_skill_selection_events(injected_skill_id, injected_version, label);
CREATE INDEX IF NOT EXISTS idx_skill_events_session
    ON qd_skill_selection_events(session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS qd_skill_feedback (
    skill_id        VARCHAR(100) NOT NULL,
    version         VARCHAR(80)  NOT NULL,
    eligible_count  INTEGER NOT NULL DEFAULT 0,
    correct_count   INTEGER NOT NULL DEFAULT 0,
    partial_count   INTEGER NOT NULL DEFAULT 0,
    incorrect_count INTEGER NOT NULL DEFAULT 0,
    excluded_counts JSONB NOT NULL DEFAULT '{}',
    weight          DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    uncertainty     JSONB NOT NULL DEFAULT '{}',
    policy_version  VARCHAR(40) NOT NULL DEFAULT '',
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (skill_id, version)
);

-- ───────────────────────────────────────────────────────────────────────
-- 9. qd_agent_decision_calibration —— 决策阈值校准（market 维度）
-- ───────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qd_agent_decision_calibration (
    id                          SERIAL PRIMARY KEY,
    market                      VARCHAR(50) NOT NULL,
    buy_threshold               DECIMAL(10,4) NOT NULL,
    sell_threshold              DECIMAL(10,4) NOT NULL,
    min_consensus_abs_override  DECIMAL(10,4) NOT NULL,
    quality_hold_threshold      DECIMAL(10,4) NOT NULL,
    validated_at                TIMESTAMP DEFAULT NOW(),
    created_at                  TIMESTAMP DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_agent_decision_calibration_market_validated_at
    ON qd_agent_decision_calibration (market, validated_at DESC);
COMMENT ON TABLE qd_agent_decision_calibration IS 'Agent 决策阈值校准（market 维度，盘后自动迭代）';