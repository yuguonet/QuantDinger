# -*- coding: utf-8 -*-
"""模型提供方层 · 具体协议实现（openai_chat / anthropic / openai_responses）。

【分层定位（K2 瘦身）】本包是 kernel 之外的**模型提供方层**——原先住在
`kernel/models/`，为让内核只留 `kernel/model.py` 的 chat 协议与 TokenStats
（K2「内核 ≤1.5k 行」），把三种 provider 客户端整体铺出内核。依赖方向：
本包 → kernel（工具基座/协议），kernel 不再反向持有具体客户端源码；
分发入口仍在 ``runtime.model.get_model_class``，按需**惰性导入**本包各模块，
避免导入 ``kernel.model`` 即拉起全部协议 SDK。

【易错点】本包模块相对导入的层级已随搬家调整：``..kernel.model``（TokenStats）/
``..kernel.context``（filter_dataclass_kwargs）与 ``..kernel.content``
（通用内容 helper，如 content_text），二者均在内核底层。
"""
from __future__ import annotations