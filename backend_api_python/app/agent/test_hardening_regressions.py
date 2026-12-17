# -*- coding: utf-8 -*-
"""Regression coverage for grounding, repeated lessons, and evidence holds."""
from __future__ import annotations

import json
import importlib
import sys
import types
from pathlib import Path
from .paths import backend_root
from types import SimpleNamespace

sys.path.insert(0, str(backend_root()))

from app.agent.cards.memory_loop import module as memory_loop
from app.agent import qd_plan
from app.agent.qd_plan import PlanMixin
from app.agent.qd_grounding import GroundingMixin
from app.agent.utils.grounding import verify_spans


def test_tool_citation_marks_the_value_immediately_after_it():
    ok, reason = verify_spans(
        "收盘价为 [get_kline#3]1481.78",
        "== tool=get_kline ==\nclose: 1481.78",
    )
    assert ok, reason
    assert not verify_spans(
        "收盘价为 [get_kline#3]1500.00",
        "== tool=get_kline ==\nclose: 1481.78",
    )[0]
    assert verify_spans(
        "收盘价 [get_kline#3]1481.78，前收 [get_kline#3]1479.20",
        "== tool=get_kline ==\nclose: 1481.78\nprevious_close: 1479.20",
    )[0]


def test_arithmetic_span_requires_full_valid_recalculation():
    corpus = "42.8 1.05"
    assert verify_spans("[算式:44.94=42.8*1.05]", corpus)[0]
    assert not verify_spans("[算式:99.99=42.8*1.05]", corpus)[0]
    assert not verify_spans("[算式:3=1/0]", "1 0")[0]
    assert not verify_spans("[算式:44.94=42.8*1.05junk]", corpus)[0]
    assert not verify_spans("[算式:44.94=前收*1.05]", corpus)[0]


def test_memory_loop_requires_same_incident_in_distinct_runs(tmp_path, monkeypatch):
    p = tmp_path / "trace.jsonl"
    rows = [
        {"run_id": "run-1", "event": "tool_banned", "tool": "get_kline",
         "error": "missing required"},
        {"run_id": "run-2", "event": "tool_banned", "tool": "get_kline",
         "error": "missing required"},
        {"event": "tool_banned", "tool": "get_quote", "error": "missing required"},
    ]
    p.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    monkeypatch.setattr(memory_loop, "_TRACE", p)
    assert list(memory_loop._incidents().values()) == [2]


def test_memory_loop_ignores_single_run_and_missing_run_ids(tmp_path, monkeypatch):
    p = tmp_path / "trace.jsonl"
    rows = [
        {"run_id": "run-1", "event": "tool_banned", "tool": "get_kline",
         "error": "missing required"},
        {"run_id": "run-1", "event": "tool_banned", "tool": "get_kline",
         "error": "missing required"},
        {"event": "tool_banned", "tool": "get_kline", "error": "missing required"},
    ]
    p.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    monkeypatch.setattr(memory_loop, "_TRACE", p)
    assert memory_loop._incidents() == {}


def test_preselection_report_preserves_only_planner_resolved_domains(monkeypatch):
    class _Model:
        def query(self, messages):
            return {"content": "## 规划元信息\n领域: finance\n## 使用场景\n分析个股"}

    class _PlanProbe(PlanMixin):
        config = SimpleNamespace(
            tool_plan=True, tool_tier_mode="tiered", preselect_max_tools=1,
            extra_core_tools=[],
        )
        model = _Model()
        _on_demand_names = ["sample_tool"]
        _defs_by_name = {"sample_tool": {}}
        _core_names = []
        skills = None

        def _tool_domain(self, name):
            return "finance"

        def _text_of(self, response):
            return response["content"]

    monkeypatch.setattr(qd_plan, "capability_domain", lambda: "capability")
    monkeypatch.setattr(qd_plan, "get_tool_index", lambda defs: {})
    monkeypatch.setattr(qd_plan, "_plan_catalog_limit", lambda: 0)
    monkeypatch.setattr(qd_plan, "tier_catalog_enabled", lambda defs: False)
    monkeypatch.setattr(qd_plan, "build_catalog_grouped", lambda *a, **k: ("catalog", ["sample_tool"]))
    monkeypatch.setattr(qd_plan, "_preselect_skill_on", lambda: False)
    monkeypatch.setattr(qd_plan, "plan_catalog_chars", lambda *a: 0)
    monkeypatch.setattr(qd_plan, "build_plan_messages", lambda *a, **k: [])

    probe = _PlanProbe()
    probe._finish_preselect = lambda report, *a, **k: report
    result = probe._run_external_plan("分析个股")
    assert result["domains"] == ["finance"]


