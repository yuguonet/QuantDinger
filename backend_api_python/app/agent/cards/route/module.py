# -*- coding: utf-8 -*-
"""route：pre_plan 阶段以 query + reference_skills + gap 指纹命中已锻造技能并提示复用。

只复用 `chain.skill_forge` 的确定性指纹，不新建路由表；指纹输入由 qd_agent 与 F 锻造侧同源传入。

【接线修正 2026-12-26，方案 1】原挂 `plan_lint`——但宿主从不 `_card_dispatch("plan_lint")`
（plan_lint 只是 aftercare 的 trace 事件），该卡实际永不执行。改挂 `pre_plan`（宿主真实
触发，且 advise 在该 hook 会当场写入 messages）。宿主在 pre_plan 派发时已补 `query=task`；
`reference_skills` / `gap` 在 pre_plan 阶段尚不可得，handler 用默认空值（`or ()` / `or ""`）。

⚠ 残留数据缺口（非本卡问题）：`chain.skill_forge.record_forge` 目前**无调用方** ⇒
`qd_skill_forge_keys` 无指纹 ⇒ `lookup_forge` 基本恒 None，本卡即使接线也只会在
mode-F 真正登记指纹后才开始命中。属独立缺口，另行处理。
"""
from __future__ import annotations

from typing import List

from ..runtime import Effect


def _on_pre_plan(ctx: dict) -> List[Effect]:
    ctx = ctx or {}
    q = str(ctx.get("query") or ctx.get("task") or "")
    if not q.strip():
        return []
    try:
        from ...chain.skill_forge import forge_key, lookup_forge
        key = forge_key(q, ctx.get("reference_skills") or (), ctx.get("gap") or "")
        hit = lookup_forge(key)
    except Exception:
        return []
    name = str((hit or {}).get("skill_name") or "").strip()
    if not name:
        return []
    return [Effect("advise",
                   f"【路由·已知形状】该任务与已锻造技能 `{name}` 指纹相同——"
                   "优先按其复用，不要重新规划内部步骤。"),
            Effect("metric", {"metric": "route_hit_rate", "value": 1.0,
                              "window": "run", "card_id": "route",
                              "card_version": 1})]


def register(rt, card) -> None:
    rt.register(card, "pre_plan", _on_pre_plan, priority=35)