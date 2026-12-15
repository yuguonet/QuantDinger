# -*- coding: utf-8 -*-
"""finance 域结构化抽取器（pack 层，方案 P2-1 落地，2026-12-15）。

**平移契约**：`trace_collector.py` 的 A 股词表（方向/强判断词/代码键名/代码正则/
锚定词）+ 两个抽取函数（`_extract_stock_code_from_query` / 方向抽取辅助）原地迁来
——抽取逻辑一字不改（否定检测/句读截断/结论段优先是 2026-10-01 深度修复史，
全平移）。trace_collector 改指本模块（行为冻结）。
"""
from __future__ import annotations

import re
from typing import Any, List, Optional

from ...log import logger

# ── 标的代码识别 ──────────────────────────────────────────────
# 工具入参里可能承载股票代码的键名（按命中概率排序）。
_STOCK_CODE_KEYS = (
    "stock_code", "stockcode", "stock", "symbol", "code", "codes",
    "stock_codes", "symbols", "ts_code", "secid", "security", "ticker",
    "stock_list", "symbol_list",
)
# A 股代码：6 位数字。首位白名单排除掉日期/金额/百分比等纯数字噪音
# （0=深主板/中小, 3=创业板, 6=沪主板, 8=北交所, 4/9=科创/转板等）。
# 要求左右不为数字/小数点，避免从 "1234567.89" 里截出假代码。
_CODE_RE = re.compile(r"(?<![0-9.])([036894][0-9]{5})(?![0-9])")
# 代码前后的锚定词：说明这个 6 位数字**确实是标的**而不是金额/日期/编号。
# 除"股票/代码"等显式词外，也收常见任务动词（分析/走势/行情…）——
# 实测 "请分析一下603466当前的走势" 的锚定词在代码**之前**，只认显式词会漏。
_CODE_ANCHOR_RE = re.compile(
    r"(股票|个股|代码|标的|证券|stock|symbol|code|分析|走势|行情|资金|技术|"
    r"止损|买入|卖出|预测|看看|查一?下?|帮我)", re.I)

# ── 方向抽取词表 ──────────────────────────────────────────────
_BEAR_WORDS = ("看空", "偏空", "看跌", "做空", "走弱", "空头", "偏弱", "下行",
               "卖出", "减持", "离场", "回避", "谨慎", "bearish", "sell", "跌破")
_BULL_WORDS = ("看多", "偏多", "看涨", "做多", "走强", "多头", "偏强", "上行",
               "买入", "增持", "建仓", "加仓", "bullish", "buy", "突破")
# 强判断词：出现即代表模型**下了结论**，优先级高于计分。
_STRONG_BEAR = ("看空", "偏空", "看跌", "做空", "bearish")
_STRONG_BULL = ("看多", "偏多", "看涨", "做多", "bullish")


def extract_stock_code_from_query(query: str) -> str:
    """从用户问题里兜底提取股票代码（平移自 trace_collector，字节级等价）。

    降噪：命中多个时要求代码**前后 16 字内**有锚定词；只命中唯一一个则直接采信。
    """
    if not query:
        return ""
    hits = list(_CODE_RE.finditer(str(query)))
    if not hits:
        return ""
    if len(hits) == 1:
        return hits[0].group(1)
    for m in hits:
        seg = query[max(0, m.start() - 16): m.end() + 16]
        if _CODE_ANCHOR_RE.search(seg):
            return m.group(1)
    return ""


__all__ = [
    "_STOCK_CODE_KEYS", "_CODE_RE", "_CODE_ANCHOR_RE",
    "_BEAR_WORDS", "_BULL_WORDS", "_STRONG_BEAR", "_STRONG_BULL",
    "extract_stock_code_from_query",
]
