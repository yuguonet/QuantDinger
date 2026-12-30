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

# P0-4（2026-12-14）：双 try/except 删——两分支导同一相对路径（._base/._observe），
# 异常时 except 死代码；tool 子目录 relative import 在生产/测试两种 sys.path 下
# 都成立（无路径差异），保留单一导入路径即可。
from ._base import ToolResult, func_to_openai_schema
from ._observe import observe, save_artifact

from ..kernel.tool import BaseTool, ToolOutput

# K6 过渡垫（取优 mimo/opencode 契约后）：结果级失败判据——
# 真值 `error` 键即使与数据键同存也算失败（工具违反「成功/失败二元」契约，整条丢弃、不落盘）；
# `error=None/""/空容器/False` 仅占位，不判失败（避免误丢带 error 占位的正常数据）。
# ⚠ 本判据只作过渡垫，不作核心判据——工具层应改用 ToolResult(success=False)/raise（B1/B2/B3）。
_ERROR_EXTRA_KEYS = {"error", "retriable", "errno", "code", "msg", "message",
                     "hint", "reason", "detail", "status", "ok", "success"}
_ERROR_FALSY = (None, "", [], {}, False)


def _is_error_payload(result: Any) -> bool:
    """错误 payload 判定（结果级 success/fail 二元，取优 mimo/opencode 契约）：

    · success 显式 False → 失败；ok 显式 False 且无结果键（纯元数据）→ 失败
      （带 reason/diagnostics/kind/target 等结果键的 ok=False 是校验结论，照常透传）；
    · status=='error' → 失败；
    · error 键为**真值**（非 None/""/空容器/False）→ 失败（含与数据键同存——工具违反二元
      契约，整条丢弃、不落盘，K6 真漏根因）；
    · 兼容旧口径：含 error 且纯元数据键（无数据键）→ 失败。
    error=None/"" 占位不判失败，避免误丢带 error 占位的正常数据。
    """
    if not isinstance(result, dict):
        return False
    if result.get("success") is False:
        return True
    if result.get("ok") is False:
        # H3 修复 2026-12-26：`ok=False` 可能是"校验结论"（verify 工具返回
        # ok=False + reason/diagnostics）——只有无结果键（纯元数据）才当错误通道。
        if not (set(result) - _ERROR_EXTRA_KEYS):
            return True
    if str(result.get("status", "")).strip().lower() == "error":
        return True
    if result.get("error") not in _ERROR_FALSY:
        return True
    if "error" in result and not (set(result) - _ERROR_EXTRA_KEYS):
        return True
    return False


def _parse_output_kind(func) -> str:
    """从 docstring 的 `Output-Kind:` 标签读输出种类（默认 data；reference=盘上已有原件透传不落盘，P1-2）。"""
    doc = inspect.getdoc(func) or ""
    for line in doc.split("\n"):
        s = line.strip().lower()
        if s.startswith("output-kind:") or s.startswith("输出种类:"):
            return "reference" if "reference" in s else "data"
    return "data"


def _parse_capture_raw(func) -> bool:
    """从 docstring 的 `Output-Capture: raw` 标签读结构化快照开关（默认 False，P1-2）。"""
    doc = inspect.getdoc(func) or ""
    for line in doc.split("\n"):
        s = line.strip().lower()
        if s.startswith("output-capture:") or s.startswith("输出捕获:"):
            return "raw" in s
    return False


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
        self.output_kind = _parse_output_kind(func)
        self.capture_raw = _parse_capture_raw(func)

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
            # 2026-12-29：失败结果的结构化 metadata 必须随 ToolOutput 透传——
            # tool_fail 靠 `metadata.correctable` 分辨"参数可修正首败豁免"，
            # 不再靠错误文案字符串白名单猜语义。
            _meta = {**metadata, **(getattr(result, "metadata", None) or {})}
            return ToolOutput(output=text, success=False, metadata=_meta)
        if _is_error_payload(result):
            # 根因修复（规格 §4.3 H/§7）：error/ok=False/status=error 且无数据键，统一转失败通道。
            _msg = (result.get("error") or result.get("message")
                    or result.get("msg") or result.get("reason") or "unknown error")
            _meta = dict(metadata)
            if isinstance(result, dict) and result.get("correctable") is True:
                _meta["correctable"] = True
            return ToolOutput(output=f"Error: {_msg}",
                              success=False, metadata=_meta)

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
        # H2 修复（2026-12-17 审计）：幻觉/多余参数此前只进 metadata（不渲染）⇒
        # 模型传错参拿正常结果、无从自纠。尾注注入观测文本——最便宜的自纠偏杠杆
        #（单点改动全工具受益）：模型看到"哪些参数被忽略"即知参数名写错。
        if dropped:
            text = (text or "") + (
                "\n[提示] 以下参数名不在本工具签名里（已忽略）："
                + ", ".join(dropped) + "——请核对参数名后重试。")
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
        elif _is_error_payload(result):
            text = f"Error: {result.get('error') or result.get('message') or result.get('msg') or 'unknown error'}"
            success = False
        else:
            text = ToolResult.from_raw(result).to_str()
            success = True
        out_meta = {**metadata, **extra} if extra else metadata
        return ToolOutput(output=text, success=success, metadata=out_meta)
