# -*- coding: utf-8 -*-
"""
Store — qd_agent_traces 树形持久化层（替代旧 qd_evaluations）。

职责：
  save_tree(node)   → 将整棵 EvalNode 树写入 qd_agent_traces（含所有子节点）
  query_roots(...)   → 查询根节点列表（分页/过滤）
  update_verify(...) → 回溯时写入验证结果
  get_skill_weights() → 获取 Skill 历史权重
  get_factor_weights() → 获取因子权重

注（P3-15，2026-12-19）：`load_tree`/`_row_to_node`/`query_cached_tools`/
`get_eval_stats` 长期零调用方（仅 `chain/__init__` 导出），已删除。

一张表存一棵树，用 parent_id 自引用。
root_id 字段冗余存储根节点 id，方便快速查整棵树。
"""
from __future__ import annotations

import json
import os
import re
from ..log import logger
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from .schema import EvalNode
def _list_to_pg_array(items: list) -> str:
    """将 Python list 转为 PostgreSQL TEXT[] 格式。

    ['a', 'b', 'c'] → '{a,b,c}'
    需要转义的字符会被正确处理。
    """
    escaped = []
    for item in items:
        s = str(item).replace("\\", "\\\\").replace('"', '\\"')
        escaped.append(f'"{s}"')
    return "{" + ",".join(escaped) + "}"
# 写入

_TRACE_COLUMNS_ENSURED = False


def _ensure_trace_columns(cur) -> None:
    """幂等补齐 qd_agent_traces 的新增列（F10：cached_tokens）。

    仓库无增量 migration runner（`migrations/*.sql` 仅在 docker 首次起容器时
    经 docker-entrypoint-initdb.d 执行）⇒ 沿用既有惯例：应用内
    `ADD COLUMN IF NOT EXISTS` + fail-open。缺列会让**整条 INSERT 报错**
    （见 `migrations/qd_traces.sql` 对 plan 列的注释：声明了却静默断链），
    故在首次写入前前置保障一次（进程级 flag，成功/失败都只试一次）。
    """
    global _TRACE_COLUMNS_ENSURED
    if _TRACE_COLUMNS_ENSURED:
        return
    # P2-2（2026-12-20）：ALTER 失败会中止整个事务（psycopg2 异常即事务边界），
    # 后续 INSERT 全部 InFailedSqlTransaction、整棵树静默丢失。用 SAVEPOINT
    # 把补列失败限制在局部，回滚后继续按旧库写入。
    try:
        cur.execute("SAVEPOINT qd_trace_add_cached_tokens")
        try:
            cur.execute("ALTER TABLE qd_agent_traces "
                        "ADD COLUMN IF NOT EXISTS cached_tokens integer")
            cur.execute("RELEASE SAVEPOINT qd_trace_add_cached_tokens")
        except Exception as e:
            cur.execute("ROLLBACK TO SAVEPOINT qd_trace_add_cached_tokens")
            logger.warning("[Store] 补列 cached_tokens 失败(按旧库继续): %s", e)
    except Exception as e:
        logger.warning("[Store] 补列 SAVEPOINT 不可用(按旧库继续): %s", e)
    _TRACE_COLUMNS_ENSURED = True


def save_tree(root: EvalNode, run_key: Optional[str] = None) -> Optional[int]:
    """将整棵 EvalNode 树写入 qd_agent_traces。

    Args:
        run_key: 本次 run 的稳定标识（qd_agent 每 run 生成一次）。同一 run 的
            **续跑轮**会带同一个 run_key ⇒ 找到首轮 root 后**合并**进去
            （子步挂到该 root 下、摘要字段以最后一轮为准、token 累加），
            而不是每轮新开一棵树。缺省 None ⇒ 旧行为（每轮独立 root）。

    递归写入：根节点 → skill 子节点 → tool 叶子节点。
    已有 id 的节点做 UPDATE，没有的做 INSERT。

    Returns:
        root_id（根节点的数据库 id；合并时为首轮 root），失败返回 None
    """
    from app.utils.db import get_db_connection

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            _ensure_trace_columns(cur)
            _merged = _find_root_by_run_key(cur, run_key) if run_key else None
            if _merged:
                root_id = _merge_round(cur, root, _merged["id"], run_key)
                conn.commit()
                logger.info("[Store] 续跑轮合并到原 root_id=%d round_steps=%d",
                            root_id, len(root.children))
                return root_id
            if run_key:
                if not isinstance(root.factors, dict):
                    root.factors = {}
                root.factors["run_key"] = run_key
            root_id = _save_node(cur, root, parent_id=None, root_id=None,
                                 root_exec_date=root.exec_date or date.today())
            conn.commit()
            logger.info("[Store] 保存决策树 root_id=%d stock=%s chain=%s children=%d",
                        root_id, root.stock_code, root.name, len(root.children))
            return root_id
    except Exception as e:
        logger.error("[Store] 保存决策树失败: %s", e, exc_info=True)
        return None


def _find_root_by_run_key(cur, run_key: str):
    """按 `factors->>'run_key'` 找同 run 的首轮 root（无索引：root 行极少）。"""
    try:
        cur.execute("""
            SELECT id FROM qd_agent_traces
            WHERE parent_id IS NULL AND layer = 'chain'
              AND factors->>'run_key' = %s
            ORDER BY id ASC LIMIT 1
        """, (str(run_key),))
        return cur.fetchone()
    except Exception as e:  # noqa: BLE001 —— 合并失败退回"每轮独立 root"
        logger.debug("[Store] run_key 查询不可用(按独立 root 继续): %s", e)
        return None


