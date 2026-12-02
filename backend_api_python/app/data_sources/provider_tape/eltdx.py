# -*- coding: utf-8 -*-
"""provider_tape / eltdx —— 五档盘口 + 当日/历史分笔（eltdx Rust 驱动）。

定位：只做单次 I/O + 契约换算；不重试 / 不熔断 / 不缓存（dispatch 负责）。
盘口走 cli.quotes.get_depth；分笔走 cli.trades.today / history（原生多页）。

口径（2026-12-02 实测，见 tmp/probe_eltdx_provider_fields_20261202.out）:
  - 盘口 total_hand=手 ⇒ volume ×100 转股；buy_levels/sell_levels 各 5 档，
    vol 保持上游原值（手），与 tencent/sina 的 bid/ask 形状一致。
  - 分笔 volume 原始单位为手 ⇒ 输出 vol ×100 转股（与 tencent 分笔契约一致），
    amount = price × 股数（元）；side(buy/sell/neutral/status_N) → '0'/'1'/'2'。
  - status_N（如盘后固定价格 status_5）无主动买卖语义，归中性，不臆造方向。
  - 当日分笔 trading_date 实测为 None，目标日取 trading_calendar.current_data_day()；
    历史分笔优先用 tick.trade_datetime，缺失时用入参 date 补前缀。

易错点:
  - 裸码 000001 在 eltdx 是深市平安银行，个股一律经 stock_code() 补前缀。
  - 分笔只保留真实成交语义；status=8 竞价快照不解释为成交量（见 eltdx FIELD_REFERENCE）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.utils.eltdx_common import (
    new_client,
    shares_from_hand,
    stock_code,
    tick_direction,
)
from app.data_sources.provider_tape import register
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _quote(code: str) -> Optional[Dict[str, Any]]:
    from eltdx import to_jsonable

    full, symbol = stock_code(code)
    with new_client() as cli:
        data = to_jsonable(cli.quotes.get_depth([full])) or {}
    records = data.get("records") or []
    r = records[0] if records else None
    if not r:
        return None
    price = float(r.get("last_price") or 0)
    last = float(r.get("last_close_price") or r.get("pre_close_price") or 0)
    bid, ask = {}, {}
    for i, lv in enumerate(r.get("buy_levels") or []):
        if i >= 5:
            break
        bid["bid%d" % (i + 1)] = {
            "price": float(lv.get("price") or 0),
            "vol": float(lv.get("volume") or 0),
        }
    for i, lv in enumerate(r.get("sell_levels") or []):
        if i >= 5:
            break
        ask["ask%d" % (i + 1)] = {
            "price": float(lv.get("price") or 0),
            "vol": float(lv.get("volume") or 0),
        }
    return {
        "code": symbol,
        "name": "",
        "price": price,
        "open": float(r.get("open_price") or 0),
        "high": float(r.get("high_price") or 0),
        "low": float(r.get("low_price") or 0),
        "last_close": last,
        "change": round(price - last, 4),
        "change_percent": round((price - last) / last * 100, 4) if last else 0,
        "volume": shares_from_hand(r.get("total_hand")),
        "amount": float(r.get("amount") or 0),
        "bid": bid,
        "ask": ask,
        "source": "eltdx",
    }


def _tick_rows(code: str, date: str, limit: int, history: bool) -> List[Dict[str, Any]]:
    from eltdx import to_jsonable

    full, _ = stock_code(code)
    n = max(1, min(int(limit), 1800))
    with new_client() as cli:
        if history:
            page = to_jsonable(cli.trades.history(full, date, count=n))
        else:
            page = to_jsonable(cli.trades.today(full, count=n))
    ticks = (page or {}).get("ticks") or []
    if not history and not date:
        from app.utils.trading_calendar import current_data_day
        date = current_data_day()
    out = []
    for t in ticks:
        if str(t.get("event_kind") or "") == "auction_snapshot":
            continue
        shares = shares_from_hand(t.get("volume"))
        label = str(t.get("trade_datetime") or "")
        if label:
            label = label[:19].replace("T", " ")
        else:
            mm = str(t.get("time_label") or "")
            label = ("%s %s:00" % (date, mm[:5])) if date and mm else mm
        price = float(t.get("price") or 0)
        out.append({
            "time": label,
            "price": price,
            "vol": shares,
            "amount": round(price * shares, 2),
            "buy_sell": tick_direction(t.get("side")),
        })
    return out[-n:]


def _orderbook(code: str) -> Dict[str, Any]:
    data = _quote(code)
    return {"object": data} if data else {"object": None}


def _ticks_today(code: str, limit: int = 2000) -> Dict[str, Any]:
    return {"rows": _tick_rows(code, "", limit, False)}


def _ticks_history(code: str, date: str, limit: int = 2000) -> Dict[str, Any]:
    return {"rows": _tick_rows(code, date, limit, True)}


@register
class EltdxTapeProvider:
    """eltdx（通达信 TCP）：盘口 + 当日/历史分笔。

    顺位沿用原 mootdx（priority=10），族内候选名单不变（原 mootdx 自 2026-10-28
    停用，此源是其能力等价替换，不是新增候选）。
    """

    name = "eltdx"
    priority = 10
    markets = {"CNStock"}
    capabilities = {
        "orderbook": _orderbook,
        "ticks_today": _ticks_today,
        "ticks_history": _ticks_history,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
