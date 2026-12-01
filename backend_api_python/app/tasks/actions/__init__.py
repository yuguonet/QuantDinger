# -*- coding: utf-8 -*-
"""actions/ — 多形态任务调度的动作层（契约 A 文件所有权 [C]）。

作用：alert / agent_prompt / function / trade 四类动作 + 统一执行包装（base）+ 注册表。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

依赖铁律（契约 A）：app.tasks 域不 import app.agent / app.services——agent 能力、交易
执行、告警推送全部走**启动期注入**（set_agent_runner / set_trade_executor /
set_alert_notifier，泛化 set_alert_notifier 模式）。风控链在 app.tasks.risk（trade 必经，
由 worker 调用）；幂等在 app.tasks.idempotency（action_key/client_order_id 键设计）。

执行入口（worker 集成）：
    from app.tasks.actions import execute_actions
    results = execute_actions(ctx, job.actions, run_id=run_id)
    # 或单个：execute_action(ctx, idx, action)

注入点清单见报告 .openclaw/tmp/report_backend_c.md。
"""
from .base import (  # noqa: F401
    execute_action, execute_actions, get_action, register_action,
    registered_types, reset_registry, set_retry_backoff, unregister_action,
)
from .alert import (  # noqa: F401
    AlertAction, register_notifier, reset_notifiers, set_alert_notifier,
    set_dedup_window, unregister_notifier,
)
from .agent_prompt import (  # noqa: F401
    AgentPromptAction, reset_runner, set_agent_runner,
)
from .function import (  # noqa: F401
    FunctionAction, reset_config as reset_function_config,
    set_admin_function_whitelist, set_allowed_module_prefixes, set_function_auditor,
)
from .trade import (  # noqa: F401
    TradeAction, reset_trade_executor, set_paper_config, set_slippage_bps,
    set_trade_executor,
)

__all__ = [
    "execute_action", "execute_actions", "register_action", "get_action",
    "unregister_action", "registered_types", "reset_registry", "set_retry_backoff",
    "AlertAction", "set_alert_notifier", "register_notifier", "unregister_notifier",
    "reset_notifiers", "set_dedup_window",
    "AgentPromptAction", "set_agent_runner", "reset_runner",
    "FunctionAction", "set_allowed_module_prefixes", "set_admin_function_whitelist",
    "set_function_auditor", "reset_function_config",
    "TradeAction", "set_trade_executor", "reset_trade_executor",
    "set_paper_config", "set_slippage_bps",
]
