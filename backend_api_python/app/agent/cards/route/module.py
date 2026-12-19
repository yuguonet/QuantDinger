# -*- coding: utf-8 -*-
"""route：plan_lint 阶段以 query + reference_skills + gap 指纹命中已锻造技能并提示复用。

只复用 `chain.skill_forge` 的确定性指纹，不新建路由表；指纹输入由 qd_agent 与 F 锻造侧同源传入。
"""
from __future__ import annotations

from typing import List

from ..runtime import Effect


def _on_plan_lint(ctx: dict) -> List[Effect]:
    ctx = ctx or {}
    q = str(ctx.get("query") or "")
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
    rt.register(card, "plan_lint", _on_plan_lint, priority=35)