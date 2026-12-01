# -*- coding: utf-8 -*-
"""base.py — 动作注册表 + 统一执行包装（契约 G）。

作用：所有动作（alert / agent_prompt / function / trade）的唯一执行入口：
     action_key 幂等前置查重（idempotency.py 状态机）→ 执行（按类型重试策略）
     → 结果记录（mark_done/mark_failed/mark_needs_manual）。数据质量闸/风控闸由
     worker 管（契约 G 顺序），本层只管**自身幂等与结果记录**，另带两道无副作用的
     防御性冻结（见坑点）。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · action_key = f"{run_id}:{idx}"（契约 G）。run_id 由 worker 注入 action['run_id']
    或 ctx.eval_snapshot['run_id']；**缺失即报错不猜**（幂等键没着落=双发风险）。
    ⚠ 恢复/补跑必须携带原 run_id（重执行原 run 行），否则幂等键漂移防线失效。
  · 重试策略（§12.6 / 任务 #1）：数据类（alert/agent_prompt/function）异常可指数退避
    重试 ≤3 次；**trade 绝不重试（at-most-once，宁可漏单不双单）**，失败一律
    mark_needs_manual 转人工。ok=False 的语义失败不重试（重试无意义，只烧钱）。
  · 防御性冻结（无副作用、不计费，worker 未做也不出资金事故）：
      - 预警态（ctx.confirm_state="pre_alert"）→ 仅 alert 放行（§4 两态确认）；
      - ctx.data_quality != CONFIRMED → trade 冻结（§13.4 数据质量闸）。
    两道都是「按契约应该由 worker 拦」的兜底，双拦无副作用。
  · adapter 收到的 action 是**副本**，带 _run_id/_idx/_action_key 元数据
    （trade 生成 client_order_id=qd-{job_id}-{run_id}-{idx} 依赖它们）。
  · 结果语义（data["outcome"]，worker 映射 RunStatus 用）：
      executed→ok | duplicate→ok | skipped→skipped | blocked→blocked | error→error
    「按契约的正常跳过」（幂等已落地/预警态/数据质量冻结）是 ok=True；
    「期望终态未达成」（人工处理/在途冲突/异常）是 ok=False —— 记账绝不把错误记成功
    （遗留审计 H2 教训）。
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from ..types import ActionAdapter, ActionResult, TriggerContext
from .. import idempotency

logger = logging.getLogger(__name__)

__all__ = [
    "register_action", "get_action", "unregister_action", "registered_types",
    "reset_registry", "execute_action", "execute_actions", "guard_begin", "guard_mark",
    "set_retry_backoff", "MAX_ATTEMPTS_DATA",
]

#: 数据类动作最大尝试次数（含首次；指数退避）
MAX_ATTEMPTS_DATA = 3
#: trade 永远只尝试一次
MAX_ATTEMPTS_TRADE = 1

_retry_backoff_base_sec = 2.0


def set_retry_backoff(base_sec: float, max_attempts_data: int = MAX_ATTEMPTS_DATA) -> None:
    """配置数据类重试退避基数（实际等待=base * 2^(attempt-1)）；测试传 0。"""
    global _retry_backoff_base_sec, MAX_ATTEMPTS_DATA
    _retry_backoff_base_sec = max(0.0, float(base_sec))
    MAX_ATTEMPTS_DATA = max(1, int(max_attempts_data))


# ═══════════════════════════════════════════════════════════════
#  动作注册表
# ═══════════════════════════════════════════════════════════════

_registry: Dict[str, ActionAdapter] = {}


def register_action(adapter: ActionAdapter, action_type: Optional[str] = None) -> ActionAdapter:
    """注册动作适配器（action_type 取 adapter.action_type 或显式传入）。"""
    key = action_type or getattr(adapter, "action_type", None)
    if not key:
        raise ValueError("动作适配器缺 action_type")
    _registry[str(key)] = adapter
    return adapter


def get_action(action_type: str) -> Optional[ActionAdapter]:
    return _registry.get(str(action_type))


def unregister_action(action_type: str) -> None:
    _registry.pop(str(action_type), None)


def registered_types() -> List[str]:
    return sorted(_registry)


def reset_registry() -> None:
    """清空注册表（测试用；actions/__init__ 再 import 即重建内置）。"""
    _registry.clear()


# ═══════════════════════════════════════════════════════════════
#  统一执行包装
# ═══════════════════════════════════════════════════════════════

def _outcome_result(action_type: str, ok: bool, action_key: str, detail: str,
                    outcome: str, **data: Any) -> ActionResult:
    return ActionResult(action_type=action_type, ok=ok, action_key=action_key,
                        detail=detail, data={"outcome": outcome, **data})


def _defensive_skip(ctx: TriggerContext, action: Dict[str, Any]) -> Optional[ActionResult]:
    """两道无副作用防御闸（预警态 / 数据质量），命中返回跳过结果。"""
    action_type = str(action.get("type") or "")
    if ctx.confirm_state == "pre_alert" and action_type != "alert":
        return _outcome_result(action_type, True, "", "预警态放行规则：仅 alert 类动作，本动作跳过（§4）",
                               "skipped", skipped="pre_alert")
    if action_type == "trade" and ctx.data_quality != "confirmed":
        return _outcome_result(action_type, True, "",
                               f"数据质量闸：quality={ctx.data_quality}，trade 冻结（§13.4）",
                               "skipped", skipped="data_quality",
                               data_quality=getattr(ctx.data_quality, "value", str(ctx.data_quality)))
    return None


def guard_begin(action_type: str, ctx: TriggerContext, action: Dict[str, Any],
                idx: Optional[int] = None
                ) -> Tuple[Optional[ActionResult], Optional[Dict[str, Any]]]:
    """适配器内幂等自查（契约 G/E：ActionAdapter.execute 必须幂等）。

    统一执行包装（execute_action）与适配器自防护共用的单一真源：
    防御闸（预警态/数据质量）→ run_id 解析 → action_key 认领。
    与 execute_action 嵌套时认领**重入放行**（同进程一次生命周期，不重复插账）。

    Returns:
        (拦截结果, None) 或 (None, meta)。meta 含 run_id/idx/action_key，
        适配器用 meta["action_key"] 落账与生成 client_order_id。
    """
    # 防御闸先于认领：跳过不落账，恢复重放同样跳过
    skip = _defensive_skip(ctx, action)
    if skip is not None:
        return skip, None
    try:
        run_id = idempotency.resolve_run_id(ctx, action, required=True)
    except ValueError as e:
        return _outcome_result(action_type, False, "", str(e), "error"), None
    if idx is None:
        idx = int(action.get("_idx", action.get("idx", 0)) or 0)
    action_key = idempotency.make_action_key(run_id, idx)
    claim = idempotency.claim(action_key, run_id, action_type)
    if not claim.claimed:
        if claim.status == idempotency.ST_DONE:
            return _outcome_result(action_type, True, action_key,
                                   f"幂等跳过：{claim.reason}", "duplicate",
                                   previous_status=claim.status), None
        return _outcome_result(action_type, False, action_key,
                               f"幂等拦截：{claim.reason}", "blocked",
                               previous_status=claim.status, idempotent=True), None
    return None, {"run_id": run_id, "idx": idx, "action_key": action_key}


def guard_mark(action_type: str, action_key: str, result: ActionResult) -> None:
    """执行结果落账（幂等状态机收口）。适配器与统一包装共用；重复调用无害。

    · 成功 → done（终态）
    · trade 失败 → 只有仍在 pending/未落账才转 needs_manual（不覆盖适配器
      自落的细粒度状态：显式被拒=failed、订单状态未知=needs_manual）
    · 数据类失败 → failed（恢复可重试）
    """
    if not action_key:
        return
    if result.ok:
        idempotency.mark_done(action_key, result.detail)
    elif action_type == "trade":
        row = idempotency.peek(action_key)
        cur = (row or {}).get("status")
        if cur in (None, idempotency.ST_PENDING):
            idempotency.mark_needs_manual(action_key, result.detail)
    else:
        idempotency.mark_failed(action_key, result.detail)


def self_guarded(cls: type) -> type:
    """适配器自防护类装饰器（★ 2026-11-29 重构收尾）：

    把 execute 入口统一接入 guard_begin（防御闸→run_id 解析→幂等认领），返回前
    guard_mark 落账。与统一包装（execute_action）嵌套时认领重入放行（同一次生命
    周期不重复插账，见 guard_begin）；适配器内自落的细粒度状态不被覆盖（见
    guard_mark）。未加本装饰器的旧写法（手写 resolve_run_id/claim）逐步退役。
    """
    orig_execute = cls.execute

    def execute(self, ctx: TriggerContext, action: Dict[str, Any]) -> ActionResult:
        action_type = getattr(self, "action_type", "") or str(action.get("type") or "")
        intercepted, meta = guard_begin(action_type, ctx, action)
        if intercepted is not None:
            return intercepted
        act = dict(action)
        act.setdefault("_run_id", meta["run_id"])
        act.setdefault("_idx", meta["idx"])
        act.setdefault("_action_key", meta["action_key"])
        result = orig_execute(self, ctx, act)
        guard_mark(action_type, meta["action_key"], result)
        return result

    execute.__name__ = "execute"
    execute.__doc__ = (orig_execute.__doc__ or "") + "\n（经 self_guarded 包装）"
    cls.execute = execute
    return cls


def execute_action(ctx: TriggerContext, idx: int, action: Dict[str, Any]) -> ActionResult:
    """统一执行包装：幂等前置查重 + 重试策略 + 结果记录。永不抛异常。"""
    action_type = str((action or {}).get("type") or "")
    if not action_type:
        return _outcome_result("unknown", False, "", "动作缺 type 字段", "error")

    adapter = get_action(action_type)
    if adapter is None:
        return _outcome_result(action_type, False, "",
                               f"未注册的动作类型: {action_type}（registered={registered_types()}）",
                               "error")

    # ── 防御闸 + 幂等前置查重（契约 G：恢复/重试先查，已落地不重放）──
    blocked, meta = guard_begin(action_type, ctx, action, idx=idx)
    if blocked is not None:
        return blocked
    action_key = meta["action_key"]
    run_id = meta["run_id"]

    # ── 执行（重试策略：数据类 ≤3 次指数退避；trade at-most-once）──
    is_trade = action_type == "trade"
    attempts_max = MAX_ATTEMPTS_TRADE if is_trade else MAX_ATTEMPTS_DATA
    enriched = dict(action)
    enriched["_run_id"] = run_id
    enriched["_idx"] = meta["idx"]
    enriched["_action_key"] = action_key

    result: Optional[ActionResult] = None
    last_error: Optional[BaseException] = None
    for attempt in range(1, attempts_max + 1):
        try:
            result = adapter.execute(ctx, enriched)
            last_error = None
            break
        except Exception as e:  # noqa: BLE001 — 统一转 ActionResult，绝不抛穿 worker
            last_error = e
            logger.warning("[Actions] %s 执行异常（第 %d/%d 次）key=%s: %s",
                           action_type, attempt, attempts_max, action_key, e)
            if attempt < attempts_max:
                time.sleep(_retry_backoff_base_sec * (2 ** (attempt - 1)))

    if last_error is not None or result is None:
        detail = f"执行异常（{attempts_max} 次尝试后放弃）: {last_error}"
        if is_trade:
            idempotency.mark_needs_manual(action_key, detail)
            return _outcome_result(action_type, False, action_key, detail, "error",
                                   needs_manual=True, attempts=attempts_max)
        idempotency.mark_failed(action_key, detail)
        return _outcome_result(action_type, False, action_key, detail, "error",
                               attempts=attempts_max)

    # ── 结果记录（幂等落账；适配器已自落账时无害重入）──
    data = dict(result.data or {})
    data.setdefault("outcome", "executed" if result.ok else "error")
    normalized = ActionResult(action_type=result.action_type or action_type,
                              ok=result.ok,
                              action_key=result.action_key or action_key,
                              detail=result.detail, data=data)
    guard_mark(action_type, action_key, normalized)
    if not normalized.ok and is_trade:
        row = idempotency.peek(action_key)
        data.setdefault("needs_manual", (row or {}).get("status") == idempotency.ST_NEEDS_MANUAL)
        normalized = replace(normalized, data=data)
    return normalized


def execute_actions(ctx: TriggerContext, actions: List[Dict[str, Any]],
                    run_id: Optional[int] = None) -> List[ActionResult]:
    """顺序执行任务的全部动作。run_id 给定时注入每个 action（worker 集成便捷口）。"""
    results: List[ActionResult] = []
    for idx, action in enumerate(actions or ()):
        act = dict(action)
        if run_id is not None and "run_id" not in act:
            act["run_id"] = run_id
        results.append(execute_action(ctx, idx, act))
    return results
