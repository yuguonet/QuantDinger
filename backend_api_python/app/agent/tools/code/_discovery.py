# -*- coding: utf-8 -*-
"""编码域 BaseTool 发现器 —— 第 2 步 DI 注册的落点。

【为什么需要】内核已不认识任何编码工具（`kernel/tools` 只发现 kernel/tools +
kernel/caps）。本目录的 BaseTool 子类由**装配层**（`qd_tool_face._build_tool_registry`）
在**每个 agent 构造时**扫描一次，结果填进 `config.extra_tool_classes`，再由内核
`MimocodeToolRegistry.from_config(config, extra_classes=...)` 合并解析。
⇒ 内核零 code 认知、无全局注册表、无 bootstrap 注入；依赖方向恒为 app → kernel。

【扫描规则（与内核发现器同口径）】
  · 跳过 `__init__` 与 `_` 前缀模块（`_discovery` / `_ripgrep` / `_edit_cc_impl`；
    后者定义的 EditTool 会以 name="Edit" 与小写 "edit" 撞名）；
  · 只收本模块定义的 BaseTool 子类（不误收 import 进来的基类/CC 实现）；
  · 键 = 实例 `.name` 小写，与内核 lowercase 目录口径一致。
新增编码工具 = 本目录加文件（不以 `_` 开头），无需改内核或本文件。
"""
from __future__ import annotations

import importlib
import inspect
import logging
from pathlib import Path

from ...kernel.tool import BaseTool

logger = logging.getLogger(__name__)

_DIR = Path(__file__).resolve().parent
_PKG = __name__.rsplit(".", 1)[0]      # app.agent.tools.code


def discover_code_tool_classes() -> dict[str, type[BaseTool]]:
    """返回编码域 ``name(小写) -> BaseTool 子类``（每次调用现扫，无进程级缓存）。"""
    out: dict[str, type[BaseTool]] = {}
    for py in sorted(_DIR.glob("*.py")):
        stem = py.stem
        if stem.startswith("_"):        # __init__ / 支撑模块
            continue
        try:
            mod = importlib.import_module(f"{_PKG}.{stem}")
        except Exception as exc:
            # 与内核扫描同口径：单文件 import 失败只跳过，不拖垮编码域装配
            # （P2-14，2026-12-20）。
            logger.warning("[code.discovery] 模块 %s 导入失败，跳过: %s", stem, exc)
            continue
        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if obj is BaseTool or not issubclass(obj, BaseTool):
                continue
            if obj.__module__ != mod.__name__:   # 只收本模块定义的类
                continue
            if inspect.isabstract(obj):
                continue
            try:
                name = obj({}).name
            except Exception as exc:             # 静态配置不全 ⇒ 跳过并告警
                logger.warning("[code.discovery] 工具类 %s 实例化失败，跳过: %s", obj.__name__, exc)
                continue
            out[str(name).lower()] = obj
    return out


__all__ = ["discover_code_tool_classes"]