# -*- coding: utf-8 -*-
"""actionable_error：失败结果附正确参数形状 + 停止原样重试提示（shadow）。"""
from __future__ import annotations

from typing import List

from ..runtime import Effect


def _on_post_action(ctx: dict) -> List[Effect]:
    result = (ctx or {}).get("result")
    ok = result.get("success", True) is not False if isinstance(result, dict) else True
    if ok:
        return []
    action = (ctx or {}).get("action") or {}
    tool = str(action.get("tool") or (ctx or {}).get("tool") or "")
    if not tool:
        return []
    err = str((result.get("output") if isinstance(result, dict) else result) or "")[:160]
    hints = ""
    try:
        agent = (ctx or {}).get("agent")
        fn = getattr(agent, "_qd_render_params", None)
        if callable(fn):
            hints = str(fn(tool) or "")
    except Exception:
        hints = ""
    msg = f"（可行动失败）工具 {tool} 失败：{err}。"
    if hints:
        msg += f"正确参数形状：{hints}。"
    msg += ("不要同一参数原样重试；参数已正确就换工具/简化输入，"
            "或在结论里如实标注该维度未获取。")
    return [Effect("advise", msg),
            Effect("metric", {"metric": "actionable_error_hit", "value": 1.0,
                              "window": "run", "card_id": "actionable_error",
                              "card_version": 1})]


def register(rt, card) -> None:
    rt.register(card, "post_action", _on_post_action, priority=15)