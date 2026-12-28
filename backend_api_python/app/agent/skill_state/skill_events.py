# -*- coding: utf-8 -*-
"""skill_state/skill_events.py — 技能选择事件链 + 漏斗观测（2026-10-19，阶段 4）。

对应 `tmp/skill_system_rework_implementation_plan_20261018.md` §6.2/§14.2：

  事件链（§6.2）：每请求一条 `qd_skill_selection_events`——候选、选中、注入、
    执行、标签**分状态**，不把"只被召回"记作技能使用；版本在选择时冻结
    （后续文件变更不改写历史事件）；关联 trace root；写入失败只记诊断，
    不阻塞用户请求（fail-soft）。
  漏斗（§14.2）：六阶段分开统计；零曝光/曝光未选中不是负向样本；排除态落
    `excluded`，**不计失败**。

本模块现职责 = **技能漏斗观测**（selection / injected / executed 落库 + `funnel_report`）。

2026-12-28 方案 A：`qd_skill_feedback` 影子链**写/读侧整体下线**——原
`finalize_label` / `ingest_trace_labels` / `aggregate_feedback` / `_shrink_weight` /
`feedback_detail` / `weight_of` / `feedback_snapshot` 全部删除（读口零调用方，
写侧只积累无人消费的数据）。表 `qd_skill_feedback` 保留但**不再写入**；版本级
效果反馈若需重启，按 §6.4/§6.5 重建设计，不要复活本模块的死代码。

红线沿用：
  - 开关走 env（QD_SKILL_EVENTS，脏值按开处理），不硬编码。
  - DB 访问函数内惰性 import + fail-soft + `_db()` 可 monkeypatch（测试注入）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from typing import Any, Dict, Optional, Sequence

#排序器版本（写入事件；复现实验按版本还原口径）
RANKER_VERSION = "lexical-topk-v1"
#候选索引版本（阶段 2 类型化索引首版）
INDEX_VERSION = "candidate-v1"

#计样本的成熟标签（correct/partial/incorrect）
SAMPLE_LABELS = ("correct", "partial", "incorrect")
#排除态：落 excluded，**不计失败**（§6.3.3/§14.2）
EXCLUDED_LABELS = ("pending", "undecidable", "data_missing",
                   "interrupted", "infra_failure", "unattributable")

#漏斗六阶段（§14.2：分开统计；零曝光/曝光未选中不是负向样本）
FUNNEL_STAGES = ("eligible_but_not_exposed", "exposed_not_selected",
                 "selected_not_injected", "injected_not_executed",
                 "executed_pending", "executed_labeled")


def enabled() -> bool:
    """事件链总开关（QD_SKILL_EVENTS，默认开；"0"/"false" 关）。

    关闭 ⇒ 所有写侧 no-op（漏斗读取同样返回空）。
    """
    return (os.getenv("QD_SKILL_EVENTS") or "1").strip().lower() \
        not in ("0", "false", "no", "off")


def query_fingerprint(query: str) -> str:
    """查询指纹：小写 + 剥除非词字符（标点/空白全去）后 SHA-256 前 16 hex。

    口径：指纹用于**分组统计**（同题复跑/漏斗归因），不是精确匹配 ⇒ 标点与
    空白差异必须归一掉（「分析 600519！」=「分析600519」）；下划线保留
    （工具名 get_kline 不并字）。确定性：同输入同输出。
    """
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", str(query or "").lower())
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


# DB 薄层（fail-soft；函数内惰性 import 便于测试注入）

def _db():
    from app.utils.db import get_db_connection
    return get_db_connection()


def _log_debug(msg: str, *args) -> None:
    try:
        from ..log import logger
        logger.debug(msg, *args)
    except Exception:
        pass


# 事件写入（§6.2）

def record_selection(*, request_id: str, session_id: str, query: str,
                     candidates: Sequence[dict], selected_skill_id: str = "",
                     selected_version: str = "",
                     index_version: str = INDEX_VERSION,
                     ranker_version: str = RANKER_VERSION) -> Optional[str]:
    """落一条选择事件（候选快照 + 选中 + 冻结版本）。返回 event_id；失败 ⇒ None。

    Args:
        candidates: [{skill_id, version, base_score, exposed, reasons}]——预选
            展示集与落选 eligible 的**完整快照**（漏斗 eligible_but_not_exposed
            的判据来源；未过门槛者不进 candidates）。
        selected_skill_id/version: planner 点名（预选 skill 字段）；空 = 未选中。
            版本必须在**选择时冻结**（调用方传 registry active_version）。
    """
    if not enabled():
        return None
    event_id = uuid.uuid4().hex
    try:
        with _db() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_skill_selection_events
                    (event_id, request_id, session_id, query_fingerprint,
                     index_version, ranker_version, candidates,
                     selected_skill_id, selected_version)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (event_id) DO NOTHING
            """, (event_id, str(request_id or "")[:80], str(session_id or "")[:80],
                  query_fingerprint(query), str(index_version or "")[:40],
                  str(ranker_version or "")[:40],
                  json.dumps(list(candidates or []), ensure_ascii=False),
                  str(selected_skill_id or "")[:100],
                  str(selected_version or "")[:80]))
            conn.commit()
            cur.close()
        return event_id
    except Exception as e:
        _log_debug("[SkillEvents] 选择事件写入失败（fail-soft，不阻塞请求）: %s", e)
        return None


