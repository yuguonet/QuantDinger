# -*- coding: utf-8 -*-
"""qd_sdk.tool_bridge —— 工具 → SDK FunctionTool，schema 原样透传。

【为什么不用 @function_tool】装饰器会从类型注解重新生成 schema，等于把现有多份
schema 全部替换掉，必然漂移。这里直接构造 FunctionTool，把工具自身声明的
name/description/parameters 原样塞进去 ⇒ 零转换、零漂移。

【工具来源（SDK 路径，直接装配，不经过 mimo registry）】
  · `discover_all_tool_classes()`：tools/<域>/ 扫描到的 BaseTool 子类（code_call/ast_grep/bash/
    edit/glob/grep/write，插件式发现，约束 #4）；
  · 内核机制工具 read / task：直接实例化（actor/compact 已在 SDK 路径退役，update_plan 按
    方案「直接删」不再注册）；
  · `ToolProvider` 公开函数经 `FnToolAdapter` 挂载（45 个域函数工具，多为 code-only 走 code_call）。
  容器 `ToolBox` 只给 `qd_tool_face` 的 `list_tools/get/get_function_definitions` 用
  （替代 MimocodeToolRegistry）。

【域边界与分层】is_enabled 在 SDKBridgeAgent 宿主上走 `host.is_tool_enabled(name)`
（复用 `qd_tool_face` 的 core / disabled / code-only 判定，与生产同源）；
无宿主时回落静态 `_should_expose`（code-only 域默认不直调，requires_confirm 例外）。

【易错点】strict_json_schema 必须 False：现有 schema 未必符合 OpenAI strict 模式。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading

from agents import FunctionTool

logger = logging.getLogger("qd_sdk")

# 进程级工具注册表缓存（2027-01-01 效率）：见 build_tool_registry docstring。
_REGISTRY_CACHE: dict = {"box": None}
_REGISTRY_LOCK = threading.Lock()

# P2-3（2027-01-01）：只读/幂等工具走 asyncio.to_thread ⇒ SDK 同轮多工具真并行。
# 写类工具（bash/write/edit/code_call/ast_grep）**刻意不并行**：保持串行语义
# （同步执行阻塞 loop ⇒ 同轮其他工具排队），避免同轮文件写竞态。
# env `QD_SDK_TOOL_PARALLEL=0` 一键退回全串行。
_PARALLEL_SAFE_TOOLS = frozenset({
    "read", "read_artifact", "read_skill", "glob", "grep", "web_search",
})


def _parallel_enabled() -> bool:
    return (os.getenv("QD_SDK_TOOL_PARALLEL") or "1").strip().lower() not in (
        "0", "false", "no", "off")


class ToolBox:
    """SDK 路径工具容器（替代 MimocodeToolRegistry）：name→tool 映射 + 定义导出。"""

    def __init__(self, tools=None):
        self._tools = dict(tools or {})

    def list_tools(self):
        return list(self._tools.keys())

    def get(self, name):
        return self._tools.get(name)

    def register(self, tool):
        self._tools[tool.name] = tool

    def get_function_definitions(self):
        out = []
        for t in self._tools.values():
            try:
                out.append(t.get_function_definition())
            except Exception:  # noqa: BLE001
                pass
        return out


def build_tool_registry(force: bool = False) -> ToolBox:
    """SDK 路径直接装配工具（不再用 MimocodeToolRegistry / _default_tool_specs）。

    进程级复用（2027-01-01 效率）：工具实例无会话态（read_files/tasks 在
    host._tool_state 的 context 里，ToolBox 全仓无 register 写点），此前每会话
    new 一次 60 个适配器是纯浪费。`force=True` 重建（测试/热更新用）；
    构建失败不写缓存（下次仍重试）。
    """
    if not force:
        box = _REGISTRY_CACHE.get("box")
        if box is not None:
            return box
    with _REGISTRY_LOCK:
        if not force:
            box = _REGISTRY_CACHE.get("box")
            if box is not None:
                return box
        from ..tools._base import ToolProvider
        from ..tools._discovery import discover_all_tool_classes
        from ..tools._fn_adapter import FnToolAdapter

        tools = {}
        for name, cls in discover_all_tool_classes().items():
            try:
                tools[name] = cls({})
            except Exception as exc:  # noqa: BLE001 —— 单工具失败不拖垮整层
                logger.warning("[qd_sdk] BaseTool 实例化跳过 %s: %s", name, exc)
        # read / task 已迁入 tools/（根目录），由 discover_all_tool_classes 一并发现（2026-12-31 清理批次1）
        provider = ToolProvider.get_or_build()
        for name, fn in provider.get_functions().items():
            if name in tools:
                continue
            try:
                tools[name] = FnToolAdapter(fn, domain=provider.get_domain(name))
            except Exception as exc:  # noqa: BLE001 —— 函数工具适配跳过
                logger.warning("[qd_sdk] 函数工具适配跳过 %s: %s", name, exc)
        box = ToolBox(tools)
        _REGISTRY_CACHE["box"] = box
        return box


def _should_expose(tool) -> bool:
    """无宿主时的静态域边界：复用 code_only_tool_domains()，不另立判断。"""
    try:
        from ..tools._discovery import code_only_tool_domains
        code_only = code_only_tool_domains()
    except Exception:  # noqa: BLE001 —— 读不到标记按闭锁处理（与 qd_tool_face 同口径）
        code_only = None
    dom = (getattr(tool, "domain", "") or "").strip().lower()
    if not dom or dom == "common":
        return True                      # 内核机制工具 + common 域 ⇒ 直调
    if getattr(tool, "requires_confirm", False):
        return True                      # 交易人工确认闸必须保持直调
    if code_only is None:
        return False                     # fail-closed：unknown ⇒ 隐藏直调 schema
    return dom not in code_only


def _make_stop_probe_guardrail():
    """S-2 修（2026-12-31）：停止位探针走 SDK tool_input_guardrail——
    执行前 reject_content，SDK 在 _invoke 之前就拒绝，连手写分支一起删。
    主停止机制在 Agent hooks.on_llm_start（LLM 轮边界 abort）；
    工具级探针是二级保险（防已命中停止位下工具跑副作用）。
    """
    from agents import ToolGuardrailFunctionOutput, tool_input_guardrail

    @tool_input_guardrail
    def _stop_probe(data):
        try:
            from ..qd_hooks import is_stop_requested_run, current_run_id
            _rid = str(current_run_id() or "")
            if _rid and is_stop_requested_run(_rid):
                return ToolGuardrailFunctionOutput.reject_content(
                    "[已停止] 用户已请求中断本轮，工具不再执行。")
        except Exception:  # noqa: BLE001 —— 探针故障不阻断（fail-open）
            pass
        return ToolGuardrailFunctionOutput.allow()

    return _stop_probe


def to_function_tool(t, *, input_guardrails=None) -> FunctionTool:
    d = t.get_function_definition()["function"]

    async def _invoke(ctx, args_json: str):
        params = json.loads(args_json or "{}")
        # ToolContext.context = Runner.run(context=host) 传入的宿主；工具 _context 契约同源
        run_ctx = getattr(ctx, "context", None) if ctx is not None else None
        context = {"agent": run_ctx} if run_ctx is not None else {}
        if run_ctx is not None:
            # BaseTool 执行环境契约（legacy kernel get_tool_context 同源）：
            # env=LocalEnvironment（read/bash/edit…必填）、state=跨轮工具状态（read_files/tasks）、model。
            env = getattr(run_ctx, "env", None)
            if env is not None:
                context["env"] = env
            model = getattr(run_ctx, "model", None)
            if model is not None:
                context["model"] = model
            st = getattr(run_ctx, "_tool_state", None)
            if isinstance(st, dict):
                context["state"] = st
        # P2-3（2027-01-01）：只读/幂等工具放到线程池执行，SDK 同轮多工具不再被
        # 同步 execute 串行化；写类工具保持同步（顺序语义不变）。
        if d["name"] in _PARALLEL_SAFE_TOOLS and _parallel_enabled():
            out = await asyncio.to_thread(t.execute, params, context=context)
        else:
            out = t.execute(params, context=context)
        text = getattr(out, "output", out)
        # 把工具结果回写宿主（tool 消息进 grounding 语料 / trace / post_action 卡片）
        # ★ 回写顺带拿回 post_action 卡给模型的补充文本：下面的 return 才是**模型真正
        #   看到的** observation —— 写进宿主副本的话模型看不到，这曾是主循环内唯一
        #   能把话说到模型面前的通道（guardrail 只有 allow/reject 二值）。
        inject = ""
        rec = getattr(run_ctx, "_record_tool_result", None)
        if callable(rec):
            try:
                inject = rec(d["name"], text, ok=bool(getattr(out, "success", True)),
                             args_json=args_json, tool_call_id=str(getattr(ctx, "tool_call_id", "") or ""),
                             params=params, metadata=getattr(out, "metadata", None)) or ""
            except Exception:  # noqa: BLE001 —— 观测旁路不可打断工具结果
                inject = ""
        inject = str(inject).strip()
        return f"{text}\n\n{inject}" if inject else text

    def _is_enabled(ctx, agent) -> bool:
        host = getattr(getattr(ctx, "context", None), "is_tool_enabled", None)
        if callable(host):
            try:
                return bool(host(d["name"]))
            except Exception:  # noqa: BLE001 —— 判定异常放行（fail-open，与现口径一致）
                return True
        return bool(_should_expose(t))

    return FunctionTool(
        name=d["name"],
        description=d["description"],
        params_json_schema=d["parameters"],
        on_invoke_tool=_invoke,
        strict_json_schema=False,     # 现有 schema 未必符合 OpenAI strict 模式
        is_enabled=_is_enabled,
        tool_input_guardrails=input_guardrails,
        timeout_behavior="error_as_result",
    )


def build_tools(host=None, *, input_guardrails=None) -> list:
    registry = host.tool_registry if host is not None else build_tool_registry()
    out = []
    for name in registry.list_tools():
        try:
            out.append(to_function_tool(registry.get(name),
                                        input_guardrails=input_guardrails))
        except Exception as exc:  # noqa: BLE001 —— 单工具失败不拖垮整层
            logger.warning("[qd_sdk] 工具桥接跳过 %s: %s", name, exc)
    return out
