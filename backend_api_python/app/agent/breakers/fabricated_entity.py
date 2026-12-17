# -*- coding: utf-8 -*-
"""① 假造实体断路器（方案 P4-1 步 5，2026-12-15）。

**平移契约**：qd_agent._execute_action_impl 内联段原地迁来——判据/文案一字不改。

**机械判据**（原注释随迁）：run_skill 参数里的 6 位代码若**整会话用户消息从未
出现过** ⇒ 疑似编造 ⇒ 注入「先向用户确认标的」不执行（可救：用户消息补上代码后
仍放行；只拦"凭空出现"的代码，无误伤风险极低）。
"""
from __future__ import annotations
from ..tools._provider import _SKILL_DISPATCH_TOOL

import json
import re
from typing import Optional

_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def user_codes_of(messages) -> set:
    """整会话用户消息里的全部 6 位代码（合法来源集）。"""
    codes: set = set()
    for m in (messages or []):
        if m.get("role") == "user":
            codes |= set(_CODE_RE.findall(str(m.get("content") or "")))
    return codes


def check(action: dict, user_codes: set) -> Optional[dict]:
    """run_skill 参数码不在用户消息集 ⇒ 返回短路观测体；否则 None。"""
    name = str(action.get("tool") or "")
    if name != _SKILL_DISPATCH_TOOL:
        return None
    try:
        arg_raw = json.dumps(action.get("params") or {}, ensure_ascii=False)
    except Exception:
        arg_raw = ""
    arg_codes = set(_CODE_RE.findall(arg_raw))
    if not arg_codes:
        return None
    fabricated = arg_codes - user_codes
    if not fabricated:
        return None
    fc = sorted(fabricated)[:3]
    return {"output": (f"[虚构标的拦截] run_skill 参数里的代码 "
                      f"{', '.join(fc)} 在用户消息里从未出现过——"
                      "疑似编造。用户没给标的时**先向用户要代码**，"
                      "拿到真实代码再重派。"),
            "success": False,
            "metadata": {"tool": _SKILL_DISPATCH_TOOL,
                         "fabricated_entity": True, "codes": fc}}
