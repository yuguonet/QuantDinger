# -*- coding: utf-8 -*-
"""K 线 / 实时行情工具 — 个股行情序列与快照（与基本面分开）。

get_realtime_quote — 实时报价快照（最新价/涨跌幅/开高低收/涨跌停价）
get_kline  — OHLCV K 线序列（1m~1W 全周期，含均线/高低点/量能摘要）

依赖：_analysis_utils._get_ds（数据源工厂）、data_tools._strip_prefix / _tencent_quote_raw
（共用 helper，不重复实现）。
"""
from __future__ import annotations

from typing import Union, Literal
from .._provider import ToolResult

from typing import Any, Dict

from ...log import logger
from datetime import datetime

from ._analysis_utils import _get_ds, _truncated_codes
from .data_tools import _strip_prefix, _tencent_quote_raw


def _split_quote_kinds(raw_list):
    """把行情入参按「个股 / 指数」分流，返回 (stock_bases, index_bases)。

    【为什么需要】000xxx 多为**深市个股**，却与**上证指数**同码：
      000001 平安银行 / 上证指数；000688 国城矿业 / 科创50；000016 深康佳A / 上证50；
      000905 厦门港务 / 中证500；000852 石化机械 / 中证1000 ……
    所以「裸码自动判指数」会误伤个股查询 ⇒ **前缀才是唯一干净判据**。

    规则：
      · 显式 sh / .SH / .SS 前缀 → base 属上证指数集(_SH_INDEX_CODES)则**指数**，否则个股
      · 显式 sz / .SZ 前缀 → base 为 399xxx(深证指数)/159xxx(ETF) 则**指数**，否则个股
      · 显式 bj 前缀 → 个股
      · 裸码 → 仅 399xxx/159xxx/000300（无同名个股的纯指数码）判**指数**，其余个股
    """
    from app.data_sources.normalizer import strip_market_prefix, _SH_INDEX_CODES
    stock, index = [], []
    for raw in raw_list:
        low = raw.strip().lower()
        base = strip_market_prefix(low)
        mkt = None
        if low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
            mkt = low[:2]
        elif low.endswith((".sh", ".ss")):
            mkt = "sh"
        elif low.endswith(".sz"):
            mkt = "sz"
        elif low.endswith(".bj"):
            mkt = "bj"
        if not (base.isdigit() and len(base) == 6):
            stock.append(raw)                      # 异常码 → 个股路径如实报错
            continue
        if mkt == "sh":
            (index if base in _SH_INDEX_CODES else stock).append(base)
        elif mkt == "sz":
            (index if (base.startswith("399") or base.startswith("159")) else stock).append(base)
        elif mkt == "bj":
            stock.append(base)
        else:  # 裸码：默认个股，只有纯指数码分流
            is_idx = base.startswith("399") or base.startswith("159") or base == "000300"
            (index if is_idx else stock).append(base)
    return stock, index


