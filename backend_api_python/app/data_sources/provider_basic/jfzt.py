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

from app.data_sources.normalizer import build_stock_basic_row, strip_market_prefix
from app.utils.logger import get_logger

logger = get_logger(__name__)

_GMG = "https://api.9fzt.com/gw/go-gmg-quote-server"
_SECTOR = "https://api.9fzt.com/gw/rjhy-quote-sector"
_PATH = "/api/1/stock/tradingdays"

_CONCEPT_BOARDS = "/api/1/pc/plate/block/sort/fund/flow/list"
_BOARD_STOCKS = "/api/1/pc/plate/block/stock/group"

#: 签名密钥（前端网关 chunk 提取，与 provider_index/jfzt.py 同源）
_SIGN_KEY = "dac3ef6859f44e439c88cbc28d65880a"

_TZ_CN = timezone(timedelta(hours=8))
_NAME_CACHE: Dict[str, Any] = {"map": {}, "ts": 0.0}

_HEADERS = {
    "appcode": "9fztgw",
    "clienttype": "h5",
    "serverId": "200",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/117.0.0.0 Safari/537.36",
    "Referer": "https://stock.9fzt.com/",
}


def _signed_get(path: str, params: Dict[str, Any],
                base: str = _GMG, timeout: float = 10) -> Any:
    """签名 GET，返回信封 payload。

    两种信封共存（2026-12-24 实测）：gmg 系 {Code:"0000",data} / rjhy-* 系
    {code:1,data}；成功码 ∈ {1,"1",0,"0","0000",200,"200"}，payload 取
    data/Data/QuoteData 首个命中键。失败 raise（不伪装空数据）。
    """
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


def fetch_trading_calendar() -> Dict[str, Any]:
    """A股交易日历（整表无参，对齐 kind `trading_calendar`）。

    返回 {"rows": [{date, is_trading_day: True}, ...]}（升序）。
    上游单次最多 5000 个交易日；2010 年前数据为“全部工作日”不可信，
    仅输出 2010-01-01 以后（详见模块 docstring 实测记录）。
    sh/sz 两市场实测同一张日历，取 market=sh 即可。
    """
    stamps = _signed_get(_PATH, {"limit": 5000, "market": "sh"})
    if not isinstance(stamps, list) or not stamps:
        raise ValueError("九方智投交易日历返回空")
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


def _concept_boards(prod_type: str = "GN") -> List[tuple]:
    """全部板块清单 [(prodCode, 板块名), ...]（GN 概念 / HY 行业 / DY 地域，按页拉全）。"""
    boards: List[tuple] = []
    for page in range(1, 40):
        d = _signed_get(_CONCEPT_BOARDS,
                        {"prodType": prod_type, "pageNum": page, "pageSize": 50,
                         "sortField": "pure_in"}, base=_SECTOR)
        lst = (d or {}).get("list") or []
        for it in lst:
            code = str(it.get("prodCode") or "")
            name = str(it.get("name") or "")
            if code and name:
                boards.append((code, name))
        if len(lst) < 50:
            break
    return boards


def _board_members(prod_code: str, hq: str = "GN") -> List[str]:
    """板块成分股代码列表（hqTypeCode: GN/HY/DY）。"""
    d = _signed_get(_BOARD_STOCKS,
                    {"hqTypeCode": hq, "prodCode": prod_code, "sortFlag": "true",
                     "sortFields": "pxChangeRate", "simPageSize": "yes",
                     "pageSize": 500, "pageNum": 1}, base=_SECTOR)
    out: List[str] = []
    for m in (d or {}).get("sortProdGrp") or []:
        code = strip_market_prefix(str(m.get("prodCode") or ""))
        if len(code) == 6 and code.isdigit():
            out.append(code)
    return out


