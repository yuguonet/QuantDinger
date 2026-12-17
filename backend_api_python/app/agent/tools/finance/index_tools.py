# -*- coding: utf-8 -*-
"""指数行情工具（修复 2026-09-25 实测红字）。

问题：
  1. 能力层 `get_index_realtime(codes="000300")` 收到 **str**，底层按 list 迭代 → 结果错票/0 点
  2. 内存缓存 `_rt_idx_realtime` **不按 codes 过滤**，`data[0]` 可能是别的指数
  3. `get_realtime_quote` 只走个股源，指数代码拉不到

本包装复用 `app.market_cn.index` 既有接口：参数归一 + 缓存过滤 + 统一信封。

时效（2026-12-15）：
  provider 取数层已解析行情时点 → row["time"]（tencent v[30] / eltdx update_time_raw，
  实测为「解析时丢失」而非源缺失）。本层映射 row→by_code 必须透传 time，出口统一打
  as_of(time[:10] 真实数据日) + stale(!= default_data_day())，口径同 get_realtime_quote
  个股/指数分支——否则 AI 拿到隔夜/旧快照却没有过期信号。akshare 兜底源无 time，
  该情形不打时效字段（宁缺勿假，不臆造 as_of）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Union

from .._provider import as_code_envelope, ToolResult
from ...log import logger


def _index_minute_bars(code: str, days: int = 1) -> List[Dict[str, Any]]:
    """指数 5m bar（kline_index_5m，本地优先；指数**没有 1m 源**）。

    个股分时请走 _get_intraday_structure（同码 000001 在那边是个股=平安银行）。
    """
    try:
        from app.data_sources.cn_stock_ext import index_minute
        rows = index_minute(code=code, days=days) or []
    except Exception as e:
        logger.warning("[index_tools] %s 指数分时读取失败: %s", code, e)
        return []  # 内部 helper：失败返回空列表（不抛），调用方按无数据处理
    out: List[Dict[str, Any]] = []
    for r in rows:
        t = r.get("time")
        ts = t.strftime("%Y-%m-%d %H:%M:%S") if hasattr(t, "strftime") else str(t)[:19]
        out.append({"time": ts, "t": ts, "open": r.get("open"), "high": r.get("high"),
                    "low": r.get("low"), "close": r.get("close"),
                    "volume": r.get("volume")})
    return out


def _norm_codes(codes: Union[str, List[str]]) -> List[str]:
    """代码归一 → 6 位裸码列表（兼容 '600519' / 'sh600519' / '600519.SH' / 逗号/中文逗号/空格分隔）。"""
    import re as _re
    if codes is None:
        return []
    if isinstance(codes, (list, tuple)):
        raw = ",".join(str(c) for c in codes)
    else:
        raw = str(codes)
    out: List[str] = []
    for seg in _re.split(r"[,，、;\s]+", raw.strip()):
        digits = _re.sub(r"\D", "", seg)
        if len(digits) == 6:
            out.append(digits)
    return out


def _looks_etf(code: str) -> bool:
    """6 位代码是否为 ETF/LOF（沪市 5 开头、深市 159 开头）；指数前缀不在其列。"""
    return len(code) == 6 and (code.startswith("5") or code.startswith("159"))


def _stamp_freshness(data: Dict[str, Any]) -> None:
    """就地为按 code 索引的行情 dict 打时效字段（口径同 get_realtime_quote）。

    逐条读取 provider 已解析的 time（YYYY-MM-DD HH:MM:SS），取日期段为 as_of，
    与 default_data_day() 比对得 stale。无 time（如 akshare 兜底源）/ error 条目
    跳过——宁缺勿假，不臆造时效。直接改入参，调用方无需接返回值。
    """
    try:
        from ._analysis_utils import default_data_day
        data_day = default_data_day()
    except Exception:
        data_day = ""
    for item in data.values():
        if not isinstance(item, dict) or item.get("error") or not item.get("time"):
            continue
        ts = str(item["time"])
        if len(ts) < 10:
            continue
        as_of = ts[:10]
        item["as_of"] = as_of
        if data_day:
            item["stale"] = (as_of != data_day)


# ── 指定指数 / ETF 实时 ──

# tushare 名: realtime_quote
def get_index_quote(codes: Union[str, List[str]] = "",
                    days: int = 60) -> Union[Dict[str, Any], ToolResult]:
    """指数/ETF 实时行情：最新价、涨跌幅、成交量、开高低收。

    codes 为空默认五大指数；6 位 5/159 开头代码自动走 ETF 通道（可混传指数+ETF）。
    指数日 K/分时请用 get_kline(kind="index")；个股行情请用 get_realtime_quote。

    Args:
        codes: 指数/ETF 代码，逗号分隔或列表。常用指数: 000001 上证, 000300 沪深300,
               399001 深成指, 399006 创业板指, 000905 中证500；
               常用 ETF: 510050 上证50ETF, 510300 沪深300ETF, 159919 沪深300ETF, 512880 证券ETF
        days: 保留参数（兼容旧调用），当前不影响结果
    """
    code_list = _norm_codes(codes)
    if not code_list:
        code_list = ["000001", "399001", "399006", "000300", "000688"]

    etf_list = [c for c in code_list if _looks_etf(c)]
    idx_list = [c for c in code_list if not _looks_etf(c)]
    by_code: Dict[str, Any] = {}
    idx_names: Dict[str, str] = {}

    if idx_list:
        try:
            from app.market_cn.index import INDEX_CODES
            from app.market_cn.index import get_index_realtime
            idx_names = {c: INDEX_CODES.get(c, c) for c in idx_list}
            rows: List[Dict[str, Any]] = get_index_realtime(codes=idx_list, force=True) or []
        except Exception as e:
            if not etf_list:
                return ToolResult(success=False, error=f"指数行情获取失败: {e}", metadata={"retriable": True})
            logger.warning("[index_tools] 指数行情获取失败（ETF 继续）: %s", e)
            rows = []

        want_names = {idx_names[c]: c for c in idx_list if idx_names.get(c) and idx_names[c] != c}
        for r in rows:
            if not isinstance(r, dict):
                continue
            raw_code = str(r.get("code") or "")
            name = str(r.get("name") or "")
            c = None
            for w in idx_list:
                if w == raw_code or w == raw_code[:6] or raw_code.startswith(w) or f"~{w}~" in raw_code:
                    c = w
                    break
            if c is None and name in want_names:
                c = want_names[name]
            if c is None:
                continue
            try:
                price = float(r.get("price") or 0)
            except Exception:
                price = 0.0
            if price <= 0:
                continue
            by_code[c] = {
                "code": c,
                "name": name or idx_names.get(c, c),
                "price": price,
                "open": r.get("open"),
                "high": r.get("high"),
                "low": r.get("low"),
                "last_close": r.get("last_close"),
                "change": r.get("change"),
                "change_percent": r.get("change_percent"),
                "volume": r.get("volume"),
                "amount": r.get("amount"),
                # provider 取数层已解析的行情时点（tencent v[30]/eltdx update_time_raw），
                # 此前映射时丢弃 → AI 拿到旧快照无时效信号。原样透传，出口统一盖章。
                "time": r.get("time"),
            }

    if etf_list:
        from .data_tools import _get_index_etf_quote
        raw = _get_index_etf_quote(",".join(etf_list))
        if isinstance(raw, dict) and "error" not in raw:
            for r in raw.get("quotes") or []:
                if isinstance(r, dict) and r.get("code"):
                    by_code[str(r["code"])] = r
        else:
            err = (raw.get("error") if isinstance(raw, dict) else getattr(raw, "error", None)) or "ETF 行情获取失败"
            for c in etf_list:
                by_code[c] = {"code": c, "error": err}

    for c in code_list:
        if c not in by_code:
            by_code[c] = {"code": c, "name": idx_names.get(c, c), "error": "未获取到行情"}

    if etf_list and not idx_list:
        source = "index_etf"
    elif idx_list and not etf_list:
        source = "index_realtime"
    else:
        source = "index_realtime+etf"

    # 统一盖章：provider 时点 → as_of/stale（单码经 as_code_envelope 镜像到顶层，多码在 data 内）
    _stamp_freshness(by_code)

    if len(code_list) == 1:
        out = as_code_envelope(code_list[0], by_code.get(code_list[0], {}))
        out.setdefault("source", source)
        return out
    return {"count": len(by_code), "data": by_code, "source": source}


# ── 指数 K 线（日 K / 分时 5m·15m·30m·1H） ──

# tushare 名: index_daily / index_min
def _resample_5m(bars: List[Dict[str, Any]], step: int) -> List[Dict[str, Any]]:
    """5m bar → step 分钟 K 线（按交易分钟桶聚合，午休不裂开）。

    step=15 → 3 根 5m 合 1 根 15m；step=60 → 12 根 5m 合 1 根 1H。
    桶键 = (date, HH:MM 的分钟数 // step)，天然跨午休不合并。
    """
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for b in bars or []:
        t = str(b.get("time") or b.get("t") or "")
        if len(t) < 16:
            continue
        hm = t[11:16]
        h, m = int(hm[:2]), int(hm[3:5])
        bucket_key = f"{t[:10]} {h:02d}:{m // step * step:02d}:00"
        buckets.setdefault(bucket_key, []).append(b)
    out: List[Dict[str, Any]] = []
    for key in sorted(buckets):
        chunk = buckets[key]
        if not chunk:
            continue
        out.append({
            "time": key,
            "open": chunk[0].get("open", chunk[0].get("o")),
            "high": max(b.get("high", b.get("h"), chunk[0].get("close")) for b in chunk),
            "low": min(b.get("low", b.get("l"), chunk[0].get("close")) for b in chunk),
            "close": chunk[-1].get("close", chunk[-1].get("c")),
            "volume": sum(b.get("volume", b.get("v"), 0) for b in chunk),
        })
    return out


def _index_kline_rows(code: str, timeframe: str, days: int) -> List[Dict[str, Any]]:
    """指数 K 线统一 rows（t/o/h/l/c/v）——get_kline(kind="index") 与内部指路共用。

    日 K 走 `app.market_cn.index.get_index_daily_kline`；5m 直取 kline_index_5m，
    15m/30m/1H 由 5m 按交易分钟桶聚合（午休不裂开）。指数无 1m 源。
    """
    if timeframe in ("5m", "15m", "30m", "1H"):
        n_days = max(1, int(days)) if days and int(days) > 0 else 1
        step = {"5m": 5, "15m": 15, "30m": 30, "1H": 60}[timeframe]
        bars5 = _index_minute_bars(code, days=n_days)
        bars = bars5 if timeframe == "5m" else _resample_5m(bars5, step)
        return [{"t": b.get("time") or b.get("t"), "o": b.get("open"),
                 "h": b.get("high"), "l": b.get("low"), "c": b.get("close"),
                 "v": b.get("volume")} for b in (bars or [])]

    n_bars = int(days) if days and int(days) > 0 else 60
    from app.market_cn.index import get_index_daily_kline
    raw = get_index_daily_kline(code, n_bars, force=True) or []
    out: List[Dict[str, Any]] = []
    for b in raw:
        if not isinstance(b, dict):
            continue
        t = b.get("date") or b.get("day") or b.get("time") or b.get("t")
        cl = b.get("close", b.get("c"))
        if cl is None:
            continue
        o, h, l = b.get("open", b.get("o")), b.get("high", b.get("h")), b.get("low", b.get("l"))
        v = b.get("volume", b.get("v"))
        out.append({"t": t, "o": float(o or cl), "h": float(h or cl),
                    "l": float(l or cl), "c": float(cl), "v": float(v or 0)})
    return out
