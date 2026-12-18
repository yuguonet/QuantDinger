"""内核能力库（caps）—— 通用、无领域、低外部耦合的内置能力。

【与引擎的语义区分】引擎（`loop/step/agent/协议`）是执行循环与契约；本目录是可
组合的通用能力：`task`（任务账本）/`actor`（派子 agent）/`compact`（上下文压缩）/
`plan_tool`（update_plan）/`subagent`（子 agent 预设）。

【为什么在 kernel/ 内而不是 app/agent/caps/】这些能力只依赖内核内部（`tool/state/
context/env`）与标准库 —— 属"通用底座"。放内核内可避免 `kernel → 外部` 的反向
依赖；若放 `app/agent/caps/` 再被内核 import，就是反向依赖。

【注册 ≠ 注入】能力在此**常驻注册**（发现器扫描本目录，见 `../tools/__init__.py`），
是否每轮下发给模型由上层 config / 预选分层（core/on_demand）决定 —— 所以"能力越多
越好"与"不影响每轮性能"能同时成立。
"""