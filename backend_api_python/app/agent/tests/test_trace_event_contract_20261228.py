# -*- coding: utf-8 -*-
"""P2-1：关键 trace 事件契约断言（2026-12-28）。

不做全量事件序列快照（太脆），只钉住两类不变量：
  1. 运行时：`TraceAdapter` 的四类核心事件（run_start / tool_call / tool_result /
     run_finish / step_error）名称与关键字段在场；
  2. 源码级：若干关键观测事件仍由预期宿主发射（prefetch / claim_note_rejected /
     deliver_repair / evidence_review / delivery_check / card_hit / card_metric），
     防静默改名/删点导致观测断链。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app.agent.audit.trace_adapter import TraceAdapter


def _agent_with(messages):
    return SimpleNamespace(
        messages=messages,
        model=SimpleNamespace(config=SimpleNamespace(
            model_name="m", temperature=0, seed=0)),
        config=SimpleNamespace(system_template=""),
        tool_registry=SimpleNamespace(get_function_definitions=lambda: []),
        _steps_taken=2,
        tool_call_errors=[None, "boom"],
        _qd_cards_active=["prediction"],
        _qd_cards_injected=["prediction"],
    )


def test_trace_adapter_core_event_contract(tmp_path: Path):
    ad = TraceAdapter(out_dir=tmp_path, run_id="contract1")
    agent = _agent_with([])
    ad.run_start(agent, "问题")
    agent.messages.extend([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "get_kline", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "get_kline",
         "content": "close=1"},
    ])
    ad.on_step(agent, 1)
    ad.on_error(2, RuntimeError("x"))
    ad.run_finish(agent, "最终答复", "Idle")

    rows = [json.loads(x) for x in
            (tmp_path / "qd_agent_runs.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [r["event"] for r in rows]
    assert events == ["run_start", "tool_call", "tool_result", "step_error", "run_finish"]
    by = {r["event"]: r for r in rows}
    assert "task_sha" in by["run_start"] and "repro" in by["run_start"]
    assert by["tool_call"]["tool"] == "get_kline" and by["tool_call"]["tool_call_id"] == "c1"
    assert by["tool_result"]["ok"] is True and "out_sha" in by["tool_result"]
    assert by["run_finish"]["status"] == "Idle"
    assert by["run_finish"]["cards_active"] == ["prediction"]
    assert by["run_finish"]["tool_call_errors"] == 1


def test_key_observation_event_emitters_present():
    root = Path(__file__).resolve().parents[1]
    src_agent = (root / "qd_sdk" / "agent.py").read_text(encoding="utf-8")  # 2026-12-31：legacy qd_agent 已归档，SDK 路径为准
    src_service = (root / "qd_service.py").read_text(encoding="utf-8")
    src_runtime = (root / "cards" / "runtime.py").read_text(encoding="utf-8")
    blob = "\n".join((src_agent, src_service, src_runtime))
    # 注：delivery_check 已补回 SDK 路径（qd_sdk/agent.py::_emit_delivery_check，2026-12-31）
    for ev in ("prefetch", "claim_note_rejected", "deliver_repair",
               "evidence_review", "delivery_check", "card_hit", "card_metric"):
        assert ev in blob, "关键观测事件缺失/被改名: %s" % ev
