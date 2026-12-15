# -*- coding: utf-8 -*-
"""技能调用语句逐字执行偏离检测（方案 P4-1 步 6 收敛，2026-12-15）。

**平移契约**：qd_agent._execute_action_impl 内联段原地迁来——文案一字不改。

**根因**（原注释随迁）：qd_system 行为红线「调用语句逐字照抄、即兴改值是实测
事故源」此前只有 prompt 纪律、代码零强制（scope=stock 改成别的全放行）。此处
对账：技能声明的非数字字面量参数被改值 ⇒ 首偏给纠正指令（可修正），二偏熔断
（镜像 format-error 哲学）。数字开头值按示例代码对待不判（用户任务里的真实
代码必然变化）。返回 {"block": dict|None, "advise": str|None}——deviation_count
就地更新（调用方持同一 dict，跨调用累计）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from ._env import breaker_env


def check(action: dict, declared_calls: Any,
          deviation_count: Dict[str, int]) -> Dict[str, Any]:
    """非数字字面量参数被改值 ⇒ 首偏 advise / 二偏 block（文案逐字）。"""
    name = str(action.get("tool") or "")
    devs: list = []
    decl = declared_calls.get(name) if isinstance(declared_calls, dict) else None
    params = action.get("params") if isinstance(action, dict) else None
    if isinstance(decl, dict) and isinstance(params, dict):
        for k, v in decl.items():
            if not isinstance(v, str) or not v or v[:1].isdigit():
                continue
            got = params.get(k)
            if got is not None and str(got) != v:
                devs.append(f"{k}={v} 却被传成 {str(got)[:40]}")
    if not devs:
        return {"block": None, "advise": None}
    cnt = deviation_count if isinstance(deviation_count, dict) else {}
    n = int(cnt.get(name, 0)) + 1
    cnt[name] = n
    if n >= breaker_env("QD_DEV_BAN_OCCURRENCE", 2):
        return {"block": {"output": (f"[技能调用语句熔断] 工具 {name} 的调用语句"
                                     f"被偏离 {n} 次：{'；'.join(devs[:4])}。"
                                     "请按技能声明的字面量原样调用；如确需替换参数值，"
                                     "先说明理由再改。"),
                         "success": False,
                         "metadata": {"tool": name, "skill_deviation": True,
                                    "occurrence": n}},
                "advise": None}
    advise = (f"（技能调用语句核对）工具 {name} 有偏离：{'；'.join(devs[:4])}。"
              "若不是有意替换，请按技能声明的字面量原样重调。")
    return {"block": None, "advise": advise}