# tushare 名: realtime_quote
@_truncated_codes(limit=20)
def get_realtime_quote(codes: str,
                       include_order_book: bool = False) -> Union[Dict[str, Any], ToolResult]:
    """实时行情：最新价、涨跌幅、成交量、开高低收、名称、行情时间 + 涨跌停价；
    dimension: quote
    include_order_book=True 时每只个股附带五档盘口（买卖各 5 档价格/挂单量）。

    Args:
        codes: 多股用逗号分隔
        include_order_book: 是否附带五档盘口（仅个股生效，指数无盘口）

    ⚠ **不含**换手率/量比/PE/PB/总市值（描述是唯一进 LLM 的契约，写了就等于教模型去
    承诺拿不到的数据）。要这些口径请用：
      · 换手率/PE/PB/总市值 → `stock_profile`（info.turnover_pct/pe_ttm/pb/mcap_yi）
      · 量比/量能 → `_technical_analysis`（量价维聚合）
      · 盘中 VWAP/开盘区间/分时均线 → `_get_intraday_structure`（本工具只有报价快照）

    ⚠ 指数/ETF：与个股同码的 000001/000688 等**裸码按个股解析**；查指数请带 `sh` 前缀
    （`sh000001` 上证 / `sh000300` 沪深300 / `sh000905` 中证500 …）或直接用
    `get_index_quote` 一次取五大指数。指数项结果带 `kind="index"`、
    `market="INDEX"`，volume 单位为「手」。
    """
    raw_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not raw_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    # 消歧分流（前缀优先、裸码默认个股）：详情见 _split_quote_kinds。
    stock_codes, index_codes = _split_quote_kinds(raw_list)

    results: Dict[str, Any] = {}

    # ── 个股分支（原逻辑：一次 get_tickers 批量拉，行为不变）──
    if stock_codes:
        ds = _get_ds("CNStock")
        # 批量接口：一次拉全部个股
        try:
            tickers = ds.get_tickers(stock_codes)
        except Exception as e:
            logger.error("get_realtime_quote batch failed: %s", e)
            tickers = []

        # 按 symbol 索引
        ticker_map: Dict[str, Dict] = {}
        for t in tickers:
            sym = t.get("symbol", "")
            if sym:
                ticker_map[sym] = t

        for code in stock_codes:
            t = ticker_map.get(code)
            if t:
                # volume_unit 放 **t 之后：provider 若自带单位键不得覆盖工具层口径
                results[code] = {"stock_code": code, "market": "CNStock", **t,
                                 "volume_unit": "股"}
                # 时效锚点（第7条实时/盘后切点）：provider 快照时间即行情时点；
                # 非交易日/盘后返回最近交易日快照 → as_of 标真实数据日、stale 判是否滞后。
                _ts = str(t.get("time") or "")
                _asof = _ts[:10] if len(_ts) >= 10 else None
                if _asof:
                    results[code]["as_of"] = _asof
                    try:
                        from ._analysis_utils import default_data_day
                        results[code]["stale"] = (_asof != default_data_day())
                    except Exception:
                        pass
            else:
                results[code] = {"error": "未获取到行情", "stock_code": code}

        # 并增补涨跌停价（get_tickers 无此字段，模型做创业板 20% 判定需要）——
        # 一次批量腾讯调用补全，失败不阻塞主结果（limit_up 缺省 None）。
        try:
            raw_q = _tencent_quote_raw(stock_codes)
            for code in stock_codes:
                tq = raw_q.get(code) or {}
                item = results.get(code)
                if isinstance(item, dict) and "error" not in item:
                    item.setdefault("limit_up", tq.get("limit_up"))
                    item.setdefault("limit_down", tq.get("limit_down"))
        except Exception as e:
            logger.debug("get_realtime_quote 涨跌停增补跳过: %s", e)

        # 五档盘口（opt-in）：复用 data_tools._order_book_quote 批量通道，
        # 单只失败只标 order_book_error，不影响报价主结果。
        if include_order_book:
            try:
                from .data_tools import _order_book_quote
                _ob = _order_book_quote(",".join(stock_codes))
                _ob_map = _ob.get("data") if isinstance(_ob, dict) else {}
            except Exception as e:
                logger.debug("get_realtime_quote 盘口挂载跳过: %s", e)
                _ob_map = {}
            for code in stock_codes:
                item = results.get(code)
                if not isinstance(item, dict) or "error" in item:
                    continue
                o = (_ob_map or {}).get(code)
                if isinstance(o, dict) and "error" not in o:
                    item["order_book"] = o
                elif isinstance(o, dict):
                    item["order_book_error"] = o.get("error")

    # ── 指数分支（复用 get_index_realtime，单一指数数据源，不另造）──
    if index_codes:
        import re as _re
        try:
            from app.market_cn.index import get_index_realtime as _giq
            rows = _giq(codes=index_codes, force=True) or []
        except Exception as e:
            logger.warning("get_realtime_quote 指数分支失败: %s", e)
            rows = []
        by: Dict[str, Dict] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            rc = _re.sub(r"\D", "", str(r.get("code") or ""))
            if len(rc) == 6:
                by[rc] = r
        for code in index_codes:
            r = by.get(code)
            try:
                _price = float((r or {}).get("price") or 0)
            except Exception:
                _price = 0.0
            if not r or _price <= 0:
                results[code] = {"error": "未获取到指数行情", "stock_code": code,
                                 "kind": "index"}
                continue
            results[code] = {
                "stock_code": code, "market": "INDEX", "kind": "index",
                "name": r.get("name"),
                "last": r.get("price"),
                "open": r.get("open"), "high": r.get("high"), "low": r.get("low"),
                "previousClose": r.get("last_close"),
                "change": r.get("change"), "changePercent": r.get("change_percent"),
                "volume": r.get("volume"), "volume_unit": "手",
                "amount": r.get("amount"), "amount_unit": "元",
                "time": (r.get("time") or r.get("timestamp")
                         or r.get("update_time") or r.get("datetime")),
            }
            # 指数项时效锚点（与个股同口径）：agent 层统一补 as_of/stale
            _it = results[code]
            if _it.get("time"):
                _d = str(_it["time"])[:10]
                _it["as_of"] = _d
                try:
                    from ._analysis_utils import default_data_day
                    _it["stale"] = (_d != default_data_day())
                except Exception:
                    pass

    # 返回键与入参保持一致：传 sh000001 时 results['sh000001']（而非 '000001'）。
    #   与 get_kline 同一口径（那边 07:19 轮已修：返回键用原始入参码）。
    try:
        from app.data_sources.normalizer import strip_market_prefix as _sp
        _orig: Dict[str, str] = {}
        for _c in raw_list:
            _b = _sp(_c)
            if _b != _c:
                _orig[_b] = _c
        if _orig:
            results = {_orig.get(k, k): v for k, v in results.items()}
    except Exception as e:
        logger.debug("get_realtime_quote 返回键归一跳过: %s", e)

    # 并入统一三键契约（与 _batch_execute 系一致，消除单/多二义性）
    return {"count": len(results), "data": results, "error": None}


