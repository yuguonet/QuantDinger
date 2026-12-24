# -*- coding: utf-8 -*-
"""provider_basic / jfzt —— 基础族九方智投源（trading_calendar）。

API（2026-12-24 逆向实证）:
  go-gmg-quote-server 网关 `/api/1/stock/tradingdays?limit=N&market=sh`
  · 返回信封 {code:"200", data:[<unix秒>, ...]} —— ⚠ 该域信封是 code:"200"/"0002"
    字符串码（与 rjhy-* 系 {code:1} 数字码不同），成功判据为 data 为非空 list。
  · market: sh/sz（实测两市场返回同一张日历）；limit 最大 5000，最早回溯 2006-08。
  · 返回值即**交易日**（不含非交易日），降序。

⚠ 签名约束（与 provider_index/jfzt.py 同一套）:
    signature = md5(SIGN_KEY + 按参数名 sort 后的值拼接 + timestamp_ms)
    headers: appcode=9fztgw, clienttype=h5, serverId=200, signature, timestamp

字段/单位口径（对齐同族 zzshare/akshare 的 trading_calendar）:
  {"rows": [{date: "YYYY-MM-DD", is_trading_day: True}, ...]}，按日期升序。
  时间戳→日期固定按 UTC+8 折算（上游为东八区零点整，勿用服务器本地时区）。
  空结果 raise（is_rows 对空 list 判 True，返回空信封会挡死同族后续源 —— 同 zzshare 约定）。

⚠ 上游数据质量（2026-12-24 实测比对）:
  · 2010-01-01 之后：真交易日（节假日已剔除，2010-2026 年 242~246 天/年 合理）。
  · 2006-08 ~ 2009-12：上游把**全部工作日**当交易日返回（含五一/国庆/元旦），
    年 261~262 天 —— 按“宁缺勿假”原则**丢弃 2010 以前的数据**，勿自行拼接。
  · 同源比对：新浪 sh000001 日K 日期集（2025-01-01~）与本源完全一致
    （仅差当日未收盘的新K线）；sh/sz 两市场同历。
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from app.utils.logger import get_logger

logger = get_logger(__name__)

_GMG = "https://api.9fzt.com/gw/go-gmg-quote-server"
_PATH = "/api/1/stock/tradingdays"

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
    url = _GMG + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=headers)
    resp = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))
    if not isinstance(resp, dict):
        raise RuntimeError("九方智投交易日历响应异常（%s）" % path)
    data = resp.get("data")
    # 该域信封 code 为字符串（"200" 成功 / "0002" 参数错），以 data 有效性为准
    if not isinstance(data, list) or not data:
        raise RuntimeError("九方智投交易日历报错(%s): %s" % (path, resp.get("message")))
    return data


def fetch_trading_calendar() -> Dict[str, Any]:
    """A股交易日历（整表无参，对齐 kind `trading_calendar`）。

    返回 {"rows": [{date, is_trading_day: True}, ...]}（升序）。
    上游单次最多 5000 个交易日；2010 年前数据为“全部工作日”不可信，
    仅输出 2010-01-01 以后（详见模块 docstring 实测记录）。
    sh/sz 两市场实测同一张日历，取 market=sh 即可。
    """
    stamps = _signed_get(_PATH, {"limit": 5000, "market": "sh"})
    dates = set()
    for s in stamps:
        try:
            ds = datetime.fromtimestamp(int(s), tz=_TZ_CN).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        if ds >= "2010-01-01":  # 2006~2009 上游含节假日，宁缺勿假
            dates.add(ds)
    if not dates:
        raise ValueError("九方智投交易日历解析后为空")
    rows: List[Dict[str, Any]] = [{"date": d, "is_trading_day": True} for d in sorted(dates)]
    return {"rows": rows}


from app.data_sources.provider_basic import register  # noqa: E402


@register
class JfztBasicProvider:
    name = "jfzt"
    priority = 55          # sina(10)/cninfo(15)/eastmoney(20)/akshare(50) 之后兜底
    markets = {"CNStock"}
    capabilities = {
        "trading_calendar": lambda **kw: fetch_trading_calendar(),
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
