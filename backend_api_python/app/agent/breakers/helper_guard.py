# -*- coding: utf-8 -*-
"""code_call helper 调用方式护栏（2026-12-29「代码即结果」收紧·第二轮）。

**背景**：实测「明天买什么股」轮次，模型把 code_call 描述里的「`call_tool(name,
**params)`」误读成「`tools.call_tool(...)`」，在首个 code_call 里写了 7 个
`tools.call_tool(...)` 嵌套调用。runner 注入的 helper 只有两种合法形态：
  - 模块级函数 `call_tool(name, **params)`（`_code_call_runner.py` 的 `call_tool`）；
  - 对象方法 `tools.<工具名>(**params)`（`_ToolsProxy.__getattr__`）。
`tools` 是**按需代理**，没有 `call_tool` 属性 → 7 个调用全部 `AttributeError:
tools 无此工具: call_tool`，首个 code_call 空跑全灭，被迫整批重跑同一份取数
（实测 9 次 code_call 里前 3 次都因 API 误用浪费，且外层 code_call 本身
returncode=0，现有 tool_fail / no_progress 熔断全部失明）。

**定位**：运行时结构性护栏（确定性 AST 判据，非提示词重写）。`code_call` 是框架
元工具（domain=common），引用它不违反反领域耦合。判据只认「`tools.call_tool`
属性访问」这一确定性语法特征，不做任何领域判断。

**判据**：AST 中出现 `ast.Attribute` 且 `value.id == "tools"` 且 `attr ==
"call_tool"`（覆盖 `tools.call_tool(...)` 调用与 `tools.call_tool` 引用两种形态）
→ 执行前短路，返回纠正。模块级 `call_tool(...)` 与 `tools.<名>(...)` 均放行，
不误伤合法写法。

**fail-open**：非 code_call / code 缺失 / AST 解析失败一律放行，不阻断主链。
"""
from __future__ import annotations

import ast
from typing import Any, Dict, Optional

from ..run_context import RunContext
from ._env import breaker_flag


def _has_tools_call_tool(code: str) -> bool:
    """AST 判定代码中是否出现 `tools.call_tool` 属性访问（领域无关，确定性）。

    语法错误向上抛，由 `check` 兜底 fail-open。
    """
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            value = node.value
            if isinstance(value, ast.Name) and value.id == "tools" \
                    and node.attr == "call_tool":
                return True
    return False


def check(action: dict, ctx: RunContext) -> Optional[Dict[str, Any]]:
    """code_call helper 调用方式护栏。

    Returns: None=放行；dict=短路体（output/success/metadata），调用方直接 return
    不再执行 super。判据见模块头。
    """
    if str(action.get("tool") or "") != "code_call":
        return None
    if not breaker_flag("QD_CODE_CALL_HELPER_GUARD", True):
        return None
    params = action.get("params")
    if not isinstance(params, dict):
        return None
    code = params.get("code")
    if not isinstance(code, str) or not code.strip():
        return None
    try:
        bad = _has_tools_call_tool(code)
    except Exception:              # noqa: BLE001 —— 解析失败一律放行，不阻断主链
        return None
    if not bad:
        return None
    return {
        "output": (
            "[helper 断路] code_call 里写了 `tools.call_tool(...)`，这个 API 不存在。"
            "runner 注入的两种合法写法：\n"
            "  1. 模块级函数 `call_tool(name, **params)`（按工具名显式派发，返回结果字典）；\n"
            "  2. 对象方法 `tools.<工具名>(**params)`（`tools` 是按需代理，`dir(tools)` 可查工具名）。\n"
            "注意 `call_tool` 是模块级函数，**不是** `tools` 的方法。请按上面任一合法写法重写，"
            "在**同一个** code_call 里一次写完全部取数逻辑，不要拆分或用错误 API 空跑后重试。"),
        "success": False,
        "metadata": {"tool": "code_call", "helper_guard": True},
    }
