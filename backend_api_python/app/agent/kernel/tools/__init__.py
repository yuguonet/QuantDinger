# -*- coding: utf-8 -*-
"""内核机制工具目录（Mimocode 小写 catalogue）—— **动态扫描装载**。

【分层定位】本包只剩**工具目录发现器 + `prompts` 加载器**。通用能力工具
（task/actor/compact/update_plan + subagent 预设）归 `kernel/caps/`；编码域工具
（bash/write/edit/glob/grep）**不在内核**——它们在 `app/agent/tools/code/`，
由装配层（`qd_tool_face`）与默认注册面（`qd_config._default_tool_specs()` 扫描）
发现后经 `MimocodeAgentConfig.extra_tool_classes` 注入（DI，见下方 from_config）。
内核只认识「通用/机制」工具。

【为什么动态】旧版是静态 import + 硬编码 `MIMOCODE_TOOL_CLASSES` 映射。现改为
扫描 [本目录, kernel/caps] 两处、按 BaseTool 子类 `.name` 建映射；
新增工具=新增文件（不以 `_` 开头即纳入）。

【域工具注入（DI，不建全局注册表）】`from_config(config, extra_classes=...)`
把上层注入的 name→class 与内核目录合并解析。依赖方向恒为 app → kernel：
内核不认识任何具体域工具名，也不扫描 `app/agent/tools/`（否则即反向依赖）。

【扫描规则（与 `tools/_provider.py` 的 `_` 前缀约定一致）】
  · 跳过 `__init__` 与 `_` 前缀模块（如 tools/code/_edit_cc_impl.py 是 edit 的 CC 实现，
    会以 name="Edit" 与小写 "edit" 撞名）。
  · 只收 `cls.__module__ == 模块名` 的 BaseTool 子类（不误收 import 进来的基类）。
  · 以实例 `.name` 的小写为键，与上游 lowercase 目录口径一致。

【MIMOCODE_CORE_TOOL_NAMES 仍为显式策略表】它是"默认启用哪些工具"的**策略**，
不是"有哪些工具"的**发现**——compact/actor 存在但默认不启用，故不能由扫描自动
全量塞进默认配置（会改变行为）。扫描只负责提供 name→class 目录。
★ 名单里只有**内核目录内**的工具（read/task）：域工具由上层默认注册面
  （`qd_config._default_tool_specs()` 扫描 `app/agent/tools/`）生成，内核默认
  配置不再引用任何域工具名（依赖方向 app → kernel）。
"""
from __future__ import annotations

import importlib
import inspect
import logging
from pathlib import Path
from typing import Any

from ..tool import BaseTool, ToolException, ToolRegistry

logger = logging.getLogger(__name__)

_PKG = __name__                       # app.agent.kernel.tools
_KERNEL_DIR = Path(__file__).resolve().parent
# 内核能力库（caps）：task/actor/compact 等通用能力在 kernel/caps，发现器一并扫描
# （仍在内核内部，无反向依赖）。
_CAPS_DIR = _KERNEL_DIR.parent / "caps"          # kernel/caps
_CAPS_PKG = _PKG.rsplit(".", 1)[0] + ".caps"     # app.agent.kernel.caps


def _tool_dirs() -> list[tuple[Path, str]]:
    """(目录, 包名) 列表：内核机制工具目录 + 内核能力库（缺则跳过）。

    ★ 刻意**不**扫描 `app/agent/tools/`：那会让内核反向认识上层域工具。
    域工具经 `from_config(..., extra_classes=)` 注入。
    """
    dirs = [(_KERNEL_DIR, _PKG)]
    if _CAPS_DIR.is_dir():
        dirs.append((_CAPS_DIR, _CAPS_PKG))
    return dirs


def _discover_tool_classes() -> dict[str, type[BaseTool]]:
    """扫描内核工具目录（kernel/tools + kernel/caps），按 BaseTool 子类 `.name`（小写）建映射。

    实例化只为读取 `name`（内核对默认配置 `{}` 均可用；失败则告警跳过，
    不因单个工具静态配置不全而拖垮整个目录）。
    """
    out: dict[str, type[BaseTool]] = {}
    for tool_dir, pkg in _tool_dirs():
        for py in sorted(tool_dir.glob("*.py")):
            stem = py.stem
            if stem.startswith("_"):        # __init__ / _edit_cc_impl 等非工具模块
                continue
            try:
                mod = importlib.import_module(f"{pkg}.{stem}")
            except Exception as exc:
                # 拔插鲁棒性：单文件 import 失败只跳过该文件，不拖垮内核装配
                # （P2-14，2026-12-20）。
                logger.warning("[kernel.tools] 模块 %s.%s 导入失败，跳过: %s",
                               pkg, stem, exc)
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
                    logger.warning("[kernel.tools] 工具类 %s 实例化失败，跳过: %s", obj.__name__, exc)
                    continue
                key = str(name).lower()
                if key in out and out[key] is not obj:
                    logger.warning("[kernel.tools] 工具名冲突 %r：%s 覆盖 %s",
                                   key, obj.__name__, out[key].__name__)
                out[key] = obj
    return out


# name（小写）→ 工具类。由扫描装配（拔插：新增文件即生效）。
MIMOCODE_TOOL_CLASSES: dict[str, type[BaseTool]] = _discover_tool_classes()

# MiMo 默认核心集（**策略表**，非发现表）：compact/actor 存在但默认不启用。
# ★ 只列内核目录内的工具；域工具（tools/<域>/）由上层 QD 的默认注册面扫描登记
#   + extra_tool_classes 注入，内核不认识它们。
MIMOCODE_CORE_TOOL_NAMES = ("read", "task")


class MimocodeToolRegistry(ToolRegistry):
    """Registry for MiMo's lowercase non-Codex tool ids."""

    @classmethod
    def from_config(cls, config: list[dict[str, Any]],
                    extra_classes: dict[str, type[BaseTool]] | None = None) -> "MimocodeToolRegistry":
        """按 config 装配工具实例。

        Args:
            config: ``[{"tool": "bash", "config": {...}}, ...]``。
            extra_classes: 上层注入的 ``name(小写) -> BaseTool 子类``。用于**域工具
                DI**（如编码域 bash/edit 由 QD 装配层注入）；内核目录仍是基座，
                同名时注入者胜。None/{} ⇒ 只用内核目录（默认行为不变）。
        """
        catalogue = {**MIMOCODE_TOOL_CLASSES, **(extra_classes or {})}
        registry = cls()
        for tool_spec in config:
            tool_name = tool_spec.get("tool")
            if not tool_name:
                raise ToolException(f"Tool specification missing 'tool' field: {tool_spec}")
            normalized = str(tool_name).lower()
            tool_class = catalogue.get(normalized)
            if tool_class is None:
                raise ToolException(f"Unknown tool type: {tool_name}. MiMo catalogue: {sorted(catalogue)}")
            registry.register(tool_class(tool_spec.get("config", {})))
        return registry


__all__ = [
    "MIMOCODE_CORE_TOOL_NAMES",
    "MIMOCODE_TOOL_CLASSES",
    "MimocodeToolRegistry",
]