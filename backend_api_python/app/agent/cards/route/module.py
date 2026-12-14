# -*- coding: utf-8 -*-
"""route：forge_key 指纹命中已锻造技能 ⇒ pre_plan 提示复用。

只复用 `chain.skill_forge` 的确定性指纹，不新建路由表；Phase B 先 shadow。
"""
from __future__ import annotations

from typing import List

from ..runtime import Effect


def _on_pre_plan(ctx: dict) -> List[Effect]:
    q = str((ctx or {}).get("task") or "")
    if not q.strip():
        return []
    try:
        from ...chain.skill_forge import forge_key, lookup_forge
        key = forge_key(q, ())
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