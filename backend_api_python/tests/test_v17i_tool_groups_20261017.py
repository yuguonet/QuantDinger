# -*- coding: utf-8 -*-
"""T7 group 单位守卫(2026-10-17)。

对应 `tmp/t7_improvement_gaps_20261017.md` G3/G7/G8/G9 与
`tmp/t7_wiring_plan_20261017.md` P1:
  1 组成员单一来源(data 域（含 code）派生；coding 特判 2026-12-18 已删);
  2 组级覆盖展开:单项优先、组间冲突 disabled 最严格胜出。
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]


# ── stand 范式(与 v17h / v6 同款)────────────────────────────────────

class _Reg:
    def __init__(self, tools: dict):
        self._t = tools

    def list_tools(self):
        return list(self._t)

    def get(self, n):
        return self._t[n]

    def get_function_definitions(self):
        return [{"function": {"name": n, "description": f"[test] {n}",
                              "parameters": {"properties": {}, "type": "object"}}}
                for n in self._t]


def _fn_tools(*specs):
    from app.agent.tools._fn_adapter import FnToolAdapter

    def _f() -> str:
        """[test] 占位。"""
        return ""

    out = {}
    for name, dom in specs:
        out[name] = object() if dom is None else FnToolAdapter(_f, domain=dom)
    return out


def _face_stand(tools: dict, *, on_demand=(), extra_core=()) -> object:
    from app.agent.qd_tool_face import ToolFaceService

    class _S:
        pass

    s = _S()
    s.tool_registry = _Reg(tools)
    s.config = SimpleNamespace(
        on_demand_tools=list(on_demand), extra_core_tools=list(extra_core),
        tool_tier_mode="tiered", max_active_domain_tools=12)
    s._activated = []
    s._tool_face = ToolFaceService(s)
    return s


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("QD_TOOL_CONNECT", "QD_ON_DEMAND_TOOLS"):
        monkeypatch.delenv(var, raising=False)
    from app.agent import qd_config
    monkeypatch.setattr(qd_config, "_TOOL_CONNECT_INVALID", set(), raising=False)
    yield


# ── 1 组注册表 ────────────────────────────────────────────────────────

def test_group_members_covers_domains():
    """data 域（DATA_DOMAIN_TOOLS 派生，含 code 域）成员齐了。

    2026-12-18：原「coding 原生」私有组删除——编码工具归 code 域
    （`DATA_DOMAIN_TOOLS["code"]` 由装配层按 BaseTool 类 `.domain` 补入）。
    """
    from app.agent.plan.tool_groups import group_members

    reg = _Reg(_fn_tools(("get_realtime_quote", "finance"),
                         ("bash", "code"), ("edit", "code")))
    members = group_members(reg)
    # 2026-12-04 一级域化：组名 = 目录派生域名（finance），不再有 quote 等子域组
    assert members.get("finance") == ["get_realtime_quote"], members.get("finance")
    assert set(members.get("code", [])) == {"bash", "edit"}, members.get("code")
    # 未注册的域不出现在组表里(不能禁用不存在的东西)
    assert "dragon" not in members, members
    assert "capability" not in members, members


def test_group_members_source_is_data_domain_tools():
    """★ 单一事实源:所有组成员必须从 DATA_DOMAIN_TOOLS 派生,不另维护名单。

    O2 锤实的病根就是两套域口径(_tool_domain 粗粒度 vs DATA_DOMAIN_TOOLS
    细粒度)--组表只准一个来源。code 域同理：BaseTool 成员由装配层按类
    `.domain` 补进 DATA_DOMAIN_TOOLS（2026-12-18 去 coding 名字表）。
    """
    from app.agent.plan.tool_groups import group_members, GROUP_DESC
    from app.agent.plan.domain_state import DATA_DOMAIN_TOOLS

    # 造一个"全注册"表：DATA_DOMAIN_TOOLS 里的全部工具（已含 code 域）
    # + 内核机制工具名（不在 DATA_DOMAIN_TOOLS，不应产生任何组）
    from app.agent.tools._fn_adapter import FnToolAdapter

    def _f() -> str:
        """[test] 占位。"""
        return ""

    tools = {n: FnToolAdapter(_f, domain="finance") for tools in DATA_DOMAIN_TOOLS.values()
             for n in tools}
    for n in ("read", "task", "compact"):
        tools[n] = object()
    members = group_members(_Reg(tools))
    for dom, names in DATA_DOMAIN_TOOLS.items():
        assert members.get(dom) == list(names), f"组 {dom} 与 DATA_DOMAIN_TOOLS 漂移"
        assert dom in GROUP_DESC, f"组 {dom} 缺描述(检索面)"


# ── 2 组级覆盖展开 ────────────────────────────────────────────────────

def test_expand_overrides_group_to_members():
    from app.agent.plan.tool_groups import expand_overrides

    out = expand_overrides({"code": "disabled"},
                           {"code": ["bash", "edit"], "quote": ["get_realtime_quote"]})
    assert out == {"bash": "disabled", "edit": "disabled"}, out


def test_per_name_wins_over_group():
    """单项条目优先于组级(显式 > 批量)。"""
    from app.agent.plan.tool_groups import expand_overrides

    out = expand_overrides({"code": "disabled", "edit": "resident"},
                           {"code": ["bash", "edit"]})
    assert out.get("bash") == "disabled" and out.get("edit") == "resident", out


def test_group_conflict_strictest_wins():
    """一个工具属两个组、组间状态冲突 ⇒ disabled 最严格胜出(安全侧)。"""
    from app.agent.plan.tool_groups import expand_overrides

    out = expand_overrides({"trend": "deferred", "volume": "disabled"},
                           {"trend": ["_technical_analysis"], "volume": ["_technical_analysis"]})
    assert out.get("_technical_analysis") == "disabled", out


def test_group_desc_derives_from_domain_labels():
    """★ 约束守卫（app/agent/约束.md 第 5 条）：组描述必须**派生**，不得硬编码。

    历史病根：GROUP_DESC 曾是 15 条细粒度域字面表，2026-12-04 一级域化后缺
    finance/knowledge ⇒ 组展开直接 KeyError（本文件两条用例红的根因）。
    现在 data 域描述唯一事实源 = tools/<域>/__init__ docstring（DOMAIN_LABELS），
    由 init_group_desc 在域表装配时派生；本守卫锁「派生一致 + 无旧细粒度残留」。
    """
    from app.agent.plan.tool_groups import GROUP_DESC
    from app.agent.plan.domain_state import DOMAIN_LABELS, DATA_DOMAIN_TOOLS

    assert not ({"quote", "kline", "trend", "fundflow", "sector", "screen",
                 "valuation", "chip", "volume", "market", "dragon"} &
                set(GROUP_DESC)), "GROUP_DESC 不得回填细粒度旧域名"
    for dom in DATA_DOMAIN_TOOLS:
        assert GROUP_DESC.get(dom) == DOMAIN_LABELS.get(dom, f"{dom} 域工具"), \
            f"data 域组描述必须与 DOMAIN_LABELS 同源（{dom}）"
