# -*- coding: utf-8 -*-
"""skills/_p_up_judge.py — 把结构化客观事实交给 LLM 研判 P(T+1涨) 的共享调用层。

【共享依据】stock-analyzer 与 market-prediction 走同一套：env 配置 → LLM 出口
→ JSON 解析 → p_up/direction/confidence 归一化。2 处以上重复段抽统一接口。

【契约】judge_p_up(system, facts, *, log_tag) 返回 {"ok","p_up","direction",
"confidence","reason"}。任何失败 fail-open 成 ok=False + reason，不伪造 0.5
（分不清「LLM 真给 0.5」与「这次根本没算出来」）。

【配置】QD_PUP_MODEL / QD_PUP_PROVIDER / QD_PUP_TIMEOUT_S / QD_PUP_MAX_TOKENS /
QD_PUP_TEMPERATURE / QD_PUP_RETRIES / QD_PUP_BULL / QD_PUP_BEAR /
QD_PUP_EXP_RET_K / QD_PUP_EXP_RET_CLIP。

【出口】app.agent.llm.complete（主链路，与 skills/base.py、market-screener/_phase4 同源）；
JSON 解析复用 utils.json_parser.safe_parse_json（不造轮子）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from ..log import logger
from ..utils.json_parser import safe_parse_json

_DIRECTIONS = ("bullish", "neutral", "bearish")


def _cfg(name: str, default: Any, cast: Any) -> Any:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        logger.warning("[PUP] %s 非法值 %r，用默认 %r", name, raw, default)
        return default


def _unit(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if 0.0 <= v <= 1.0 else None


def _direction_of(p_up: float) -> str:
    bull = _cfg("QD_PUP_BULL", 0.55, float)
    bear = _cfg("QD_PUP_BEAR", 0.45, float)
    return "bullish" if p_up >= bull else ("bearish" if p_up <= bear else "neutral")


def exp_ret_bp_from_p_up(p_up: Optional[float]) -> Optional[float]:
    """P(涨) → 预期收益基点；系数走 env，与原标定口径默认值一致。"""
    if p_up is None:
        return None
    k = _cfg("QD_PUP_EXP_RET_K", 45.0, float)
    clip = _cfg("QD_PUP_EXP_RET_CLIP", 180.0, float)
    return round(max(-clip, min(clip, k * (float(p_up) - 0.5) * 2.0)), 1)


def judge_p_up(system: str, facts: Dict[str, Any], *, log_tag: str) -> Dict[str, Any]:
    """一次 LLM 研判：facts 为结构化客观事实 dict，输出严格 JSON。

    返回 {"ok","p_up","direction","confidence","reason"}；失败 ok=False 且 p_up=None。
    """
    from ..llm import complete

    timeout_s = _cfg("QD_PUP_TIMEOUT_S", 60.0, float)
    max_tokens = _cfg("QD_PUP_MAX_TOKENS", 300, int)
    temperature = _cfg("QD_PUP_TEMPERATURE", 0.0, float)
    retries = max(0, _cfg("QD_PUP_RETRIES", 1, int))
    model = (os.getenv("QD_PUP_MODEL") or "").strip() or None
    provider = (os.getenv("QD_PUP_PROVIDER") or "").strip() or None

    user = json.dumps(facts, ensure_ascii=False, sort_keys=True)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    kwargs: Dict[str, Any] = {"temperature": temperature, "max_tokens": max_tokens,
                              "timeout": timeout_s}
    if model:
        kwargs["model"] = model
    if provider:
        kwargs["provider"] = provider

    last = ""
    for attempt in range(retries + 1):
        try:
            resp = complete(messages, **kwargs)
            data = safe_parse_json(getattr(resp, "content", "") or "")
            if not isinstance(data, dict):
                last = "输出非 JSON 对象"
                continue
            p_up = _unit(data.get("p_up"))
            if p_up is None:
                last = "p_up 缺失或越界"
                continue
            direction = str(data.get("direction") or "").strip().lower()
            if direction not in _DIRECTIONS:
                direction = _direction_of(p_up)
            confidence = _unit(data.get("confidence"))
            return {"ok": True, "p_up": round(p_up, 4), "direction": direction,
                    "confidence": confidence, "exp_ret_bp": exp_ret_bp_from_p_up(p_up),
                    "reason": None}
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, exc)
        logger.warning("[%s] 第%d次 LLM 研判失败: %s", log_tag, attempt + 1, last)
    return {"ok": False, "p_up": None, "direction": None, "confidence": None,
            "exp_ret_bp": None, "reason": last}
