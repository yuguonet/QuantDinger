# -*- coding: utf-8 -*-
"""qd_sdk.model —— 把现有 provider 口径翻译成 SDK 的 Model 对象（阶段 2）。

【为什么不另写 provider 表】`llm.py::PROVIDERS` 是 agent 链路唯一口径，另写一份必然漂移。
本模块只做「翻译成 SDK 对象」，base_url / api_key / model 一律由 resolve_provider 从 env 读。
【易错点】google 的 base_url 必须带 /openai（llm.py 注释已警告：原生 /v1beta 会 404）。
"""
from __future__ import annotations

from openai import AsyncOpenAI
from agents import OpenAIChatCompletionsModel

from .. import llm as _llm


def build_sdk_model(
    provider=None, model=None, base_url=None, api_key=None,
    timeout=None,
):
    """构建 SDK 模型。

    timeout：秒（float/int），传入对应 mimo 的 ``QD_LLM_TIMEOUT`` 语义；
    None 时走 AsyncOpenAI 默认（600s）。
    """
    spec = _llm.resolve_provider(provider=provider, model=model,
                                 base_url=base_url, api_key=api_key)
    client = AsyncOpenAI(api_key=spec.api_key, base_url=spec.base_url,
                         timeout=timeout)
    return OpenAIChatCompletionsModel(model=spec.model, openai_client=client)
