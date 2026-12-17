# -*- coding: utf-8 -*-
"""Phase B 第一批：memory_loop / failure_mining / fewshot 单测。"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import json
import sys
from pathlib import Path

sys.path.insert(0, str(backend_root()))

from app.agent.cards.memory_loop import module as mem
from app.agent.cards.failure_mining import module as fm
from app.agent.cards.fewshot import module as fs
from app.agent.utils import case_memory


def _events(tmp):
    rows = [
        {"event": "run_start", "ts": 1, "run_id": "r1"},
        {"event": "tool_banned", "tool": "get_kline", "error": "missing required 1", "ts": 2, "run_id": "r1"},
        {"event": "run_finish", "status": "Idle", "steps": 3, "ts": 3, "run_id": "r1"},
        {"event": "run_start", "ts": 4, "run_id": "r2"},
        {"event": "tool_banned", "tool": "get_kline", "error": "missing required 2", "ts": 5, "run_id": "r2"},
        {"event": "run_finish", "status": "truncated", "steps": 9, "ts": 6, "run_id": "r2"},
    ]
    p = tmp / "trace.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                 encoding="utf-8")
    return p


def test_memory_loop_lessons(tmp_path, monkeypatch):
    p = _events(tmp_path)
    monkeypatch.setattr(mem, "_TRACE", p)
    lessons = mem.recent_lessons()
    assert lessons and any("get_kline" in x for x in lessons)
    effs = mem._on_pre_plan({})
    assert any(e.kind == "advise" for e in effs)


def test_failure_mining_signatures(tmp_path):
    p = _events(tmp_path)
    data = fm.analyze(str(p))
    assert data["ok"] and data["runs"] == 2
    assert data["event_counts"]["tool_banned"] == 2
    # 两条 get_kline error 归一后同签名（数字归一）
    assert any(r["event"] == "tool_banned" and r["count"] == 2
               for r in data["top_signatures"])


def test_fewshot_card_hit(monkeypatch):
    monkeypatch.setattr(case_memory, "case_memory_enabled", lambda: True)
    monkeypatch.setattr(case_memory, "retrieve_cases", lambda q, top_k=1: [
        {"task_summary": "分析600519", "failure_modes": ["未复核行情"],
         "outcome": {"label": "incorrect"}}])
    monkeypatch.setattr(case_memory, "format_case_injection",
                        lambda cases, with_checklist=True: '- 任务"分析600519"：校验错误，此路不通。')
    effs = fs._on_pre_plan({"task": "分析600519"})
    assert any(e.kind == "advise" for e in effs)
    assert any(e.kind == "metric" and e.payload.get("metric") == "fewshot_retrieved"
               for e in effs)
def test_calibration_card_report(monkeypatch):
    from app.agent.cards.calibration import module as cal
    from app.agent.chain import calib_feed
    monkeypatch.setattr(calib_feed, "build_report", lambda refresh=False: {"cells": {"x": 1}, "n_samples": 2})
    data = cal.report()
    assert data["ok"] and data["report"]["n_samples"] == 2

def test_route_card_hit(monkeypatch):
    from app.agent.cards.route import module as route
    import app.agent.chain.skill_forge as sf
    monkeypatch.setattr(sf, "forge_key", lambda q, refs: "k1")
    monkeypatch.setattr(sf, "lookup_forge", lambda k: {"skill_name": "known-skill"})
    effs = route._on_pre_plan({"task": "分析600519"})
    assert any(e.kind == "advise" and "known-skill" in str(e.payload) for e in effs)
    assert any(e.kind == "metric" and e.payload.get("metric") == "route_hit_rate" for e in effs)


class _FakeAgent:
    def _qd_render_params(self, name):
        return "codes: str"


def test_actionable_error_card():
    from app.agent.cards.actionable_error import module as ae
    effs = ae._on_post_action({"action": {"tool": "get_kline"},
                               "result": {"success": False, "output": "codes 不能为空"},
                               "agent": _FakeAgent()})
    assert any(e.kind == "advise" and "codes: str" in str(e.payload) for e in effs)
    assert any(e.kind == "metric" and e.payload.get("metric") == "actionable_error_hit" for e in effs)


def test_termination_card_once():
    from app.agent.cards.termination import module as term
    term._RUNS.clear()
    ctx = {"run_id": "r-term", "step": 8, "step_limit": 10}
    effs = term._on_post_action(ctx)
    assert any(e.kind == "advise" for e in effs)
    assert term._on_post_action(ctx) == []
    term._on_post_deliver(ctx)


def test_eval_trio_commands():
    from app.agent.cards.eval_trio import module as et
    cmds = et.commands()
    assert set(cmds) == {"bench", "prompt", "smoke"}

def test_prediction_contract_snapshot():
    from app.agent.cards.prediction import module as pred
    snap = pred.snapshot()
    assert snap["ok"] and snap["contract_version"].startswith("prediction-contract")
    assert "calibrated" in snap["probability_sources"]

def test_caliber_domain_card():
    from app.agent.cards.caliber import module as cal
    effs = cal._on_pre_plan({"task": "回测 600519，日期 2026/12/13，前复权"})
    assert any(e.kind == "advise" and "YYYY-MM-DD" in str(e.payload) for e in effs)
    assert any(e.kind == "metric" and e.payload.get("metric") == "caliber_advice_rate" for e in effs)
    assert cal._on_pre_plan({"task": "讲个笑话"}) == []
