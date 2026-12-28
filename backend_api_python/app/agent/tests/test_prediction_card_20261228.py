# -*- coding: utf-8 -*-
"""prediction 卡「预测件齐备性」回归（P0-5 阶段 1，2026-12-28）。

口径（用户 2026-12-28 裁定）：
  · **只在答案已给多空判断时**核对（不逼纯取数问句造预测）；
  · 概率件是**条件件**：观测语料里有合法概率源才要求契约格式数字；
  · 命中缺件 ⇒ block + `repair: True`（宿主先 1 轮定向修复再复验）；
  · 复验轮（revalidate）不重复落 metric。
"""
from __future__ import annotations

from app.agent.cards.prediction.module import _forecast_elements, _on_pre_deliver

_COMPLETE = (
    "T+1看多(把握65%)，时间窗 T+1~T+3；次日若跌破 3180 则观点失效；"
    "动作建议：轻仓持有，跌破即止损。"
)
_PARTIAL = "T+1看多，目标位 3300，短期偏强。"
_HISTORY_ONLY = "近5日主力净流入 3.2 亿，量比 1.4，换手率 2.1%。"
_CORPUS_WITH_PROB = '{"items":[{"code":"600519","prob":0.42,"close":1680.0}],' \
                    '"probability_meaning":"尾部事件概率"}'


def test_no_prediction_does_not_trigger():
    effs = _on_pre_deliver({"message": _HISTORY_ONLY})
    assert effs == [], "纯历史盘点（无多空判断）不由本卡核对"


def test_complete_prediction_passes():
    effs = _on_pre_deliver({"message": _COMPLETE})
    assert not any(e.kind == "block" for e in effs)
    assert any(e.kind == "metric" for e in effs)


def test_partial_prediction_blocks_with_missing_structure():
    effs = _on_pre_deliver({"message": _PARTIAL})
    blocks = [e for e in effs if e.kind == "block"]
    assert len(blocks) == 1
    assert blocks[0].payload.get("repair") is True
    msg = blocks[0].payload.get("message") or ""
    assert "证伪条件" in msg and "动作建议" in msg
    assert "概率" not in msg, "语料无合法概率源 ⇒ 不逼数字"


def test_probability_required_only_when_corpus_has_source():
    el = _forecast_elements(_PARTIAL, _CORPUS_WITH_PROB)
    assert el["prob_required"] is True
    el2 = _forecast_elements(_PARTIAL, _HISTORY_ONLY)
    assert el2["prob_required"] is False

    class _Agent:
        def observation_corpus(self):
            return _CORPUS_WITH_PROB

    effs = _on_pre_deliver({"message": _PARTIAL, "agent": _Agent()})
    msg = [e.payload.get("message") for e in effs if e.kind == "block"][0]
    assert "概率" in msg, "语料有合法概率源 ⇒ 必须给契约格式概率"


def test_contract_probability_counts_as_present():
    # P0-5 阶段 2 起标定概率还须可溯源：用与语料 `prob:0.42` 一致的值
    text = _PARTIAL + " P(T+1涨)=0.42"
    effs = _on_pre_deliver({"message": text, "agent": type("A", (), {
        "observation_corpus": lambda self: _CORPUS_WITH_PROB})()})
    msg = [e.payload.get("message") for e in effs if e.kind == "block"][0]
    assert "概率" not in msg, "已按契约写出且可溯源的概率 ⇒ 该件不欠"


def test_fabricated_calibrated_probability_blocks():
    """P0-5 阶段 2：标定概率数字不在本轮工具语料 ⇒ 与缺件同走定向修复。"""
    text = _PARTIAL + " P(T+1涨)=0.62"
    effs = _on_pre_deliver({"message": text, "agent": type("A", (), {
        "observation_corpus": lambda self: _CORPUS_WITH_PROB})()})
    blocks = [e for e in effs if e.kind == "block"]
    assert blocks and blocks[0].payload.get("repair") is True
    msg = blocks[0].payload.get("message") or ""
    assert "可溯源" in msg and "0.62" in msg
    # 语料空（无任何工具概率源）⇒ 标定概率同样不可溯源
    effs2 = _on_pre_deliver({"message": _PARTIAL + " P(T+1涨)=0.62"})
    assert any(e.kind == "block" and "可溯源" in (e.payload.get("message") or "")
               for e in effs2)


def test_heuristic_confidence_not_numerically_reconciled():
    """`(把握65%)` 是 heuristic confidence（契约明示非标定概率），不做数值对账。"""
    from app.agent.cards.prediction.module import _untraced_calibrated_probs
    assert _untraced_calibrated_probs("T+1看多(把握65%)", "") == []
    assert _untraced_calibrated_probs("P(T+1涨)=0.62", '{"prob": 0.62}') == []
    assert _untraced_calibrated_probs("P(T+1涨)=0.62", '{"prob": 0.42}') != []


def test_bare_integer_count_does_not_ground_probability():
    """2026-12-28 E2E 审核：语料 `samples: 49` 不得让编造的 0.49 通过概率对账。"""
    from app.agent.cards.prediction.module import _untraced_calibrated_probs
    assert _untraced_calibrated_probs("P(T+1涨)=0.49", '{"samples": 49}') != []
    assert _untraced_calibrated_probs("P(T+1涨)=0.49", '{"prob": 0.49}') == []
    assert _untraced_calibrated_probs("P(T+1涨)=0.49", "上涨概率 49%") == []
    assert _untraced_calibrated_probs("P(T+1涨)=0.49", "p_up=0.4900") == []


def test_prefetch_p_up_block_counts_as_probability_source():
    """2026-12-28 E2E 审核：预取注入的标定概率块（p_base_of 派生）计入概率语料。"""
    probe = ("[标定概率参考]\n- 600519 的冻结基线标定 P(T+1涨)=0.490"
             "（口径=calibrated(冻结T+1系数)，基准=决策当日）")

    class _Agent:
        last_prefetch_report = {"blocks": [
            {"kind": "p_up_ref", "_probe": probe},
            {"kind": "market_rules", "_probe": "普通规则块"},
        ]}

        def observation_corpus(self):
            return '{"samples": 49}'

    text = ("T+1 中性偏多（把握 55%）。冻结基线 P(T+1涨)=0.490。"
            "证伪条件：跌破 1521.53 失效。动作建议：观望。")
    effs = _on_pre_deliver({"message": text, "agent": _Agent()})
    blocks = [e for e in effs if e.kind == "block"]
    assert not blocks, "注入块的标定概率是工具派生源，不得判不可溯源"


def test_low_confidence_requires_if_then_scenario():
    """P0-5 阶段 2.5：置信 <50% 且无「若/如果/一旦…」情景措辞 ⇒ 缺件（降级情景推演）。"""
    text = "T+1看多(把握40%)，时间窗 T+1，目标位 3300，动作建议轻仓。"
    effs = _on_pre_deliver({"message": text})
    blocks = [e for e in effs if e.kind == "block"]
    assert blocks and "if-then" in (blocks[0].payload.get("message") or "")
    # 写成「若…则…」情景推演即通过
    ok = ("T+1看多(把握40%)，时间窗 T+1；若放量站上 3300 则转强，"
          "否则维持震荡；动作建议轻仓观望。")
    effs2 = _on_pre_deliver({"message": ok})
    assert not any(e.kind == "block" for e in effs2)


def test_revalidate_skips_metrics():
    effs = _on_pre_deliver({"message": _PARTIAL, "revalidate": True})
    assert [e.kind for e in effs] == ["block"], "复验轮只回答还命中吗"