def _merge_round(cur, root: EvalNode, root_id: int, run_key: str) -> int:
    """把续跑轮并入首轮 root：子步追加 + 摘要更新 + token 累加。

    【为什么以最后一轮摘要为准】root 行代表"这一问的最终答复"，续跑轮才是
    用户真正看到的结论；历史轮次的过程保留在子步里（analysis 各自独立）。
    【为什么 token 累加】一轮 3 次回炉的消耗都算这一问的成本，否则评估侧
    只能看到最后一轮的零头。
    """
    cur.execute("SELECT COALESCE(MAX(step_order), 0) AS mx FROM qd_agent_traces "
                "WHERE root_id = %s", (root_id,))
    _row = cur.fetchone() or {}
    offset = int(_row.get("mx") or 0)
    for i, child in enumerate(root.children):
        child.step_order = offset + i + 1
        _save_node(cur, child, parent_id=root_id, root_id=root_id,
                   root_exec_date=root.exec_date or date.today())
    # 摘要字段以本轮为准；token 累加；factors 合并（保留 run_key 与卡片并集）
    _factors = root.factors if isinstance(root.factors, dict) else {}
    cur.execute("SELECT factors, total_tokens, cached_tokens, elapsed_ms "
                "FROM qd_agent_traces WHERE id = %s", (root_id,))
    old = cur.fetchone() or {}
    _of = old.get("factors")
    if isinstance(_of, str):
        try:
            _of = json.loads(_of)
        except Exception:
            _of = {}
    _of = _of if isinstance(_of, dict) else {}
    merged = dict(_of)
    merged.update(_factors)
    merged["run_key"] = run_key
    for _k in ("cards_active", "cards_injected"):
        _u = list(dict.fromkeys([*(_of.get(_k) or []), *(_factors.get(_k) or [])]))
        if _u:
            merged[_k] = _u
    cur.execute("""
        UPDATE qd_agent_traces SET
            status=%s, direction=%s, action=%s, signal=%s, confidence=%s,
            score=%s, timeframe=%s, analysis=%s, output_summary=%s, plan=%s,
            factors=%s, stock_code=%s, stock_name=%s, data_source=%s,
            total_tokens=%s, cached_tokens=%s, elapsed_ms=%s
        WHERE id=%s
    """, (
        root.status, root.direction, root.action, root.signal, root.confidence,
        root.score, root.timeframe, root.analysis,
        (json.dumps(root.output_data, ensure_ascii=False) if root.output_data else None),
        root.plan, json.dumps(merged, ensure_ascii=False),
        str(root.stock_code or "")[:32], str(root.stock_name or "")[:64],
        root.data_source,
        (int(old.get("total_tokens") or 0) + int(root.total_tokens or 0)) or None,
        (int(old.get("cached_tokens") or 0) + int(root.cached_tokens or 0)) or None,
        float(old.get("elapsed_ms") or 0) + float(root.elapsed_ms or 0),
        root_id,
    ))
    return root_id
def _save_node(cur, node: EvalNode, parent_id: Optional[int], root_id: Optional[int],
               root_exec_date: Optional[date] = None) -> int:
    """递归保存单个节点及其子节点。"""
    # 子节点继承根节点的 exec_date，避免 NOT NULL 约束报错
    if node.exec_date is None:
        node.exec_date = root_exec_date or date.today()
    # factors 列是 JSONB，允许两种形态：
    #   ① List[Factor]（旧路径，需 .to_dict()）；
    #   ② dict（run 级元数据，如 cards_injected/cards_active —— 2026-12-21 起
    #      trace_collector 会把本轮生效/注入的卡写进根节点 factors）。
    # 旧实现无条件 `[f.to_dict() for f in node.factors]`，遇到 dict 会抛
    # AttributeError ⇒ 整棵决策树不落库（root_id=None），该轮 T+N 回评与卡片
    # 统计一并丢失（2026-12-21 实盘日志暴露）。这里按类型分派，并容忍 list 内
    # 混入裸 dict/str，避免再次因形态不一致整树丢失。
    _factors = node.factors
    if isinstance(_factors, dict):
        factors_json = json.dumps(_factors, ensure_ascii=False)
    elif isinstance(_factors, (list, tuple)):
        factors_json = json.dumps(
            [f.to_dict() if hasattr(f, "to_dict") else f for f in _factors],
            ensure_ascii=False)
    else:
        factors_json = "[]"
    output_json = json.dumps(node.output_data, ensure_ascii=False) if node.output_data else None
    input_json = json.dumps(node.input_params, ensure_ascii=False) if node.input_params else None
    # TEXT[] 列需要 PG 数组格式 '{a,b,c}'，不能用 JSON 格式 '["a","b","c"]'
    tools_pg_array = _list_to_pg_array(node.tools_called) if node.tools_called else None
    missing_pg_array = _list_to_pg_array(node.missing_data) if node.missing_data else None

    # 多标的对比 stock_code='600519,000858' 超 varchar(10) → 写库炸
    # （StringDataRightTruncation，决策树整棵丢掉）。应用侧截断 + 库列放宽双保险。
    _code = str(node.stock_code or "")[:32]
    _name = str(node.stock_name or "")[:64]

    if node.id is not None:
        # UPDATE
        cur.execute("""
            UPDATE qd_agent_traces SET
                parent_id=%s, root_id=%s, layer=%s, name=%s, step_order=%s,
                exec_date=%s, stock_code=%s, stock_name=%s,
                score=%s, direction=%s, action=%s, signal=%s, confidence=%s,
                timeframe=%s, factors=%s, output_summary=%s, analysis=%s,
                plan=%s, session_id=%s, user_query=%s, model=%s, total_tokens=%s,
                cached_tokens=%s,
                input_params=%s, tools_called=%s, missing_data=%s, data_source=%s,
                status=%s, error=%s, elapsed_ms=%s,
                exit_date=%s, exit_reason=%s, pnl_pct=%s, hold_days=%s,
                correct=%s, calibration=%s
            WHERE id=%s
            RETURNING id
        """, (
            parent_id, root_id, node.layer, node.name, node.step_order,
            node.exec_date, _code, _name,
            node.score, node.direction, node.action, node.signal, node.confidence,
            node.timeframe, factors_json, output_json, node.analysis,
            node.plan, node.session_id, node.user_query, node.model, node.total_tokens,
            node.cached_tokens,
            input_json, tools_pg_array, missing_pg_array, node.data_source,
            node.status, node.error, node.elapsed_ms,
            node.exit_date, node.exit_reason, node.pnl_pct, node.hold_days,
            node.correct, node.calibration,
            node.id,
        ))
        node_id = cur.fetchone()['id']
    else:
        # INSERT
        cur.execute("""
            INSERT INTO qd_agent_traces (
                parent_id, root_id, layer, name, step_order,
                exec_date, stock_code, stock_name,
                score, direction, action, signal, confidence,
                timeframe, factors, output_summary, analysis,
                plan, session_id, user_query, model, total_tokens, cached_tokens,
                input_params, tools_called, missing_data, data_source,
                status, error, elapsed_ms,
                exit_date, exit_reason, pnl_pct, hold_days,
                correct, calibration
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s
            ) RETURNING id
        """, (
            parent_id, root_id, node.layer, node.name, node.step_order,
            node.exec_date, _code, _name,
            node.score, node.direction, node.action, node.signal, node.confidence,
            node.timeframe, factors_json, output_json, node.analysis,
            node.plan, node.session_id, node.user_query, node.model, node.total_tokens,
            node.cached_tokens,
            input_json, tools_pg_array, missing_pg_array, node.data_source,
            node.status, node.error, node.elapsed_ms,
            node.exit_date, node.exit_reason, node.pnl_pct, node.hold_days,
            node.correct, node.calibration,
        ))
        node_id = cur.fetchone()['id']

    node.id = node_id
    if root_id is None:
        root_id = node_id
        cur.execute("UPDATE qd_agent_traces SET root_id=%s WHERE id=%s", (root_id, node_id))

    # 递归保存子节点（传递 root_exec_date 保证子节点有 exec_date）
    for i, child in enumerate(node.children):
        child.step_order = i + 1
        _save_node(cur, child, parent_id=node_id, root_id=root_id,
                   root_exec_date=node.exec_date)

    return node_id


