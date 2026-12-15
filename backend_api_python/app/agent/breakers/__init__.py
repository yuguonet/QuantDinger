# -*- coding: utf-8 -*-
"""breakers —— 断路器模块集合（方案 P4-1 渐进施工，2026-12-15）。

主执行路径只留调度、特判走注册式插槽（约束规范 C5.2）——每段断路器一个模块，
判据收 (action, ctx: RunContext) 参数（run_context.py 容器），文案逐字常量可单测。
"""
from __future__ import annotations

from ._env import breaker_env

__all__ = ["breaker_env"]
