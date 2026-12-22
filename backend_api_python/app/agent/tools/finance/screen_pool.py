# -*- coding: utf-8 -*-
"""screen_pool —— 全市场选股管道（金融域通用工具，2026-12-11 从 market-screener
技能选人层搬迁）。

【为什么工具化】universe 加载（七池聚合）+ KPI 过滤（均线/换手）是纯管道、零
任务意图——板块轮动诊断、环境强弱分层等任何金融数据任务都能复用。market-screener
技能退役为薄壳（方法论文档+展示规制），数据管道在此。

【拆线】管道（本文件：加载/过滤）vs 意图（技能文档：短中线池什么算入选、
高度判定、晋级筛选、竞价策略）。

【数值一致】管道代码自技能 _pools/_filter **搬迁**（非复制），数值逐位不变；
技能模块已改为薄壳 re-export 本文件。回评红线（claims 抽法）不受影响。

短中线池常量（工具 docstring 声明，可 env 覆盖）：
  · 均线快/慢/换手下限：QD_SCR_MA_FAST=10 / QD_SCR_MA_SLOW=20 / QD_SCR_TURNOVER_MIN=4.0
  · 池来源：涨停池/炸板池/龙虎榜/人气榜/连板/昨日首板/昨日炸板（七池聚合，_pools 原口径；历史池已移除）
    连板池口径（2026-12-22 改）：当日连续涨停天数 >= QD_SCR_LB_MIN（默认 2），即 continuous_zt_days
"""
from __future__ import annotations


import os
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from app.utils.logger import get_logger
from ...utils.env_helpers import _env_int as _env_int_impl, _env_float as _env_float_impl
from .._provider import ToolResult

def _env_int(name, default):
    return _env_int_impl(name, default, min_value=None, log=True)

def _env_float(name, default):
    return _env_float_impl(name, default, min_value=None, log=True)

logger = get_logger(__name__)


def _limit_frac(code: str) -> float:
    """板块名义涨停幅度（0~1，如 0.098/0.198），读市场事实源 a.yaml。"""
    from ...utils.market_rules import board_of, nominal_up_pct
    return nominal_up_pct(board_of(code))


def _norm_code(raw: Any) -> str:
    """代码归一化为 6 位裸码：去后缀、去空格、补前导零。非 6 位数字返回空串。"""
    s = str(raw or "").strip().split(".")[0].strip()
    if not s:
        return ""
    if s.isdigit():
        return s.zfill(6) if len(s) < 6 else s[:6]
    return ""





def _settled_day(day: str = "") -> str:
    """数据日归一：盘中（未到 15:00）不把"正在形成"的当日当数据日。

    【根因】涨停/炸板池与日线都在**收盘后**才定稿，而 `current_data_day()` 在
    09:15 之后就把锚点翻到"今天"。此时向 `limit_pool` 要今天的池 → 库内必然空
    → 回落远端 akshare → 超时（实测 8s×三池）→ `limit_pool` 按纪律抛 RuntimeError
    → 整条 screen_pool 失败（2026-12-18 09:30 实测：候选池全空）。
    盘中要选股，正确锚点就是**上一个已完结交易日**（当日池还在变）。
    15:00 之后不再改锚——那时当日的池/日线开始落库。
    """
    d = str(day or "").strip()[:10]
    today = datetime.now().strftime("%Y-%m-%d")
    if d and d != today:
        return d
    try:
        from app.utils.trading_calendar import is_trading_day_today, prev_trading_day
        from app.utils.trading_calendar import current_data_day
        d = d or str(current_data_day())[:10]
        if (d == today and datetime.now().strftime("%H:%M") < "15:00"
                and is_trading_day_today()):
            return str(prev_trading_day(d, 1) or d)[:10]
    except Exception:
        return d
    return d


