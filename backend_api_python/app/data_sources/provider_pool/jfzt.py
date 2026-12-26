# -*- coding: utf-8 -*-
"""provider_pool / jfzt —— 榜单池族九方智投源（uplimit_reason：涨跌停池+涨停原因+连板）。

数据链路（2026-12-25 逆向实证，涨跌情报站 stock.9fzt.com/intelligence/index.html 同源）:
  · 全市场涨停股池: `rjhy-finance /api/1/up/down/limit/list`
    {pageNum, pageSize, listedSector, STType, upDownType:"up", tradingType:0}
    → {count, infos:[...]}（infos 为行列表）。
  · 个股涨停详情: `/api/1/up/down/limit/one {symbol, market}`（同款 50 字段单条）。
  · 同族还有连续/排行变体（params 变化，kind 契约用不到，留档）:
      连板股池  = limit/list + sortField:"countContLimit"（或 continuous/limit/list）
      涨停排行  = up/down/rank/list + sortField:"upType"
      跌停排行  = up/down/rank/list + upDownType:"down", sortField:"downType"
      炸板股池  = limit/list + tradingType:-1
    listedSector: 0=沪深A股 1=上证 2=深证 3=科创板 4=创业板 11=沪深主板；
    STType: 0=全部 1=只看ST 3=只看非ST。

字段/单位（2026-12-25 实测标定，对齐 provider_pool/zzshare 的 uplimit_reason 契约行）:
  · reason = upReason（涨停原因）→ 缺位退 dragonReason → 再退 maxCorrGnSector
    .relationReason（概念关联逻辑），拼接顺序即优先级，都缺则 ""（宁缺勿假）。
  · plate_name/plate_code = sector.{name,symbol}（所属行业板块）。
  · up_limit_desc = upLimitType（"高开板"/"一字板" 等类型描述）。
  · continuous_zt_days = countContLimit（连板数）；up_limit_time = firstUpTime
    （首次封板时刻，ms → "HH:MM:SS"）。
  · seal_amount = UpDownLimitAmount（封单金额，**元**）；limitShare 是封单**手数**
    （20761 手 ≈ 1704 万元 自洽校验通过）。
  · seal_rate = seal_amount/circulationValue（封单占流通市值，上游无原生比率 ⇒ 推导值，
    0-1 小数）；price=lastPx（原始浮点元）。
  · 仅支持**当日**数据：上游无历史池；trade_date 非当日 ⇒ raise（不伪造历史）。

行契约（zzshare 超集原样）:
  {stock_code, stock_name, trade_date, reason, plate_code, plate_name, price,
   up_limit_desc, continuous_zt_days, up_limit_time, seal_amount, seal_rate, market_type}
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logger import get_logger

logger = get_logger(__name__)

_FIN = "https://api.9fzt.com/gw/rjhy-finance"
_LIMIT_LIST = "/api/1/up/down/limit/list"
_LIMIT_ONE = "/api/1/up/down/limit/one"

#: 签名密钥（前端网关 chunk 提取，与 provider_index/jfzt.py 同源）
_SIGN_KEY = "dac3ef6859f44e439c88cbc28d65880a"

_TZ_CN = timezone(timedelta(hours=8))

_HEADERS = {
    "appcode": "9fztgw",
    "clienttype": "h5",
    "serverId": "200",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/117.0.0.0 Safari/537.36",
    "Referer": "https://stock.9fzt.com/",
}


def _signed_get(path: str, params: Dict[str, Any], timeout: float = 10) -> Any:
    ts = str(int(time.time() * 1000))
    raw = "".join(str(params[k]) for k in sorted(params))
    sign = hashlib.md5((_SIGN_KEY + raw + ts).encode()).hexdigest()
    headers = dict(_HEADERS)
    headers.update({"signature": sign, "timestamp": ts})
    url = _FIN + path + (("?" + urllib.parse.urlencode(params)) if params else "")
    req = urllib.request.Request(url, headers=headers)
    resp = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))
    if not isinstance(resp, dict):
        raise RuntimeError("九方智投响应异常（%s）" % path)
    code = resp.get("code", resp.get("Code"))
    if code not in (1, "1", 0, "0", "0000", 200, "200"):
        raise RuntimeError("九方智投接口报错(%s): %s" % (path, resp.get("message") or resp.get("Message")))
    for key in ("data", "Data", "QuoteData"):
        if key in resp:
            return resp[key]
    return resp


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _date(ms: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=_TZ_CN).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def _hms(ms: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=_TZ_CN).strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return ""


def _row(r: Dict[str, Any]) -> Dict[str, Any]:
    sector = r.get("sector") or {}
    gn = r.get("maxCorrGnSector") or {}
    reason = (str(r.get("upReason") or "").strip()
              or str(r.get("dragonReason") or "").strip()
              or str(gn.get("relationReason") or "").strip())
    seal = _num(r.get("UpDownLimitAmount"))
    circ = _num(r.get("circulationValue"))
    return {
        "stock_code": str(r.get("symbol") or ""),
        "stock_name": str(r.get("name") or ""),
        "trade_date": _date(r.get("tradingDay")),
        "reason": reason,
        "plate_code": str(sector.get("symbol") or ""),
        "plate_name": str(sector.get("name") or ""),
        "price": _num(r.get("lastPx")),
        "up_limit_desc": str(r.get("upLimitType") or ""),
        "continuous_zt_days": int(_num(r.get("countContLimit"))),
        "up_limit_time": _hms(r.get("firstUpTime")),
        "seal_amount": seal,
        "seal_rate": round(seal / circ, 4) if circ > 0 else None,
        "market_type": str(r.get("market") or ""),
    }


def fetch_uplimit_reason(trade_date: str = "", stock_code: str = "") -> Dict[str, Any]:
    """涨停原因（kind `uplimit_reason`，行契约对齐 provider_pool/zzshare）。

    stock_code 给定 ⇒ 个股单条（up/down/limit/one）；未给定 ⇒ 全市场涨停股池。
    ⚠ 仅支持**当日**：上游无历史池，trade_date 非今日 ⇒ raise（不伪造历史）。
    个股未涨停 ⇒ 上游返回空/报业务错 ⇒ 空 rows（合法空，非取数失败）。
    """
    today = datetime.now(_TZ_CN).strftime("%Y-%m-%d")
    if trade_date and str(trade_date).replace("/", "-")[:10] != today:
        raise RuntimeError("九方涨停池仅支持当日（请求 %s）" % trade_date)

    if stock_code:
        code = str(stock_code).strip()
        mkt = "sh" if code.startswith(("6", "9")) else "sz"
        try:
            r = _signed_get(_LIMIT_ONE, {"symbol": code, "market": mkt})
        except RuntimeError as e:
            logger.info("[jfzt] uplimit_reason 个股 %s 无涨停数据: %s", code, e)
            return {"rows": []}
        return {"rows": [_row(r)] if r and r.get("symbol") else []}

    data = _signed_get(_LIMIT_LIST, {
        "pageNum": 1, "pageSize": 2000, "listedSector": 0, "STType": 0,
        "upDownType": "up", "tradingType": 0,
    }) or {}
    infos = data.get("infos") or []
    rows = [_row(r) for r in infos if r.get("symbol")]
    return {"rows": rows}


from app.data_sources.provider_pool import register  # noqa: E402


@register
class JfztPoolProvider:
    name = "jfzt"
    priority = 35          # akshare(50)/eastmoney_search(20 东财系退役) 前的替补
    markets = {"CNStock"}
    capabilities = {
        "uplimit_reason": lambda **kw: fetch_uplimit_reason(**kw),
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