def fetch_stock_concepts() -> Dict[str, Any]:
    """全市场 个股→概念 映射（stock_concepts）→ {"rows": [{code, concepts}, ...]}。

    2026-12-24 补齐（原 capabilities 引用未定义函数，取数即 NameError）。
    九方链路（同日实测破出的板块详情页接口）：
      1) `plate/block/sort/fund/flow/list {prodType:"GN"}` 翻页取全部概念板块（395 个）；
      2) `plate/block/stock/group {hqTypeCode:"GN", prodCode}` 取成分股；
      3) 反向聚合 code → 概念名**逗号分隔字符串**（对齐 em_basic.stock_tags.concepts
         与 basicinfo_db.stock_basic_info.concepts 存储格式），按 code 升序。
    单概念成分股失败只告警跳过（不拖垮整批）；全空才 raise。
    ⚠ 代价：约 400 个请求/次（395 板块 × 1），建议缓存后离线灌库。
    """
    boards = _concept_boards("GN")
    if not boards:
        raise RuntimeError("九方概念板块清单返回空")
    concepts_by_code: Dict[str, List[str]] = {}
    for prod_code, name in boards:
        try:
            members = _board_members(prod_code)
        except Exception as e:
            logger.warning("[jfzt] stock_concepts 概念 %s(%s) 成分股失败: %s", name, prod_code, e)
            continue
        for code in members:
            names = concepts_by_code.setdefault(code, [])
            if name not in names:
                names.append(name)
    if not concepts_by_code:
        raise RuntimeError("九方 stock_concepts 解析后为空")
    rows = [{"code": code, "concepts": ",".join(names)}
            for code, names in sorted(concepts_by_code.items())]
    return {"rows": rows}


def _market_snapshot() -> Dict[str, Dict[str, Any]]:
    """全市场快照 {code: {name, last, mv}}（shszstocksort；⚠ 必须带 pageSize）。

    ⚠ Prod_name 是**4 字截断的显示名**（广汇能源→广汇能，2026-12-25 与 cninfo
    对拍揪出），仅作兑底；全名用 _name_map()。
    """
    d = _signed_get("/api/1/stock/quotes/shszstocksort",
                    {"pageNo": 1, "pageSize": 6000}, base=_GMG) or {}
    out: Dict[str, Dict[str, Any]] = {}
    for it in d.get("Stocks") or []:
        code = str(it.get("Market_Symbol") or "").strip()
        if len(code) == 6 and code.isdigit():
            out[code] = {
                "name": str(it.get("Prod_name") or "").strip(),
                "last": float(it.get("Last_px") or 0),
                "mv": float(it.get("Market_value") or 0),  # 总市值(元)
            }
    if not out:
        raise RuntimeError("九方全市场快照返回空")
    return out


def _name_map() -> Dict[str, str]:
    """code→**全名**（HY 行业板块遍历建映射，~50 请求，60s 缓存）。

    shszstocksort 的 Prod_name 是 4 字截断显示名（贵州茅台/宁德时代等恰好 4 字
    掩盖了问题，广汇能源→广汇能 等被 cninfo 对拍揪出）；`block/stock/group`
    的 prodName 是全名。HY 板块遍历可覆盖全市场（stock_tags 实测 industry 覆盖
    5585/5585）。
    """
    now = time.time()
    if _NAME_CACHE["map"] and now - _NAME_CACHE["ts"] < 60:
        return _NAME_CACHE["map"]
    out: Dict[str, str] = {}
    for prod_code, _ in _concept_boards("HY"):
        try:
            d = _signed_get(_BOARD_STOCKS,
                            {"hqTypeCode": "HY", "prodCode": prod_code, "sortFlag": "true",
                             "sortFields": "pxChangeRate", "simPageSize": "yes",
                             "pageSize": 500, "pageNum": 1}, base=_SECTOR) or {}
        except Exception as e:
            logger.warning("[jfzt] name_map 板块 %s 失败: %s", prod_code, e)
            continue
        for m in d.get("sortProdGrp") or []:
            code = str(m.get("prodCode") or "")
            name = str(m.get("prodName") or "").strip()
            if len(code) == 6 and code.isdigit() and name:
                out[code] = name
    if not out:
        raise RuntimeError("九方全名映射构建为空")
    _NAME_CACHE["map"], _NAME_CACHE["ts"] = out, now
    return out