def _load_lhb(day: str) -> Dict[str, Dict[str, Any]]:
    """a 龙虎榜：按日取，保留 buy/sell_amount 与 buy/sell_seat_count。

    ⚠ 发布时效：D 日榜 17:00-17:30 才出。若 day 当天榜未发布，调用方应显式
    传上一交易日；本函数不代为裁剪（与 cn_stock_ext.lhb 契约一致）。
    """
    from app.data_sources.cn_stock_ext import lhb
    rows = lhb(trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = _norm_code(r.get("stock_code"))
        if not code:
            continue
        prev = out.get(code)
        cur = {
            "buy_amount": float(r.get("buy_amount") or 0),
            "sell_amount": float(r.get("sell_amount") or 0),
            "buy_seat_count": int(r.get("buy_seat_count") or 0),
            "sell_seat_count": int(r.get("sell_seat_count") or 0),
            "reason": str(r.get("reason") or ""),
            "stock_name": str(r.get("stock_name") or ""),
        }
        if prev:
            for k in ("buy_amount", "sell_amount", "buy_seat_count", "sell_seat_count"):
                cur[k] = float(prev[k]) + float(cur[k]) if "amount" in k else int(prev[k]) + int(cur[k])
        out[code] = cur
    return out


def _load_hot(day: str, top: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """b 热榜：前 top 名，{code: {rank, stock_name}}（rank 越小越热）。"""
    from app.data_sources.dragon_tiger_local import query_hot_rank
    n = top if top is not None else _env_int("QD_SCR_HOT_TOP", 100)
    rows = query_hot_rank(trade_date=day)
    rows = sorted(rows, key=lambda r: int(r.get("rank") or 9999))
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows[:n]:
        code = _norm_code(r.get("stock_code"))
        if code:
            out[code] = {
                "rank": int(r.get("rank") or 0),
                "stock_name": str(r.get("stock_name") or ""),
            }
    return out


def _load_broken(day: str) -> Dict[str, Dict[str, Any]]:
    """c 炸板池：保留 zt_time/open_count，丢 open_count > QD_SCR_BROKEN_MAX 的烂板。"""
    from app.data_sources.cn_stock_ext import limit_pool
    cap = _env_int("QD_SCR_BROKEN_MAX", 5)
    rows = limit_pool("broken_board_pool", trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = _norm_code(r.get("stock_code"))
        if not code:
            continue
        opens = int(r.get("open_count") or 0)
        if opens > cap:
            continue
        out[code] = {
            "zt_time": str(r.get("zt_time") or ""),
            "break_time": str(r.get("break_time") or ""),
            "open_count": opens,
            "stock_name": str(r.get("stock_name") or ""),
        }
    return out


def _load_zt(day: str) -> Dict[str, Dict[str, Any]]:
    """d 涨停池：zt_time/seal_amount/turnover_rate/continuous_zt_days/sector。

    追加波次派生（2026-12-04 v2，用户裁定口径）：wave_start/wave_days/wave_zt/
    wave_density/wave_low_price = 从**K线低位启动的首板**起统计的「N天M板」波次，
    断板密度 < QD_SCR_WAVE_MIN_DENSITY(默认50%) 的部分不并入——5天2板(40%)
    这类散板不算高度。**高度判定用 wave_zt，continuous_zt_days 只表达"连续"**
    （断一天即归零，会把高位反包股压成 1~2 板）。涨停判定按该板阈值 +
    QD_SCR_LB_TOL 容差（与波次统计同口径），不新增第二套阈值；
    K 线取数失败时该批字段缺失（下游回退连续口径）。
    """
    from app.data_sources.cn_stock_ext import limit_pool
    rows = limit_pool("limit_up_pool", trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = _norm_code(r.get("stock_code"))
        if not code:
            continue
        out[code] = {
            "zt_time": str(r.get("zt_time") or ""),
            "seal_amount": float(r.get("seal_amount") or 0),
            "turnover_rate": float(r.get("turnover_rate") or 0),
            "continuous_zt_days": int(r.get("continuous_zt_days") or 0),
            "sector": str(r.get("sector") or ""),
            "reason": str(r.get("reason") or ""),
            "open_count": int(r.get("open_count") or 0),
            "stock_name": str(r.get("stock_name") or ""),
        }
    if out:
        _wave = _zt_wave_stats(day, list(out))
        if isinstance(_wave, dict):
            for code, rec in _wave.items():
                out[code].update(rec)
    return out


def _load_prev_zt(day: str) -> Dict[str, Dict[str, Any]]:
    """g 昨日首板池：上一交易日涨停且 continuous_zt_days==1 的股票。

    为什么需要：当日涨停池 `zt` 只含**今日**涨停——昨日首板若今日既未续板、
    也未炸板，就不在当日任何池里，导致「1进2」候选在候选宇宙层缺失。本池
    专门把昨日首板补入 universe，供 1进2 接力分析（仅首板，==1）。
    """
    from app.data_sources.cn_stock_ext import limit_pool
    from app.utils.trading_calendar import prev_trading_day
    prev = prev_trading_day(day, 1)
    if not prev:
        return {}
    rows = limit_pool("limit_up_pool", trade_date=prev)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = _norm_code(r.get("stock_code"))
        if not code:
            continue
        if int(r.get("continuous_zt_days") or 0) != 1:
            continue
        out[code] = {
            "y1_zt": True, "y1_zt_days": 1,
            "y1_zt_time": str(r.get("zt_time") or ""),
            "y1_seal_amount": float(r.get("seal_amount") or 0),
            "y1_turnover_rate": float(r.get("turnover_rate") or 0),
            "stock_name": str(r.get("stock_name") or ""),
        }
    return out


def _load_prev_broken(day: str) -> Dict[str, Dict[str, Any]]:
    """h 昨日炸板池：上一交易日炸板的股票。

    给「昨日炸板→今日回封/承接」候选播种（封板未遂的接力观察），与当日
    炸板池 `broken` 语义区分开（那是今日炸板）。
    """
    from app.data_sources.cn_stock_ext import limit_pool
    from app.utils.trading_calendar import prev_trading_day
    prev = prev_trading_day(day, 1)
    if not prev:
        return {}
    rows = limit_pool("broken_board_pool", trade_date=prev)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = _norm_code(r.get("stock_code"))
        if not code:
            continue
        out[code] = {
            "y1_broken": True,
            "y1_break_time": str(r.get("break_time") or ""),
            "y1_open_count": int(r.get("open_count") or 0),
            "stock_name": str(r.get("stock_name") or ""),
        }
    return out


def _wave_for_code(code: str, bars: List[dict], *, min_density: float,
                   break_days: int, tol: float) -> Optional[Dict[str, Any]]:
    """单票「N天M板」断波统计（纯计算、不取数）。口径见 `_zt_wave_stats`。

    独立成纯函数是为了让 `_apply_filter` 能复用已取到的日线补算候选票高度，
    不新增第二次 `kline_batch`（候选票不在当日涨停池里，拿不到 `_load_zt` 的波次）。
    """
    arr = sorted((b for b in (bars or []) if float(b.get("close") or 0) > 0),
                 key=lambda b: str(b.get("time") or ""))
    if len(arr) < 2:
        return None
    flags: List[int] = []
    for i in range(1, len(arr)):
        prev_close = float(arr[i - 1].get("close") or 0)
        close = float(arr[i].get("close") or 0)
        if prev_close <= 0 or close <= 0:
            flags.append(0)
            continue
        pct = (close - prev_close) / prev_close * 100
        flags.append(1 if pct >= _limit_frac(code) * 100.0 - tol else 0)
    zt_idx = [i for i, f in enumerate(flags) if f == 1]
    if not zt_idx:
        return None
    last = zt_idx[-1]
    # ① 断波：连续 break_days 个无涨停日即断，窗口下界停在断点后的第一个涨停
    lo, run = last, 0
    for j in range(last - 1, -1, -1):
        if flags[j] == 0:
            run += 1
            if run >= break_days:
                break
            continue
        run = 0
        lo = j
    first = next(i for i in range(lo, last + 1) if flags[i] == 1)
    # ② 密度闸（严格 >）：不足则丢掉窗口内最早的涨停（属上一波），直到满足
    while True:
        wave_days = last - first + 1
        wave_zt = sum(flags[first:last + 1])
        if wave_zt <= 1 or wave_zt / float(wave_days) > min_density:
            break
        nxt = next((i for i in range(first + 1, last + 1) if flags[i] == 1), None)
        if nxt is None:
            break
        first = nxt
    wave_days = last - first + 1
    wave_zt = sum(flags[first:last + 1])
    density = wave_zt / float(wave_days) if wave_days else 0.0
    return {
        # flags[k] 的涨幅实现日是 arr[k+1]：日期取 arr[first+1]，
        # 低位启动价取波首前一日收盘 arr[first]
        "wave_start": str(arr[first + 1].get("time") or "")[:10],
        "wave_days": int(wave_days),
        "wave_zt": int(wave_zt),
        "wave_density": round(density, 2),
        "wave_valid": bool(density > min_density),
        "wave_low_price": float(arr[first].get("close") or 0),
    }


def _ema(vals: List[float], n: int) -> List[float]:
    """指数移动平均（首值即首根收盘，之后按 2/(n+1) 迭代）。"""
    k = 2.0 / (n + 1)
    out: List[float] = []
    e: Optional[float] = None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def _ta_forms(bars: List[dict]) -> Dict[str, Any]:
    """均线 / MACD 形态标签（日线、前复权；确定性离散值）。

    口径与 market-screener 原 `_ta_forms` 完全一致（MACD 12/26/9，MA 5/10/20，
    EMA 从窗口首根起算）；2026-12-22 从技能下放到管道，作为日线事实一并落盘。
    """
    closes = [float(b["close"]) for b in (bars or [])
              if b.get("close") is not None and float(b.get("close") or 0) > 0]
    if len(closes) < 26:
        return {}
    out: Dict[str, Any] = {}
    ema12, ema26 = _ema(closes, 12), _ema(closes, 26)
    dif = [a - b for a, b in zip(ema12, ema26)]
    dea = _ema(dif, 9)
    hist = [(d - e) * 2 for d, e in zip(dif, dea)]
    out["macd_dif"] = round(dif[-1], 3)
    out["macd_dea"] = round(dea[-1], 3)
    out["macd_pos"] = "零轴上" if dif[-1] > 0 else "零轴下"
    cross = "多头排列" if dif[-1] >= dea[-1] else "空头排列"
    for i in range(max(1, len(dif) - 3), len(dif)):
        if dif[i] > dea[i] and dif[i - 1] <= dea[i - 1]:
            cross = "近3日金叉"
            break
        if dif[i] < dea[i] and dif[i - 1] >= dea[i - 1]:
            cross = "近3日死叉"
            break
    out["macd_cross"] = cross
    if len(hist) >= 2:
        h0, h1 = hist[-2], hist[-1]
        if h1 > 0:
            out["macd_hist"] = "红柱放大" if h1 > h0 else "红柱缩短"
        else:
            out["macd_hist"] = "绿柱放大" if h1 < h0 else "绿柱缩短"
    ma = {n: sum(closes[-n:]) / n for n in (5, 10, 20)}
    out["ma_align"] = ("多头排列" if ma[5] > ma[10] > ma[20]
                       else "空头排列" if ma[5] < ma[10] < ma[20] else "均线纠缠")
    if len(closes) >= 25:
        ma20_prev = sum(closes[-25:-5]) / 20
        chg = (ma[20] / ma20_prev - 1) * 100 if ma20_prev else 0.0
        out["ma20_slope_pct"] = round(chg, 2)
        out["ma20_slope"] = "上翘" if chg > 0.3 else ("下弯" if chg < -0.3 else "走平")
    out["ma_spread_pct"] = (round((ma[5] - ma[20]) / ma[20] * 100, 2)
                            if ma[20] else None)
    px = closes[-1]
    out["above_ma_n"] = sum(1 for n in (5, 10, 20) if px > ma[n])
    if len(closes) >= 26:
        prev5, prev20 = sum(closes[-10:-5]) / 5, sum(closes[-25:-5]) / 20
        now5, now20 = sum(closes[-5:]) / 5, sum(closes[-20:]) / 20
        if prev5 <= prev20 and now5 > now20:
            out["ma_cross"] = "近5日MA5上穿MA20"
        elif prev5 >= prev20 and now5 < now20:
            out["ma_cross"] = "近5日MA5下穿MA20"
        else:
            out["ma_cross"] = "无交叉"
    return out


def _daily_facts(bars: List[dict]) -> Optional[Dict[str, Any]]:
    """从一份日线 bars（前复权）算候选日线事实（2026-12-22 下放到管道）。

    对应原 market-screener `_facts` 的字段与舍入，外加 `ta`（均线/MACD 形态）。
    公式与 `get_kline`+`_kline_summary` 同口径：ma 3 位、高低点 2 位、量比 3 位；
    `as_of=day` 的 kline_batch 不包含未收盘的今日 bar，无需再 trim。
    """
    valid: List[dict] = []
    for b in (bars or []):
        if not isinstance(b, dict):
            continue
        c = b.get("close")
        if c is None:
            continue
        try:
            if float(c) > 0:
                valid.append(b)
        except (TypeError, ValueError):
            continue
    closes = [float(b["close"]) for b in valid]
    n = len(closes)
    if n < 1:
        return None
    close = closes[-1]
    ma5 = round(sum(closes[-5:]) / 5, 3) if n >= 5 else None
    ma10 = round(sum(closes[-10:]) / 10, 3) if n >= 10 else None
    ma20 = round(sum(closes[-20:]) / 20, 3) if n >= 20 else None
    highs = [float(b["high"]) for b in valid if b.get("high") is not None]
    lows = [float(b["low"]) for b in valid if b.get("low") is not None]
    high20 = round(max(highs[-20:]), 2) if n >= 20 and len(highs) >= 20 else None
    low20 = round(min(lows[-20:]), 2) if n >= 20 and len(lows) >= 20 else None
    vols = [float(b.get("volume") or 0) for b in valid[-5:]]
    vol_ratio = None
    if len(vols) >= 5 and vols:
        avg5 = sum(vols) / 5.0
        if avg5 > 0:
            vol_ratio = round(vols[-1] / avg5, 3)
    ret5 = (round((close / closes[-6] - 1) * 100, 2) if n >= 6 else None)
    pos20 = (round((close - low20) / (high20 - low20) * 100, 1)
             if None not in (high20, low20) and high20 != low20 else None)
    dist_ma20 = (round((close / ma20 - 1) * 100, 2)
                 if ma20 is not None and ma20 > 0 else None)
    if None in (ma5, ma10):
        structure = "未知"
    elif close > ma5 > ma10:
        structure = "多头"
    elif ma20 is not None and close < ma10 and close < ma20:
        structure = "空头"
    elif ma20 is None and close < ma10:
        structure = "空头"
    else:
        structure = "震荡"
    out: Dict[str, Any] = {
        "close": round(close, 2),
        "ma5": ma5, "ma10": ma10, "ma20": ma20,
        "high_20d": high20, "low_20d": low20,
        "vol_ratio": vol_ratio, "ret5_pct": ret5,
        "pos20": pos20, "dist_ma20_pct": dist_ma20,
        "structure": structure,
    }
    ta = _ta_forms(valid)
    if ta:
        out["ta"] = ta
    return out


def _zt_wave_stats(day: str, codes: List[str]) -> Union[dict, ToolResult]:
    """统计「N天M板」波次（断波口径，2026-12-20 用户锁定）。

    口径（替代 2026-12-04 的「密度回溯」版）：
      · **断波**：从最近一个涨停日向前数，连续 QD_SCR_WAVE_BREAK_DAYS（默认 3）个
        无涨停日即断——断点之后的第一个涨停日就是波首。
      · **密度闸**：窗口涨停占比必须**严格大于** QD_SCR_WAVE_MIN_DENSITY（默认 0.5）；
        不足则丢掉窗口内更早的涨停（那属于上一波，断层已经把它切开）。
      · 波首 = 断波后首个涨停日；wave_low_price = 波首前一交易日收盘（低位启动价）。

    实例（1=涨停，从左到右由旧到新）：
      `00011001` → 断点在最后 3 个 0 之前 ⇒ 窗口 days4~8 = 5 日 3 板（0.6 > 0.5）= 3 板；
      `00110001` → 最后一个涨停前已连续 3 个 0 ⇒ 窗口只有它自己 = 1 板；
      `00011`    → 2 日 2 板 = 2 板。
      （旧实现把 `00011001` 算成 1 板：它按「密度仍 ≥0.5 才继续扩」，跨过 2 个 0
       后密度跌到 0.4 就停，正好把 3 板压成 1 板。）

    为什么必须重算：continuous_zt_days 是**严格连续**口径，断一天即归零，高位
    分批/反包形态会被显著低估（2026-12-03 002642：连续=2，实际 10天7板）。
    涨停判定按该板阈值 + QD_SCR_LB_TOL 容差（_wave_for_code），不引入第二套阈值。
    """
    from app.data_sources.screen_query import kline_batch_qfq as kline_batch
    tol = _env_float("QD_SCR_LB_TOL", 0.2)
    min_density = _env_float("QD_SCR_WAVE_MIN_DENSITY", 0.5)
    break_days = max(1, _env_int("QD_SCR_WAVE_BREAK_DAYS", 3))
    lookback = _env_int("QD_SCR_WAVE_LOOKBACK", 60)
    try:
        bars = kline_batch(sorted(set(codes)), days=lookback, as_of=day)["codes"]
    except Exception as e:
        logger.warning("[SCR] 波次统计取数失败（回退连续口径）: %s", e)
        return ToolResult(success=False, error=str(e))
    out: Dict[str, Dict[str, Any]] = {}
    for code in codes:
        rec = _wave_for_code(code, bars.get(code) or [], min_density=min_density,
                             break_days=break_days, tol=tol)
        if rec:
            out[code] = rec
    return out


def _close_auction_rows(day: str, codes: List[str]) -> Tuple[Dict[str, Dict[str, Any]], List[dict]]:
    """收盘集合竞价代理量（14:55~15:00 窗口）：tail3_ret / cl5_ret / cl5_vr。

    数据源 `screen_query.auction_proxy_1m`（kline_1m 复算，可回测）。尾盘常态只有
    14:55/14:56/14:57/15:00 四根 bar（14:58、14:59 进入集合竞价后无连续成交），
    窗口 bar 不足或前收缺失的票进 missing，**不补 0**。
    """
    from app.data_sources.screen_query import auction_proxy_1m
    res = auction_proxy_1m(day=day, codes=codes) or {}
    rows = {str(k): v for k, v in (res.get("rows") or {}).items() if isinstance(v, dict)}
    miss = list((res.get("meta") or {}).get("missing") or [])
    return rows, miss


def _load_lianban(day: str, zt: Optional[Dict[str, Dict[str, Any]]] = None,
                  minimum: Optional[int] = None) -> Dict[str, int]:
    """e 连板池：当日涨停池中「连续涨停天数 >= minimum」的股票。

    口径按用户裁定（2026-12-22，B 方案「连续涨停」）：
      · 复用涨停池的 continuous_zt_days（严格连续，断一天即归零），
        与市场日常「连板」语义一致；
      · 默认 minimum=2（1 板是首板，不算连板），env QD_SCR_LB_MIN 可覆盖；
      · 数据来源优先复用 `_collect` 已取到的当日 `zt`（单一事实源，不重复取数）；
        未传入时自行按日取 limit_up_pool。
    返回 {code: 连板天数}。
    """
    m = minimum if minimum is not None else _env_int("QD_SCR_LB_MIN", 2)
    if zt is None:
        from app.data_sources.cn_stock_ext import limit_pool
        zt = {}
        for r in limit_pool("limit_up_pool", trade_date=day):
            code = _norm_code(r.get("stock_code"))
            if code:
                zt[code] = {"continuous_zt_days": int(r.get("continuous_zt_days") or 0)}
    out: Dict[str, int] = {}
    for code, rec in (zt or {}).items():
        days = int((rec or {}).get("continuous_zt_days") or 0)
        if days >= m:
            out[code] = days
    return out


def _names_from_basic(codes: Set[str]) -> Union[dict, ToolResult]:
    """从 stock_basic_info 补齐各池未携带的股票名称（只读批量，缺库不阻断筛选）。"""
    if not codes:
        return {}
    try:
        from app.utils.db_market import get_market_db_manager
        mgr = get_market_db_manager()
        mgr.ensure_market_db("CNStock")
        with mgr._get_pool("CNStock").cursor() as cur:
            cur.execute("SELECT symbol, name FROM stock_basic_info WHERE symbol = ANY(%s)",
                        (sorted(codes),))
            return {_norm_code(s): str(n or "") for s, n in cur.fetchall()}
    except Exception as e:
        logger.warning("[SCR] stock_basic_info 名称补齐失败: %s", e)
        return ToolResult(success=False, error=str(e))


def _collect(day: str, *, with_lhb: bool = True) -> Dict[str, Any]:
    """第一步总入口：七池取数 → 代码归一化 → 统计每票在哪些池出现。

    Args:
        day: 目标交易日 YYYY-MM-DD
        with_lhb: False 时跳过龙虎榜（盘中当日榜未发布时用）

    """
    lhb = _load_lhb(day) if with_lhb else {}
    hot = _load_hot(day)
    broken = _load_broken(day)
    zt = _load_zt(day)
    lianban = _load_lianban(day, zt=zt)
    prev_zt = _load_prev_zt(day)
    prev_broken = _load_prev_broken(day)

    names: Dict[str, str] = {}
    for m in (lhb, broken, hot, zt, prev_zt, prev_broken):
        for code, rec in m.items():
            nm = rec.get("stock_name") if isinstance(rec, dict) else ""
            if nm:
                names[code] = str(nm)

    pool_maps = {
        "lhb": lhb, "hot": hot, "broken": broken, "zt": zt,
        "lianban": lianban,
        "prev_zt": prev_zt, "prev_broken": prev_broken,
    }
    universe: Dict[str, Dict[str, Any]] = {}
    for name, m in pool_maps.items():
        for code in m:
            rec = universe.setdefault(code, {"pools": [], "pool_count": 0})
            rec["pools"].append(name)
    lack = {c for c in universe if not names.get(c)}
    if lack:
        _extra = _names_from_basic(lack)
        if isinstance(_extra, dict):
            names.update({k: v for k, v in _extra.items() if v})

    for code, rec in universe.items():
        rec["pool_count"] = len(rec["pools"])
        if code in zt:
            rec.update(zt[code])
        if code in broken:
            rec.update({k: v for k, v in broken[code].items() if k not in rec})
        if code in hot:
            rec["hot_rank"] = hot[code]["rank"]
        if code in lianban:
            rec["lianban_days"] = lianban[code]
        if code in lhb:
            rec.update({k: v for k, v in lhb[code].items() if k not in rec})
        if code in prev_zt:
            rec["y1_zt"] = True
            rec.update({k: v for k, v in prev_zt[code].items() if k not in rec})
        if code in prev_broken:
            rec["y1_broken"] = True
            rec.update({k: v for k, v in prev_broken[code].items() if k not in rec})
        rec["stock_name"] = names.get(code, "")

    return {
        "day": day,
        "source": "screen_pool七池管道(cn_stock_ext+dragon_tiger_local+screen_query)",
        "universe": universe,
        "pools": pool_maps,
        "missing": [],
    }

# —— KPI 过滤（均线向上排列 + 换手率，_filter 搬迁）——


def _ma(vals: List[float], period: int) -> Optional[float]:
    if len(vals) < period:
        return None
    return sum(vals[-period:]) / period


def _apply_filter(universe: Dict[str, Dict[str, Any]], day: str) -> Dict[str, Any]:
    """第二步过滤，返回 {kept: {code: rec}, rejected: {code: reason}, meta}。

    universe 来自 _pools.collect()["universe"]。 MA 取数失败的代码进 rejected，
    不静默丢弃（宁可漏掉不能错）。
    """
    fast = _env_int("QD_SCR_MA_FAST", 10)
    slow = _env_int("QD_SCR_MA_SLOW", 20)
    min_turn = _env_float("QD_SCR_TURNOVER_MIN", 4.0)

    codes = sorted(universe)
    if not codes:
        return {"kept": {}, "rejected": {}, "daily": {},
                "meta": {"caliber": "empty", "count": 0}}

    from app.data_sources.screen_query import kline_batch_qfq as kline_batch
    # 波次统计要 wave_lookback 根（默认 60），比均线所需的 slow+12 长；一次取够，
    # 后续 _apply_filter 用同一份 bars 补算候选高度，不再第二次 kline_batch。
    # 2026-12-22 用户裁定「全部使用前复权」：过滤/波次/日线事实统一走 qfq 视图。
    wave_lookback = _env_int("QD_SCR_WAVE_LOOKBACK", 60)
    kd = kline_batch(codes, days=max(slow + 12, wave_lookback), as_of=day)
    bars_map = kd["codes"]
    daily: Dict[str, Dict[str, Any]] = {}
    for _code in codes:
        _f = _daily_facts(bars_map.get(_code) or [])
        if _f:
            daily[_code] = _f

    kept: Dict[str, Dict[str, Any]] = {}
    rejected: Dict[str, str] = {}
    turnover_snapshot_needed: Set[str] = set()

    for code, rec in universe.items():
        bars = bars_map.get(code) or []
        closes = [float(b.get("close") or 0) for b in bars if float(b.get("close") or 0) > 0]
        if len(closes) < slow + 1:
            rejected[code] = f"kline不足({len(closes)}<{slow + 1})"
            continue
        ma_f = _ma(closes, fast)
        ma_s = _ma(closes, slow)
        ma_f_prev = _ma(closes[:-1], fast)
        ma_s_prev = _ma(closes[:-1], slow)
        if None in (ma_f, ma_s, ma_f_prev, ma_s_prev):
            rejected[code] = "MA计算失败"
            continue
        if not (ma_f > ma_s and ma_f > ma_f_prev and ma_s > ma_s_prev):
            rejected[code] = "MA非向上排列"
            continue

        turn = float(rec.get("turnover_rate") or 0)
        if turn <= 0:
            turnover_snapshot_needed.add(code)
        elif turn < min_turn:
            rejected[code] = f"换手率{turn:.2f}%<{min_turn}%"
            continue

        out = dict(rec)
        out.update({"ma_fast": ma_f, "ma_slow": ma_s, "turnover_rate": turn})
        kept[code] = out

    caliber = "kline_1d_final"
    if turnover_snapshot_needed:
        try:
            from app.data_sources.screen_query import cross_section
            cs = cross_section(features=["turnover_pct"], codes=list(turnover_snapshot_needed),
                               end_day=day)
            for row in cs["rows"]:
                code = row.get("code")
                if code not in turnover_snapshot_needed:
                    continue
                turn = row.get("turnover_pct")
                if turn is None or float(turn) < min_turn:
                    rejected[code] = f"换手率快照{turn}%<{min_turn}%"
                    kept.pop(code, None)
                else:
                    kept[code]["turnover_rate"] = float(turn)
            for code in turnover_snapshot_needed:
                if code in kept and kept[code].get("turnover_rate", 0) > 0:
                    continue
                if code not in rejected:
                    rejected[code] = "换手率快照缺失"
            caliber = "kline_1d_final+snapshot_turnover"
        except Exception as e:
            logger.warning("[SCR] 换手率快照补充失败: %s", e)
            for code in turnover_snapshot_needed:
                rejected[code] = f"换手率缺失且快照失败: {type(e).__name__}"
            caliber = "kline_1d_final+snapshot_failed"

    # 波次高度补到候选（2026-12-21 修根因）：`wave_zt` 原本只挂在当日涨停池记录上，
    # 而选人层按规则⑤把封板票整体剔除 ⇒ 候选池里 `wave_zt` 结构性缺席，排序键
    # `|2−连板|` 的高度退化成「昨日首板/连板池」二值。这里用上面已取到的日线顺手
    # 补齐（同一份 bars，不新增取数），让高度对所有候选都成立。
    wave_filled = 0
    if kept:
        _tol = _env_float("QD_SCR_LB_TOL", 0.2)
        _density = _env_float("QD_SCR_WAVE_MIN_DENSITY", 0.5)
        _break = max(1, _env_int("QD_SCR_WAVE_BREAK_DAYS", 3))
        for code, rec in kept.items():
            w = _wave_for_code(code, bars_map.get(code) or [],
                               min_density=_density, break_days=_break, tol=_tol)
            if w:
                rec.update(w)
                wave_filled += 1

    return {
        "kept": kept,
        "rejected": rejected,
        "daily": daily,
        "meta": {"caliber": caliber, "input": len(universe),
                 "kept": len(kept), "fast": fast, "slow": slow,
                 "turnover_min": min_turn, "day": day,
                 "kline_adj": "qfq", "kline_caliber": kd.get("caliber"),
                 "daily_filled": len(daily),
                 # 换手口径披露（2026-12-15）：turnover_rate 为 0 的票走了盘中快照补，
                 # 早盘（<10:00）快照换手未累积、会系统性低估候选池；下游交付层据此披露。
                 "turnover_snapshot_used": caliber.endswith("+snapshot_turnover"),
                 "turnover_snapshot_count": len(turnover_snapshot_needed),
                 # 候选波次高度补齐数（0 表示该日候选均无有效波次，高度退回旧口径）
                 "wave_filled": wave_filled},
    }


def screen_pool(day: str, *, with_lhb: bool = True,
                with_close_auction: bool = False) -> Dict[str, Any]:
    """全市场选股管道（七池加载 → 均线/换手过滤），Agent/技能直调。

    落盘渐进披露（2026-12-11 用户裁定；2026-12-22 去掉 top5 示例字段）：
    数据本体全量写 tmp 文件、上下文只给路径+计数——观测信封瘦身（全量进
    上下文=几十 KB 观测），模型按需 read(路径) 取节加工。落盘 fail-open
    （失败回退全量进上下文）。与 plan_body/runner 批执行同哲学：数据不丢，信封精简。
    落盘文件顶层另含 `daily`（2026-12-22 下放）：全 universe 的日线事实（**前复权**：
    close/ma5/ma10/ma20/high_20d/low_20d/vol_ratio/ret5_pct/pos20/dist_ma20_pct/
    structure）+ `ta`（均线/MACD 形态标签），供 market-screener 不再重复取日线。

    Args:
        day: 目标交易日 YYYY-MM-DD
        with_lhb: False 跳过龙虎榜（盘中当日榜未发布时用）
        with_close_auction: True 时给过滤后候选补「收盘集合竞价」代理量
            （tail3_ret/cl5_ret/cl5_vr，来自 kline_1m 尾盘窗口）。**只有当日
            15:00 后（kline_1m 定稿）调用方才该传 True**；盘中传 True 只会拿到空表。
    """
    import json as _json
    import time as _t
    day = _settled_day(day)
    if not day:
        return ToolResult(success=False, error="无法解析数据日（交易日历不可用）")
    collected = _collect(day, with_lhb=with_lhb)
    filtered = _apply_filter(collected["universe"], day)
    # 收盘竞价（规则5：盘后观察级，15:00 前不缓存）。挂在 kept 记录上随落盘走，
    # 不新增取数链；缺失如实写 missing，不补 0。
    cau: Dict[str, Any] = {"n": 0, "as_of": day, "missing": []}
    if with_close_auction:
        try:
            _rows, _miss = _close_auction_rows(day, sorted(filtered["kept"]))
            for _c, _r in _rows.items():
                if _c in filtered["kept"]:
                    filtered["kept"][_c]["close_auction"] = _r
            cau = {"n": len(_rows), "as_of": day, "missing": _miss[:20],
                   "caliber": ("kline_1m 尾盘窗口 14:55~15:00（14:58/14:59 集合竞价"
                               "无连续成交，常态 4 根 bar）")}
        except Exception as e:
            logger.warning("[SCR] 收盘竞价取数失败: %s", e)
            cau = {"n": 0, "as_of": day,
                   "missing": [{"code": "*", "reason": f"{type(e).__name__}: {e}"}]}
    _p = ""
    try:
        # 根定位（cwd 无关）：__file__ 在工具执行面可能是相对路径（abspath 随
        # cwd 漂移）——向上探测含 app/agent 的祖先=backend_api_python。
        _f = os.path.abspath(__file__)
        _root = ""
        for _i in range(8):
            _f = os.path.dirname(_f)
            if os.path.isdir(os.path.join(_f, "app", "agent", "tools")):
                _root = _f
                break
        _d = os.path.join(_root or os.getcwd(), "tmp",
                          "universe_%s.json" % day)
        os.makedirs(os.path.dirname(_d), exist_ok=True)
        _filtered_out = {k: v for k, v in filtered.items() if k != "daily"}
        with open(_d, "w", encoding="utf-8") as _fh:
            _fh.write(_json.dumps({
                "day": day, "universe": collected["universe"],
                "pools": collected["pools"], "filtered": _filtered_out,
                "daily": filtered.get("daily") or {},
                "close_auction": cau,
            }, ensure_ascii=False))
        _p = _d
    except Exception:
        _p = ""
    # 板块统计前移（2026-12-11 用户裁定；2026-12-22 注释纠偏）：
    # zt_count/broken_count/seal_sum_yi 是对**当日涨停池 zt + 炸板池 broken 全量**
    # 的纯数据聚合（不按 kept 过滤，被拒票同样计入），管道算好随 counts 返回
    # ——技能/模型不再自己算（减小 AI 计算量）：
    #   · zt_count[key]      zt 池归属该板块的只数
    #   · broken_count[key]  broken 池归属该板块的只数
    #   · seal_sum_yi[key]   zt 池归属该板块的封单额合计（单位亿元，round 2）
    # key 为 "{kind}|{board}"，kind ∈ {industry, concept}；
    # 板块归属来自 screen_query.board_members(kind="both")，一股多板块会各计一次。
    _zt = {}
    _brk = {}
    _seal = {}
    try:
        from collections import defaultdict as _dd
        _zt_map = (collected.get("pools", {}) or {}).get("zt") or {}
        _brk_map = (collected.get("pools", {}) or {}).get("broken") or {}
        _zt_cnt: Dict[Tuple[str, str], int] = _dd(int)
        _brk_cnt: Dict[Tuple[str, str], int] = _dd(int)
        _seal_sum: Dict[Tuple[str, str], float] = _dd(float)
        _pool_boards: Dict[Tuple[str, str], List[str]] = _dd(list)
        _pool_codes = sorted(set(_zt_map) | set(_brk_map))
        if _pool_codes:
            from app.data_sources.screen_query import board_members as _bm
            _tags = _bm(_pool_codes, kind="both")
            for _kind, _m in _tags.items():
                for _code, _bs in _m.items():
                    for _b in _bs:
                        _pool_boards[(_kind, _b)].append(_code)
        for _key, _codes in _pool_boards.items():
            for _c in _codes:
                if _c in _zt_map:
                    _zt_cnt[_key] += 1
                    _seal_sum[_key] += float(_zt_map[_c].get("seal_amount") or 0)
                if _c in _brk_map:
                    _brk_cnt[_key] += 1
        _zt = {f"{k[0]}|{k[1]}": v for k, v in _zt_cnt.items()}
        _brk = {f"{k[0]}|{k[1]}": v for k, v in _brk_cnt.items()}
        _seal = {f"{k[0]}|{k[1]}": round(v / 1e8, 2) for k, v in _seal_sum.items()}
    except Exception:
        _zt, _brk, _seal = {}, {}, {}

    if _p:
        kept = filtered["kept"]
        return {
            "day": day,
            "counts": {"universe": len(collected["universe"]),
                       "kept": len(kept),
                       "pools": {k: len(v) for k, v in collected["pools"].items()},
                       "boards": {"zt_count": _zt, "broken_count": _brk,
                                   "seal_sum_yi": _seal}},
            "close_auction": cau,
            "path": _p,
            "按需读取": ('执行到对应步骤时用 read(file_path="%s") 取全量——'
                        '完整行/池明细/拒绝清单都在文件里，按需取不整篇灌入' % _p),
            "filtered_meta": filtered["meta"],
            "missing": collected.get("missing") or [],
        }
    # 落盘失败 fail-open：全量兜底（不断链）
    return {
        "day": day,
        "source": "screen_pool七池管道(cn_stock_ext+dragon_tiger_local+screen_query)",
        "universe": collected["universe"],
        "pools": collected["pools"],
        "filtered": filtered,
        "close_auction": cau,
        "missing": collected.get("missing") or [],
    }
