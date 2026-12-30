# -*- coding: utf-8 -*-
"""RunContext —— run 级状态容器（方案 P4-1 步 0，2026-12-15；约束 C11.1）。

run 级状态随本容器走（禁止挂动态属性靠人肉清零，C11.1）——**轮内态**
（每轮回炉清零的 6 个断路器状态）住这里：run() 每轮构造新实例，回炉重置
天然成立（对象生命周期即重置语义，替代 _run_inner 重置块 4 行手工清零）。

**生命周期分层**（C11.1 要求显式归属）：
  · 轮内态（本容器，每轮新建）：call_streak（同参指纹）/ bash_streak /
    bash_spiral_notified / last_tool / last_tool_streak / spiral_notified；
  · run 级（跨轮存活）：`_qd_banned_tools`（工具失败熔断台账，run() 每 run
    清零一次——**run 级状态进 agent 属性不进轮容器**，分层归属）；
  · 轮间跨消息态（`_qd_uncovered` 等）：留 P4-2 专项（不在断路器面）。

断路器判据（P4-1 步 1-6）收 `ctx: RunContext` 参数，读 ctx.x 不再 getattr(self)。
"""
from __future__ import annotations

from typing import Dict, List, Optional, Set, Tuple


class RunContext:
    """run 轮内状态容器（每轮构造，销毁即重置）。"""

    __slots__ = (
        "call_streak",            # {tool: (sha, n)} 同参指纹计数（无进展断路器）
        "bash_streak",            # int bash 连续调用计数（螺旋断路器）
        "bash_spiral_notified",   # bool 本轮已断路提示（每轮至多一次）
        "last_tool",              # str 上一次工具名（换参螺旋断路器）
        "last_tool_streak",       # int 同名工具连续计数（换参螺旋断路器）
        "spiral_notified",        # set 已注入换参提示的工具（每工具本轮至多一次）
        "tool_fail_streak",       # {tool: n} 工具连败计数（env 回退路径提示）
        "tool_fail_notified",     # {tool: bool} 已注入连败提示的工具
        "spiral_replan_streak",   # int run_skill 同名(不分参)连续计数（换参→回炉断路器）
        "spiral_replan_last",     # str 上一次工具名（换参→回炉断路器独立追踪）
        "correctable_streak",     # {tool: n} 可修正参数错误连败计数（首败放行、二败才熔断）
        "snippet_frag_streak",    # int code_call 片段式（单工具小片段）本轮计数（片段批处理护栏）
        "snippet_tool_keys",      # set 本轮 code_call 已执行过的 (工具,字面参数) 键（防重复取数）
        "read_artifact_calls",    # int 本轮 read_artifact 调用计数（读取预算护栏）
        "code_call_retry_streak", # {tool: n} code_call 失败计数（修代码重跑：首败放行、二败才熔断）
    )

    def __init__(self) -> None:
        self.call_streak: Dict[str, Tuple[str, int]] = {}
        self.bash_streak: int = 0
        self.bash_spiral_notified: bool = False
        self.last_tool: str = ""
        self.last_tool_streak: int = 0
        self.spiral_notified: Set[str] = set()
        self.tool_fail_streak: Dict[str, int] = {}
        self.tool_fail_notified: Dict[str, bool] = {}
        self.spiral_replan_streak: int = 0
        self.spiral_replan_last: str = ""
        self.correctable_streak: Dict[str, int] = {}
        self.snippet_frag_streak: int = 0
        self.snippet_tool_keys: Set[str] = set()
        self.read_artifact_calls: int = 0
        self.code_call_retry_streak: Dict[str, int] = {}
