# -*- coding: utf-8 -*-
"""内核 · 协议（Protocol）—— 压平自 mimoagent/__init__.py 的 Protocol 段。

只做静态类型用的鸭子类型协议，运行时可忽略。放在独立模块，使 loop/step/env/model
各层可在不引入重依赖（openai/anthropic SDK）的情况下做类型标注。
"""
from __future__ import annotations

from typing import Any, Protocol


class Model(Protocol):
    """Protocol for language models."""

    config: Any
    n_calls: int

    def query(self, messages: list[dict[str, str]], **kwargs) -> dict: ...

    def get_template_vars(self) -> dict[str, Any]: ...


class Environment(Protocol):
    """Protocol for execution environments."""

    config: Any

    def execute(self, command: str, cwd: str = "", timeout: int = None) -> dict[str, str]: ...

    def execute_detached(
        self,
        command: str,
        cwd: str = "",
        timeout: int = None,
        *,
        idle_files: list[str] | tuple[str, ...] = (),
        idle_timeout: int = 0,
    ) -> dict[str, str]: ...

    def copy_to(self, src_path: str, dest_path: str, *, timeout: int = 300, max_retries: int = 10) -> None: ...

    def get_template_vars(self) -> dict[str, Any]: ...


class Agent(Protocol):
    """Protocol for agents."""

    model: Model
    env: Environment
    messages: list[dict[str, str]]

    def run(self, task: str, **kwargs) -> tuple[str, str]: ...

    def get_model_query_kwargs(self) -> dict: ...


__all__ = ["Agent", "Model", "Environment"]