# 查询

def query_roots(
    stock_code: str = None,
    chain_id: str = None,
    since: date = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """查询根节点列表（不加载子节点，仅摘要信息）。"""
    from app.utils.db import get_db_connection

    conditions = ["parent_id IS NULL"]
    params = []

    if stock_code:
        conditions.append("stock_code = %s")
        params.append(stock_code)
    if chain_id:
        conditions.append("name = %s")
        params.append(chain_id)
    if since:
        conditions.append("exec_date >= %s")
        params.append(since)

    where = " AND ".join(conditions)
    params.extend([limit, offset])

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT id, exec_date, stock_code, stock_name, name,
                       score, action, direction, confidence, timeframe, status, created_at
                FROM qd_agent_traces
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
            """, params)

            return [
                {
                    "id": row['id'],
                    "exec_date": row['exec_date'].isoformat() if row['exec_date'] else None,
                    "stock_code": row['stock_code'], "stock_name": row['stock_name'],
                    "chain_id": row['name'], "score": row['score'], "action": row['action'],
                    "direction": row['direction'], "confidence": row['confidence'],
                    "timeframe": row['timeframe'], "status": row['status'],
                    "created_at": row['created_at'].isoformat() if row['created_at'] else None,
                }
                for row in cur.fetchall()
            ]
    except Exception as e:
        logger.error("[Store] 查询根节点失败: %s", e)
        return []
def query_pending_verify(days_old: int = 1, limit: int = 0) -> List[Dict[str, Any]]:
    """查询待验证的根节点（exit_date IS NULL 且足够老）。

    **每个视界独立配额**（2026-12-21 用户裁定）：T+1/T+3/T+5 各取前 N 条，
    总上限 = 3×N（另有"非三视界"的老数据单独一组）。旧实现用全局 LIMIT，
    T+3/T+5 的未成熟行会占满槽位把 T+1 挤出队列（饿死）。

    limit=0 ⇒ 读 env `QD_EVAL_PENDING_PER_HORIZON`（默认 100）。
    """
    from app.utils.db import get_db_connection

    if not limit:
        try:
            limit = int(os.getenv("QD_EVAL_PENDING_PER_HORIZON", "") or 100)
        except (TypeError, ValueError):
            limit = 100
    cutoff = date.today() - timedelta(days=days_old)

    # 毒丸治理（审计  断点C）：
    # 退市/长期停牌股取不到 K 线，evaluator 跳过且不写 exit_date，这些记录每天重新
    # 入选且按 exec_date ASC 永远排队头；LIMIT 槽位被占满后新记录饿死。
    # error 列复用现有字段累计评估失败（'eval_failed:N' 前缀，由 evaluator 写入），
    # 连续失败 >= 5 次置 status='unverifiable' 出队，不新增表结构。
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_agent_traces SET status = 'unverifiable'
                WHERE parent_id IS NULL
                  AND exit_date IS NULL
                  AND status = 'ok'
                  AND exec_date <= %s
                  AND error ~ '^eval_failed:'
                  AND (regexp_match(error, '^eval_failed:(\\d+)'))[1]::int >= 5
            """, (cutoff,))
            # stock_code 为空的记录**永不可验证**（K 线恒拒绝"codes 不能
            # 为空"），属永久毒丸——不等 5 次失败计数，直接出队。实测盘后验证对 125+
            # 条空 code 记录逐条刷"K线返回错误: codes 不能为空"却从不计入统计。
            cur.execute("""
                UPDATE qd_agent_traces SET status = 'unverifiable'
                WHERE parent_id IS NULL
                  AND exit_date IS NULL
                  AND status = 'ok'
                  AND COALESCE(stock_code, '') = ''
            """)
            conn.commit()

            cur.execute("""
                WITH ranked AS (
                    SELECT id, exec_date, stock_code, stock_name, name, action,
                           timeframe, factors->>'expect' AS expect,
                           ROW_NUMBER() OVER (
                               PARTITION BY COALESCE(timeframe, '')
                               ORDER BY exec_date ASC) AS rn
                      FROM qd_agent_traces
                     WHERE parent_id IS NULL
                       AND exit_date IS NULL
                       AND status = 'ok'
                       AND COALESCE(stock_code, '') <> ''
                       AND exec_date <= %s
                       -- 视界粗过滤：自然日近似交易日，挡掉明显未成熟的行
                       -- （它们不写 exit_date，每天重新入队会占满配额）。
                       AND (
                         COALESCE(timeframe, '') NOT IN ('T+1', 'T+3', 'T+5')
                         OR timeframe = 'T+1'
                         OR (timeframe = 'T+3' AND exec_date <= %s::date - 3)
                         OR (timeframe = 'T+5' AND exec_date <= %s::date - 5)
                       )
                )
                SELECT id, exec_date, stock_code, stock_name, name, action,
                       timeframe, expect
                  FROM ranked
                 WHERE rn <= %s
                 ORDER BY timeframe, exec_date ASC
            """, (cutoff, date.today(), date.today(), limit))

            return [
                {
                    "id": row['id'], "exec_date": row['exec_date'],
                    "stock_code": row['stock_code'], "stock_name": row['stock_name'],
                    "chain_id": row['name'], "action": row['action'],
                    "timeframe": row['timeframe'],
                    # up/down/either 或 None（未声明 ⇒ 走旧方向三态）
                    "expect": row['expect'],
                }
                for row in cur.fetchall()
            ]
    except Exception as e:
        logger.error("[Store] 查询待验证节点失败: %s", e)
        return []
