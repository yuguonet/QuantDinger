# -*- coding: utf-8 -*-
"""内核 · 工具基座与注册表（压平自 mimoagent.tools.base + mimoagent.tools.registry）。

【为什么 base 与 registry 同模块】上游分两文件避免 `registry -> 具体工具 -> base` 的
环。压平后把具体工具放到 `kernel/tools/`，`ToolRegistry.from_config` 改为**惰性导入**
具体工具类（函数内 import），因此单文件内无导入环。

【契约】ToolOutput 是工具返回的唯一结构；ToolException 仅在「调用本身不可用」时抛，
操作失败返回 ``ToolOutput(success=False)``（保持 metadata 一致，模型看到统一的失败形态）。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ToolOutput:
    """Standard output format for tool execution."""

    output: str
    success: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
    # Media to show the model alongside ``output``:
    # ``{"kind": "image"|"audio"|"video", "media_type": "image/png", "data": "<base64>"}``
    media: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class ToolException(Exception):
    """The tool call itself could not be executed (malformed params / missing context)."""


@dataclass
class ToolConfig:
    """Base configuration for tools. Subclasses extend with tool-specific fields."""


class BaseTool(ABC):
    """Abstract base class for all tools (function-calling mode).

    ``domain``：工具归属域（对齐 ``tools/_provider.py`` 的域口径）。内核与上层共用
    这一字段做**分层决策**（见 ``qd_tool_face._partition_tools``）：
      · ``""``（默认）/ ``common`` / ``meta`` ⇒ 通用，必注入层；
      · ``code`` 等业务域 ⇒ 按需层（注册仍在，靠预选/点名激活）。
    域工具类应显式声明自己的域；声明错误会让整类工具掉出/卡进模型可见面。
    """

    # 归属域；默认空 = 通用（内核机制工具：read/task/compact/actor…）。
    domain: str = ""

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = self._create_config(config or {})

    def _create_config(self, config_dict: dict[str, Any]) -> ToolConfig:
        """Create tool-specific config. Override in subclasses for custom configs."""
        return ToolConfig(**config_dict)

    @property
    @abstractmethod
    def name(self) -> str:
        """The name used to invoke this tool."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Full description shown to the model (includes any constraints/notes)."""

    @abstractmethod
    def execute(self, params: Any, context: dict[str, Any] | None = None) -> ToolOutput:
        """Execute the tool with given parameters."""

    def get_function_parameters(self) -> dict[str, Any]:
        """JSON schema for function calling parameters."""
        return {"type": "object", "properties": {}, "required": []}

    def get_function_definition(self) -> dict[str, Any]:
        """Complete function definition in OpenAI function calling format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.get_function_parameters(),
            },
        }


class ToolRegistry:
    """Registry for managing tool instances."""

    def __init__(self):
        self.tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        if tool.name in self.tools:
            raise ToolException(f"Tool '{tool.name}' is already registered")
        self.tools[tool.name] = tool

    def get(self, name: str) -> BaseTool:
        if name not in self.tools:
            raise ToolException(f"Unknown tool '{name}'. Available tools: {list(self.tools)}")
        return self.tools[name]

    def list_tools(self) -> list[str]:
        return list(self.tools)

    def get_function_definitions(self) -> list[dict[str, Any]]:
        return [tool.get_function_definition() for tool in self.tools.values()]

    @classmethod
    def from_config(cls, config: list[dict[str, Any]]) -> "ToolRegistry":
        """Create a registry from configuration (lazy concrete-tool import).

        Config format: ``[{"tool": "bash", "config": {...}}, ...]``. The concrete
        classes live in :mod:`app.agent.kernel.tools`; they are imported lazily so
        this base module stays free of the base->registry->tool import cycle.
        """
        from .tools import MIMOCODE_TOOL_CLASSES

        registry = cls()
        for tool_spec in config:
            tool_name = tool_spec.get("tool")
            if not tool_name:
                raise ToolException(f"Tool specification missing 'tool' field: {tool_spec}")
            tool_class = MIMOCODE_TOOL_CLASSES.get(str(tool_name).lower())
            if tool_class is None:
                raise ToolException(f"Unknown tool type: {tool_name}")
            registry.register(tool_class(tool_spec.get("config", {})))
        return registry


__all__ = ["BaseTool", "ToolConfig", "ToolOutput", "ToolException", "ToolRegistry"]