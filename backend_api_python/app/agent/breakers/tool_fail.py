# -*- coding: utf-8 -*-
"""③⑥ 工具失败熔断（两半归一，方案 P4-1 步 2，2026-12-15）。

**平移契约**：qd_agent._execute_action_impl 的两段（预检 ban :655-670 + 失败登记
:757-782）原地迁来——判据/文案一字不改，只挪居住点。两半是同一机制：
同读 `_qd_banned_tools`（run 级台账，agent 属性——C11.1 分层）、同 env
`QD_TOOL_FAIL_BAN`、同 trace 事件 `tool_banned`（rehit=True 预检 / rehit=False 登记）。

**为什么不做偶发重试**（原注释随迁）：Run K 实测同一失败空转重试可烧穿整轮预算。

★ 2026-12-17 增补判据：**拦截器结果不算工具失败**（`metadata.intercepted`）——
  工具没被执行，不存在"失败"；首拦豁免、同工具连拦 ≥2 才熔断（详见 `on_failure`）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from ..run_context import RunContext


def precheck(action: dict, banned_tools: Dict[str, str]) -> Optional[dict]:
    """③ 预检 ban：名字在熔断台账 ⇒ 返回短路观测体（调用方 emit trace rehit=True）。"""
    name = str(action.get("tool") or "")
    if name in banned_tools:
        _err = banned_tools[name]
        return {"output": (f"[工具已熔断] {name} 本轮已失败（{_err}），不再调用。"
                          "请如实上报该维度未获取，或改用其他工具完成剩余工作。"),
                "success": False,
                "metadata": {"tool": name, "banned": True, "error": _err}}
    return None


def on_failure(action: dict, result: Any, ctx: RunContext,
               banned_tools: Dict[str, str], ban_enabled: bool,
               code_call_retry_max: int = 1) -> Tuple[bool, Optional[str]]:
    """⑥ 失败登记（super 之后调用）：success is False ⇒
    ban 路径登记台账（返回 True，调用方 emit trace rehit=False）；
    env 回退路径同工具连败 ≥3 ⇒ 返回一次性提示文案（调用方 add_message）。

    **修正判据**（原注释随迁）：mimo `ToolOutput.to_dict()` 只有
    output/success/metadata/media —— **没有 "error" 键**（旧实现判
    result.get("error") 实际永不命中，连败提示从未触发过）。
    现判 success is False；成功调用不进球（也不再清 streak，熔断态不可解除）。

    **code_call 修代码重跑**（2026-12-29「代码即结果」落地）：code_call 失败
    （语法/执行/超时/嵌套工具抛错）时，代码本身是可修正的产物——首败不应直接
    封死元工具，否则模型只能丢下量化路径转 web_search。给 `code_call` 保留
    `code_call_retry_max` 次「按报错修代码后重跑」的机会，超过次数再走原熔断。
    """
    name = str(action.get("tool") or "")
    if not (isinstance(result, dict) and result.get("success", True) is False):
        return (False, None)
    _err = str(result.get("output") or "执行失败")[:200].replace("\n", " ").strip()
    # 策略拦截 ≠ 工具失败（2026-12-17）：拦截器（bash 文件操作/危险面/交易确认…）
    # 返回 success=False 时，工具**根本没执行**——按失败记账会让一次误用把整轮
    # 封死。实测：代码任务里模型用 heredoc 写文件被拦（引导"改用 write"），随后
    # 合法地 `python dedup.py` 验证却被"本轮已失败"反复拒绝 ⇒ bash 无法再用于
    # 终端操作，模型原样重试烧穿步数（274s/45 次 LLM 后截断）。
    # 处置：首拦豁免（拦截文案本身已含"该换哪个工具"的引导），同工具连续 ≥2 拦
    # 才熔断（防"被拦了还原样重试"的空转，保留原治理意图）。
    if (result.get("metadata") or {}).get("intercepted"):
        _n = int(ctx.correctable_streak.get(name, 0)) + 1
        ctx.correctable_streak[name] = _n
        if _n < 2:
            return (False, None)
    # code_call 修代码重跑（2026-12-29）：失败元工具本身是可修正产物，首败不熔断，
    # 只注入「按报错修代码后重跑一次」的引导；二败再走原熔断（封死 code_call）。
    if name == "code_call":
        _max = max(0, int(code_call_retry_max))
        _n = int(ctx.code_call_retry_streak.get(name, 0)) + 1
        ctx.code_call_retry_streak[name] = _n
        if _max > 0 and _n <= _max:
            return (False, f"（code_call 可修复重试）code_call 执行失败：{_err[:160]}。"
                           "请先读取该次 stderr_path / calls_path 落盘内容定位原因（语法、"
                           "参数、超时或嵌套工具失败），修正代码（需要并发时用 parallel_call）"
                           "或改用 call_tool 处理嵌套工具异常后**重跑一次**；不要原样重试同一段"
                           "代码，也不要放弃量化路径转其他工具。")
    # 可修正参数错误（2026-12-29 结构化，替代原错误文案字符串白名单）：
    # 工具失败时由工具/适配器显式标 `metadata.correctable=True`（read_artifact 的
    # 路径/批量上限错误；skill_run 的参数/档位/overrides 错误；mcp arguments 非法）。
    # 属"机械可修"：**首败不熔断整轮**——给一次按 hint 改正后重试的机会（二败才 ban）。
    if (result.get("metadata") or {}).get("correctable"):
        _n = int(ctx.correctable_streak.get(name, 0)) + 1
        ctx.correctable_streak[name] = _n
        if _n < 2:
            return (False, f"（参数可修正）{name} 调用参数有误：{_err[:160]}。"
                           "请按报错/hint 改正参数后**再调一次**"
                           "（如日期参数名用 day、参数放 kwargs）；不要原样重试。")
    if ban_enabled:
        banned_tools[name] = _err or "执行失败"
        return (True, None)
    # 旧行为（env 回退）：同工具连败 ≥3 ⇒ 注入一次"换策略"提示
    streak = (ctx.tool_fail_streak.get(name, 0) + 1)
    ctx.tool_fail_streak[name] = streak
    if streak >= 3 and not ctx.tool_fail_notified.get(name, False):
        ctx.tool_fail_notified[name] = True
        ctx.tool_fail_streak[name] = 0
        msg = (f"（工具连败提示）工具 {name} 已连续失败 3 次。"
               "请停止原样重试：换用其他工具、简化参数，或改用结构化参数形式。"
               "同一失败反复重试不会得到不同结果。")
        return (False, msg)
    return (False, None)
