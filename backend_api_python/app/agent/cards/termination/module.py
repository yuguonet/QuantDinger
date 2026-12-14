# -*- coding: utf-8 -*-
"""termination：剩余步数 ≤2 时注入一次收尾提醒（shadow 只记录）。"""
from __future__ import annotations

from typing import List
import threading

from ..runtime import Effect

_LOCK = threading.RLock()
_RUNS: dict = {}


def _run_id(ctx: dict) -> str:
    try:
        from ...qd_hooks import current_run_id
        return str((ctx or {}).get("run_id") or current_run_id() or "")
    except Exception:
        return str((ctx or {}).get("run_id") or "")


def _on_post_action(ctx: dict) -> List[Effect]:
    st = int((ctx or {}).get("step") or 0)
    lim = int((ctx or {}).get("step_limit") or 0)
    if lim <= 0 or lim - st > 2:
        return []
    rid = _run_id(ctx) or "adhoc"
    with _LOCK:
        if _RUNS.get(rid):
            return []
        _RUNS[rid] = True
    return [Effect("advise",
                   "（步数将尽）停止新的取证，基于**已取到的数据**收尾交付；"
                   "缺的维度如实标注「未获取」，不要再开新工具。"),
            Effect("metric", {"metric": "termination_advice_rate", "value": 1.0,
                              "window": "run", "card_id": "termination",
                              "card_version": 1})]


def _on_post_deliver(ctx: dict) -> List[Effect]:
    with _LOCK:
        _RUNS.pop(_run_id(ctx) or "adhoc", None)
    return []


def register(rt, card) -> None:
    rt.register(card, "post_action", _on_post_action, priority=30)
    rt.register(card, "post_deliver", _on_post_deliver, priority=30)