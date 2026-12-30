# -*- coding: utf-8 -*-
"""⑤ 换参螺旋断路器（方案 P4-1 步 4，2026-12-15）。

**平移契约**：qd_agent._execute_action_impl 内联段原地迁来——「连续同名工具
（不分参数）」计数、文案逐字、每工具本轮至多一次。advise-only（无硬短路，
硬短路由 ② 无进展断路器承担完全相同参数面）。

**补的盲区**（原注释随迁）：同参短路只拦「完全相同参数」、bash 断路只认 bash——
search_stocks 之类「换着关键词/条件反复调」（参数在变）两边都漏，实测 1.log
换题材 search 10+ 次不收敛。
"""
from __future__ import annotations

from typing import Optional

from ..run_context import RunContext


def check(action: dict, ctx: RunContext) -> Optional[str]:
    """advise-only——返回 None 或一次性提示文案（调用方 add_message）。

    每工具本轮至多一次（ctx.spiral_notified 集合）；连续同名 ≥5（不分参数）触发。
    """
    name = str(action.get("tool") or "")
    lt = ctx.last_tool
    ls = (ctx.last_tool_streak + 1) if name == lt else 1
    ctx.last_tool = name
    ctx.last_tool_streak = ls
    if name != "bash" and ls >= 5 and name not in ctx.spiral_notified:
        ctx.spiral_notified.add(name)
        _extra = ("若是代码/文件探查：把剩余独立读取/搜索/打印合并进一个 snippet 一次跑完，"
                  "不要一次只查一个路径/字段；若是取数：多标的/多条件一次传完。"
                  if name == "code_call" else "改用一次批量（runner/多 codes 一次传完）、")
        return (f"（换参螺旋断路）你已连续 {ls} 次调用 {name}（换着参数反复试）却未见收敛——"
                "停止换关键词/换条件穷举。" + _extra +
                "或从已有结果直接交付；缺的维度在结论里如实标注「该维度未获取」，"
                "不要再开新一轮相同工具的换参试探。")
    return None
