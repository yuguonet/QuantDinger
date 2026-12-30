# -*- coding: utf-8 -*-
"""⑦ 片段式 code_call 批处理护栏（2026-12-29「代码即结果」落地）。

**背景**：实测「明天买什么股」轮次，模型把取数拆成多个小片段 code_call——
先 `dir(tools)` 探路，再每次只调 1 个工具并 `[:N]` 截断打印（market_breadth /
select_tail_topk / stock_profile 各一段），一步只拿一块数据，最终 5 次 code_call
+ 13 次 read_artifact 才交付，步数预算烧穿。根因不是提示词没写（code_call
description 与 system prompt 已明说「一次写完整」），而是缺结构性护栏：现有
无进展断路器只拦「同参重复」，换参螺旋只拦「同工具 ≥5 次换参」，对「不同工具、
逐工具拆片段」完全失明。

**定位**：运行时护栏（运行时拦截，非提示词重写）。判据全用确定性代码特征
（AST 统计工具调用数 / 内省探路特征），不做任何领域判断——`code_call` 是框架
元工具（domain=common），引用它不违反反领域耦合。

**判据（两级）**：
  1. 探路片段：零工具调用且含 `dir(tools)` / `vars(tools)` / `tools.__dict__`
     内省 → 直接短路（首次即拦，探路在「代码即结果」流程里无合法用途）。
  2. 单工具片段：恰好 1 个工具调用（`tools.<名>(...)` / `call_tool(...)`）、
     无 `for` 循环、字节数低于阈值 → 计入本轮片段计数；计数 ≥ 阈值（默认 2）
     → 短路纠正，强制「合并成一次完整 code_call」。

**阈值口径（2026-12-29 按实测校准）**：扫描 112 个 code_call 代码体，按同一
AST 判据分类——单工具片段体量 235–564B（max=564），合并片段（≥2 工具调用）
306–636B。故 `QD_SNIPPET_BATCH_FRAGMENT_BYTES` 默认 700：仍覆盖全部真实片段
（≤564），同时把 ≥700B 的单工具大段（多为真实处理，非截断片段）排除出片段
计数，减少误伤。`QD_SNIPPET_BATCH_STREAK` 保持 2（1 会误伤合法单工具任务）。

**fail-open**：非 code_call / code 缺失 / AST 解析失败一律放行，不阻断主链。
"""
from __future__ import annotations

import ast
import json
from typing import Any, Dict, Optional, Tuple

from ..run_context import RunContext
from ._env import breaker_env


def _const(node):
    try:
        return ast.literal_eval(node)
    except Exception:
        return "<expr>"


def _call_key(name: str, kwargs: Dict[str, Any]) -> str:
    return str(name) + "|" + json.dumps(kwargs, ensure_ascii=False, sort_keys=True, default=str)


def _analyze(code: str) -> Tuple[int, bool, bool, list]:
    """AST 统计：工具调用数、是否含 for 循环、是否内省探路、调用键（领域无关，确定性）。

    返回 (tool_calls, has_for, is_probe, keys)；语法错误向上抛，由 `check` 兜底 fail-open。
    keys 只用于识别「跨 snippet 重复调用同一工具+同字面参数」；非字面参数记为 <expr>。
    """
    tree = ast.parse(code)
    tool_calls = 0
    has_for = False
    is_probe = False
    keys = []
    for node in ast.walk(tree):
        if isinstance(node, ast.For):
            has_for = True
        if isinstance(node, ast.Call):
            func = node.func
            # tools.<name>(...)
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                    and func.value.id == "tools":
                tool_calls += 1
                if func.attr not in ("call_tool", "parallel_call"):
                    kw = {k.arg: _const(k.value) for k in node.keywords if k.arg}
                    keys.append(_call_key(func.attr, kw))
            # call_tool(...)
            elif isinstance(func, ast.Name) and func.id == "call_tool":
                tool_calls += 1
                if node.args and isinstance(node.args[0], ast.Constant) \
                        and isinstance(node.args[0].value, str):
                    kw = {k.arg: _const(k.value) for k in node.keywords if k.arg}
                    keys.append(_call_key(node.args[0].value, kw))
            # dir(tools) / vars(tools) 内省
            if isinstance(func, ast.Name) and func.id in ("dir", "vars"):
                if node.args and isinstance(node.args[0], ast.Name) \
                        and node.args[0].id == "tools":
                    is_probe = True
        # tools.__dict__ 内省
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == "tools" and node.attr == "__dict__":
            is_probe = True
    return tool_calls, has_for, is_probe, keys


