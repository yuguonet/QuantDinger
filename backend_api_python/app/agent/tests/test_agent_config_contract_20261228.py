# -*- coding: utf-8 -*-
"""P1-4 四组开关契约测试（2026-12-28）。

钉住：
  1. `agent_config.CONTRACT` 与四组 dataclass 字段一一对应（缺行即失败）；
  2. 清空 env 后 `from_env() == 默认构造`（文档默认 = 代码默认）；
  3. 布尔开关置 0/1 均生效；数值/枚举/字符串开关按 env 覆盖（含钳位/派生）；
  4. 代表性行为：路由/解析/web_ref/证据自审/定向修复/C3P 调用点受配置控制；
  5. 收敛守卫：四组开关不得在核心模块再出现裸 `os.getenv`/`_safe_env_*` 读取
     （`runtime/budget.py` 是预算派生引擎，`kernel/agent.py` 是下层内核，豁免）。
"""
from __future__ import annotations

import pathlib
import re

import pytest

from app.agent import agent_config as AC

GROUPS = {
    "route": AC.RouteConfig,
    "delivery": AC.DeliveryConfig,
    "budget": AC.BudgetConfig,
    "observe": AC.ObserveConfig,
}

# 非布尔字段覆盖用例：field -> (env 值, 期望值)
OVERRIDES = {
    # route
    "web_ref": ("active", "active"),
    "web_ref_ttl": ("123.5", 123.5),
    "web_ref_count": ("5", 5),
    "web_ref_max_chars": ("800", 800),
    # delivery
    "evidence_corpus_chars": ("7000", 7000),
    "output_length_max_retries": ("3", 3),
    "tail_wait_s": ("12.5", 12.5),
    "tail_exit_grace_s": ("7.5", 7.5),
    # budget
    "context_window": ("131072", 131072),
    "compaction_threshold": ("12345", 12345),
    "compact_ratio": ("0.7", 0.7),
    "turn_compact_threshold": ("23456", 23456),
    "turn_compact_ratio": ("0.8", 0.8),
    "compact_keep_tool": ("9", 9),
    "compact_tail_chars": ("9000", 9000),
    "compact_anchor_bytes": ("3000", 3000),
    "step_limit": ("7", 7),
    "run_step_cap": ("9", 9),
    "run_step_grace": ("5", 5),
    "step_scale": ("2", 2),
    "plan_rounds": ("4", 4),
    "tool_parallel_workers": ("2", 2),
    "max_observation_chars": ("11", 11),
    "run_tool_call_budget": ("70", 70),
    "card_ctx_budget": ("5000", 5000),
    "card_calls_budget": ("6", 6),
    "max_active_tools": ("25", 25),
    # observe
    "obs_dir": ("/tmp/x", "/tmp/x"),
    "obs_ledger_dir": ("/tmp/y", "/tmp/y"),
    "window_bytes": ("4096", 4096),
    "inline_max_bytes": ("1024", 1024),
    "preview_bytes": ("2048", 2048),
    "summary_key_bytes": ("128", 128),
    "summary_bytes": ("2048", 2048),
    "max_lines": ("1234", 1234),
    "spill_bytes": ("999", 999),
    "read_max_bytes": ("16384", 16384),
    "read_default_bytes": ("16384", 16384),
    "table_rows": ("9", 9),
    "table_fields": ("13", 13),
    "table_str_max": ("50", 50),
    "obs_min_free_mb": ("200", 200),
    "obs_retention_days": ("3", 3),
    "obs_name_rand": ("8", 8),
    "trace_max_bytes": ("1234567", 1234567),
    "tool_directory_max": ("50", 50),
    "tool_directory_desc": ("70", 70),
    "health_flush_sec": ("2.5", 2.5),
}

_SPECIAL_BOOL = {"step_limit_explicit"}


def _clear_envs(monkeypatch):
    names = {r["env"] for r in AC.CONTRACT}
    names |= {"QD_COMPACT_WINDOW", "QD_LLM_MAX_TOKENS", "OPENAI_MAX_TOKENS"}
    for n in names:
        monkeypatch.delenv(n, raising=False)


