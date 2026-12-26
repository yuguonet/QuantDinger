# -*- coding: utf-8 -*-
"""finance 域分类学（DomainSpec）。

只放纯数据/正则，禁止 import 核心图（nodes/task_agent/tracing）——会成环。
工具注册仍在 tools/finance/*.py；本文件只回答「金融域如何被识别/归类」。
"""
from __future__ import annotations

import re

from ...domain_registry import DomainSpec

# verb → noun（追溯链名 domain+verb+noun 的缺省补齐）
_VERB_NOUNS = {
    "screen": "stock",
    "analysis": "stock",
    "compare": "stock",
    "query": "stock",
    "code": "strategy",
    "explain": "indicator",
}

# 行情/交易语境词（出现才考虑交易日口径与语义异常；纯闲聊不搅）
# 与 resolvers/time.py 历史口径保持一致，勿擅自增删（差一词就可能给错日期）
_MARKET_WORDS = re.compile(
    r"行情|开盘|收盘|涨停|跌停|大盘|指数|个股|股票|资金|龙虎榜|板块|题材|"
    r"买入|卖出|建仓|减仓|仓位|止损|止盈|K线|均线|MACD|RSI|KDJ|涨跌|做多|做空|看多|看空|"
    r"涨幅|跌幅|振幅|换手|成交|量比|市盈率|市值|涨速|跌速|封板|炸板|打板"
)

# ★ `_DATA_DOMAINS` / `_LIST_PRODUCERS` / `_LIST_CONSUMERS` /
#   `_INTENT_VERBS` 四个常量与 `primary=True` 已删除。
#   它们只喂给 `domain_registry` 那 6 个零消费方函数，
#   本次随函数一并删除；对应的 DomainSpec 字段也已移除（见其头注）。
# ⚠️ 关于那份被删的 `_DATA_DOMAINS`（**为什么不能再照它复原**）：
#   它是`数据域表`的**第二份**，与活的那份
#     `app/agent/plan/domain_state.py::DATA_DOMAIN_TOOLS` 早已分叉：
#     这里是 realtime_quote / fund_flow / financials / dragon_tiger / hot_rank /
#     limit_pool / intel_news / market_overview，活的那份是 quote / fundflow /
#     trend / chip / volume / market / dragon / strategy / intel / capital /
#     knowledge —— 同一件事两套拼法，正是"同一决策两个事实源"。
#   它引用的工具名里 `index_daily`、`day_series` **已下线**（实测
#     注册表 53 个工具里没有这两个）；若照抄会把失效名带回活链路。
#   现在的域表纯由注册表派生（工具名只住 `tools/<域>/` 自己的文件里），
#   单源守卫见 `tests/test_v6_domain_taxonomy_20261014.py`。
SPEC = DomainSpec(
    name="finance",
    trading_calendar=True,
    verb_nouns=_VERB_NOUNS,
    word_pattern=_MARKET_WORDS,
)