def test_calibration_requires_a_domain_from_the_plan():
    source = (Path(__file__).with_name("qd_agent.py")).read_text(encoding="utf-8")
    spec_start = source.index('_domains = _rep.get("domains")')
    spec_end = source.index("self._qd_task_mode = _task_mode", spec_start)
    calibration_start = source.index("_calib = \"\"", spec_end)
    execution_start = source.index("status, message = super().run(task, **kwargs)")
    grounding_start = source.index("status, message = self._run_grounding_gate", execution_start)
    assert 'self._qd_task_spec["domain"] = _domain' in source[spec_start:spec_end]
    assert calibration_start < execution_start < grounding_start
    assert 'or "finance"' not in source[calibration_start:execution_start]
    assert '_dc.get(_dom) if _dom else None' in source[calibration_start:execution_start]


class _FakeModel:
    def __init__(self, content):
        self.content = content
        self.query_kwargs = None

    def query(self, messages, **kwargs):
        self.query_kwargs = kwargs
        return {"content": self.content}


class _GroundingProbe(GroundingMixin):
    def __init__(self, content):
        self.model = _FakeModel(content)
        self.checked = []

    def _grounding_violation_timed(self, text, corpus):
        self.checked.append((text, corpus))
        return "unsupported" if "未核实数字" in text else None

    def _banned_violation(self, text):
        return "unsupported claim" if "必然上涨" in text else None


def test_held_answer_is_rewritten_without_tools_and_rechecked():
    probe = _GroundingProbe("基于现有证据，暂不作方向判断。")
    answer, rewritten = probe._rewrite_held_answer("必然上涨 999", "close=10")
    assert rewritten
    assert answer == "基于现有证据，暂不作方向判断。"
    assert probe.model.query_kwargs == {}
    assert probe.checked == [(answer, "close=10")]


def test_held_answer_with_invalid_rewrite_is_withheld():
    probe = _GroundingProbe("结论含未核实数字")
    answer, rewritten = probe._rewrite_held_answer("原始结论", "close=10")
    assert not rewritten
    assert "原始结论" not in answer
    assert "结论暂缓" in answer


def test_held_answer_is_withheld_if_rewrite_changes_nothing():
    original = "基于现有证据，暂不作方向判断。"
    probe = _GroundingProbe(original)
    answer, rewritten = probe._rewrite_held_answer(original, "close=10")
    assert not rewritten
    assert answer != original


def _load_queue_modules(monkeypatch):
    try:
        importlib.import_module("mimoagent.agents.base")
    except ModuleNotFoundError:
        root = types.ModuleType("mimoagent")
        root.__path__ = []
        agents = types.ModuleType("mimoagent.agents")
        agents.__path__ = []
        base = types.ModuleType("mimoagent.agents.base")
        base.TerminatingException = type("TerminatingException", (Exception,), {})
        monkeypatch.setitem(sys.modules, "mimoagent", root)
        monkeypatch.setitem(sys.modules, "mimoagent.agents", agents)
        monkeypatch.setitem(sys.modules, "mimoagent.agents.base", base)
    hooks = importlib.import_module("app.agent.qd_hooks")
    queue = importlib.import_module("app.agent.message_queue")
    return hooks, queue


def test_service_run_id_preserves_queue_identity(monkeypatch):
    hooks, _ = _load_queue_modules(monkeypatch)
    hooks.bind_run_id("queue-run-uuid")
    try:
        assert hooks.ensure_run_id("session-1") == "queue-run-uuid"
        assert hooks.current_run_id() == "queue-run-uuid"
        hooks.bind_run_id(None)
        generated = hooks.ensure_run_id("session-1")
        assert generated.startswith("session-1_")
        assert hooks.current_run_id() == generated
    finally:
        hooks.bind_run_id(None)


def test_worker_guard_backs_off_between_restart_attempts(monkeypatch):
    _, message_queue = _load_queue_modules(monkeypatch)
    attempts = []
    delays = []

    def fail_twice_then_exit():
        attempts.append(None)
        if len(attempts) < 3:
            raise RuntimeError("startup failure")

    monkeypatch.setattr(message_queue, "_worker_loop", fail_twice_then_exit)
    monkeypatch.setattr(message_queue.time, "sleep", delays.append)
    message_queue._worker_loop_guarded()

    assert len(attempts) == 3
    assert delays == [1, 2]