# 回溯验证写入

# [AUDIT-MASK:C1|] 与下方 update_skill_verify 为配对写回（root 层/skill 层），
# 结构相似属分层设计，勿合并。
def update_verify_results(
    root_id: int,
    exit_date: date = None,
    exit_reason: str = "",
    pnl_pct: float = None,
    hold_days: int = None,
    correct: bool = None,
):
    """写入根节点的验证结果。

    【P1 写保护】`correct`/`calibration` **只由本函数与 update_skill_verify 写入**
    （golden test 锁定）；verify_node/claims 结论只进独立字段，不得回写此处。

    2026-09-24（提智三波 T1）：写入定论后顺带回填案例库延迟标签（只读 correct，
    只改 pending 行，fail-open）——案例记忆的 outcome 就在这里从 pending 转正/转误。
    """
    from app.utils.db import get_db_connection

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_agent_traces SET
                    exit_date = %s, exit_reason = %s,
                    pnl_pct = %s, hold_days = %s, correct = %s
                WHERE id = %s AND parent_id IS NULL
            """, (exit_date, exit_reason, pnl_pct, hold_days, correct, root_id))
            conn.commit()
    except Exception as e:
        logger.error("[Store] 写入验证结果失败 root_id=%d: %s", root_id, e)
        return
    # 延迟标签回填（T1）：失败不影响验证主链
    try:
        from ..utils.case_memory import backfill_by_root
        backfill_by_root(root_id, correct, t_plus_n=pnl_pct)
    except Exception as e:
        logger.warning("[Store] 案例标签回填跳过 root_id=%d: %s", root_id, e)
def update_skill_verify(root_id: int, actual_direction: str):
    """回溯时逐层验证：更新每个 skill 子节点的 correct。

    三值逻辑：
      - neutral 预测 → correct = NULL（不参与统计）
      - correct/wrong → 正常写入
    """
    from .schema import is_direction_correct
    from app.utils.db import get_db_connection

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, direction, score
                FROM qd_agent_traces
                WHERE root_id = %s AND layer = 'skill' AND status = 'ok'
            """, (root_id,))

            # ★ 行是 RealDictRow（app.utils.db 游标 = RealDictCursor），按列名取。
            #   曾写成 `for step_id, direction, score in cur.fetchall()` ——解包出来是
            #   列名字符串，UPDATE ... WHERE id = 'id' 直接报类型错 → 整个 except 吞掉，
            #   结果 skill 层 correct **一条都没写进去**（实测 237 行 correct 全 NULL）。
            for _srow in cur.fetchall():
                step_id = _srow["id"]
                direction = _srow["direction"]
                score = _srow["score"]
                if not direction:
                    continue

                verdict = is_direction_correct(direction, actual_direction)

                if verdict == "neutral":
                    cur.execute("""
                        UPDATE qd_agent_traces SET
                            correct = NULL, calibration = 1.0
                        WHERE id = %s
                    """, (step_id,))
                    continue

                correct = verdict == "correct"
                calibration = 1.0
                if score is not None:
                    confidence = abs(score - 50) / 50.0
                    calibration = round(1.0 + confidence * 0.05, 4)

                cur.execute("""
                    UPDATE qd_agent_traces SET correct = %s, calibration = %s
                    WHERE id = %s
                """, (correct, calibration, step_id))

            conn.commit()
    except Exception as e:
        logger.error("[Store] 更新 skill 验证失败 root_id=%d: %s", root_id, e)
# 权重查询
# 统一权重表：qd_agent_weights（layer='skill' / layer='factor'）
# evaluator.update_skill_weights() 自动同步 registry：
#   - 新 Skill 自动 INSERT 工厂默认值
#   - registry 删除的 Skill 保留但标记
#   - 增删 Skill 零维护

# 链名归一 SQL 版（evaluator chain 层权重聚合按链名同键的唯一推导入口）

def _sql_chain_norm(col: str) -> str:
    """链名归一 SQL 版（2026-09-30，与 domain_registry.normalize_chain_name 同语义近似：
    剥 4~6 位实体数字段及相邻 '+'，压缩并清首尾 '+'）。

    链名归一上线后新旧行键不同（stock+analyze+600929 vs stock+analyze），
    按链名匹配的权重聚合面两侧必须同键，否则切换点起链权重断账
    （活消费方：evaluator.update_chain_weights 的 chain 层 win_rate 聚合；
    2026-10-22 随「用户反馈惩罚」集群删除，docstring 里的惩罚计数/最近根节点
    两个旧消费面已不存在）。
    """
    return ("trim('+' from regexp_replace(regexp_replace(lower(" + col + "), "
            "'\\+?\\d{4,6}', '', 'g'), '\\++', '+', 'g'))")


