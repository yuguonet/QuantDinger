# -*- coding: utf-8 -*-
"""code-only 边界回归（2026-12-29 用户裁定：内核外部全部不直调）。

覆盖：
  1. 域插件在 `tools/<域>/__init__.py` 用 `TOOLS_VIA_CODE=True` 自声明，
     框架不写任何域名；
  2. `QD_CODE_ONLY_TOOLS=1` 时该域函数工具进 `code_only` 层：不进 core/on_demand、
     不可 activate_tools（单列 code_only 桶）、目录保留名字+签名（仅代码调用）；
     `requires_confirm` 交易工具例外（保持直调）；
  3. 默认 off 时行为与旧分层逐位一致（灰度回退）；
  4. 直调 code-only 工具被 `QDAgent._code_channel_block` 改道 code_call（不执行、
     不触发失败熔断）。
"""
from __future__ import annotations

import types

from app.agent.qd_tool_face import ToolFaceService
from app.agent.tools._discovery import code_only_tool_domains
from app.agent.tools._fn_adapter import FnToolAdapter
from app.agent.tools.code_call import CodeCallTool


def _dummy_finance(day: str = "") -> dict:
    """示例域工具。

    Args:
        day: 交易日
    """
    return {"day": day}


def _dummy_trade(symbol: str, confirm: bool = False) -> dict:
    """示例交易工具（带人工确认闸）。

    Args:
        symbol: 代码
        confirm: 用户确认
    """
    return {"symbol": symbol, "confirm": confirm}


def test_code_only_domains_self_declared_in_packages():
    domains = code_only_tool_domains()
    assert {"finance", "sysctl", "code"} <= domains
    # code 域只收函数工具；BaseTool 编码工具（bash/write/edit/glob/grep/ast_grep）仍是内核直调面
    # 2026-12-29：knowledge 不是独立领域（search_knowledge 是框架 RAG 检索能力），
    # 已移回 tools/ 根目录；mcp 同理不是领域。
    assert "knowledge" not in domains and "mcp" not in domains


def _host_with_tools():
    tools = {
        "dummy_finance": FnToolAdapter(_dummy_finance, domain="finance"),
        "dummy_trade": FnToolAdapter(_dummy_trade, domain="finance"),
        "code_call": CodeCallTool({}),
    }

    class Registry:
        def list_tools(self):
            return list(tools)

        def get(self, name):
            return tools[name]

        def get_function_definitions(self):
            return [t.get_function_definition() for t in tools.values()]

    host = types.SimpleNamespace(
        tool_registry=Registry(), _activated=[], _activated_source={},
        config=types.SimpleNamespace(on_demand_tools=[], extra_core_tools=[],
                                     tool_tier_mode="tiered", max_active_domain_tools=20))
    host._tool_face = ToolFaceService(host)
    return host


def test_code_only_partition_off_is_legacy_layering(monkeypatch):
    monkeypatch.setenv("QD_CODE_ONLY_TOOLS", "0")
    host = _host_with_tools()
    host._tool_face._sync_tool_tiers()
    assert host._code_only_names == []
    assert "dummy_finance" in host._on_demand_names
    assert "code_call" in host._core_names


def test_code_only_partition_on_hides_domain_tools_but_keeps_confirm(monkeypatch):
    monkeypatch.setenv("QD_CODE_ONLY_TOOLS", "1")
    host = _host_with_tools()
    host._tool_face._sync_tool_tiers()
    assert "dummy_finance" in host._code_only_names
    assert "dummy_finance" not in host._core_names
    assert "dummy_finance" not in host._on_demand_names
    assert host._tool_face._deferred_names().count("dummy_finance") == 0
    # requires_confirm 交易工具保持可直调（在按需层，不被 code-only 吞掉）
    assert "dummy_trade" not in host._code_only_names
    assert "dummy_trade" in host._on_demand_names
    # 不可 activate_tools（返回单独 code_only 桶、不进 activated）
    res = host._tool_face.activate_tools(["dummy_finance"])
    assert res["code_only"] == ["dummy_finance"]
    assert res["activated"] == [] and host._activated == []
    # 地图/目录仍让模型看见名字与调用形状（仅代码调用）
    tmap = host._tool_face._tool_map_text()
    assert "仅代码调用" in tmap and "dummy_finance" in tmap
    assert "tools.<name>(**params)" in tmap


def test_code_channel_block_redirects_only_when_enabled(monkeypatch):
    from app.agent.qd_agent import QDAgent

    stub = types.SimpleNamespace(_emit=lambda *a, **k: None, _steps_taken=3,
                                 _code_only_names=["dummy_finance"])
    action = {"tool": "dummy_finance", "params": {"day": "2026-12-28"}}
    monkeypatch.setenv("QD_CODE_ONLY_TOOLS", "1")
    blocked = QDAgent._code_channel_block(stub, action, "dummy_finance")
    assert blocked is not None and blocked["success"] is False
    assert "tools.dummy_finance" in blocked["output"]
    assert "2026-12-28" in blocked["output"]
    assert "code_call" in blocked["output"]
    assert blocked["metadata"]["redirected_to"] == "code_call"
    # 非 code-only（如 code_call 自身）不改道
    assert QDAgent._code_channel_block(stub, {"tool": "code_call", "params": {}},
                                       "code_call") is None
    # 开关关闭 = 旧行为
    monkeypatch.setenv("QD_CODE_ONLY_TOOLS", "0")
    assert QDAgent._code_channel_block(stub, action, "dummy_finance") is None


def test_nested_code_call_events_feed_domain_observation(tmp_path):
    """code_call 内层成功调用 → 本轮域观测（与直调同口径）；失败行跳过。"""
    import json
    from app.agent.qd_agent import QDAgent

    manifest = tmp_path / "calls.jsonl"
    manifest.write_text(
        json.dumps({"tool": "screen_pool", "params": {}, "ok": True}) + "\n" +
        json.dumps({"tool": "broken_tool", "params": {}, "ok": False}) + "\n",
        encoding="utf-8")
    doms, msgs = [], []
    stub = types.SimpleNamespace(
        _observe_tool_domain=lambda n: doms.append(n),
        add_message=lambda role, text: msgs.append((role, text)),
        _qd_tool_hints=set())
    QDAgent._qd_note_nested_tool_calls(
        stub, {"tool": "code_call"}, {"metadata": {"call_manifest": str(manifest)}})
    assert doms == ["screen_pool"], "失败的内层调用不得并入域观测"
    # 非 code_call 动作不处理
    doms.clear()
    QDAgent._qd_note_nested_tool_calls(
        stub, {"tool": "read_artifact"}, {"metadata": {"call_manifest": str(manifest)}})
    assert doms == []