def _row_by_field():
    return {r["field"]: r for r in AC.CONTRACT}


def test_contract_covers_all_fields_exactly():
    for g, cls in GROUPS.items():
        fields = set(AC.dataclass_fields(g))
        rows = AC.contract_fields(g)
        assert len(rows) == len(set(rows)), f"{g} 契约行重复"
        assert fields == set(rows), f"{g} 字段与契约行不一致: {fields ^ set(rows)}"
    for r in AC.CONTRACT:
        for k in ("group", "field", "env", "default", "behavior", "diff"):
            assert str(r.get(k) or "").strip(), f"契约行缺 {k}: {r}"
    # 覆盖用例必须与 CONTRACT 的非布尔字段一一对应（新增字段忘写覆盖会失败）
    non_bool = set()
    for g, cls in GROUPS.items():
        for f in AC.dataclass_fields(g):
            if not isinstance(getattr(cls(), f), bool):
                non_bool.add(f)
    assert non_bool == set(OVERRIDES), non_bool ^ set(OVERRIDES)


@pytest.mark.parametrize("group", list(GROUPS))
def test_defaults_match_cleared_env(monkeypatch, group):
    _clear_envs(monkeypatch)
    cls = GROUPS[group]
    assert cls.from_env() == cls(), f"{group} 清空 env 后 from_env 与默认构造不一致"


def test_bool_switches_toggle(monkeypatch):
    _clear_envs(monkeypatch)
    rows = _row_by_field()
    for g, cls in GROUPS.items():
        for f in AC.dataclass_fields(g):
            default_val = getattr(cls(), f)
            if not isinstance(default_val, bool) or f in _SPECIAL_BOOL:
                continue
            env = rows[f]["env"]
            monkeypatch.setenv(env, "0")
            assert getattr(cls.from_env(), f) is False, f"{f} 未响应 {env}=0"
            monkeypatch.setenv(env, "1")
            assert getattr(cls.from_env(), f) is True, f"{f} 未响应 {env}=1"
            monkeypatch.delenv(env, raising=False)
    # step_limit_explicit：设置任意值（含 0）即显式
    monkeypatch.setenv("QD_STEP_LIMIT", "0")
    assert AC.BudgetConfig.from_env().step_limit_explicit is True
    monkeypatch.delenv("QD_STEP_LIMIT", raising=False)
    assert AC.BudgetConfig.from_env().step_limit_explicit is False


def test_non_bool_switches_override(monkeypatch):
    _clear_envs(monkeypatch)
    rows = _row_by_field()
    for f, (raw, expected) in OVERRIDES.items():
        r = rows[f]
        cls = GROUPS[r["group"]]
        monkeypatch.setenv(r["env"], raw)
        got = getattr(cls.from_env(), f)
        assert got == expected, f"{f} ({r['env']}={raw}) 期望 {expected} 实际 {got}"
        monkeypatch.delenv(r["env"], raising=False)