def upsert_weight(cur, sql: str, params: tuple) -> Optional[dict]:
    """DAO：qd_agent_weights 表 INSERT——**idless 表必须自带 RETURNING**
    （方案 P4-6 收口约定；游标兼容层 app.utils.db_postgres 对"简单 INSERT…VALUES"
    自动追加 RETURNING id，而本表无 id 列 ⇒ 不自带即 UndefinedColumn 整段回滚）。
    调用方只传 SQL（含 RETURNING）+ params，fetch 由 DAO 持有——约定不再散落 6 处注释。
    返回 RETURNING 行（dict）或 None。
    """
    cur.execute(sql, params)
    row = cur.fetchone()
    return dict(row) if row else None


def get_skill_weights() -> Dict[str, float]:
    """从 qd_agent_weights 获取 Skill 权重。"""
    from app.utils.db import get_db_connection
    weights = {}
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT name, weight FROM qd_agent_weights WHERE layer = 'skill'")
            for row in cur.fetchall():
                weights[row["name"]] = row["weight"]
    except Exception as e:
        logger.warning("[Store] 获取 Skill 权重失败: %s", e)
    return weights
def get_tool_weights() -> Dict[str, float]:
    """从 qd_agent_weights 获取工具权重（layer='tool'，2026-09-15 与 skill/factor 同表）。"""
    from app.utils.db import get_db_connection
    weights = {}
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT name, weight FROM qd_agent_weights WHERE layer = 'tool'")
            for row in cur.fetchall():
                weights[row["name"]] = row["weight"]
    except Exception as e:
        logger.warning("[Store] 获取工具权重失败: %s", e)
    return weights


def get_factor_weights(skill_name: str = None) -> Dict[str, float]:
    """从 qd_agent_weights 获取因子权重。"""
    from app.utils.db import get_db_connection
    weights = {}
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if skill_name:
                cur.execute("""
                    SELECT name, weight FROM qd_agent_weights
                    WHERE layer = 'factor' AND skill_name = %s AND sample_count >= 5
                """, (skill_name,))
            else:
                cur.execute("""
                    SELECT name, weight FROM qd_agent_weights
                    WHERE layer = 'factor' AND sample_count >= 5
                """)
            # 行是 RealDictRow，按键取（按位置解包会拿到列名字符串）
            for _wrow in cur.fetchall():
                weights[_wrow["name"]] = _wrow["weight"]
    except Exception as e:
        logger.warning("[Store] 获取因子权重失败: %s", e)
    return weights


def get_brew_states() -> list:
    """读取全部酿造状态（重设计 §2.5）——P4-4 第一步：读 `qd_brew_state`
    新表（键=name：酿造节拍行 <chain> 与修订行 revise:<skill> 同表承载）。

    返回 [{chain_name, last_brew_date(date), fail_streak(int)}]。
    fail_streak 专列（weight 列复用 fail_streak 的旧语义污染已拆出）。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT key, last_brew_date, fail_streak
                FROM qd_brew_state
                WHERE key NOT LIKE 'revise:%%'
            """)
            rows = []
            for r in cur.fetchall():
                rows.append({
                    "chain_name": r["key"],
                    "last_brew_date": r["last_brew_date"].date() if r["last_brew_date"] else None,
                    "fail_streak": int(r["fail_streak"] or 0),
                })
            cur.close()
            return rows
    except Exception as e:
        logger.warning("[Store] 酿造状态读取失败: %s", e)
        return []


def set_brew_state(chain_name: str, last_brew_date=None, fail_streak: int = 0) -> None:
    """写/更新一条酿造状态（幂等 upsert）——P4-4 第一步：写 `qd_brew_state` 新表。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_brew_state
                    (key, last_brew_date, fail_streak, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    fail_streak = EXCLUDED.fail_streak,
                    last_brew_date = EXCLUDED.last_brew_date,
                    updated_at = NOW()
            """, (chain_name, last_brew_date, fail_streak))
            conn.commit()
            cur.close()
    except Exception as e:
        logger.error("[Store] 酿造状态写入失败 chain=%s: %s", chain_name, e)


# 酿造触发阈值（重设计 §2.5；单一事实源，消费方：skill_brewer）
BREW_MIN_SIGNAL = 3.0        # 信号分下限 ≈ 3 次验证正确
BREW_WIN_RATE_FLOOR = 0.7    # 正确率闸门
BREW_CONFIDENCE_CAP = 10     # 置信缩放分母（verified 达此值后不再增益）


def _normalize_chain_name(raw: str) -> str:
    """链名归一（双路径兼容）：剥实体码，同构链（不同标的）归同一键。"""
    from ..domain_registry import normalize_chain_name
    return normalize_chain_name(raw)


def _merge_chain_rows(rows: List[dict]) -> List[dict]:
    """按归一链名合并聚合行（2026-09-30，技能通用性修复）。

    历史链名把股票代码写进了 noun 槽（stock+analyze+600929），按原始 name
    聚合/筛选会让每只股票各产一个候选 → 酿出绑定单股的 skill。归一后合并
    （runs/falsified/verified 求和，days_span/last_date 取大，sample_root_id 取小），
    同构链只产一个通用候选。
    """
    merged: Dict[str, dict] = {}
    for r in rows or ():
        key = _normalize_chain_name(str(r.get("chain_name") or ""))
        if not key:
            continue
        m = merged.get(key)
        if m is None:
            m = dict(r)
            m["chain_name"] = key
            merged[key] = m
            continue
        for k in ("runs", "falsified", "verified_correct", "verified_total"):
            if k in m and k in r:
                m[k] += r[k]
        if "days_span" in m and "days_span" in r:
            m["days_span"] = max(m.get("days_span") or 0, r.get("days_span") or 0)
        if r.get("last_date") and (not m.get("last_date") or r["last_date"] > m["last_date"]):
            m["last_date"] = r["last_date"]
        if r.get("sample_root_id") and (not m.get("sample_root_id")
                                        or r["sample_root_id"] < m["sample_root_id"]):
            m["sample_root_id"] = r["sample_root_id"]
    return list(merged.values())


