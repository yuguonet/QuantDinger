# -*- coding: utf-8 -*-
"""执行核引导 —— 所有入口（cli/flask/message_queue/cron）的共享引导点。

【K1 变更（2026-12-18）】执行核已从外部依赖 `mimoagent` **压平进仓**
（`app/agent/kernel/`，pin 见 `kernel/UPSTREAM_COMMIT`）。旧版这里承担
「pip 包 / MIMOAGENT_SRC / 源码候选」的安装解析链——那条链随压平一起消失，
外壳 `ensure_mimoagent()` 亦于 2026-12-18 桥接清理删除：**入口只需
`import app.agent.mimo_boot`**，导入即完成引导，没有任何函数要调。

【导入即完成的两件事】
  1. 日志收口（契约：stdout = 结果通道）：`kernel/log.py` 在 import 时给
     "mimoagent" logger 挂 RichHandler，其 Console 未指定流时回落 `sys.stdout`。
     故本引导在**导入内核后**补一次 `ensure_console_on_stderr()`，覆盖每个入口，
     不赌 import 顺序（幂等、可重入）。
  2. 角色提示词注入：内核零角色提示词，子 agent 的 explore/general 文本由 QD
     资产（`app/agent/prompts/`）经 `register_kernel_prompts()` 注入内核预设。
"""
from __future__ import annotations

import app.agent.kernel.log  # noqa: F401 — 内核日志体系就位（等价旧「核已装配」）

# 内核 logger 的 RichHandler 默认朝 stdout，统一收回 stderr。
from app.agent.log import ensure_console_on_stderr as _ensure_console_on_stderr  # noqa: E402

_ensure_console_on_stderr()

from app.agent.prompt_assets import register_kernel_prompts as _register_kernel_prompts  # noqa: E402

_register_kernel_prompts()