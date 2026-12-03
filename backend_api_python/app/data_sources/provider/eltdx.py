# -*- coding: utf-8 -*-
"""provider / eltdx —— 个股域通达信源（eltdx Rust 驱动），承接原 mootdx 顺位。

定位：单源 I/O + 契约换算；不重试 / 不熔断 / 不缓存（由 dispatch / coordinator 负责）。
取数：K 线走 cli.bars.get，实时行情走 cli.quotes.get_depth（原生多股批量）。

口径（2026-12-02 实测，见 tmp/probe_eltdx_provider_capability_20261202.out）:
  - K 线 volume 取 volume_wire_value=股，与 kline_1m 库表一致；
    bar_time 默认 'start' 标签 09:31..15:00，与库内逐根一致。
  - 行情 total_hand=手 ⇒ volume ×100 转股（与 tencent/sina 个股行情契约一致）。
  - 名称：eltdx 报价无 name，本源不补；前端展示取自 watchlist 表自身字段，
    避免代码表全量拉取（5s+）击穿协调层 8s 硬超时。

易错点:
  - 裸码 000001 在 eltdx 是深市平安银行；个股一律经 stock_code() 补前缀。
  - 1W 等低频周期虽支持，但 count 受 TDX 800 根上限约束（与 mootdx 旧实现同）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.utils.eltdx_common import (
    bar_rows,
    depth_batch_size,
    new_client,
    shares_from_hand,
    stock_code,
)
from app.data_sources.provider import register
from app.utils.logger import get_logger

logger = get_logger(__name__)

_PERIOD = {
    "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1H": "1h", "1D": "day", "1W": "week",
}


def _fetch_kline(code: str, timeframe: str = "1D", count: int = 250,
                 timeout: int = 10, start_date: str = "", end_date: str = "",
                 **kwargs) -> Dict[str, Any]:
    """个股 K 线。volume=股；空结果返回 {} 让上层换源。"""
    period = _PERIOD.get(timeframe)
    if period is None:
        return {}
    full, _ = stock_code(code)
    try:
        with new_client() as cli:
            page = cli.bars.get(full, period=period, start=0, count=max(1, min(int(count), 800)))
        rows = bar_rows(page)
        if not rows:
            return {}
        rows = rows[-int(count):]
        return {"bars": rows, "count": len(rows)}
    except Exception as e:
        logger.warning("[eltdx] kline %s/%s 失败: %s", code, timeframe, e)
        return {}


def _quote_rows(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """原生批量五档行情 → {code: quote}。

    ★ 原生 0x0547 单次硬上限 100 码（实测 101 抛 codes contains too many items），
    协调层按 500 只一批下发 ⇒ 必须在此分片，不修改全局 _BATCH_GROUP_SIZE
    （tencent 等源走单 HTTP 多股，依赖 500 分组减少请求数）。
    片内失败只丢该片，其余片照常返回，由协调层把缺失码放回重试池。

    ★ 不查名称：codes 表全量需 5s+（实测 sh 2.23s + sz 2.68s），叠加建连 1.5s
    超过协调层 8s 硬上限 ⇒ 整批超时返回空（自选股无行情）。前端名称取自
    watchlist 表自身字段，行情链路不承担名称补齐。
    字段同时提供 last/change/changePercent（个股行情契约）与 price/last_close
    （eltdx 原生口径），保证 /watchlist/prices 与各消费方都能取到值。
    """
    from eltdx import to_jsonable

    fulls = [stock_code(c)[0] for c in codes]
    size = depth_batch_size()
    records: List[Dict[str, Any]] = []
    with new_client() as cli:
        for i in range(0, len(fulls), size):
            part = fulls[i:i + size]
            try:
                data = to_jsonable(cli.quotes.get_depth(part)) or {}
                records.extend(data.get("records") or [])
            except Exception as e:
                logger.warning("[eltdx] batch_quote 分片 %d-%d 失败: %s", i, i + len(part), e)
    out: Dict[str, Dict[str, Any]] = {}
    by_code = {str(r.get("code") or ""): r for r in records}
    for code, full in zip(codes, fulls):
        r = by_code.get(full[2:]) or by_code.get(full)
        if not r:
            continue
        price = float(r.get("last_price") or 0)
        last = float(r.get("last_close_price") or r.get("pre_close_price") or 0)
        change = round(price - last, 4) if price and last else 0.0
        pct = round(change / last * 100, 4) if change and last else 0.0
        out[code] = {
            "code": code,
            "symbol": code,
            "price": price,
            "last": price,
            "last_close": last,
            "previousClose": last,
            "change": change,
            "changePercent": pct,
            "open": float(r.get("open_price") or 0),
            "high": float(r.get("high_price") or 0),
            "low": float(r.get("low_price") or 0),
            "volume": shares_from_hand(r.get("total_hand")),
            "amount": float(r.get("amount") or 0),
        }
    return out


def _fetch_quote(code: str, timeout: int = 8, **kwargs) -> Optional[Dict[str, Any]]:
    try:
        return _quote_rows([code]).get(code)
    except Exception as e:
        logger.warning("[eltdx] quote %s 失败: %s", code, e)
        return None


@register
class EltdxDataSource:
    """个股域 eltdx 源（kline + quote + batch_quote）。

    顺位沿用原 mootdx（priority=5）——mootdx 自 2026-10-28 起数据面已断、长期空转，
    本类是其能力等价替换（不是新增候选，链路长度不变）。
    """

    name = "eltdx"
    priority = 5
    max_concurrency = 4
    min_interval = 0.0
    jitter_min = 0.0
    jitter_max = 0.0

    capabilities = {
        "kline": True,
        "kline_priority": 5,
        "kline_tf": {"1m", "5m", "15m", "30m", "1H", "1D", "1W"},
        "quote": True,
        "quote_priority": 5,
        "batch_quote": True,
        # 0x0547 五档盘中实测 4~9s，高于协调层单批 8s 硬上限；置后让
        # tencent/sina 快源先答，避免自选股单批（不足 500 只）被慢源拖到超时。
        # 能力不摘除：全市场 5594 只分批并行时本源仍承接约 2/5 流量。
        "batch_quote_priority": 35,
        "hk": False,
        "markets": {"CNStock"},
    }

    def prepare(self) -> bool:
        try:
            import eltdx  # noqa: F401
            return True
        except ImportError:
            logger.warning("[eltdx] SDK 未安装，跳过本源（pip install eltdx）")
            return False

    def fetch_kline(self, code: str, timeframe: str = "1D", count: int = 250,
                    timeout: int = 10, start_date: str = "", end_date: str = "",
                    **kwargs) -> Dict[str, Any]:
        return _fetch_kline(code, timeframe, count, timeout, start_date, end_date)

    def fetch_ticker(self, code: str, timeout: int = 8, **kwargs) -> Optional[Dict[str, Any]]:
        return _fetch_quote(code, timeout)

    def fetch_batch_quotes(self, codes: List[str], timeout: int = 10,
                           **kwargs) -> Dict[str, Dict[str, Any]]:
        try:
            return _quote_rows(list(codes))
        except Exception as e:
            logger.warning("[eltdx] batch_quote 失败: %s", e)
            return {}
