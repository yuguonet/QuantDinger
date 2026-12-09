# -*- coding: utf-8 -*-
"""集合竞价工具（eltdx 全量落库数据的只读查询与分析）。

数据来自 app/data_sources/eltdx_auction.py 落库的 CNStock 表
（auction_series_YYYY / auction_0925_YYYY，后者含 close_* 收盘列）；本模块不连主站、不写库。
"""
from __future__ import annotations
from typing import Union
from .._base import ToolResult

import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from ...log import logger
from app.data_sources.eltdx_auction import query_series, query_snapshots, query_closes


def _day(s: str) -> str:
    d = (s or "").strip()
    if not d:
        return datetime.now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(d[:10], "%Y-%m-%d")
    except ValueError:
        raise ValueError("date 应为 YYYY-MM-DD: %s" % s)
    return d[:10]


def _codes(s: str) -> List[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _f(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _env_f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _pct(a: Any, b: Any) -> Optional[float]:
    x, y = _f(a), _f(b)
    if x is None or y in (None, 0):
        return None
    return round((x / y - 1) * 100, 3)


def get_eltdx_auction(codes: str, date: str = "", phase: str = "") -> Union[Dict[str, Any], ToolResult]:
    """查询指定日期的集合竞价撮合快照和过程点（从本地库读，不连主站）。

    数据由 eltdx_auction 作业落库；未落库的日期返回空 data。

    Args:
        codes: 股票代码，逗号分隔，如 '000001,sh600000'；空串=当日全市场
        date: 交易日 YYYY-MM-DD，默认今天
        phase: 过程点阶段过滤 open=早盘09:15~09:25 / tail=尾盘14:57~15:00 / 空=不过滤

    Returns:
        {"date": 日期, "count": N, "data": {代码: {
            "snapshot": {open_price, pre_close_price, open_volume, open_amount,
                         open_change_pct, match_price, match_volume, order_count, side},
            "series": [{time_label, phase, price, matched_volume, unmatched_volume,
                        unmatched_direction_raw}],
            "series_count": 过程点数,
            "close": {close_price, close_volume, close_amount, order_count,
                      price_delta_raw, side} 或 None（15:00 正式收盘撮合）}},
         "error": None}；代码无数据时 data[码]={"error": "无竞价数据"}
    """
    try:
        day = _day(date)
        code_list = _codes(codes)
        snaps = query_snapshots(day, code_list or None)
        points = query_series(day, code_list or None, phase=phase)
        closes = query_closes(day, code_list or None)
        by_code: Dict[str, List[Dict[str, Any]]] = {}
        for p in points:
            by_code.setdefault(str(p.get("symbol")), []).append({
                "time_label": p.get("time_label"), "phase": p.get("phase"),
                "price": _f(p.get("price")), "matched_volume": _f(p.get("matched_volume")),
                "unmatched_volume": _f(p.get("unmatched_volume")),
                "unmatched_direction_raw": p.get("unmatched_direction_raw"),
            })
        snap_map = {str(s.get("symbol")): s for s in snaps}
        close_map = {str(x.get("symbol")): x for x in closes}
        all_codes = sorted(set(snap_map) | set(by_code) | set(close_map))
        out: Dict[str, Any] = {}
        for c in all_codes:
            s = snap_map.get(c)
            pts = by_code.get(c, [])
            cl = close_map.get(c)
            if not s and not pts and not cl:
                out[c] = {"error": "无竞价数据"}
                continue
            out[c] = {
                "snapshot": {
                    "open_price": _f(s.get("open_price")) if s else None,
                    "pre_close_price": _f(s.get("pre_close_price")) if s else None,
                    "open_volume": _f(s.get("open_volume")) if s else None,
                    "open_amount": _f(s.get("open_amount")) if s else None,
                    "open_change_pct": _f(s.get("open_change_pct")) if s else None,
                    "match_price": _f(s.get("match_price")) if s else None,
                    "match_volume": _f(s.get("match_volume")) if s else None,
                    "order_count": s.get("order_count") if s else None,
                    "side": s.get("side") if s else None,
                } if s else None,
                "series": pts,
                "series_count": len(pts),
                "close": {
                    "close_price": _f(cl.get("close_price")),
                    "close_volume": _f(cl.get("close_volume")),
                    "close_amount": _f(cl.get("close_amount")),
                    "order_count": cl.get("order_count"),
                    "price_delta_raw": cl.get("price_delta_raw"),
                    "side": cl.get("side"),
                } if cl else None,
            }
        return {"date": day, "count": len(out), "data": out, "error": None}
    except Exception as e:
        logger.warning("get_eltdx_auction failed: %s", e)
        return ToolResult(success=False, error=str(e), metadata={"retriable": False})


def analyze_eltdx_auction(codes: str, date: str = "") -> Union[Dict[str, Any], ToolResult]:
    """分析集合竞价强弱：高开幅度、撮放量、未匹配方向、抢筹/撤单特征。

    全部基于本地库竞价数据计算，不接主站、不臆造信号。字段语义：
    open_change_pct=开盘涨幅%；open_volume=09:25撮合量（手）；
    unmatched_direction_raw 为 eltdx 原始方向码（1/-1），
    解读依赖主站语义，**只作参考、不当独立买卖信号**。
    尾盘 series 是 14:57~14:59:51 的竞价快照流，末帧不含 15:00 正式收盘撮合；
    收盘正式撮合存同一快照表的 close_* 列（与 09:25 开盘快照同行）。日线 close
    可能只是 14:57 连续竞价末价（实测 002579 日线 22.32 vs 真收盘 22.37），
    收盘分析必须用 close_*。

    Args:
        codes: 股票代码，逗号分隔；空串=当日全市场
        date: 交易日 YYYY-MM-DD，默认今天

    Returns:
        {"date": 日期, "count": N, "data": {代码: {
            "gap_pct": 开盘涨幅, "gap_level": 高开/平开/低开分档,
            "amount_yi": 竞价成交额亿元, "match_volume": 撮合量手,
            "order_count": 撮合笔数,
            "open_pts": 早盘过程点数, "tail_pts": 尾盘过程点数,
            "open_price_drift_pct": 早盘首末价漂移%,
            "matched_growth_pct": 早盘已匹配量增幅%,
            "unmatched_last": 早盘末点未匹配量,
            "unmatched_dir_last": 早盘末点原始方向码,
            "tail_drift_pct": 尾盘首末价漂移%,
            "tail_matched_first": 尾盘首点已匹配量(手),
            "tail_matched_last": 尾盘末点已匹配量(手,14:59:51快照,非15:00正式撮合),
            "tail_matched_growth_pct": 尾盘已匹配量增幅%（首点基数近0，
                全市场普遍极高、无个股区分度，仅作参考，勿作抢筹证据）,
            "tail_unmatched_last": 尾盘末点未匹配量(手),
            "tail_unmatched_max": 尾盘未匹配量峰值(手),
            "tail_price_high": 尾盘过程最高价, "tail_price_low": 尾盘过程最低价,
            "tail_price_last": 尾盘过程末点价(14:59:51快照,非15:00正式撮合价),
            "close_price": 15:00正式收盘价, "close_volume": 收盘撮合量手,
            "close_amount": 收盘成交额元, "close_order_count": 收盘撮合笔数,
            "close_gap_pct": 收盘价相对前收涨幅%,
            "close_vs_tail_last_pct": 收盘价相对尾盘过程末点跳变%,
            "close_price_delta_raw": 主站原始涨跌分（相对14:57末笔）,
            "signals": [信号串]}},
         "error": None}；无数据码在 data[码] 内给 {"error": ...}
    """
    try:
        day = _day(date)
        code_list = _codes(codes)
        snaps = query_snapshots(day, code_list or None)
        points = query_series(day, code_list or None)
        closes = query_closes(day, code_list or None)
        hi = _env_f("QD_AUCTION_GAP_HIGH_PCT", 3.0)
        lo = _env_f("QD_AUCTION_GAP_LOW_PCT", -3.0)
        drift_hi = _env_f("QD_AUCTION_DRIFT_PCT", 1.0)
        growth_hi = _env_f("QD_AUCTION_GROWTH_PCT", 30.0)

        by_code: Dict[str, List[Dict[str, Any]]] = {}
        for p in points:
            by_code.setdefault(str(p.get("symbol")), []).append(p)
        close_map = {str(x.get("symbol")): x for x in closes}

        out: Dict[str, Any] = {}
        for s in snaps:
            c = str(s.get("symbol"))
            pts = by_code.get(c, [])
            cl = close_map.get(c) or {}
            op = [p for p in pts if p.get("phase") == "open"]
            tp = [p for p in pts if p.get("phase") == "tail"]
            gap = _f(s.get("open_change_pct"))
            if gap is None:
                gap = _pct(s.get("open_price"), s.get("pre_close_price"))
            level = "unknown"
            if gap is not None:
                level = "高开" if gap >= hi else ("低开" if gap <= lo else "平开")
            amount = _f(s.get("open_amount"))
            drift = _pct(op[-1].get("price"), op[0].get("price")) if len(op) >= 2 else None
            growth = _pct(op[-1].get("matched_volume"), op[0].get("matched_volume")) if len(op) >= 2 else None
            tail_drift = _pct(tp[-1].get("price"), tp[0].get("price")) if len(tp) >= 2 else None
            tail_first, tail_last = (tp[0] if tp else {}), (tp[-1] if tp else {})
            tail_m_first = _f(tail_first.get("matched_volume"))
            tail_m_last = _f(tail_last.get("matched_volume"))
            tail_growth = _pct(tail_m_last, tail_m_first) if len(tp) >= 2 else None
            tail_un_last = _f(tail_last.get("unmatched_volume"))
            unmatched_vals = [_f(p.get("unmatched_volume")) for p in tp]
            unmatched_vals = [v for v in unmatched_vals if v is not None]
            tail_un_max = max(unmatched_vals) if unmatched_vals else None
            price_vals = [_f(p.get("price")) for p in tp]
            price_vals = [v for v in price_vals if v is not None]
            tail_p_high = max(price_vals) if price_vals else None
            tail_p_low = min(price_vals) if price_vals else None
            tail_p_last = _f(tail_last.get("price"))
            close_price = _f(cl.get("close_price"))
            close_gap = _pct(close_price, s.get("pre_close_price"))
            close_vs_tail = _pct(close_price, tail_last.get("price"))
            last = op[-1] if op else {}
            signals: List[str] = []
            if gap is not None and gap >= hi:
                signals.append("竞价高开")
            elif gap is not None and gap <= lo:
                signals.append("竞价低开")
            if drift is not None and drift >= drift_hi:
                signals.append("早盘竞价价格上移")
            elif drift is not None and drift <= -drift_hi:
                signals.append("早盘竞价价格下移")
            if growth is not None and growth >= growth_hi:
                signals.append("早盘撮合量快速累积")
            if last.get("unmatched_direction_raw") is not None:
                signals.append("末点未匹配方向码=%s" % last["unmatched_direction_raw"])
            if tail_drift is not None and tail_drift >= drift_hi:
                signals.append("尾盘竞价价格上移")
            elif tail_drift is not None and tail_drift <= -drift_hi:
                signals.append("尾盘竞价价格下移")
            if tail_un_max is not None and tail_un_last is not None and tail_un_max > 0:
                if tail_un_last >= tail_un_max * 0.8:
                    signals.append("尾盘未匹配量居于高位")
            if close_vs_tail is not None and close_vs_tail >= drift_hi:
                signals.append("收盘竞价拉升")
            elif close_vs_tail is not None and close_vs_tail <= -drift_hi:
                signals.append("收盘竞价跳水")
            out[c] = {
                "gap_pct": gap, "gap_level": level,
                "amount_yi": round(amount / 1e8, 4) if amount is not None else None,
                "match_volume": _f(s.get("match_volume")),
                "order_count": s.get("order_count"),
                "open_pts": len(op), "tail_pts": len(tp),
                "open_price_drift_pct": drift,
                "matched_growth_pct": growth,
                "unmatched_last": _f(last.get("unmatched_volume")),
                "unmatched_dir_last": last.get("unmatched_direction_raw"),
                "tail_drift_pct": tail_drift,
                "tail_matched_first": tail_m_first,
                "tail_matched_last": tail_m_last,
                "tail_matched_growth_pct": tail_growth,
                "tail_unmatched_last": tail_un_last,
                "tail_unmatched_max": tail_un_max,
                "tail_price_high": tail_p_high,
                "tail_price_low": tail_p_low,
                "tail_price_last": tail_p_last,
                "close_price": close_price,
                "close_volume": _f(cl.get("close_volume")),
                "close_amount": _f(cl.get("close_amount")),
                "close_order_count": cl.get("order_count"),
                "close_gap_pct": close_gap,
                "close_vs_tail_last_pct": close_vs_tail,
                "close_price_delta_raw": cl.get("price_delta_raw"),
                "signals": signals,
            }
        for c in code_list:
            bare = c.strip().lstrip("shszbj")
            if bare not in out and c not in out:
                out[c] = {"error": "无竞价数据"}
        return {"date": day, "count": len(out), "data": out, "error": None}
    except Exception as e:
        logger.warning("analyze_eltdx_auction failed: %s", e)
        return ToolResult(success=False, error=str(e), metadata={"retriable": False})


_SCAN_GUIDE = {
    "FIELDS": (
        "gap_pct=今日开盘竞价涨幅%；amount_yi=今日开盘竞价金额(亿)；"
        "match_volume_wan=竞价撮合量(万手)；order_count=撮合笔数；"
        "yc_amount_yi=昨日收盘竞价金额(亿)；overnight_ratio=隔夜承接比=今开竞价金额/昨收竞价金额"
        "（>=5 属显著承接、>=10 常见于消息/连板驱动，比值为相对强度非绝对含义）；"
        "gap_level=高开/平开/低开；open_price/pre_close=开盘竞价价/前收。"
    ),
    "READ": (
        "排序按今日开盘竞价金额降序=竞价热度榜。三种典型读法："
        "① 高开+高overnight_ratio=隔夜资金抢筹（连板/消息票典型）；"
        "② 低开+大额竞价=获利盘兑现分歧，开盘承接强弱看随后半小时量价（realtime_snapshot 链路）；"
        "③ 平开+竞价金额平平=无信息量。"
    ),
    "DISCIPLINE": (
        "竞价信号日内时效强（开盘定调，随盘中衰减），不构成持续流入证据、不单独定方向；"
        "涨停开盘（gap 触板）竞价金额大=封单意愿强但买不进，只作强度参考；"
        "数据为本地 auction_0925 落库口径，未落库日期会显式返回 missing，不要重试同一日期。"
    ),
}


def scan_eltdx_auction(date: str = "", top_n: int = 25,
                       min_amount_yi: float = 0.1) -> Union[Dict[str, Any], ToolResult]:
    """全市场集合竞价异动快速扫描（本地 auction_0925 落库口径，盘前/盘中可调）。

    扫描当日全市场开盘竞价（09:25 撮合快照），结合**昨日收盘竞价撮合**
    计算隔夜承接比：今开竞价金额 ÷ 昨收竞价金额。按今日竞价金额降序返回
    前 top_n 只，用于早盘快速预判（竞价热度榜 / 抢筹 / 兑现分歧识别）。

    Args:
        date: 交易日 YYYY-MM-DD，默认今天
        top_n: 返回条数上限（默认 25，范围 1~100）
        min_amount_yi: 竞价金额门槛（亿，默认 0.1），过滤无信息量的小票

    Returns:
        {"date", "prev_date", "count", "top": [{code, name?, gap_pct, gap_level,
        open_price, pre_close, amount_yi, match_volume_wan, order_count,
        yc_amount_yi, overnight_ratio, signals}], "report_guide": {...},
        "meta": {caliber, n_market, n_pass}, "error": None}
    """
    try:
        day = _day(date)
        top_n = max(1, min(100, int(top_n)))
        min_amt = float(min_amount_yi)

        from app.data_sources.eltdx_auction import query_snapshots
        from app.utils.trading_calendar import prev_trading_day
        try:
            prev_day = str(prev_trading_day(day))[:10]
        except Exception:
            prev_day = ""
        snaps = query_snapshots(day, None) or []
        if not snaps:
            return {"date": day, "error": f"{day} 竞价快照未落库（auction_0925 无数据）",
                    "retriable": False}
        prev_map: Dict[str, Dict[str, Any]] = {}
        if prev_day:
            try:
                prev_map = {str(s.get("symbol")): s
                            for s in (query_snapshots(prev_day, None) or [])}
            except Exception as e:
                logger.warning("scan prev snaps failed: %s", e)

        hi = _env_f("QD_AUCTION_GAP_HIGH_PCT", 3.0)
        lo = _env_f("QD_AUCTION_GAP_LOW_PCT", -3.0)
        ratio_hi = _env_f("QD_AUCTION_OVERNIGHT_RATIO_HI", 5.0)

        rows: List[Dict[str, Any]] = []
        for s in snaps:
            amount = _f(s.get("open_amount"))
            if amount is None or amount < min_amt * 1e8:
                continue
            gap = _f(s.get("open_change_pct"))
            if gap is None:
                gap = _pct(s.get("open_price"), s.get("pre_close_price"))
            yc_amt = _f((prev_map.get(str(s.get("symbol"))) or {}).get("close_amount"))
            ratio = round(amount / yc_amt, 1) if yc_amt and yc_amt > 0 else None
            mv = _f(s.get("match_volume"))
            signals: List[str] = []
            if gap is not None:
                if gap >= hi:
                    signals.append("竞价高开")
                elif gap <= lo:
                    signals.append("竞价低开")
                if gap >= 9.7:
                    signals.append("竞价涨停开盘")
            if ratio is not None and ratio >= ratio_hi and (gap is None or gap > 0):
                signals.append("隔夜强承接")
            if ratio is not None and ratio >= ratio_hi and gap is not None and gap <= lo:
                signals.append("低开大承接(分歧)")
            rows.append({
                "code": str(s.get("symbol") or ""),
                "gap_pct": gap,
                "gap_level": ("高开" if (gap is not None and gap >= hi) else
                              ("低开" if (gap is not None and gap <= lo) else "平开")),
                "open_price": _f(s.get("open_price")),
                "pre_close": _f(s.get("pre_close_price")),
                "amount_yi": round(amount / 1e8, 3),
                "match_volume_wan": round(mv / 1e4, 1) if mv is not None else None,
                "order_count": s.get("order_count"),
                "yc_amount_yi": round(yc_amt / 1e8, 3) if yc_amt is not None else None,
                "overnight_ratio": ratio,
                "signals": signals,
            })
        rows.sort(key=lambda r: -(r.get("amount_yi") or 0))
        n_pass = len(rows)
        return {
            "date": day,
            "prev_date": prev_day,
            "count": min(len(rows), top_n),
            "top": rows[:top_n],
            "report_guide": dict(_SCAN_GUIDE),
            "meta": {"caliber": "auction_0925_open+prev_close", "n_market": len(snaps),
                     "n_pass": n_pass, "min_amount_yi": min_amt},
            "error": None,
        }
    except Exception as e:
        logger.warning("scan_eltdx_auction failed: %s", e)
        return ToolResult(success=False, error=str(e), metadata={"retriable": False})
