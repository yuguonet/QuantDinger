# -*- coding: utf-8 -*-
"""P1-3 守卫（2027-01-01）：SDK 根节点 `factors.expect` + 概率语义表接线。

1. `qd_sdk.tracing._extract_expect` 确定性抽取（复用 chain.claims，零 LLM）：
   · 金融多档方向一致 ⇒ up / down；
   · 多档方向分歧 / 非金融 / 空答案 ⇒ None（宁漏不脏，不写 expect）；
2. `SDKTraceCollector.on_agent_finish` 把 expect 写进 root.factors（evaluator
   `_judge_correct` 只认它；此前 SDK 根节点从不写 ⇒ correct 恒 NULL）。
3. `chain.probability_semantics` 四类概率表 + `NON_MIXING_RULES` 已接进
   `_PROB_CONTRACT_TEXT`（模型侧可见；防再退回死常量）。
"""
from __future__ import annotations

import pytest


_LONG_UP = (
    "结论：600519 贵州茅台当前估值合理，短线看多。\n"
    "T+1看多(把握65%)，T+3看多(把握60%)，T+5看多(把握55%)。\n"
    "资金面：北向连续净流入，主力资金近 5 日净流入 12.3 亿。\n"
    "风险：跌破 1500 元则证伪，需止损。"
)
_LONG_DOWN = (
    "结论：该股短线偏空，建议回避。\n"
    "T+1看空(把握62%)，T+3看空(把握58%)，T+5看空(把握52%)。\n"
    "理由：股价位于 20 日均线下方，成交量持续萎缩，资金净流出。\n"
    "风险：若放量站上 30 元则证伪。"
)
_LONG_MIXED = (
    "结论：短线看多但中期谨慎。\n"
    "T+1看多(把握65%)，T+3看空(把握60%)，T+5看空(把握55%)。\n"
    "资金面：主力资金近 5 日净流入 3.2 亿，股价站上 20 日均线。\n"
    "风险：跌破 1500 元则证伪。"
)
_Q = "600519 明天走势如何？"


@pytest.mark.parametrize("answer,want", [
    (_LONG_UP, "up"),
    (_LONG_DOWN, "down"),
    (_LONG_MIXED, None),          # 多档分歧 ⇒ 不写
    ("", None),                   # 空答案
])
def test_extract_expect(answer, want):
    from app.agent.qd_sdk.tracing import _extract_expect
    assert _extract_expect(_Q, answer) == want


def test_extract_expect_non_finance_is_none():
    from app.agent.qd_sdk.tracing import _extract_expect
    got = _extract_expect("帮我写一个 Python 函数把列表去重",
                          "结论：可以用 dict.fromkeys 实现，看多性能。")
    assert got is None


def test_on_agent_finish_writes_factors_expect():
    from app.agent.qd_sdk.tracing import SDKTraceCollector
    c = SDKTraceCollector("sess-1", _Q)
    root = c.on_agent_finish(_LONG_UP, 3, 100, "test-model")
    assert (root.factors or {}).get("expect") == "up"


def test_probability_semantics_single_source():
    from app.agent.chain.probability_semantics import (
        NON_MIXING_RULES, ProbabilityKind, all_kinds, enters_brier)
    assert set(all_kinds()) == {
        ProbabilityKind.TAIL_EVENT.value, ProbabilityKind.CALIBRATED.value,
        ProbabilityKind.HEURISTIC_CONFIDENCE.value, ProbabilityKind.CONDITIONAL.value}
    assert enters_brier(ProbabilityKind.CALIBRATED.value) is True
    assert enters_brier(ProbabilityKind.TAIL_EVENT.value) is False
    assert enters_brier(ProbabilityKind.HEURISTIC_CONFIDENCE.value) is False
    assert len(NON_MIXING_RULES) == 4


def test_prob_contract_text_carries_non_mixing_rules():
    """防回退：NON_MIXING_RULES 必须真进模型可见的契约文本（不是死常量）。"""
    from app.agent.domain_packs.finance.context_blocks import _PROB_CONTRACT_TEXT
    from app.agent.chain.probability_semantics import NON_MIXING_RULES
    for rule in NON_MIXING_RULES:
        assert rule in _PROB_CONTRACT_TEXT


def test_pack_rules_copy_matches_chain_source():
    """pack 内联副本必须与 chain 真源逐条一致（pack 不得反向 import 消费层，
    故副本内联；改了一边忘了另一边在这里红）。"""
    from app.agent.chain.probability_semantics import NON_MIXING_RULES
    from app.agent.domain_packs.finance.context_blocks import _NON_MIXING_RULES
    assert list(_NON_MIXING_RULES) == list(NON_MIXING_RULES)
