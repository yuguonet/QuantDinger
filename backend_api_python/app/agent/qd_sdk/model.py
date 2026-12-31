# -*- coding: utf-8 -*-
"""qd_sdk.model —— 把现有 provider 口径翻译成 SDK 的 Model 对象（阶段 2）。

【为什么不另写 provider 表】`llm.py::PROVIDERS` 是 agent 链路唯一口径，另写一份必然漂移。
本模块只做「翻译成 SDK 对象」，base_url / api_key / model 一律由 resolve_provider 从 env 读。
【易错点】google 的 base_url 必须带 /openai（llm.py 注释已警告：原生 /v1beta 会 404）。

【2026-12-31 openclaw 助手修，修改文档 A-2】接上 `reasoning_signature` 保链：
  原实现直接返回 SDK 自带的 `OpenAIChatCompletionsModel`，**完全不经过**本仓
  `models/openai_chat.py`（保链实现在那）⇒ 代码在、测试可能绿、主链不生效、零报错。
  详见 `qd_sdk/reasoning.py` 模块头注（含“为什么包在 client.create 层而非 input 层”的实测依据）。
  保链是**增强面**：装不上/网关不给该字段都静默退化，绝不阻断主链。
"""
from __future__ import annotations

from openai import AsyncOpenAI
from agents import OpenAIChatCompletionsModel

from .. import llm as _llm
from .reasoning import SignatureStore, install_reasoning_signature_chain


def build_sdk_model(
    provider=None, model=None, base_url=None, api_key=None,
    timeout=None, signature_store=None,
):
    """构建 SDK 模型（并可选接上 reasoning_signature 保链）。

    Args:
        timeout：秒（float/int），传入对应 mimo 的 ``QD_LLM_TIMEOUT`` 语义；
            None 时走 AsyncOpenAI 默认（600s）。
        signature_store：本 host 专属的 `SignatureStore`。传 None 时新建一个（仍然保链，
            但调用方拿不到 store，无法跨 Model 复用）；传入则保链共用该 store。

    Returns:
        `OpenAIChatCompletionsModel`。保链失败/不适用时静默退化为不保链，不抛错。
    """
    spec = _llm.resolve_provider(provider=provider, model=model,
                                 base_url=base_url, api_key=api_key)
    client = AsyncOpenAI(api_key=spec.api_key, base_url=spec.base_url,
                         timeout=timeout)
    # A-2：把 reasoning_signature 保链接到 client 上（在 create 这一层，不经 Converter）。
    store = signature_store if signature_store is not None else SignatureStore()
    install_reasoning_signature_chain(client, store)
    m = OpenAIChatCompletionsModel(model=spec.model, openai_client=client)
    # 把 store 挂到 model 上，便于 host 持有/测试断言（SDK 不认这个属性，无副作用）。
    try:
        m._qd_signature_store = store        # type: ignore[attr-defined]
    except Exception:                       # noqa: BLE001
        pass
    return m
