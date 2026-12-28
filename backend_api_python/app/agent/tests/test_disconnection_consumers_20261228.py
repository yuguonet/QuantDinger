# -*- coding: utf-8 -*-
"""断连检查回归（2026-12-28）：新增字段/返回值必须有消费方。

覆盖审计文档"专项审计·断连"三条：
  1. 解析 `degraded` → 预取 trace 诊断项 + 路由 `route_signal` 进 `_plan_diag` 落库；
  2. `CompositeResolver.errors` → `bridge._fill_degraded` 降级判定（工厂级失败路径）；
  3. `_eval_formula` → `_verify_formula`（span 算式核验）与 `_formula_prob_values`
     （概率算式来源）共用。
另验证已知项的最终状态：`events.py` 不存在；`plan_prerun` 报告不含预选恒空字段。
"""
from __future__ import annotations

from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parents[1]


def test_composite_resolver_errors_feed_degraded(monkeypatch):
    """CompositeResolver 工厂级失败（errs 为空、只有 errors）也要标 degraded。"""
    from app.agent.resolvers import bridge

    def _bad_factory(ctx):
        raise RuntimeError("assembly fail")

    monkeypatch.setattr(bridge, "_selected_children", lambda errs: [_bad_factory])
    info = bridge.resolve("今天大盘怎么样")
    assert info["degraded"] is True
    assert info["degraded_domains"] == []
    assert info["clarify"] == ""


def test_route_degraded_reaches_plan_diag_and_trace_fields():
    from app.agent.qd_aftercare import _plan_diag
    sig = {"domains": [], "primary": "", "source": "keyword", "degraded": True}
    diag = _plan_diag({"route_signal": sig, "domains": [], "route_ms": 12.3})
    assert diag.get("route_signal", {}).get("degraded") is True
    assert diag.get("route_ms") == 12.3


def test_eval_formula_shared_by_verify_and_probability_source():
    from app.agent.utils import grounding as G

    body = "19÷30=0.633"
    cvals = [19.0, 30.0]
    err, val = G._eval_formula(body, cvals)
    assert err is None and abs(val - 0.633) < 1e-6
    # 消费方 1：span 算式核验
    assert G._verify_formula(body, cvals) is None
    # 消费方 2：概率算式来源（check_probability_grounding 的合法来源）
    assert abs(G._formula_prob_values("[算式:19÷30=0.633]", '{"win":19,"n":30}')[0] - 0.633) < 1e-6
    ok, _ = G.check_probability_grounding(
        "[算式:19÷30=0.633]，胜率约 63%（19/30）", '{"win": 19, "n": 30}')
    assert ok is True


def test_known_disconnection_items_are_really_removed():
    # events.py 已删除（不是"无生产者但模块还在"）
    assert not (AGENT_DIR / "events.py").exists()
    # plan 报告不再产出预选恒空字段（不是"恒空桩"）
    src = (AGENT_DIR / "qd_plan.py").read_text(encoding="utf-8")
    for key in ('"selected"', '"skill"', '"plan_text"', '"plan_mode"'):
        assert key not in src, f"qd_plan.py 仍产出/引用预选字段 {key}"
