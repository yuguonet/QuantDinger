# -*- coding: utf-8 -*-
"""A3/A3.5/A4 单测：ledger 补记/coverage、num_linter、anti_pattern engine。"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import json
import sys
from pathlib import Path

sys.path.insert(0, str(backend_root()))

from app.agent.cards.ledger import module as ledger
from app.agent.cards.num_linter import module as linter
from app.agent.cards.anti_pattern import engine
from app.agent.cards.anti_pattern.state import StreakStore


def _ctx(rid="r-ledger"):
    return {"run_id": rid, "step": 0, "step_limit": 10, "action": {}}


def test_ledger_supplements_failures_and_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "_toolio_dir", lambda: tmp_path)
    p = tmp_path / "r-ledger.jsonl"
    p.write_text(json.dumps({"tool": "get_kline", "records": 3,
                             "out_file": "x.json", "success": True}) + "\n",
                 encoding="utf-8")
    # 成功数据调用（tool_io 已有）不补记
    ledger._on_post_action({**_ctx(), "action": {"tool": "get_kline", "params": {}},
                            "result": {"success": True, "output": "<path>x</path>",
                                       "metadata": {"out_file": "x.json"}}})
    # 失败调用补记
    ledger._on_post_action({**_ctx(), "action": {"tool": "get_quote", "params": {"c": "600519"}},
                            "result": {"success": False, "output": "boom", "metadata": {}}})
    effs = ledger._on_pre_deliver({**_ctx(), "message": "x"})
    metrics = {e.payload["metric"]: e.payload["value"] for e in effs if e.kind == "metric"}
    assert metrics["tool_call_total"] == 2
    assert metrics["ledger_coverage_data"] == 1.0
    ledger._on_post_deliver(_ctx())


def test_num_linter_detects_prose_table_mismatch():
    text = ("| 指标 | 值 |\n|---|---|\n| 收盘 | 10.00 |\n\n收盘 11.00，继续观察。")
    issues = linter.lint_consistency(text)
    assert issues and issues[0]["label"] == "收盘"


def test_num_linter_consistent_no_issue():
    text = ("| 指标 | 值 |\n|---|---|\n| 收盘 | 10.00 |\n\n收盘 10.00，继续观察。")
    assert linter.lint_consistency(text) == []


def test_anti_pattern_engine_bash_and_fail():
    rules = engine.load_rules()["common"]
    st = StreakStore(bash_streak=7, last_tool="bash", last_tool_streak=1)
    ctx = {"action": {"tool": "bash", "params": {}}, "step": 0, "step_limit": 10}
    fired = engine.evaluate(rules, st, ctx)
    ids = {f["id"]: f for f in fired}
    assert "bash_spiral" in ids and ids["bash_spiral"]["level"] == "block"
    st2 = StreakStore(tool_fail={"get_quote": "x"})
    fired2 = engine.evaluate(rules, st2, {"action": {"tool": "get_quote", "params": {}},
                                          "step": 0, "step_limit": 10})
    assert any(f["id"] == "tool_fail_ban" for f in fired2)


def test_streak_store_resets_deviation_and_declared():
    st = StreakStore(deviation_count={"x": 2}, declared_calls={"x": {"a": "b"}})
    st.reset_run()
    assert st.deviation_count == {}
    assert st.declared_calls == {}
def test_ledger_corpus_phase2(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "_toolio_dir", lambda: tmp_path)
    out = tmp_path / "o.txt"
    out.write_text("600519 close 10.0", encoding="utf-8")
    (tmp_path / "r-corpus.jsonl").write_text(json.dumps(
        {"tool": "get_kline", "out_file": str(out), "success": True}) + "\n", encoding="utf-8")
    text = ledger.corpus("r-corpus")
    assert "600519" in text
