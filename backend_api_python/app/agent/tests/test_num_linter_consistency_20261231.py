# -*- coding: utf-8 -*-
"""num_linter 散文↔表格一致性：名次列/日期片段误报修复（2026-12-31）。

实测误报：表格首列是 rank（1/2/…/20），散文里日期 `2026-12-30` 被拆成
标签「12」+ 数值「-30」⇒ 判「散文 -30.0 ≠ 表格 [300686.0, 41.2, 12.83]」。
修法：① 名次列（纯 1~3 位数字）不当标签；② 匹配前剥掉日期 token；
③ 标签两侧加数字/小数点边界，防 "12" 命中 "12.83"。
"""
from __future__ import annotations

from app.agent.cards.num_linter.module import lint_consistency

_RANK_TABLE = (
    "| rank | 代码 | 概率 | 收盘价 |\n"
    "|---|---|---|---|\n"
    "| 11 | 600376 | 43.5% | 2.36 |\n"
    "| 12 | 300686 | 41.2% | 12.83 |\n"
    "\n"
    "**数据日**：as_of=2026-12-30（最近已收盘日）；模型 data_last=2026-11-20。\n"
    "最近 3 个交易日（12-28 ~ 12-30）市场情境帧：regime=down。\n"
    "现在是 2026-12-31 14:25（盘中），已回落到 12-30 收盘数据。\n"
)


def test_rank_table_and_dates_are_not_flagged():
    assert lint_consistency(_RANK_TABLE) == []


def test_real_mismatch_still_flagged():
    text = (
        "| 代码 | 概率 |\n"
        "|---|---|\n"
        "| 600519 | 43.5% |\n"
        "\n"
        "600519 为 88.8%，建议关注。\n"
    )
    issues = lint_consistency(text)
    assert len(issues) == 1
    assert issues[0]["label"] == "600519"
    assert issues[0]["prose"] == 88.8


def test_label_not_matched_inside_decimal_number():
    # 标签 "12" 不得命中 "12.83" 这种小数
    text = (
        "| 12 | 300686 | 41.2% |\n"
        "|---|---|---|\n"
        "\n"
        "收盘价 12.83 元，概率 41.2%。\n"
    )
    assert lint_consistency(text) == []