# tushare 名: daily
@_truncated_codes(limit=20)
def get_kline(codes, timeframe: str = "1D", days: int = 30, adj: str = "qfq",
              kind: Literal["stock", "index"] = "stock") -> Union[Dict[str, Any], ToolResult]:
    """K线数据：返回统一结构的 OHLCV 序列（kind=stock 个股，kind=index 指数）；1D/1W 走本地库直连。
    dimension: kline,tech,chip
    ⚠ 仅在需要原始数据或自定义计算时调用（趋势/指标/形态/量价/筹码分析已内置取数）。
    ⚠ 盘中结构/多周期方向不要从本工具原始序列自己算，用现成结论：
      · VWAP/开盘区间/分时均线 → `_get_intraday_structure`
      · 日线+15m+5m 方向一致/冲突 → `_get_multiframe_direction`

    Args:
        codes: 代码，字符串（如 "603466"）或列表，多只逗号分隔
        timeframe: stock=1m/5m/15m/30m/1H/4H/1D/1W（默认 1D）；index=1D/5m/15m/30m/1H（无 1m）
        days: 返回 K 线根数，默认 30，最大 250；日线按交易日根数计
        adj: 复权口径 qfq(前复权,默认)/hfq(后复权)/none(不复权)；仅 stock 生效
        kind: stock=个股（默认）| index=指数（5m 直取，15m/30m/1H 由 5m 按交易分钟桶聚合）

    """
    # codes 容错：模型可能传 list / list[tuple] / 数字 / 带前后缀串
    # days 默认 30 的依据（ 实测；论证留此处不进 docstring：
    #    docstring 是工具契约，模型逐轮读，只该讲"干什么/怎么传/返回什么"）
    #   ① MA5..MA120 由 _technical_analysis（ma20/ma60）与 _bull_bear_research
    #      （ma5..ma120）结构化字段直接给出，不需要从长表自己算；
    #   ② 实测 120 天表 4,212 字符，而模型输出只引用 4 个日期（最近 6–20 个交易日
    #      内的前高/前低/套牢区/顶底分型）⇒ 30 天覆盖有余。
    # 权威口径落工具层：auto-* 技能会被 chain/skill_brewer.maybe_revise 重写，
    #   写在 skills/*/SKILL.md 里的 days 会被覆盖。
    if isinstance(codes, (list, tuple)):
        _parts = []
        for c in codes:
            if isinstance(c, (list, tuple)) and c:
                c = c[0]
            _parts.append(str(c))
        codes = ",".join(_parts)
    else:
        codes = str(codes)

    raw_codes = [c.strip() for c in codes.split(",") if c.strip()][:20]
    # 查询用裸码（DB/远端按裸码），返回键用原始入参码（模型视角一致）——
    #  修复：入参 '600519.SH' strip 后用裸码做返回键，模型按
    # data['600519.SH'] 取值落空，指标全缺（07:19 轮红字根因）。
    code_list = [_strip_prefix(c) for c in raw_codes]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    if kind not in ("stock", "index"):
        return ToolResult(success=False, error=f"kind 必须是 stock|index: {kind!r}",
                          metadata={"retriable": False})

    valid_timeframes = {"1m", "5m", "15m", "30m", "1H", "4H", "1D", "1W"}
    if timeframe not in valid_timeframes:
        return ToolResult(success=False, error=f"无效周期: {timeframe}，可选: {','.join(sorted(valid_timeframes))}", metadata={"retriable": False})
    _days = min(max(int(days), 1), 250)

    # ── 指数分支：与个股同构 {count, data:{code: [t/o/h/l/c/v]}} ──
    if kind == "index":
        if timeframe not in ("1D", "5m", "15m", "30m", "1H"):
            return ToolResult(success=False,
                              error=f"指数不支持周期: {timeframe}（可选 1D/5m/15m/30m/1H）",
                              metadata={"retriable": False})
        from .index_tools import _index_kline_rows
        idx_data: Dict[str, Any] = {}
        for raw, code in zip(raw_codes, code_list):
            try:
                idx_data[raw] = _index_kline_rows(code, timeframe, _days)
            except Exception as e:
                logger.warning("get_kline(kind=index) %s/%s failed: %s", code, timeframe, e)
                idx_data[raw] = []
        return {"count": len(idx_data), "data": idx_data, "summary": {},
                "kind": "index", "granularity": timeframe, "error": None,
                "source": "kline_index_5m(直取/聚合)",
                "as_of": max((rows[-1].get("t") for rows in idx_data.values() if rows), default=None),
                "note": "指数无 1m 落库；5m 直取，15m/30m/1H 由 kline_index_5m 聚合（午休不裂开）"}

    # 直连 CNStockDataSource（cn_stock.py）：1D/1W 本地 DB + TTL 快路径，
    # 盘中分钟线走远端。不再经 coordinator 二次包装。
    from app.data_sources.cn_stock import CNStockDataSource

    def _fetch(stock_code: str) -> list:
        try:
            ds = CNStockDataSource()
            bars = ds.get_kline(stock_code, timeframe, _days) or []
            # ds.get_kline 内部已 unadj→qfq；adj 要求 hfq/none 时再换算（单一事实源 adjustment）
            _adj = (adj or "qfq").lower()
            if _adj in ("none", "raw", "unadj"):
                try:
                    from app.data_sources.provider.adjustment import reverse_fwd_adjust
                    bars = reverse_fwd_adjust(bars, stock_code) or bars
                except Exception as _adj_err:
                    logger.warning("get_kline adj=none 转换失败(%s): %s", stock_code, _adj_err)
            elif _adj == "hfq":
                try:
                    from app.data_sources.provider.adjustment import (
                        reverse_fwd_adjust, unadj_to_hfq,
                    )
                    raw = reverse_fwd_adjust(bars, stock_code) or bars
                    bars = unadj_to_hfq(raw, stock_code) or raw
                except Exception as _adj_err:
                    logger.warning("get_kline adj=hfq 转换失败(%s): %s", stock_code, _adj_err)
            return bars
        except Exception as e:
            logger.error("get_kline.get_kline(%s, %s, %d) failed: %s",
                         stock_code, timeframe, _days, e)
            # 内部 helper 返回 list：失败给空序列（调用方按空表处理，非 ToolResult 面，R11）
            return []

    def _ts_to_date(ts) -> str:
        try:
            from datetime import datetime
            # 全日期（YYYY-MM-DD）：旧 %m-%d 跨年同月日会重复，且与 kind=index
            # 分支（date 字符串自带年份）格式不一致（2026-12-12 实测修正）。
            return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
        except Exception:
            return str(ts)

    results: Dict[str, Any] = {}
    summaries: Dict[str, Any] = {}
    # 多代码取数：原为逐只串行 `for: _fetch(code)`（N 只 = N 次排队取数）。
    # 改为**有界并发**——每只仍走同一个 _fetch（CNStockDataSource.get_kline，
    # qfq/今日bar/远端回落 口径完全不变），只是并发而非排队；1 只直接取不走线程池。
    # 不换 kline_batch 的原因（口径不等价，会静默损数据）：①只读本地无远端回落；
    # ②qfq 取自因子缓存（无因子票留原价）；③今日 bar 补 snapshot 时 open/high/low=None，
    # 会让 _kline_summary 的 low_20d 被 None→0 污染、位置判读失真。
    _klines_by_code: Dict[str, list] = {}
    if len(code_list) > 1:
        import os as _os
        import concurrent.futures as _cf
        try:
            _cap = int(_os.getenv("QD_KLINE_MAX_WORKERS", "4") or 4)
            _workers = max(1, min(len(code_list), _cap))
            with _cf.ThreadPoolExecutor(max_workers=_workers) as _ex:
                _outs = list(_ex.map(_fetch, code_list))   # _fetch 内部自吞异常→[]，不抛
            _klines_by_code = dict(zip(code_list, _outs))
        except Exception as _pe:
            # 线程池本身失败（极罕见）→ 回退串行，保证结果完整
            logger.warning("[get_kline] 并发取数失败，回退串行: %s: %s",
                           type(_pe).__name__, _pe)
            _klines_by_code = {c: _fetch(c) for c in code_list}
    elif code_list:
        _klines_by_code = {code_list[0]: _fetch(code_list[0])}

    from ._analysis_utils import _kline_summary
    for raw, code in zip(raw_codes, code_list):
        klines = _klines_by_code.get(code) or []
        rows = [{
            "t": k.get("date") or _ts_to_date(k.get("time", 0)),
            "o": round(k.get("open", 0), 2),
            "h": round(k.get("high", 0), 2),
            "l": round(k.get("low", 0), 2),
            "c": round(k.get("close", 0), 2),
            "v": k.get("volume", 0),
        } for k in klines]
        results[raw] = rows
        # ★  聚合摘要：均线 / 关键高低点 / 量能 —— 模型不必再从明细表逐行自己算；
        #   窗口不足的档位**不给键**（不回落 0）。
        try:
            summaries[raw] = _kline_summary(
                rows, timeframe=timeframe,
                last_bar_ts=(klines[-1].get("time") if klines else None))
        except Exception as e:
            logger.debug("[get_kline] summary 失败(fail-open) %s: %s",
                         type(e).__name__, e)

    # 统一形态：单/多代码都是 {count, data: {code: [...]}}，error 键恒在
    # （ 修复：旧版单代码返回裸 list、多代码返回 dict 的二义性导致
    #  模型拿 list 当 dict 切片 → TypeError "string indices must be integers"，
    #  连续两次触发熔断，是 step 爆炸的主要推手之一）
    # ★ summary 同构：{代码: {ma5/ma10/ma20/ma60/ma120/high_20d/…}}，多代码平铺。
    return {"count": len(results), "data": results,
            "summary": summaries,
            "adj": (adj or "qfq").lower(), "error": None,
            "source": "CNStockDataSource(本地DB优先+远端补满)",
            "as_of": max((rows[-1].get("t") for rows in results.values() if rows), default=None)}
