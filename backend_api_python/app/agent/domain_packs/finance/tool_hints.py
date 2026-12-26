# -*- coding: utf-8 -*-
"""finance 域「工具契约提示」——工具名 → 一句话契约（2026-12-26，B 类下沉）。

【为什么有它】`prompts/finance_discipline.md` 里原先常驻的几条「取证/口径」纪律，
本质是**某个工具返回字段的使用契约**（approx/qfq/time 标记怎么引用、分位从哪来）。
把它们常驻成散文 = 每轮都花 token 提醒"可能用不到的规则"。

改为：只有**真调过该工具**之后，由框架注入一次（每轮每工具至多一次）。
框架侧只经 `domain_packs/wiring.tool_hint()` 查表，不认识任何工具名或域名。

【写法约定】每条 ≤ 80 字、只写"看到什么字段该怎么写结论"，不写背景不写方法论。
字段名取自工具真实返回（改工具返回时同步改这里，属同一份域知识）。
"""
from __future__ import annotations

__all__ = ["TOOL_HINTS"]

TOOL_HINTS = {
    # 量纲/口径由返回字段决定：approx / adj / time 是本域三个"必须原样标注"的标记
    "get_kline": "返回 adj 字段=实际复权口径(默认 qfq)：支撑/回撤按该序列算，结论标「前复权」，勿与原始价混标。",
    "get_realtime_quote": "返回带 time = 盘中快照、非收盘价；收盘结论只能用日线收盘序列。",
    # 无 adj 参数的日线族：底层 CNStockDataSource.get_kline 内部已 unadj→qfq（前复权），
    # 返回体**不带 adj 字段**——不写这条，模型会把它当"原始价"或误以为可混比。
    "stock_daily_analysis": "返回无 adj 字段：日线固定为前复权(qfq)；引用收盘/均线须标「前复权」，勿与原始价混比。",
    "screen_pool": "daily 事实全部前复权(kline_adj=qfq)：阈值/名次/形态均基于该口径，勿与原始价混比。",
    "market_flow_daily": "approx=true ⇒ 方向近似非真实主力，结论只能写「方向性资金倾向」。",
    "market_flow_realtime": "approx=true ⇒ 方向近似非真实主力；资金性质(出逃/切换/强弱)以本域 rotation/guide 判据为准，不自拟阈值。",
    "stock_flow_daily": "金额量纲按字段名：main_net=元、net_yi=亿，换错一位=结论差 10 倍。",
    "stock_flow_realtime": "approx=true ⇒ 只能写方向性倾向；实时资金不是收盘口径，勿当全天净额。",
    "screen_candidates": "分位/名次只能用本工具返回的 rank/percentile 字段；未返回则不得写具体名次数字。",
}