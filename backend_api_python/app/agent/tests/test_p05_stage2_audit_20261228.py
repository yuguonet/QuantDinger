# -*- coding: utf-8 -*-
"""P0-5 阶段 2 + 2026-12-28 审核修正回归。

覆盖：
  1. `forecast_exempt_from_hold`：含契约格式预测句的交付豁免「暂不判断」hold；
  2. `_intake_accountability`：交付时已登记 claim 的路径**不得提前 return**
     （否则 decision 回填与 skill 事件回填被整段跳过）；
  3. `_prefetch` 产出 `skill_candidates`（P1-1：目录全集 + 分数 + 曝光标记，
     修复漏斗候选快照恒空）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agent.qd_grounding import forecast_exempt_from_hold


# ── 1. 证据自审豁免 ─────────────────────────────────────────────────────────

def test_contract_forecast_exempts_hold():
    v = forecast_exempt_from_hold(
        "T+1看多(把握65%)，时间窗 T+1；若跌破 3180 则观点失效；动作建议轻仓。",
        {"verdict": "hold", "reason": "置信度 0.4，证据链 1 条"})
    assert v["verdict"] == "pass"
    assert v["reason"] == "contract_forecast_exempt"
    assert "置信度" in v.get("original_reason", "")


def test_probability_contract_also_exempts_hold():
    v = forecast_exempt_from_hold(
        "P(T+1涨)=0.62，偏多；跌破 3180 失效；轻仓持有。",
        {"verdict": "hold", "reason": "证据链不足"})
    assert v["verdict"] == "pass"


def test_hold_without_contract_forecast_is_unchanged():
    verdict = {"verdict": "hold", "reason": "证据不足"}
    assert forecast_exempt_from_hold("近5日主力净流入 3.2 亿。", verdict) is verdict
    assert forecast_exempt_from_hold("随便一句", {"verdict": "pass"}) == {
        "verdict": "pass"}
    assert forecast_exempt_from_hold("", {"verdict": "unknown"}) == {
        "verdict": "unknown"}


# ── 2. 审核修正：交付登记路径不得跳过回填 ───────────────────────────────────

def test_intake_accountability_delivery_path_still_backfills(monkeypatch):
    from app.agent import qd_aftercare as AC
    from app.agent.chain import evaluation_store as ES
    from app.agent.skill_state import skill_events as SE

    calls = {"finalize": 0, "record": 0, "backfill": [], "outcome": []}
    monkeypatch.setattr("app.agent.chain.intake.record_decision",
                        lambda **k: pytest.fail("已登记路径不得再抽 claim"))
    monkeypatch.setattr("app.agent.chain.intake.finalize_decision",
                        lambda **k: calls.__setitem__("finalize", calls["finalize"] + 1)
                        or dict(k["acc"], snapshot_sha="sha2"))
    monkeypatch.setattr(ES, "enabled", lambda: True)
    monkeypatch.setattr(ES, "backfill_decision_by_session",
                        lambda session_id="", decision_id=0:
                        calls["backfill"].append((session_id, decision_id)))
    monkeypatch.setattr(SE, "mark_run_outcome",
                        lambda ev, **k: calls["outcome"].append(ev) or True)

    host = SimpleNamespace(
        config=SimpleNamespace(accountability=True),
        last_accountability={},
        _qd_delivery_acc={"tracked": True, "decision_id": 42,
                          "domain": "finance", "claim_ids": [7], "claims": []},
        _skill_event_id="evt-1",
        model=SimpleNamespace(config=SimpleNamespace(model_name="m1")),
        trace=SimpleNamespace(run_id="r1"),
        last_c3p={},
    )
    collector = SimpleNamespace(session_id="s1", user_query="q",
                                _root=SimpleNamespace(elapsed_ms=12),
                                _skill_nodes=[SimpleNamespace(name="alpha")])
    AC.AftercareService(host)._intake_accountability(
        collector, "answer", root_id=101, snapshot={"tokens": 10})

    assert calls["finalize"] == 1
    assert host.last_accountability.get("decision_id") == 42
    assert calls["backfill"] == [("s1", 42)], "已登记路径仍须回填 decision_id"
    assert calls["outcome"] == ["evt-1"], "已登记路径仍须回填 skill 事件执行态"


# ── 3. P1-1：prefetch 产出技能候选快照 ─────────────────────────────────────

class _FakeSkills:
    def list_skills(self):
        return [
            {"name": "alpha-skill", "description": "选股分析", "available": True},
            {"name": "beta-skill", "description": "回测诊断", "available": True},
            {"name": "gamma-skill", "description": "不可用", "available": False},
        ]

    def match_skills(self, msg, top_k=3):
        return [{"name": "alpha-skill", "score": 0.8, "tier": "auto",
                 "matched_by": "exact"}]

    def load_body(self, name):
        return "## 适用场景\n示例正文\n" if name == "alpha-skill" else ""

    def list_resources(self, name):
        return []

    def get(self, name):
        return None


def test_prefetch_emits_skill_candidates_snapshot():
    from app.agent.qd_service import QDAgentService
    svc = QDAgentService(skills=_FakeSkills())
    _task, rep = svc._prefetch("帮我分析", "sess-p1-1")
    cands = rep.get("skill_candidates")
    assert isinstance(cands, list) and cands
    by_id = {c["skill_id"]: c for c in cands}
    assert "alpha-skill" in by_id and "beta-skill" in by_id
    assert "gamma-skill" not in by_id, "不可用技能不算 eligible"
    assert by_id["alpha-skill"]["exposed"] is True
    assert by_id["alpha-skill"]["base_score"] > 0
    assert by_id["beta-skill"]["exposed"] is True, "目录列出的技能算已曝光"
    assert "injected" in by_id["alpha-skill"]["reasons"]
    assert "directory" in by_id["beta-skill"]["reasons"]


# ── 4. P2-1：run_skill 结果句柄提取（ToolOutput.to_dict 的 output 是 JSON 字符串）──

def test_capture_skill_fp_reads_envelope_from_output_string():
    from app.agent.qd_agent import QDAgent
    host = SimpleNamespace(_qd_last_skill_fp="")
    envelope = {"ok": True, "artifact_path": "tool_output/run1/x.json",
                "job_result_path": "jobs/x/result.json"}
    result = {"output": __import__("json").dumps(envelope, ensure_ascii=False,
                                                 indent=2),
              "success": True, "metadata": {}}
    QDAgent._capture_skill_fp(host, "run_skill", result)
    assert host._qd_last_skill_fp == "tool_output/run1/x.json"
    # 无 artifact_path 回落 job_result_path；非 run_skill 不动
    host2 = SimpleNamespace(_qd_last_skill_fp="keep")
    QDAgent._capture_skill_fp(
        host2, "run_skill",
        {"output": __import__("json").dumps({"job_result_path": "j.json"})})
    assert host2._qd_last_skill_fp == "j.json"
    QDAgent._capture_skill_fp(
        host2, "get_kline",
        {"output": __import__("json").dumps({"artifact_path": "nope"})})
    assert host2._qd_last_skill_fp == "j.json"