def query_brew_ready(min_signal: float = BREW_MIN_SIGNAL, limit: int = 5) -> list:
    """信号就绪的酿造候选（重设计 §2.5 触发策略 v2，2026-09-19）。

    与 query_brew_candidates 的区别：本函数按**合成信号分**排序与过滤——
      signal = verified_correct × win_rate × min(1, verified/BREW_CONFIDENCE_CAP)
    - verified_correct 只数 correct=TRUE（NULL 不计，与 §7.18.6 语义一致）；
    - win_rate < BREW_WIN_RATE_FLOOR 的链直接拒绝（坏编排不固化）；
    - 置信缩放防"一夜爆量"（同市况样本不泛化）。
    不含 unknown 链、要求可回测标的（与 query_brew_candidates 同口径）。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            # 表达式内联（_sql_chain_norm 生成的是内联 SQL 片段——非 DB 函数调用；
            # 旧实现当 DB 函数调用 ⇒ UndefinedFunction 整段查询失败、酿造候选面静默死）。
            # 现 Python 侧生成表达式并插值进 SQL（占位符替换，非函数调用）。
            _chn = _sql_chain_norm("t.name")
            cur.execute(
                """
                -- BUG-9 序修（2026-12-15）：GROUP BY 归一前置——变体链
                -- （stock+analyze+600929 vs stock+analyze）在 LIMIT 前坍缩同一键。
                SELECT __CHN__ AS chain_name,
                       COUNT(*) AS runs,
                       COUNT(*) FILTER (WHERE t.correct IS FALSE) AS falsified,
                       COUNT(*) FILTER (WHERE t.correct) AS verified_correct,
                       COUNT(*) FILTER (WHERE t.correct IS NOT NULL) AS verified_total,
                       MAX(t.exec_date) AS last_date,
                       MIN(t.id) AS sample_root_id
                FROM qd_agent_traces t
                WHERE t.layer = 'chain' AND t.status = 'ok'
                  AND t.stock_code IS NOT NULL AND t.stock_code <> ''
                  AND position('unknown' in t.name) = 0
                GROUP BY __CHN__
                HAVING COUNT(*) FILTER (WHERE t.correct) >= 1
                   AND (COUNT(*) FILTER (WHERE t.correct))::float
                       / GREATEST(COUNT(*) FILTER (WHERE t.correct IS NOT NULL), 1)
                       >= %s
                ORDER BY runs DESC
                LIMIT %s
                """
                .replace("__CHN__", _chn),
                (BREW_WIN_RATE_FLOOR, limit))
            rows = [dict(r) for r in cur.fetchall()]
            cur.close()
            rows = _merge_chain_rows(rows)   # 实体码链归一合并
            out = []
            for r in rows:
                wr = (r["verified_correct"] / r["verified_total"]) if r["verified_total"] else 0.0
                confidence = min(1.0, r["verified_correct"] / BREW_CONFIDENCE_CAP)
                r["win_rate"] = round(wr, 4)
                r["signal"] = round(r["verified_correct"] * wr * confidence, 3)
                if r["signal"] >= min_signal:
                    out.append(r)
            out.sort(key=lambda x: -x["signal"])
            return out[:limit]
    except Exception as e:
        logger.warning("[Store] 信号候选查询失败: %s", e)
        return []


def query_brew_candidates(min_runs: int = 5, max_falsified_ratio: float = 0.3,
                          min_days_span: int = 0, limit: int = 5) -> list:
    """技能酿造候选（2026-09-18，用户方案：高频且验证效果好的节点树 → 酿成 Skill）。

    按 chain_name 聚合 qd_agent_traces 根节点，筛选：
      - runs >= min_runs（高频：问得多的链才值得固化）；
      - 被回测证伪（correct=FALSE）占比 <= max_falsified_ratio（效果好：未被证伪/证伪少）；
      - 跨天数 >= min_days_span（0 = 不要求；用户提的"7 天周期"由调用方按 last_date 控制）。
    返回候选列表（含代表 run 的 root_id，供酿造器拉节点树明细），按 runs 降序。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT t.name AS chain_name,
                       COUNT(*) AS runs,
                       COUNT(*) FILTER (WHERE t.correct IS FALSE) AS falsified,
                       COUNT(*) FILTER (WHERE t.correct) AS verified_correct,
                       COUNT(DISTINCT t.exec_date) AS days_span,
                       MAX(t.exec_date) AS last_date,
                       MIN(t.id) AS sample_root_id
                FROM qd_agent_traces t
                WHERE t.layer = 'chain' AND t.status = 'ok'
                  AND t.stock_code IS NOT NULL AND t.stock_code <> ''
                  AND position('unknown' in t.name) = 0   -- 不可归类链无酿造价值（LIKE 通配符会撞 psycopg2 占位符解析）
                GROUP BY t.name
                HAVING COUNT(*) >= %s
                   AND (COUNT(*) FILTER (WHERE t.correct IS FALSE))::float
                       / GREATEST(COUNT(*) FILTER (WHERE t.correct IS NOT NULL), 1)
                       <= %s
                   AND COUNT(DISTINCT t.exec_date) >= %s
                ORDER BY runs DESC
                LIMIT %s
            """, (min_runs, max_falsified_ratio, min_days_span, limit))
            rows = cur.fetchall()
            cur.close()
            return _merge_chain_rows([dict(r) for r in rows])   # 实体码链归一合并
    except Exception as e:
        logger.warning("[Store] 酿造候选查询失败: %s", e)
        return []

def get_run_tree_digest(root_id: int, max_children: int = 12) -> Optional[dict]:
    """取一条 run 的节点树摘要（酿造原料）：task/plan + 各步骤的执行日志摘要。

    注意 tools_called 里记的是 python_interpreter 占位（CodeAgent 形态），真实步骤
    线索在 output_summary 的 Execution logs 里——原样交给 LLM 编译，由它从日志推断
    每步做了什么、用了什么工具。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT name, user_query, plan, tools_called, stock_name FROM qd_agent_traces WHERE id = %s
            """, (root_id,))
            root = cur.fetchone()
            if not root:
                cur.close()
                return None
            cur.execute("""
                SELECT name, status, output_summary FROM qd_agent_traces
                WHERE root_id = %s AND layer <> 'chain' ORDER BY id LIMIT %s
            """, (root_id, max_children))
            steps = []
            for r in cur.fetchall():
                os_ = r["output_summary"]
                if isinstance(os_, dict):
                    txt = str(os_.get("result") or os_)[:400]
                else:
                    txt = str(os_)[:400]
                steps.append({"step": r["name"], "status": r["status"], "log": txt})
            cur.close()
            return {
                "chain_name": root["name"],
                "user_query": root["user_query"] or "",
                "plan": (root["plan"] or "")[:1500],
                "tools_called": root["tools_called"] or [],
                "stock_name": root["stock_name"] or "",
                "steps": steps,
            }
    except Exception as e:
        logger.warning("[Store] 节点树摘要查询失败 root=%s: %s", root_id, e)
        return None

# [AUDIT-MASK:B2|] 死代码实锤：仅定义+chain/__init__ 导出，全 backend 零生产调用方
# （现役通道 = get_tool_weights + 调用方 <0.7 过滤）。统一清理阶段连同导出项删除。
def query_low_weight_tools(min_appearances: int = 5, max_win_rate: float = 0.4) -> set:
    """聚合 qd_agent_traces，返回低权重工具集合。

    工具出现次数 >= min_appearances 且所在链路 win_rate < max_win_rate → 低权重。
    结果缓存 10 分钟，避免每次调用都聚合。
    """
    from app.utils.db import get_db_connection
    import time

    # 简单内存缓存
    cache_key = f"{min_appearances}_{max_win_rate}"
    if not hasattr(query_low_weight_tools, '_cache'):
        query_low_weight_tools._cache = {}
    cached = query_low_weight_tools._cache.get(cache_key)
    if cached and time.time() - cached[1] < 600:
        return cached[0]

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT child.name
                FROM qd_agent_traces child
                JOIN qd_agent_traces root ON child.root_id = root.id
                WHERE child.layer = 'tool'
                  AND root.layer = 'chain'
                  AND root.correct IS NOT NULL
                GROUP BY child.name
                HAVING COUNT(*) >= %s
                   AND AVG(CASE WHEN root.correct THEN 1.0 ELSE 0.0 END) < %s
            """, (min_appearances, max_win_rate))
            result = {row['name'] for row in cur.fetchall()}
            query_low_weight_tools._cache[cache_key] = (result, time.time())
            if result:
                logger.info("[Store] 低权重工具 (%d): %s", len(result), result)
            return result
    except Exception as e:
        logger.warning("[Store] 查询工具权重失败: %s", e)
        return set()


