# -*- coding: utf-8 -*-
"""provider / jfzt —— 九方智投 A股行情 Provider（kline / quote / batch_quote）。

数据链路（2026-12-25 逆向实证，个股页 stock.9fzt.com/index/sz_300488.html 同源）:
  `go-gmg-quote-server /api/1/stock/quotes/shszstocksort`（单请求，参数仅
  {pageNo:1, pageSize:6000}——⚠ 不带 pageSize 只回默认 50 条）
  → 全市场 5200+ 只实时快照 —— 一次 HTTP 打包整批，天然适合 batch_quote；
  fetch_ticker 同源按码过滤（省一条独立单股通道）。

⚠ 字段/单位（2026-12-25 实测标定，对齐同目录 tencent.fetch_ticker 行契约）:
  · 价格字段（Last_px/Preclose_px/Open_px/High_px/Low_px/Px_change）为**原始浮点元**
    （47.56 = 47.56 元；注意 `block/stock/group` 接口是千分位整数，两接口刻度不同！）
  · Px_change_rate 已是**百分数**（20.01 = 20.01%）→ changePercent 直用。
  · Business_amount=**股**、Business_balance=**元**（217138393元/4858651股≈当日均价 自洽）。
  · 上游无行情时间戳字段 ⇒ time=取数时刻（对齐 tencent 的 time 语义为"行情时点"）。

行契约（同目录 tencent.fetch_ticker 原样，勿改字段名）:
  {last, change, changePercent, high, low, open, previousClose, volume(股),
   time "YYYY-MM-DD HH:MM:SS", amount(元), amount_unit:"元", name, symbol}

签名约束与 provider_index/provider_tape 的 jfzt.py 同一套
（md5(SIGN_KEY + 按参数名 sort 后的值拼接 + timestamp_ms) + appcode/clienttype/serverId）。
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

_GMG = "https://api.9fzt.com/gw/go-gmg-quote-server"
_SECTOR = "https://api.9fzt.com/gw/rjhy-quote-sector"
_INFO = "https://infocenter.9fzt.com"
_TOKEN_URL = "https://hqpassport.sylapp.cn/api/v2/AuthGetToken"
#: 游客 token 入参（前端 tokenConfig 原文，production 对；hisquote K线必需）
_TOKEN_BODY = {"AppKey": "jf", "AppSecret": "beff3635-8c86-42c3-a157-637db2c52554",
               "Name": "jfztgw", "Desc": "九方智投官网", "Version": "1.0.0", "Type": "h5"}
_TOKEN_CACHE = {"token": "", "expire_at": 0.0}
_NAME_CACHE: Dict[str, Any] = {"map": {}, "ts": 0.0}
_TZ_CN = timezone(timedelta(hours=8))
_SORT_URL = "/api/1/stock/quotes/shszstocksort"
_HY_LIST = "/api/1/plate/related/stock/hy/list"
_BOARD_STOCKS = "/api/1/pc/plate/block/stock/group"
_BOARDS = "/api/1/pc/plate/block/sort/fund/flow/list"

#: 签名密钥（前端网关 chunk 提取，与 provider_index/jfzt.py 同源）
_SIGN_KEY = "dac3ef6859f44e439c88cbc28d65880a"

_HEADERS = {
    "appcode": "9fztgw",
    "clienttype": "h5",
    "serverId": "200",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/117.0.0.0 Safari/537.36",
    "Referer": "https://stock.9fzt.com/",
}


def _signed_get(path: str, params: Dict[str, Any],
                base: str = _GMG, timeout: float = 10) -> Any:
    ts = str(int(time.time() * 1000))
    raw = "".join(str(params[k]) for k in sorted(params))
    sign = hashlib.md5((_SIGN_KEY + raw + ts).encode()).hexdigest()
    headers = dict(_HEADERS)
    headers.update({"signature": sign, "timestamp": ts})
    url = base + path + (("?" + urllib.parse.urlencode(params)) if params else "")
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


def _get_token(timeout: float = 10) -> str:
    """游客 token（缓存至过期前 5 分钟）；hisquote K线的 headers{token} 必需。"""
    now = time.time()
    if _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["expire_at"]:
        return _TOKEN_CACHE["token"]
    req = urllib.request.Request(
        _TOKEN_URL, data=json.dumps(_TOKEN_BODY).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "User-Agent": _HEADERS["User-Agent"]})
    d = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))
    data = d.get("Data") or {}
    token = data.get("Token")
    if not token:
        raise RuntimeError("九方智投取游客 token 失败: %s" % d.get("Msg"))
    _TOKEN_CACHE["token"] = token
    _TOKEN_CACHE["expire_at"] = now + int(data.get("Expire") or 86400) - 300
    return token


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _full_name(code: str, mkt: str, fallback: str = "") -> str:
    """（保留工具）个股 hy/list 显示名；⚠ 同样是上游显示名，非干净简称。"""
    try:
        d = _signed_get(_SECTOR, _HY_LIST, {"symbol": code, "market": mkt}) or {}
        for m in d.get("stockList") or []:
            if str(m.get("symbol") or "") == code:
                return str(m.get("name") or "").strip() or fallback
    except Exception as e:
        logger.warning("[jfzt] 全名查询失败 %s: %s", code, e)
    return fallback


def _market(code: str) -> tuple:
    """6位码 → (Market, Inst)；6/9 沪市、其余深市（与其它层同规则）。"""
    c = str(code or "").strip()
    if len(c) != 6 or not c.isdigit():
        raise ValueError("需要6位数字代码: %r" % code)
    return ("sh" if c.startswith(("6", "9")) else "sz"), c


def _row(item: Dict[str, Any]) -> Dict[str, Any]:
    """shszstocksort 成员 → 本层行情行（字段/单位对齐 tencent.fetch_ticker）。"""
    last = _num(item.get("Last_px"))
    prev = _num(item.get("Preclose_px"))
    chg = _num(item.get("Px_change"))
    return {
        "last": last,
        "change": round(chg, 4) if prev else 0.0,
        # Px_change_rate 上游已是百分数（20.01 = 20.01%），与 tencent changePercent 同单位
        "changePercent": round(_num(item.get("Px_change_rate")), 2),
        "high": _num(item.get("High_px"), last),
        "low": _num(item.get("Low_px"), last),
        "open": _num(item.get("Open_px")) or last,
        "previousClose": prev,
        "volume": _num(item.get("Business_amount")),   # 股（上游原生单位）
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),  # 上游无时间戳，取数时刻
        "amount": round(_num(item.get("Business_balance")), 2),  # 元
        "amount_unit": "元",
        "name": str(item.get("Prod_name") or "").strip(),
        "symbol": str(item.get("Market_Symbol") or "").strip(),
    }


def _snapshot() -> Dict[str, Dict[str, Any]]:
    """全市场快照 → {6位码: 行}（一次 HTTP；⚠ 必须带 pageSize 否则默认只回 50 条）。"""
    data = _signed_get(_SORT_URL, {"pageNo": 1, "pageSize": 6000})
    stocks = (data or {}).get("Stocks") or []
    out: Dict[str, Dict[str, Any]] = {}
    for item in stocks:
        code = str(item.get("Market_Symbol") or "").strip()
        if len(code) == 6 and code.isdigit():
            out[code] = _row(item)
    if not out:
        raise RuntimeError("九方全市场快照返回空")
    return out

# [并发常量] 最大并发线程数 — Coordinator.allocate_threads() 据此分配 worker。
# ⚠️ 请勿删除或随意修改: 此常量直接影响调度层线程分配，改错会导致请求过载或资源浪费。
# 选值依据: 同花顺HTTP接口，限流 min_interval=1.0s。
# 同步位置: source_config.py max_workers 需与此值保持一致。
MAX_CONCURRENCY = 4

class JfztDataSource:
    """九方智投资金流/行情源（quote / batch_quote）。

    批量优势：shszstocksort 单请求返回全市场（腾讯需 500/批 分批）。
    市场字段含义见模块 docstring 的单位标定。
    """

    name = "jfzt"
    priority = 20  # tencent(10)/sina(15) 保留源之后；em_trends2(东财) 计划退役
    # 并发上限（Coordinator 读 p.max_concurrency 分配 worker；2026-12-26 补：
    # 此前只有模块级 MAX_CONCURRENCY、类漏挂 → batch_quotes 每次告警退回 1 线程）
    max_concurrency = MAX_CONCURRENCY

    capabilities = {
        "kline": True,
        "kline_priority": 25,   # tencent(15)/sina 之后兜底
        "kline_tf": {"5m", "1D", "1W", "1M"},
        "quote": True,
        "quote_priority": 20,
        "batch_quote": True,
        "batch_quote_priority": 20,
        "markets": {"CNStock"},
    }

    def fetch_ticker(self, code: str, timeout: int = 8) -> Optional[Dict[str, Any]]:
        c = str(code or "").strip()
        if len(c) != 6 or not c.isdigit():
            return None
        try:
            # name 用上游显示名（含 XD/ST/-U 标记 + 4 字截断）—— 与腾讯 v30 口径
            # **一致**（2026-12-25 对拍：两边同为 'XD广汇能' 等），勿“修正”成简称，
            # 否则反而偏离同层其它源；干净简称看 provider_basic 的 stock_basic（cninfo 口径）。
            return _snapshot().get(c)
        except Exception as e:
            logger.warning("[jfzt] fetch_ticker %s 失败: %s", code, e)
            raise  # 让 Coordinator 换源（同 tencent 失败语义：异常=取数失败）

    def fetch_batch_quotes(self, codes: List[str], timeout: int = 10) -> Dict[str, Dict[str, Any]]:
        if not codes:
            return {}
        want = {str(c).strip() for c in codes if c}
        snap = _snapshot()
        return {c: snap[c] for c in want if c in snap}

    def fetch_kline(self, code: str, timeframe: str = "1D", count: int = 300,
                    timeout: int = 10, start_date: str = "", end_date: str = "") -> Dict[str, Any]:
        """K线（hisquote；支持 5m/1D/1W/1M）。返回
        {"bars": [{time, open, high, low, close, volume(股)}], "count": N}。

        ⚠ **复权口径（2026-12-25 实测，重要）**：servicetype 就是复权开关：
        `KLINE`=不复权、`KLINEB`=前复权、`KLINEA`=后复权。本层契约默认**不复权**
        （em_trends2/tencent/新浪同口径）⇒ 固定用 `KLINE`。实证：601800/600256
        今日 XD，KLINEB 历史价被除息下调 ~0.09 元而 KLINE 与腾讯逐日一致；
        无除权窗口两种模式同值（早期比对被此掩盖）。
        period 映射：1D→DAY、5m→MIN5、1W→WEEK、1M→MONTH（M5/M1 不是合法值）。
        bar 时间口径对齐同目录 tencent：日线以上 "YYYY-MM-DD"，分钟线
        "YYYY-MM-DD HH:MM:00"。无 bar/不支持周期 → {}（同 tencent 失败语义）。
        volume 上游原生股（tencent 需手→股换算，本源无损）。
        """
        _TF = {"1D": "DAY", "5m": "MIN5", "1W": "WEEK", "1M": "MONTH"}
        per = _TF.get(timeframe)
        if not per:
            return {}
        if start_date:
            from app.data_sources.provider import calc_kline_count
            count = calc_kline_count(timeframe, start_date, end_date)
        mkt, inst = _market(str(code))
        n = max(1, int(count or 300))
        # hisquote limit 仅固定档位（同 provider_index 实测）：取 ≥n 的最小档位
        n_req = next((L for L in (50, 100, 200, 250, 300, 500, 1000) if L >= n), 1000)
        q = {"market": mkt, "inst": inst, "period": per, "starttime": 0,
             "endtime": 2524579200, "limit": -n_req,
             "servicetype": "KLINE"}   # 不复权（KLINEB=前复权勿用）
        url = _INFO + "/infoapi/v2/hisquote/v2?" + urllib.parse.urlencode(q)
        req = urllib.request.Request(url, headers={"token": _get_token(),
                                                   "User-Agent": _HEADERS["User-Agent"],
                                                   "Referer": _HEADERS["Referer"]})
        d = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))
        if d.get("Code") not in (0, "0"):
            raise RuntimeError("九方智投 hisquote K线报错(%s/%s): %s" % (code, per, d.get("Msg")))
        bars = []
        for b in d.get("KlineData") or []:
            try:
                ts = int(b.get("Time") or b.get("TradingDay") or 0)
                bar = {
                    "open": round(float(b.get("Open") or 0), 4),
                    "high": round(float(b.get("High") or 0), 4),
                    "low": round(float(b.get("Low") or 0), 4),
                    "close": round(float(b.get("Close") or 0), 4),
                    "volume": round(float(b.get("Volume") or 0), 2),  # 股（原生）
                }
                if per in ("DAY", "WEEK", "MONTH"):
                    bar["time"] = datetime.fromtimestamp(ts, tz=_TZ_CN).strftime("%Y-%m-%d")
                else:
                    bar["time"] = datetime.fromtimestamp(ts, tz=_TZ_CN).strftime("%Y-%m-%d %H:%M") + ":00"
                bars.append(bar)
            except (TypeError, ValueError):
                continue
        if not bars:
            return {}
        bars = bars[-n:]
        return {"bars": bars, "count": len(bars)}


from app.data_sources.provider import register  # noqa: E402

register(JfztDataSource, priority=20)
