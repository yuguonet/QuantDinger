# -*- coding: utf-8 -*-
"""运行支撑 · 模型工厂（provider 选择）。

【职责边界（K2-c）】`get_model` / `get_model_name` / `get_model_class` 属 **provider
选择**，从 `kernel/model.py` 迁出。内核只留 `Model` 协议与 `TokenStats/GlobalModelStats`
用量契约；本模块按 `protocol` 字段惰性分发到 `app/agent/models/` 的具体客户端。

【依赖方向】runtime → kernel：这里向下 import `kernel.model.GlobalModelStats` 与
`kernel.protocols.Model`。具体模型客户端（models/*）也向下 import `kernel.model`，
三方无环（kernel 不再 import models）。

【调用方】`app/agent/llm.py` 在此取 `get_model`；batch/脚本经 `app.agent.llm` 间接使用。
"""
from __future__ import annotations

import copy
import os

from ..kernel.model import GlobalModelStats
from ..kernel.protocols import Model


def get_model(
    input_model_name: str | None = None,
    config: dict | None = None,
    shared_stats: GlobalModelStats | None = None,
) -> Model:
    """Get an initialized model object from any kind of user input or settings.

    ``shared_stats``: optional aggregator the model reports every call into,
    in addition to its own per-instance ``token_stats``.
    """
    resolved_model_name = get_model_name(input_model_name, config)
    if config is None:
        config = {}
    config = copy.deepcopy(config)
    config["model_name"] = resolved_model_name

    # API key resolution (from env -> config -> None)
    if "model_kwargs" not in config:
        config["model_kwargs"] = {}

    model_class = get_model_class(resolved_model_name, config)
    if shared_stats is not None:
        return model_class(shared_stats=shared_stats, **config)
    return model_class(**config)


def get_model_name(input_model_name: str | None = None, config: dict | None = None) -> str:
    """Get a model name from any kind of user input or settings."""
    if config is None:
        config = {}
    if input_model_name:
        return input_model_name
    if from_config := config.get("model_name"):
        return from_config
    if from_env := os.getenv("MIMOAGENT_MODEL_NAME"):
        return from_env
    raise ValueError(
        "No model configured: set model.model_name in the yaml config, pass --model, or export MIMOAGENT_MODEL_NAME."
    )


def get_model_class(model_name: str, config: dict | None = None) -> type:
    """Select the model class from the ``protocol`` config field.

    ``protocol`` is one of:

    * ``chat`` (default) — OpenAI chat completions (``/v1/chat/completions``)
    * ``anthropic`` — Anthropic Messages API (``/v1/messages``)
    * ``responses`` — OpenAI Responses API (``/v1/responses``)

    ``model_name`` is the serving name sent to the backend verbatim; it plays
    no role in routing. External scaffolds never query through the model
    object (it only carries gateway config), so their configs simply omit
    ``protocol``.
    """
    protocol = (config or {}).get("protocol") or "chat"
    if protocol == "chat":
        from ..models.openai_chat import OpenAIChatModel

        return OpenAIChatModel
    if protocol == "anthropic":
        from ..models.anthropic import AnthropicModel

        return AnthropicModel
    if protocol == "responses":
        from ..models.openai_responses import OpenAIResponsesModel

        return OpenAIResponsesModel
    raise ValueError(
        f"model.protocol must be one of 'chat', 'anthropic', 'responses'; got {protocol!r} (model_name={model_name!r})"
    )


__all__ = ["get_model", "get_model_name", "get_model_class"]