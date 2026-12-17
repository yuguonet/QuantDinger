# -*- coding: utf-8 -*-
"""anti_pattern 声明式规则引擎（Phase A：影子双跑）。

规则从 YAML 读入；kind 由 engine 解释。C1 生成式兜底：
YAML 读取失败时回退 `_generated_rules.RULES`（由 scripts/gen_guard_rules.py 生成）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
import json
import os

import yaml

_HERE = Path(__file__).resolve().parent
_RULES = _HERE / "rules"


def _load_yaml(name: str) -> List[dict]:
    p = _RULES / name
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return list(data.get("rules") or [])


def load_rules() -> Dict[str, List[dict]]:
    try:
        common = _load_yaml("common.yaml")
        domain = _load_yaml("a_stock.yaml")
        return {"common": common, "a_stock": domain}
    except Exception:
        try:
            from ._generated_rules import RULES
            return dict(RULES)
        except Exception:
            return {"common": [], "a_stock": []}


def _env_int(name: str, default: int) -> int:
    """H·env 单源（2026-12-17 审计 C7）：委托 utils/env_helpers 统一实现——
    本地副本（int(os.getenv(...)) 裸解析）与单一源行为漂移面消除。"""
    from ...utils.env_helpers import _env_int as _canonical
    # min_value=None：旧实现接受任意整数（gte 阈值 0/负无意义但保真）。
    return _canonical(name, default, min_value=None)


def evaluate(rules: List[dict], store: Any, ctx: dict) -> List[dict]:
    tool = str((ctx.get("action") or {}).get("tool") or ctx.get("tool") or "")
    params = (ctx.get("action") or {}).get("params") or {}
    sha = json.dumps(params, sort_keys=True, default=str)
    fired: List[dict] = []
    step = int(ctx.get("step") or 0)
    step_limit = int(ctx.get("step_limit") or 0)
    for r in rules or []:
        trig = r.get("trigger") or {}
        kind = str(trig.get("kind") or "")
        hit = False
        level = ""
        if kind == "bash_streak":
            if tool == "bash":
                st = int(getattr(store, "bash_streak", 0))
                if st >= int(trig.get("disable_gte") or 10):
                    hit, level = True, "disable"
                elif st >= int(trig.get("block_gte") or 7):
                    hit, level = True, "block"
                elif st >= int(trig.get("advise_gte") or 4):
                    hit, level = True, "advise"
        elif kind == "tool_in_banned":
            hit = tool in getattr(store, "tool_fail", {})
        elif kind == "same_tool_streak":
            if tool not in (trig.get("exclude") or []):
                hit = (tool == getattr(store, "last_tool", "")
                       and int(getattr(store, "last_tool_streak", 0)) >= int(trig.get("gte") or 5))
        elif kind == "same_args_streak":
            rec = (getattr(store, "call_streak", {}) or {}).get(tool)
            n = int(rec[1]) if isinstance(rec, (tuple, list)) and len(rec) > 1 and rec[0] == sha else 1
            gte = _env_int(str(trig.get("gte_env") or ""), int(trig.get("default") or 3)) \
                if trig.get("gte_env") else int(trig.get("gte") or 3)
            hit = n >= gte
        elif kind == "step_remaining":
            hit = bool(step_limit > 0 and step >= step_limit - int(trig.get("lte") or 2))
        if hit:
            eff = r.get("effect") or {}
            fired.append({"id": r.get("id"), "priority": int(r.get("priority") or 0),
                          "effect": str(eff.get("kind") or ""), "level": level,
                          "message": str(r.get("message") or "")})
    return fired