def test_representative_call_sites_follow_config(monkeypatch):
    _clear_envs(monkeypatch)
    from app.agent import domain_router
    from app.agent.resolvers import bridge
    from app.agent.resolvers.domain_resolvers import stock
    from app.agent.retrieve import web_ref
    from app.agent import qd_grounding, qd_deliver_repair
    from app.agent.chain import c3p

    assert domain_router.enabled() is True
    monkeypatch.setenv("QD_DOMAIN_ROUTE", "0")
    assert domain_router.enabled() is False
    monkeypatch.delenv("QD_DOMAIN_ROUTE")

    monkeypatch.setenv("QD_RESOLVER", "0")
    assert bridge.enabled() is False
    monkeypatch.delenv("QD_RESOLVER")
    monkeypatch.setenv("QD_RESOLVER_CLARIFY", "0")
    assert bridge.clarify_enabled() is False
    monkeypatch.delenv("QD_RESOLVER_CLARIFY")
    monkeypatch.setenv("QD_RESOLVER_CLARIFY_MISS", "0")
    assert stock._clarify_miss_enabled() is False
    monkeypatch.delenv("QD_RESOLVER_CLARIFY_MISS")

    assert web_ref.mode() == "off"
    monkeypatch.setenv("QD_WEB_REF", "active")
    assert web_ref.mode() == "active"
    monkeypatch.delenv("QD_WEB_REF")

    assert qd_grounding.evidence_review_enabled() is True
    monkeypatch.setenv("QD_EVIDENCE_REVIEW", "0")
    assert qd_grounding.evidence_review_enabled() is False
    monkeypatch.delenv("QD_EVIDENCE_REVIEW")

    assert qd_deliver_repair.repair_enabled() is True
    monkeypatch.setenv("QD_DELIVER_REPAIR", "off")
    assert qd_deliver_repair.repair_enabled() is False
    monkeypatch.delenv("QD_DELIVER_REPAIR")

    assert c3p.enabled() is True
    monkeypatch.setenv("QD_C3P_ENABLED", "0")
    assert c3p.enabled() is False
    monkeypatch.delenv("QD_C3P_ENABLED")


def test_route_coupling_contracts(monkeypatch):
    """已知隐式耦合的行为冻结：总开关关 ⇒ off；LLM 关 ⇒ 不调 LLM；LLM 失败 ⇒ degraded。"""
    _clear_envs(monkeypatch)
    from app.agent import domain_router as DR

    called = []

    def _boom(*a, **k):
        called.append(1)
        raise RuntimeError("llm down")

    monkeypatch.setattr(DR, "_llm_route", _boom)

    monkeypatch.setenv("QD_DOMAIN_ROUTE", "0")
    got = DR.route_domains("600519 涨停")
    assert got["domains"] == [] and got["source"] == "off" and not called
    monkeypatch.delenv("QD_DOMAIN_ROUTE")

    # LLM 关 + 正则优先关：正则命中仍直接返回 pattern，且不调 LLM
    monkeypatch.setenv("QD_DOMAIN_ROUTE_LLM", "0")
    monkeypatch.setenv("QD_DOMAIN_ROUTE_PATTERN_FIRST", "0")
    got = DR.route_domains("600519 涨停")
    assert got["source"] == "pattern" and got["domains"] and not called
    assert got["degraded"] is False
    monkeypatch.delenv("QD_DOMAIN_ROUTE_LLM")
    monkeypatch.delenv("QD_DOMAIN_ROUTE_PATTERN_FIRST")

    # LLM 尝试失败 ⇒ degraded=True + 正则兜底（不抛）
    monkeypatch.setenv("QD_DOMAIN_ROUTE_PATTERN_FIRST", "0")
    got = DR.route_domains("600519 涨停")
    assert called and got["degraded"] is True and got["source"] in ("pattern", "keyword")


def test_group_modules_do_not_raw_read_contract_envs():
    root = pathlib.Path(__file__).resolve().parents[1]
    envs = {r["env"] for r in AC.CONTRACT}
    modules = [
        "qd_config.py", "qd_agent.py", "qd_service.py", "qd_plan.py",
        "qd_grounding.py", "qd_deliver_repair.py", "qd_tool_face.py",
        "qd_aftercare.py", "agent.py", "domain_router.py",
        "resolvers/bridge.py", "resolvers/domain_resolvers/stock.py",
        "retrieve/web_ref.py", "runtime/artifacts.py", "tools/_observe.py",
    ]
    bad = []
    for rel in modules:
        src = (root / rel).read_text(encoding="utf-8")
        for e in envs:
            if re.search(r"(os\.getenv|_safe_env_int|_safe_env_float)\(\s*[\"']"
                         + re.escape(e) + r"[\"']", src):
                bad.append((rel, e))
    assert not bad, "以下模块仍裸读四组开关（应收敛到 agent_config）: %s" % bad
