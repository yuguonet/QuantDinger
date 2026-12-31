# -*- coding: utf-8 -*-
"""qd_sdk.cards —— 卡片运行时薄适配器：复用 CardRuntime.emit，不重实现治理语义。

【为什么是薄适配】cards/runtime.py 已实现 shadow 档位、fail-open/fail-closed、域过滤与
Effect 六态（inject_context|block|advise|rewrite|annotate|metric + terminal）；
重实现必然漂移，且会丢掉 rewrite/annotate/inject_context 三态。

【易错点】emit 返回 Emission 列表（含 shadow 卡的 effects）；应用前必须按
status == "active" 过滤，否则 shadow 卡的效果会溜进主链。
"""
from __future__ import annotations

import json
from typing import Any, List

_LOADED = {"done": False}


def ensure_cards_loaded() -> None:
    """启动期装载卡片（幂等；失败 fail-open，与 QDAgent.__init__ 同口径）。"""
    if _LOADED["done"]:
        return
    try:
        from ..cards.runtime import load_cards
        load_cards()
    except Exception:  # noqa: BLE001 —— 卡片装载失败不阻断主链
        pass
    _LOADED["done"] = True


def dispatch(hook: str, ctx: dict, runtime=None) -> List[Any]:
    """派发卡片，返回 Emission 列表。runtime 仅供测试注入，生产走单例。"""
    ensure_cards_loaded()
    rt = runtime
    if rt is None:
        from ..cards.runtime import get_runtime
        rt = get_runtime()
    return list(rt.emit(hook, ctx or {}))


def active_effects(emissions) -> List[Any]:
    """只取 active 身份的 Effect（shadow 只记账不生效，见 cards/runtime.py:215-255）。"""
    out: List[Any] = []
    for em in emissions or []:
        if getattr(em, "status", "") != "active":
            continue
        out.extend(getattr(em, "effects", []) or [])
    return out


def run_cards(hook: str, ctx: dict, runtime=None) -> List[Any]:
    """派发并返回 active 卡的 Effect 列表。"""
    return active_effects(dispatch(hook, ctx, runtime=runtime))


def first_block(effects):
    """取第一条 kind == 'block' 的 Effect（pre_action / pre_deliver 用）。"""
    for e in effects or []:
        if getattr(e, "kind", "") == "block":
            return e
    return None


def make_pre_action_guardrail():
    """pre_action 卡 → SDK ToolInputGuardrail（命中 block 即 reject_content，run 不终止）。

    ⚠ SDK 只有 allow / reject 二值：卡片 advise 在此路径无注入通道（生产是 add_message），
    仅 block 生效——与 anti_pattern 当前主要产出（block/metric）不冲突。
    """
    from agents import ToolGuardrailFunctionOutput, tool_input_guardrail

    @tool_input_guardrail
    def _pre_action_guardrail(data):
        try:
            tc = getattr(data, "context", None)
            host = getattr(tc, "context", None) if tc is not None else None
            tool_name = str(getattr(tc, "tool_name", "") or "")
            raw = getattr(tc, "tool_arguments", "") or "{}"
            try:
                params = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:  # noqa: BLE001 —— 参数非 JSON 时按空对象派发
                params = {}
            effs = run_cards("pre_action", {
                "agent": host, "tool": tool_name,
                "action": {"tool": tool_name, "params": params}})
            block = first_block(effs)
            if block is not None:
                payload = getattr(block, "payload", None)
                msg = (payload.get("message") if isinstance(payload, dict)
                       else str(payload or "")) or f"card blocked {tool_name}"
                return ToolGuardrailFunctionOutput.reject_content(msg)
        except Exception:  # noqa: BLE001 —— 卡片异常 fail-open，不阻断主链
            pass
        return ToolGuardrailFunctionOutput.allow()

    return _pre_action_guardrail
