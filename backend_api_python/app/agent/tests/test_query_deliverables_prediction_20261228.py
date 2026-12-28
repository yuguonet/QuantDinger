# -*- coding: utf-8 -*-
"""预测型问句 → 交付物抽取回归（P0-5 阶段 1，2026-12-28）。

分工：本模块（finance 拔插点）管「有没有预测」，`cards/prediction` 管「预测全不全」。
交付物必须自带数字锚才参与 `delivery_verdicts` 检查（判据见 utils/delivery_coverage）。
"""
from __future__ import annotations

from app.agent.domain_packs.finance.query_deliverables import (extract_deliverables,
                                                              soft_notes)
from app.agent.utils.delivery_coverage import delivery_verdicts


def test_prediction_question_with_horizon_word():
    dels = extract_deliverables("明天大盘怎么看")
    assert "明天走势(1日)" in dels


def test_prediction_question_without_horizon_word():
    dels = extract_deliverables("该不该买 600519")
    assert "方向判断(T+1)" in dels


def test_plain_analysis_is_unchanged():
    assert extract_deliverables("分析600519") == []


def test_count_and_multi_intent_still_work():
    dels = extract_deliverables("对比 600519 和 000001 哪个好")
    assert "2 只股票" in dels


def test_forecast_deliverable_participates_in_verdicts():
    d = ["明天走势(1日)"]
    ok = delivery_verdicts("明天走势偏多，关注 3200 支撑，跌破则转弱。", d)
    assert ok and ok[0]["verdict"] == "covered"
    miss = delivery_verdicts("今日主力净流入 3.2 亿，换手 2.1%。", d)
    assert miss and miss[0]["verdict"] == "missing", "没有前瞻判断 ⇒ 未覆盖（触发回炉）"


# ── P0-3（2026-12-28）：清单型问句 ⇒ "N 条要点"（条目计数口径）──────────────

def test_list_question_extracts_items_deliverable():
    assert extract_deliverables("给我三条理由") == ["3 条要点"]
    assert extract_deliverables("列出 2 个风险点") == ["2 条要点"]
    assert extract_deliverables("这只票的逻辑有哪些") == [], "泛问句不抽取（防误拦）"


def test_list_deliverable_judged_by_items_not_codes():
    """条目型按编号/序数条目判定——不是"要 N 只股票"（否则恒 missing 误回炉）。"""
    d = extract_deliverables("给我三条理由")
    ok = delivery_verdicts("1. 量能萎缩\n2. 主力流出\n3. 支撑失守", d)
    assert ok and ok[0]["kind"] == "items" and ok[0]["verdict"] == "covered"
    miss = delivery_verdicts("量能萎缩，主力流出。", d)
    assert miss and miss[0]["verdict"] == "missing"


# ── ⑥ 对比型中文名 = 软提醒（只提醒不拦，P0-3）────────────────────────────

def test_compare_names_yields_soft_note():
    notes = soft_notes("对比茅台和五粮液哪个好")
    assert len(notes) == 1
    assert "茅台" in notes[0] and "五粮液" in notes[0]


def test_compare_with_codes_has_no_note():
    """两侧都是代码 ⇒ 计数型（2 只股票）已强制核对，再提醒是噪音。"""
    assert soft_notes("对比 600519 和 000001 哪个好") == []


def test_compare_pseudo_operands_have_no_note():
    assert soft_notes("对比今天和明天的量能") == []


def test_soft_note_never_enters_deliverables():
    """软提醒不进 deliverables ⇒ 不参与 uncovered / 不触发回炉。"""
    q = "对比茅台和五粮液哪个好"
    assert extract_deliverables(q) == []
    assert delivery_verdicts("茅台偏强，五粮液偏弱。", []) == []


def test_wiring_soft_notes_gate_by_domain():
    from app.agent.domain_packs import wiring
    q = "对比茅台和五粮液哪个好"
    assert wiring.soft_notes("finance", q) == soft_notes(q)
    assert wiring.soft_notes("no_such_domain", q) == []