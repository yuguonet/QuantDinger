# -*- coding: utf-8 -*-
"""阶段 3/4 宿主装配验收：SDKBridgeAgent 工具面 = 非 code-only 全量直调。

验证点：
  · 直调面 = 全部非 code-only 工具（common + 代码域 BaseTool + requires_confirm 例外）；
  · activate_tools 在 SDK 路径作废（分层激活语义取消，不再多一轮激活往返）；
  · code-only 域（finance 等）仍不直调，走 code_call；系统提示词渲染无残留 {{。
"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def host():
    mp = pytest.MonkeyPatch()
    mp.setenv("LLM_PROVIDER", "openai")
    mp.setenv("OPENAI_API_KEY", "test-key")
    from app.agent.qd_sdk.agent import SDKBridgeAgent
    from app.agent.runtime.env import get_environment
    from app.agent.paths import backend_root
    env = get_environment({"environment_class": "local", "cwd": str(backend_root())})
    h = SDKBridgeAgent(None, env)
    yield h
    mp.undo()


def test_direct_face_is_all_non_code_only_tools(host):
    names = [n for n in host.tool_registry.list_tools() if host.is_tool_enabled(n)]
    assert "code_call" in names
    assert "bash" in names and "read" in names and "task" in names   # 不再分层延迟
    assert "activate_tools" not in names                            # 元工具作废
    assert "get_kline" not in names                                 # code-only 域不直调
    assert "strategy" in names                                      # requires_confirm 例外


def test_code_only_domain_tool_not_direct(host):
    assert host.is_tool_enabled("get_kline") is False
    assert host.is_tool_enabled("activate_tools") is False


def test_dynamic_context_lists_direct_tools_without_activate_hint(host):
    txt = host._dynamic_context_text("hi")
    assert "[本轮工具面·可直接调用]" in txt
    assert "bash" in txt
    assert "activate_tools" not in txt
    assert "仅代码调用" in txt


def test_legacy_meta_tools_retired(host):
    assert host.is_tool_enabled("activate_tools") is False
    assert host.is_tool_enabled("compact") is False        # mimo compact 在 SDK 宿主是空操作


def test_sdk_actor_tools_replace_legacy_actor(host):
    assert host.is_tool_enabled("actor") is False            # legacy actor 退役
    assert set(host._actor_tools) == {"actor_explore", "actor_general"}
    txt = host._dynamic_context_text("hi")
    assert "actor_explore" in txt and "actor_general" in txt


def test_instructions_rendered_without_leftover_placeholders(host):
    text = host._agent.instructions or ""
    assert len(text) > 200
    assert "{{" not in text
