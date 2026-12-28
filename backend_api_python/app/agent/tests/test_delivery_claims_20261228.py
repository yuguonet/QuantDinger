# -*- coding: utf-8 -*-
"""交付时确定性 claim 登记回归（P0-5 阶段 1，2026-12-28）。

三件事必须成立：
  ① 无契约格式 ⇒ 不写库（交回收尾链的 LLM 通道）；
  ② 有契约格式 ⇒ 走规则通道写 decisions/claims（零 LLM）；
  ③ 收尾链检测到本轮已登记 ⇒ 只补成本/快照，**不重复抽 claim**（防回评双计）。
"""
from __future__ import annotations

import types
from datetime import date

import pytest

from app.agent.chain import claims as C
from app.agent.chain import intake as I

_QUERY = "明天600519怎么看"
_ANSWER = ("T+1看多(把握65%)，时间窗 T+1；若跌破 3000 则观点失效，"
           "动作建议：轻仓观望。")


def _no_db(monkeypatch):
    """任何 DB 落库调用都视为失败（用于验证「不该写」的分支）。"""
    def _boom(*a, **k):
        raise AssertionError("本分支不应写库")
    monkeypatch.setattr("app.agent.chain.account_store.save_decision", _boom)
    monkeypatch.setattr("app.agent.chain.account_store.save_claims", _boom)


def test_probability_mentions_uses_contract_regex():
    got = C.probability_mentions("T+1看多(把握65%)，P(T+1涨)=0.62")
    kinds = sorted(x["kind"] for x in got)
    assert kinds == ["calibrated", "heuristic_confidence"]
    assert C.probability_mentions("看多，没有概率") == []


def test_no_contract_forecast_does_not_write(monkeypatch):
    _no_db(monkeypatch)
    acc = I.record_delivery_claims(
        user_query="查一下600519的资金流", answer="近5日主力净流入 3.2 亿。",
        exec_date=date(2026, 12, 25))
    assert acc["tracked"] is False
    assert acc["reason"] == "no_contract_forecast"


def test_contract_forecast_writes_rule_claims(monkeypatch):
    monkeypatch.setattr(C, "classify_domain", lambda q, a="": "finance")
    monkeypatch.setattr(C, "intake_gate", lambda q, a, d=None, p=None: (True, "ok"))
    monkeypatch.setattr(I, "_freeze_snapshot", lambda **k: "sha-test")
    monkeypatch.setattr("app.agent.chain.account_store.save_decision",
                        lambda **k: 42)
    monkeypatch.setattr("app.agent.chain.account_store.save_claims",
                        lambda did, cl, extractor_ver="": [7] * len(cl))
    monkeypatch.setattr("app.agent.chain.account_store.refresh_decision_summary",
                        lambda did: None)
    acc = I.record_delivery_claims(
        user_query=_QUERY, answer=_ANSWER, exec_date=date(2026, 12, 25))
    assert acc["tracked"] is True
    assert acc["decision_id"] == 42
    # 规则通道会按「T+1方向(+把握)」+「跌破 3000」分别立 claim，故只断言等长同序
    assert acc["claim_ids"] and len(acc["claim_ids"]) == len(acc["claims"])
    assert acc["claims"] and acc["snapshot_sha"] == "sha-test"


def test_finalize_decision_does_not_reextract(monkeypatch):
    calls = {}
    monkeypatch.setattr("app.agent.chain.account_store.update_decision_cost",
                        lambda did, **k: calls.update({"did": did, **k}))
    monkeypatch.setattr(I, "_freeze_snapshot", lambda **k: "sha2")
    monkeypatch.setattr(I, "record_decision",
                        lambda **k: pytest.fail("不得重复抽 claim"))
    acc = I.finalize_decision(
        acc={"tracked": True, "decision_id": 42, "domain": "finance",
             "claim_ids": [7], "claims": [{"claim_type": "direction"}]},
        exec_date=date(2026, 12, 25), model="m1", total_tokens=123, latency_ms=456)
    assert acc["snapshot_sha"] == "sha2"
    assert calls == {"did": 42, "model": "m1", "total_tokens": 123, "latency_ms": 456}


class _Host:
    """QDAgent 单方法测试用的最小宿主（同 test_deliver_repair 的 stub 风格）。"""

    def __init__(self, guard_reason=None):
        self.config = types.SimpleNamespace(accountability=True)
        self.last_user_query = _QUERY
        self.model = types.SimpleNamespace(
            config=types.SimpleNamespace(model_name="m1"))
        self._qd_output_char_limit = 0
        self._qd_delivery_acc = None
        self.emitted = []
        _r = guard_reason

        class _G:
            def guard_deliver_segment(self, *a, **k):
                return _r

        self._grounding = _G()

    def _emit(self, event, **kw):
        self.emitted.append((event, kw))


