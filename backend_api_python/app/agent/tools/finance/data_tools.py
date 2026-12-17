# -*- coding: utf-8 -*-
"""
Data tools — real-time quotes, K-lines, stock info, market indices.
Wraps DataSourceFactory into OpenAI-function-callable tools.
"""
from __future__ import annotations
from typing import Union

import json
import os
from ...log import logger
from typing import Any, Dict, List, Optional

from ._analysis_utils import _get_ds, _truncated_codes
from ...utils.md_format import _batch_execute, _to_md
from .._provider import ToolResult
from datetime import datetime

# 指数行情 / 市场概览


def _get_market_indices() -> Union[dict, ToolResult]:
    """指数行情：返回上证/深证/创业板/科创/北证五大指数的价格、涨跌幅、成交量。
    """
    from app.market_cn.index import get_index_realtime as _get
    try:
        data = _get()
        return {"count": len(data), "indices": data,
                "source": "market_cn.index.get_index_realtime",
                "as_of": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    except Exception as e:
        logger.warning("_get_market_indices failed: %s", e)
        return ToolResult(success=False, error=str(e))

def _market_overview() -> dict:
    """市场概览：市场情绪指数、主力资金流向、指数涨跌概况。不含北向资金字段（北向实时
    披露已停，属数据源性死亡而非临时故障；日级历史 get_northbound_daily 不受影响）。

    注意字段语义：up_count/down_count 是两大指数（上证/深成）的涨跌抽样，不是全市场
    涨跌家数——全市场维度请用 get_index_quote 汇总。
    单源失败则该键缺失；source 键标注实际取到的数据源列表。
    """
    result = {}
    sources: List[str] = []

    # 指数行情 → 涨跌概况（仅两大指数抽样，非全市场）
    try:
        from app.market_cn.index import get_index_realtime
        indices = get_index_realtime(["000001", "399001"])
        up = sum(1 for i in (indices or []) if i.get("change_percent", 0) > 0)
        down = sum(1 for i in (indices or []) if i.get("change_percent", 0) < 0)
        result["up_count"] = up
        result["down_count"] = down
        sources.append("index_realtime")
    except Exception:
        pass

    # 情绪指数
    try:
        from app.market_cn.fear_greed_index import fear_greed_index
        fg = fear_greed_index()
        result["emotion"] = int(fg.get("composite_score", 50))
        if fg.get("label"):
            result["emotion_label"] = str(fg["label"])
        sources.append("fear_greed_index")
    except Exception:
        pass

    # 主力资金流（口径：新浪「行业板块主力净额」之和；与 market_flow(view="data")
    #   的 EM fflow「沪深两市主力（超大+大单）」不是同一口径，方向可相反，禁止互证）
    try:
        from app.market_cn.index import get_market_fund_flow_realtime
        mf = get_market_fund_flow_realtime()
        _src = str(mf.get("source") or "")
        if _src and _src != "none" and mf.get("main_net") is not None:
            result["main_net_yi"] = round(float(mf["main_net"]) / 1e8, 2)
            result["main_pct"] = round(float(mf.get("main_pct") or 0), 2)
            result["main_net_yi_source"] = _src
            result["main_net_yi_caliber"] = "行业板块主力净额之和（新浪口径，非沪深两市全市场主力）"
            result["main_net_yi_fetched_at"] = mf.get("timestamp")
            sources.append("market_fund_flow_realtime")
        # source=none / main_net 缺失 → 不给键（缺失不回落 0，项目铁律）
    except Exception:
        pass

    result["source"] = sources
    return result

# Tool functions

def resolve_stock(keyword: str, market: str = "CNStock", limit: int = 0) -> Union[Dict[str, Any], ToolResult]:
    """股票名称/代码双向解析。输入名称返回代码，输入代码返回名称，支持模糊搜索。

    Args:
        keyword: 搜索关键词（中文名称、代码、简拼等）
        market: 市场，默认 CNStock
        limit: 返回数量上限，默认0（0=全量，上限50）
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return ToolResult(success=False, error="搜索关键词不能为空", metadata={"retriable": False})
    # H3 修复（2026-12-17 审计）：market 参数诚实化——底层 search_stocks 只查 A 股
    # stock_basic_info 表，market=HK/US 等并无对应检索能力。旧实现 market 只进返回
    # 项的显示兜底（m.get("market_cn", market)）⇒ 参数撒谎：传 market="HK" 实际仍搜
    # A 股。非 CNStock 明确报错（本工具仅支持 A 股），不再静默返回 CNStock 数据。
    if str(market or "CNStock").strip() not in ("", "CNStock", "cnstock", "CN", "A股"):
        return ToolResult(success=False,
                          error=f"resolve_stock 仅支持 A 股（stock_basic_info 表）；"
                               f"market={market!r} 无检索能力。请用 A 股代码/名称查询。",
                          metadata={"retriable": False})
    if limit and limit > 0:      # R9：0=全量，只对显式正数做 [1,50] 钳制
        limit = min(max(limit, 1), 50)
    try:
        from app.utils.basicinfo_db import get_stock_basic_db
        matches = get_stock_basic_db().search_stocks(keyword, limit=limit)
        items = [
            {"code": m["symbol"], "name": m.get("name", ""), "market": "CNStock"}
            for m in matches
        ]
        if len(items) == 1:
            return items[0]
        return {"count": len(items), "data": items}
    except Exception as e:
        logger.error("resolve_stock(%s) failed: %s", keyword, e)
        return ToolResult(success=False, error=str(e), metadata={"retriable": False})



# 核心字段集（Agent 日常分析最常用的 ~15 个字段）
_STOCK_INFO_CORE_FIELDS = {
    "stock_code", "name", "industry", "concepts",
    "price", "change_pct",
    "pe_ratio", "pe_ttm", "pe_static", "pb_ratio",
    "market_cap", "mcap_yi", "float_market_cap", "float_mcap_yi",
    "roe", "eps", "bvps",
    "total_shares", "circ_shares",
    "turnover_pct", "vol_ratio",
    "list_date", "main_business",
    "source", "market_cn",
}
def _filter_stock_info(info: Dict[str, Any], detail: bool = False) -> Dict[str, Any]:
    """过滤股票信息，去除 None 值；非 detail 模式只保留核心字段。"""
    if not isinstance(info, dict):
        return info
    # error 直接透传，不过滤
    if "error" in info:
        return info
    if detail:
        return {k: v for k, v in info.items() if v is not None}
    return {k: v for k, v in info.items() if v is not None and k in _STOCK_INFO_CORE_FIELDS}

# tushare 名: stock_basic
def _stock_info(codes: str, detail: bool = True) -> Union[Dict[str, Any], ToolResult]:
    """股票基本信息：名称、行业、价格、PE/PB、市值、ROE、EPS、股本等；detail=true（默认）
    返回完整 50+ 字段（含利润表/资产负债表/现金流/股东/杜邦口径），false 只给核心 15 字段。
    工具结果全量落盘、上下文只读窗口 ⇒ 默认给全量，模型按需取用，不必多轮补查。

    Args:
        codes: 多股用逗号分隔
        detail: true=完整（默认，50+字段）；false=精简核心字段（省窗口，按需选）
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    # 缓存检查已移除：basicinfo_db 本地快读 + HTTP 5s 竞赛替代

    def _one(stock_code: str) -> Union[Dict[str, Any], ToolResult]:
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
        from app.data_sources.normalizer import strip_market_prefix

        sym = strip_market_prefix(stock_code)

        # 1) basicinfo_db 本地快读（毫秒级）
        db_result: Dict[str, Any] = {}
        try:
            from app.utils.basicinfo_db import get_stock_basic_db
            db = get_stock_basic_db()
            stock = db.get_stock(sym)
            if stock:
                db_result = {"stock_code": sym}
                for fld in ("name", "industry", "total_shares", "circ_shares",
                            "market_cn", "list_date"):
                    val = stock.get(fld)
                    if val is not None and val != "":
                        db_result[fld] = val
                concepts_str = stock.get("concepts", "")
                if concepts_str:
                    db_result["concepts"] = [c.strip() for c in concepts_str.split(",") if c.strip()]
                db_result["source"] = "basicinfo_db"
        except Exception as e:
            logger.warning("_stock_info(%s) basicinfo_db failed: %s", stock_code, e)

        # 2) HTTP 实时拉取（5s 超时竞赛）
        def _http_fetch() -> Dict[str, Any]:
            # 数据源原生
            try:
                ds = _get_ds("CNStock")
                if hasattr(ds, "get_stock_info"):
                    info = ds.get_stock_info(stock_code)
                    if isinstance(info, dict) and not info.get("error"):
                        return info
                    elif isinstance(info, str):
                        try:
                            parsed = json.loads(info)
                            if isinstance(parsed, dict):
                                return parsed
                        except (ValueError, TypeError):
                            pass
            except (NotImplementedError, Exception) as e:
                logger.debug("_stock_info(%s) datasource failed: %s", stock_code, e)

            # cn_stock_info 兜底
            try:
                from app.utils.cn_stock_info import get_cn_stock_info
                info = get_cn_stock_info(stock_code)
                if info and not info.get("error"):
                    return info
            except Exception as e:
                logger.debug("_stock_info(%s) cn_stock_info failed: %s", stock_code, e)
            # 兜底链全空：空 dict 由上层判「无法获取」（非 except 内 return，R11 豁免）
            return {}

        # DB 不再存 pe_ratio/pb_ratio，HTTP 竞赛仅用于 DB 未命中时兜底
        # DB 命中（有 name）→ 跳过 20s 大竞赛，实时估值由腾讯 3s 补全负责
        # DB 未命中 → 走完整 HTTP 竞赛兜底
        _needs_http = not db_result or not db_result.get("name")
        _http_timeout = int(os.getenv("STOCK_INFO_HTTP_TIMEOUT", "20"))

        http_result: Dict[str, Any] = {}
        if _needs_http:
            _pool = ThreadPoolExecutor(max_workers=1)
            try:
                future = _pool.submit(_http_fetch)
                http_result = future.result(timeout=_http_timeout)
            except FuturesTimeout:
                logger.info("_stock_info(%s) HTTP %ds 超时，使用 basicinfo_db", stock_code, _http_timeout)
            except Exception as e:
                logger.debug("_stock_info(%s) HTTP fetch error: %s", stock_code, e)
            finally:
                _pool.shutdown(wait=False)

        # 3) 合并：basicinfo_db 为底，HTTP 补充新字段
        result = {**db_result, **{k: v for k, v in http_result.items() if v is not None}}

        if not result:
            return ToolResult(success=False, error=f"无法获取 {stock_code} 的基本面信息", metadata={"retriable": False})

        if http_result:
            result["source"] = "http"
        # else: 保持 basicinfo_db source

        # 数据时间戳（as_of）：本次取数时刻，供下游时效判定（R6）
        result.setdefault("as_of", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        # 4) 腾讯实时估值补全（3s 超时保护）
        try:
            def _tencent_fetch():
                return _tencent_quote_raw([sym])
            _tpool = ThreadPoolExecutor(max_workers=1)
            try:
                tq = _tpool.submit(_tencent_fetch).result(timeout=3)
            finally:
                _tpool.shutdown(wait=False)
            q = tq.get(sym)
            if q:
                result.setdefault("price", q.get("price"))
                result.setdefault("change_pct", q.get("change_pct"))
                if q.get("pe_ttm"):
                    result["pe_ttm"] = q["pe_ttm"]
                if q.get("pe_static"):
                    result["pe_static"] = q["pe_static"]
                if q.get("pb"):
                    result["pb"] = q["pb"]
                if q.get("mcap_yi"):
                    result["mcap_yi"] = q["mcap_yi"]
                if q.get("float_mcap_yi"):
                    result["float_mcap_yi"] = q["float_mcap_yi"]
                if q.get("turnover_pct") is not None:
                    result["turnover_pct"] = q["turnover_pct"]
                if q.get("vol_ratio") is not None:
                    result["vol_ratio"] = q["vol_ratio"]
                if q.get("amplitude_pct") is not None:
                    result["amplitude_pct"] = q["amplitude_pct"]
                if q.get("amount_wan"):
                    result["amount_wan"] = q["amount_wan"]
                if q.get("limit_up"):
                    result["limit_up"] = q["limit_up"]
                if q.get("limit_down"):
                    result["limit_down"] = q["limit_down"]
        except FuturesTimeout:
            logger.info("_stock_info(%s) 腾讯估值 3s 超时，跳过补全", stock_code)
        except Exception as e:
            logger.debug("_stock_info(%s) 腾讯估值补全跳过: %s", stock_code, e)

        # 5) ROE / EPS / BVPS 补全 + PE/PB 本地计算
        # _sina_finance 0.75s 即含 ROE/EPS/bvps
        # EPS/BVPS 不再丢弃——用 price/eps 算 PE、price/bvps 算 PB
        if not result.get("roe") or not result.get("eps") or not result.get("bvps"):
            try:
                def _fin_fetch():
                    from app.utils.cn_stock_info import get_cn_stock_info
                    return get_cn_stock_info(sym) or {}
                _rpool = ThreadPoolExecutor(max_workers=1)
                try:
                    _fin = _rpool.submit(_fin_fetch).result(timeout=4)
                finally:
                    _rpool.shutdown(wait=False)
                if _fin and not _fin.get("error"):
                    result.setdefault("roe", _fin.get("roe"))
                    result.setdefault("eps", _fin.get("eps"))
                    result.setdefault("bvps", _fin.get("bvps"))
            except FuturesTimeout:
                logger.debug("_stock_info(%s) 财务指标补全 4s 超时", stock_code)
            except Exception as e:
                logger.debug("_stock_info(%s) 财务指标补全跳过: %s", stock_code, e)

        # 5b) PE/PB 本地计算（腾讯没给时用 price÷eps/bvps 算）
        _px = result.get("price")
        if _px and not result.get("pe_ttm") and result.get("eps"):
            if result["eps"] > 0:
                result["pe_ttm"] = round(_px / result["eps"], 2)
        if _px and not result.get("pb") and result.get("bvps"):
            if result["bvps"] > 0:
                result["pb"] = round(_px / result["bvps"], 2)

        # 5c) 换手率/总市值 fallback（腾讯没给时用 mootdx 本地算）
        if not result.get("turnover_pct"):
            try:
                from app.market_cn.tape import get_realtime_turnover
                _tr = get_realtime_turnover(sym)
                if isinstance(_tr, dict) and _tr.get("turnover_rate") is not None:
                    result["turnover_pct"] = _tr["turnover_rate"]
            except Exception as e:
                logger.debug("_stock_info(%s) 换手率 fallback 跳过: %s", stock_code, e)

        if not result.get("mcap_yi") and _px and result.get("total_shares"):
            # 总市值(亿) = 价格 × 总股本(股) / 1e8
            result["mcap_yi"] = round(_px * result["total_shares"] / 1e8, 2)
        if not result.get("float_mcap_yi") and _px and result.get("circ_shares"):
            # 流通市值(亿) = 价格 × 流通股本(股) / 1e8
            result["float_mcap_yi"] = round(_px * result["circ_shares"] / 1e8, 2)

        return result

    if len(code_list) == 1:
        from .._provider import as_code_envelope
        one = _filter_stock_info(_one(code_list[0]), detail)
        _NUM_KEYS = ("pe_ratio", "pb_ratio", "market_cn", "mcap_yi", "float_mcap_yi",
                     "roe", "price", "change_pct", "pe_ttm", "pe_static", "turnover_pct",
                     "vol_ratio", "total_shares", "circ_shares")
        for _k in _NUM_KEYS:
            if _k in one and one[_k] is not None and not isinstance(one[_k], (int, float)):
                try:
                    one[_k] = float(one[_k])
                except Exception:
                    pass
        return as_code_envelope(code_list[0], one)

    results = {}
    for code in code_list:
        try:
            results[code] = _filter_stock_info(_one(code), detail)
        except Exception as e:
            results[code] = {"error": str(e)}
    return {"count": len(results), "data": results}

# 腾讯财经批量行情（内部共用）

def _strip_prefix(s):
    from app.data_sources.normalizer import strip_market_prefix
    return strip_market_prefix(s)

def _tencent_quote_raw(codes: list) -> dict:
    """腾讯财经批量行情原始接口。返回 {code: {全部字段dict}}。"""
    import urllib.request

    prefixed = []
    for c in codes:
        c = _strip_prefix(c)
        #  修复：旧逻辑把 000/001 开头的深市主板股映射成 sh 前缀
        # （如 000858 五粮液 → sh000858），腾讯对不存在标的返回错位字段，
        # 解析出 price=13765/pb=0 的坏数据。市场前缀统一按 normalizer 规则：
        # 沪市 6/9/5 开头 → sh；北交所 8/4 开头 → bj；其余（深市 0/2/3）→ sz。
        if c.startswith(("6", "9", "5")):
            prefixed.append(f"sh{c}")
        elif c.startswith(("8", "4")):
            prefixed.append(f"bj{c}")
        else:
            prefixed.append(f"sz{c}")

    url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0")
    resp = urllib.request.urlopen(req, timeout=10)
    data = resp.read().decode("gbk")

    result = {}
    for line in data.strip().split(";"):
        if not line.strip() or "=" not in line or '"' not in line:
            continue
        key = line.split("=")[0].split("_")[-1]
        vals = line.split('"')[1].split("~")
        if len(vals) < 53:
            continue
        code = key[2:]
        # 行情时点：vals[30]=YYYYMMDDHHMMSS（同 provider_index/tencent 的 v[30]）。
        # 此前本函数未解析 → ETF 通道无 time → 上层 as_of/stale 无从生成（解析丢失，非源缺失）。
        _ts = str(vals[30] or "").strip() if len(vals) > 30 else ""
        time_s = None
        if len(_ts) == 14 and _ts.isdigit():
            time_s = "%s-%s-%s %s:%s:%s" % (_ts[0:4], _ts[4:6], _ts[6:8],
                                            _ts[8:10], _ts[10:12], _ts[12:14])
        result[code] = {
            "name":           vals[1],
            "time":           time_s,
            "price":          float(vals[3]) if vals[3] else 0,
            "last_close":     float(vals[4]) if vals[4] else 0,
            "open":           float(vals[5]) if vals[5] else 0,
            "buy_vol":        float(vals[6]) if vals[6] else 0,
            "sell_vol":       float(vals[7]) if vals[7] else 0,
            "bid1_price":     float(vals[9]) if vals[9] else 0,
            "bid1_vol":       float(vals[10]) if vals[10] else 0,
            "bid2_price":     float(vals[11]) if vals[11] else 0,
            "bid2_vol":       float(vals[12]) if vals[12] else 0,
            "bid3_price":     float(vals[13]) if vals[13] else 0,
            "bid3_vol":       float(vals[14]) if vals[14] else 0,
            "bid4_price":     float(vals[15]) if vals[15] else 0,
            "bid4_vol":       float(vals[16]) if vals[16] else 0,
            "bid5_price":     float(vals[17]) if vals[17] else 0,
            "bid5_vol":       float(vals[18]) if vals[18] else 0,
            "ask1_price":     float(vals[19]) if vals[19] else 0,
            "ask1_vol":       float(vals[20]) if vals[20] else 0,
            "ask2_price":     float(vals[21]) if vals[21] else 0,
            "ask2_vol":       float(vals[22]) if vals[22] else 0,
            "ask3_price":     float(vals[23]) if vals[23] else 0,
            "ask3_vol":       float(vals[24]) if vals[24] else 0,
            "ask4_price":     float(vals[25]) if vals[25] else 0,
            "ask4_vol":       float(vals[26]) if vals[26] else 0,
            "ask5_price":     float(vals[27]) if vals[27] else 0,
            "ask5_vol":       float(vals[28]) if vals[28] else 0,
            "change_amt":     float(vals[31]) if vals[31] else 0,
            "change_pct":     float(vals[32]) if vals[32] else 0,
            "high":           float(vals[33]) if vals[33] else 0,
            "low":            float(vals[34]) if vals[34] else 0,
            "amount_wan":     float(vals[37]) if vals[37] else 0,
            "turnover_pct":   float(vals[38]) if vals[38] else 0,
            "pe_ttm":         float(vals[39]) if vals[39] else 0,
            "amplitude_pct":  float(vals[43]) if vals[43] else 0,
            "mcap_yi":        float(vals[44]) if vals[44] else 0,
            "float_mcap_yi":  float(vals[45]) if vals[45] else 0,
            "pb":             float(vals[46]) if vals[46] else 0,
            "limit_up":       float(vals[47]) if vals[47] else 0,
            "limit_down":     float(vals[48]) if vals[48] else 0,
            "vol_ratio":      float(vals[49]) if vals[49] else 0,
            "pe_static":      float(vals[52]) if vals[52] else 0,
        }
    return result

# 五档盘口

def _order_book_quote(codes: str) -> Union[dict, ToolResult]:
    """内部：五档盘口（买卖各 5 档价格与挂单量，含最新价/涨跌幅）；对外走 get_realtime_quote(include_order_book=True)。

    ⚠ **不含**换手率/PE/市值（描述是唯一进 LLM 的契约，写了就等于教模型去承诺
    拿不到的数据）。要这些口径用 `stock_profile`（info.turnover_pct/pe_ttm/pb/mcap_yi）。

    Args:
        codes: 多股用逗号分隔
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    def _one(stock_code: str) -> dict:
        code = _strip_prefix(stock_code)
        try:
            from app.market_cn.tape import get_order_book as _get_order_book
            result = _get_order_book(code)
            if "error" in result:
                return {"stock_code": code, "error": result["error"]}
            return result
        except Exception as e:
            logger.warning("_order_book_quote(%s) failed: %s", code, e)
            return {"stock_code": code, "error": str(e)}

    return _batch_execute(_one, code_list)

# 指数/ETF行情

def _get_index_etf_quote(codes: str) -> Union[dict, ToolResult]:
    """指数/ETF行情：返回价格、涨跌幅、成交量，支持上证/深证/创业板/沪深300及对应ETF。

    Args:
        codes: 逗号分隔的代码，如 "000001,000300,399006,510050"
               指数：000001(上证) 399001(深证) 000300(沪深300) 399006(创业板)
               ETF：510050(上证50) 510300(沪深300) 159919(沪深300) 512880(证券)
    """
    code_list = [_strip_prefix(c.strip()) for c in codes.split(",") if c.strip()]
    if not code_list:
        return ToolResult(success=False, error="请提供至少一个代码")

    try:
        data = _tencent_quote_raw(code_list)
        results = []
        for code in code_list:
            q = data.get(code)
            if q:
                results.append({
                    "code": code,
                    "name": q["name"],
                    "price": q["price"],
                    "change_pct": q["change_pct"],
                    "change_amt": q["change_amt"],
                    "high": q["high"],
                    "low": q["low"],
                    "amount_wan": q["amount_wan"],
                    "open": q["open"],
                    "last_close": q["last_close"],
                    # 行情时点（_tencent_quote_raw 解析 vals[30]），供 index_tools 盖章 as_of/stale
                    "time": q.get("time"),
                })
            else:
                results.append({"code": code, "error": "未获取到数据"})
        _r = {"total": len(results), "quotes": results}
        return _r
    except Exception as e:
        logger.warning("_get_index_etf_quote(%s) failed: %s", codes, e)
        return ToolResult(success=False, error=str(e))

# 基本面摘要（从 capital_tools.py 合并）

def _safe_float(v, default=0.0):
    from app.data_sources.normalizer import safe_float
    return safe_float(v, default)

def _num(v):
    """工具返回值数值化：千分位字符串→float；None/NaN/空→None。

    ⚠️ 与 `_safe_float` 的区别：缺失值**不回落 0**（null≠0，技能注意事项
    第 2 条——把缺失当 0 会虚构"零余额/零营收"）；`safe_float` 不剥千分位
    逗号（'9,227,807.21'→0.0），这里先剥再转。

    实现已收口到 `normalizer.to_number`（全库唯一实现，报表 provider 同款）；
    本函数保留为工具层的薄入口 —— 护栏 `test_v17f_capital_summary_units`
    直接引用本名，且工具层调用方语义不变。
    """
    from app.data_sources.normalizer import to_number
    return to_number(v)

def _get_margin_trading(code: str, days: int = 60) -> Dict[str, Any]:
    """融资融券摘要。提取融资余额趋势+近期变化幅度。

    ⚠️ 单位口径（2026-10-17 修复，审计 O1）：上游 `RZYE`/`RQYE` 为**元**
    （实测 2026-10-16：600519 RZYE=16,450,780,103 元），本函数 /1e4 输出
    **万元**。旧版键名 `rz_balance`/`rq_balance` 不带单位，模型只能猜——
    600519 复跑中模型把「万元」过度泛化到价格/派息等非 money 字段，写出
    「现价 13.29 万元」（真值 1329 元被 ÷100）的幻觉。现按仓内约定
    （`main_net_wan`/`amount_wan` 同款）把单位写进键名，见名知口径。
    ★ 双单位并列（2026-10-17 二次修复，run8 §3.1）：只给万元键仍会错——模型
      把 1,645,078 万元**换算对了**（164.51 亿）却**贴错单位名**（写成
      「164.51 万万元」）。根因是它必须自己做 ÷1e4 再自己起单位名 ⇒ 直接给
      亿元键让它照抄（`main_net_yi`/`mcap_yi` 已是同款先例）。
    """
    from ._em_utils import em_datacenter
    data = em_datacenter(
        "RPTA_WEB_RZRQ_GGMX",
        filter_str=f'(SCODE="{code}")',
        page_size=days,
        sort_columns="DATE", sort_types="-1",
    )
    if not data:
        return {"signal": "无数据", "source": "em_datacenter"}

    latest = data[0]
    rz_latest = _safe_float(latest.get("RZYE"))  # 融资余额
    rz_5d_ago = _safe_float(data[4].get("RZYE")) if len(data) > 5 else rz_latest
    rz_change_pct = ((rz_latest / rz_5d_ago - 1) * 100) if rz_5d_ago else 0

    rq_latest = _safe_float(latest.get("RQYE"))  # 融券余额

    signal = "融资净流入" if rz_change_pct > 2 else "融资净流出" if rz_change_pct < -2 else "持平"
    return {
        # 键名即口径：融资/融券余额，双单位并列（见上方口径说明）。
        # 万元 = 工具层传统口径；亿元 = 模型直接照抄用的口径（run8 幻觉根因）。
        "rz_balance_wan": round(rz_latest / 1e4, 1),
        "rz_balance_yi": round(rz_latest / 1e8, 2),
        "rz_5d_change_pct": round(rz_change_pct, 1),
        "rq_balance_wan": round(rq_latest / 1e4, 1),
        "rq_balance_yi": round(rq_latest / 1e8, 2),
        "source": "em_datacenter",
        "trade_date": str(latest.get("DATE", ""))[:10],
        "as_of": str(latest.get("DATE", ""))[:10],
        "signal": signal,
    }

def _get_block_trades(code: str, page_size: int = 20) -> Dict[str, Any]:
    """大宗交易摘要。提取近期成交笔数、平均溢价率、机构买卖方向。"""
    from ._em_utils import em_datacenter
    data = em_datacenter(
        "RPT_DATA_BLOCKTRADE",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=page_size,
        sort_columns="TRADE_DATE", sort_types="-1",
    )
    if not data:
        return {"signal": "无大宗交易记录", "source": "em_datacenter"}

    premiums = []
    inst_buy = 0
    inst_sell = 0
    for row in data:
        close = _safe_float(row.get("CLOSE_PRICE"))
        deal_price = _safe_float(row.get("DEAL_PRICE"))
        if close:
            premiums.append((deal_price / close - 1) * 100)
        buyer = str(row.get("BUYER", ""))
        seller = str(row.get("SELLER", ""))
        if "机构" in buyer:
            inst_buy += 1
        if "机构" in seller:
            inst_sell += 1

    avg_premium = sum(premiums) / len(premiums) if premiums else 0
    signal = "溢价成交（正面）" if avg_premium > 5 else "折价成交（负面）" if avg_premium < -5 else "中性"
    return {
        "recent_count": len(data),
        "avg_premium_pct": round(avg_premium, 1),
        "inst_buy": inst_buy,
        "inst_sell": inst_sell,
        "source": "em_datacenter",
        "trade_date": str(data[0].get("TRADE_DATE", ""))[:10],
        "as_of": str(data[0].get("TRADE_DATE", ""))[:10],
        "signal": signal,
    }

def _get_holder_count(code: str) -> Dict[str, Any]:
    """股东户数摘要。提取最新户数、环比变化趋势。

    ⚠️ 字段口径（2026-10-17 修复）：上游 `RPT_HOLDERNUMLATEST` **没有**
    `AVG_AMOUNT` 这一列——实测 2026-10-17 该报表实际列为 `AVG_MARKET_CAP`
    （户均持股市值，**元**）与 `AVG_HOLD_NUM`（户均持股数量，**股**）。
    旧版按 `AVG_AMOUNT` 取数恒得 0.0（死字段，"户均持股"语义留空）。
    现按真实列名取数，键名自带单位后缀；字段缺失给 None 而非 0
    （null≠0，技能注意事项第 2 条）。
    另修一个死值：该报表按股票**只返回最新一期**（单股查询 len==1），
    上期户数在同行的 `PRE_HOLDER_NUM` 里（实测 600519：296404 vs
    243159）。旧版只认 `data[1]` ⇒ 单股查询恒取到自己，`change_pct`
    恒 0、`signal` 恒"持平"——把"筹码分散 +21.9%"读成"无变化"。
    """
    from ._em_utils import em_datacenter
    data = em_datacenter(
        "RPT_HOLDERNUMLATEST",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=10,
        sort_columns="END_DATE", sort_types="-1",
    )
    if not data:
        return {"signal": "无数据", "source": "em_datacenter"}

    latest = data[0]
    latest_count = _safe_float(latest.get("HOLDER_NUM"))
    prev_count = _safe_float(latest.get("PRE_HOLDER_NUM"))
    if not prev_count and len(data) > 1:
        prev_count = _safe_float(data[1].get("HOLDER_NUM"))
    change_pct = ((latest_count / prev_count - 1) * 100) if prev_count else 0
    avg_mcap = latest.get("AVG_MARKET_CAP")    # 户均持股市值（元）
    avg_hold_num = latest.get("AVG_HOLD_NUM")  # 户均持股数量（股）

    signal = "筹码集中" if change_pct < -5 else "筹码分散" if change_pct > 5 else "持平"
    return {
        "latest_date": str(latest.get("END_DATE", ""))[:10],
        "holder_count": int(latest_count),
        "change_pct": round(change_pct, 1),
        # 键名即口径：户均持股市值（元）/ 户均持股数量（股），见上方口径说明
        "avg_hold_market_cap_rmb": round(_safe_float(avg_mcap), 0) if avg_mcap else None,
        "avg_hold_num_shares": round(_safe_float(avg_hold_num), 1) if avg_hold_num else None,
        "source": "em_datacenter",
        "signal": signal,
    }

def _get_dividend_history(code: str) -> Dict[str, Any]:
    """分红送转摘要。提取累计分红次数、连续分红年数、近期派息水平。

    ⚠️ 单位口径（2026-10-17 修复，审计 O1）：上游 `PRETAX_BONUS_RMB` 是
    **每 10 股派息（元）**——实测 600519 该字段 280.2423 对应方案文案
    "10派280.2423元(含税)"，不是派息总额。旧版把它累加进名为
    `total_bonus_rmb` 的键，名字像"总额(rmb)"且无单位标注，诱发下游模型
    ÷10 折算成"280.62 亿元"的幻觉（真值：累计每 10 股派息 2806.17 元）。
    现改名自描述 + 显式单位键；要真实派息总额需另乘总股本/10（本函数不
    取股本数据，不硬造第二口径——缺口显式 > 硬凑数字）。
    """
    from ._em_utils import em_datacenter
    data = em_datacenter(
        "RPT_SHAREBONUS_DET",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=20,
        sort_columns="EX_DIVIDEND_DATE", sort_types="-1",
    )
    if not data:
        return {"signal": "无分红记录", "source": "em_datacenter"}

    years = set()
    cum_bonus_per_10shares = 0.0
    for row in data:
        date_str = str(row.get("EX_DIVIDEND_DATE", ""))[:4]
        if date_str:
            years.add(date_str)
        cum_bonus_per_10shares += _safe_float(row.get("PRETAX_BONUS_RMB"))

    return {
        "record_count": len(data),
        "dividend_years": len(years),
        # 键名即口径：累计「每 10 股」派息，单位元/10股（见上方口径说明）
        "cum_bonus_per_10shares_rmb": round(cum_bonus_per_10shares, 3),
        "bonus_unit": "元/10股",
        "source": "em_datacenter",
        "signal": "持续分红" if len(years) >= 3 else "偶有分红" if years else "无分红",
    }

def _get_financial_statements(code: str) -> Dict[str, Any]:
    """财报关键指标摘要。只提取 Agent 关心的几个数，不返回原始表格。

    ⚠️ 单位口径（2026-10-17 修复，审计 O1）：新浪 `vFD_BalanceSheet` /
    `vFD_ProfitStatement` 页面表头明写「单位：万元」（实测 2026-10-17，
    money.finance.sina.com.cn `/displaytype/4.phtml`：600519 营业总收入
    9,227,807.21 = 922.78 亿、资产总计 30,905,078.46 = 3090.51 亿）。
    旧版键名（`revenue`/`total_assets`…）裸名无单位，模型只能猜口径，
    600519 复跑中模型把「万元」泛化到价格/派息等非 money 字段（「现价
    13.29 万元」= 1329 元被 ÷100）。现按仓内约定加 `_wan` 后缀
    （与 `main_net_wan`/`mcap_yi` 同款），并显式给出 `financial_unit`
    与 `report_date`——金额不带报告期同样是裸数字。

    取数（2026-10-28 Phase 4 收敛）：本函数不再直连新浪，改调
    `coord_basic("cn_financial_report")`（provider_basic/sina 承接）。
    注意它与 `cn_financial` **不是同一契约**：后者只给比率指标
    （增长率/利润率/ROE…），实测两者共有字段为 0 个，换过去会丢全部金额字段。
    """
    from app.data_sources.coord_basic import coordinate

    out = coordinate("cn_financial_report", code=_strip_prefix(code))
    if not out.get("ok"):
        logger.warning("_get_financial_statements(%s) 取数失败: %s", code, out.get("error"))
        # 内部 helper 返回 dict：失败带 error 键显式暴露缺口（不静默空 dict，R11）
        return {"error": str(out.get("error") or "取数失败")}
    obj = (out.get("data") or {}).get("object") or {}

    # Agent 面收窄：只放行下列键（provider 侧将来新增字段不会自动泄漏进提示词）。
    # 键名即口径（`_wan` = 万元），缺失保持 None，不回落 0。
    summary: Dict[str, Any] = {}
    summary["total_assets_wan"] = obj.get("total_assets_wan")
    summary["total_liabilities_wan"] = obj.get("total_liabilities_wan")
    summary["equity_wan"] = obj.get("equity_wan")
    summary["cash_wan"] = obj.get("cash_wan")
    summary["revenue_wan"] = obj.get("revenue_wan")
    summary["net_profit_wan"] = obj.get("net_profit_wan")
    summary["report_date"] = obj.get("report_date")
    summary["financial_unit"] = obj.get("financial_unit")
    # 原始报表全量透传（2026-12-11）：白名单 summary 保留给摘要口径，
    # 完整字段不再丢弃——结果落盘、上下文只读窗口，需要细项时直接取用。
    summary["raw"] = obj
    return summary

# 换算教训（自 docstring 移出，注入瘦身）：run8 换算对了却把单位名
# 写成「万万元」——引用时取 _yi 键直接照抄，不要自己换算。
# 换算教训（自 docstring 移出，注入瘦身）：run8 换算对了却把单位名
# 写成「万万元」——引用时取 _yi 键直接照抄，不要自己换算。
def _capital_summary(codes: str) -> Union[dict, ToolResult]:
    """基本面摘要：返回营收/利润增速、ROE、PE/PB估值、机构持仓变化等中长线指标。
    一次调用聚合融资融券、大宗交易、股东户数、分红送转、财报三表五大维度数据，
    并生成结构化摘要供中长线持仓决策参考。

    ⚠️ 单位口径（键名即单位，引用时取对应键直接照抄，不要自行换算）：
        - margin: rz_balance_wan/rq_balance_wan（万元）与 rz_balance_yi/rq_balance_yi
          （亿元）各一份；
        - financials: revenue_wan/net_profit_wan/total_assets_wan/total_liabilities_wan/
          equity_wan/cash_wan 财报金额**万元**（附 financial_unit:"万元" 与 report_date）；
        - holders: avg_hold_market_cap_rmb 户均持股市值**元**、avg_hold_num_shares 户均持股**股**；
        - dividend: cum_bonus_per_10shares_rmb 累计派息**元/10股**（附 bonus_unit）。
        上述口径**只适用于对应键**：价格（元）等非 money 字段不得套用万元/亿元口径换算。

    Args:
        codes: 多股用逗号分隔
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    def _one(stock_code: str) -> dict:
        code = _strip_prefix(stock_code)

        # 并行采集五维数据（单源超时不阻断整体）
        def _safe(fn, label):
            try:
                return fn()
            except Exception as e:
                logger.warning("[Capital] %s 超时/失败: %s", label, e)
                # 单源失败给空 dict（不阻断整体摘要；缺口由各维度 signal 体现，R11）
                return {}

        margin = _safe(lambda: _get_margin_trading(code, days=60), "margin")
        block = _safe(lambda: _get_block_trades(code, page_size=20), "block")
        holders = _safe(lambda: _get_holder_count(code), "holders")
        dividend = _safe(lambda: _get_dividend_history(code), "dividend")
        financials = _safe(lambda: _get_financial_statements(code), "financials")

        # 直接组装摘要（子函数已返回浓缩指标，无需二次计算）
        summary: Dict[str, Any] = {"stock_code": code}

        summary["margin"] = margin
        summary["block_trade"] = block
        summary["holders"] = holders
        summary["dividend"] = dividend
        summary["financials"] = financials

        # 综合信号
        signals = [
            margin.get("signal", ""),
            block.get("signal", ""),
            holders.get("signal", ""),
            dividend.get("signal", ""),
        ]
        positive = sum(1 for s in signals if "正面" in s or "看多" in s or "集中" in s or "持续" in s or "流入" in s)
        negative = sum(1 for s in signals if "负面" in s or "撤退" in s or "分散" in s or "流出" in s)

        if positive > negative:
            summary["overall_signal"] = "中长线偏多"
        elif negative > positive:
            summary["overall_signal"] = "中长线偏空"
        else:
            summary["overall_signal"] = "中性"

        return {"summary": summary}

    return _batch_execute(_one, code_list)


def _node_of(raw, code: str) -> Dict[str, Any]:
    """把 _stock_info/_capital_summary 的两种信封（单只扁平 / 多只 data）归一为单票节点。"""
    if not isinstance(raw, dict):
        return {"error": str(raw)}
    d = raw.get("data")
    if isinstance(d, dict):
        return d.get(code) or {}
    return raw


@_truncated_codes(limit=20)
def stock_profile(codes: str, detail: bool = True) -> Union[Dict[str, Any], ToolResult]:
    """个股档案：基本信息（名称/行业/价格/PE/PB/市值/ROE/EPS/股本，detail=true 含 50+ 字段）
    dimension: val
    + 中长线基本面摘要（营收利润增速/融资融券/大宗交易/股东户数/分红/财报三表），一次给全。
    只读事实，不做估值判断、不给买卖建议。

    Args:
        codes: 股票代码，多股用逗号分隔（≤20）
        detail: true（默认）=基本信息全量 50+ 字段；false=核心 15 字段（省窗口）
    """
    code_list = [c.strip() for c in (codes or "").split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    info_raw = _stock_info(",".join(code_list), detail=detail)
    cap_raw = _capital_summary(",".join(code_list))
    if isinstance(info_raw, ToolResult) and isinstance(cap_raw, ToolResult):
        return ToolResult(success=False,
                          error=f"个股档案获取失败: info={info_raw.error}; capital={cap_raw.error}",
                          metadata={"retriable": True})

    data: Dict[str, Any] = {}
    for c in code_list:
        info = _node_of(info_raw, c)
        cap = _node_of(cap_raw, c)
        node: Dict[str, Any] = {"info": info}
        if isinstance(cap, dict) and "summary" in cap:
            node["capital"] = cap["summary"]
        elif isinstance(cap, dict) and "error" in cap:
            node["capital_error"] = cap["error"]
        else:
            node["capital"] = cap
        data[c] = node
    return {"count": len(data), "data": data, "error": None}
