# -*- coding: utf-8 -*-
"""成本记账 + 硬熔断（2026-10-12 P0：单轮烧 40 万 token 且零产出）。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。挂在 `after_step`（埋点之前）——
超预算必须**立刻**终止，不能再往下走。

【2026-12-04 用户裁定】单 run token 熔断线删除：check_budget 不再收 run_tokens；
_qd_run_tokens 记账保留（进 trace budget_exceeded/run 复盘），但不再构成闸。
活着的闸：AGENT_RUN_TOOL_CALL_BUDGET（工具调用）+ run_step_cap（累计步数）。

【为什么成本计数器不能跟着 `_steps_taken` 归零】
那两处归零（`_run_inner` 的空回复轻推轮 / grounding 重写轮）本意是"给重试轮
独立步数预算"，否则主轮耗尽后重试一进来就 `LimitsExceeded`。若成本也跟着归零，
等于重试轮能**无限续杯** —— 21 步 × 3 轮 × ~29k tokens/步 的口子就是这么来的。
故本模块的三个计数器按**请求**计（在 `_run_inner` 开头归零，重试轮不动）。

【熔断方式】抛 `LimitsExceeded`（`TerminatingException` 子类）：
mimo `base.run` 捕获后返回 `(type(e).__name__, str(e))`，`_run_inner` 的兜底分支
会因 message 非空而把提示原样交给用户 —— 软收尾，不硬崩。
"""
from __future__ import annotations

import contextlib
import logging

from .kernel.errors import LimitsExceeded

logger = logging.getLogger(__name__)


class BudgetService:
    """成本与轮界压缩服务；显式持有宿主，运行状态仍归 QDAgent。"""

    def __init__(self, host) -> None:
        self._host = host

    def _maybe_turn_compact(self) -> int:
        """轮界主动压缩（F12，C2）。非首轮 + 历史超阈值时调用 _do_compact()，fail-open。

        Return: 压缩前 token 估算（>0 表示已尝试压缩）。
        """
        try:
            from .qd_config import _turn_compact_threshold
        except Exception:
            return 0
        thr = _turn_compact_threshold()
        if thr <= 0:
            return 0
        try:
            msgs = getattr(self._host, "messages", None)
            if not msgs:
                return 0
            has_prior_round = any(m.get("role") in ("assistant", "tool") for m in msgs)
            if not has_prior_round:
                return 0
            from .kernel.context import rough_token_count_estimation_for_messages
            pre = rough_token_count_estimation_for_messages(msgs)
            if pre < thr:
                return 0
            # Phase A：on_compact（ledger 等卡可在压缩时提供摘要；shadow 只观测）
            # CR-3 修复（2026-12-17 审计）：先取 inject 再压缩——台账摘要须**先注入
            # 进 messages 再压缩**（压掉旧的工具结果，保留外置工作记忆）。
            ledger = ""
            try:
                _cblock, _cinj = self._host._card_dispatch("on_compact",
                                                      pre_tokens=int(pre),
                                                      messages=len(msgs))
                if _cinj:
                    ledger = str(_cinj)
                    self._host.add_message("user",
                        "【工作记忆（压缩保全）】\n" + ledger + "\n"
                        "以上为压缩前积累的外置工作记忆——继续任务时参考，不重复上面已记录的探索。")
            except Exception:
                pass
            # 轮界压缩：内核 agent 原生方法（K1 压平后无"上游可能缺失"面）；
            # 失败由外层 except 记 warn，不静默吞。
            before = len(self._host.messages)
            self._host._do_compact()
            # 观测埋点（2026-12-19，**零行为改动**）：压缩是数据指针丢失点——内核只留
            # 自然语言摘要，K 线/资金流/涨停清单的 <path> 随消息一起被抹掉，模型想续算
            # 只能重取（重付 token + 重等 + 时点不一致）。这里只记"压了多少、台账几行、
            # 是否真压成"：一周后按 run_id 关联 traces/tool_io，统计"压缩之后同
            # (tool,args) 再取"的比例 —— >5% 才考虑把台账挂回历史，≤5% 说明摘要够用。
            after = len(self._host.messages)
            try:
                if self._host.trace is not None:
                    # tool_run_id 必须与**观测层同源**（current_run_id），才能与
                    # traces/tool_io/<run_id>.jsonl 关联；trace.run_id 是 TraceAdapter
                    # 自生成的 12 位 id，与 tool_io 的 run_id 不是同一个（实测前缀不同）。
                    from .qd_hooks import current_run_id
                    self._host.trace.emit(
                        "turn_compact",
                        tool_run_id=str(current_run_id() or ""),
                        pre_tokens=int(pre),
                        ledger_lines=(ledger.count("\n") + 1) if ledger else 0,
                        ledger_chars=len(ledger),
                        msgs_before=before,
                        msgs_after=after,
                        compacted=after < before,
                    )
            except Exception:
                pass
            return int(pre)
        except Exception as e:
            logger.warning("[turn_compact] 主动压缩失败(fail-open): %s", e)
            return 0

    def _account_budget(self, *, enforce: bool = True) -> None:
        """累计本请求成本；enforce=True 时超预算抛 LimitsExceeded（软收尾）。

        最终无工具回答也计入（QDAgent.step 在 result is None 时以 enforce=False 调）。
        """
        # 记账源 = 框架原生 `_last_request_tokens`（base.query 每次请求后写入
        # input+output 增量），因此覆盖主轮 + 空回复轻推轮 + 溯源重写轮。
        # P1-3（2026-12-28）：三个计数器/闸判读收进运行态锁（并行工具 worker 场景）。
        _lock_fn = getattr(self._host, "_qd_lock", None)
        _lock = _lock_fn() if callable(_lock_fn) else contextlib.nullcontext()
        with _lock:
            self._host._qd_run_tokens += int(getattr(self._host, "_last_request_tokens", 0) or 0)
            self._host._qd_run_steps_total += 1
            self._host._qd_run_tool_calls += self._last_step_tool_calls()
            _run_tool_calls = self._host._qd_run_tool_calls
            _run_steps = self._host._qd_run_steps_total
            _run_tokens = self._host._qd_run_tokens
        try:
            from .utils.budget import check_budget, budget_wrapup_hint
        except Exception:
            return  # 预算模块不可用时静默退化（fail-open，同本仓红线）
        reason = check_budget(tool_calls=_run_tool_calls)
        if reason is None and self._host.config.run_step_cap > 0 \
                and _run_steps >= self._host.config.run_step_cap:
            reason = "run_steps:%d/%d" % (_run_steps, self._host.config.run_step_cap)
        if reason is None:
            return
        if not enforce:
            return
        if self._host.trace is not None:
            try:
                self._host.trace.emit("budget_exceeded", reason=reason,
                                run_tokens=_run_tokens,
                                steps=_run_steps)
            except Exception:
                pass
        raise LimitsExceeded(budget_wrapup_hint(reason))

    def _last_step_tool_calls(self) -> int:
        """本步模型实际发起的工具调用数（取最后一条 assistant 消息）。"""
        try:
            for msg in reversed(self._host.messages):
                if msg.get("role") == "assistant":
                    return len(msg.get("tool_calls") or [])
        except Exception:
            pass
        return 0


def _budget_after_step(ctx: dict) -> None:
    """把统一总线的 after_step 上下文接回预算能力的唯一实现。"""
    ctx["agent"]._qd_budget._account_budget()


def register_budget_hooks(runtime) -> None:
    """注册预算订阅；优先级保证其先于后续 after_step 卡片执行。"""
    runtime.register_native("budget", "after_step", _budget_after_step, priority=100)
