# -*- coding: utf-8 -*-
"""Aftercare 收尾运行契约（TraeCode / 2026-12-19）。

钉住同步/异步均只发一次 run_finish 与日指标；异步路径另验证不等待慢收尾、
wait_tail 有界等待，以及 run_finish 使用提交时快照而非宿主后续运行态。
所有慢链与落库均替换为探针，不访问模型、数据库或文件。
"""
from types import SimpleNamespace
import threading

import pytest

import app.agent.qd_aftercare as aftercare
from app.agent.qd_aftercare import AftercareService


class _Collector:
    session_id = "test.aftercare.tail"
    user_query = "query"
    _all_tools_called = []

    def __init__(self, entered=None, release=None):
        self._entered = entered
        self._release = release

    def on_agent_finish(self, **kwargs):
        pass

    def flush(self, run_key=None):
        if self._entered is not None:
            self._entered.set()
        if self._release is not None:
            assert self._release.wait(2), "测试收尾未及时获释"
        return 1


class _Trace:
    run_id = "test-aftercare-tail"

    def __init__(self):
        self.finish_calls = []

    def run_finish(self, *args):
        self.finish_calls.append(args)


class _Host(SimpleNamespace):
    """支持 weakref 的宿主替身；生产 QDAgent 同样可被 weakref。"""


def _host(collector=None):
    return _Host(
        model=SimpleNamespace(config=SimpleNamespace(model_name="stub")),
        _collector=collector if collector is not None else _Collector(),
        _steps_taken=1,
        tool_call_errors=[],
        _qd_cards_active=[],
        _qd_cards_injected=[],
    )


def _isolate_tail(monkeypatch, async_mode, metric_calls, isolate_case=True):
    monkeypatch.setattr(aftercare, "_TAIL_ASYNC_ON", async_mode)
    monkeypatch.setattr(AftercareService, "_plan_lint", lambda self, status: None)
    monkeypatch.setattr(AftercareService, "_intake_accountability", lambda *args: None)
    monkeypatch.setattr(AftercareService, "_c3p_pipeline", lambda *args: None)
    if isolate_case:
        monkeypatch.setattr(AftercareService, "_record_case", lambda *args: None)
    monkeypatch.setattr(aftercare, "_dump_final_answer", lambda *args: None)
    monkeypatch.setattr("app.agent.chain.metrics.capture_run_metrics",
                        # 必须收 **kwargs：真实调用以 tokens=/cached= 传参，旧 `lambda *args`
                        # 会 TypeError 被 fail-open 吞掉 ⇒ 断言恒 0、守卫形同虚设（2026-12-26 修）。
                        lambda *a, **k: metric_calls.append((a, k)))


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_tail_emits_run_finish_and_metrics_exactly_once(monkeypatch, async_mode):
    metric_calls = []
    _isolate_tail(monkeypatch, async_mode, metric_calls)
    service = AftercareService(_host())
    trace = _Trace()

    service._spawn_tail("answer", "Idle", trace)

    assert service.wait_tail(timeout=2)
    assert len(trace.finish_calls) == 1
    assert len(metric_calls) == 1


def test_async_tail_does_not_block_and_finish_uses_submission_snapshot(monkeypatch):
    metric_calls = []
    _isolate_tail(monkeypatch, True, metric_calls)
    entered = threading.Event()
    release = threading.Event()
    service = AftercareService(_host(_Collector(entered, release)))
    trace = _Trace()

    service._spawn_tail("answer", "Idle", trace)
    assert entered.wait(1), "异步收尾未提交"
    assert not service.wait_tail(timeout=0), "慢收尾尚未完成却被报为完成"
    service._host._steps_taken = 99
    release.set()

    assert service.wait_tail(timeout=2)
    assert trace.finish_calls[0][0]._steps_taken == 1
    assert len(trace.finish_calls) == 1
    assert len(metric_calls) == 1


def test_async_tail_case_uses_submission_snapshot(monkeypatch):
    """旧轮收尾被阻塞后，宿主进入新轮也不得污染旧轮案例。"""
    entered = threading.Event()
    release = threading.Event()
    captured = []
    _isolate_tail(monkeypatch, True, [], isolate_case=False)
    monkeypatch.setattr("app.agent.utils.case_memory.case_memory_enabled", lambda: True)
    monkeypatch.setattr("app.agent.utils.case_memory.record_case",
                        lambda **kwargs: captured.append(kwargs))

    host = _host(_Collector(entered, release))
    host.model.token_stats = SimpleNamespace(total_tokens=7, cache_read_tokens=3)
    host.current_plan = [{"step": "old", "status": "pending"}]
    host._qd_plan_touched = True
    host._qd_task_spec = {"goal": "old", "deliverables": ["old-deliverable"]}
    host._qd_uncovered = ["old-missing"]
    host._qd_task_mode = "数据"
    host.tool_call_errors = ["old-error"]
    service = AftercareService(host)

    service._spawn_tail("answer", "Idle", _Trace())
    assert entered.wait(1), "异步收尾未提交"
    host._steps_taken = 99
    host.model.token_stats.total_tokens = 999
    host.model.token_stats.cache_read_tokens = 999
    host.current_plan = [{"step": "new", "status": "pending"}]
    host._qd_task_spec = {"goal": "new", "deliverables": ["new-deliverable"]}
    host._qd_uncovered = ["new-missing"]
    host.tool_call_errors = ["new-error"]
    release.set()

    assert service.wait_tail(timeout=2)
    assert len(captured) == 1
    row = captured[0]
    assert row["cost"]["steps"] == 1
    assert row["cost"]["tokens"] == 7
    assert row["cost"]["cached"] == 3
    assert row["task_spec"]["goal"] == "old"
    assert row["uncovered"] == ["old-missing"]
    assert row["failure_modes"] == [
        "计划未清账：old",
        "工具调用错误：old-error",
        "交付未覆盖 1/1 项：old-missing",
    ]
