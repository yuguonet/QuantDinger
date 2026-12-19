# -*- coding: utf-8 -*-
"""RunStatus —— run 终态枚举（单一真源）。

P1-2（2026-12-14）：状态字面量散落 qd_agent/qd_aftercare/qd_service 多处
"Idle"/"truncated"/"empty"/"budget_wrapped"/"step_wrapped"/"grounding_failed"/"LimitsExceeded"/
"interrupted"/"error" 在多处硬写 STRING 比较——改一处忘一处 = 静默漂移。
收敛为单源枚举：状态机主判定点（status in/not in/==）一律引用本枚举。

口径（实测现状，非设计野心）：
  · Idle            —— 正常成功收尾
  · truncated       —— 预算/步数终止后，一次性无工具合成仍失败
  · empty           —— 模型未返回文字
  · budget_wrapped  —— 超预算熔断后已纯文字部分交付
  · step_wrapped    —— 步数耗尽后已纯文字部分交付
  · grounding_failed —— 数字溯源门拦截（fail-closed 后 status）
  · LimitsExceeded  —— 上游 mimo 步数超限（喂给模型但未自处理）
  · interrupted     —— 用户停止 / 探针中断（协作自停）
  · error           —— 异常穿透（H2 已保证收尾必达）

判定点（核心三处）：
  · qd_agent._run_inner 回炉分支：`status not in (RunStatus.IDLE,) or uncovered`
  · qd_agent 收尾过滤：TRUNCATED/EMPTY/BUDGET_WRAPPED/STEP_WRAPPED/GROUNDING_FAILED
  · qd_aftercare 异常标签：上述异常/截断/软收尾状态均含 STEP_WRAPPED

外部报告文案（「任务被截断/超时」等）仍是字符串——文案不进枚举（可读性优先）。
"""
from __future__ import annotations

from enum import Enum


class RunStatus(str, Enum):
    IDLE = "Idle"
    TRUNCATED = "truncated"
    EMPTY = "empty"
    BUDGET_WRAPPED = "budget_wrapped"
    STEP_WRAPPED = "step_wrapped"
    GROUNDING_FAILED = "grounding_failed"
    LIMITS_EXCEEDED = "LimitsExceeded"
    INTERRUPTED = "interrupted"
    ERROR = "error"


__all__ = ["RunStatus"]