def fetch_stock_basic() -> Dict[str, Any]:
    """A股代码-名称清单（stock_basic）→ {"rows": [{code, name}, ...]}。

    行构建走 normalizer.build_stock_basic_row（与同族 akshare/cninfo 版一致）；
    码表 = shszstocksort 单请求全市场，**名称 = _name_map 全名**（快照名 4 字截断）。
    ⚠ 名称完整性受上游显示名风格限制（部分仍 4 字截断/带标记），干净证券简称
    以 cninfo/本地库为准（本源 priority=35，多源合并时通常不命中的就是兑底）。
    """
    snap = _market_snapshot()
    names = _name_map()
    rows = [build_stock_basic_row(code, names.get(code) or v["name"])
            for code, v in sorted(snap.items()) if (names.get(code) or v["name"])]
    if not rows:
        raise RuntimeError("九方 stock_basic 返回空")
    return {"rows": rows}


def fetch_stock_tags() -> Dict[str, Any]:
    """全市场个股 行业/概念/省份/股本 → {code, industry, concepts, province,
    total_shares, circ_shares}（行契约对齐 em_basic.fetch_stock_tags）。

    链路：`block/stock/group` 遍历 HY(行业)/GN(概念)/DY(地域) 全部板块反向聚合
    （~500 板块请求，与 fetch_stock_concepts 同链路）；股本 = shszstocksort
    总市值/现价（股）。省份值去“板块”后缀（“浙江板块”→“浙江”）。
    ⚠ circ_shares 上游无流通股本字段 ⇒ None（宁缺勿假，不伪造 0）；
    多板块归属用逗号拼接（同 em_basic.concepts 格式）。
    """
    snap = _market_snapshot()
    tags: Dict[str, Dict[str, List[str]]] = {}

    def _slot(code: str) -> Dict[str, List[str]]:
        return tags.setdefault(code, {"industry": [], "concepts": [], "province": []})

    for hq, prod_type, key in (("HY", "HY", "industry"),
                               ("GN", "GN", "concepts"),
                               ("DY", "DY", "province")):
        for prod_code, name in _concept_boards(prod_type):
            if key == "province":
                name = name[:-2] if name.endswith("板块") else name
            try:
                members = _board_members(prod_code, hq)
            except Exception as e:
                logger.warning("[jfzt] stock_tags 板块 %s(%s) 成分失败: %s", name, prod_code, e)
                continue
            for code in members:
                bucket = _slot(code)[key]
                if name not in bucket:
                    bucket.append(name)
    if not tags:
        raise RuntimeError("九方 stock_tags 反向聚合为空")
    rows: List[Dict[str, Any]] = []
    for code in sorted(tags):
        snap_row = snap.get(code) or {}
        last, mv = snap_row.get("last") or 0, snap_row.get("mv") or 0
        rows.append({
            "code": code,
            "industry": ",".join(tags[code]["industry"]),
            "concepts": ",".join(tags[code]["concepts"]),
            "province": ",".join(tags[code]["province"]),
            "total_shares": round(mv / last, 2) if last else None,
            "circ_shares": None,
        })
    return {"rows": rows}


from app.data_sources.provider_basic import register  # noqa: E402


@register
class JfztBasicProvider:
    name = "jfzt"
    priority = 35          # akshare(50)/zzshare 计划退役（2026-12-24 用户裁定），前移替补
    markets = {"CNStock"}
    capabilities = {
        "trading_calendar": lambda **kw: fetch_trading_calendar(),
        "stock_concepts": lambda **kw: fetch_stock_concepts(),
        "stock_basic": lambda **kw: fetch_stock_basic(),
        "stock_tags": lambda **kw: fetch_stock_tags(),
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
