# -*- coding: utf-8 -*-
"""provider_index / jfzt —— 资金流族九方智投资金流源。

覆盖 kind:
  · market_flow_rt     大盘/各市场实时资金流快照（复用 kind，行口径对齐 em_board）
  · market_flow_daily  大盘资金流日线（复用 kind；九方仅给主力净额，缺位列留 None）
  · sector_flow        板块资金流排行（复用 kind，行业/概念/地域 × 今日/3/5/10 日）
  · index_quote        指数实时快照（复用 kind，行口径对齐 tencent；v30v2 当日K线 + hisquote 前收）
  · index_kline        指数日K线（复用 kind，行口径对齐 tencent；hisquote KLINEB，volume=股）
  · market_flow_min    【新 kind】当日分钟累计主力净流入（需 coord_index.CAPS 补声明）
  · stock_flow_ranking 【新 kind】个股资金流排行（需 coord_index.CAPS 补声明）

API（2026-12-24 逆向实证，网页 stock.9fzt.com/cashFlow/* 的 XHR 网关）:
  网关 https://api.9fzt.com/gw
  · /rjhy-capital-index/api/1/flow/snap/single/info        {symbol, market} 快照
  · /rjhy-capital-index/api/1/index/flow/min/info          {code, market} 当日分钟
  · /rjhy-capital-index/api/1/flow/history/net/list        {symbol, market, limit, isNew:1}
  · /rjhy-capital-index/api/1/stock/flow/period/ranking    {code, period, sortField, sortType, pageNo, pageSize}
  · /rjhy-quote-sector/api/1/pc/plate/block/sort/fund/flow/list
        {pageNum, pageSize, prodType: HY|GN|DY, sortField: pure_in, sortType: <窗口>}

⚠ 签名约束（前端 JS 提取，缺一即 401/验签失败）:
    signature = md5(SIGN_KEY + 按参数名 sort 后的值**拼接** + timestamp_ms)
    headers: appcode=9fztgw, clienttype=h5, serverId=200, signature, timestamp
  urllib 直连可用（未见 TLS 指纹风控），但 UA/Referer 要像正常浏览器。

⚠ 参数语义（2026-12-24 实测，勿凭直觉猜）:
  · 板块 sortType 是**周期窗口**（缺省=今日 / three / five / ten），不是升降序；
    排序方向由 sortField=pure_in 天然降序给出（"-pure_in" 无效）。
  · 个股排行 sortType 才是方向 down/up；period: one/three/five/ten；
    code: HSA(沪深A股)/SHA(上证A股)/SZA(深证A股)/CYP(创业板)/KCP(科创板)。
  · 快照 netTurnover=主力净流入(元)；min 序列 netFlow=当日**累计**主力净流入
    （与 em fflow 同为累计值口径，特征工程用时需差分）。
  · 板块 px_change_ratio 是百分比×100（246 → 2.46%）；窗口期字段为窗口累计值。
  · 市场码: all/000000(全市场) sh/111111 sz/222222 cy/333333 kc/444444。

⚠ 行情协议（2026-12-24 实测，两套并用）:
  · go-gmg-quote-server `/api/1/stock/quote/v30v2` —— 参数要**大写**
    {Market, Inst, ServiceType, Period}；ServiceType 仅 KLINE/MIN/TICK 合法，
    Period 仅 day/week/month（KLINE）；单次只返当日 1 根，无历史参数。
  · infocenter.9fzt.com `/infoapi/v2/hisquote/v2` —— 历史K线（页面图表同源）：
    {market, inst, period:"DAY", starttime:0, endtime:2524579200, limit:-N,
    servicetype:"KLINEB"}，headers {token}；limit 负值=取最后 N 根（含 -250≈1 年）；
    **不含当日未收盘K线**（盘后自会收敛）。token 走 hqpassport AuthGetToken
    （游客 token，POST tokenConfig 原文，Expire=86400，已缓存）。
  · 单位：K线/分时的 Volume 是**股**；index_kline 口径 volume=股（与 tencent
    ×100 后一致）；index_quote 口径 volume=**手**（故 ÷100）；Amount 全部为元。

新 kind 的 coord_index.CAPS 补声明（连同本文件放入 provider_index/ 即生效）:
    "market_flow_min": CapSpec("market_flow_min", "sequential", ("market", "limit"),
                               "QD_EXT_TIMEOUT_MARKET_FLOW_MIN", is_rows, timeout=15.0),
    "stock_flow_ranking": CapSpec("stock_flow_ranking", "sequential",
                                  ("code", "period", "sort_field", "sort_dir", "limit"),
                                  "QD_EXT_TIMEOUT_STOCK_FLOW_RANKING", is_rows, timeout=30.0),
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

_CAP_SVC = "https://api.9fzt.com/gw/rjhy-capital-index"
_SECTOR_SVC = "https://api.9fzt.com/gw/rjhy-quote-sector"
_GMG_SVC = "https://api.9fzt.com/gw/go-gmg-quote-server"
_INFO_SVC = "https://infocenter.9fzt.com"
_TOKEN_URL = "https://hqpassport.sylapp.cn/api/v2/AuthGetToken"
#: 游客 token 入参（前端 tokenConfig 原文，production 对，2026-12-24 实测有效）
_TOKEN_BODY = {"AppKey": "jf", "AppSecret": "beff3635-8c86-42c3-a157-637db2c52554",
               "Name": "jfztgw", "Desc": "九方智投官网", "Version": "1.0.0", "Type": "h5"}
_TOKEN_CACHE = {"token": "", "expire_at": 0.0}

#: 东八区（上游时间为北京时间零点整，勿用服务器本地时区）
_TZ_CN = timezone(timedelta(hours=8))

#: 指数名称（上游快照不带 name，仅补常用指数；未知留空串）
_INDEX_NAMES = {
    "000001": "上证指数", "399001": "深证成指", "399006": "创业板指",
    "000300": "沪深300", "000905": "中证500", "000852": "中证1000",
    "000016": "上证50", "000688": "科创50", "899050": "北证50",
    "399303": "国证2000", "399005": "中小板指",
}

#: 签名密钥（前端网关 chunk 提取）
_SIGN_KEY = "dac3ef6859f44e439c88cbc28d65880a"

_HEADERS = {
    "appcode": "9fztgw",
    "clienttype": "h5",
    "serverId": "200",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/117.0.0.0 Safari/537.36",
    "Referer": "https://stock.9fzt.com/",
}

#: (market, symbol, name) —— 快照/分钟接口的市场码表
_MARKETS = (
    ("all", "000000", "全市场"),
    ("sh", "111111", "沪市"),
    ("sz", "222222", "深市"),
    ("cy", "333333", "创业板"),
    ("kc", "444444", "科创板"),
)
_MARKET_SYMBOL = {m: s for m, s, _ in _MARKETS}
_MARKET_NAME = {m: n for m, _, n in _MARKETS}

#: 板块窗口（indicator/sort_type 友好值 → 上游 sortType；缺省=今日）
_WINDOWS = {
    "今日": None, "one": None, "today": None, "": None,
    "3日": "three", "three": "three",
    "5日": "five", "five": "five",
    "10日": "ten", "ten": "ten",
}
#: board_type → 上游 prodType
_BOARD_TYPES = {
    "industry": "HY", "hy": "HY", "行业": "HY",
    "concept": "GN", "gn": "GN", "概念": "GN",
    "region": "DY", "dy": "DY", "地域": "DY", "area": "DY",
}
#: 个股排行 sort_field 友好名 → 上游 sortField（驼峰）
_SORT_FIELDS = {
    "main_net": "mainNetTurnover",
    "super_net": "superNetTurnover",
    "large_net": "largeNetTurnover",
    "mid_net": "mediumNetTurnover",
    "small_net": "littleNetTurnover",
    "price": "lastPx",
    "change_pct": "pxChangeRate",
}


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _signed_get(base: str, path: str, params: Dict[str, Any],
                timeout: float = 10) -> Any:
    """GET + 验签头 + JSON 信封解析。

    信封 {code, message, data}；code==1 成功，否则 raise（失败不伪装成空数据）。
    """
    ts = str(int(time.time() * 1000))
    raw = "".join(str(params[k]) for k in sorted(params))
    sign = hashlib.md5((_SIGN_KEY + raw + ts).encode()).hexdigest()
    headers = dict(_HEADERS)
    headers.update({"signature": sign, "timestamp": ts})
    url = base + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=headers)
    raw_resp = urllib.request.urlopen(req, timeout=timeout).read()
    try:
        d = json.loads(raw_resp.decode("utf-8"))
    except Exception as e:
        raise RuntimeError("九方智投响应 JSON 解析失败(%s): %s" % (path, e)) from e
    if not isinstance(d, dict):
        raise RuntimeError("九方智投响应异常(%s)" % path)
    # 两种信封：rjhy-* 系 {code:1,data}；gmg 系 {Code:"0000",QuoteData}/{code:0,data}
    code = d.get("code", d.get("Code"))
    if code in (1, "1", 0, "0", "0000", 200, "200"):
        for key in ("data", "Data", "QuoteData"):
            if key in d:
                return d[key]
        return None
    msg = d.get("message") or d.get("Message") or d.get("Msg")
    raise RuntimeError("九方智投接口报错(%s): %s" % (path, msg))


def _snap_row(market: str, symbol: str, name: str) -> Dict[str, Any]:
    """单市场快照行（行口径对齐 em_board.fetch_market_flow_rt + 分项净额）。"""
    d = _signed_get(_CAP_SVC, "/api/1/flow/snap/single/info",
                    {"symbol": symbol, "market": market})
    if not d or not d.get("name"):
        raise RuntimeError("九方智投资金流快照返回空（%s）" % market)
    nets = {
        "super_net": _num(d.get("superTurnoverIn")) - _num(d.get("superTurnoverOut")),
        "large_net": _num(d.get("largeTurnoverIn")) - _num(d.get("largeTurnoverOut")),
        "mid_net": _num(d.get("mediumTurnoverIn")) - _num(d.get("mediumTurnoverOut")),
        "small_net": _num(d.get("littleTurnoverIn")) - _num(d.get("littleTurnoverOut")),
    }
    main_net = _num(d.get("netTurnover"))
    total = abs(main_net) + sum(abs(v) for v in nets.values())
    row = {
        "source": "jfzt",
        "market": market,
        "name": name,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "main_net": main_net,
        "main_pct": round(main_net / total * 100, 2) if total > 0 else 0.0,
        "in_net": _num(d.get("mainTurnoverIn")),
        "out_net": _num(d.get("mainTurnoverOut")),
    }
    row.update(nets)
    return row


def fetch_market_flow_min(market: str = "all", limit: int = 240) -> Dict[str, Any]:
    """【新 kind market_flow_min】当日分钟累计主力净流入。

    返回 {"rows": [{time, main_net, small_net, mid_net, large_net, super_net}, ...]}；
    time="YYYY-MM-DD HH:MM"，main_net=当日**累计**主力净流入（元）。
    分项键名对齐 em_board._fflow_rows（market_flow_rt 的 data 同构口径：
    large_net=大单）；注意 fflow_em 的 index_fflow 用的是 big_net —— 两种历史口径并存，
    本 kind 跟前者。九方分钟线只有主力净额 ⇒ 四类分项留 None（缺位≠0，宁缺勿假）；
    累计值口径与 em fflow 一致，特征工程用时需差分。
    """
    market = str(market or "all").lower()
    symbol = _MARKET_SYMBOL.get(market)
    if symbol is None:
        raise RuntimeError("未知市场码 market=%s（可选: %s）"
                           % (market, "/".join(_MARKET_SYMBOL)))
    data = _signed_get(_CAP_SVC, "/api/1/index/flow/min/info",
                       {"code": symbol, "market": market})
    rows: List[Dict[str, Any]] = []
    for p in data or []:
        try:
            rows.append({
                "time": datetime.fromtimestamp(p["minTime"] / 1000, tz=_TZ_CN).strftime("%Y-%m-%d %H:%M"),
                "main_net": float(p["netFlow"]),
                "small_net": None,
                "mid_net": None,
                "large_net": None,
                "super_net": None,
            })
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        raise RuntimeError("九方智投分钟资金流解析后为空（%s）" % market)
    return {"rows": rows[-max(1, int(limit)):]}


def fetch_market_flow_rt() -> Dict[str, Any]:
    """大盘/各市场实时资金流快照（全市场+沪/深/创业板/科创板 共 5 行）。

    行口径对齐 em_board.fetch_market_flow_rt：{source, timestamp, main_net, main_pct,
    in_net, out_net, points, data}，data=该市场最近 10 个分钟点；
    另带 market/name 与 super/large/mid/small_net 分项净额（元，累计口径）。
    """
    rows = []
    for market, symbol, name in _MARKETS:
        row = _snap_row(market, symbol, name)
        min_rows = fetch_market_flow_min(market)["rows"]
        row["points"] = len(min_rows)
        row["data"] = min_rows[-10:]
        rows.append(row)
    return {"rows": rows}


def fetch_market_flow_daily(days: int = 120) -> Dict[str, Any]:
    """大盘资金流日线（全市场口径，主力净额）。

    返回 {"rows": [{date, main_net, main_pct, super_net, large_net, mid_net, small_net}]}
    —— 九方历史接口只给主力净额 netTurnover，分项/占比缺位留 None（宁缺勿假）。
    """
    data = _signed_get(_CAP_SVC, "/api/1/flow/history/net/list",
                       {"symbol": "000000", "market": "all",
                        "limit": max(1, int(days or 120)), "isNew": 1})
    rows = []
    for p in data or []:
        try:
            rows.append({
                "date": datetime.fromtimestamp(p["tradeDay"] / 1000, tz=_TZ_CN).strftime("%Y-%m-%d"),
                "main_net": float(p["netTurnover"]),
                "main_pct": None,
                "super_net": None,
                "large_net": None,
                "mid_net": None,
                "small_net": None,
            })
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        raise RuntimeError("九方智投资金流日线返回空")
    return {"rows": rows}


def fetch_sector_flow(indicator: str = "今日", board_type: str = "industry") -> Dict[str, Any]:
    """板块资金流排行（行口径对齐 em_board.fetch_sector_flow）。

    indicator: "今日"/"3日"/"5日"/"10日"（或 one/three/five/ten）—— 上游 sortType 是
    **周期窗口**不是升降序；board_type: industry(行业)/concept(概念)/region(地域)。
    返回 {"rows": [{name, code, change_pct, main_net, main_pct, super_net, large_net,
    mid_net, small_net, in_net, out_net, turnover, lead_stock, lead_pct}]}，
    九方不给领涨股/成交额 ⇒ lead_stock 等按 em 同 kind 先例置零值。
    """
    prod_type = _BOARD_TYPES.get(str(board_type or "industry").lower())
    if prod_type is None:
        raise RuntimeError("未知 board_type=%s（可选: industry/concept/region）" % board_type)
    key = str(indicator or "今日")
    if key not in _WINDOWS:
        raise RuntimeError("未知 indicator=%s（可选: 今日/3日/5日/10日）" % indicator)
    window = _WINDOWS[key]
    params: Dict[str, Any] = {"pageNum": 1, "pageSize": 50,
                              "prodType": prod_type, "sortField": "pure_in"}
    if window:
        params["sortType"] = window
    data = _signed_get(_SECTOR_SVC, "/api/1/pc/plate/block/sort/fund/flow/list", params)
    rows: List[Dict[str, Any]] = []
    for item in (data or {}).get("list") or []:
        nets = {
            "super_net": _num(item.get("super_grp_pure_in")),
            "large_net": _num(item.get("large_grp_pure_in")),
            "mid_net": _num(item.get("medium_grp_pure_in")),
            "small_net": _num(item.get("little_grp_pure_in")),
        }
        main_net = _num(item.get("pure_in"))
        total = abs(main_net) + sum(abs(v) for v in nets.values())
        row = {
            "name": item.get("name", ""),
            "code": item.get("prodCode", ""),
            "change_pct": round(_num(item.get("px_change_ratio")) / 100, 2),
            "main_net": main_net,
            "main_pct": round(main_net / total * 100, 2) if total > 0 else 0.0,
            "in_net": 0.0,
            "out_net": 0.0,
            "turnover": 0.0,
            "lead_stock": "",
            "lead_pct": 0.0,
        }
        row.update(nets)
        rows.append(row)
    return {"rows": rows}


def fetch_stock_flow_ranking(code: str = "HSA", period: str = "one",
                             sort_field: str = "main_net", sort_dir: str = "down",
                             limit: int = 50) -> Dict[str, Any]:
    """【新 kind stock_flow_ranking】个股资金流排行。

    code: HSA(沪深A股)/SHA/SZA/CYP/KCP；period: one/three/five/ten（窗口累计）；
    sort_field: main_net/super_net/large_net/mid_net/small_net/price/change_pct
    （或直接传上游驼峰名）；sort_dir: down/up。
    返回 {"rows": [{code, name, market, price, change_pct, main_net, super_net,
    large_net, mid_net, small_net}]}（元，窗口累计净额）。
    """
    period = str(period or "one").lower()
    if period not in ("one", "three", "five", "ten"):
        raise RuntimeError("未知 period=%s（可选: one/three/five/ten）" % period)
    sort_dir = "up" if str(sort_dir).lower() == "up" else "down"
    params = {
        "code": str(code or "HSA").upper(),
        "period": period,
        "sortField": _SORT_FIELDS.get(sort_field, sort_field),
        "sortType": sort_dir,
        "pageNo": 1,
        "pageSize": max(1, int(limit or 50)),
    }
    data = _signed_get(_CAP_SVC, "/api/1/stock/flow/period/ranking", params)
    rows: List[Dict[str, Any]] = []
    for item in (data or {}).get("list") or []:
        try:
            rows.append({
                "code": item.get("symbol", ""),
                "name": item.get("name", ""),
                "market": item.get("market", ""),
                "price": _num(item.get("lastPx")),
                "change_pct": round(_num(item.get("pxChangeRate")) * 100, 2),
                "main_net": _num(item.get("mainNetTurnover")),
                "super_net": _num(item.get("superNetTurnover")),
                "large_net": _num(item.get("largeNetTurnover")),
                "mid_net": _num(item.get("mediumNetTurnover")),
                "small_net": _num(item.get("littleNetTurnover")),
            })
        except (TypeError, ValueError):
            continue
    return {"rows": rows}


#: hisquote limit 仅接受固定档位（2026-12-24 实测：40/60/80 被拒）
_HIS_LIMITS = (50, 100, 200, 250, 300, 500, 1000)


def _get_token(timeout: float = 10) -> str:
    """游客 token（缓存至过期前 5 分钟）。hisquote 历史K线的 headers{token} 必需。"""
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


def _index_market_inst(code: Any) -> Tuple[str, str]:
    """指数代码 → (Market, Inst)，与 tencent 同规则（支持 "000001" / "000001.SH"）。"""
    from app.data_sources.normalizer import split_index_code
    base, exch = split_index_code(str(code))
    exch = (exch or "").lower()
    if exch not in ("sh", "sz"):
        exch = "sz" if base.startswith("399") else "sh"
    return exch, base


def _kline_row(bar: Dict[str, Any]) -> Dict[str, Any]:
    """K线 bar → index_kline 行（volume=股，对齐 tencent ×100 后口径）。"""
    ts = int(bar.get("Time") or bar.get("TradingDay") or 0)
    return {
        "date": datetime.fromtimestamp(ts, tz=_TZ_CN).strftime("%Y-%m-%d"),
        "open": float(bar.get("Open") or 0),
        "close": float(bar.get("Close") or 0),
        "high": float(bar.get("High") or 0),
        "low": float(bar.get("Low") or 0),
        "volume": float(bar.get("Volume") or 0),  # 股（上游原生单位）
    }


def _hisquote_kline(market: str, inst: str, limit: int = 250) -> List[Dict[str, Any]]:
    """hisquote KLINEB 日线历史（升序）。

    limit 仅接受固定档位（50/100/200/250/300/500/1000）：取 ≥ n 的最小档位，
    返回时自行切片到最后 n 根。
    """
    n = max(1, int(limit))
    n_req = next((L for L in _HIS_LIMITS if L >= n), 1000)
    params = {"market": market, "inst": inst, "period": "DAY", "starttime": 0,
              "endtime": 2524579200, "limit": -n_req,
              "servicetype": "KLINEB"}
    url = _INFO_SVC + "/infoapi/v2/hisquote/v2?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"token": _get_token(),
                                               "User-Agent": _HEADERS["User-Agent"],
                                               "Referer": _HEADERS["Referer"]})
    d = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
    if d.get("Code") not in (0, "0"):
        raise RuntimeError("九方智投 hisquote 报错(%s/%s): %s" % (market, inst, d.get("Msg")))
    kl = d.get("KlineData") or []
    if not kl:
        raise RuntimeError("九方智投 hisquote 无数据（%s/%s）" % (market, inst))
    return kl[-n:]


def _v30v2_bar(market: str, inst: str) -> Dict[str, Any]:
    """v30v2 当日实时K线 bar（含未收盘；无历史参数，单次仅 1 根）。"""
    params = {"Market": market, "Inst": inst, "ServiceType": "KLINE", "Period": "day"}
    data = _signed_get(_GMG_SVC, "/api/1/stock/quote/v30v2", params)
    kl = (data or {}).get("KlineData") or []
    if not kl:
        raise RuntimeError("九方智投 v30v2 无当日K线（%s/%s）" % (market, inst))
    return kl[0]


def fetch_index_quote(code: Optional[str] = None,
                      codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """指数实时快照（行口径对齐 tencent.fetch_index_quote）。

    每码 2 个请求：v30v2 当日实时K线（OHLC/量/额）+ hisquote 最后 2 根（前收）。
    单位：volume=**手**（上游股 ÷100）、amount=元；change/change_percent 对齐腾讯。
    code=/codes= 双入口对齐 run_batch 两分支；不传返回主要指数。
    """
    if not codes:
        codes = [code] if code else ["000001", "399001", "399006", "000300",
                                     "000905", "000688", "399005", "000016"]
    rows: List[Dict[str, Any]] = []
    for c in codes:
        mkt, inst = _index_market_inst(c)
        bar = _v30v2_bar(mkt, inst)
        hist = _hisquote_kline(mkt, inst, 2)
        today = int(bar.get("Time") or bar.get("TradingDay") or 0)
        # 前收：若 hisquote 末根已是今日 → 取其 PreClose，否则取末根 Close
        last = hist[-1]
        if int(last.get("Time") or last.get("TradingDay") or 0) >= today:
            last_close = float(last.get("PreClose") or 0)
        else:
            last_close = float(last.get("Close") or 0)
        price = float(bar.get("Close") or 0)
        rows.append({
            "code": inst,
            "name": _INDEX_NAMES.get(inst, ""),
            "price": price,
            "last_close": last_close,
            "open": float(bar.get("Open") or 0),
            "high": float(bar.get("High") or 0),
            "low": float(bar.get("Low") or 0),
            # 上游 bar 只带交易日零点，行情时点取取数时刻（对齐腾讯 v[30] 语义）
            "time": datetime.now(_TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
            "volume": round(float(bar.get("Volume") or 0) / 100, 2),  # 股 → 手
            "amount": float(bar.get("Amount") or 0),                  # 元
            "change": round(price - last_close, 4) if last_close else 0.0,
            "change_percent": round((price - last_close) / last_close * 100, 4)
                               if last_close else 0.0,
        })
    return {"rows": rows}


def fetch_index_kline(code: str, timeframe: str = "1D", limit: int = 250) -> Dict[str, Any]:
    """指数日K线（行口径对齐 tencent.fetch_index_kline，volume=股）。

    hisquote KLINEB 为主；盘中会额外补 v30v2 当日实时K线（上游历史不含当日未收盘），
    与 tencent（当日 bar 实时）口径对齐。timeframe 非 1D → NotSupported（同 tencent）。
    limit 上游实测 -250 约 1 年；本函数限 1~1000。
    """
    from app.data_sources.normalizer import normalize_chart_timeframe
    from app.data_sources.dispatch import NotSupported
    if normalize_chart_timeframe(timeframe) != "1D":
        return NotSupported("index_kline/%s" % timeframe)
    n = max(1, min(int(limit or 250), 1000))
    mkt, inst = _index_market_inst(code)
    bars = _hisquote_kline(mkt, inst, n)
    rows = [_kline_row(b) for b in bars]
    try:  # 补当日实时 bar（已收盘时同日覆盖，幂等）
        bar = _v30v2_bar(mkt, inst)
        row = _kline_row(bar)
        if rows and row["date"] < rows[-1]["date"]:
            pass  # 异常回退：历史更长则不补
        elif not rows or row["date"] > rows[-1]["date"]:
            rows.append(row)
        else:
            rows[-1] = row
    except Exception as e:  # 盘中接口抖动不阻断历史K线
        logger.warning("[jfzt] index_kline 当日 bar 补齐失败(%s): %s", code, e)
    return {"rows": rows[-n:]}


from app.data_sources.provider_index import register  # noqa: E402


@register
class JfztIndexProvider:
    name = "jfzt"
    priority = 55          # 东财(40)/zzshare(45)/akshare(50) 之后，作资金流补充/兜底源
    markets = {"CNStock"}
    capabilities = {
        "market_flow_rt": fetch_market_flow_rt,
        "market_flow_daily": fetch_market_flow_daily,
        "sector_flow": fetch_sector_flow,
        "market_flow_min": fetch_market_flow_min,
        "stock_flow_ranking": fetch_stock_flow_ranking,
        "index_quote": fetch_index_quote,
        "index_kline": fetch_index_kline,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
