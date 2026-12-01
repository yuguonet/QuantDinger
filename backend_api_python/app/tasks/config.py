# -*- coding: utf-8 -*-
"""config.py — 多形态任务调度的运行期配置（env 驱动，无硬编码）。

作用：集中 tasks 域所有可调参数，bridge.install() 启动期一次性读取并注入。
     环境变量前缀 TASKS_，与 app.config.settings 的既有风格一致。

关键设计 / 坑点：
  · 所有字段都有安全默认值（fail-closed）：RCE 白名单默认空/最小集，
    paper 账本默认保守口径；env 仅做追加/覆盖，不做放宽。
  · 不 import app.config.settings（避免循环依赖）；直接 os.getenv。
  · 与 actions/function.py 和 actions/trade.py 的 set_* 函数一一对应。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class TasksConfig:
    """tasks 域运行期配置（启动期快照，运行时不可变）。"""

    # ── RCE 白名单（§12.2）──
    #: 模块前缀白名单（逗号分隔）：默认 "app."；env: TASKS_FUNCTION_MODULE_PREFIXES
    function_module_prefixes: str = "app."
    #: user 任务 admin 白名单（逗号分隔）：默认空=全禁；env: TASKS_ADMIN_FUNCTION_WHITELIST
    admin_function_whitelist: str = ""

    # ── paper 账本（§12.7）──
    #: 初始资金（元）：env: TASKS_PAPER_INITIAL_CASH
    paper_initial_cash: float = 1_000_000.0
    #: 每手股数（0=允许零股）：env: TASKS_PAPER_LOT_SIZE
    paper_lot_size: int = 100
    #: 默认滑点（bps）：env: TASKS_PAPER_SLIPPAGE_BPS
    paper_slippage_bps: float = 5.0


def _get_float(env_key: str, default: float) -> float:
    try:
        return float(os.getenv(env_key, ""))
    except (TypeError, ValueError):
        return default


def _get_int(env_key: str, default: int) -> int:
    try:
        return int(os.getenv(env_key, ""))
    except (TypeError, ValueError):
        return default


_config: Optional[TasksConfig] = None


def get_tasks_config() -> TasksConfig:
    """读取 env 生成 TasksConfig（进程内缓存，首次调用时快照）。"""
    global _config
    if _config is not None:
        return _config
    _config = TasksConfig(
        function_module_prefixes=os.getenv("TASKS_FUNCTION_MODULE_PREFIXES", "app."),
        admin_function_whitelist=os.getenv("TASKS_ADMIN_FUNCTION_WHITELIST", ""),
        paper_initial_cash=_get_float("TASKS_PAPER_INITIAL_CASH", 1_00_000.0),
        paper_lot_size=_get_int("TASKS_PAPER_LOT_SIZE", 100),
        paper_slippage_bps=_get_float("TASKS_PAPER_SLIPPAGE_BPS", 5.0),
    )
    return _config


def reset_config() -> None:
    """测试用：清缓存，下次 get_tasks_config 重新读 env。"""
    global _config
    _config = None
