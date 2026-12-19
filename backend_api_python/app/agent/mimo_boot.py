# -*- coding: utf-8 -*-
"""执行核引导 —— 所有入口（cli/flask/message_queue/cron）的共享引导点。

【K1 变更（2026-12-18）】执行核已从外部依赖 `mimoagent` **压平进仓**
（`app/agent/kernel/`，pin 见 `kernel/UPSTREAM_COMMIT`）。旧版这里承担
「pip 包 / MIMOAGENT_SRC / 源码候选」的安装解析链——那条链随压平一起消失，
外壳 `ensure_mimoagent()` 亦于 2026-12-18 桥接清理删除：**入口只需
`import app.agent.mimo_boot`**，导入即完成引导，没有任何函数要调。

【导入即完成】日志收口（契约：stdout = 结果通道）：`kernel/log.py` 在 import 时给
  "mimoagent" logger 挂 RichHandler，其 Console 未指定流时回落 `sys.stdout`。
  故本引导在**导入内核后**补一次 `ensure_console_on_stderr()`，覆盖每个入口，
  不赌 import 顺序（幂等、可重入）。actor 角色资产由其内核 owner 直接加载。
"""
from __future__ import annotations

import app.agent.kernel.log  # noqa: F401 — 内核日志体系就位（等价旧「核已装配」）

# 内核 logger 的 RichHandler 默认朝 stdout，统一收回 stderr。
from app.agent.log import ensure_console_on_stderr as _ensure_console_on_stderr  # noqa: E402

_ensure_console_on_stderr()