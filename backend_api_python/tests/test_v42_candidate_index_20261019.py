# -*- coding: utf-8 -*-
"""阶段 2 守卫：统一类型化候选索引（2026-10-19）。

对应 `tmp/skill_system_rework_implementation_plan_20261018.md` §3.1/§3.2/§5.2/§14.5：
  · 技能与工具统一候选抽象（kind=skill|tool），但**契约分开**：技能候选不带工具
    schema，工具候选不带技能正文；分池排序、分池截断，禁止混排后截断。
  · 硬约束过滤：停用/验证失败技能不进候选；未注册工具不进候选；registry 不可用
    ⇒ fail-open 回既有全量技能集（不静默返回空）。
  · 身份统一：skill 候选的 id/display/version 经 skill_registry 解析（§14.5）。
  · 无匹配不强配：技能池无达标候选 ⇒ 空技能候选（调用方走通用路径）。

本阶段只建索引与排序框架，**不接线**预选主链（阶段 3 影子对照后切换）。
"""
from __future__ import annotations

import pytest

from app.agent.plan import candidate_index as ci
from app.agent.skill_state import skill_registry as sr


class _FakeAdapter:
    def __init__(self, infos):
        self._infos = {i["name"]: i for i in infos}

    def list_skills(self):
        return [
            {"name": i["name"], "description": i.get("description", ""),
             "tags": i.get("tags", []), "type": "markdown",
             "tools": i.get("tools", [])}
            for i in self._infos.values()
        ]

    def get(self, name):
        return self._infos.get(name)


_SKILL_INFOS = [
    {"name": "market-screener", "description": "从A股全市场筛选短中线标的，用户问今天买什么股时使用",
     "tools": ["get_fund_flow", "_technical_analysis"], "tags": ["market", "screener"]},
    {"name": "auto-finance-query-stock", "description": "查询A股个股最新实时行情与涨跌幅信息",
     "tools": ["get_realtime_quote"], "tags": ["finance", "query"]},
    {"name": "auto-stock-analyze", "description": "对A股目标股票开展技术形态基本面筹码资金流综合诊断分析",
     "tools": ["agent_get_kline"], "tags": ["finance", "analyze"]},
]


class _FakeProvider:
    def __init__(self, schemas, domains=None):
        self._schemas = list(schemas)
        self._domains = dict(domains or {})

    def get_schemas(self):
        return list(self._schemas)

    def get_domain(self, name):
        return self._domains.get(name, "common")


_TOOL_SCHEMAS = [
    {"name": "get_realtime_quote", "description": "获取股票实时行情", "parameters": {"type": "object"}},
    {"name": "agent_get_kline", "description": "获取K线数据", "parameters": {"type": "object"}},
    {"name": "_technical_analysis", "description": "技术指标分析", "parameters": {"type": "object"}},
]


# ═══════════════════════════════════════════════════════════════
# 一、类型化候选构建
# ═══════════════════════════════════════════════════════════════

def test_skill_candidates_typed():
    cands = ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS))
    assert len(cands) == 3
    for c in cands:
        assert c.kind == "skill"
        assert c.source == "skills_adapter"
        assert c.schema is None, "技能候选不得携带工具 schema（契约分开）"
        assert c.body_uri is None or isinstance(c.body_uri, str)
    names = {c.name for c in cands}
    assert names == {"market-screener", "auto-finance-query-stock", "auto-stock-analyze"}


def test_skill_candidate_carries_declared_tools_and_facets():
    cands = ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS))
    ms = next(c for c in cands if c.name == "market-screener")
    assert ms.declared_tools == ["get_fund_flow", "_technical_analysis"]
    assert isinstance(ms.facets, dict)


# ═══════════════════════════════════════════════════════════════
# 二、硬约束过滤（§3.2：停用/验证失败不进候选）
# ═══════════════════════════════════════════════════════════════

def test_filter_excludes_non_active_skill(monkeypatch):
    cands = ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS))
    states = {"market-screener": "disabled", "auto-stock-analyze": "archived"}
    monkeypatch.setattr(ci, "_skill_states", lambda names: states)
    kept = ci.filter_available(cands)
    # 2026-12-19 修正：有行且非 active ⇒ 排除；**无行 ⇒ 视为 active**。
    # 文件型技能（skills/<name>/SKILL.md）从不走 brew/forge，注册表本就没有行；
    # 旧实现把"无行"当 disabled，导致除 auto-agent 外全部技能不可预选（技能链断）。
    # 语义边界：显式停用必须落 `lifecycle_state`（set_lifecycle），不能靠删行。
    assert [c.id for c in kept] == ["auto-finance-query-stock"]
    assert kept[0].lifecycle_state == "active"


def test_filter_registry_unavailable_fail_open(monkeypatch):
    """registry 不可用 ⇒ 不静默返回空，回既有全量技能集（fail-open）。"""
    cands = ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS))
    monkeypatch.setattr(ci, "_skill_states", lambda names: None)
    kept = ci.filter_available(cands)
    assert len(kept) == 3


def test_no_skill_match_returns_empty_skill_pool(monkeypatch):
    """无达标技能 ⇒ 空技能候选，不得最低填充（§5.2.5/§14.1 无匹配不强配）。"""
    monkeypatch.setenv("QD_SKILL_MIN_SCORE", "99")
    skills = ci.filter_available(ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS)))
    top_s, _ = ci.rank_pools("今天天气怎么样", skills, [])
    assert top_s == []


def test_scores_are_deterministic():
    skills = ci.filter_available(ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS)))
    a = ci.rank_pools("查询茅台最新行情", skills, [])[0]
    b = ci.rank_pools("查询茅台最新行情", skills, [])[0]
    assert [c.name for c in a] == [c.name for c in b]
    assert [round(c.base_score, 6) for c in a] == [round(c.base_score, 6) for c in b]


def test_rank_metadata_explainable():
    skills = ci.filter_available(ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS)))
    top_s, _ = ci.rank_pools("查询茅台最新行情", skills, [])
    if top_s:
        assert isinstance(top_s[0].rank_metadata, dict)
        assert "reasons" in top_s[0].rank_metadata


# ═══════════════════════════════════════════════════════════════
# 四、身份统一（§14.5：索引消费 registry 的解析入口）
# ═══════════════════════════════════════════════════════════════

def test_index_uses_registry_identity(monkeypatch):
    monkeypatch.setattr(ci, "_active_versions",
                        lambda names: {"market-screener": "abc123"})
    cands = ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS))
    ms = next(c for c in cands if c.name == "market-screener")
    assert ms.id == "market-screener"                 # 稳定 ID
    assert ms.skill_version == "abc123"               # 版本来自 registry
    # display_name/version 统一解析入口仍以 registry 为单一真源
    assert sr.resolve_skill_id(_FakeAdapter(_SKILL_INFOS), "market-screener") == "market-screener"


def test_index_version_lookup_fail_soft(monkeypatch):
    monkeypatch.setattr(ci, "_active_versions", lambda names: None)
    cands = ci.build_skill_candidates(_FakeAdapter(_SKILL_INFOS))
    assert all(c.skill_version is None for c in cands)