def check(action: dict, ctx: RunContext) -> Optional[Dict[str, Any]]:
    """code_call 片段式批处理护栏。

    Returns: None=放行（计数已按需更新）；dict=短路体（output/success/metadata），
    调用方直接 return 不再执行 super。判据见模块头。
    """
    if str(action.get("tool") or "") != "code_call":
        return None
    params = action.get("params")
    if not isinstance(params, dict):
        return None
    code = params.get("code")
    if not isinstance(code, str) or not code.strip():
        return None
    try:
        tool_calls, has_for, is_probe, keys = _analyze(code)
    except Exception:              # noqa: BLE001 —— 解析失败一律放行，不阻断主链
        return None

    frag_bytes = breaker_env("QD_SNIPPET_BATCH_FRAGMENT_BYTES", 700)
    streak_threshold = breaker_env("QD_SNIPPET_BATCH_STREAK", 2)

    # ① 探路片段：零工具调用 + 内省 → 直接短路（首次即拦）
    if tool_calls == 0 and is_probe:
        streak = getattr(ctx, "snippet_frag_streak", 0) + 1
        try:
            ctx.snippet_frag_streak = streak
        except AttributeError:      # 无槽容器退化：仅本调用内计数，不阻断
            pass
        return {
            "output": (
                "[片段断路] 本轮 code_call 只做了工具名探查（`dir(tools)`），没有调用任何工具、"
                "也没有产出结果——这是在「拆片段」。工具目录已在上下文中，无需探路。按「代码即结果」："
                "直接在**同一个** code_call 里写完整取数逻辑：`tools.<名>(**参数)` 并发调用全部所需工具、"
                "组装 `out` 汇总、末尾只打印要引用的紧凑结果，不要再单独探路。"),
            "success": False,
            "metadata": {"tool": "code_call", "snippet_batch": True,
                         "fragment_kind": "probe", "streak": streak},
        }

    # ② 单工具片段：恰好 1 个工具调用 + 无 for + 小体量 → 计数
    if tool_calls == 1 and not has_for and len(code.encode("utf-8")) < frag_bytes:
        streak = getattr(ctx, "snippet_frag_streak", 0) + 1
        try:
            ctx.snippet_frag_streak = streak
        except AttributeError:      # 无槽容器退化：仅本调用内计数，不阻断
            pass
        if streak >= streak_threshold:
            return {
                "output": (
                    f"[片段断路] 本轮已出现 {streak} 次「单工具片段式」code_call（每次只调 1 个工具并截断打印）。"
                    "按「代码即结果」：把全部取数清单合并进**一个** code_call——一次调用全部所需工具、"
                    "组装汇总 dict、末尾只打印要引用的紧凑结果；不要逐工具/逐字段拆片段，否则会耗尽步数预算。"
                    "如需探查结构，在同一个 snippet 内一次性取数并打印处理结果。"),
                "success": False,
                "metadata": {"tool": "code_call", "snippet_batch": True,
                             "fragment_kind": "single_tool", "streak": streak},
            }
    # ③ 跨 snippet 重复调用同一工具 + 同字面参数（换工具/换参数拆片段之外的另一半盲区）：
    #    首轮已取过的结果必须复用（read_artifact / 缓存），不要重跑。
    if keys:
        seen = getattr(ctx, "snippet_tool_keys", None)
        if seen is None:
            seen = set()
            try:
                ctx.snippet_tool_keys = seen
            except AttributeError:
                pass
        repeated = [k for k in keys if k in seen]
        if repeated:
            names = sorted({k.split("|", 1)[0] for k in repeated})
            return {
                "output": (
                    f"[片段断路] 本轮已取过 {', '.join(names)}（同一工具+同参数）——"
                    "不要重复 code_call 重跑取数。按「代码即结果」：复用首轮已落盘结果"
                    "（用 read_artifact 读回 out_file，或直接基于已有输出计算），"
                    "把剩余计算合并到当前 snippet；只有新缺口才调用未取过的工具/参数。"),
                "success": False,
                "metadata": {"tool": "code_call", "snippet_batch": True,
                             "fragment_kind": "repeat_tool", "tools": names},
            }
        try:
            seen.update(keys)
        except Exception:
            pass
    return None
