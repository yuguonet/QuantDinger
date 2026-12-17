# -*- coding: utf-8 -*-
"""fewshot：从 case_memory 取 1 条相似案例的骨架/坑，pre_plan 注入。

已转 active：pre_plan 真正注入（env QD_CARD_FEWSHOT=0 可回退）。
不走 LLM，不新建示例库；复用 `utils/case_memory`。
"""
from __future__ import annotations

from typing import List

from ..runtime import Effect


def _on_pre_plan(ctx: dict) -> List[Effect]:
    q = str((ctx or {}).get("task") or "")
    if not q.strip():
        return []
    try:
        from ...utils import case_memory
        if not case_memory.case_memory_enabled():
            return []
        cases = case_memory.retrieve_cases(q, top_k=1)
        if not cases:
            return []
        text = case_memory.format_case_injection(cases, with_checklist=False)
        if not text:
            return []
    except Exception:
        return []
    return [Effect("advise", "【fewshot·骨架（只参考，不照搬）】\n" + text[:600]),
            Effect("metric", {"metric": "fewshot_retrieved", "value": 1.0,
                              "window": "run", "card_id": "fewshot",
                              "card_version": 1})]


def register(rt, card) -> None:
    rt.register(card, "pre_plan", _on_pre_plan, priority=25)