def mark_injected(event_id: str, skill_id: str, version: str) -> bool:
    """标记实际注入的技能（可能来自 prefetch 关键词回落，非 planner 点名）。

    幂等：已注入 ⇒ no-op 成功（重复 worker 不双计）。
    """
    if not enabled() or not event_id:
        return False
    try:
        with _db() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE qd_skill_selection_events
                SET injected = TRUE, injected_skill_id = %s,
                    injected_version = %s, updated_at = NOW()
                WHERE event_id = %s AND injected = FALSE
            """, (str(skill_id or "")[:100], str(version or "")[:80], event_id))
            n = cur.rowcount
            conn.commit()
            cur.close()
        # n=0 ⇒ 已注入（WHERE injected=FALSE 不命中）——幂等，仍算成功
        return True
    except Exception as e:
        _log_debug("[SkillEvents] 注入标记失败（fail-soft）: %s", e)
        return False


def mark_run_outcome(event_id: str, *, trace_root_id: Optional[int] = None,
                     skill_node_names: Sequence[str] = ()) -> bool:
    """回填 trace root + 执行状态（影子；§6.2 注入 ≠ 执行）。

    executed 判定由本模块持有：事件的 `injected_skill_id` 出现在本次 trace 的
    skill 节点名集合里（planner 真跑过该技能）才算执行；注入但没跑 ⇒
    executed=False（漏斗 injected_not_executed）。DB 不可用 ⇒ False（不抛）。
    """
    if not enabled() or not event_id:
        return False
    names = {str(n or "") for n in (skill_node_names or ())}
    try:
        with _db() as conn:
            cur = conn.cursor()
            cur.execute("""SELECT injected_skill_id FROM qd_skill_selection_events
                           WHERE event_id = %s""", (event_id,))
            row = cur.fetchone()
            cur.close()
            if not row:
                return False
            executed = bool(str(row["injected_skill_id"] or "")) \
                and str(row["injected_skill_id"] or "") in names
            cur2 = conn.cursor()
            cur2.execute("""
                UPDATE qd_skill_selection_events
                SET trace_root_id = %s, executed = %s, updated_at = NOW()
                WHERE event_id = %s
            """, (trace_root_id, executed, event_id))
            conn.commit()
            cur2.close()
        return True
    except Exception as e:
        _log_debug("[SkillEvents] 执行状态回填失败（fail-soft）: %s", e)
        return False


# 漏斗（§14.2：六阶段分开统计）

def funnel_report(*, since_days: int = 7, limit: int = 5000) -> Dict[str, Any]:
    """候选曝光漏斗（影子）：六阶段 + 排除原因，**零曝光/未选中不计负向**。

    判据（每事件）：
      eligible_but_not_exposed ← candidates 中 exposed=False 的条数；
      exposed_not_selected     ← exposed=True 且未成为 selected/injected；
      selected_not_injected    ← selected 非空且 injected=False；
      injected_not_executed    ← injected=True 且 executed=False；
      executed_pending         ← executed=True 且 label 为空/pending；
      executed_labeled         ← executed=True 且 label ∈ SAMPLE_LABELS。
    label 相关的两阶段为**只读观测**（2026-12-28 起本模块不再写 label）。
    """
    out: Dict[str, Any] = {s: 0 for s in FUNNEL_STAGES}
    out["excluded"] = {}
    out["events"] = 0
    if not enabled():
        return out
    try:
        with _db() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT candidates, selected_skill_id, injected, injected_skill_id,
                       executed, label
                FROM qd_skill_selection_events
                WHERE created_at >= NOW() - make_interval(days => %s)
                ORDER BY created_at DESC LIMIT %s
            """, (max(0, int(since_days)), max(1, int(limit))))
            rows = cur.fetchall()
            cur.close()
    except Exception as e:
        _log_debug("[SkillEvents] 漏斗扫描失败（fail-soft）: %s", e)
        return out

    for r in rows:
        out["events"] += 1
        try:
            cands = json.loads(r["candidates"]) if isinstance(r["candidates"], str) \
                else (r["candidates"] or [])
        except (ValueError, TypeError):
            cands = []
        chosen = str(r["selected_skill_id"] or "") or str(r["injected_skill_id"] or "")
        for c in cands:
            if not isinstance(c, dict):
                continue
            if c.get("exposed"):
                if str(c.get("skill_id") or "") != chosen:
                    out["exposed_not_selected"] += 1
            else:
                out["eligible_but_not_exposed"] += 1
        injected, executed = bool(r["injected"]), bool(r["executed"])
        label = str(r["label"] or "")
        if r["selected_skill_id"] and not injected:
            out["selected_not_injected"] += 1
        if injected and not executed:
            out["injected_not_executed"] += 1
        if executed:
            if label in SAMPLE_LABELS:
                out["executed_labeled"] += 1
            else:
                out["executed_pending"] += 1
        if label in EXCLUDED_LABELS:
            out["excluded"][label] = out["excluded"].get(label, 0) + 1
    return out


def _cli(argv: Sequence[str]) -> int:
    """手工入口：`python -m app.agent.skill_state.skill_events [--funnel]`。"""
    args = list(argv or [])
    if "--funnel" in args:
        print(json.dumps(funnel_report(), ensure_ascii=False, indent=2))
        return 0
    print("usage: python -m app.agent.skill_state.skill_events [--funnel]")
    return 1


if __name__ == "__main__":
    import sys
    raise SystemExit(_cli(sys.argv[1:]))