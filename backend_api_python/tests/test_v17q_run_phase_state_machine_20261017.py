# -*- coding: utf-8 -*-
"""F25 run 阶段状态机守卫（2026-10-17）。

背景：`_plan_prerun`（一次性 bool）+ `reset_run_activation` + service finally
清标记，三者构成**隐式时序合同**，跨 `qd_plan.py` / `qd_agent.py` /
`qd_service.py` 三文件互相约定，无一处集中声明。`_run_inner` 无 try/finally，
清理只在 `qd_service._run_sync` 的 finally 里兜底。

本文件锁：把隐式 bool 升级为**显式阶段机**
    idle → primed（service 预跑成功）→ running（`_run_inner` 已消费）→ idle（收尾/兜底）
且保持三个既有 API 不变（`_plan_prerun` 属性 / `_plan_prerun_done()`），
⇒ 调用点零改动、`qd_agent.py` 零增行。

stand：`PlanMixin + ToolFaceMixin`，不建真 agent（`_plan_prerun_done`
只读 phase，无需 config/model）。
"""
from __future__ import annotations

import logging

import pytest


def _stand() -> object:
    from app.agent.qd_plan import PlanMixin
    from app.agent.qd_tool_face import ToolFaceMixin

    class _S(PlanMixin, ToolFaceMixin):
        pass

    return _S()


# ── ① 完整迁移链 ────────────────────────────────────────────────────────

def test_phase_transition_chain():
    """idle → primed（写 True）→ running（done 消费）→ idle（写 False）。"""
    s = _stand()
    assert s._qd_run_phase == "idle", "新建 ⇒ idle"

    s._plan_prerun = True               # 等价 qd_plan.py:193
    assert s._qd_run_phase == "primed"

    assert s._plan_prerun_done() is True
    assert s._qd_run_phase == "running", "done 消费后进入 running"

    s._plan_prerun = False              # 等价 qd_service.py:797
    assert s._qd_run_phase == "idle"


# ── ② done 仅从 primed 返 True ──────────────────────────────────────────

def test_done_true_only_from_primed():
    """idle 时消费 ⇒ False 且不抛（原实现的语义）。"""
    s = _stand()
    assert s._qd_run_phase == "idle"
    assert s._plan_prerun_done() is False


# ── ③ 旧 bool 是派生的只读视图 ──────────────────────────────────────────

def test_legacy_bool_is_derived_view():
    """`_plan_prerun` 与 `_qd_run_phase` 双向一致（防两个真源漂移）。"""
    s = _stand()
    s._plan_prerun = True
    assert getattr(s, "_plan_prerun") is True and s._qd_run_phase == "primed"
    s._plan_prerun = False
    assert getattr(s, "_plan_prerun") is False and s._qd_run_phase == "idle"


# ── ④ 重复消费告警不抛 ──────────────────────────────────────────────────

def test_double_consume_warns_not_raises(caplog):
    """连读两次：第二次返 False 且产生 warning（不抛，fail-loud 记痕）。"""
    s = _stand()
    s._plan_prerun = True
    assert s._plan_prerun_done() is True
    with caplog.at_level(logging.WARNING):
        assert s._plan_prerun_done() is False
    assert any("running" in r.getMessage() or "phase" in r.getMessage().lower()
               for r in caplog.records), caplog.text


# ── ⑤ service finally 兜底等价 ──────────────────────────────────────────

def test_service_finally_clears_to_idle():
    """模拟 service finally 的 `agent._plan_prerun = False` ⇒ phase 回 idle。"""
    s = _stand()
    s._plan_prerun = True
    s._plan_prerun_done()               # running
    s._plan_prerun = False              # qd_service.py:797
    assert s._qd_run_phase == "idle"

# 2026-12-04 用户裁定：⑥「qd_agent 行数守卫（≤420）」随全部文件长度约束一并废除。

