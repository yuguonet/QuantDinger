# -*- coding: utf-8 -*-
"""finance 域取数适配器（pack 层，方案 P2-5a 落地 2026-12-15）。

**平移契约**：由 `chain/adapters.py` 原地迁来（取数逻辑一字不改）——
evaluator._get_actual_return 与 kline_feed.daily_bars 的 CNStockDataSource 直连
收口于此；universe_stats._years_tables 的 kline_1D_%d 表名同理。
`PACK_BINDINGS["finance"]["adapter"]` 声明本类；consumers 经 `chain/adapter.py`
的 `domain_adapter()`（组合根）取用。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ...log import logger


class FinanceAdapter:
    """A 股（T+N 验证链）取数适配器。"""

    def get_daily_bars(self, code: str, n: int = 30) -> List[Dict[str, Any]]:
        """个股日 K 线（平移自 evaluator._get_actual_return :137-165 +
        kline_feed.daily_bars :92-93，同一数据源同一调用口径）。

        CNStockDataSource().get_kline(code, "1D", n)——直连收口点；两个消费方
        改走本方法（行为冻结）。
        """
        try:
            from app.data_sources.cn_stock import CNStockDataSource
            raw = CNStockDataSource().get_kline(code, "1D", int(n or 30))
            return list(raw or [])
        except Exception as e:
            logger.debug("[FinanceAdapter] 取个股日 K 线失败(fail-open): %s",
                        type(e).__name__)
            return []

    def kline_1d_tables(self, y0: int, y1: int) -> List[str]:
        """T+N 验证库年度表名（平移自 universe_stats._years_tables :49）。

        kline_1D_%d 是 A 股表名判据（按年分表）。
        """
        return ["kline_1D_%d" % y for y in sorted({int(y0), int(y1)})]
