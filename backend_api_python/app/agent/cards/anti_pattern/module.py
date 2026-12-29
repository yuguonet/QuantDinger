# -*- coding: utf-8 -*-
"""anti_pattern 卡（Phase A 影子）。

- 影子跑通用 5 条规则 + A股 2 条规则，只记 metric/trace，不改变主链结果；
- StreakStore 是独立影子状态；生产 if-else 未迁移（Phase B 再 .compat 代理）；
- `guard_shadow_diff` 目前只比较「规则预期 block vs 实际 success=false」，
  Phase B 再接逐条等价归因。
"""
from __future__ import annotations

from typing import Any, Dict, List
import json
import os
import threading
import time

from ...log import logger
from ..runtime import Effect
from .engine import evaluate, load_rules
from .state import StreakStore

_LOCK = threading.RLock()
_STATES: Dict[str, Dict[str, Any]] = {}
_MAX_RUNS = 256
_RULES = load_rules()


def _run_id(ctx: dict) -> str:
    rid = str((ctx or {}).get("run_id") or "").strip()
    if rid:
        return rid
    try:
        from ...qd_hooks import current_run_id
        return str(current_run_id() or "") or "adhoc"
    except Exception:
        return "adhoc"


def _state(run_id: str) -> Dict[str, Any]:
    with _LOCK:
        st = _STATES.get(run_id)
        if st is None:
            st = {"store": StreakStore(), "pending": [], "started": time.time()}
            _STATES[run_id] = st
            if len(_STATES) > _MAX_RUNS:
                for k in sorted(_STATES, key=lambda x: _STATES[x].get("started", 0))[:len(_STATES) - _MAX_RUNS]:
                    _STATES.pop(k, None)
        return st


def _rules_for(ctx: dict) -> List[dict]:
    out = list(_RULES.get("common") or [])
    if os.getenv("QD_CARD_ANTIPATTERN_DOMAIN", "").strip().lower() not in ("0", "off", "false"):
        out += list(_RULES.get("a_stock") or [])
    return out


def _on_pre_action(ctx: dict) -> List[Effect]:
    st = _state(_run_id(ctx))
    store: StreakStore = st["store"]
    action = ctx.get("action") or {}
    tool = str(action.get("tool") or ctx.get("tool") or "")
    params = action.get("params") if isinstance(action.get("params"), dict) else {}
    sha = json.dumps(params, sort_keys=True, default=str)
    # 熔断台账单一 owner = 生产断路器（breakers/tool_fail.py：可修正参数错误首败
    # 豁免、拦截首败豁免）。卡片自记账「任意失败即永久 ban」更严，active 时会在
    # execute_action 前置短路并架空生产断路器——2026-12-29 实测：read_artifact
    # 传 24 段 json_paths 首败后卡片永久 ban，改正为 16 段仍被拒，同参循环 14 步。
    # 有宿主台账时以台账为准；无宿主（单测）才用卡片自己的 store。
    _banned = getattr(ctx.get("agent"), "_qd_banned_tools", None)
    if isinstance(_banned, dict):
        store.tool_fail = dict(_banned)
    # 影子状态更新（与现役 guard 同口径；不改宿主属性）
    store.bash_streak = (store.bash_streak + 1) if tool == "bash" else 0
    store.last_tool_streak = (store.last_tool_streak + 1) if tool == store.last_tool else 1
    store.last_tool = tool
    rec = store.call_streak.get(tool)
    store.call_streak[tool] = (sha, (rec[1] + 1) if (isinstance(rec, (tuple, list)) and rec and rec[0] == sha) else 1)
    fired = evaluate(_rules_for(ctx), store, ctx)
    st["pending"] = fired
    effs: List[Effect] = []
    if fired:
        effs.append(Effect("metric", {"metric": "anti_pattern_shadow_fire",
                                      "value": len(fired), "window": "run",
                                      "card_id": "anti_pattern", "card_version": 1,
                                      "rules": [f["id"] for f in fired]}))
        # active 时（Phase B）才真正生效；Phase A shadow 宿主不会应用
        for f in fired:
            # CR-4 修复（2026-12-17 审计）：按**阶梯 level** 决策而非 kind——
            # bash_spiral 触发器声明 advise_gte 4/block_gte 7/disable_gte 10 阶梯，
            # 旧实现只看 effect.kind=="block" ⇒ 4 连即 terminal block（设计意图
            # 是 4 连仅 advise 前奏）。无阶梯规则（level 空）回落 effect.kind。
            _lv = str(f.get("level") or "")
            _kind = str(f.get("effect") or "")
            if _lv == "disable" or _lv == "block" or (not _lv and _kind == "block"):
                effs.append(Effect("block", {"rule": f["id"], "message": f["message"]},
                                           terminal=True))
            else:
                effs.append(Effect("advise", f"【反模式·本轮】{f['message']}"))
    return effs


def _on_post_action(ctx: dict) -> List[Effect]:
    st = _state(_run_id(ctx))
    store: StreakStore = st["store"]
    action = ctx.get("action") or {}
    tool = str(action.get("tool") or ctx.get("tool") or "")
    result = ctx.get("result")
    if isinstance(result, dict):
        ok = result.get("success", True) is not False
        err = str(result.get("output") or "")
    else:
        ok = getattr(result, "success", True) is not False
        err = str(getattr(result, "output", result) or "")
    if not ok and tool and not isinstance(
            getattr(ctx.get("agent"), "_qd_banned_tools", None), dict):
        # 有宿主熔断台账时由生产断路器维护 tool_fail（见 _on_pre_action）；
        # 卡片不再自记，避免两套口径漂移。
        store.tool_fail[tool] = err[:200]
    pending = st.get("pending") or []
    diffs = []
    for f in pending:
        if ((f.get("level") or "") in ("block", "disable")
                or (not f.get("level") and f.get("effect") == "block")) and ok:
            diffs.append(f.get("id"))
    st["pending"] = []
    if diffs:
        return [Effect("metric", {"metric": "guard_shadow_diff", "value": len(diffs),
                                  "window": "run", "card_id": "anti_pattern",
                                  "card_version": 1, "rules": diffs})]
    return []


def _on_post_deliver(ctx: dict) -> List[Effect]:
    with _LOCK:
        _STATES.pop(_run_id(ctx), None)
    return []


def register(rt, card) -> None:
    rt.register(card, "pre_action", _on_pre_action, priority=10)
    rt.register(card, "post_action", _on_post_action, priority=10)
    rt.register(card, "post_deliver", _on_post_deliver, priority=10)