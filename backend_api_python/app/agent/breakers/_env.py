# -*- coding: utf-8 -*-
"""断路器策略参数 env 读取（单一真源，方案 P4-1）。

阈值调优不动代码——env 留空/非法/非正 ⇒ 回默认（fail-safe）。
各 breaker 模块从本模块 import `breaker_env`，qd_agent 同源引用（不重复实现）。
"""
from __future__ import annotations

import os


def breaker_env(key: str, default: int) -> int:
    """断路器策略参数（env 参数化）：默认值 = 事故修复时实测口径。"""
    try:
        v = int(str(os.getenv(key, "")).strip() or 0)
        return v if v > 0 else default
    except ValueError:
        return default


def breaker_flag(key: str, default: bool = True) -> bool:
    """断路器布尔开关（env 参数化）：空/非法 ⇒ 默认；'0'/'false'/'off'/'no' ⇒ False。"""
    raw = str(os.getenv(key, "")).strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    if raw in ("1", "true", "on", "yes"):
        return True
    return default
