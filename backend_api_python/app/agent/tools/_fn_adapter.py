# -*- coding: utf-8 -*-
"""FnToolAdapter — 把现有"裸函数工具"零改动适配成 mimoagent BaseTool。

迁移边界（v2 大包大揽版）：tools/ 整层保留，函数体一行不动，只换外包装。

契约对账（§7.21 三对账，全部沿用现行约定）：
  1. name/description/parameters ← func_to_openai_schema(func)
     （docstring 的 Returns: 段是返回结构契约真源，由 _schema_gen 采样进 description）
  2. 返回值序列化 ← 观测层 observe()（唯一裁切点 + 唯一落盘点，§4.2）；
     失败/引用型输出不落盘、直接透传统一文本
  3. requires_confirm ← 签名带 `confirm` 参数的工具（trading_tools 人工确认闸），
     由 QDAgent 的 ActionInterceptor 消费；函数内 confirm 硬闸保留（双保险）

幻觉参数容忍：模型多给的未知参数不炸——无 **kwargs 的函数静默丢弃未知键并在
metadata 留痕（延续旧系统"幻觉调用纠正"精神）。

output_kind：注册时声明输出种类，"data"（默认，落盘+开窗）/"reference"（盘上已有
原件，透传不落盘）。二进制由 observe() 自动识别转 save_artifact，不靠此开关。
"""
from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable

try:  # 生产运行时（backend_api_python 为根）
    from ._base import ToolResult, func_to_openai_schema
    from ._observe import observe, save_artifact
except ImportError:  # app/agent 直接在 sys.path 时（cli/测试路径）
    from ._base import ToolResult, func_to_openai_schema
    from ._observe import observe, save_artifact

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
        # 注册名覆盖：函数名与提示词契约名不一致时，允许注册名
        # 对齐——模型只认契约名，函数名留作历史兼容（search 旧名可定位）。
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
        # 输出种类：data（默认，落盘+开窗）/ reference（盘上已有原件，透传不落盘）。
        # 二进制由 observe() 自动识别转 save_artifact，不在此声明。
        self.output_kind = "data"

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
        """执行工具：数据走 observe()（唯一裁切点+落盘点），错误/引用不落盘。

        观测层接线（规格 §4.2/§4.3）：本方法是函数工具的**唯一出口**——
          · 失败（ToolResult.success=False / {"error":...} payload）→ 错误文本透传，不落盘；
          · reference（盘上已有原件）→ 透传统一文本，不落盘；
          · data（默认）→ observe() 落盘 + 开窗，观测文本 = 指针行 + 窗口 + footer。
        """
        kwargs = dict(params or {})
        # 元工具契约：签名里带 `_context` 的工具会自动拿到执行上下文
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

        # ── 错误通道（不落盘、不计 records、不写 footer）───────────────────────
        if isinstance(result, ToolResult) and not result.success:
            text = f"[工具执行失败] {result.error}" if result.error else ""
            return ToolOutput(output=text, success=False, metadata=metadata)
        if isinstance(result, dict) and "error" in result and \
                all(k in ("error", "retriable") for k in result):
            # 根因修复（规格 §4.3 H/§7）：{"error":...} 当 success payload 返回的
            # 35 个工具，在此统一转失败通道——错误文本透传、不落盘、不计 records。
            return ToolOutput(output=f"Error: {result['error']}",
                              success=False, metadata=metadata)

        # ── 数据 / 引用通道 ────────────────────────────────────────────────────
        payload = result.output if isinstance(result, ToolResult) else result
        if isinstance(result, ToolResult) and getattr(result, "metadata", None):
            metadata = {**metadata, **result.metadata}
        if self.output_kind == "reference":
            # 盘上已有原件（skill/artifact/runner 摘要）：透传，不落盘
            text = ToolResult.from_raw(payload).to_str()
            out_meta = metadata
        else:
            obs, ometa = observe(self.name, params or {}, payload)
            text = obs
            out_meta = {**metadata, **ometa}
        if getattr(self, "capture_raw", False):
            # 结构化快照（runner 专用）：脚本化取数需要机器可读产物。
            try:
                import json as _json
                out_meta = {**out_meta, "qd_raw_json": _json.dumps(
                    payload if isinstance(payload, (dict, list)) else {"value": payload},
                    ensure_ascii=False, default=str)}
            except Exception:
                pass
        return ToolOutput(output=text, success=True, metadata=out_meta)

    @staticmethod
    def _to_output(result: Any, metadata: dict, capture_raw: bool = False) -> ToolOutput:
        """旧口径文本出口（契约测试 test_v37 直接调用；execute() 已改走 observe()）。

        保留为 legacy 文本助手：ToolResult/dict-error/裸数据 → 旧 to_str 文本，
        文本逐字等价改造前口径（F16 契约）。新链路不再经此函数裁切/落盘。
        """
        extra: dict = {}
        if capture_raw:
            try:
                import json as _json
                raw = result.output if isinstance(result, ToolResult) else result
                metadata = {**metadata, "qd_raw_json": _json.dumps(
                    raw if isinstance(raw, (dict, list)) else {"value": raw},
                    ensure_ascii=False, default=str)}
            except Exception:
                pass
        if isinstance(result, ToolResult):
            text = result.to_str()
            success = bool(result.success)
            if not success and result.error:
                text = f"[工具执行失败] {result.error}"
            if getattr(result, "metadata", None):
                extra = dict(result.metadata)
        elif isinstance(result, dict) and set(result.keys()) == {"error"}:
            text = f"Error: {result['error']}"
            success = False
        else:
            text = ToolResult.from_raw(result).to_str()
            success = True
        out_meta = {**metadata, **extra} if extra else metadata
        return ToolOutput(output=text, success=success, metadata=out_meta)