def get_delta_digest(chain_name: str, since_date=None, since_root_id: int = None,
                     max_children: int = 20) -> Optional[dict]:
    """增量轨迹摘要（迭代修订原料，重设计 §2.6）。

    取该链自 since_date / since_root_id 以来（含 correct 两态）的 run 树摘要：
      - correct=TRUE 的 run → 供修订器提炼步骤/参数改进；
      - correct=FALSE 的 run → 供修订器把坑写进「注意事项」。
    都不传时取全部（与首酿原料同源）。
    since_root_id（2026-09-24，审计 A4）：修订原料按 SKILL.md 头部 `from root_id=NNN`
    截增量——旧实现调用方解析了 since_id 却零引用，每轮把全量历史反复喂给修订器
    （护栏 1「增量轨迹」名存实亡，重复强化/漂移）。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            conds = []
            params = [chain_name]
            if since_date:
                conds.append("AND t.exec_date >= %s")
                params.append(since_date)
            if since_root_id:
                conds.append("AND t.id > %s")
                params.append(since_root_id)
            extra = " ".join(conds)
            params.append(max_children)
            cur.execute(f"""
                SELECT t.id, t.user_query, t.plan, t.correct, t.exec_date,
                       t.output_summary
                FROM qd_agent_traces t
                WHERE t.layer = 'chain' AND t.name = %s AND t.status = 'ok'
                  AND t.stock_code IS NOT NULL AND t.stock_code <> ''
                  {extra}
                ORDER BY t.exec_date DESC
                LIMIT %s
            """, params)
            runs = []
            for r in cur.fetchall():
                os_ = r["output_summary"]
                txt = str(os_.get("result") or os_)[:400] if isinstance(os_, dict) else str(os_)[:400]
                runs.append({
                    "root_id": r["id"],
                    "user_query": r["user_query"] or "",
                    "plan": (r["plan"] or "")[:1200],
                    "correct": r["correct"],
                    "exec_date": str(r["exec_date"]),
                    "summary": txt,
                })
            cur.close()
            return {
                "chain_name": chain_name,
                "runs": runs,
                "n_correct": sum(1 for x in runs if x["correct"] is True),
                "n_falsified": sum(1 for x in runs if x["correct"] is False),
            }
    except Exception as e:
        logger.warning("[Store] 增量轨迹摘要失败 chain=%s: %s", chain_name, e)
        return None


# 修订状态行前缀（提智 0.3「拆行」方案，免 DDL）：修订状态独立存
# `layer='brew_state', name='revise:<skill_name>'` 行，与酿造节拍行（name=<chain>）彻底分开。
# 列语义单一（禁一列两用，审计 A2 的病根）：weight=low_streak、sample_count=revision、
# last_updated=修订时刻（评价过滤用）。键用 **skill_name**（与 layer='skill' 权重行同键）。
# 历史数据不迁移：旧实现把 revision/low_streak 塞进酿造行与 fail_streak 互踩（A2）、
# 且每轮被 maybe_revise 归零（A3）——旧值不可信，从零重新积累。
_REVISE_PREFIX = "revise:"


def get_skill_revision(skill_name: str) -> dict:
    """读取单个技能的修订状态（重设计 §2.6 护栏 5 用）。"""
    return get_skill_revisions().get(
        skill_name, {"revision": 0, "low_streak": 0, "revised_at": None})


def get_skill_revisions() -> Dict[str, dict]:
    """全部技能修订状态 → {skill_name: {revision, low_streak, revised_at}}。

    revised_at = 修订时刻（date）：evaluator 用它把评价样本截到**新版本产出**的 run
    （护栏 2「新版本重新积累」的另一半，2026-09-24）。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            # P4-4 第一步：修订行读 `qd_brew_state` 新表（revise:<skill> 行同表承载）
            cur.execute("""
                SELECT key, revision, fail_streak, last_brew_date
                FROM qd_brew_state
                WHERE key LIKE %s
            """, (_REVISE_PREFIX + "%",))
            out = {}
            for r in cur.fetchall():
                out[r["key"][len(_REVISE_PREFIX):]] = {
                    "revision": int(r["revision"] or 0),
                    "low_streak": int(r["fail_streak"] or 0),
                    "revised_at": r["last_brew_date"].date() if r["last_brew_date"] else None,
                }
            cur.close()
            return out
    except Exception as e:
        logger.warning("[Store] 修订状态读取失败: %s", e)
        return {}


