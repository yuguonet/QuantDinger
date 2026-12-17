# -*- coding: utf-8 -*-
"""code 域 —— 基础编程小工具（安全、确定性、零外部依赖）。

域 = 子目录名 `code`：`ToolProvider` 扫描 `tools/code/*.py` 里的**公共函数**自动注册为
本域工具（`python_calc` / `regex_test`）。本模块只放**可直接调用的纯函数工具**；
MiMo-Code 的原生 BaseTool（bash/read/edit…）另走 mimo 原生 `coding` 组，不在此列。

内部辅助一律下划线开头，避免被 `_is_tool_function` 判据误注册成工具。
"""
from __future__ import annotations

import ast
import math
import re
from typing import Any, Dict, List, Union

from .._provider import ToolResult

# ── 表达式求值白名单（禁 exec/属性/下标/导入）──────────────────────────────
_BIN_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
}
_UNARY_OPS = {ast.UAdd: lambda a: +a, ast.USub: lambda a: -a}
_CONSTS = {"pi": math.pi, "e": math.e}
_FUNCS = {
    "abs": abs, "round": round, "min": min, "max": max,
    "sqrt": math.sqrt, "floor": math.floor, "ceil": math.ceil,
    "log": math.log, "log10": math.log10, "exp": math.exp,
    "sin": math.sin, "cos": math.cos, "tan": math.tan,
}
_MAX_POW = 1000        # 幂指数上限（防 9**9**9 卡死）
_MAX_EXPR_LEN = 500


def _eval_node(node: ast.AST) -> Any:
    """白名单 AST 求值：只认常量/四则/幂/一元/常量名/白名单函数，其余一律拒绝。"""
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        a = _eval_node(node.left)
        b = _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and isinstance(b, (int, float)) and abs(b) > _MAX_POW:
            raise ValueError("幂指数过大（上限 %d）" % _MAX_POW)
        return _BIN_OPS[type(node.op)](a, b)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_eval_node(a) for a in node.args])
    raise ValueError("不支持的表达式元素：%s" % type(node).__name__)


def python_calc(expression: str) -> Union[Dict[str, Any], ToolResult]:
    """安全计算一个数学表达式（四则/幂/取整/取模 + 少量数学函数），**不执行任意代码**。

    仅支持数字、`+ - * / // % **`、括号、一元正负，以及 `pi`/`e` 常量与
    `abs/round/min/max/sqrt/floor/ceil/log/log10/exp/sin/cos/tan` 函数；不接受变量
    赋值、属性访问、下标、导入、字符串/列表等。用于精确算术（百分比、比值、复利、
    点位换算），避免心算错误。

    Args:
        expression: 数学表达式字符串，如 "100 * 1.08 ** 3"、
            "round((1900 - 1650) / 1650 * 100, 2)"。

    Returns:
        dict: {expression, result, result_type}（result 为 int/float）；
        表达式为空/非法/不支持/结果为非有限值时返回 ToolResult(success=False)。
    """
    expr = str(expression or "").strip()
    if not expr:
        return ToolResult(success=False, error="expression 为空")
    if len(expr) > _MAX_EXPR_LEN:
        return ToolResult(success=False, error="表达式过长（>%d 字符）" % _MAX_EXPR_LEN)
    try:
        val = _eval_node(ast.parse(expr, mode="eval"))
    except ZeroDivisionError:
        return ToolResult(success=False, error="除零")
    except (SyntaxError, ValueError) as e:
        return ToolResult(success=False, error="表达式非法：%s" % e)
    except Exception as e:  # noqa: BLE001 —— 兜底，不把内部异常抛给执行器
        return ToolResult(success=False, error="计算失败：%s" % type(e).__name__)
    if isinstance(val, bool):
        return ToolResult(success=False, error="表达式结果为布尔值，非数值")
    if isinstance(val, float):
        if not math.isfinite(val):
            return ToolResult(success=False, error="结果为非有限值（inf/nan）")
        return {"expression": expr, "result": val, "result_type": "float"}
    return {"expression": expr, "result": val, "result_type": type(val).__name__}


# ── 正则测试 ───────────────────────────────────────────────────────────────
_FLAG_MAP = {"i": re.I, "m": re.M, "s": re.S, "x": re.X, "a": re.A}
_MAX_TEXT = 20000


def regex_test(pattern: str, text: str, flags: str = "",
               max_matches: int = 20) -> Union[Dict[str, Any], ToolResult]:
    """用正则表达式在文本里做匹配测试，返回每条匹配的原文/区间/捕获组。

    用于验证正则写法、抽取子串、调试匹配——**只读匹配，不改文本**。支持标志字母：
    `i`=忽略大小写 / `m`=多行 / `s`=点匹配换行 / `x`=详细模式 / `a`=ASCII。

    Args:
        pattern: 正则表达式（Python `re` 语法）。
        text: 待匹配文本（超长会截断到 20000 字符以控成本，`truncated` 标注）。
        flags: 标志字母串（如 "im"），可空。
        max_matches: 最多返回的匹配条数（默认 20，上限 200）。

    Returns:
        dict: {pattern, flags, count, matches, truncated}；matches=list[{match, span, groups}]，
        count 为返回条数（≤ max_matches）。正则为空/语法错误/非法标志时返回 ToolResult(success=False)。
    """
    pat = str(pattern or "")
    if not pat:
        return ToolResult(success=False, error="pattern 为空")
    fl = 0
    for ch in str(flags or "").strip().lower():
        if ch in _FLAG_MAP:
            fl |= _FLAG_MAP[ch]
        elif ch.strip():
            return ToolResult(success=False,
                              error="不支持的标志：%s（仅 i/m/s/x/a）" % ch)
    try:
        rx = re.compile(pat, fl)
    except re.error as e:
        return ToolResult(success=False, error="正则语法错误：%s" % e)

    src = str(text or "")
    truncated = len(src) > _MAX_TEXT
    if truncated:
        src = src[:_MAX_TEXT]
    cap = max(1, min(200, int(max_matches or 20)))
    matches: List[dict] = []
    try:
        for m in rx.finditer(src):
            if len(matches) >= cap:
                break
            matches.append({
                "match": m.group(0),
                "span": [m.start(), m.end()],
                "groups": list(m.groups()),
            })
    except Exception as e:  # noqa: BLE001
        return ToolResult(success=False, error="匹配失败：%s" % type(e).__name__)
    return {
        "pattern": pat,
        "flags": str(flags or ""),
        "count": len(matches),
        "matches": matches,
        "truncated": truncated,
    }
