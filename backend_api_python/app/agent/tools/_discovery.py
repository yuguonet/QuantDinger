# -*- coding: utf-8 -*-
"""tools 层通用 BaseTool 发现器 —— 目录即域，扫描即注册。

【为什么需要】tools 层是拔插层：新增/删除工具文件必须**零代码改动**生效。
此前只有编码域有 `code/_discovery.py`；`code_call` 于 2026-12-21 从 `tools/code/`
移到 `tools/` 根（common 公共域）。若此时由 `qd_tool_face` 硬 import 类名，
就等于每新增一个根目录工具都要改框架代码 —— 违反拔插约束。本模块把
"扫目录 → 收 BaseTool 子类"抽成**唯一实现**，根目录与各领域子目录共用。

【扫描规则（与内核发现器同口径）】
  · 只扫**该目录顶层** `*.py`，**不递归** —— 扫根目录不会误收子目录里的域工具；
  · 跳过 `__init__` 与 `_` 前缀模块（支撑模块/私有实现不注册）；
  · 只收**本模块定义**的 BaseTool 子类（不误收 import 进来的基类）；
  · 键 = 实例 `.name` 小写，与内核 lowercase 目录口径一致。

【易错点】
  1. **不缓存**：每次 agent 构造时现扫（与改造前一致），新增文件即时生效；
     加进程级缓存会让热更新失效。
  2. 单文件 import 失败只跳过 + 告警，不拖垮整层装配（与内核同口径）。
  3. 根目录扫描会 import 全部根模块（`artifact_tools`/`exec_tools`/…）—— 它们
     本就被 `_provider` 扫过，无新增副作用。
"""
from __future__ import annotations

import importlib
import inspect
import logging
from pathlib import Path

from ..kernel.tool import BaseTool

logger = logging.getLogger(__name__)

_TOOLS_DIR = Path(__file__).resolve().parent   # app/agent/tools
_TOOLS_PKG = __name__.rsplit(".", 1)[0]        # app.agent.tools


def _scan(directory: Path, pkg: str) -> dict[str, type[BaseTool]]:
    """扫 `directory` 顶层模块，返回 ``name(小写) -> BaseTool 子类``。"""
    out: dict[str, type[BaseTool]] = {}
    for py in sorted(directory.glob("*.py")):
        stem = py.stem
        if stem.startswith("_"):        # __init__ / 支撑模块
            continue
        try:
            mod = importlib.import_module(f"{pkg}.{stem}")
        except Exception as exc:
            logger.warning("[tools.discovery] 模块 %s 导入失败，跳过: %s", stem, exc)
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
                logger.warning("[tools.discovery] 工具类 %s 实例化失败，跳过: %s",
                               obj.__name__, exc)
                continue
            out[str(name).lower()] = obj
    return out


def discover_common_tool_classes() -> dict[str, type[BaseTool]]:
    """`tools/` **根目录**（common 公共域）的 BaseTool 子类。

    ★ 公共域不含子目录内容（用户裁定 2026-12-21）：这里只扫根，不递归。
      子目录（code/finance/…）各由自己的发现器负责。
    """
    return _scan(_TOOLS_DIR, _TOOLS_PKG)


def discover_all_tool_classes() -> dict[str, type[BaseTool]]:
    """扫 `tools/` 根 + **所有领域子目录**，返回全部 BaseTool 子类。

    ★ 主框架（qd_tool_face / plan / qd_smoke）只认这一口 —— 它**不写任何域名**，
      不知道仓库里存在哪些域；域由类自身的 `.domain` 属性携带（目录即域，
      `_scan` 只管把文件扫进来）。新增一个领域目录时主框架零改动。
    ★ 只扫一层子目录（当前层次结构就是一层），且要求子目录是包（有 `__init__.py`）。
    ★ 模块 import 成本不新增：`_provider` 本来就会扫全部子目录注册函数工具。
    """
    out = _scan(_TOOLS_DIR, _TOOLS_PKG)
    for sub in sorted(_TOOLS_DIR.iterdir()):
        if not sub.is_dir() or sub.name.startswith(("_", ".")):
            continue
        if not (sub / "__init__.py").is_file():   # 非包目录（artifact 输出等）跳过
            continue
        out.update(_scan(sub, f"{_TOOLS_PKG}.{sub.name}"))
    return out


def code_only_tool_domains() -> set[str]:
    """扫描 `tools/<domain>/__init__.py` 的 `TOOLS_VIA_CODE=True` 标记。

    2026-12-29 用户裁定「内核外部全部不直调」：域插件在自己的包 `__init__`
    声明只走代码通道（`code_call` 的 `tools.<name>(**params)`），框架只读标记、
    不写任何域名（约束 #2）。声明即契约：新增 code-only 域只改该域 `__init__.py`。
    """
    out: set[str] = set()
    for sub in sorted(_TOOLS_DIR.iterdir()):
        if not sub.is_dir() or sub.name.startswith(("_", ".")):
            continue
        if not (sub / "__init__.py").is_file():
            continue
        try:
            pkg = importlib.import_module(f"{_TOOLS_PKG}.{sub.name}")
            if bool(getattr(pkg, "TOOLS_VIA_CODE", False)):
                out.add(sub.name)
        except Exception as exc:  # noqa: BLE001 —— 单个域包失败不影响其他域
            # fail-closed：读不到标记时按 code-only 处理（宁可隐藏直调 schema，
            # 也不能因域包异常让该域函数工具回落到直调面）。
            out.add(sub.name)
            logger.warning("[tools.discovery] 读取 %s 的 TOOLS_VIA_CODE 失败（按 code-only 闭锁）: %s",
                           sub.name, exc)
    return out


__all__ = ["discover_common_tool_classes", "discover_all_tool_classes",
           "code_only_tool_domains"]