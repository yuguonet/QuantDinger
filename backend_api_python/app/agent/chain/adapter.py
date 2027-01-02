# -*- coding: utf-8 -*-
"""chain 领域适配器协议（B3 修复 2026-12-26）——T+N 取数的领域取数面。

**组合根唯一装配**：本文件只留 `DomainAdapter` 协议 + `domain_adapter()` 取入口；
适配器实现由 `domain_packs/wiring.py` 的 `PACK_BINDINGS[域]["adapter"]` 声明
（当前仅 finance 声明）——框架不再直连具体 pack、不写域名。

消费方（evaluator / kline_feed / universe_stats）统一 `domain_adapter()`
（缺省 ⇒ 遍历组合根声明序取首个可用 adapter；也可显式传 domain）。

协议（最小接口，只收 P2-5a 三件的真实需求）：
  · get_daily_bars(code, n)      —— 个股日 K 线
  · kline_1d_tables(y0, y1)     —— T+N 验证库的年度表名
trading_calendar / watchlist.predict（冻结基线）**不进 adapter**——共享基建
（A 股日历 10+ 处消费）与基线红线 R2 非领域适配器面。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class DomainAdapter:
    """领域适配器协议（T+N 取数面）。"""

    def get_daily_bars(self, code: str, n: int = 30,
                       adjust: str = "") -> List[Dict[str, Any]]:
        """日 K 线。adjust=""（默认，兼容旧调用）= 适配器自身口径；
        adjust="none" = 不复权（回评链路用，与 universe_stats 裸 close 基准对齐）。"""
        raise NotImplementedError

    def kline_1d_tables(self, y0: int, y1: int) -> List[str]:
        raise NotImplementedError


#: 域 → adapter 实例缓存（None 也缓存：缺席语义 = 该域无内建 adapter）
_ADAPTERS: Dict[str, Optional[DomainAdapter]] = {}


def _resolve_adapter(domain: str) -> Optional[DomainAdapter]:
    try:
        from ..domain_packs import wiring as _wiring
        cls = _wiring.resolve(domain, "adapter")
    except Exception as e:                       # noqa: BLE001 —— 组合根缺失/解析失败 = 缺席
        logger.debug("[adapter] 域 %s 适配器声明解析失败: %s: %s",
                     domain, type(e).__name__, e)
        return None
    if cls is None:
        return None
    try:
        return cls() if isinstance(cls, type) else cls
    except Exception as e:                       # noqa: BLE001 —— 构造失败不阻断调用方 fail-open
        logger.debug("[adapter] 域 %s 适配器构造失败: %s: %s",
                     domain, type(e).__name__, e)
        return None


def domain_adapter(domain: Optional[str] = None) -> Optional[DomainAdapter]:
    """取域适配器。

    - 显式 `domain`：按名取该域声明（缺席返回 None）；
    - 缺省：按 `PACK_BINDINGS` 声明序取**首个**可用的 adapter（当前只有 finance，
      等价旧 `finance_adapter()`；多域并存时调用方应显式传 domain）。
    """
    if domain:
        key = str(domain).strip()
        if not key:
            return None
        if key not in _ADAPTERS:
            _ADAPTERS[key] = _resolve_adapter(key)
        return _ADAPTERS[key]
    try:
        from ..domain_packs import wiring as _wiring
        for d in _wiring.PACK_BINDINGS:
            key = str(d).strip()
            if not key:
                continue
            if key not in _ADAPTERS:
                _ADAPTERS[key] = _resolve_adapter(key)
            if _ADAPTERS[key] is not None:
                return _ADAPTERS[key]
    except Exception as e:                       # noqa: BLE001
        logger.debug("[adapter] 组合根不可用: %s: %s", type(e).__name__, e)
    return None