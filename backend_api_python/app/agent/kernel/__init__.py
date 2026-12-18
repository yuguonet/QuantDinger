# -*- coding: utf-8 -*-
"""内核（kernel）—— 压平自 mimoagent 的通用执行核，零领域词，<=1.5k 行量级。

【来源】https://github.com/XiaomiMiMo/mimoagent @ 467f0a19（MIT，见 LICENSE / UPSTREAM_COMMIT）。
【定位】只承载「循环 / step / 工具基座 / 上下文压缩 / 模型 / 执行环境 / 子代理 / 计划工具」
等通用机制；域逻辑、卡片、评分全部在内核之外（app/agent 其余部分）。
【约束】
  · 本包**不得** import 任何 pack/域代码（kernel 不依赖业务）；
  · 对外 import 一律走具体子模块（如 ``from .kernel.tool import ToolOutput``），
    本 ``__init__`` 刻意保持轻薄，不在导入时拉起重依赖（openai/anthropic SDK）。
【易错点】不要在这里 re-export 具体工具/模型类——会让 import 一个符号即加载整核。
"""
from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]