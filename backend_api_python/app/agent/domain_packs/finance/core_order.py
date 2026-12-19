# -*- coding: utf-8 -*-
"""finance 域核心工具子集排序 + 单标的十维代表表（pack 层，2026-12-19 A3/A5 迁入）。

**平移契约**：由 `plan/tool_plan.py` 的 `_core_order` / `_SINGLE_STOCK_DIM_TOOLS`
原地迁来（排序规则与表内容一字不改）——框架只留"经组合根取域声明、空表回退"
的薄壳，域知识（A 股工具名）不再住框架层。

【为什么在这里】十维 → 代表工具的聚合规则是**领域知识**（哪个工具覆盖哪个取数
维度），换域必然不同；住 framework 会让"换域=改框架"（A 类域分支）。

【易错点】
  · 表内工具改名后本表需人工同步（docstring 自述 `dimension:` 是主路径，本表是
    装配不全时的回退——见 `plan/tool_plan.single_target_default_tools`）；
  · `order()` 只重排传入候选，不新增/删除候选（框架侧的"可用面"校验在调用方）。
"""
from __future__ import annotations

from typing import Dict, List, Sequence

# 单股任务书十维 → 显式代表工具表（P0-3，2026-12-13；2026-12-19 迁入 pack）。
# 出处 = 单股分析技能任务书的取数维度：行情/K线/技术面/资金流/估值/筹码/量能/
# 龙虎/情报/资本面。`chip` 与 `tech` 同工具（自动去重）；量能无专属工具不登记。
SINGLE_STOCK_DIM_TOOLS: Dict[str, str] = {
    "quote": "get_realtime_quote",       # 行情
    "kline": "get_kline",               # K线（原 agent_get_kline 已并入 get_kline）
    "tech": "stock_daily_analysis",      # 技术面（原 technical_analysis 并入日线族六份）
    "fund": "get_fund_flow",             # 资金流
    "chip": "stock_daily_analysis",      # 筹码（日线族六份之一，与 tech 同工具、自动去重）
    "val": "stock_profile",              # 估值/基本面（原 batch_valuation_compare 并入个股档案）
    "lhb": "stock_rank",                 # 龙虎/榜单（view=dragon_tiger）
    "intel": "search_intel",             # 情报
    "capital": "get_lockup_expiry",      # 资本面（解禁；补足 8 个代表工具）
}


def order(cands: Sequence[str]) -> List[str]:
    """域内核心子集排序：**十维代表工具优先**，其余按注册表序。

    【为什么不能直接用注册表序】`data_domain_tools` 的派生序是字典序——finance
    域首个是 `agent_backtest_strategy`、兜底补出来的前 4 个全是回测工具，对
    "空手补面/补位"毫无语义。十维代表表才是个股/行情任务的真实取数入口
    （行情/K线/技术面/资金流…），故排前。
    """
    cands = list(cands)
    cset = set(cands)
    first = [t for t in SINGLE_STOCK_DIM_TOOLS.values() if t in cset]
    if not first:
        return cands
    return list(dict.fromkeys(first)) + [t for t in cands if t not in set(first)]