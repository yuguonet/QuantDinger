# -*- coding: utf-8 -*-
"""FnToolAdapter — 把现有"裸函数工具"零改动适配成 mimoagent BaseTool。

迁移边界（v2 大包大揽版）：tools/ 整层保留，函数体一行不动，只换外包装。

契约对账（§7.21 三对账，全部沿用现行约定）：
  1. name/description/parameters ← func_to_openai_schema(func)
     （docstring 的 Returns: 段是返回结构契约真源，2026-09-21 收束后不再采样）
  2. 返回值序列化 ← ToolResult.to_str()（现行 token 最省格式：扁平 dict 逐行
     k:v、表形/嵌套统一 TSV 或点路径键值，彻底去 JSON 冗余）
  3. requires_confirm ← 签名带 `confirm` 参数的工具（trading_tools 人工确认闸），
     由 QDAgent 的 ActionInterceptor 消费；函数内 confirm 硬闸保留（双保险）

幻觉参数容忍：模型多给的未知参数不炸——无 **kwargs 的函数静默丢弃未知键并在
metadata 留痕（延续旧系统"幻觉调用纠正"精神）。
"""
from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable

try:  # 生产运行时（backend_api_python 为根）
    from ._base import ToolResult, func_to_openai_schema
except ImportError:  # app/agent 直接在 sys.path 时（cli/测试路径）
    from ._base import ToolResult, func_to_openai_schema

from mimoagent.tools.base import BaseTool, ToolOutput


class FnToolAdapter(BaseTool):
    """裸函数 → mimoagent BaseTool 薄壳。"""

    def __init__(self, func: Callable, *, domain: str = "common", config: dict | None = None,
                 name: str | None = None):
        super().__init__(config)
        self._func = func
        self._domain = domain
        self._schema = func_to_openai_schema(func)
        # func_to_openai_schema 返回 OpenAI 完整信封 {"type":"function","function":{...}}
        # 注册名覆盖（2026-12-05）：函数名（如 actor_run）与提示词契约名（actor）不一致
        # 时，允许注册名对齐——模型只认契约名，函数名留作历史兼容（search 旧名可定位）。
        if name:
            if "function" in self._schema:
                self._schema["function"] = {**self._schema["function"], "name": str(name)}
            else:
                self._schema = {**self._schema, "name": str(name)}
        self._fn = self._schema.get("function") or self._schema
        sig = inspect.signature(func)
        self._params = list(sig.parameters)
        self._accepts_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        # 人工确认闸标记：签名带 confirm 参数（trading_tools 约定）
        self.requires_confirm = "confirm" in sig.parameters

    @property
    def name(self) -> str:
        return self._fn["name"]

    @property
    def description(self) -> str:
        return self._fn.get("description") or (self._func.__doc__ or "").strip().split("\n")[0]

    @property
    def domain(self) -> str:
        return self._domain

    def get_function_parameters(self) -> dict:
        return self._fn.get("parameters") or {"type": "object", "properties": {}}

    def execute(self, params: Any, context: dict | None = None) -> ToolOutput:
        kwargs = dict(params or {})
        # 元工具契约（2026-10-01）：签名里带 `_context` 的工具会自动拿到执行上下文
        # （含 env/model/**当前 agent**）。下划线开头 ⇒ func_to_openai_schema 不写入
        # schema，模型既看不到也传不了，只有本适配器能注入 —— 工具发现类元工具
        # （search_tools/activate_tools）靠它把"激活"登记回当前会话的 agent。
        if "_context" in self._params:
            kwargs["_context"] = context
        dropped: list[str] = []
        if not self._accepts_var_kw:
            for key in list(kwargs):
                if key not in self._params:
                    dropped.append(key)
                    kwargs.pop(key)
        metadata: dict[str, Any] = {"tool": self.name, "domain": self._domain}
        if dropped:
            metadata["dropped_params"] = dropped
        try:
            result = self._func(**kwargs)
            if inspect.isawaitable(result):
                result = asyncio.run(result)
        except Exception as e:  # 工具失败→观察值，不终止循环（mimoagent 约定）
            return ToolOutput(
                output=f"Error: {self.name} 执行失败: {e}",
                success=False,
                metadata=metadata,
            )
        return self._to_output(result, metadata, getattr(self, "capture_raw", False))

    @staticmethod
    def _to_output(result: Any, metadata: dict, capture_raw: bool = False) -> ToolOutput:
        extra = {}
        if capture_raw:
            # 结构化快照（2026-12-04，runner 专用）：脚本化取数需要机器可读产物。
            # 只在本进程内由 `_runner` 置位；主循环默认 False ⇒ metadata/观测零变化，
            # 不会让每次工具调用的 trace 膨胀。
            try:
                import json as _json
                raw = result.output if isinstance(result, ToolResult) else result
                metadata = {**metadata, "qd_raw_json": _json.dumps(
                    raw if isinstance(raw, (dict, list)) else {"value": raw},
                    ensure_ascii=False, default=str)}
            except Exception:
                pass
        extra = {}
        if isinstance(result, ToolResult):
            text = result.to_str()
            success = bool(result.success)
            if not success and result.error:
                text = f"[工具执行失败] {result.error}"
            if getattr(result, "metadata", None):
                extra = dict(result.metadata)
        elif isinstance(result, dict) and set(result.keys()) == {"error"}:
            # 金融工具失败约定：{"error": ...}
            text = f"Error: {result['error']}"
            success = False
        else:
            text = ToolResult.from_raw(result).to_str()
            success = True
        out_meta = {**metadata, **extra} if extra else metadata
        return ToolOutput(output=text, success=success, metadata=out_meta)
