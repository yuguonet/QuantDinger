# -*- coding: utf-8 -*-
"""内置 actor 的角色资产、显式工具白名单与 QD 子代理离线契约。"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.kernel.caps import actor as actor_module
from app.agent.kernel.caps.actor import ActorTool
from app.agent.kernel.caps.subagent import mimocode_subagent_kwargs
from app.agent.kernel.tool import ToolException
from app.agent.qd_agent import QDAgent
from app.agent.qd_config import QDAgentConfig


def quote_tool(code: str = "600519") -> dict:
    """测试用函数工具；只返回常量，不访问外部服务。"""
    return {"code": code, "price": 1.0}


def _parent():
    env = SimpleNamespace(config=SimpleNamespace(cwd=str(Path.cwd())))
    return QDAgent(
        model=SimpleNamespace(), env=env,
        tools=[{"tool": "read"}, {"tool": "task"}],
        tool_functions=[quote_tool])


def _operation(kind="general", tools=None):
    operation = {"action": "run", "subagent_type": kind,
                 "description": "offline contract", "prompt": "return offline result"}
    if tools is not None:
        operation["tools"] = tools
    return {"operation": operation}


def test_role_prompts_are_owned_by_kernel():
    explore = mimocode_subagent_kwargs("explore")
    general = mimocode_subagent_kwargs("general")
    assert "strictly read-only" in explore["system_template"]
    assert "Read relevant files" in general["system_template"]
    root = Path(__file__).resolve().parents[1]
    assert (root / "kernel" / "caps" / "prompts" / "explore.txt").is_file()
    assert not (root / "prompts" / "mimocode_explore.txt").exists()


def test_actor_is_registered_but_deferred_by_default():
    config = QDAgentConfig()
    names = [item["tool"] for item in config.tools]
    assert "actor" in names
    assert "actor" in config.on_demand_tools


def test_actor_selects_real_qd_function_tool_without_model_call(monkeypatch):
    parent = _parent()
    monkeypatch.setattr(actor_module, "get_log_context", lambda: None)
    monkeypatch.setattr(QDAgent, "run", lambda self, task: ("Idle", "offline-ok"))
    out = ActorTool({}).execute(
        _operation(tools=["quote_tool"]),
        {"env": object(), "model": object(), "agent": parent})
    assert out.success and out.output == "offline-ok"
    assert out.metadata["tools"] == ["quote_tool"]
    child = parent.subagents[-1]
    assert isinstance(child, QDAgent)
    assert "quote_tool" in child.tool_registry.list_tools()
    assert child.config.tool_whitelist == ["quote_tool"]
    # 函数工具走 FnToolAdapter，不得误入内核 BaseTool 构造面。
    assert child.config.tools == []


@pytest.mark.parametrize("kind,tools,error", [
    ("explore", ["write"], "read-only preset"),
    ("general", ["actor"], "cannot launch another actor"),
    ("general", ["missing_tool"], "unavailable in parent"),
])
def test_actor_rejects_tools_outside_contract(kind, tools, error):
    parent = _parent()
    with pytest.raises(ToolException, match=error):
        ActorTool({}).execute(
            _operation(kind=kind, tools=tools),
            {"env": object(), "model": object(), "agent": parent})


@pytest.mark.parametrize("tools", [[], ["read", "read"], [" read", "read"], [1], "read"])
def test_actor_tools_schema_rejects_invalid_values(tools):
    with pytest.raises(ToolException):
        ActorTool._parse_operation(_operation(tools=tools))


def test_actor_advertises_tools_array():
    schema = ActorTool({}).get_function_parameters()
    tools = schema["properties"]["operation"]["properties"]["tools"]
    assert tools["type"] == "array" and tools["minItems"] == 1
