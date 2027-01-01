# -*- coding: utf-8 -*-
"""工作流2·病D根因修复守卫：工具标定概率结构化注入 claim（2027-01-01）。

旧口径只从 LLM 回答文本解析概率（覆盖率 ~10%）；修复后 `predict_direction_prob`
把 c3p 标定概率旁路写入 `host._qd_pred_probs`，`chain/intake` 落库前按 (code,horizon)
注入 direction claim —— 不依赖 LLM 文本回显，且让 T+3/T+5 的 calibrated 覆盖
heuristic 过度自信（病A连带缓解）。

本测试守卫两件事：
  1. `_inject_tool_probs` 的注入口径（与 claims.py 文本解析一致，不双标）；
  2. `predict_direction_prob` 传 `_context` 时确实写入 `_qd_pred_probs`（端到端链路）。
"""
from __future__ import annotations

from app.agent.chain import c3p as C3P
from app.agent.chain.intake import _inject_tool_probs
from app.agent.tools.finance.predict_tools import predict_direction_prob


def _claim(ct, subject, horizon, pred):
    return {"claim_type": ct, "subject": subject, "horizon": horizon, "predicted": pred}


def test_inject_bullish_matched_writes_calibrated():
    claims = [_claim("direction", "贵州茅台(600519)", "T+3", {"dir": "bullish"})]
    tp = {("600519", "T+3"): {"p": 0.62, "source": "calibrated"}}
    out = _inject_tool_probs(claims, tp)
    p = out[0]["predicted"]
    assert p["p"] == 0.62 and p["p_source"] == "calibrated"
    assert p["p_target"] == "up" and p["p_horizon"] == "T+3"


def test_inject_bearish_skipped_p_up_not_applicable():
    """p_up 是涨概率，bearish 语义不等价 ⇒ 不注入（同 claims.py 口径，宁漏不脏）。"""
    claims = [_claim("direction", "600519", "T+1", {"dir": "bearish"})]
    tp = {("600519", "T+1"): {"p": 0.55, "source": "calibrated"}}
    out = _inject_tool_probs(claims, tp)
    assert "p" not in out[0]["predicted"]


def test_inject_existing_calibrated_not_overwritten():
    """文本已解析出 calibrated ⇒ 不覆盖（保持原口径，文本优先）。"""
    claims = [_claim("direction", "600519", "T+5",
                     {"dir": "bullish", "p": 0.7, "p_source": "calibrated"})]
    tp = {("600519", "T+5"): {"p": 0.40, "source": "calibrated"}}
    out = _inject_tool_probs(claims, tp)
    assert out[0]["predicted"]["p"] == 0.7   # 未被工具值覆盖


def test_inject_non_direction_and_no_match_skipped():
    claims = [
        _claim("level", "600519", "T+3", {}),                          # 非 direction
        _claim("direction", "600519", "T+3", {"dir": "bullish"}),      # horizon 不匹配
        _claim("direction", "000001", "T+3", {"dir": "bullish"}),      # code 不匹配
    ]
    tp = {("600519", "T+1"): {"p": 0.5, "source": "calibrated"}}
    out = _inject_tool_probs(claims, tp)
    assert all("p" not in c["predicted"] for c in out)


def test_inject_invalid_source_skipped():
    """source 不在 prediction_contract.PROBABILITY_SOURCES ⇒ 不注入（避免作废概率）。"""
    claims = [_claim("direction", "600519", "T+3", {"dir": "bullish"})]
    tp = {("600519", "T+3"): {"p": 0.62, "source": "bogus"}}
    out = _inject_tool_probs(claims, tp)
    assert "p" not in out[0]["predicted"]


def test_inject_empty_tool_probs_returns_unchanged():
    claims = [_claim("direction", "600519", "T+3", {"dir": "bullish"})]
    assert _inject_tool_probs(claims, None) is claims
    assert _inject_tool_probs(claims, {}) is claims


def test_tool_writes_pred_probs_when_context_passed(monkeypatch):
    """端到端：predict_direction_prob + _context ⇒ 写入 agent._qd_pred_probs。"""
    monkeypatch.setattr(C3P, "p_base_of", lambda code, horizon=1: 0.62)

    class _Agent:
        pass
    agent = _Agent()
    agent._qd_pred_probs = {}
    predict_direction_prob("600519", horizon="T+3", _context={"agent": agent})
    assert agent._qd_pred_probs == {
        ("600519", "T+3"): {"p": 0.62, "source": "calibrated"}}


def test_tool_without_context_does_not_crash(monkeypatch):
    """外部直接调用（无 _context）⇒ 旁路跳过，不炸。"""
    monkeypatch.setattr(C3P, "p_base_of", lambda code, horizon=1: 0.5)
    got = predict_direction_prob("600519", horizon="T+1")
    assert got["items"][0]["ok"] is True