def set_skill_revision(skill_name: str, revision: int, low_streak: int) -> None:
    """写修订状态（**修订事件**调用）：last_updated=修订时刻。

    判定事件（只改 low_streak）请用 set_skill_low_streak——本函数会刷新 last_updated，
    判定事件用它会让旧版本样本混进新评价（一列两用，禁）。
    """
    from app.utils.db import get_db_connection
    from datetime import date as _d
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            # P4-4 第一步：修订行写 `qd_brew_state` 新表（fail_streak/revision 专列）
            cur.execute("""
                INSERT INTO qd_brew_state
                    (key, last_brew_date, fail_streak, revision, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (key) DO UPDATE SET
                    fail_streak = EXCLUDED.fail_streak,
                    revision = EXCLUDED.revision,
                    last_brew_date = EXCLUDED.last_brew_date,
                    updated_at = EXCLUDED.updated_at
            """, (_REVISE_PREFIX + skill_name, _d.today(), low_streak, revision, _d.today()))
            conn.commit()
            cur.close()
    except Exception as e:
        logger.error("[Store] 修订状态写入失败 skill=%s: %s", skill_name, e)


def set_skill_low_streak(skill_name: str, low_streak: int) -> None:
    """只更新 low_streak（**判定事件**调用）：不动 sample_count/last_updated。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            # P4-4 第一步：修订行写 `qd_brew_state` 新表（fail_streak 专列）
            cur.execute("""
                INSERT INTO qd_brew_state
                    (key, fail_streak, revision)
                VALUES (%s, %s, 0)
                ON CONFLICT (key) DO UPDATE SET
                    fail_streak = EXCLUDED.fail_streak
            """, (_REVISE_PREFIX + skill_name, low_streak))
            conn.commit()
            cur.close()
    except Exception as e:
        logger.error("[Store] low_streak 写入失败 skill=%s: %s", skill_name, e)


def reset_skill_weight(skill_name: str) -> None:
    """护栏 2 真落地（2026-09-24，设计 §3.17）：修订完成 → 权重重置 1.0、sample_count 归零
    （新版本重新积累）。旧实现只有注释/文档承诺、无写入点（“声明了但没接线”）。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_agent_weights
                SET weight = 1.0, sample_count = 0
                WHERE layer = 'skill' AND name = %s
            """, (skill_name,))
            conn.commit()
            cur.close()
    except Exception as e:
        logger.error("[Store] 权重重置失败 skill=%s: %s", skill_name, e)


def get_skill_weight_rows() -> Dict[str, dict]:
    """skill 层权重行 → {name: {weight, sample_count}}（maybe_revise 判定“带最小样本”用）。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT name, weight, sample_count FROM qd_agent_weights WHERE layer = 'skill'")
            out = {r["name"]: {"weight": r["weight"], "sample_count": int(r["sample_count"] or 0)}
                   for r in cur.fetchall()}
            cur.close()
            return out
    except Exception as e:
        logger.warning("[Store] skill 权重行读取失败: %s", e)
        return {}


# 酿造/修订并发锁（提智 0.4；PG advisory lock 的免连接替代）
# eval worker 与手动入口（python -m ...skill_brewer）是两个进程，可能同时酿/修同一
# SKILL.md 与状态行。租约行（layer='run_lock'）原子抢占，TTL 过期自愈（进程崩溃不留死锁）。
def acquire_run_lock(lock_name: str, ttl_seconds: int = 1800) -> bool:
    """抢占式租约锁：成功返回 True；他人持有且未过期返回 False。
    P4-4 第一步：写 `qd_run_locks` 新表（TTL 运行时算：locked_at + lease_seconds）。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_run_locks
                    (lock_name, locked_at, lease_seconds)
                VALUES (%s, NOW(), %s)
                ON CONFLICT (lock_name) DO UPDATE SET
                    locked_at = NOW(),
                    lease_seconds = EXCLUDED.lease_seconds
                  WHERE qd_run_locks.locked_at
                        < NOW() - (%s || ' seconds')::interval
                RETURNING lock_name
            """, (lock_name, int(ttl_seconds), str(int(ttl_seconds))))
            got = cur.fetchone() is not None
            conn.commit()
            cur.close()
            return got
    except Exception as e:
        logger.warning("[Store] 运行锁获取失败（保守放行）: %s", e)
        return True   # 锁基础设施故障不阻断酿造（宁松勿卡，但留痕）


def release_run_lock(lock_name: str) -> None:
    """释放租约锁（删行；幂等）——P4-4：删 `qd_run_locks` 新表行。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM qd_run_locks WHERE lock_name = %s",
                        (lock_name,))
            conn.commit()
            cur.close()
    except Exception as e:
        logger.warning("[Store] 运行锁释放失败（TTL 会自愈）: %s", e)
