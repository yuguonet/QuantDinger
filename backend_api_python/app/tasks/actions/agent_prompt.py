# -*- coding: utf-8 -*-
"""agent_prompt.py — agent 分析动作（契约 G / 设计 §13.1#3 防回环）。

作用：触发一次 agent 分析（LLM 语义层）。agent 能力**绝不 import app.agent**（依赖
     铁律）——通过启动期注入的 runner（ActionHandle）实现，泛化 set_alert_notifier 模式。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · 注入签名（任务 #4 冻结）：runner(prompt: str, job_id: int, parent_run_id: int|None) -> dict。
    ⚠ **parent_run_id 语义约定**：传给 runner 的是「本次动作所在 run 的 run_id」（即被触发
    run 的父 run）——runner 须把它写进被触发 run 的 TriggerContext.parent_run_id，
    防回环的深度计数依赖这条链。本次触发来源（ctx.parent_run_id）另存 data["triggered_by"]。
  · 防回环（§13.1#3）：链路深度 ≤2 层（顶层 agent 调用=第 1 层）。深度沿 parent_run_id
    链计数：子层深度 = 父层深度 + 1，链记录存 qd_risk_state 的 `chain:{run_id}` 键
    （parent/depth/jobs 祖先任务链）。超深拒绝并记 error；祖先含本 job（自触发/环）拒绝。
    parent 记录缺失按「边界层」计（depth=2，见下）。
  · 为什么记录缺失按边界层：parent_run_id 可能来自非任务链路（手工/外部 agent 事件），
    无从查证——猜 1 会放开无限层、猜 3 会误杀合法链；取边界值允许本层、封死下一层。
  · 所有调用留痕：data 带 parent_run_id/depth/chain，runner 未注入 fail-loud 报错。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from ..types import ActionResult, TriggerContext
from .. import idempotency, risk
from . import base

logger = logging.getLogger(__name__)

__all__ = ["AgentPromptAction", "set_agent_runner", "reset_runner", "MAX_CHAIN_DEPTH"]

#: 链路深度上限（§13.1#3：≤2 层）
MAX_CHAIN_DEPTH = 2

_runner: Optional[Callable[..., Any]] = None


def set_agent_runner(runner: Callable[..., Any]) -> None:
    """注入 agent 执行器：runner(prompt=..., job_id=..., parent_run_id=...) -> dict。"""
    global _runner
    _runner = runner


def reset_runner() -> None:
    global _runner
    _runner = None


def _chain_key(run_id: Any) -> str:
    return f"chain:{run_id}"


from .base import self_guarded


@self_guarded
class AgentPromptAction:
    """agent 分析动作适配器（ActionAdapter 协议）。"""

    action_type = "agent_prompt"

    def execute(self, ctx: TriggerContext, action: Dict[str, Any]) -> ActionResult:
        job = ctx.job
        key = action.get("_action_key") or ""
        prompt = (action.get("prompt") or action.get("message") or "").strip()
        if not prompt:
            return self._err(key, "缺 prompt（agent 分析输入为空）", "error")

        # run_id（链记录与留痕依赖；base 已注入 _run_id，直调兜底自解析）
        try:
            run_id = idempotency.resolve_run_id(ctx, action, required=True)
        except ValueError as e:
            return self._err(key, str(e), "error")

        # ── 防回环：深度 + 环检测（§13.1#3）──
        parent_run_id = ctx.parent_run_id
        ancestry: List[Any] = []
        if parent_run_id is None:
            depth = 1
        else:
            prec = risk.state_get(_chain_key(parent_run_id)) or {}
            if prec:
                depth = int(prec.get("depth") or 1) + 1
                ancestry = list(prec.get("jobs") or [])
            else:
                depth = MAX_CHAIN_DEPTH          # 缺记录按边界层（见模块 docstring）
        if job.id in ancestry:
            return self._err(key,
                             f"防回环拒绝：任务 {job.id} 已在 parent_run_id 链祖先中（自触发/环）",
                             "blocked", depth=depth, chain=ancestry)
        if depth > MAX_CHAIN_DEPTH:
            return self._err(key,
                             f"防回环拒绝：链路深度 {depth} > {MAX_CHAIN_DEPTH}（parent_run_id={parent_run_id}）",
                             "blocked", depth=depth, chain=ancestry)

        # 链记录（先写后调：runner 同步触发子 run 时记录已就位）
        chain = [job.id] + ancestry[:10]
        risk.state_set(_chain_key(run_id), {
            "parent": parent_run_id, "depth": depth, "jobs": chain,
            "ts": datetime.now().isoformat(),
        })

        if _runner is None:
            return self._err(key,
                             "agent 能力未注入（启动期需 set_agent_runner），fail-loud 不静默",
                             "error", depth=depth, chain=chain)

        # ── 调用（带 parent_run_id 留痕）──
        try:
            result = _runner(prompt=prompt, job_id=job.id, parent_run_id=run_id)
        except Exception as e:  # noqa: BLE001
            return self._err(key, f"agent runner 异常: {e}", "error",
                             depth=depth, chain=chain, parent_run_id=run_id)

        data = {
            "outcome": "executed", "depth": depth, "chain": chain,
            "parent_run_id": run_id,           # 传给 runner 的链路父 run（本次 run 自己）
            "triggered_by": parent_run_id,     # 本次动作的触发来源
            "runner_result": result if isinstance(result, dict) else {"result": str(result)[:500]},
        }
        return ActionResult(action_type=self.action_type, ok=True, action_key=key,
                            detail=f"agent 分析已触发（depth={depth}，parent_run_id={run_id}）",
                            data=data)

    @staticmethod
    def _err(key: str, detail: str, outcome: str, **extra: Any) -> ActionResult:
        data: Dict[str, Any] = {"outcome": outcome}
        data.update(extra)
        return ActionResult(action_type=AgentPromptAction.action_type, ok=False,
                            action_key=key, detail=detail, data=data)


base.register_action(AgentPromptAction())
