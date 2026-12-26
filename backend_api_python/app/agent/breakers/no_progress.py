# -*- coding: utf-8 -*-
"""② 无进展断路器（方案 P4-1 步 1，2026-12-15）——纯参数指纹提取模块。

**平移契约**：由 qd_agent._execute_action_impl 内联段原地迁来——判据/文案/
状态读写一字不改，只挪居住点。判据读 ctx.call_streak（RunContext 容器步 0 已迁），
短路返回观测体 dict，放行返回 None。

**为什么需要**（原注释随迁）：mimo 循环只有步数/成本两个终止面；模型确定性重复
（同工具同参连发，无论成败）不在任何断路器内（实测 search_stocks 同查询 18 次全
成功、bash 熔断后仍连发 13 次）。按参数指纹计数：连续 3 次同参 ⇒ 短路——不执行、
返回固定观测，把控制权从模型手里拿走。K=3 给足「换参 refine」前奏（实测前 2 次在
换参，第 3 次起纯重复）。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

from ..run_context import RunContext
from ._env import breaker_env


def check(action: dict, ctx: RunContext) -> Optional[dict]:
    """同参指纹计数——连续 ≥3（env `QD_NO_PROGRESS_STREAK`）⇒ 返回短路观测体。

    Returns: None=放行（计数已更新）；dict=短路体（output/success/metadata，
    调用方直接 return 不再执行 super）。

    【compact 豁免（2026-12-26）】`compact` 的参数恒为 `{}`，但它不是"无进展重复"：
    每次成功压缩后历史已变。实测 2026-12-26 13:18 run：第 3 次起被本断路器短路
    ⇒ `CompactTool.execute` 不执行 ⇒ `agent._compact_requested` 永不置位
    ⇒ 模型只能空转调 compact 到步数耗尽（`step_wrapped`）。故 `compact` 不计数、
    不短路（连发失控由步数上限兜底）。
    """
    name = str(action.get("tool") or "")
    if name == "compact":
        return None
    try:
        sha = hashlib.sha1(json.dumps(action.get("params", {}),
                                     sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
    except Exception:
        sha = ""
    streak = ctx.call_streak
    prev = streak.get(name)
    n = (prev[1] + 1) if (prev and prev[0] == sha) else 1
    streak[name] = (sha, n)
    no_prog = breaker_env("QD_NO_PROGRESS_STREAK", 3)
    if n >= no_prog:
        return {"output": (f"[无进展断路] 工具 {name} 已连续 {n} 次以完全相同参数"
                          f"（阈值 {no_prog}）且未产生新信息——停止重复。"
                          "若需不同结果请改变参数/策略，或直接基于已有数据交付。"),
                "success": False,
                "metadata": {"tool": name, "no_progress": True, "streak": n}}
    return None
