# -*- coding: utf-8 -*-
"""provider_tape / jfzt —— 分笔/盘口族九方智投源（orderbook / ticks_today）。

数据链路（2026-12-25 逆向实证，个股页 stock.9fzt.com/index/sz_300488.html 同源）:
  · 五档盘口：`rjhy-quote-sector /api/1/pc/plate/block/stock/group`
    {hqTypeCode:"HY", prodCode:<板块码>, sortFlag, sortFields, simPageSize, pageSize, pageNum}
    → sortProdGrp[] 成员行（含 bidGrp/offerGrp 五档）—— 先 `plate/related/stock/hy/list`
    {symbol, market} 拿个股所属行业板块，再回表定位成员行（2 请求/股）。
  · 逐笔成交：`go-gmg-quote-server /api/1/stock/quote/lastprice`
    {Market, Inst, ServiceType:"TICK"}（参数**大写**）→ QuoteData.TickData[]。

⚠ 字段/单位（同日实测标定，勿凭直觉）:
  · 成员行价格是**千分位整数**：lastPx/preClosePx/openPx/highPx/lowPx/pxChange ÷1000=元
    （茅台 1531490 → 1531.49；洋河 38890 → 38.89）；pxChangeRate ÷100=%。
  · ⚠ **盘口 entrustPx 是整数元截断**（茅台买一 1531、洋河买一 38）——上游限制，
    五档价精度低于 eltdx/新浪；仅价格档位损失小数，量/额无损。
  · businessAmount=股、businessBalance=元；bid/ask totalEntrustAmount=股
    （茅台买一 100=1 手最小挂单量）。
  · TickData: Price=元(float)、Volume=股、Time=unix 秒；**无逐笔额** ⇒ amount=Price×Volume
    推导（A股逐笔成交额精确等于价×量）。
  · Property 方向语义（800 笔价向统计推断）：2=买盘、1=卖盘、3=中性；
    映射族内契约 buy_sell: "0"买/"1"卖/"2"中性（同腾讯 B/S/M 映射）。

行契约（对齐 coord_tape 口径 + provider_tape/eltdx、tencent）:
  · orderbook: {code, name, price, open, high, low, last_close, change, change_percent,
    volume(股), amount(元), bid{bid1..bid5:{price, vol}}, ask{ask1..ask5:{price, vol}}, source}
  · ticks_today: {time "HH:MM:SS", price(元), vol(股), amount(元), buy_sell}

签名约束与 provider_index/jfzt.py 同一套（md5(SIGN_KEY+排序参数值+timestamp_ms)）。
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logger import get_logger

logger = get_logger(__name__)

_GMG = "https://api.9fzt.com/gw/go-gmg-quote-server"
_SECTOR = "https://api.9fzt.com/gw/rjhy-quote-sector"
_STOCK_BOARD = "/api/1/plate/related/stock/hy/list"
_BOARD_STOCKS = "/api/1/pc/plate/block/stock/group"
_TICKS = "/api/1/stock/quote/lastprice"

#: 签名密钥（前端网关 chunk 提取，与 provider_index/jfzt.py 同源）
_SIGN_KEY = "dac3ef6859f44e439c88cbc28d65880a"

_HEADERS = {
    "appcode": "9fztgw",
    "clienttype": "h5",
    "serverId": "200",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/117.0.0.0 Safari/537.36",
    "Referer": "https://stock.9fzt.com/",
}

#: 逐笔 Property → 族内 buy_sell 契约（"0"买/"1"卖/"2"中性）
_BS_MAP = {2: "0", 1: "1"}


def _signed_get(base: str, path: str, params: Dict[str, Any], timeout: float = 10) -> Any:
    ts = str(int(time.time() * 1000))
    raw = "".join(str(params[k]) for k in sorted(params))
    sign = hashlib.md5((_SIGN_KEY + raw + ts).encode()).hexdigest()
    headers = dict(_HEADERS)
    headers.update({"signature": sign, "timestamp": ts})
    url = base + path + "?" + urllib.parse.urlencode(params)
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
    return None


def _market(code: str) -> Tuple[str, str]:
    """6位码 → (Market, Inst)；6/9 开头沪市，其余深市（与 index 层同规则）。"""
    c = str(code or "").strip()
    if len(c) != 6 or not c.isdigit():
        raise ValueError("需要6位数字代码: %r" % code)
    return ("sh" if c.startswith(("6", "9")) else "sz"), c


def _levels(grp: Optional[List[Dict[str, Any]]], prefix: str) -> Dict[str, Any]:
    """bidGrp/offerGrp → {"bid1": {"price", "vol"}, ...}（五档；价=整数元截断，vol=股）。"""
    out: Dict[str, Any] = {}
    for i, lv in enumerate((grp or [])[:5]):
        out["%s%d" % (prefix, i + 1)] = {
            "price": float(lv.get("entrustPx") or 0),
            "vol": float(lv.get("totalEntrustAmount") or 0),
        }
    return out


def fetch_orderbook(code: str = "", codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """个股实时盘口快照（信封/行契约对齐 provider_tape/eltdx._orderbook）。

    信封 {"object": <row>}（kind orderbook 的 validator 是 is_object，非 rows）；
    codes= 批量由 run_batch 按 code= 逐码注入（本源不声明 batch_kinds）。
    ⚠ 盘口价为**整数元截断**（上游限制，见模块 docstring），量/额/现价无损。
    """
    c = str(code or "").strip()
    if not c and codes:
        c = str(codes[0])
    if not c:
        raise ValueError("orderbook 需要 code")
    return {"object": _orderbook_one(c)}


def _orderbook_one(code: str) -> Dict[str, Any]:
    mkt, inst = _market(code)
    board = _signed_get(_SECTOR, _STOCK_BOARD, {"symbol": inst, "market": mkt})
    plate_code = str((board or {}).get("plateCode") or "")
    if not plate_code:
        raise RuntimeError("九方个股板块归属为空（%s），无法定位盘口" % code)
    d = _signed_get(_SECTOR, _BOARD_STOCKS,
                    {"hqTypeCode": "HY", "prodCode": plate_code, "sortFlag": "true",
                     "sortFields": "pxChangeRate", "simPageSize": "yes",
                     "pageSize": 500, "pageNum": 1})
    m = next((x for x in ((d or {}).get("sortProdGrp") or [])
              if str(x.get("prodCode") or "") == inst), None)
    if not m:
        raise RuntimeError("九方板块成分表缺 %s（板块 %s）" % (code, plate_code))
    price = float(m.get("lastPx") or 0) / 1000
    last = float(m.get("preClosePx") or 0) / 1000
    return {
        "code": inst,
        "name": str(m.get("prodName") or ""),
        "price": price,
        "open": float(m.get("openPx") or 0) / 1000,
        "high": float(m.get("highPx") or 0) / 1000,
        "low": float(m.get("lowPx") or 0) / 1000,
        "last_close": last,
        "change": round(price - last, 4),
        "change_percent": round((price - last) / last * 100, 4) if last else 0.0,
        "volume": float(m.get("businessAmount") or 0),        # 股
        "amount": float(m.get("businessBalance") or 0),        # 元
        "bid": _levels(m.get("bidGrp"), "bid"),
        "ask": _levels(m.get("offerGrp"), "ask"),
        "source": "jfzt",
    }


def fetch_ticks_today(code: str, limit: int = 2000) -> Dict[str, Any]:
    """当日分笔成交（lastprice TICK；行契约对齐 provider_tape/tencent）。

    {time "HH:MM:SS", price(元), vol(股), amount(元, 价×量推导), buy_sell}。
    buy_sell: "0"买/"1"卖/"2"中性（Property 2/1/3 映射，800 笔价向统计推断）。
    """
    mkt, inst = _market(code)
    d = _signed_get(_GMG, _TICKS, {"Market": mkt, "Inst": inst, "ServiceType": "TICK"})
    ticks = (d or {}).get("TickData") or []
    rows: List[Dict[str, Any]] = []
    for t in ticks:
        try:
            p = float(t.get("Price") or 0)
            v = float(t.get("Volume") or 0)
            ts = int(t.get("Time") or 0)
        except (TypeError, ValueError):
            continue
        rows.append({
            "time": datetime.fromtimestamp(ts).strftime("%H:%M:%S"),
            "price": p,
            "vol": v,
            "amount": round(p * v, 2),   # 逐笔额=价×量（上游无逐笔额字段）
            "buy_sell": _BS_MAP.get(int(t.get("Property") or 0), "2"),
        })
    if not rows:
        raise RuntimeError("九方逐笔成交为空（%s）" % code)
    return {"rows": rows[-max(1, int(limit)):]}


from app.data_sources.provider_tape import register  # noqa: E402


@register
class JfztTapeProvider:
    name = "jfzt"
    # 盘口五档价上游为整数元截断（精度弱于 eltdx/sina/tencent）⇒ 排最后兜底；
    # eastmoney_dc(25) 计划退役（2026-12-25 用户裁定），退役后本源自动前移。
    priority = 30
    markets = {"CNStock"}
    capabilities = {
        "orderbook": fetch_orderbook,
        "ticks_today": fetch_ticks_today,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
