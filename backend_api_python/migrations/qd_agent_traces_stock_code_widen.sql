-- ═══════════════════════════════════════════════════════════════════════
-- qd_agent_traces stock_code / stock_name 列宽「只加宽、不收窄」守卫迁移
-- ═══════════════════════════════════════════════════════════════════════
-- 问题：
--   migrations/qd_traces.sql:34、agent_v3.sql:32、nanobot_agent.sql:25 里
--   qd_agent_traces.stock_code 定义为 VARCHAR(10)，但 chain/store.py 写入前按
--   `[:32]` 截断（注释称“库列放宽双保险”，实际迁移并未放宽）。
--   多标的 stock_code 如 '600519,000858'（11 字符）超 VARCHAR(10) 会触发
--   StringDataRightTruncation，save_tree 的 except fail-open 吞掉 ⇒ 整棵决策树丢失。
--   stock_name 列 VARCHAR(50) < store.py 的 `[:64]` 截断同理。目标列宽：32 / 64。
--
-- ⚠ 关键：本迁移**只在当前列更窄时加宽，绝不收窄**。
--   现实evid：当前线上库 qd_agent_traces 已是 VARCHAR(64)/VARCHAR(64)（手工加宽过），
--   若像旧稿那样无条件 ALTER ... VARCHAR(32)，会把 64 收窄到 32（有 >32 字符历史
--   值时甚至报错）。故用 DO 块按 information_schema 实际宽度判断，仅 c_len < 目标才 ALTER。
--   已是目标宽度或更宽（含 text/不限长）⇒ 跳过，等价 no-op。
--
-- 适用范围：仅服务**已存在的库**（仓库无增量 migration runner；migrations/*.sql 仅在
--   docker 空数据卷首启时经 docker-entrypoint-initdb.d 执行）。全新 Docker 部署由
--   chain_evaluation.sql 直接建表，无需本文件。
--   存量库手动执行一次：
--     psql "$DATABASE_URL" -f backend_api_python/migrations/qd_agent_traces_stock_code_widen.sql
--
-- 幂等：仅加宽分支可安全重复执行；已是宽列时全程 no-op。
-- ═══════════════════════════════════════════════════════════════════════

DO $$
DECLARE
    c_len int;
    n_len int;
BEGIN
    SELECT character_maximum_length INTO c_len
      FROM information_schema.columns
     WHERE table_schema = current_schema()
       AND table_name   = 'qd_agent_traces'
       AND column_name  = 'stock_code';
    IF c_len IS NOT NULL AND c_len < 32 THEN
        ALTER TABLE qd_agent_traces ALTER COLUMN stock_code TYPE VARCHAR(32);
        RAISE NOTICE 'qd_agent_traces.stock_code widened % -> 32', c_len;
    END IF;

    SELECT character_maximum_length INTO n_len
      FROM information_schema.columns
     WHERE table_schema = current_schema()
       AND table_name   = 'qd_agent_traces'
       AND column_name  = 'stock_name';
    IF n_len IS NOT NULL AND n_len < 64 THEN
        ALTER TABLE qd_agent_traces ALTER COLUMN stock_name TYPE VARCHAR(64);
        RAISE NOTICE 'qd_agent_traces.stock_name widened % -> 64', n_len;
    END IF;
END $$;