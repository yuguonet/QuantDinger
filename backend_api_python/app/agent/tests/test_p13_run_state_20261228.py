# -*- coding: utf-8 -*-
"""P1-3 运行态收口回归（2026-12-28）。

覆盖：
  1. RunState 生命周期：`reset_for_run` 清请求级（含 domain_mismatches，修会话累计），
     保留会话级/跨请求/plan_prerun 暂存；`reset_for_round` 清轮次级但不动
     banned_tools/format_streak/成本计数器（W-04）；
  2. QDAgent `_qd_*` property 映射到 `_qd_state`（object.__new__ 宿主走 fallback）；
  3. TailSnapshot：frozen、深拷贝隔离（spawn 后宿主改写不影响快照）、后台写 `_qd_*` 报错；
  4. 并行计数：`_account_budget` 多线程累加不丢更新（运行态锁）。
"""
from __future__ import annotations

import dataclasses
import threading
from types import SimpleNamespace

import pytest

from app.agent.qd_run_state import RunState, TailSnapshot
from app.agent.qd_agent import QDAgent
from app.agent.qd_budgeting import BudgetService


def test_reset_for_run_preserves_session_prev_and_pending():
    st = RunState()
    st._qd_anchor_state = {"files": {"a": 1}, "pointers": [], "lines": []}
    st._qd_session_domains = ["finance"]
    st._qd_prev_corpus = "prev"
    st._qd_prev_user_query = "prevq"
    st._qd_pending_run_domains = ["finance"]
    st._qd_pending_last_query = "q"
    st._qd_inherit_evidence_pending = True
    st._qd_domain_mismatches = [{"x": 1}]
    st._qd_banned_tools = {"t": "err"}
    st._qd_run_tokens = 99
    st._qd_cards_active = ["c"]
    st._qd_run_ctx.bash_streak = 3
    st._qd_plan_touched = True

    st.reset_for_run(step_limit=7)

    # 保留
    assert st._qd_anchor_state["files"] == {"a": 1}
    assert st._qd_session_domains == ["finance"]
    assert st._qd_prev_corpus == "prev" and st._qd_prev_user_query == "prevq"
    assert st._qd_pending_run_domains == ["finance"]
    assert st._qd_pending_last_query == "q"
    assert st._qd_inherit_evidence_pending is True
    # 清零（含 domain_mismatches 按 run 清）
    assert st._qd_domain_mismatches == []
    assert st._qd_banned_tools == {}
    assert st._qd_run_tokens == 0 and st._qd_cards_active == []
    assert st._qd_plan_touched is False
    assert st._qd_run_ctx.bash_streak == 0
    assert st._qd_step_limit_orig == 7


def test_reset_for_round_keeps_w04_and_request_counters():
    st = RunState()
    st._qd_banned_tools = {"t": "err"}
    st._qd_format_streak = {"t": 2}
    st._qd_run_tokens = 123
    st._qd_run_tool_calls = 5
    st._qd_deviation_count = {"x": 1}
    st._qd_task_mode = "方法论"
    st._qd_uncovered = ["u"]
    st._qd_delivery_acc = {"decision_id": 1}
    st._qd_plan_touched = True
    st._qd_run_ctx.bash_streak = 4

    st.reset_for_round()

    assert st._qd_banned_tools == {"t": "err"}
    assert st._qd_format_streak == {"t": 2}
    assert st._qd_run_tokens == 123 and st._qd_run_tool_calls == 5
    assert st._qd_deviation_count == {} and st._qd_task_mode == "数据"
    assert st._qd_uncovered is None and st._qd_delivery_acc is None
    assert st._qd_plan_touched is False
    assert st._qd_run_ctx.bash_streak == 0


def test_qd_agent_properties_map_to_run_state_and_fallback():
    host = object.__new__(QDAgent)
    host._qd_state = RunState()
    host._qd_run_tokens = 11
    assert host._qd_state._qd_run_tokens == 11
    host._qd_state._qd_plan_touched = True
    assert host._qd_plan_touched is True

    # object.__new__ 未设 _qd_state 的旧测试宿主：fallback 到实例 dict
    raw = object.__new__(QDAgent)
    raw._qd_banned_tools = {"x": "e"}
    assert raw._qd_banned_tools == {"x": "e"}
    assert not hasattr(raw, "_qd_uncovered")


