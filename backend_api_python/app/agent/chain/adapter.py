# -*- coding: utf-8 -*-
"""chain 领域适配器（方案 P2-5a，2026-12-15）——T+N 取数的领域取数面。

**pack 落地定档**：FinanceAdapter 已迁 domain_packs/finance/adapter.py（pack 层五件
全落）；本文件只留 DomainAdapter 协议 + `finance_adapter()` 单例入口——协议面住
chain/ 不动，消费方（evaluator/kline_feed/universe_stats）import 路径不变。

协议（最小接口，只收 P2-5a 三件的真实需求）：
  · get_daily_bars(code, n)      —— 个股日 K 线（evaluator._get_actual_return /
                                    kline_feed.daily_bars 平移；CNStockDataSource 直连收口）
  · kline_1d_tables(y0, y1)     —— T+N 验证库的年度表名（universe_stats 平移；
                                    kline_1D_%d 是 A 股表名判据）
trading_calendar / watchlist.predict（冻结基线）**不进 adapter**——共享基建
（A 股日历 10+ 处消费）与基线红线 R2 非领域适配器面。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


class DomainAdapter:
    """领域适配器协议（T+N 取数面）。"""

    def get_daily_bars(self, code: str, n: int = 30) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def kline_1d_tables(self, y0: int, y1: int) -> List[str]:
        raise NotImplementedError


_FINANCE: Optional[DomainAdapter] = None


def finance_adapter() -> DomainAdapter:
    """finance 适配器单例（惰性构造）。

    P2-5 pack 落地（2026-12-15）：实现迁 domain_packs/finance/adapter.py
    （pack = profile 的 glue 面）；协议面住 chain/adapter.py 不迁。
    """
    global _FINANCE
    if _FINANCE is None:
        from ..domain_packs.finance.adapter import FinanceAdapter
        _FINANCE = FinanceAdapter()
    return _FINANCE
