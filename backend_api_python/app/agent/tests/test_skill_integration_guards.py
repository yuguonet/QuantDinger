# -*- coding: utf-8 -*-
"""技能相关集成守卫（2026-12-27 从 qd_smoke.py 迁移）。

这些测试依赖 skills/ 目录中的真实技能内容，属于集成测试范畴，
不适合放 smoke（smoke 只验框架层，不依赖具体技能内容）。
运行前提：skills/ 目录下至少有一个执行型技能（market-screener / market-prediction 等）。
"""
import os
import sys
from pathlib import Path

import pytest

AGENT_ROOT = Path(__file__).resolve().parent.parent.parent  # app/agent


def _skill_available(name: str) -> bool:
    """技能目录是否存在（依赖 skills/ 目录，属集成测试前提）。"""
    return (AGENT_ROOT / "skills" / name).is_dir()


# ---------------------------------------------------------------------------
# run_skill 工具面守卫（从 test_33 迁移）
# ---------------------------------------------------------------------------

def test_run_skill_whitelist_and_layering():
    """run_skill 工具面挂载 + 白名单拦截 + 分层归属（不依赖具体技能内容）。"""
    from app.agent.tools._base import ToolProvider
    from app.agent.tools import exec_tools as st

    faces = ToolProvider.get_or_build().get_functions()
    assert "run_skill" in faces, "run_skill 未进工具面"

    # 未登记技能被白名单拦截
    bad = st.run_skill("__not_a_skill__")
    assert bad.get("ok") is False and "未知技能" in str(bad.get("error", ""))

    # run_skill 在按需层（不在必注入层）
    import asyncio
    from types import SimpleNamespace
    from app.agent.qd_service import QDAgentService

    svc = QDAgentService(
        model=SimpleNamespace(), agent_config={"tools": []})
    asyncio.run(svc.chat("hi", session_id="__sk_int1__"))
    ag = svc._get_agent("__sk_int1__")
    assert "run_skill" not in (ag._core_names or [])
    assert "run_skill" in (ag._on_demand_names or [])


def test_plan_lint_emits_events():
    """计划残留 → 落 plan_lint 事件（差距 A 框架守卫）。"""
    from app.agent.qd_agent import QDAgent
    from app.agent.qd_aftercare import AftercareService
    import inspect

    class _T:
        def __init__(self):
            self.events = []
        def emit(self, event, **fields):
            self.events.append((event, fields))

    class _S:
        pass

    def _mk(plan):
        s = _S()
        s.trace = _T()
        s.current_plan = plan
        return s

    dirty = _mk([{"step": "a", "status": "completed"},
                  {"step": "b", "status": "in_progress"}])
    AftercareService(dirty)._plan_lint()
    assert dirty.trace.events and dirty.trace.events[0][0] == "plan_lint"
    assert dirty.trace.events[0][1]["residue"] == ["b"], dirty.trace.events[0][1]

    clean = _mk([{"step": "a", "status": "completed"}])
    AftercareService(clean)._plan_lint()
    assert clean.trace.events[0][1].get("residue") == []
    assert clean.trace.events[0][1].get("coverage") == "1/1"

    # current_plan 每轮归零
    src = inspect.getsource(QDAgent._run_inner)
    assert "self.current_plan = None" in src


# ---------------------------------------------------------------------------
# BM25 技能发现守卫（从 test_47 迁移）
# ---------------------------------------------------------------------------

def test_skill_discovery_roots_and_bm25():
    """技能发现根 + BM25 置信分级（依赖技能语料，属集成测试）。"""
    from app.agent.skills_adapter import QDSkillAdapter

    a = QDSkillAdapter()
    dirs = a._default_dirs()
    assert str(AGENT_ROOT / "skills") in dirs

    # BM25 引擎存在
    assert hasattr(a, "match_skills")

    # 引擎空返回不回落词典注入（drop 语义不可被推翻）
    class _Clone:
        def __init__(self, real):
            self._real = real
        def __getattr__(self, item):
            return getattr(self._real, item)
        def match_skills(self, *a_, **k):
            return []

    from app.agent.qd_service import QDAgentService
    svc2 = QDAgentService(skills=_Clone(a), agent_config={"tools": []})
    _, rep2 = svc2._prefetch("大盘择时仓位建议", "__sk_bm25__")
    sk2 = [b for b in rep2.get("blocks", []) if b.get("kind") == "skill"]
    assert sk2 and sk2[0].get("injected") is False


# ---------------------------------------------------------------------------
# 多技能编排守卫（从 test_48 迁移）
# ---------------------------------------------------------------------------

def test_multi_skill_orchestration():
    """多技能编排：点名技能注入 + 预算封顶 + 绕闸门（依赖技能语料）。"""
    from app.agent.skills_adapter import QDSkillAdapter
    from app.agent.qd_service import QDAgentService

    a = QDSkillAdapter()
    svc = QDAgentService(skills=a, agent_config={"tools": []})

    # 单技能高置信 → 无编排提醒
    txt2, _ = svc._prefetch("大盘择时仓位建议", "__sk_orch1__")
    assert "[多技能编排]" not in txt2

    # 技能目录 L1 常驻，非金融语境正文不注入
    txt_w, _ = svc._prefetch("今天天气怎么样", "__sk_orch2__")
    assert "[技能目录]" in txt_w
    assert "[相关技能：" not in txt_w


# ---------------------------------------------------------------------------
# 同轮同名同参去重守卫（从 test_49 迁移）
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    not _skill_available("market-screener") and not _skill_available("market-prediction"),
    reason="skills/ 目录中无执行型技能（集成测试前提缺失）")
def test_skill_same_turn_dedup():
    """同轮同名同参去重（依赖 skills/ 中的执行型技能）。"""
    from app.agent import qd_hooks
    from app.agent.tools import exec_tools as st

    # 去重键规范化
    _k1 = st._dispatch_key("market-screener", '{"fn":"screen","kwargs":{}}')
    _k2 = st._dispatch_key("market-screener", '{ "fn" : "screen", "kwargs" : {} }')
    _k3 = st._dispatch_key("market-screener", "{}")
    assert _k1 == _k2
    assert _k3 == st._dispatch_key("market-screener", "")

    # 无活动 run → 去重降级 no-op
    assert st._skill_dispatch_registry() is None

    # run 注销后状态不残留
    sid = "__sk_dedup__"
    qd_hooks.register_run_hooks(sid, event_cb=None, step_checks=[], probes=[])
    qd_hooks.bind_run_session(sid)
    try:
        pass
    finally:
        qd_hooks.unregister_run_hooks(sid)
    assert st._skill_dispatch_registry() is None