def test_tail_snapshot_is_frozen_and_isolated():
    st = RunState()
    st._qd_cards_active = ["a"]
    st._qd_uncovered = ["old"]
    st._qd_delivery_acc = {"decision_id": 1}
    st._qd_domain_mismatches = [{"t": 1}]
    st._qd_run_ctx.bash_streak = 2
    snap = st.snapshot_tail()
    assert isinstance(snap, TailSnapshot)
    # spawn 后宿主继续改写/清空：快照不变
    st._qd_cards_active.append("b")
    st._qd_uncovered.append("new")
    st._qd_delivery_acc = None
    st._qd_domain_mismatches.clear()
    assert snap._qd_cards_active == ["a"]
    assert snap._qd_uncovered == ["old"]
    assert snap._qd_delivery_acc == {"decision_id": 1}
    assert snap._qd_domain_mismatches == [{"t": 1}]
    assert snap._qd_run_ctx.bash_streak == 2
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap._qd_uncovered = ["hack"]


def test_tail_spawn_with_run_state_uses_frozen_snapshot(monkeypatch):
    import app.agent.qd_aftercare as aftercare

    monkeypatch.setattr(aftercare, "_TAIL_ASYNC_ON", True)
    monkeypatch.setattr(aftercare, "_dump_final_answer", lambda *a: None)
    monkeypatch.setattr("app.agent.chain.metrics.capture_run_metrics",
                        lambda *a, **k: None)
    entered = threading.Event()
    release = threading.Event()
    captured = {}

    class _Collector:
        session_id = "s"; user_query = "q"; _all_tools_called = []

        def on_agent_finish(self, **k):
            pass

        def flush(self, run_key=None):
            entered.set()
            assert release.wait(2)
            return 1

    monkeypatch.setattr(aftercare.AftercareService, "_plan_lint", lambda self, s: None)
    monkeypatch.setattr(aftercare.AftercareService, "_intake_accountability",
                        lambda *a: None)
    monkeypatch.setattr(aftercare.AftercareService, "_c3p_pipeline", lambda *a: None)

    def _record(self, *a, **k):
        captured["state"] = self._host._qd_state
        captured["uncovered"] = getattr(self._host, "_qd_uncovered", None)

    monkeypatch.setattr(aftercare.AftercareService, "_record_case", _record)

    host = object.__new__(QDAgent)
    host._qd_state = RunState()
    host._collector = _Collector()
    host._steps_taken = 1
    host.tool_call_errors = []
    host.model = SimpleNamespace(config=SimpleNamespace(model_name="m"),
                                 token_stats=SimpleNamespace(total_tokens=1,
                                                             cache_read_tokens=0))
    host.trace = SimpleNamespace(run_id="r", run_finish=lambda *a: None)
    host.last_plan_report = {}
    host.current_plan = None
    host._qd_uncovered = ["old"]
    host._qd_cards_active = ["a"]

    svc = aftercare.AftercareService(host)
    svc._spawn_tail("answer", "Idle", host.trace)
    assert entered.wait(1)
    # 宿主进入下一轮：改写运行态
    host._qd_uncovered = ["new"]
    host._qd_cards_active = ["b"]
    host._qd_state.reset_for_round()
    release.set()
    assert svc.wait_tail(timeout=2) is True

    assert isinstance(captured["state"], TailSnapshot)
    assert captured["uncovered"] == ["old"]
    assert captured["state"]._qd_cards_active == ["a"]
    # 后台试图写 _qd_* → frozen 报错
    with pytest.raises(dataclasses.FrozenInstanceError):
        captured["state"]._qd_uncovered = ["hack"]


def test_account_budget_counters_are_thread_safe():
    st = RunState()
    host = object.__new__(QDAgent)
    host._qd_state = st
    host.messages = []
    host.config = SimpleNamespace(run_step_cap=0)
    host.trace = None
    host._last_request_tokens = 0
    svc = BudgetService(host)

    n_threads, n_iter = 8, 25

    def _work():
        for _ in range(n_iter):
            svc._account_budget()

    threads = [threading.Thread(target=_work) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert host._qd_run_steps_total == n_threads * n_iter
    assert host._qd_run_tool_calls == 0
    assert host._qd_run_tokens == 0
