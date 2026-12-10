# -*- coding: utf-8 -*-
"""_time_hooks — 框架通用时间工具（交易日历/桶函数），非领域词。

【定位】域拔插化 §3.1：时间口径的**函数实现**住这里（框架层），口径参数
（horizon_model/calendar/term_map…）住卡片 `TimeProfile`。卡片以**对象引用**
挂载本模块函数（`bucket=_time_hooks.trading_day_bucket`），不做字符串间接。

【trading_day_bucket】交易日差 k → 最近档位。判据是「最近档」而不是「上限」：
k=2（T+2）落 T+3 而不是 T+1（与规则通道 `_bucket` 历史行为逐字一致，
2026-12-09 自 claim_extract_llm 迁入，行为不变）。阈值为相邻档位的中点取整
（1/3/7/15 对应 T+1/T+3/T+5/T+10/T+20 五档），改档位集合时须同步复核。
"""
from __future__ import annotations

__all__ = ["trading_day_bucket"]


def trading_day_bucket(k: int) -> str:
    """交易日差 → 最近档位（k=0 即当日判断，按最小档 T+1 结算）。

    Args:
        k: 与生成日相隔的交易日数（0=当日）。

    Returns:
        档位标签（T+1 / T+3 / T+5 / T+10 / T+20）。
    """
    if k <= 1:
        return "T+1"
    if k <= 3:
        return "T+3"
    if k <= 7:
        return "T+5"
    if k <= 15:
        return "T+10"
    return "T+20"
