# -*- coding: utf-8 -*-
"""证据摘要对「单行 JSON 工具输出」的修复回归（2026-12-26）。

实测 22:31 证据审查 hold（理由「calibrated 概率基线证据链不完整（<2条可验证来源）」）：
四条工具输出全是一整行 JSON（单行 2KB~17KB），旧 `_evidence_digest` 按行选 + 每行
截 240 字 ⇒ 每条证据只剩 JSON 开头 240 字，后段数值（5 日/20 日资金、技术因子）
全看不到。修复：单行 JSON 先摊成「键路径=值」再按数值行选；块头带工具名。
"""
from __future__ import annotations

import json

from app.agent.qd_grounding import (
    _evidence_digest, _json_leaf_lines)


def test_json_leaf_lines_flatten_single_line_json():
    obj = {"count": 1,
           "data": {"300346": {"technical": {"score": 50, "signal": "空头排列"},
                               "flow": {"recent_5d_main_net": 614484904.57}}}}
    s = json.dumps(obj, ensure_ascii=False)          # 单行 JSON
    ls = _json_leaf_lines(s)
    assert any("recent_5d_main_net=614484904.57" in x for x in ls)
    assert any("score=50" in x for x in ls)
    assert any("signal=空头排列" in x for x in ls)


def test_digest_reaches_late_numbers_in_single_line_json():
    obj = {"pad": "x" * 600, "flow": {"recent_5d_main_net": 614484904.57}}
    s = json.dumps(obj, ensure_ascii=False)
    assert "\n" not in s and len(s) > 400
    d = _evidence_digest([s], budget=2000)
    assert "614484904.57" in d, "单行 JSON 后段数值必须进摘要（旧逻辑只剩前 240 字）"


def test_digest_puts_tool_name_in_block_header():
    part = ("[tool:stock_daily_analysis]\n"
            + json.dumps({"pad": "x" * 600, "score": 50}))
    d = _evidence_digest([part], budget=500)
    assert "证据1·stock_daily_analysis" in d
    assert "score=50" in d


def test_digest_plain_text_fallback_unchanged():
    d = _evidence_digest(["第一行 123\n第二行 456\n第三行 789"], budget=900)
    assert "123" in d and "456" in d and "789" in d
    assert "第一行" in d


def test_non_json_single_line_not_crashed():
    s = "x" * 800
    d = _evidence_digest([s], budget=600)
    assert "x" in d