def test_register_delivery_claims_builds_tail_note(monkeypatch):
    monkeypatch.setattr(I, "record_delivery_claims", lambda **k: {
        "tracked": True, "decision_id": 42, "claim_ids": [11, 12],
        "claims": [], "domain": "finance", "reason": "ok"})
    from app.agent.qd_agent import QDAgent
    host = _Host()
    note = QDAgent._register_delivery_claims(host, _ANSWER)
    assert "[claim#11]" in note and "[claim#12]" in note
    assert host._qd_delivery_acc and host._qd_delivery_acc["decision_id"] == 42


def test_register_delivery_claims_drops_note_when_guard_rejects(monkeypatch):
    monkeypatch.setattr(I, "record_delivery_claims", lambda **k: {
        "tracked": True, "decision_id": 42, "claim_ids": [11],
        "claims": [], "domain": "finance", "reason": "ok"})
    from app.agent.qd_agent import QDAgent
    host = _Host(guard_reason="append_unsourced_number")
    assert QDAgent._register_delivery_claims(host, _ANSWER) == ""
    assert host.emitted and host.emitted[0][0] == "claim_note_rejected"
    assert host._qd_delivery_acc, "登记本身已成功，仍要交给收尾链复用"


def test_register_delivery_claims_respects_accountability_switch(monkeypatch):
    monkeypatch.setattr(I, "record_delivery_claims",
                        lambda **k: pytest.fail("关闭时不得登记"))
    from app.agent.qd_agent import QDAgent
    host = _Host()
    host.config.accountability = False
    assert QDAgent._register_delivery_claims(host, _ANSWER) == ""


# ── P0-5 阶段 2：契约概率对账（2026-12-28，堵 `_PROB_CTX_RE` 豁免盲区）─────────

_MEANING_CORPUS = ('== tool=predict_tail_prob ==\n'
                   '{"prob": 0.65, "probability_meaning": "prob = P(次日涨幅>7% 或达涨停板) '
                   '的尾部事件概率；不是上涨概率，也不是期望收益"}')


def test_probability_grounding_blocks_fabricated_prob():
    """语料零概率源时，括号概率（契约格式）不得放行——旧口径整段豁免，无人核。"""
    from app.agent.utils.grounding import check_probability_grounding as G

    ok, guide = G("T+1看多(把握65%)，若跌破 3000 则观点失效。", "")
    assert ok is False and "概率" in guide


def test_probability_grounding_accepts_corpus_prob():
    from app.agent.utils.grounding import check_probability_grounding as G

    assert G("T+1看多(把握65%)", _MEANING_CORPUS)[0] is True
    # 标定格式同源：语料 prob=0.6178 ⇒ 写 P(T+1涨)=0.62 属四舍五入，放行
    assert G("P(T+1涨)=0.62", '{"prob": 0.6178}')[0] is True


def test_probability_grounding_rejects_mismatch():
    """语料有概率源但数值对不上（0.71 vs 62%）⇒ 违规，不能借"有源"蒙混。"""
    from app.agent.utils.grounding import check_probability_grounding as G

    ok, guide = G("上涨概率 62%", '{"prob": 0.71}')
    assert ok is False and "62%" in guide


def test_probability_grounding_allows_explicit_formula():
    """用本轮工具数字显式推算的概率（带 [算式:…]）算合法来源。"""
    from app.agent.utils.grounding import check_probability_grounding as G

    ok, _ = G("[算式:19÷30=0.633]，胜率约 63%（19/30）", '{"win": 19, "n": 30}')
    assert ok is True


def test_probability_grounding_ignores_plain_numbers():
    """非概率数字（涨幅/金额）不受本检查影响；语料的语义注解里的 7% 不当概率源。"""
    from app.agent.utils.grounding import check_probability_grounding as G
    from app.agent.utils.grounding import _prob_values_in_corpus

    assert G("涨幅 3.2%，成交 1.2 亿", '{"pct": 3.2, "amt": 120000000}')[0] is True
    assert _prob_values_in_corpus(_MEANING_CORPUS) == [0.65]


def test_check_grounding_routes_probability_guide_first():
    """比例门（≥4 数值）之前先走概率对账——指引应是"改情景推演"，不是笼统重写。"""
    from app.agent.utils.grounding import check_grounding as G

    ok, guide = G("净额 2.5亿，同比 3.1亿，环比 4.2亿，P(T+1涨)=0.62。",
                  '{"a": 250000000, "b": 310000000, "c": 420000000}')
    assert ok is False and "情景推演" in guide