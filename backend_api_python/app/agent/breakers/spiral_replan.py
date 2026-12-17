# -*- coding: utf-8 -*-
"""⑥ 换参→回炉断路器（2026-12-17）——run_skill「同名换参」连续死螺旋 → 判死禁用 + 回炉。

**补的盲区**（对账 2026-12-17 00:04「明天买什么股」run_skill 烧到 truncated）：
  · `no_progress` 只认**完全相同参数**连发；
  · `swap_spiral` 只同名≥5 **advise-only**（软提示、不硬短路）；
  · `exec_tools.run_skill` 去重只认**同名同参**，换参即新 key 重跑。
  ⇒ 「同名换参」的 run_skill 三重全漏，只能烧到 run_step_cap 硬截断。
本断路器对 run_skill 同名(不分参)连续达 K（默认 3）⇒ **判死**：短路不执行 + 交调用方
禁用该技能、并置回炉理由（`run()` 回炉分支带“禁用+改路+full_path 锚点”重规划）。
前 K-1 次放行（给足“换参 refine”前奏，实测前 2 次在换参、第 3 次起纯重复）。

只针对 run_skill；bash 走既有 `bash_spiral`（末级 kill=disable，调用方另接回炉）。
"""
from __future__ import annotations
from ..tools._provider import _SKILL_DISPATCH_TOOL

from typing import Any, Dict, Optional

from ..run_context import RunContext
from ._env import breaker_env


def check(action: dict, ctx: RunContext) -> Optional[Dict[str, Any]]:
    """run_skill 同名连续 ≥K ⇒ 返回 {block, ban_skill, replan_reason}；否则 None（放行）。

    非 run_skill：清零本断路器计数（互不干扰），返回 None。
    """
    name = str(action.get("tool") or "")
    if name != _SKILL_DISPATCH_TOOL:
        ctx.spiral_replan_streak = 0
        ctx.spiral_replan_last = ""
        return None
    # 以**技能名**为螺旋键（同名换参才计数）；连续【不同技能】是正常多技能调用，不误判。
    _p = action.get("params") or {}
    _skill = str(_p.get("name") or _p.get("skill") or "").strip()
    _key = _skill or "<none>"
    if getattr(ctx, "spiral_replan_last", "") != _key:
        ctx.spiral_replan_last = _key
        ctx.spiral_replan_streak = 1
    else:
        ctx.spiral_replan_streak = int(getattr(ctx, "spiral_replan_streak", 1) or 1) + 1
    k = breaker_env("QD_SPIRAL_REPLAN_STREAK", 3)
    streak = ctx.spiral_replan_streak
    if streak < k:
        return None
    params = action.get("params") or {}
    skill = str(params.get("name") or params.get("skill") or "").strip()
    label = f"run_skill({skill})" if skill else _SKILL_DISPATCH_TOOL
    reason = (
        f"{label} 本轮已连续 {streak} 次（同名换参）仍未收敛——判定为换参死螺旋："
        "本轮**禁用该技能**，请改路（换技能/换工具/或直接用已取到的结果收尾写结论）")
    block = {
        "output": (
            f"[换参回炉] {label} 连续 {streak} 次调用（含换参）未收敛，已判死并**禁用**——"
            "不要再调该 run_skill。请直接用**已取到的结果**给出结论；"
            "若已有落盘 full_path，据其读明细，不要整段重跑技能；"
            "确需补维度就改走别的工具/技能。"),
        "success": False,
        "metadata": {"tool": _SKILL_DISPATCH_TOOL, "spiral_replan": True,
                     "skill": skill, "streak": streak},
    }
    return {"block": block, "ban_skill": skill, "replan_reason": reason}