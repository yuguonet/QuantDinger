# -*- coding: utf-8 -*-
"""④ bash 螺旋断路器（方案 P4-1 步 3，2026-12-15）。

**平移契约**：qd_agent._execute_action_impl 内联段原地迁来——递进强制阶梯
（阈值 4 给足合法前奏：write batch.json + runner 批调用 + 读摘要；非 bash 工具
调用即清零）。文案逐字；`_disabled_names` 摘除走传入列表（agent 属性，kill 面）。

**为什么升级真短路**（原注释随迁）：劝告式断路对弱模型无效——实测转录 LLM
#15-#22 劝告注入后 bash 连发 8+ 次、上下文逐轮膨胀（13,314→13,832 字符/轮）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..run_context import RunContext
from ._env import breaker_env


def _yaml_thresholds() -> tuple:
    """H12：YAML 声明阈值单一源（advise, block, disable）——读 common.yaml
    bash_spiral rule 的 trigger；读失败回落 (4, 7, 10)（与声明默认一致）。

    ⚠ 必须定义在 `check` **之外且之前**：2026-12-17 曾把它插进 `check` 体内，
    Python 缩进使 `check` 后半段归入本函数 ⇒ `check` 的 bash 分支无 return，
    调用点 `_bs["block"]` 抛 TypeError（bash 全挂）。改动本文件请保留此结构。
    """
    try:
        # 阈值单一源：与卡片反模式引擎读**同一份** rules/common.yaml
        # （engine.load_rules 主读 YAML、失败才回落生成快照）。此前直读
        # `_generated_rules.RULES`，与引擎实读源不一致 ⇒ 调参两边漂移
        # （P2-17，2026-12-20）。
        from ..cards.anti_pattern.engine import load_rules
        for r in load_rules().get("common") or []:
            if str(r.get("id")) == "bash_spiral":
                tg = r.get("trigger") or {}
                return (int(tg.get("advise_gte") or 4),
                        int(tg.get("block_gte") or 7),
                        int(tg.get("disable_gte") or 10))
    except Exception:
        pass
    return (4, 7, 10)


def check(action: dict, ctx: RunContext,
          disabled_names: Optional[List[str]]) -> Dict[str, Any]:
    """递进阶梯——返回 {"block": dict|None, "advise": str|None, "kill": bool}。

    · 非 bash ⇒ 清零 streak（返回空 verdict）；
    · ≥advise（默认 4）⇒ advise 文案（每 run 至多一次，不清零——streak 连续
      计数直达 block/kill，清零会把硬短路推迟）；
    · ≥block（默认 7）⇒ 短路观测（不执行 super、不花成本）；
    · ≥kill（默认 10）⇒ 摘除 bash 出工具面 + 短路观测。
    """
    name = str(action.get("tool") or "")
    if name != "bash":
        ctx.bash_streak = 0
        return {"block": None, "advise": None, "kill": False}

    streak = ctx.bash_streak + 1
    ctx.bash_streak = streak
    # H12 修复（2026-12-17 审计）：阈值**单一源**——YAML 声明（anti_pattern
    # common.yaml bash_spiral trigger 的 advise_gte/block_gte/disable_gte）
    # 为默认，env QD_BASH_* 仅作覆盖。此前 YAML（4/7/10）与 breaker env
    # 双阈值并存 ⇒ 调参漂移（改一边另一边静默不同步）。声明即默认，覆写走 env。
    _kill = breaker_env("QD_BASH_DISABLE_STREAK", _yaml_thresholds()[2])
    _block = breaker_env("QD_BASH_BLOCK_STREAK", _yaml_thresholds()[1])
    _advise = breaker_env("QD_BASH_ADVISE_STREAK", _yaml_thresholds()[0])
    if streak >= _kill:
        if isinstance(disabled_names, list) and "bash" not in disabled_names:
            disabled_names.append("bash")
        return {"block": {"output": (f"[bash 已熔断] 连续 {streak} 次 bash 调用（阈值 "
                                   f"{_kill}）且无收敛——bash 已从本轮工具面摘除。"
                                   "用**已取到的数据**直接给出结论交付；缺的维度如实标注"
                                   "「该维度未获取」。"),
                           "success": False,
                           "metadata": {"tool": "bash", "bash_spiral_blocked": True}},
                "advise": None, "kill": True}
    if streak >= _block:
        return {"block": {"output": (f"[bash 已熔断] 连续 {streak} 次 bash 调用且无收敛——"
                                   "本轮停止执行 bash。用**已取到的数据**直接给出"
                                   "结论交付；数据不够就在结论里如实标注"
                                   "「该维度未获取」，不要再开新的探索。"),
                           "success": False,
                           "metadata": {"tool": "bash", "bash_spiral_blocked": True}},
                "advise": None, "kill": False}
    if streak >= _advise and not ctx.bash_spiral_notified:
        ctx.bash_spiral_notified = True
        return {"block": None,
                "advise": (f"（bash 螺旋断路）已连续 {streak} 次 bash 调用（阈值 "
                          f"{_advise}）——停止读源码、翻目录、cat 全文"
                          "（那会把上下文滚到上限）。用**已取到的数据**直接给出"
                          "结论交付；数据不够就在结论里如实标注「该维度未获取」，"
                          "不要再开新的探索。"),
                "kill": False}
    return {"block": None, "advise": None, "kill": False}