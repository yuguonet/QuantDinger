# -*- coding: utf-8 -*-
"""provider_index / eltdx —— 指数族通达信源（日 K + 实时快照），承接原 mootdx 顺位。

定位：单源 I/O + 契约换算；编排/换源由 dispatch 负责，不在本层重试。
日 K 走 cli.bars.get('sh000001', period='day')；实时快照走 cli.quotes.get_depth（原生批量）。

口径（2026-12-02 实测，见 tmp/probe_eltdx_provider_fields_20261202.out）:
  - 指数日线 volume_wire_value 为**手**：sh000001 2026-12-01=546740416，
    新浪同日 54674043500（股）⇒ ×100 才对齐族内契约与 kline_index_5m 库表。
  - 指数 5m 的 volume_wire_value 实测是「成交额(元)/100」错位值
    （14:55 wire=197491088、amount=19749113856 ⇒ wire≈amount/100），
    新浪同 bar 为真量 1317422700 ⇒ **本源不提供 5m**（fetch_index_kline 对 5m
    回 NotSupported，让 sina 保持唯一有效源）。宁可缺接口，不可落错量。
  - 指数实时行情 volume=手（eltdx total_hand 直接用，与 tencent/mootdx 同口径），
    amount=元（eltdx amount 直接用）。
  - 指数代码必须带交易所前缀：裸 000001 在 eltdx 是深市平安银行；经
    split_index_code() 归一（provider_index 全族唯一入口）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.utils.eltdx_common import bar_rows, index_code, new_client
from app.data_sources.provider_index import register
from app.utils.logger import get_logger

logger = get_logger(__name__)

_DEFAULT_CODES = ["000001", "399001", "399006", "000300"]


def _fetch_daily(code: str, limit: int) -> Dict[str, Any]:
    """指数日 K。失败一律 raise，避免空信封挡死同族后续源。"""
    from app.data_sources.dispatch import NotSupported

    full = index_code(code)
    try:
        with new_client() as cli:
            page = cli.bars.get(full, period="day", start=0,
                                count=max(1, min(int(limit), 800)))
        rows = bar_rows(page)
        if not rows:
            raise RuntimeError("eltdx index_kline 空表（%s）" % full)
        out = []
        for r in rows[-int(limit):]:
            out.append({
                "date": r["time"][:10],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"],
                "volume": round(r["volume"] * 100, 2),  # 手 → 股（对齐 sina / 库表）
            })
        return {"rows": out}
    except NotSupported:
        raise
    except Exception as e:
        logger.warning("[eltdx] index_kline %s 失败: %s", code, e)
        raise


def fetch_index_kline(code: str, timeframe: str = "1D", limit: int = 250) -> Dict[str, Any]:
    from app.data_sources.dispatch import NotSupported
    from app.data_sources.normalizer import normalize_chart_timeframe

    tf = normalize_chart_timeframe(timeframe)
    if tf == "1D":
        return _fetch_daily(code, limit)
    # 5m 的 TDX 线路 volume 字段错位（见文件头），不落错量：整条退回 sina。
    return NotSupported("index_kline/%s（eltdx TDX 分钟包 volume 为成交额/100，不提供）" % tf)


def fetch_index_quote(code: Optional[str] = None,
                      codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """指数实时快照。code=/codes= 双入口与同族其他源同构（串行兜底按 code= 注入）。"""
    from eltdx import to_jsonable

    if not codes:
        codes = [code] if code else list(_DEFAULT_CODES)
    fulls = [index_code(c) for c in codes]
    try:
        with new_client() as cli:
            data = to_jsonable(cli.quotes.get_depth(fulls)) or {}
        records = data.get("records") or []
    except Exception as e:
        logger.warning("[eltdx] index_quote 失败: %s", e)
        return {"rows": [], "error": str(e)}

    by_code = {str(r.get("code") or ""): r for r in records}
    rows = []
    for c, full in zip(codes, fulls):
        r = by_code.get(full[2:]) or by_code.get(full)
        if not r:
            continue
        price = float(r.get("last_price") or 0)
        last = float(r.get("last_close_price") or r.get("pre_close_price") or 0)
        if price <= 0:
            logger.debug("[eltdx] index_quote %s: price<=0，丢弃", c)
            continue
        # 行情时点：本源只给 update_time_raw=HHMMSS（实测 153058 → 15:30:58），无日期；
        #   日期按 trading_calendar.current_data_day() 补（盘中/盘后=今日，盘前/非交易日=上一交易日）。
        #   与 tencent v[30]（完整 YYYYMMDDHHMMSS）对齐成同一 time 口径。
        _ut = str(r.get("update_time_raw") or "").strip()
        _time_s = None
        if len(_ut) == 6 and _ut.isdigit():
            try:
                from app.utils.trading_calendar import current_data_day
                _day = str(current_data_day())
            except Exception:
                _day = ""
            if _day:
                _time_s = "%s %s:%s:%s" % (_day, _ut[0:2], _ut[2:4], _ut[4:6])
        rows.append({
            "code": c,
            "name": "",
            "price": price,
            "last_close": last,
            "open": float(r.get("open_price") or 0),
            "high": float(r.get("high_price") or 0),
            "low": float(r.get("low_price") or 0),
            "volume": float(r.get("total_hand") or 0),   # 手（族内契约）
            "amount": float(r.get("amount") or 0),        # 元
            "time": _time_s,
            "change": round(price - last, 4),
            "change_percent": round((price - last) / last * 100, 4) if last else 0,
        })
    return {"rows": rows}


@register
class EltdxIndexProvider:
    """指数族 eltdx 源（index_kline 仅 1D + index_quote）。

    顺位沿用原 mootdx（priority=10）：与 tencent 同值，由注册表顺序决定前后；
    mootdx 自 2026-10-28 停用后本族实际由 tencent/sina 承担，此处为能力等价替换。
    """

    name = "eltdx"
    priority = 10
    markets = {"CNStock"}
    capabilities: Dict[str, Any] = {
        "index_kline": fetch_index_kline,
        "index_quote": fetch_index_quote,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
