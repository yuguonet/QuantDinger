# -*- coding: utf-8 -*-
"""K2/B4 统一 hook 表守卫（TraeCode，2026-12-18）。

覆盖注册顺序与幂等、预算主链单次执行、原始终止异常穿透卡片 fail-open，
以及 Aftercare 工具轨迹的通知接线与旁路 fail-open。
"""
from types import SimpleNamespace

import pytest

from app.agent.cards.runtime import CardRuntime
from app.agent.kernel.errors import LimitsExceeded
from app.agent.kernel.hook import HookRegistry
from app.agent.qd_agent import QDAgent
from app.agent.qd_budgeting import register_budget_hooks


def test_hook_registry_orders_and_replaces_subscriptions():
    registry = HookRegistry()
    calls = []
    registry.register("low", "after_step", lambda ctx: calls.append("low"), priority=10)
    registry.register("high", "after_step", lambda ctx: calls.append("stale"), priority=90)
    registry.register("high", "after_step", lambda ctx: calls.append("high"), priority=90)

    subscriptions = registry.subscriptions("after_step")
    for subscription in subscriptions:
        subscription.fn({})

    assert [item.subscriber for item in subscriptions] == ["high", "low"]
    assert calls == ["high", "low"]


def test_budget_subscription_is_idempotent_and_accounts_once_per_step():
    runtime = CardRuntime()
    register_budget_hooks(runtime)
    register_budget_hooks(runtime)
    agent = SimpleNamespace(calls=0)

    def account_budget():
        agent.calls += 1

    agent._qd_budget = SimpleNamespace(_account_budget=account_budget)
    runtime.emit("after_step", {"agent": agent})
    runtime.emit("after_step", {"agent": agent})

    assert agent.calls == 2


def test_native_limit_exception_survives_card_fail_open(monkeypatch):
    runtime = CardRuntime()

    def stop(ctx):
        raise LimitsExceeded("budget gone")

    runtime.register_native("stop", "after_step", stop)
    import app.agent.cards.runtime as cards_runtime
    monkeypatch.setattr(cards_runtime, "get_runtime", lambda: runtime)
    agent = SimpleNamespace(
        trace=None,
        config=SimpleNamespace(step_limit=0),
        _steps_taken=0,
        # K4 起 _card_emit 会注入 domains；SimpleNamespace 缺这个方法会在
        # ctx.setdefault 之前抛 AttributeError，被 fail-open 吞掉 ⇒ 用例假失败。
        _run_domains=lambda: [],
    )

    with pytest.raises(LimitsExceeded, match="budget gone"):
        QDAgent._card_emit(agent, "after_step")


def test_aftercare_subscription_is_idempotent_and_fail_open():
    from app.agent.qd_aftercare import register_aftercare_hooks

    runtime = CardRuntime()
    register_aftercare_hooks(runtime)
    register_aftercare_hooks(runtime)
    records = []
    agent = SimpleNamespace()
    agent._aftercare = SimpleNamespace()
    agent._aftercare._trace_tool = lambda action, result, elapsed_ms, error=None: records.append(
        (action, result, elapsed_ms, error))

    runtime.emit("on_tool_call", {
        "agent": agent, "action": {"tool": "demo"}, "result": {"success": True},
        "elapsed_ms": 12.5,
    })
    assert records == [({"tool": "demo"}, {"success": True}, 12.5, None)]

    def fail(*args, **kwargs):
        raise RuntimeError("trace unavailable")

    agent._aftercare._trace_tool = fail
    runtime.emit("on_tool_call", {"agent": agent, "action": {"tool": "demo"}})


def test_tool_execution_emits_aftercare_event_for_success_and_error(monkeypatch):
    import app.agent.qd_agent as qd_agent_module
    from app.agent.kernel.agent import MimocodeAgent
    from app.agent.qd_aftercare import register_aftercare_hooks

    monkeypatch.setattr(qd_agent_module, "_hooks_now", lambda: {})
    monkeypatch.setattr(qd_agent_module, "_fe_check", lambda *args: None)
    monkeypatch.setattr(qd_agent_module, "_fe_user_codes", lambda messages: [])
    monkeypatch.setattr(qd_agent_module, "_mg_check", lambda *args: None)
    monkeypatch.setattr(qd_agent_module, "_sd_check",
                        lambda *args: {"block": None, "advise": None})
    monkeypatch.setattr(qd_agent_module, "_no_progress_check", lambda *args: None)
    monkeypatch.setattr(qd_agent_module, "_tf_precheck", lambda *args: None)
    monkeypatch.setattr(qd_agent_module, "_bash_spiral_check",
                        lambda *args: {"block": None, "advise": None})
    monkeypatch.setattr(qd_agent_module, "_swap_spiral_check", lambda *args: None)
    monkeypatch.setattr(qd_agent_module, "_tf_on_failure", lambda *args, **kwargs: (False, None))
    monkeypatch.delenv("QD_STEP_DEBUG", raising=False)

    runtime = CardRuntime()
    register_aftercare_hooks(runtime)
    agent = object.__new__(QDAgent)
    agent.messages = []
    agent.tool_registry = SimpleNamespace()
    agent.config = SimpleNamespace(tool_tier_mode="flat")
    agent._qd_run_ctx = SimpleNamespace()
    agent._qd_banned_tools = {}
    agent._spiral_gate = lambda action, name: None
    agent._capture_skill_fp = lambda name, result: None
    records = []
    hooks = []
    agent._aftercare = SimpleNamespace()
    agent._aftercare._trace_tool = lambda action, result, elapsed_ms, error=None: records.append(
        (action, result, elapsed_ms, error))

    def dispatch(hook, **ctx):
        hooks.append(hook)
        runtime.emit(hook, {"agent": agent, **ctx})
        return None, ""

    agent._card_dispatch = dispatch
    monkeypatch.setattr(MimocodeAgent, "execute_action",
                        lambda self, action: {"output": "ok", "success": True})
    action = {"tool": "demo", "params": {"value": 1}}
    result = QDAgent._execute_action_impl(agent, action)

    assert result == {"output": "ok", "success": True}
    assert hooks == ["on_tool_call"]
    assert records[0][0] is action and records[0][1] is result
    assert records[0][2] >= 0 and records[0][3] is None

    def fail(self, action):
        raise ValueError("tool exploded")

    monkeypatch.setattr(MimocodeAgent, "execute_action", fail)
    with pytest.raises(ValueError, match="tool exploded"):
        QDAgent._execute_action_impl(agent, action)

    assert hooks == ["on_tool_call", "on_tool_call"]
    assert records[-1][0] is action and records[-1][1] is None
    assert records[-1][3] == "tool exploded"
