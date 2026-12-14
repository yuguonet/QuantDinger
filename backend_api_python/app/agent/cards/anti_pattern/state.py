# -*- coding: utf-8 -*-
"""StreakStore：run 级护栏状态容器（Phase A 影子用）。

注意：Phase A 只让影子引擎使用本容器；现役 execute_action 的 if-else 仍写
agent 实例属性（迁移期双跑）。Phase B 再通过 .compat 代理迁到单源。
本容器显式收编评审实锤的 `_qd_deviation_count` / `_qd_declared_calls`，
避免迁移时把跨轮泄漏固化。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Set


@dataclass
class StreakStore:
    bash_streak: int = 0
    last_tool: str = ""
    last_tool_streak: int = 0
    call_streak: Dict[str, Any] = field(default_factory=dict)
    tool_fail: Dict[str, str] = field(default_factory=dict)
    spiral_notified: Set[str] = field(default_factory=set)
    bash_spiral_notified: bool = False
    step_wrapup_notified: bool = False
    deviation_count: Dict[str, int] = field(default_factory=dict)
    declared_calls: Dict[str, Any] = field(default_factory=dict)

    def reset_run(self) -> None:
        self.bash_streak = 0
        self.last_tool = ""
        self.last_tool_streak = 0
        self.call_streak = {}
        self.tool_fail = {}
        self.spiral_notified = set()
        self.bash_spiral_notified = False
        self.step_wrapup_notified = False
        self.deviation_count = {}
        self.declared_calls = {}