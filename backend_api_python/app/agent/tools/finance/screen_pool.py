# -*- coding: utf-8 -*-
"""screen_pool —— 全市场选股管道（金融域通用工具，2026-12-11 从 market-screener
技能选人层搬迁）。

【为什么工具化】universe 加载（六池聚合）+ KPI 过滤（均线/换手）是纯管道、零
任务意图——板块轮动诊断、环境强弱分层等任何金融数据任务都能复用。market-screener
技能退役为薄壳（方法论文档+展示规制），数据管道在此。

【拆线】管道（本文件：加载/过滤）vs 意图（技能文档：短中线池什么算入选、
高度判定、晋级筛选、竞价策略）。

【数值一致】管道代码自技能 _pools/_filter **搬迁**（非复制），数值逐位不变；
技能模块已改为薄壳 re-export 本文件。回评红线（claims 抽法）不受影响。

短中线池常量（工具 docstring 声明，可 env 覆盖）：
  · 六池平级（lhb / hot / broken / zt / lianban / prev_zt；2026-12-25 严格流程，所有池闸都在进入 universe 之前执行，龙虎榜闸先执行）：
    龙虎榜正向并行闸：机构>=2+换手>=10，或 KDJ金叉+RSI30~50，
    或 MA5下穿MA20+KDJ金叉；未命中者（内部集合）从六池同步剔除，不输出 drop 数据；
    zt 与 lianban 平级：共享原始 limit_up_pool 行，按 continuous_zt_days 分流（zt 首板 / lianban 连板），不是从 zt 池拆分；
    涨停池：原始涨停数据(首板)去 lhb_gate_drop 股票 → `_zt_gate`+高位/KDJ → universe；
    炸板池：原始炸板池去 lhb_gate_drop 股票 → `_broken_gate_filter`（MACD近5日金叉+KDJ超买剔除）→ universe；
    人气榜：原始人气榜去 lhb_gate_drop 股票 → 正向闸（MA20下弯 且 (KDJ金叉+K20~50 或 MA5下穿MA20 或 MA空头)）；
    未命中只移除 hot 归属（只过滤，不产生 drop/failed/计数/rejected 链路）；
    昨日首板：原始昨日涨停池去 lhb_gate_drop 股票 → 今日涨停移出 prev_zt；其余需 MA空头或MA20下弯（只过滤，不产生 drop/failed/计数/rejected 链路）；
    连板池（平级）：原始 limit_up_pool 连续涨停>=2 去 lhb_gate_drop 股票 → universe；不设额外池闸。
    打标：按各池“胜率分组”条件直接写 `t3_win_rate`（如 "69.0%"）；打标与闸是两套独立规则，不再输出普通/优秀。
    公共 _apply_filter 不执行任何池闸；MA 多头闸与换手≥4% 闸已于 2026-12-24 退役，原因与回测数字见 `_apply_filter` docstring
  · 池来源：涨停池/炸板池/龙虎榜/人气榜/连板/昨日首板（六池聚合；昨日炸板池已按用户裁定移除）
    连板池口径（2026-12-22 改）：当日连续涨停天数 >= QD_SCR_LB_MIN（默认 2），即 continuous_zt_days
"""
from __future__ import annotations


import os
import re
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
    """c 炸板池：保留 zt_time/open_count，丢 open_count > QD_SCR_BROKEN_MAX 的烂板。

    本函数只做原始池加载；炸板池闸（MACD近5日金叉+KDJ超买剔除）由 `_collect`
    在去掉 lhb_gate_drop 股票后、进 universe 前调用 `_broken_gate_filter` 执行。
    """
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
    if out:
        _wave = _zt_wave_stats(day, list(out))
        if isinstance(_wave, dict):
            for code, rec in _wave.items():
                out[code].update(rec)
    return out


def _load_zt(day: str) -> Dict[str, Dict[str, Any]]:
    """涨停数据原始行（limit_up_pool，含首板与连板），供 zt / lianban 两个平级池分流。

    zt_time/seal_amount/turnover_rate/continuous_zt_days/sector。

    追加波次派生（2026-12-23 用户口径）：wave_start/wave_days/wave_zt/
    wave_density/wave_low_price = 从**K线低位启动的首板**起统计的「N天M板」波次，
    前3天无涨停即断波，窗口涨停占比 >= QD_SCR_WAVE_MIN_DENSITY(默认50%) 才成立——
    4天2板(50%)算、5天2板(40%)这类散板不算高度；100011 断波后只算最后2天=2连板。
    **高度判定用 wave_zt，continuous_zt_days 只表达"连续"**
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
    # ① 断波：连续 break_days 个无涨停日即断，窗口下界停在断点前最后一个涨停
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
    # ② 密度闸（>=）：不足则丢掉窗口内最早的涨停（属上一波），直到满足
    while True:
        wave_days = last - first + 1
        wave_zt = sum(flags[first:last + 1])
        if wave_zt <= 1 or wave_zt / float(wave_days) >= min_density:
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
        "wave_valid": bool(density >= min_density),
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
    out["macd_dif_pct"] = (round(dif[-1] / closes[-1] * 100, 2)
                           if closes[-1] else None)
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
    # 炸板池闸用：近5日（含当日）是否出现 DIF 上穿 DEA（与近3日 macd_cross 分开，
    # 不改旧标签口径）。
    gold5 = False
    for i in range(max(1, len(dif) - 5), len(dif)):
        if dif[i] > dea[i] and dif[i - 1] <= dea[i - 1]:
            gold5 = True
            break
    out["macd_gold5"] = bool(gold5)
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
    # RSI14（Wilder）：用于连板/候选的 RSI30~50 分级与标签
    n = 14
    if len(closes) > n:
        gain = loss = 0.0
        for i in range(1, n + 1):
            d = closes[i] - closes[i - 1]
            gain += max(d, 0.0)
            loss += max(-d, 0.0)
        ag, al = gain / n, loss / n
        for i in range(n + 1, len(closes)):
            d = closes[i] - closes[i - 1]
            ag = (ag * (n - 1) + max(d, 0.0)) / n
            al = (al * (n - 1) + max(-d, 0.0)) / n
        out["rsi14"] = round(100.0 if al == 0 else 100 - 100 / (1 + ag / al), 1)
    return out


def _kdj_forms(bars: List[dict]) -> Dict[str, Any]:
    """KDJ（9,3,3）形态事实：kdj_k/kdj_d/kdj_j + kdj_gold（当日金叉）。

    日线前复权；收盘/最高/最低缺失时跳过该行。K/D 初值 50，标准 2/3 平滑。
    """
    valid = []
    for b in (bars or []):
        if not isinstance(b, dict) or b.get("close") is None:
            continue
        try:
            if float(b.get("close") or 0) > 0:
                valid.append(b)
        except (TypeError, ValueError):
            continue
    if len(valid) < 9:
        return {}
    highs, lows, closes = [], [], []
    for b in valid:
        c = float(b.get("close") or 0)
        h = b.get("high")
        l = b.get("low")
        try:
            h = float(h) if h is not None else c
            l = float(l) if l is not None else c
        except (TypeError, ValueError):
            h = l = c
        highs.append(max(h, c))
        lows.append(min(l, c))
        closes.append(c)
    k = d = 50.0
    ks: List[float] = []
    ds: List[float] = []
    for i in range(len(closes)):
        lo = min(lows[max(0, i - 8):i + 1])
        hi = max(highs[max(0, i - 8):i + 1])
        rsv = 50.0 if hi == lo else (closes[i] - lo) / (hi - lo) * 100.0
        k = 2.0 / 3.0 * k + 1.0 / 3.0 * rsv
        d = 2.0 / 3.0 * d + 1.0 / 3.0 * k
        ks.append(k)
        ds.append(d)
    j = 3.0 * ks[-1] - 2.0 * ds[-1]
    prev_k, prev_d = ks[-2], ds[-2]
    return {
        "kdj_k": round(ks[-1], 1),
        "kdj_d": round(ds[-1], 1),
        "kdj_j": round(j, 1),
        "kdj_gold": bool(ks[-1] > ds[-1] and prev_k <= prev_d),
    }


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
    ta = _ta_forms(valid) or {}
    kdj = _kdj_forms(valid)
    if kdj:
        ta.update(kdj)
    if ta:
        out["ta"] = ta
    return out


def _zt_wave_stats(day: str, codes: List[str]) -> Union[dict, ToolResult]:
    """统计「N天M板」波次（断波口径，2026-12-20 用户锁定）。

    口径（替代 2026-12-04 的「密度回溯」版）：
      · **断波**：从最近一个涨停日向前数，连续 QD_SCR_WAVE_BREAK_DAYS（默认 3）个
        无涨停日即断——断点之后的第一个涨停日就是波首（前3天无涨停即断）。
      · **密度闸**：窗口涨停占比必须**大于等于** QD_SCR_WAVE_MIN_DENSITY（默认 0.5）；
        不足则丢掉窗口内更早的涨停（那属于上一波，断层已经把它切开）。
      · 波首 = 断波后首个涨停日；wave_low_price = 波首前一交易日收盘（低位启动价）。

    实例（1=涨停，从左到右由旧到新）：
      `1001` → 2/4 = 0.5 ≥ 0.5 ⇒ 4 日 2 板；
      `100011` → 前 3 个 0 断波，窗口只剩最后 `11` ⇒ 2 日 2 板（2 连板，不算 6 日 3 板）；
      `00011001` → 断点在最后 3 个 0 之前 ⇒ 窗口 days4~8 = 5 日 3 板（0.6 ≥ 0.5）= 3 板；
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


def _zt_gate(zt: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """涨停池准入闸（2026-12-25 用户裁定）：剔除连板股，只留首板。

    口径：`continuous_zt_days <= 1` 保留；>=2 的连板股不进入 `pools["zt"]`。
    `_load_lianban` 仍使用未过闸的原始涨停池计算 `lianban` 池。
    """
    return {code: rec for code, rec in (zt or {}).items()
            if int(rec.get("continuous_zt_days") or 0) <= 1}


def _lhb_gate_eval(rec: Dict[str, Any],
                    zt_rec: Optional[Dict[str, Any]],
                    ta: Dict[str, Any]) -> Dict[str, Any]:
    """龙虎榜正向并行闸（2026-12-25 用户裁定，去掉封单比）。

    保留（三路 OR）：
      M  : 机构买入>=2家 且 当日涨停池换手>=10%（不再要求封单/流通值）
      T1 : KDJ当日金叉 且 RSI14 30~50（不要求涨停，适用全部 LHB）
      T4 : 近5日MA5下穿MA20 且 KDJ当日金叉（不要求涨停，适用全部 LHB）
    非涨停 LHB 无法满足 M（无涨停池换手），但可通过 T1/T4 保留。
    数据缺失：M 缺换手/机构即不满足；T1/T4 缺日线事实即不满足；正向白名单默认不保留。
    """
    reason = str(rec.get("lhb_reason") or rec.get("reason") or "")
    mb = re.search(r"(\d+)\s*家机构买入", reason)
    ms = re.search(r"(\d+)\s*家机构卖出", reason)
    inst_buy = int(mb.group(1)) if mb else 0
    inst_sell = int(ms.group(1)) if ms else 0
    buy_amt = float(rec.get("buy_amount") or 0)
    sell_amt = float(rec.get("sell_amount") or 0)
    turn = float((zt_rec or {}).get("turnover_rate") or 0)
    m_hit = bool((inst_buy - inst_sell) >= 2 and turn >= 10)
    kdj_gold = bool((ta or {}).get("kdj_gold"))
    rsi = _num((ta or {}).get("rsi14"))
    t1_hit = bool(kdj_gold and rsi is not None and 30 <= rsi < 50)
    ma_cross = str((ta or {}).get("ma_cross") or "")
    t4_hit = bool(kdj_gold and ma_cross == "近5日MA5下穿MA20")
    matched: List[str] = []
    if m_hit:
        matched.append("M:inst_buy>=2+turnover>=10%")
    if t1_hit:
        matched.append("T1:kdj_gold+rsi30~50")
    if t4_hit:
        matched.append("T4:ma_cross_down+kdj_gold")
    return {
        "keep": bool(m_hit or t1_hit or t4_hit),
        "matched": matched,
        "inst_buy": inst_buy,
        "inst_sell": inst_sell,
        "turnover": turn,
        "buy_yi": round(buy_amt / 1e8, 4),
        "sell_yi": round(sell_amt / 1e8, 4),
        "kdj_gold": kdj_gold,
        "rsi14": rsi,
        "ma_cross": ma_cross,
    }


def _lhb_gate_hit(*args, **kwargs) -> bool:
    """兼容壳：返回是否“保留”（正向闸 keep）；仅供探针/缓存指纹引用。"""
    return bool(_lhb_gate_eval(*args, **kwargs).get("keep"))


def _load_lianban(day: str,
                  limit_up_raw: Optional[Dict[str, Dict[str, Any]]] = None,
                  minimum: Optional[int] = None) -> Dict[str, int]:
    """e 连板池（与涨停池平级的六池之一）：原始 limit_up_pool 中连续涨停 >= minimum 的股票。

    口径按用户裁定（2026-12-22，B 方案「连续涨停」）：
      · 复用 `limit_up_pool` 原始行的 continuous_zt_days（严格连续，断一天即归零）；
      · 默认 minimum=2（1 板是首板，不算连板），env QD_SCR_LB_MIN 可覆盖；
      · **与 `pools["zt"]`（首板池）平级**，不是从 `pools["zt"]` 再拆分；
        两者只是共享同一份原始 limit_up_pool 行以避免重复取数（`limit_up_raw` 未传入时自行按日取）。
    返回 {code: 连板天数}。
    """
    m = minimum if minimum is not None else _env_int("QD_SCR_LB_MIN", 2)
    if limit_up_raw is None:
        from app.data_sources.cn_stock_ext import limit_pool
        limit_up_raw = {}
        for r in limit_pool("limit_up_pool", trade_date=day):
            code = _norm_code(r.get("stock_code"))
            if code:
                limit_up_raw[code] = {"continuous_zt_days": int(r.get("continuous_zt_days") or 0)}
    out: Dict[str, int] = {}
    for code, rec in (limit_up_raw or {}).items():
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
    """第一步总入口：六池取数 → 代码归一化 → 统计每票在哪些池出现。

    严格池流程（2026-12-25 用户裁定，六个池平级：lhb / hot / broken / zt / lianban / prev_zt；所有池闸都在进入 universe 之前）：
      · 龙虎榜先执行正向并行闸 → 未命中 `lhb_gate_drop` 的股票从所有池（zt/broken/hot/lianban/prev_zt）同步剔除；
      · zt 与 lianban 平级：共享原始 limit_up_pool 行，按 continuous_zt_days 分流（zt 首板 / lianban 连板），不是从 zt 池再拆；
      · 涨停池：原始涨停数据(首板) → 去掉 lhb_gate_drop 股票 → `_zt_gate` 首板闸 → 高位+KDJ → universe；
      · 炸板池：原始炸板池 → 去掉 lhb_gate_drop 股票 → `_broken_gate_filter`（MACD近5日金叉+KDJ超买剔除）→ universe；
      · 龙虎榜：原始龙虎榜 → `_lhb_gate_filter` 正向并行闸 → universe；
      · 人气榜：原始人气榜 → 去掉 lhb_gate_drop 股票 → `_hot_prev_gate_filter` 人气榜闸 → universe；
      · 昨日首板：原始昨日涨停池 → 去掉 lhb_gate_drop 股票 → `_hot_prev_gate_filter` prev_zt 闸 → universe；
      · 连板池（平级）：原始 limit_up_pool 中连续涨停>=2 → 去掉 lhb_gate_drop 股票 → universe；不设额外池闸。
      打标与闸是两套独立规则：闸决定进 universe；进入 universe 后由 `_apply_filter` 按各池分组条件直接写 `t3_win_rate`（历史 T+3 胜率），不再输出普通/优秀。

    Args:
        day: 目标交易日 YYYY-MM-DD
        with_lhb: False 时跳过龙虎榜（盘中当日榜未发布时用）

    """
    lhb_raw = _load_lhb(day) if with_lhb else {}
    hot_raw = _load_hot(day)
    broken_raw = _load_broken(day)
    zt_all = _load_zt(day)
    lianban_raw = _load_lianban(day, limit_up_raw=zt_all)
    prev_raw = _load_prev_zt(day)

    # 1) 龙虎榜闸先执行：未命中代码（内部集合）从所有池同步剔除，不输出 drop 数据。
    lhb, _lhb_drop_codes = _lhb_gate_filter(day, lhb_raw, zt_all)
    _lhb_drop_codes = set(_lhb_drop_codes)

    # 2) 涨停池：原始涨停数据(limit_up_pool 全量) - 平级连板池股票 - lhb 闸未命中 → 首板闸 → 高位+KDJ
    _lianban_codes = set(lianban_raw)
    _zt_src = {c: r for c, r in zt_all.items()
               if c not in _lianban_codes and c not in _lhb_drop_codes}
    _zt_applied = _zt_gate(_zt_src)
    zt, zt_gate_drop = _pool_high_kdj_filter(_zt_applied, day)

    # 3) 炸板池：原始炸板池 - lhb 闸未命中 → 炸板闸
    _broken_src = {c: r for c, r in broken_raw.items() if c not in _lhb_drop_codes}
    broken, broken_gate_drop = _broken_gate_filter(_broken_src, day)

    # 4) 人气榜 / 昨日首板：去掉 lhb 闸未命中后各自过闸；连板池同步去掉 lhb 闸未命中
    lianban = {c: v for c, v in lianban_raw.items() if c not in _lhb_drop_codes}
    _hot_src = {c: r for c, r in hot_raw.items() if c not in _lhb_drop_codes}
    _prev_src = {c: r for c, r in prev_raw.items() if c not in _lhb_drop_codes}
    hot, prev_zt = _hot_prev_gate_filter(
        day, hot=_hot_src, prev_zt=_prev_src, zt_all=zt_all)

    names: Dict[str, str] = {}
    for m in (lhb, broken, hot, zt, prev_zt):
        for code, rec in m.items():
            nm = rec.get("stock_name") if isinstance(rec, dict) else ""
            if nm:
                names[code] = str(nm)

    pool_maps = {
        "lhb": lhb, "hot": hot, "broken": broken, "zt": zt,
        "lianban": lianban,
        "prev_zt": prev_zt,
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
            # 龙虎榜 reason 与涨停池 reason 同名，前面若已有 zt reason 会被保留；
            # 单独留 lhb_reason 才能保证 universe 完整承载六池全部字段（2026-12-23）。
            rec["lhb_reason"] = lhb[code].get("reason") or ""
        if code in prev_zt:
            rec["y1_zt"] = True
            rec.update({k: v for k, v in prev_zt[code].items() if k not in rec})
        rec["stock_name"] = names.get(code, "")

    return {
        "day": day,
        "source": "screen_pool六池管道(cn_stock_ext+dragon_tiger_local+screen_query)",
        "universe": universe,
        "pools": pool_maps,
        "zt_all": zt_all,
        "broken_gate_drop": broken_gate_drop,
        "zt_gate_drop": zt_gate_drop,
        "missing": [],
    }

# —— KPI 过滤（高位 + KDJ + 炸板池专属闸；均线闸/换手率闸 2026-12-24 退役）——


def _is_high_position(pos20: Any, dist_ma20_pct: Any) -> Optional[bool]:
    """高位判定（唯一口径：`_apply_filter` 与 `_compact` 共用，勿各写一份）。

    `pos20>85`（近 20 日振幅分位）或 `dist_ma20_pct>15`（偏离 20 日线超 15%）= 高位。
    两者都缺失 → None（未获取，不猜）；只要有一个有值就按有值的判。
    """
    pos, dist = _num(pos20), _num(dist_ma20_pct)
    if pos is None and dist is None:
        return None
    return bool((pos is not None and pos > 85) or (dist is not None and dist > 15))


def _high_kdj_eval(f: Dict[str, Any], ta: Dict[str, Any]) -> Dict[str, Any]:
    """涨停池/炸板池共用闸口径（用户 2026-12-25 定义）：
    `保留 = 非高位 且 (KDJ当日金叉 或 20<=KDJ K<50)`。
    """
    f = f or {}
    ta = ta or {}
    high = _is_high_position(f.get("pos20"), f.get("dist_ma20_pct")) is True
    k = _num(ta.get("kdj_k"))
    gold = bool(ta.get("kdj_gold"))
    kdj_ok = gold or (k is not None and 20 <= k < 50)
    return {"keep": bool((not high) and kdj_ok),
            "high": high, "kdj_gold": gold, "kdj_k": k}


def _zt_grade_excellent(ta: Dict[str, Any]) -> bool:
    """涨停池打标条件（最新 40 日 T+3 胜率 69.0% / n=590）：
    `KDJ当日金叉`。
    """
    return bool((ta or {}).get("kdj_gold"))


def _pool_high_kdj_filter(pool_map: Dict[str, Dict[str, Any]],
                          day: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """池闸前置（进 universe 前）：对给定池执行高位+KDJ闸，返回 (保留, 被闸记录)。
    当前仅用于 涨停池（已去连板股票、已去 lhb_gate_drop 股票后）。
    """
    if not pool_map:
        return {}, {}
    from app.data_sources.screen_query import kline_batch_qfq as kline_batch
    lookback = _env_int("QD_SCR_WAVE_LOOKBACK", 60)
    kd = kline_batch(sorted(pool_map), days=lookback, as_of=day)
    bars_map = kd.get("codes") or {}
    keep: Dict[str, Dict[str, Any]] = {}
    drops: Dict[str, Any] = {}
    for code, rec in pool_map.items():
        f = _daily_facts(bars_map.get(code) or [])
        ta = (f or {}).get("ta") or {}
        ev = _high_kdj_eval(f, ta)
        if ev.get("keep"):
            keep[code] = rec
            if isinstance(rec, dict):
                rec["t3_win_rate"] = _t3_win_rate_text(_pool_t3_win_rate("zt", f, ta))
        else:
            drops[code] = {
                "name": str(rec.get("stock_name") or ""),
                "reason": "高位+KDJ闸(高位或非金叉/K20~50)",
                "high": ev.get("high"), "kdj_gold": ev.get("kdj_gold"),
                "kdj_k": ev.get("kdj_k"),
            }
    return keep, drops


def _broken_gate_hit(ta: Dict[str, Any]) -> bool:
    """炸板池专属闸（2026-12-25）：MACD近5日金叉 且 KDJ超买（K>=80 或 J>90），命中剔除。"""
    ta = ta or {}
    macd_gold5 = bool(ta.get("macd_gold5"))
    k = _num(ta.get("kdj_k"))
    j = _num(ta.get("kdj_j"))
    kdj_over = (k is not None and k >= 80) or (j is not None and j > 90)
    return bool(macd_gold5 and kdj_over)


def _broken_grade_excellent(f: Dict[str, Any], ta: Dict[str, Any]) -> bool:
    """炸板池打标条件（最新 40 日 T+3 胜率 69.7% / n=89）：
    `close<=MA20 且 KDJ当日金叉 且 RSI14 30~50`。
    """
    f = f or {}
    ta = ta or {}
    c = _num(f.get("close"))
    ma20 = _num(f.get("ma20"))
    below = c is not None and ma20 is not None and c <= ma20
    gold = bool(ta.get("kdj_gold"))
    rsi = _num(ta.get("rsi14"))
    return bool(below and gold and rsi is not None and 30 <= rsi < 50)


def _lhb_grade_excellent(ta: Dict[str, Any]) -> bool:
    """龙虎榜池“优秀”条件（闸后 T+3 胜率 >70%，40日回测 77.3% / n=22）：
    `KDJ当日金叉 且 MACD零轴下 且 RSI14>=50`。
    """
    ta = ta or {}
    rsi = _num(ta.get("rsi14"))
    return bool(ta.get("kdj_gold") and str(ta.get("macd_pos") or "") == "零轴下"
                and rsi is not None and rsi >= 50)


def _hot_grade_excellent(ta: Dict[str, Any]) -> bool:
    """人气榜池“优秀”条件（闸后 T+3 胜率 >70%，40日回测 73.9% / n=46）：
    `MA空头排列 且 近5日MA5下穿MA20 且 RSI14 30~50`。
    """
    ta = ta or {}
    rsi = _num(ta.get("rsi14"))
    return bool(str(ta.get("ma_align") or "") == "空头排列"
                and str(ta.get("ma_cross") or "") == "近5日MA5下穿MA20"
                and rsi is not None and 30 <= rsi < 50)


def _prev_zt_grade_excellent(ta: Dict[str, Any]) -> bool:
    """昨日首板池“优秀”条件（闸后 T+3 胜率 >70%，40日回测 70.4% / n=338）：
    `20<=KDJ K<50`。
    """
    ta = ta or {}
    k = _num(ta.get("kdj_k"))
    return bool(k is not None and 20 <= k < 50)


def _lianban_grade_excellent(ta: Dict[str, Any]) -> bool:
    """连板池“优秀”条件（T+3 胜率 >70%，40日回测 80.0% / n=55）：
    `RSI14 30~50`。
    """
    ta = ta or {}
    rsi = _num(ta.get("rsi14"))
    return bool(rsi is not None and 30 <= rsi < 50)


# 各池“闸后分组历史 T+3 胜率”（最新 40 日 2026-10-27~12-21；T+1 开盘买/T+3 收盘卖/扣费 0.3%）。
# 闸（保留/剔除）与打标规则是两套独立逻辑：闸决定谁进 universe；这里只用打标条件
# （`_*_grade_excellent`）把进池票映射到对应分组的 T+3 历史胜率，不再输出普通/优秀。
# 每组为 (命中打标条件的 T3 胜率, 未命中该条件的 T3 胜率)，单位 %。
_T3_WIN_RATE_BY_POOL: Dict[str, Tuple[float, float]] = {
    "zt": (69.0, 50.5),        # match n=590 / non-match n=275
    "broken": (69.7, 46.9),    # match n=89 / non-match n=736
    "lhb": (77.3, 52.9),       # match n=22 / non-match n=204
    "hot": (73.9, 53.4),       # match n=46 / non-match n=1087
    "prev_zt": (70.4, 48.0),   # match n=338 / non-match n=623
    "lianban": (80.0, 57.9),   # match n=55 / non-match n=247
}


def _pool_t3_win_rate(pool: str, f: Dict[str, Any], ta: Dict[str, Any]) -> Optional[float]:
    """按所属池的打标条件返回该票对应分组的 40 日历史 T+3 胜率（%）。"""
    pair = _T3_WIN_RATE_BY_POOL.get(pool)
    if not pair:
        return None
    if pool == "zt":
        hit = _zt_grade_excellent(ta)
    elif pool == "broken":
        hit = _broken_grade_excellent(f, ta)
    elif pool == "lhb":
        hit = _lhb_grade_excellent(ta)
    elif pool == "hot":
        hit = _hot_grade_excellent(ta)
    elif pool == "prev_zt":
        hit = _prev_zt_grade_excellent(ta)
    elif pool == "lianban":
        hit = _lianban_grade_excellent(ta)
    else:
        return None
    return float(pair[0] if hit else pair[1])


def _t3_win_rate_text(rate: Optional[float]) -> Optional[str]:
    return (f"{rate:.1f}%" if rate is not None else None)


def _broken_gate_filter(broken: Dict[str, Dict[str, Any]],
                        day: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    if not broken:
        return {}, {}
    from app.data_sources.screen_query import kline_batch_qfq as kline_batch
    lookback = _env_int("QD_SCR_WAVE_LOOKBACK", 60)
    kd = kline_batch(sorted(broken), days=lookback, as_of=day)
    bars_map = kd.get("codes") or {}
    keep: Dict[str, Dict[str, Any]] = {}
    drops: Dict[str, Any] = {}
    for code, rec in broken.items():
        f = _daily_facts(bars_map.get(code) or [])
        ta = (f or {}).get("ta") or {}
        high = _is_high_position(f.get("pos20"), f.get("dist_ma20_pct")) is True
        if high:
            drops[code] = {"name": str(rec.get("stock_name") or ""),
                           "reason": "高位闸(炸板池高位剔除)"}
            continue
        if _broken_gate_hit(ta):
            drops[code] = {"name": str(rec.get("stock_name") or ""),
                           "reason": "炸板闸(MACD近5日金叉+KDJ超买)"}
        else:
            keep[code] = rec
            if isinstance(rec, dict):
                rec["t3_win_rate"] = _t3_win_rate_text(_pool_t3_win_rate("broken", f, ta))
    return keep, drops


def _high_kdj_gate_hit(f: Dict[str, Any], ta: Dict[str, Any]) -> bool:
    return bool(_high_kdj_eval(f, ta).get("keep"))


def _hot_gate_eval(ta: Dict[str, Any]) -> Dict[str, Any]:
    """人气榜(hot)正向闸（2026-12-25 用户裁定）：
    `保留 = ma_slope_down AND ((kdj_gold AND 20<=kdj_k<50) OR ma_cross_down OR ma_bear)`。
    A/B/C 共用 MA20 下弯（`ma20_slope == 下弯`）；日线/结构缺失默认不保留。
    """
    ta = ta or {}
    kdj_k = _num(ta.get("kdj_k"))
    kdj_gold = bool(ta.get("kdj_gold"))
    a = bool(kdj_gold and kdj_k is not None and 20 <= kdj_k < 50)
    b = str(ta.get("ma_cross") or "") == "近5日MA5下穿MA20"
    c = str(ta.get("ma_align") or "") == "空头排列"
    slope = str(ta.get("ma20_slope") or "") == "下弯"
    return {"keep": bool(slope and (a or b or c)),
            "slope": slope, "a": a, "b": b, "c": c}


def _hot_gate_hit(ta: Dict[str, Any]) -> bool:
    return bool(_hot_gate_eval(ta).get("keep"))


def _prev_zt_gate_eval(ta: Dict[str, Any], in_today_zt: bool) -> Dict[str, Any]:
    """昨日首板(prev_zt)闸（2026-12-25 用户裁定）：
      · 今日已在涨停池（含连板）的 → 移除 prev_zt 归属（已归今日连板/涨停池）；
      · 其余需 `ma_bear OR ma_slope_down`；命中“胜率>70%”的 KDJ K 20~50 时标记优
        （prev_zt_grade="优"）。
    日线缺失不保留（正向闸默认拒绝）。
    """
    ta = ta or {}
    ma_bear = str(ta.get("ma_align") or "") == "空头排列"
    slope_down = str(ta.get("ma20_slope") or "") == "下弯"
    premium = _prev_zt_grade_excellent(ta)
    if in_today_zt:
        return {"keep": False, "premium": premium, "ma_bear": ma_bear,
                "slope_down": slope_down, "today_zt": True}
    return {"keep": bool(ma_bear or slope_down),
            "premium": premium,
            "ma_bear": ma_bear, "slope_down": slope_down,
            "today_zt": False}


def _prev_zt_gate_hit(ta: Dict[str, Any], in_today_zt: bool) -> bool:
    return bool(_prev_zt_gate_eval(ta, in_today_zt).get("keep"))


def _lhb_gate_filter(day: str,
                     lhb: Dict[str, Dict[str, Any]],
                     zt_all: Dict[str, Dict[str, Any]],
                     ) -> Tuple[Dict[str, Dict[str, Any]], Set[str]]:
    """龙虎榜正向并行闸（进入 universe 前，第一步执行）。

    返回 `(lhb_keep, lhb_fail_codes)`；`lhb_fail_codes` 仅内部用于从所有池同步剔除，
    **不输出 drop 明细/计数**。命中 M/T1/T4 的龙虎榜股票保留在 lhb 池，并允许继续参与其它池。
    """
    from app.data_sources.screen_query import kline_batch_qfq as kline_batch
    lhb_map = dict(lhb or {})
    keep: Dict[str, Dict[str, Any]] = {}
    fail: Set[str] = set()
    if not lhb_map:
        return keep, fail
    kd = kline_batch(sorted(lhb_map), days=_env_int("QD_SCR_WAVE_LOOKBACK", 60), as_of=day)
    bars_map = kd.get("codes") or {}
    for code, rec in lhb_map.items():
        f = _daily_facts(bars_map.get(code) or [])
        ta = (f or {}).get("ta") or {}
        ev = _lhb_gate_eval(rec, (zt_all or {}).get(code), ta)
        if ev.get("keep"):
            keep[code] = rec
        else:
            fail.add(code)
    return keep, fail


def _hot_prev_gate_filter(day: str, *,
                          hot: Dict[str, Dict[str, Any]],
                          prev_zt: Dict[str, Dict[str, Any]],
                          zt_all: Dict[str, Dict[str, Any]],
                          ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """人气榜 / 昨日首板正向闸（进入 universe 前；调用方已剔除 lhb_gate_drop 股票）。

    只做过滤并返回 `(hot_keep, prev_zt_keep)`，不产生 drop 记录/计数/rejected 链路：
      · hot 未命中只移除 hot 归属；
      · prev_zt 今日涨停或未命中 ma_bear/ma_slope_down 只移除 prev_zt 归属；
        保留者仅 KDJ K 20~50 标 `prev_zt_grade="优"`。
    日线事实一次性取 qfq，缺失默认拒绝。
    """
    from app.data_sources.screen_query import kline_batch_qfq as kline_batch
    codes = sorted(set(hot or {}) | set(prev_zt or {}))
    ta_of: Dict[str, Dict[str, Any]] = {}
    if codes:
        kd = kline_batch(codes, days=_env_int("QD_SCR_WAVE_LOOKBACK", 60), as_of=day)
        for code, seq in (kd.get("codes") or {}).items():
            f = _daily_facts(seq or [])
            ta_of[code] = (f or {}).get("ta") or {}

    hot_keep: Dict[str, Dict[str, Any]] = {}
    for code, rec in (hot or {}).items():
        if _hot_gate_eval(ta_of.get(code) or {}).get("keep"):
            hot_keep[code] = rec

    prev_keep: Dict[str, Dict[str, Any]] = {}
    for code, rec in (prev_zt or {}).items():
        ta = ta_of.get(code) or {}
        pev = _prev_zt_gate_eval(ta, bool(code in (zt_all or {})))
        if pev.get("keep"):
            prev_keep[code] = rec
            if isinstance(rec, dict):
                rec["prev_zt_grade"] = ("优" if pev.get("premium") else None)
    return hot_keep, prev_keep


def _apply_filter(universe: Dict[str, Dict[str, Any]], day: str,
                  zt_all: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """第二步过滤（2026-12-25：所有池闸已在 `_collect` 进入 universe 之前完成；
    闸与打标是两套独立规则：闸决定进 universe，打标直接把各池分组历史 T+3 胜率写到
    `t3_win_rate`，不再输出普通/优秀），返回 {kept, rejected, daily, meta}。

    universe 来自 `_collect()["universe"]`（已过全部池闸）。取数失败的代码进 rejected，
    不静默丢弃（宁可漏掉不能错）。

【闸门口径（全部前移至 _collect，进入 universe 之前）】
    · 涨停池：去连板股票、去 lhb 闸未命中股票 → 首板闸 → 高位+KDJ → universe；打标：KDJ金叉→69.0%，否则→50.5%。
    · 炸板池：去 lhb 闸未命中股票 → 炸板专属闸（MACD近5日金叉+KDJ超买剔除）→ universe；
      打标：close<=MA20+KDJ金叉+RSI30~50 →69.7%，否则→46.9%。
    · 龙虎榜：M/T1/T4 正向并行闸 → universe（未命中六池同步剔除）；打标：KDJ金叉+MACD零轴下
      +RSI>=50 →77.3%，否则→52.9%。
    · 人气榜：MA20下弯 + (KDJ金叉+K20~50 / MA5下穿MA20 / MA空头) → universe；打标：MA空头+
      MA5下穿MA20+RSI30~50 →73.9%，否则→53.4%。
    · 昨日首板：今日涨停移出；其余需 MA空头或MA20下弯 → universe；打标：KDJ K20~50→70.4%，
      否则→48.0%（prev_zt_grade="优" 保留原逻辑）。
    · 连板池：无额外池闸（剔除 lhb 闸未命中者）；打标：RSI14 30~50→80.0%，否则→57.9%。
    · 多池取所属池中最高的适用分组历史 T+3 胜率；`t3_win_rate` 为字符串如 "69.0%"。
    · 本函数不再执行池闸与公共高位/KDJ 过滤。
    """

    # 【旧口径已退役】2026-10-20~12-17 40 个决策日实测旧两道闸（MA多头 + 换手≥4%）反向：
    #   MA10>MA20 且双双上翘 kept 44.7%（深亏 22.0%），被拦下反而 49.9%（深亏 12.4%）；
    #   换手≥4% kept 47.4%（深亏 16.9%），被拦下 49.7%（深亏 8.4%）；基线 47.9%。
    # 早期待验证口径；高位/KDJ 已按用户严格流程前移至 zt/broken 池闸（_collect）
    slow = _env_int("QD_SCR_MA_SLOW", 20)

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
        f = daily.get(code) or {}
        ta = f.get("ta") or {}
        bars = bars_map.get(code) or []
        closes = [float(b.get("close") or 0) for b in bars if float(b.get("close") or 0) > 0]
        if len(closes) < slow + 1:
            rejected[code] = f"kline不足({len(closes)}<{slow + 1})"
            continue
        # 日线事实 + 标签（先对全部 universe 计算）
        pools = set(rec.get("pools") or [])
        is_lianban = int(_num(rec.get("lianban_days")) or 0) >= 2
        # 打标与闸是两套独立规则：闸决定谁进 universe；这里按各池打标条件映射到
        # 对应分组的历史 T+3 胜率（多池取最高适用分组），不再输出普通/优秀。
        _rates = [r for p in pools for r in [_pool_t3_win_rate(p, f, ta)] if r is not None]
        t3_win_rate = _t3_win_rate_text(max(_rates)) if _rates else None
        # 连板池 DIF%=0~2：仅标记 T+3 差，不加闸（用户 2026-12-25）
        dif_pct = _num(ta.get("macd_dif_pct"))
        t3_risk = ("T+3差" if (is_lianban and dif_pct is not None
                              and 0 <= dif_pct < 2) else None)
        rec.pop("grade", None)
        rec["t3_win_rate"] = t3_win_rate
        rec["t3_risk"] = t3_risk
        # 所有池闸均在 _collect 进入 universe 前完成
        turn = float(rec.get("turnover_rate") or 0)
        if turn <= 0:
            turnover_snapshot_needed.add(code)

        out = dict(rec)
        out.update({"turnover_rate": turn, "t3_win_rate": t3_win_rate, "t3_risk": t3_risk})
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
                if turn is None:
                    rejected[code] = "换手率快照缺失"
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
                 "kept": len(kept), "slow": slow,
                 "day": day,
                 "kline_adj": "qfq", "kline_caliber": kd.get("caliber"),
                 "daily_filled": len(daily),
                 # 换手口径披露（2026-12-15）：turnover_rate 为 0 的票走了盘中快照补，
                 # 早盘（<10:00）快照换手未累积、会系统性低估候选池；下游交付层据此披露。
                 "turnover_snapshot_used": caliber.endswith("+snapshot_turnover"),
                 "turnover_snapshot_count": len(turnover_snapshot_needed),
                 # 候选波次高度补齐数（0 表示该日候选均无有效波次，高度退回旧口径）
                 "wave_filled": wave_filled},
    }


def screen_pool(day: str) -> Dict[str, Any]:
    """全市场选股管道（六池加载 → 均线/换手过滤），Agent/技能直调。

    普通全量返回（2026-12-23 用户裁定 A 方案）：不再自建文件落盘、不返回 path，
    返回体全量直接交给观测层（_observe）统一落盘与分窗。返回 dict 含：
      · universe：全市场六池合并记录（每票带 pools 归属、各池字段与 lhb_reason）
      · filtered：{kept, rejected, meta}（过滤后的候选/拒绝原因/过滤口径）
      · daily：全 universe 的日线事实（**前复权**：close/ma5/ma10/ma20/high_20d/
        low_20d/vol_ratio/ret5_pct/pos20/dist_ma20_pct/structure）+ `ta`（均线/MACD 形态标签）
      · pools：六池成员表（所有池闸已在 `_collect` 进入 universe 前执行：zt 首板+高位/KDJ、
          broken 炸板闸、lhb 正向并行闸、hot/prev_zt 正向闸；连板池剔除 lhb 未命中者）；
          `t3_win_rate` 直接标各池分组历史 T+3 胜率（闸与打标是两套规则，见 `_apply_filter` docstring）；
          counts：{universe, kept, pools, boards 列式表}；不输出任何 gate drop 数据
      · filtered_meta、source、missing。

    Args:
        day: 目标交易日 YYYY-MM-DD
    """
    day = _settled_day(day)
    if not day:
        return ToolResult(success=False, error="无法解析数据日（交易日历不可用）")
    collected = _collect(day)
    filtered = _apply_filter(collected["universe"], day,
                             zt_all=collected.get("zt_all") or {})
    # 板块统计前移（2026-12-11 用户裁定；2026-12-22 注释纠偏；2026-12-23 合并成列式表）：
    # 三度量（涨停只数 / 炸板只数 / 封单额亿）仍然全部保留，但返回值由三个 map 合并为
    # 一个 {columns, rows} 列式表 —— 键名只写一次、板块键按并集出现一次：
    #   columns = ["kind","board","zt_count","broken_count","seal_sum_yi"]
    #   rows    = [[kind, board, zt_count, broken_count, seal_sum_yi], ...]
    # 口径：当日 zt（首板闸后）+ broken（炸板池闸后），不按 kept 过滤；缺键按 0 补齐
    # （原三 map 缺键也是 0 语义，实测原 map 无零值歧义）；seal_sum_yi 单位亿元，
    # round 2。行序=zt_count↓→broken_count↓→seal_sum_yi↓→key（稳定可复现）。
    # 板块归属来自 screen_query.board_members(kind="both")，一股多板块各计一次。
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

    _board_keys = sorted(set(_zt) | set(_brk) | set(_seal),
                         key=lambda k: (-_zt.get(k, 0), -_brk.get(k, 0),
                                        -_seal.get(k, 0.0), k))
    _boards_table = {
        "columns": ["kind", "board", "zt_count", "broken_count", "seal_sum_yi"],
        "rows": [[k.split("|", 1)[0], k.split("|", 1)[1],
                  _zt.get(k, 0), _brk.get(k, 0), _seal.get(k, 0.0)]
                 for k in _board_keys],
    }

    # universe 按排序分降序输出（2026-12-23 用户裁定；同分按代码稳定）
    _uni = collected["universe"]
    _uni_sorted = dict(sorted(_uni.items(),
                             key=lambda kv: (-_universe_rank_score(kv[1]), str(kv[0]))))
    return {
        "day": day,
        "source": (collected.get("source")
                   or "screen_pool六池管道(cn_stock_ext+dragon_tiger_local+screen_query)"),
        "counts": {"universe": len(collected["universe"]),
                   "kept": len(filtered["kept"]),
                   "pools": {k: len(v) for k, v in collected["pools"].items()},
                   "boards": _boards_table},
        "universe": _uni_sorted,
        "pools": collected["pools"],
        # 2026-12-23 用户裁定 A：不再单独写 tmp 文件/返回 path；全量直接进返回体，
        # 由 _observe 统一落盘与分窗。daily 提为顶层避免与 filtered 重复。
        "filtered": {k: v for k, v in filtered.items() if k != "daily"},
        "daily": filtered.get("daily") or {},
        "filtered_meta": filtered["meta"],
        "missing": collected.get("missing") or [],
    }


# ── 候选管线（2026-12-23 迁移：原 market-screener 执行型脚本的取数与形态）─────

def screen_candidates(day: str = "", max_candidates: int = 10,
                      codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """六池 → 候选全集 → 每票事实与形态（取数 + 算术；定档/排序/否决在 SKILL.md）。

    提示型技能 `market-screener` 的数据入口。只产出**可复核的事实**：池归属、龙头时间序、
    连板/封单/开板、结构/位置/资金/筹码/量价形态、买点区间与止损、盘中实时快照、
    日线资金三项净占比（`r1/r5/r20`）与盘中分钟分段。

    ⚠ 明确不做的三件事（迁移口径，2026-12-23 用户裁定）：**不定档、不排序、不否决**。
    定档分层、排序优先级、资金闸否决口径、三视界方向、范围调节与报告结构，
    全部写在 `skills/market-screener/SKILL.md`，由模型按事实判断。

    两段式（`mode` 字段区分）：
      · `codes` 为空 → `mode="pool"`：返回**全池紧凑事实行**（`candidates`，每只一行），
        模型自行挑选与排序；另有 market/sector_focus/regime/live_watch。
      · `codes=[...]` → `mode="detail"`：只对这些代码补明细（`details[code]`：
        states 形态、筹码、盘中分钟分段 seg1/seg2 与 VWAP/实时位置 live）。

    Args:
        day: 目标交易日 YYYY-MM-DD；空 = 当前数据日（盘前/盘中锚上一交易日）
        max_candidates: 明细模式可点名的代码上限（默认 10），也是「买几只」的提示
        codes: 需要明细的股票代码（6 位裸码）；空 = 只返回全池紧凑事实

    Returns:
        pool 模式：{ok, mode, day, next_trade_day, session, valid_to, market, sector_focus,
                    candidates, live_watch, counts, unknowns,
                    source_errors, cache_hits}
        detail 模式：{ok, mode, day, next_trade_day, session, valid_to, details, missing,
                      counts, unknowns, source_errors, cache_hits}
    """
    return _run_candidates(day=day, max_candidates=max_candidates, codes=codes)

# ======================================================================
# 以下为全市场短中线选股的取数与形态管线（2026-12-23 合并入本文件；内部函数均 _ 前缀）
# ======================================================================

"""全市场短中线选股的**取数与形态管线**（内部实现，非工具面）。

【定位（2026-12-23 迁移）】原 `skills/market-screener/scripts/run.py`（执行型技能入口）。
`market-screener` 改为提示型技能后，取数/形态/算术搬到这里，由 `screen_candidates`
薄包装成公开工具；**定档、排序、闸的否决口径、三视界、报告结构全部回 SKILL.md 由模型判断**。
内部函数均 `_` 前缀 ⇒ 扫描器跳过，不注册成模型可调用工具（只经 screen_candidates 间接暴露）。

【v3.1 锁定口径（2026-12-20 用户裁定，按序落地）】
  ① 波次：连续 QD_SCR_WAVE_BREAK_DAYS(默认3) 个无涨停日断波（前3天无涨停即断）；窗口涨停占比**≥**
     QD_SCR_WAVE_MIN_DENSITY(默认0.5) 才成立（4天2板=2/4=50% 算；100011 断波后只算最后2天=2连板）；
     实现唯一在
     `tools/finance/screen_pool._zt_wave_stats`，本文件只消费 `wave_zt`。
  ② 龙头：**盘后**=同板块/概念内**最先涨停**者（整个板块成员中选，封板池∪炸板池，
     时间取分时首次涨停）；排序**先比封住/没封住、再比时间**（炸板严格说没涨停，只能算
     触及，须让位于封板票），组内**前 3 名**记龙一/二/三（不再用"2 分钟内"截断）；
     **盘中**=只在该板块**已识别的龙头/跟风梯队内**按「谁先领涨」重排（领涨=量价齐升：
     涨幅与资金流入同时靠前，单边大不算）。
     板块=细分行业优先（成员≥2）→ 概念（去噪后≥2）；行业与题材冲突以行业为准；
     组内最高板（≥2 且高于最早、且必须是封板票）=空间高度；同一只=双料。
  ③ 排序：**已回 SKILL.md**（原「龙头档→|2−连板|→封单↓→代码」+「<3板强封单追加」）。
     本文件只按池内自然序输出，保证可复现，**不代表优先级**。
  ④ 分钟分段（仅盘中）：只输出原始段1 [T−5min,T] / 段2 09:30~T−5min 净额（seg1_yi/seg2_yi）；
     不做加权评分，段1/段2/段3 的取舍在 SKILL.md；盘后段1/段2 为空属正常。
  ⑤ 封板票：代码只标事实 `limit_up`/（盘中）`tradable`；
     「涨停≠可买、封板票不给买点」的口径写在 SKILL.md。
  ⑥ 两道资金闸：本文件只给**事实**——日线 r1/r5/r20（`flow`）+ 盘中分钟分段
     （`seg1_yi/seg2_yi`）；「双负且数据日仍流出→挡」的否决口径写在 SKILL.md。
  ⑦ 缓存：定稿类按 day；龙虎榜按 (day, lhb_ready) 且 17:00 前不写正式缓存；
      盘中类 TTL 60s。
  ⑧ 定档/排序/资金闸/三视界/报告结构（固定三段、结论先行）：**全部在 SKILL.md，由模型判断；代码只出事实数据**。
  ⑨ 盘中加强：盘中**不重筛池**，而是在 `screen_pool` 的六池全量
     上用实时 `fund_circ_ratio`（净额÷流通市值）排序，输出 `live_watch`「资金为王」
     前列（`QD_SCR_LIVE_TOPN`，默认 30）——只作观察面，`tradeable=false`（昨日不在
     kept 池内，即昨日为高位票）不给买点；买点判据单源仍在 `kept`。

【数据源（全部复用既有工具/数据源，不另建取数链）】
· screen_pool          六池 + MA/换手过滤（候选宇宙；全量直接返回，由观测层统一落盘/分窗；
                        顶层另有 daily=全 universe 前复权日线事实+TA 形态，2026-12-22 下放）。
  · stock_rank(limit)    涨停/跌停/炸板计数 + 炸板率（工具已算好，不重算）
  · market_flow_realtime 大盘当日资金方向（state 只在盘中取，其余模式取它=白跑 30s+）
  · market_flow_daily    大盘多日净额序列（5 日方向/分位）
  · stock_flow_daily     个股 20日/5日资金（闸1；kline_1m 定稿口径）
  · stock_flow_realtime  个股分钟级净额序列（闸2 + 段1/段2）
  · sector_flow_daily    板块 3/5/10/20 日累计净额（盘后「板块资金聚焦」，DB 读，便宜）
  · get_kline            候选日线（summary 已给 ma5/10/20、vol_ratio、high/low_20d）

【易错点】
  · 封板票**在候选内**（给了 `limit_up`/盘中 `tradable=false`）——代码不删票，
    「涨停≠可买、封板票不给买点」由 SKILL.md 判；
  · 段1/段2 只在盘中有意义、只给原始净额；盘后不提供分钟分段（无加权评分）；
  · 盘中数据日仍是**上一交易日**（当日池/日线未定稿），段3 一律止于数据日收盘；
  · 任何数据源失败 → source_errors + unknowns，绝不回落 0、绝不编；
  · 缓存写失败不阻断业务（tmp 可写性不属业务约束），但绝不改变结论口径。
"""
import hashlib
import inspect
import json
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


# ── 小工具 ──────────────────────────────────────────────────────────────

def _envf(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _envi(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _num(v: Any) -> Optional[float]:
    """宽松取数：None/空串/坏值 → None（不回落 0）。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _yi(v: Any) -> Optional[float]:
    f = _num(v)
    return round(f / 1e8, 2) if f is not None else None


def _safe(label: str, fn, *args, **kwargs) -> Tuple[Optional[dict], Optional[str]]:
    """调用数据源：成功返回 (dict, None)，失败返回 (None, "label: 原因")。"""
    try:
        r = fn(*args, **kwargs)
    except Exception as e:  # 数据源失败绝不拖垮整轮：显式记录，交给 unknowns
        return None, f"{label}: {type(e).__name__}: {e}"
    if not isinstance(r, dict):
        err = getattr(r, "error", "") or type(r).__name__
        return None, f"{label}: {err}"
    if r.get("error") and not r.get("data"):
        return None, f"{label}: {r.get('error')}"
    return r, None


def _resolve_day(day: str) -> str:
    """数据日 = **已完结**交易日（盘中不锚"正在形成的今天"）。

    09:15 后 `current_data_day()` 会翻到"今天"，但当日涨停/炸板池与日线要到收盘
    才落库；按今天去要，本地必空 → 回落远端 akshare → 超时 → 整轮失败
    （2026-12-18 09:30 实测候选池全空）。锚点归一与 `screen_pool` 工具同一份实现。
    """
    d = (day or "").strip()[:10]
    try:
            return _settled_day(d)
    except Exception:
        if d:
            return d
        try:
            from ....utils.trading_calendar import current_data_day
            return str(current_data_day())[:10]
        except Exception:
            return ""


def _next_day(day: str) -> str:
    """数据日的下一交易日（只用于报告里标「可执行窗口」，不做相对日期表述）。"""
    try:
        from ....utils.trading_calendar import next_trading_day
        return str(next_trading_day(day))[:10]
    except Exception:
        return ""


def _session(day: str) -> Dict[str, Any]:
    """执行时点判定：只有 intraday 才有盘中分钟分段与实时资金闸（规则④⑥）。

    按**墙钟**判，不按数据日：盘中数据日仍是上一交易日，两者必须分开看。
    非交易日一律 postmarket（周末 10:00 也拿不到当日实时快照）。
    """
    now = datetime.now()
    hhmm = now.strftime("%H:%M")
    try:
        from ....utils.trading_calendar import is_trading_day_today
        trading = bool(is_trading_day_today())
    except Exception:
        trading = now.weekday() < 5
    if not trading:
        mode = "postmarket"
    elif hhmm < "09:15":
        mode = "premarket"
    elif hhmm < "09:30":
        mode = "auction"
    elif hhmm < "15:00":
        mode = "intraday"
    else:
        mode = "postmarket"
    note = {
        "premarket": "开盘前：无盘中分钟分段，只有数据日日线事实",
        "auction": "集合竞价中：分钟净额未成形，只有数据日日线事实",
        "intraday": "盘中：提供分钟分段 seg1(最近5分钟)/seg2(09:30→T−5min) 原始净额",
        "postmarket": "收盘后：无盘中分钟分段，只有数据日日线事实",
    }.get(mode, "")
    return {"mode": mode, "is_intraday": mode == "intraday",
            "now": now.strftime("%Y-%m-%d %H:%M"), "hhmm": hhmm,
            "data_day": day, "note": note}


def _lhb_ready(day: str, hhmm: str, today: str) -> bool:
    """龙虎榜是否已发布：D 日榜 17:00-17:30 才出（规则⑦）。"""
    if day < today:
        return True
    return hhmm >= "17:00"


# ── 缓存（规则⑦）────────────────────────────────────────────────────────

_CACHE_TTL_INTRADAY = 60

# 过滤口径指纹（懒计算后缓存）：`_apply_filter` 源码 hash。缓存键带上它，
# 任何人改过滤逻辑（哪怕只改一个阈值）旧缓存都自动失效 —— 不再依赖人工维护
# "v4/v5" 这类版本号（2026-12-24 实测：改 kept 口径忘升版本，旧缓存继续吐 kept=22）。
_FILTER_FP = ""


def _root_dir() -> str:
    """定位 backend_api_python（cwd 无关）：向上找含 app/agent/tools 的祖先。"""
    f = os.path.abspath(__file__)
    for _ in range(8):
        f = os.path.dirname(f)
        if os.path.isdir(os.path.join(f, "app", "agent", "tools")):
            return f
    return os.getcwd()


def _cache_dir() -> str:
    d = os.path.join(_root_dir(), "tmp", "market_screener")
    os.makedirs(d, exist_ok=True)
    return d


def _cget(name: str, ttl: Optional[int] = None) -> Optional[Any]:
    """读缓存：ttl 秒内才有效（盘中类 60s）；文件缺失/损坏 → None（重新取数）。"""
    p = os.path.join(_cache_dir(), name)
    try:
        if ttl is not None and (time.time() - os.path.getmtime(p)) > ttl:
            return None
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _cput(name: str, obj: Any) -> None:
    """写缓存。失败只影响下次是否命中，不影响本轮结论，故不抛出。"""
    try:
        with open(os.path.join(_cache_dir(), name), "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
    except Exception:
        pass


def _ckey(codes: List[str]) -> str:
    raw = ",".join(sorted({str(c) for c in codes}))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


# ── 取数 ────────────────────────────────────────────────────────────────

def _fetch_screen(day: str, with_lhb: bool
                  ) -> Tuple[Optional[dict], Optional[str], bool]:
    """六池 + 过滤。返回 (payload, err, from_cache)。

    缓存键显式带 lhb 口径位：lhb 未发布与已发布是两份数据，混用会让
    "17:00 前的缓存"污染 17:00 后的正式结果。
    """
    # 缓存键 = 数据日 + lhb 口径位 + **过滤口径指纹**（见 `_FILTER_FP` 注释）。
    # 指纹同时纳入 `_is_high_position` 源码：改高位阈值(85/15)也必须让缓存失效，
    # 否则会重演"改了口径但旧缓存继续生效"。
    global _FILTER_FP
    if not _FILTER_FP:
        _FILTER_FP = hashlib.md5((
            inspect.getsource(_apply_filter)
            + inspect.getsource(_is_high_position)
            + inspect.getsource(_high_kdj_eval)
            + inspect.getsource(_pool_high_kdj_filter)
+ inspect.getsource(_broken_gate_hit)
            + inspect.getsource(_broken_gate_filter)
+ inspect.getsource(_broken_grade_excellent)
            + inspect.getsource(_zt_grade_excellent)
            + inspect.getsource(_lhb_grade_excellent)
            + inspect.getsource(_hot_grade_excellent)
            + inspect.getsource(_prev_zt_grade_excellent)
            + inspect.getsource(_lianban_grade_excellent)
            + inspect.getsource(_pool_t3_win_rate)
            + inspect.getsource(_t3_win_rate_text)
            + repr(sorted(_T3_WIN_RATE_BY_POOL.items()))
            + inspect.getsource(_lhb_gate_eval)
            + inspect.getsource(_lhb_gate_filter)
            + inspect.getsource(_hot_prev_gate_filter)
            + "strict-pool-flow-20261225-all-gates-preuniverse-v8-lhb-drop-feed"
            + inspect.getsource(_hot_gate_eval)
            + inspect.getsource(_prev_zt_gate_eval)
            + inspect.getsource(_zt_gate)
            + inspect.getsource(_ta_forms)
            + inspect.getsource(_kdj_forms)
            + inspect.getsource(_daily_facts)
        ).encode("utf-8")).hexdigest()[:8]
    name = f"screen_{day}_lhb{int(with_lhb)}_{_FILTER_FP}.json"
    hit = _cget(name)
    if isinstance(hit, dict) and hit.get("kept") is not None:
        return hit, None, True
    res, err = _safe("screen_pool", screen_pool, day)
    if res is None:
        return None, err, False
    # 2026-12-23 A 方案：screen_pool 普通全量返回，直接消费返回体（不再走 path 文件）。
    filtered = res.get("filtered") or {}
    kept: Dict[str, Any] = filtered.get("kept") or {}
    universe = res.get("universe") or {}
    pools: Dict[str, Any] = res.get("pools") or {}
    if not pools and isinstance(universe, dict):
        # 兼容旧返回/旧缓存：不带 pools 时从 universe[*].pools 重建内部消费池成员。
        for _code, _rec in universe.items():
            if not isinstance(_rec, dict):
                continue
            for _tag in (_rec.get("pools") or []):
                if _tag == "lianban":
                    _val = _rec.get("lianban_days")
                    _val = 0 if _val is None else _val
                else:
                    _val = _rec
                pools.setdefault(str(_tag), {})[_code] = _val
    daily = res.get("daily") or filtered.get("daily") or {}
    out = {"kept": kept, "pools": pools, "daily": daily,
           "counts": res.get("counts") or {},
           "meta": res.get("filtered_meta") or filtered.get("meta") or {},
           "missing": res.get("missing") or []}
    _cput(name, out)
    return out, None, False


def _fetch_limit(day: str) -> Tuple[Optional[dict], Optional[str], bool]:
    name = f"limit_{day}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from .stock_rank_tools import stock_rank
    res, err = _safe("stock_rank", stock_rank, view="limit", date=day)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_flow_rt(detail: bool, day: str, intraday: bool
                   ) -> Tuple[Optional[dict], Optional[str], bool]:
    """大盘实时资金：detail（state 块）只在盘中取。

    state 要跑两次全市场板块聚合（实测 30s+），盘后取它是纯浪费；盘后需要的
    「板块资金聚焦」改用 sector_flow_daily（DB 读，便宜）。
    """
    name = f"market_rt_{day}_{int(detail)}.json"
    hit = _cget(name, ttl=_CACHE_TTL_INTRADAY if intraday else None)
    if isinstance(hit, dict):
        return hit, None, True
    from .market_flow import market_flow_realtime
    res, err = _safe("market_flow_realtime", market_flow_realtime,
                     with_overview=False, with_state=detail)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_flow_daily(days: int, day: str) -> Tuple[Optional[dict], Optional[str], bool]:
    name = f"market_daily_{day}_{days}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from .market_flow import market_flow_daily
    res, err = _safe("market_flow_daily", market_flow_daily, days=days)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_sector_daily(day: str, days: int) -> Tuple[Dict[str, dict], Dict[str, str]]:
    """板块日线资金（行业+概念）：盘后「板块资金聚焦」的唯一来源，按 day 定稿。"""
    out: Dict[str, dict] = {}
    errs: Dict[str, str] = {}
    for kind in ("industry", "concept"):
        name = f"sector_{kind}_{day}_{days}.json"
        hit = _cget(name)
        if isinstance(hit, dict):
            out[kind] = hit
            continue
        from .fund_flow_tools import sector_flow_daily
        res, err = _safe(f"sector_flow_daily[{kind}]", sector_flow_daily,
                         board_type=kind, days=days)
        if res is None:
            errs[kind] = err or "未获取"
            continue
        out[kind] = res
        _cput(name, res)
    return out, errs


def _fetch_stock_flow_daily(codes: List[str], day: str
                            ) -> Tuple[Dict[str, dict], Optional[str], int]:
    """个股 20日/5日资金（闸1）：按 code+day 单票缓存，只批量取未命中的。

    一次调用**按 20 只分块**：`stock_flow_daily` 的入参上限是 20，超出会被静默截断，
    调用方传全量候选也不会漏票（旧版 `miss[:20]` 在全量闸1 下会漏掉大半）。
    """
    got: Dict[str, dict] = {}
    miss: List[str] = []
    for c in codes:
        hit = _cget(f"flowd_{day}_{c}.json")
        if isinstance(hit, dict):
            got[c] = hit
        else:
            miss.append(c)
    err: Optional[str] = None
    for i in range(0, len(miss), 20):
        from .fund_flow_tools import stock_flow_daily
        res, e = _safe("stock_flow_daily", stock_flow_daily,
                       codes=",".join(miss[i:i + 20]), days=30)
        if e and not err:
            err = e
        for c, rec in ((res or {}).get("data") or {}).items():
            if isinstance(rec, dict):
                got[str(c)] = rec
                if not rec.get("error"):
                    _cput(f"flowd_{day}_{c}.json", rec)
    return got, err, len(codes) - len(miss)


def _live_watch(pools: Dict[str, Any], kept: Dict[str, Any]
                ) -> Tuple[List[dict], Optional[str]]:
    """盘中"资金为王"前列：在**六池全量大池**上按实时资金排序，不死守昨天过关的十几只。

    【为什么不另建大池缓存】六池（lhb/hot/broken/zt/lianban/prev_zt）
    已由 `screen_pool` 落盘缓存（实测 232 只），盘中直接在这份缓存上排序即可；
    再叠一层 `kline_batch` + 232 只日线资金的自建缓存纯属重复取数（且盘中日线
    未定稿，算出来的均线也不该和盘后那份混用）。

    【明确放弃只按当下就能判定的两条】无涨幅（停牌/无 tick）、无资金流通比
    （无流通股本或当日无净额）——不在盘中补算日线指标，避免为了"全"而多等十几秒。

    【不改判据】`tradeable=False` = 昨日不在 `kept` 池内（2026-12-24 起 kept 只剔高位，
    不再有 MA/换手闸）：只作盘中异动提示，**不给买点**；买点仍只给 kept 内的票（判据单源在 `kept`）。
    `limit_up=True` 用**实时涨幅**判当日封板（`nominal_up_pct` 按板块幅 −0.2% 容差）——
    不能用 `pools["zt"]`：盘中数据日是上一交易日，那份池子是**昨天**的封板名单
    （实测把昨天封过、今天开板走人的票标成"已封板"，会误导）。
    """
    name_of: Dict[str, str] = {}
    src_of: Dict[str, List[str]] = {}
    for pname, p in (pools or {}).items():
        for c, rec in (p or {}).items():
            c = str(c)
            src_of.setdefault(c, []).append(pname)
            if isinstance(rec, dict) and rec.get("stock_name"):
                name_of.setdefault(c, str(rec["stock_name"]))
    codes = sorted(src_of)
    if not codes:
        return [], "六池为空（当日池未定稿）"
    from app.data_sources.screen_query import cross_section
    try:
        cs = cross_section(features=["change_pct", "fund_circ_ratio"], codes=codes) or {}
    except Exception as e:
        return [], f"cross_section: {type(e).__name__}: {e}"
    rows: List[dict] = []
    for r in cs.get("rows") or []:
        c = str(r.get("code"))
        fr, chg = _num(r.get("fund_circ_ratio")), _num(r.get("change_pct"))
        if fr is None or chg is None:
            continue  # 明确放弃：无资金比 / 无价格
        try:
            sealed = chg >= _limit_frac(c) * 100 - 0.2
        except Exception:
            sealed = False
        rows.append({"code": c, "name": name_of.get(c) or "",
                     "change_pct": chg, "fund_ratio": fr,
                     "tradeable": c in kept, "limit_up": bool(sealed),
                     "pools": src_of.get(c) or []})
    rows.sort(key=lambda x: (-(x["fund_ratio"] or 0), -(x["change_pct"] or 0), x["code"]))
    return rows, None


def _fetch_stock_flow_rt(codes: List[str], day: str, intraday: bool
                         ) -> Tuple[Dict[str, dict], Optional[str], bool]:
    """个股分钟级净额（闸2 + 段1/段2）。盘中 TTL 60s，盘后按 day 定稿。"""
    name = f"flowrt_{day}_{_ckey(codes)}.json"
    hit = _cget(name, ttl=_CACHE_TTL_INTRADAY if intraday else None)
    if isinstance(hit, dict) and hit.get("data"):
        return hit["data"], None, True
    from .fund_flow_tools import stock_flow_realtime
    res, err = _safe("stock_flow_realtime", stock_flow_realtime,
                     codes=",".join(codes[:20]), include_minutes=True)
    if res is None:
        return {}, err, False
    data = {str(c): r for c, r in (res.get("data") or {}).items() if isinstance(r, dict)}
    _cput(name, {"data": data})
    return data, err, False


def _trim_kline_to_day(res: dict, day: str) -> dict:
    """把 get_kline 结果裁到**数据日**，重算 summary（同 `_kline_summary` 口径）。

    【为什么必须裁】`get_kline` 盘中会给当日补一根 snapshot 合成根（open/high/low=None，
    close=最新价）。数据日取上一交易日时，这根"今天"的半截日线会被算进 ma10/ma20/
    pos20 → 同一数据日两次运行给出不同乖离（实测 09:07 与 09:43 的 603232：25.01%
    vs 24.48%），报告却写着"截至 12-17 收盘"。裁掉后指标严格止于数据日收盘。
    """
    if not day or not isinstance(res, dict):
        return res
    from ._analysis_utils import _kline_summary
    data = res.get("data") or {}
    kept: Dict[str, list] = {}
    changed = False
    for code, rows in data.items():
        lst = list(rows or [])
        keep = [r for r in lst if str(r.get("t") or "")[:10] <= day]
        if len(keep) != len(lst):
            changed = True
        kept[code] = keep
    if not changed:
        return res
    out = dict(res)
    out["data"] = kept
    summ: Dict[str, Any] = {}
    for code, rows in kept.items():
        try:
            summ[code] = _kline_summary(rows, timeframe="1D")
        except Exception:
            summ[code] = ((res.get("summary") or {}).get(code) or {})
    out["summary"] = summ
    out["as_of"] = day
    return out


def _fetch_kline(codes: List[str], day: str
                 ) -> Tuple[Optional[dict], Optional[str], bool]:
    if not codes:
        return None, "get_kline: 无候选代码", False
    name = f"kline_{day}_{_ckey(codes)}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from .kline_tools import get_kline
    res, err = _safe("get_kline", get_kline, codes=",".join(codes[:20]),
                     timeframe="1D", days=_envi("QD_SCR_KLINE_DAYS", 30))
    if res is not None:
        res = _trim_kline_to_day(res, day)
        _cput(name, res)
    return res, err, False


def _vwap_intraday(codes: List[str], hhmm: str,
                   end_day: Optional[str] = None
                   ) -> Tuple[Dict[str, dict], Optional[str]]:
    """盘中 VWAP（成交量加权均价）：现价在均价上方/下方 + 偏离幅度。

    【为什么只在盘中】VWAP 的语义是"**今天**这条多空成本线"，收盘后它已经定格在
    日线上、对次日决策不再有实时含义；而盘中它是判断"高位派发/回踩承接"最直接的
    一条线（现价长期压在均价下方 = 今天进场的人整体亏钱，反弹就有抛压）。

    数据 = realtime_snapshot 分钟快照（`snap_panel` 同刻面板，与盘中资金同源）：
    `amt = Σ(Δvol × last)`、`vol = 当日累计量` ⇒ `VWAP = amt / vol`。
    日线表没有成交额字段，所以盘后算不出真 VWAP，这里不做日线近似。
    """
    if not codes:
        return {}, None
    try:
        from app.data_sources.screen_query import snap_panel
        snap = snap_panel(as_of=hhmm or None, codes=list(codes), days=1,
                          with_net=True, net_days=1, with_last=True,
                          end_day=end_day) or {}
    except Exception as e:
        return {}, f"snap_panel: {type(e).__name__}: {e}"
    out: Dict[str, dict] = {}
    for code, by_day in ((snap.get("rows") or {})).items():
        for d, r in (by_day or {}).items():
            if not isinstance(r, dict):
                continue
            vol, amt = _num(r.get("vol")), _num(r.get("amt"))
            if not vol or not amt or vol <= 0 or amt <= 0:
                continue
            vwap = amt / vol
            px = _num(r.get("last")) or vwap
            dist = round((px / vwap - 1) * 100, 2)
            out[str(code)] = {
                "vwap": round(vwap, 2), "last": round(px, 2),
                "dist_vwap_pct": dist, "as_of": str(d)[:10],
                "px_vs_vwap": ("均价上方" if dist > 0.15 else
                               ("均价下方" if dist < -0.15 else "均价附近")),
            }
    return out, None


def _prev_n(day: str, n: int) -> str:
    """数据日往前 n 个交易日的日期串（取不到返回空串，调用方跳过演化）。"""
    try:
        from ....utils.trading_calendar import prev_trading_day
        return str(prev_trading_day(day, n) or "")[:10]
    except Exception:
        return ""


def _chip_evolution(prev: dict, cur: dict) -> Dict[str, Any]:
    """筹码演化（5 个交易日前 → 数据日）：成本上移/集中度收敛=吸筹，发散=派发/换手。

    全部是同一内核两次计算（同一 60 日窗口、两个截止日）的差，不含新算法；
    阈值 ±2pp 是统计经验值，只做**形态标注**，不参与定档。
    """
    def _width(r: dict) -> Optional[float]:
        try:
            return float(str(r.get("concentration_90_width_pct") or "").rstrip("%"))
        except ValueError:
            return None

    w0, w1 = _width(prev), _width(cur)
    c0, c1 = _num(prev.get("avg_cost")), _num(cur.get("avg_cost"))
    p0, p1 = _num(prev.get("profit_ratio")), _num(cur.get("profit_ratio"))
    out: Dict[str, Any] = {}
    if c0 and c1:
        out["cost_change_pct"] = round((c1 / c0 - 1) * 100, 2)
    if w0 is not None and w1 is not None:
        out["width_change_pp"] = round(w1 - w0, 2)
    if p0 is not None and p1 is not None:
        out["profit_change_pp"] = round((p1 - p0) * 100, 1)
    wc, cc = out.get("width_change_pp"), out.get("cost_change_pct")
    if wc is None:
        out["trend"] = None
    elif wc <= -2 and (cc or 0) > 0:
        out["trend"] = "筹码收敛·成本上移（吸筹）"
    elif wc >= 2:
        out["trend"] = "筹码发散（派发/换手）"
    else:
        out["trend"] = "筹码平稳"
    return out


def _fetch_chip(codes: List[str], day: str
                ) -> Tuple[Dict[str, dict], Optional[str], int]:
    """筹码分布 + 5 交易日演化（按 code+day 缓存）。

    复用 `chip_distribution._calc_chip_distribution`（数学内核
    `services.chip_service.compute_chip_core`），**K 线自己供**：一次 `kline_batch`
    取回全部候选，比逐票取数快，还能在同一份 K 线上截断到 5 个交易日前，算出
    筹码演化（见 `_chip_evolution`）。筹码是日频定稿数据，缓存按 day。
    """
    if not codes:
        return {}, None, 0
    got: Dict[str, dict] = {}
    miss: List[str] = []
    for c in codes:
        hit = _cget(f"chip3_{day}_{c}.json")
        if isinstance(hit, dict):
            got[c] = hit
        else:
            miss.append(c)
    err = None
    if miss:
        from app.data_sources.screen_query import kline_batch_qfq as kline_batch
        from .chip_distribution import _calc_chip_distribution
        lookback = _envi("QD_SCR_CHIP_DAYS", 60)
        try:
            bars_map = ((kline_batch(miss, days=lookback + 15, as_of=day) or {})
                        .get("codes") or {})
        except Exception as e:
            return got, f"kline_batch: {type(e).__name__}: {e}", len(got)
        prev_day = _prev_n(day, 5)
        for code in miss:
            bars = [b for b in (bars_map.get(code) or []) if isinstance(b, dict)]
            if len(bars) < 30:
                continue
            cur = _calc_chip_distribution(bars, stock_code=code, lookback_days=lookback)
            if not isinstance(cur, dict):
                continue
            prev_bars = ([b for b in bars if str(b.get("time") or "")[:10] <= prev_day]
                         if prev_day else [])
            if len(prev_bars) >= 30:
                prev = _calc_chip_distribution(prev_bars, stock_code=code,
                                               lookback_days=lookback)
                if isinstance(prev, dict):
                    cur["evolution"] = _chip_evolution(prev, cur)
            got[code] = cur
            _cput(f"chip3_{day}_{code}.json", cur)
    return got, err, len(codes) - len(miss)


# ── 候选与事实 ──────────────────────────────────────────────────────────

def _height(rec: Dict[str, Any]) -> int:
    """连板高度：优先 wave_zt（断波口径），退连续/昨日首板/连板天数。"""
    for k in ("wave_zt", "continuous_zt_days", "y1_zt_days", "lianban_days"):
        v = _num(rec.get(k))
        if v:
            return int(v)
    return 0


def _kept_rows(kept: Dict[str, Any], zt_map: Dict[str, Any],
               broken_map: Dict[str, Any], include_zt: bool = False) -> List[dict]:
    """候选池：kept（均线多头+换手）∪ 炸板未回封；`include_zt` 时并入当日封板票。

    【规则⑤】"涨停≠可买"只约束**盘中**（已封住买不到）；盘前/盘后是 T+1 买入，
    封板票同样有买入机会，所以只在盘中剔除。
    """
    rows: List[dict] = []
    seen = set()
    for src in (kept, broken_map) + ((zt_map,) if include_zt else ()):
        for code, rec in (src or {}).items():
            if not isinstance(rec, dict) or code in seen:
                continue
            seen.add(code)
            rows.append({"_code": str(code), **rec})
    out: List[dict] = []
    broken_map = broken_map or {}
    for rec in rows:
        code = str(rec.get("stock_code") or rec.get("_code") or "")[:6]
        if not code or (code in zt_map and not include_zt):
            continue
        # 炸板票当日**触及过涨停**，高度要 +1（未封住也算这一板）；它同时是昨日
        # 首板时 y1_zt_days=1、合计 2 板。昨日 2 板以上的真实高度取不到（炸板池
        # 不带 continuous_zt_days），此处不猜：宁可低估，不虚报高度。
        streak = _height(rec) + (1 if code in broken_map else 0)
        pools = [str(x) for x in (rec.get("pools") or [])][:4]
        # 炸板票可能只存在于炸板池（universe 没记录 ⇒ pools 为空），补回来源，
        # 否则表格里显示"池 —"，看不出它其实是炸板未回封
        if code in broken_map and "broken" not in pools:
            pools = (["broken"] + pools)[:4]
        if code in zt_map and "zt" not in pools:
            pools = (["zt"] + pools)[:4]
        hot_rank = _num(rec.get("hot_rank"))
        wd = _num(rec.get("wave_days"))
        wz = _num(rec.get("wave_zt"))
        out.append({
            "code": code,
            "name": str(rec.get("stock_name") or ""),
            "t3_win_rate": rec.get("t3_win_rate"),
            "t3_risk": rec.get("t3_risk"),
            "prev_zt_grade": rec.get("prev_zt_grade"),
            "pools": pools,
            "pool_count": int(_num(rec.get("pool_count")) or 0),
            "turnover": _num(rec.get("turnover_rate")),
            "seal_yi": _yi(rec.get("seal_amount") or rec.get("y1_seal_amount")),
            "zt_streak": streak,
            "wave_days": int(wd) if wd is not None else None,
            "wave_zt": int(wz) if wz is not None else None,
            "hot_rank": int(hot_rank) if hot_rank is not None else None,
            "open_count": int(_num(rec.get("open_count")) or 0),
            "limit_up": code in zt_map,
        })
    return out


#: 非题材标签（属性/指数/地域/财报类）：它们成分动辄上千，不能当"板块效应"。
#: 可用 `QD_SCR_TAG_NOISE`（逗号分隔）整体覆盖；后缀规则见 `_is_noise_tag`。
_TAG_NOISE_DEFAULT = (
    "融资融券,沪股通,深股通,专精特新,次新股,证金持股,机构重仓,基金重仓,社保重仓,"
    "预盈预增,转债标的,ST板块,标普道琼斯A股,MSCI中国,富时罗素,HS300_,上证50_,中证500_"
)


def _tag_noise() -> set:
    raw = os.getenv("QD_SCR_TAG_NOISE") or _TAG_NOISE_DEFAULT
    return {t.strip() for t in raw.split(",") if t.strip()}


def _is_noise_tag(tag: str, noise: set) -> bool:
    """属性/地域/财报类标签：不构成"题材板块"。"""
    return (tag in noise or tag.endswith("板块") or tag.endswith("自贸区")
            or "新区" in tag or tag.endswith("预增") or tag.endswith("重仓"))


def _hhmmss(t: str) -> Optional[int]:
    """'09:30:24' → 当天秒数；非法返回 None（不猜）。"""
    s = str(t or "").strip()
    if len(s) < 5:
        return None
    try:
        hh, mm = int(s[:2]), int(s[3:5])
        ss = int(s[6:8]) if len(s) >= 8 else 0
    except ValueError:
        return None
    return hh * 3600 + mm * 60 + ss


def _within(t: str, t0: str, minutes: int) -> bool:
    """是否落在「同批启动」时间窗内：**按整分钟计**，且允许略早于基准。

    【为什么按整分钟】用户口径（2026-12-22）：09:25 竞价撮合到 09:30 开盘之间没有
    连续竞价，时间差应按有效交易分钟看 —— 09:32:04 与 09:30:02 视为「相差 2 分钟」。
    若按秒比（122 秒 > 120 秒）会被判出局，实测 600650 就认不上龙二。
    【为什么允许早于基准】炸板票的竞价时刻归一到 09:30:00 后，可能比一字板的
    首笔成交（09:30:02）早几秒，但它仍属同一批启动（603069 就是这样）。
    """
    a, b = _hhmmss(t), _hhmmss(t0)
    if a is None or b is None:
        return False
    return abs(a - b) // 60 <= minutes


def _norm_zt_time(t: str) -> str:
    """把**集合竞价撮合时刻**归一到开盘，避免与首笔成交时刻混排。

    炸板池记的是竞价撮合（实测 603069=09:25:01、002682=09:25:00），封板池记的是
    首笔成交（600611 一字板=09:30:02）。两者不在同一根时间轴上：直接比会把
    「竞价即触板」的炸板票排到「开盘即封」的一字板前面（2026-12-22 用户实测：
    603069 抢了龙一）。竞价区间内的时刻统一视为开盘 09:30:00，再由
    `_order` 用**收盘封板状态**决定谁在前。
    """
    if _within(t, "09:25", _envi("QD_SCR_AUCTION_WINDOW_MIN", 6)):
        return "09:30:00"
    return t


def _touch_map(zt_map: Dict[str, Any], broken_map: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """当日「触及涨停」全表：封板池 ∪ 炸板池（龙头认定的唯一输入）。

    【为什么必须并入炸板票】龙头 = 同板块内**当日涨停最早**者，而"涨停"看的是
    分时里第一次摸到涨停价的时刻：炸板票同样有这个时刻（炸板池 `zt_time`），
    只是收盘没封住。只在封板票之间认定，会把当天最早启动的那只（很可能就是
    炸板的那只）判成不存在，候选于是全落"跟风"（2026-12-20 用户实测指出）。
    盘后用的就是这份历史分时时间；盘中不另立口径，只随新增涨停刷新顺序。

    `kind` 区分封板/炸板：炸板票可认龙一/龙二/龙三（**仅当组内没有更早的封板票**——
    盘后排序先比封住/没封住，再比时间），但不参与空间高度
    （没封住的板不能作为高度标尺，也没有封单可比）。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for src, kind in ((zt_map, "封板"), (broken_map or {}, "炸板")):
        for c, rec in (src or {}).items():
            code = str(c)
            if code in out or not isinstance(rec, dict):
                continue
            out[code] = {
                "zt_time": str(rec.get("zt_time") or ""),
                "seal_amount": float(_num(rec.get("seal_amount")) or 0),
                "kind": kind,
                "height": _height(rec) if kind == "封板" else None,
            }
    return out


def _live_quotes(codes: List[str]) -> Tuple[Dict[str, Dict[str, float]], Optional[str]]:
    """盘中「量价」快照：当日涨幅 + 资金流入强度（只给龙头/跟风梯队那批票）。

    资金用 `fund_circ_ratio`（净额 ÷ 流通市值 ×100），已按盘子归一，可跨票直接比；
    绝不拿 `net` 的绝对金额比大小（大票天然占优）。
    只在 intraday 调用：盘后用分时涨停时间定龙头，取实时量价是白跑。
    无当日报价（非交易日/快照断档）返回空表，调用方退回盘后口径并如实标注。
    """
    if not codes:
        return {}, None
    try:
        from app.data_sources.screen_query import cross_section
        cs = cross_section(features=["change_pct", "fund_circ_ratio"],
                           codes=list(codes)) or {}
        out: Dict[str, Dict[str, float]] = {}
        for r in cs.get("rows") or []:
            code = str(r.get("code"))
            cp, fr = _num(r.get("change_pct")), _num(r.get("fund_circ_ratio"))
            if cp is None and fr is None:
                continue
            out[code] = {"change_pct": cp, "fund_circ_ratio": fr}
        return out, None
    except Exception as e:
        return {}, f"cross_section: {type(e).__name__}: {e}"


def _theme_map(codes: List[str], touch_map: Dict[str, Any], *,
               live: Optional[Dict[str, Dict[str, float]]] = None,
               intraday: bool = False) -> Dict[str, Dict[str, Any]]:
    """板块归属 + 龙头档（规则②，确定性）。

    【分组】细分行业优先（成员≥2）；行业里只有自己（或没有行业标签）才退回概念
    （去噪后成员≥2）；两者都没有 ⇒ 孤票。一票多组时**行业 > 题材硬优先**：只要
    存在成员≥2 的行业组，就只用行业组定向（哪怕在里面是跟风），概念组不再翻案。

    【龙头的两套口径（2026-12-20 用户裁定）】
      · **盘后**：同板块/概念内**最先涨停**者 = 龙一（在 `touch_map`=当日封板∪炸板
        的全市场成员里选，等价于"整个板块/概念中选"）；排序**先比封住/没封住、再比时间**，
        组内前 3 名记龙二/龙三（2026-12-22 实测：一字板 600611 09:30:02 是龙一，
        竞价触及的炸板 603069 09:25:01 只能是龙三 —— 竞价时刻与首笔成交不在同一根
        时间轴上，不能直接混排）；组内最高板（≥2、高于最早、且是封板票）=空间高度；
        同一只=双料。
      · **盘中**：只在**该板块已识别的龙头/跟风梯队内**（即 touch 成员，不重新把整个
        板块扫一遍）按「谁先领涨」重排。领涨 = **量价齐升**：当日涨幅与资金流入强度
        （`fund_circ_ratio`，已按流通市值归一）两条轴各自排名，取较差名次排序——
        两条都靠前才算领涨，单边大不算；涨幅/资金同时为正的排最前；同分比历史涨停时间。
        涨幅前三记龙一/龙二/龙三。领涨是相对概念：没有梯队的孤票不参与。
      · 盘中拿不到实时量价时退回盘后口径，并在 `unknowns` 里注明（不静默换口径）。

    【为什么行业优先】概念会把不同炒作线并成一组：实测 002045 国光电器与 300608
    思特奇同挂"华为概念 10 家"，前者炒消费电子、后者炒信创；按概念比时间，002045
    差 3 秒被判跟风；行业口径下它是消费电子板块内最早封板的（09:30:24）。

    取数失败返回空表 → 候选不带 lead_type（排序落"孤票"档），报告不编龙头。
    """
    uniq = [c for c in dict.fromkeys(str(x) for x in codes) if c]
    if not uniq:
        return {}
    try:
        from app.data_sources.screen_query import _tag_map  # 私有只为读标签，与板块聚合同源
        ind_map = _tag_map("industry", uniq) or {}
        con_map = _tag_map("concepts", uniq) or {}
    except Exception:
        return {}
    noise = _tag_noise()
    con_src = {c: [t for t in con_map.get(c, []) if not _is_noise_tag(t, noise)]
               for c in uniq}
    live = live or {}
    use_live = bool(intraday and live)

    def _rec(c: str) -> Dict[str, Any]:
        return touch_map.get(c) or {}

    def _t(c: str) -> str:
        return str(_rec(c).get("zt_time") or "")

    def _h(c: str) -> int:
        return int(_num(_rec(c).get("height")) or 0)

    def _seal(c: str) -> float:
        return float(_num(_rec(c).get("seal_amount")) or 0)

    def _sealed(c: str) -> bool:
        return _rec(c).get("kind") == "封板"

    def _cp(c: str) -> Optional[float]:
        return _num((live.get(c) or {}).get("change_pct"))

    def _fr(c: str) -> Optional[float]:
        return _num((live.get(c) or {}).get("fund_circ_ratio"))

    def _order(mem: List[str]) -> List[str]:
        """盘后=最先涨停；盘中=**量价齐升**（涨幅与资金流入同时靠前，不是单看涨幅）。

        盘中取两条轴各自的名次，用较差名次（max）排：两条都在前面才是领涨。
        涨幅/资金同时为正的排在最前（量价齐升），单边强的不算领涨。
        """
        if not use_live:
            # 盘后口径 = **最先涨停**（2026-12-24 曾试"高度优先"向主流对齐，40 天回测：
            #   1板 -11.0pp / 2板 -15.5pp，反而更差 → 已回退，恢复时间主轴）。
            #   ① 时间归一：竞价撮合时刻（09:25）→ 开盘 09:30:00（`_norm_zt_time`），
            #      否则"竞价即触板"的炸板票会排到"开盘即封"的一字板前面；
            #   ② 身份判定：**收盘是否封板**（`_sealed`，来自封板池/炸板池归属）——
            #      收盘还封着的才是"涨停"，炸板只是"触及"，故封板票优先；
            #      组内若一只封板票都没有，炸板票按时间补位（可认龙一）。
            # 【坑】原写法 `_t(c)` 空串会排在所有时间之前（"" < "09:30"），
            #   无时间的票会直接当龙一；统一按 "99:99:99" 沉底。
            return sorted(mem, key=lambda c: (0 if _sealed(c) else 1,
                                              _norm_zt_time(_t(c)) or "99:99:99",
                                              -_h(c), -_seal(c), c))
        cp_rank = {c: i for i, c in enumerate(
            sorted([c for c in mem if _cp(c) is not None],
                   key=lambda c: (-_cp(c), _t(c) or "99:99:99", c)), 1)}
        fr_rank = {c: i for i, c in enumerate(
            sorted([c for c in mem if _fr(c) is not None],
                   key=lambda c: (-_fr(c), _t(c) or "99:99:99", c)), 1)}
        n = len(mem)

        def _key(c: str) -> tuple:
            both = 0 if ((_cp(c) or 0) > 0 and (_fr(c) or 0) > 0) else 1
            worst = max(cp_rank.get(c) or n + 1, fr_rank.get(c) or n + 1)
            return (both, worst, -(_cp(c) or 0), _t(c) or "99:99:99", c)

        return sorted(mem, key=_key)

    groups: List[Tuple[str, str, List[str]]] = []
    for kind, src in (("industry", ind_map), ("concept", con_src)):
        acc: Dict[str, List[str]] = {}
        for c in uniq:
            for tag in src.get(c, []):
                acc.setdefault(tag, []).append(c)
        for name, mem in acc.items():
            if len(mem) >= 2:
                groups.append((kind, name, mem))

    roles: Dict[str, Dict[str, Any]] = {}
    ranks: Dict[str, Dict[str, int]] = {}
    for kind, name, mem in groups:
        key = f"{kind}|{name}"
        zt_mem = [c for c in mem if c in touch_map]
        if not zt_mem:
            continue
        ordered = _order(zt_mem)
        for i, c in enumerate(ordered, 1):
            ranks.setdefault(c, {})[key] = i
        lead = ordered[0]
        basis = "盘中量价齐升" if use_live else "封板优先+分时涨停时间"
        # 龙一/二/三 = 该板块内**同批启动**的前 3 只。盘后：与龙一（归一后时间）相差
        # ≤ `QD_SCR_LEAD_WINDOW_MIN`(2) 整分钟 —— 09:25 竞价到 09:32 视为 2 分钟（`_within`），
        # 否则 600650(09:32:04) 因差 122 秒被截断、连龙二都认不上（2026-12-22 实测）。
        # 盘中：领涨序前 3。
        # 龙一/二/三 = 该板块内**同批启动**前 3 只（与龙一归一后时间差 ≤ QD_SCR_LEAD_WINDOW_MIN）。
        # 2026-12-24 曾改为"高度最高前 3"，40 天回测龙头仍更差（2板 -15.5pp）→ 已回退。
        if use_live:
            bucket = ordered[:3]
        else:
            t_lead = _norm_zt_time(_t(lead))
            bucket = [c for c in ordered
                      if _within(_norm_zt_time(_t(c)), t_lead,
                                 _envi("QD_SCR_LEAD_WINDOW_MIN", 2))][:3]
        for i, c in enumerate(bucket, 1):
            roles.setdefault(c, {})[key] = {"lead_seq": i, "role": f"龙{'一二三'[i - 1]}",
                                            "basis": basis}
        # 空间高度：组内最高板（≥2、严格高于最早那只、且是封板票）
        sealed_mem = [c for c in ordered if _sealed(c)]
        top = (max(sealed_mem, key=lambda c: (_h(c), -_seal(c), _t(c)))
               if sealed_mem else None)
        if top and top != lead and _h(top) >= 2 and _h(top) > _h(lead):
            roles.setdefault(top, {})[key] = {"lead_seq": None, "role": "空间高度",
                                             "basis": "板高"}
        elif top == lead and _sealed(lead) and len(ordered) > 1 and _h(lead) >= 2:
            slot = roles.setdefault(lead, {}).setdefault(
                key, {"lead_seq": 1, "role": "龙一", "basis": basis})
            if slot.get("role") == "龙一":
                slot["role"] = "双料"

    owner: Dict[str, List[str]] = {}
    for kind, name, mem in groups:
        for c in mem:
            owner.setdefault(c, []).append(f"{kind}|{name}")
    size = {f"{k}|{n}": len(m) for k, n, m in groups}

    def _pick(c: str, keys: List[str]) -> str:
        # 成员多者 → 组内名次靠前 → key 字典序（确定性）
        return sorted(keys, key=lambda k: (-size.get(k, 0),
                                           (ranks.get(c) or {}).get(k, 99), k))[0]

    out: Dict[str, Dict[str, Any]] = {}
    for c in uniq:
        keys = owner.get(c) or []
        ind_keys = [k for k in keys if k.startswith("industry|")]
        key = _pick(c, ind_keys or keys) if keys else ""
        if not key:
            out[c] = {"lead_type": "孤票", "lead_role": None, "lead_seq": None,
                      "lead_kind": None, "leader_basis": None, "theme": None,
                      "theme_kind": None, "theme_zt_count": 0, "lead_rank": None,
                      "live_change_pct": _cp(c), "live_fund_ratio": _fr(c)}
            continue
        kind, name = key.split("|", 1)
        slot = (roles.get(c) or {}).get(key) or {}
        out[c] = {
            "lead_type": "龙头" if slot.get("role") else "跟风",
            "lead_role": slot.get("role"),
            "lead_seq": slot.get("lead_seq"),
            # 龙头是"封板龙头"还是"炸板龙头"：炸板票可认龙一，但没封住
            "lead_kind": (_rec(c).get("kind") if slot.get("role") else None),
            # 认定依据：盘后=分时涨停时间；盘中=量价齐升；空间高度=板高
            "leader_basis": slot.get("basis"),
            # 盘中量价（涨幅 / 资金流入强度按流通市值归一），盘后为 None
            "live_change_pct": _cp(c), "live_fund_ratio": _fr(c),
            "theme": name, "theme_kind": kind, "theme_zt_count": size.get(key, 0),
            "lead_rank": (ranks.get(c) or {}).get(key),
        }
    return out


def _facts(code: str, kline: Optional[dict]) -> Dict[str, Any]:
    """单票事实：只读 get_kline 的 summary/明细尾根，不重算指标。"""
    rows = ((kline or {}).get("data") or {}).get(code) or []
    summ = ((kline or {}).get("summary") or {}).get(code) or {}
    closes = [float(x.get("c") or 0) for x in rows if float(x.get("c") or 0) > 0]
    close = closes[-1] if closes else None
    ma5, ma10, ma20 = summ.get("ma5"), summ.get("ma10"), summ.get("ma20")
    high20, low20 = summ.get("high_20d"), summ.get("low_20d")
    vol_ratio = summ.get("vol_ratio")
    ret5 = (round((close / closes[-6] - 1) * 100, 2)
            if close and len(closes) >= 6 else None)
    pos20 = (round((close - low20) / (high20 - low20) * 100, 1)
             if None not in (close, high20, low20) and high20 != low20 else None)
    dist_ma20 = round((close / ma20 - 1) * 100, 2) if close and ma20 else None
    if None in (close, ma5, ma10):
        structure = "未知"
    elif close > ma5 > ma10:
        structure = "多头"
    elif close < ma10 and (ma20 is None or close < ma20):
        structure = "空头"
    else:
        structure = "震荡"
    return {
        "close": round(close, 2) if close else None,
        "ma5": ma5, "ma10": ma10, "ma20": ma20,
        "ret5_pct": ret5, "pos20": pos20, "dist_ma20_pct": dist_ma20,
        "vol_ratio": vol_ratio, "structure": structure,
        "high_20d": high20, "low_20d": low20,
    }


# ── 资金事实与分钟分段（规则④⑥）────────────────────────────────────────

def _flow_facts(rec: Optional[dict]) -> Dict[str, Any]:
    """个股日线资金**事实**：20日/5日累计净占比 + 数据日单日净占比 + 累计偏大标注。

    【只给数，不给否决（2026-12-23 迁移）】原 `_gate_daily` 在这里判 `pass/block`，
    等于用代码替模型做"资金闸"抉择。现在只把可复核的 r1/r5/r20 与 `heavy` 标注
    （5日>QD_SCR_FLOW_HEAVY_R5 / 20日>QD_SCR_FLOW_HEAVY_R20）交出去，
    「双负且数据日仍流出→挡；单腿负放行；累计偏大只标注」的口径写在 SKILL.md。

    逐日数据来自 `rec["data"]`（30 日序列，已缓存），零额外取数成本。
    """
    if not rec or rec.get("error"):
        return {"r1": None, "r5": None, "r20": None, "heavy": None}
    r20 = _num(rec.get("recent_20d_net_ratio"))
    r5 = _num(rec.get("recent_5d_net_ratio"))
    days = [x for x in (rec.get("data") or []) if isinstance(x, dict)]
    r1 = _num(days[-1].get("net_ratio")) if days else None
    h20, h5 = _envf("QD_SCR_FLOW_HEAVY_R20", 10.0), _envf("QD_SCR_FLOW_HEAVY_R5", 20.0)
    heavy = (None if r5 is None and r20 is None
             else bool((r5 or 0) > h5 or (r20 or 0) > h20))
    return {"r1": r1, "r5": r5, "r20": r20, "heavy": heavy}


def _segments(rt_rec: Optional[dict], seg_min: int) -> Dict[str, Any]:
    """段1/段2：分钟净额序列切两段（段1 = 最近 seg_min 分钟，段2 = 09:30→切点）。

    T 取**序列最后一根**的时间（数据驱动，不拿墙钟硬切）：盘中快照可能滞后，
    用墙钟切会把"还没来得及出的分钟"算成 0，段1 被系统性低估。
    """
    pairs = [(str(r.get("time") or "")[11:16], _num(r.get("main_net")))
             for r in ((rt_rec or {}).get("data") or [])]
    pairs = [(t, v) for t, v in pairs if len(t) == 5 and v is not None]
    if not pairs:
        return {"available": False}
    t_end = max(t for t, _ in pairs)
    hh, mm = int(t_end[:2]), int(t_end[3:5])
    cut = "%02d:%02d" % (((hh * 60 + mm - seg_min) // 60) % 24,
                         (hh * 60 + mm - seg_min) % 60)
    seg1 = sum(v for t, v in pairs if t >= cut)
    seg2 = sum(v for t, v in pairs if t < cut and t >= "09:30")
    return {"available": True, "as_of": t_end, "cut": cut,
            "seg1_yi": round(seg1 / 1e8, 2), "seg2_yi": round(seg2 / 1e8, 2),
            "points": len(pairs), "source": (rt_rec or {}).get("source"),
            "stale": bool((rt_rec or {}).get("stale"))}


def _chip_block(rec: Optional[dict], close: Optional[float]) -> Optional[dict]:
    """筹码输出块：主力价位（平均成本/支撑压力）与仓位代理（集中度/获利盘）。"""
    if not isinstance(rec, dict) or not rec:
        return None
    avg = _num(rec.get("avg_cost"))
    pr = _num(rec.get("profit_ratio"))
    return {
        "avg_cost": avg,
        "profit_pct": round(pr * 100, 1) if pr is not None else None,
        "dist_avg_cost_pct": (round((float(close) / avg - 1) * 100, 2)
                              if avg and close else None),
        "concentration_90": rec.get("concentration_90"),
        "range_90": [rec.get("concentration_90_lower"),
                     rec.get("concentration_90_upper")],
        "support": rec.get("support_prices") or [],
        "resistance": rec.get("resistance_prices") or [],
        "peaks": rec.get("chip_peaks") or [],
        "analyzed_days": rec.get("analyzed_days"),
        "evolution": rec.get("evolution"),
        "caliber": "筹码分布代理（三角分布+时间衰减），非真实持仓",
    }


# ── 判读（确定性） ──────────────────────────────────────────────────────

def _market_view(limit_res: Optional[dict], flow_rt: Optional[dict],
                 flow_daily: Optional[dict]) -> Dict[str, Any]:
    """市场资金：涨停/跌停/炸板计数 + 炸板率 + 当日方向 + 5 日序列。"""
    counts = (limit_res or {}).get("counts") or {}
    broken_rate = (limit_res or {}).get("broken_rate")
    summary = (flow_rt or {}).get("summary") or {}
    series = [x for x in ((flow_daily or {}).get("series") or []) if isinstance(x, dict)]
    # direction 是 flow_daily 的**并列序列**（series 元素只有净额），不能从 series 里取
    seq = [str(x) for x in ((flow_daily or {}).get("direction_seq") or []) if x][-5:]
    nets = [_num(x.get("main_net_yi")) for x in series[-5:]]
    nets = [x for x in nets if x is not None]
    frt = flow_rt or {}
    st = frt.get("state") or {}
    mk = st.get("market") or {}
    net_as_of = (mk.get("as_of") or mk.get("timestamp")
                 or frt.get("as_of") or frt.get("timestamp"))
    return {
        "zt": counts.get("zt"), "dt": counts.get("dt"),
        "broken": counts.get("broken"), "broken_rate": broken_rate,
        "main_net_yi": summary.get("main_net_yi"),
        "intraday_direction": summary.get("direction"),
        # 主力净额来自**当日盘中快照**（与数据日不是同一天）：必须写明时点
        "main_net_as_of": net_as_of,
        "main_net_caliber": "当日盘中累计快照（非数据日收盘）",
        "direction_seq_5d": seq,
        "net5_sum_yi": round(sum(nets), 2) if nets else None,
        "last_net_yi": nets[-1] if nets else None,
        "cautious": bool(broken_rate is not None
                         and broken_rate > _envf("QD_SCR_BROKEN_RATE_CAUTION", 30.0)),
    }


def _names(rows: Optional[List[dict]], n: int = 5) -> List[dict]:
    """板块榜行归一：盘中源给 `main_net_yi`（亿），盘后给 `net_yi`（亿），两套都接。

    【易错】盘中 boards 用的是 `main_net_yi`，旧版只读 `net_yi` → 全为 null，
    写作层只能拿 `change_pct` 顶替，于是"资金前三"被写成"涨幅前三"（12-21 实测）。
    """
    out = []
    for r in (rows or []):
        if not (isinstance(r, dict) and r.get("name")):
            continue
        net = _num(r.get("net_yi"))
        if net is None:
            net = _num(r.get("main_net_yi"))
        if net is None:
            mn = _num(r.get("main_net"))
            net = round(mn / 1e8, 2) if mn is not None else None
        out.append({"name": r.get("name"), "net_yi": net,
                    "change_pct": _num(r.get("change_pct", r.get("pct")))})
        if len(out) >= n:
            break
    return out


def _sector_focus(flow_rt: Optional[dict], sector: Dict[str, dict],
                  intraday: bool) -> Dict[str, Any]:
    """板块资金聚焦（规则⑧）：只给板块资金事实（top/集中度等）；强弱/主线判断归 SKILL.md。

    盘中读 market_flow_realtime.state.boards（已取，零额外成本）；盘后读
    sector_flow_daily 的 3/5/20 日累计（DB，便宜）。两套口径不混比数值。
    """
    out: Dict[str, Any] = {"caliber": ("盘中=当日板块资金榜（state.boards，双源并列）"
                                       if intraday else
                                       "盘后=板块日线定稿（qd_fund_flow_sector，3/5/20日累计）"),
                           "industry": {}, "concept": {}, "concentration": None}
    if intraday:
        boards = ((flow_rt or {}).get("state") or {}).get("boards") or {}
        noise = _tag_noise()
        for kind in ("industry", "concept"):
            v = boards.get(kind) or {}
            rows = [x for x in (_names(v.get("inflow_top") or v.get("top"), n=20) or [])
                    if not _is_noise_tag(str(x.get("name") or ""), noise)]
            out[kind] = {
                "available": bool(v.get("available")),
                "top": rows[:5],
                "breadth_in_pct": _num(v.get("breadth_in_pct")),
                "conservation_ratio": _num(v.get("conservation_ratio")),
                "skewed": bool(v.get("skewed")),
                "source": v.get("source"),
            }
        out["concentration"] = None  # 盘中榜只有 top，不给"集中度"数值（不编）
    else:
        for kind in ("industry", "concept"):
            rec = sector.get(kind) or {}
            periods = [p for p in (rec.get("periods") or []) if isinstance(p, dict)]
            pos = [p for p in periods if (_num(p.get("net_5d_yi")) or 0) > 0]
            pos.sort(key=lambda p: -(_num(p.get("net_5d_yi")) or 0))
            tot = sum((_num(p.get("net_5d_yi")) or 0) for p in pos)
            top3 = sum((_num(p.get("net_5d_yi")) or 0) for p in pos[:3])
            out[kind] = {
                "available": bool(periods),
                "top": [{"name": p.get("name"), "net_5d_yi": _num(p.get("net_5d_yi")),
                         "net_20d_yi": _num(p.get("net_20d_yi")),
                         "streak_days": p.get("streak_days"),
                         "streak_dir": p.get("streak_dir")} for p in pos[:5]],
                "outflow": [{"name": p.get("name"), "net_5d_yi": _num(p.get("net_5d_yi"))}
                            for p in sorted(periods,
                                            key=lambda p: (_num(p.get("net_5d_yi")) or 0)
                                            )[:3]
                            if (_num(p.get("net_5d_yi")) or 0) < 0],
                "inflow_boards": len(pos),
                "as_of": rec.get("as_of"),
            }
            out["concentration"] = (round(top3 / tot, 2) if tot else None)
    # 板块信号（疑似权重护盘/资金集中度解读）归 SKILL.md 判断；这里只留原始事实：
    # breadth_in_pct / concentration / market.intraday_direction 等。
    return out


def _offhours_regime(market: Dict[str, Any], focus: Dict[str, Any]) -> Dict[str, Any]:
    """非盘中（盘后口径）两层事实：大盘 → 板块资金榜强度；范围调节规则在 SKILL.md。

    【为什么非盘中也要给】只有「盘中 / 非盘中」两段，**盘前 = 上一交易日盘后**
    （用户口径 2026-12-23）。非实时没有宽度/成员涨跌，故只给**数据日收盘可复核的
    事实**：涨跌停/炸板率/5 日资金方向 + 板块资金榜名次/净额；`up_ratio`/`vs_index_pp`
    缺数据即 null（不猜、不造）。只作参考，不改档、不删候选。
    """
    brate = _num(market.get("broken_rate"))
    seq = [str(x) for x in (market.get("direction_seq_5d") or []) if x]
    mkt = {
        "zt": market.get("zt"), "dt": market.get("dt"),
        "broken": market.get("broken"), "broken_rate": brate,
        "cautious": market.get("cautious"),
        "direction_seq_5d": seq, "net5_sum_yi": market.get("net5_sum_yi"),
        "caliber": "盘后口径（数据日收盘）：无实时宽度/成员涨跌，强弱看涨跌停+炸板率+资金方向",
    }
    strength: List[dict] = []
    for kind in ("industry", "concept"):
        for i, t in enumerate(((focus.get(kind) or {}).get("top") or []), 1):
            nm = str(t.get("name") or "")
            if nm:
                strength.append({"kind": kind, "name": nm, "rank": i,
                                 "net_yi": _num(t.get("net_yi")),
                                 "net_5d_yi": _num(t.get("net_5d_yi")),
                                 "up_ratio": None, "vs_index_pp": None})
    return {"market": mkt, "board_strength": strength,
            "caliber": "盘后口径两层事实：大盘(涨跌停/炸板率/资金方向) + 板块资金榜；"
                       "无实时宽度，缺项为 null；只作参考，不改档、不删候选"}


def _intraday_regime(snap: dict, focus: Dict[str, Any]) -> Dict[str, Any]:
    """盘中两层事实：大盘（market_breadth）→ 板块强度；范围调节规则在 SKILL.md。

    【为什么不硬砍候选】2026-12-21 用户口径：强弱是**参考**不是闸 ——
    "大盘强放开范围和板块，大盘弱缩小范围只选强板块对应个股；大盘撕裂就按撕裂选
    （大小盘对应龙头流通值、创业板涨对应创业板个股）…以上不是强制要求，给 AI 参考"。
    所以这里只产出事实与建议文字，**不改 verdict、不删候选**；封板/大小盘匹配由
    AI 结合 `states` 判断。

    【板块强度三张证据】① 资金榜名次与净额（`focus`，盘中=当日板块资金榜）
    ② 板块内涨跌家数（同一份全市场快照 + 本地板块标签，避免再取一次数）
    ③ 成员等权涨幅 vs 上证涨幅（正=板块强于大盘）。
    """
    from ....data_sources.screen_query import board_members
    from .market_breadth import market_breadth

    mb = market_breadth(snapshot=snap)
    pct: Dict[str, float] = {}
    for code, row in (snap.get("rows") or {}).items():
        p = _num(row.get("change_pct"))
        if p is not None:
            pct[str(code)[:6]] = p

    # 只算资金榜上出现的板块（行业+概念各 ≤5），成员来自本地标签，零额外取数
    want: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for kind in ("industry", "concept"):
        for i, t in enumerate(((focus.get(kind) or {}).get("top") or []), 1):
            nm = str(t.get("name") or "")
            if nm:
                want[(kind, nm)] = {"rank": i, "net_yi": _num(t.get("net_yi"))}
    strength: Dict[str, Dict[str, Any]] = {}
    if want:
        try:
            tags = board_members(kind="both")
            inv: Dict[Tuple[str, str], List[str]] = {}
            for kind in ("industry", "concept"):
                for code, boards in (tags.get(kind) or {}).items():
                    for b in boards or []:
                        if (kind, b) in want:
                            inv.setdefault((kind, b), []).append(str(code))
            sh = _num((mb.get("index") or {}).get("sh"))
            for key, meta in want.items():
                codes = [c for c in inv.get(key) or [] if c in pct]
                if not codes:
                    continue
                vals = [pct[c] for c in codes]
                up = sum(1 for v in vals if v > 0)
                dn = sum(1 for v in vals if v < 0)
                avg = round(sum(vals) / len(vals), 2)
                rec = {"rank": meta["rank"], "net_yi": meta["net_yi"],
                       "members": len(codes), "up": up, "down": dn,
                       "up_ratio": round(up / float(len(codes)), 3),
                       "avg_change_pct": avg,
                       "vs_index_pp": (round(avg - sh, 2) if sh is not None else None)}
                strength[f"{key[0]}|{key[1]}"] = rec
        except Exception as e:
            strength = {"error": f"板块强度计算失败: {type(e).__name__}: {e}"}

    # 范围提示/强弱判读规则全部在 SKILL.md §3.6；这里只出原始事实（市场广度+板块强度）。
    return {"market": mb, "board_strength": strength,
            "caliber": "盘中两层事实：大盘(market_breadth) + 板块(资金榜名次/成员涨跌/"
                       "涨幅vs上证)；只作参考，不改 verdict、不删候选"}


def _flow_pattern(fd: dict) -> Tuple[Optional[str], Optional[int]]:
    """资金**形态**（逐日序列派生，纯标注：不进闸门、不进定档、不进排序键）。

    与资金闸的分工：闸门的否决口径写在 SKILL.md（代码不再判 pass），本函数只回答
    "资金在怎么走"，把形态交给模型复核 —— 代码不做加减、不给权重。

    证据（2026-12-21 回测：955 只全市场随机、2026-04-28~12-18、事件级冷却 20 日）：
      · 先撤后回（20日<-10 且 5日>5）：48 次，T+5 超额 **+1.01pp**、中位 +0.18%
        （基准中位 −1.04%）、胜率 42%→**53%**；事件分布跨 7 个月，非单月行情。
        但 t=0.80 不显著，且口径很脆：5 日放宽到 >0 效果消失（超额 −0.12pp）、
        收紧到 >10 反而转负（中位 −1.90%）⇒ **只标注、不设阈值闸**。
      · 持续流入（20日>5 且 5日>5）：1743 次，T+5 超额 −0.63pp、**t=−2.83**（显著跑输）
        ⇒ 一直在进的票反而要防兑现。
      · 持续流出（20日<-10 且 5日<-5）：309 次，全市场下跌市里超额 +0.93pp（超跌反弹），
        但强票池里 T+3 −0.80%（趋势破位）⇒ 池/市场状态敏感，只标注不下结论。
      · 最大流出日位置（`flow_worst_pos`，1=5日内最早 … 5=数据日）：落在近 2 日(4-5)
        比落在前段(1-2) 的 T+3/T+5 差 **0.86pp**（20403 样本，两种口径一致）。

    Returns: (pattern 标签 或 None, 最大流出日位置 或 None)
    """
    days = [x for x in (fd.get("data") or []) if isinstance(x, dict)]
    r5 = _num(fd.get("recent_5d_net_ratio"))
    r20 = _num(fd.get("recent_20d_net_ratio"))
    worst_pos = None
    tails = days[-5:]
    nets = [_num(x.get("main_net")) for x in tails]
    if len(nets) == 5 and all(n is not None for n in nets) and min(nets) < 0:
        worst_pos = 5 - (4 - nets.index(min(nets)))
    if r5 is None or r20 is None:
        return None, worst_pos
    if r20 < -10 and r5 > 5:
        return "先撤后回", worst_pos
    if r20 > 5 and r5 > 5:
        return "持续流入", worst_pos
    if r20 < -10 and r5 < -5:
        return "持续流出", worst_pos
    return None, worst_pos


def _states(f: Dict[str, Any], flowd: Optional[dict],
            chip_rec: Optional[dict] = None,
            close: Optional[float] = None,
            ta: Optional[dict] = None) -> Dict[str, Any]:
    """结构性状态标签：只给**离散事实**，不给分数、不给权重、不给加总过程。

    【为什么要这层】不输出加权总分，按判断顺序给离散事实标签，
    模型做组合与因果表述，不必也不许再折算成数字。
    """
    fd = flowd or {}
    pos, dist, vr = f.get("pos20"), f.get("dist_ma20_pct"), f.get("vol_ratio")
    r5 = _num(fd.get("recent_5d_net_ratio"))
    r20 = _num(fd.get("recent_20d_net_ratio"))
    if r5 is None and r20 is None:
        flow = "资金缺失"
    elif (r5 or 0) > 0 and (r20 or 0) > 0:
        flow = "5/20日双流入"
    elif (r5 or 0) > 0:
        flow = "仅5日流入"
    elif (r20 or 0) > 0:
        flow = "仅20日流入"
    else:
        flow = "5/20日双流出"
    out: Dict[str, Any] = {
        "structure": f.get("structure"),
        "position": (None if pos is None else
                     ("高位" if pos > 85 else ("偏高位" if pos > 70 else
                                              ("低位" if pos < 30 else "中位")))),
        "position_pct": pos,
        "bias": (None if dist is None else
                 ("乖离过大" if dist > 15 else
                  ("贴近均线" if abs(dist) <= 5 else "偏离均线"))),
        "bias_pct": dist,
        "volume": (None if vr is None else
                   ("放量" if vr >= 1.5 else ("缩量" if vr < 1 else "平量"))),
        "vol_ratio": vr,
        "flow": flow,
    }
    out["flow_pattern"], out["flow_worst_pos"] = _flow_pattern(fd)
    rec = chip_rec if isinstance(chip_rec, dict) else {}
    avg, pr = _num(rec.get("avg_cost")), _num(rec.get("profit_ratio"))
    if avg and close:
        d = round((float(close) / avg - 1) * 100, 2)
        out["chip_cost"] = ("成本上方" if d > 5 else
                            ("成本下方" if d < -5 else "成本附近"))
        out["chip_cost_pct"] = d
    else:
        out["chip_cost"], out["chip_cost_pct"] = None, None
    out["chip_profit"] = (None if pr is None else
                          ("浮盈重" if pr > 0.8 else
                           ("套牢重" if pr < 0.2 else "适中")))
    out["chip_conc"] = rec.get("concentration_90")
    evo = rec.get("evolution") if isinstance(rec.get("evolution"), dict) else {}
    out["chip_trend"] = evo.get("trend")
    out["chip_cost_change_pct"] = evo.get("cost_change_pct")
    out["chip_width_change_pp"] = evo.get("width_change_pp")
    # 均线 / MACD 形态（日线前复权；优先用 screen_pool 下放的 daily.ta，兜底旧 chip ta）
    ta_forms = (ta if isinstance(ta, dict) else
                (rec.get("ta") if isinstance(rec.get("ta"), dict) else {}))
    for k in ("macd_pos", "macd_cross", "macd_hist", "ma_align", "ma20_slope",
              "ma20_slope_pct", "ma_spread_pct", "above_ma_n", "ma_cross"):
        if ta_forms.get(k) is not None:
            out[k] = ta_forms[k]
    return out


def _valid_to_map(day: str) -> Dict[str, str]:
    """T+1/T+3/T+5 的有效截止日（**交易日历**，不是自然日加天数）。"""
    out: Dict[str, str] = {}
    try:
        from ....utils.trading_calendar import next_trading_day
        for tf, n in (("T+1", 1), ("T+3", 3), ("T+5", 5)):
            out[tf] = str(next_trading_day(day, n))[:10]
    except Exception:
        pass
    return out


def _buy_zone(f: Dict[str, Any]) -> Dict[str, Any]:
    """买点区间/止损 —— **纯算术**（回踩 MA5 一带），不含任何方向判断。

    区间上沿 MA5×1.01，下沿取 MA10 与 MA5×0.97 的较高者；若现价已远离 MA5
    （>MA5×1.03 或上沿<下沿），整体上移成「等回踩 MA5」。止损=区间下沿×0.985
    （不能用 MA5×0.985：MA10 明显低于 MA5 时止损会落进区间内部，自相矛盾）。
    买不买、哪天有效由模型按 SKILL.md 决定，这里只给价位。
    """
    ma5, ma10 = _num(f.get("ma5")), _num(f.get("ma10"))
    close = _num(f.get("close"))
    if not ma5 or not close:
        return {"zone": None, "stop": None}
    hi = round(ma5 * 1.01, 2)
    lo = round(max([x for x in (ma10, ma5 * 0.97) if x] or [ma5 * 0.97]), 2)
    if close > ma5 * 1.03 or hi < lo:
        lo, hi = round(ma5 * 0.99, 2), round(ma5 * 1.015, 2)
    return {"zone": [lo, hi], "stop": round(lo * 0.985, 2)}


def _live_state(c: Dict[str, Any], vw: Dict[str, Any]) -> Dict[str, Any]:
    """盘中「实时位置」：现价相对**买点区间/止损**的关系（买不买得到，而不是好不好）。

    盘后报告里买点只是一张价目表；盘中必须回答"现在能不能买"：
      · 已进入区间 → 可以按计划接；
      · 高于上沿   → 等回踩，别追；
      · 跌破止损   → 今天这单作废（形态没坏、价位已废）。
    只做**相对买点**的判定（买不买得到，不是好不好），定档归 SKILL.md 的日线判据。
    """
    st = c.get("states") or {}
    zone = c.get("buy_zone") or []
    px = _num(vw.get("last"))
    out: Dict[str, Any] = {
        "last": px,
        "change_pct": c.get("live_change_pct"),
        "fund_ratio": c.get("live_fund_ratio"),
        "vwap": st.get("vwap"), "px_vs_vwap": st.get("px_vs_vwap"),
        "zone": zone, "stop": c.get("stop"),
        "zone_state": None, "in_zone": None, "above_zone_pct": None,
        "below_stop": None,
    }
    seg1, seg2 = _num(c.get("seg1_yi")), _num(c.get("seg2_yi"))
    if seg1 is not None or seg2 is not None:
        out["min_net_yi"] = round((seg1 or 0) + (seg2 or 0), 2)
    if out["change_pct"] is None and px is not None:
        # 盘中数据日 = 上一交易日，其收盘价就是今日前收 ⇒ 现价/数据日收盘−1 = 当日涨幅
        prev_close = _num(c.get("close"))
        if prev_close:
            out["change_pct"] = round((px / prev_close - 1) * 100, 2)
    if px is None or len(zone) != 2:
        return out
    lo, hi = float(zone[0]), float(zone[1])
    stop = _num(c.get("stop"))
    out["above_zone_pct"] = round((px / hi - 1) * 100, 2)
    out["in_zone"] = bool(lo <= px <= hi)
    out["below_stop"] = bool(stop is not None and px < stop)
    out["zone_state"] = ("已进入买点区间" if out["in_zone"] else
                         "已跌破止损，今日不买" if out["below_stop"] else
                         "高于区间上沿，等回踩" if px > hi else "低于区间，观察能否收回")
    return out


# 池模式数组化表格的列顺序（SKILL.md 同步列出）。**默认不截断行**（全部候选），
# 只砍非定档必需的列（buy_zone/stop/lead_role/tradable 在 detail 里拿），
# 用数组化去掉「每行重复字段名」这个体积大头。
_POOL_COLUMNS = [
    "code", "name", "t3_win_rate", "t3_risk", "prev_zt_grade", "theme", "theme_kind",
    "lead_type", "lead_kind",
    "zt_streak", "wave_days", "wave_zt", "seal_yi", "open_count", "hot_rank",
    "pos20", "dist_ma20_pct", "structure",
    "r1", "r5", "r20", "heavy", "high_position", "flow_double_negative",
    "flow_still_out", "limit_up",
]
_LEAD_TIER = {"龙头": 0, "跟风": 1, "孤票": 2}

# 排序降/加权规则（2026-12-23 用户给定；2026-12-24 按日线回测重新定标）
#
# 【回测口径】tmp/bt_limitup_groups_20261224.py —— 40 个决策日、2907 个涨停样本：
#   买入 = T+1 开盘（**不剔除一字板**，日线口径不谈能不能买到）；
#   卖出 = T+2 开盘 / T+2 收盘 / T+3 收盘 三个时点分别看；
#   扣往返费 0.3%；只比较**涨停板内部**的分组差异（不和非涨停票混）。
#
# 【实测结论（都是"胜率差 pp"，同组另一侧为基准）】
#   · 开板 >2 天 vs <=2 天：T+2 开 +10.3 / T+2 收 +9.5 / T+3 收 +14.8（n=603，约 6σ）
#     → 盘子反复开板反而更强（当天抛压被反复消化），所以把 -3 惩罚**改成 +2 加权**。
#   · 封单 <0.5 亿 vs >=0.5 亿：只有 +1.1 ~ +5.3pp、均值差 <0.8%
#     → 统计上不够硬，**取消 -3 重罚**，设 0（不奖不罚）。
#   · 涨停板整体 49% 胜率、均值略负：alpha 集中在"烂板"这约 21% 的子集里。
#   · 三个卖点：T+2 开盘最差（承接次日跳空），T+3 收盘最好但只比 T+2 收盘多 0.67pp。
#
# 【尚未在新口径下验证，先保持原值】limit_up / leader / two_board / hot_mid / lhb / turn_bad / follow
#   （旧引擎口径下曾测：leader 无优势且最容易被一字板买不到、hot_mid 无差异、lhb 罚对了）
_RANK_W = {
    "seal_small": 0.0,    # 封单<0.5亿：回测无显著差异（原 -3，2026-12-24 取消惩罚）
    "open_gt2": 2.0,      # 开板>2次：回测 T+3 胜率 +14.8pp（原 -3，方向错了）
    "follow": 0.0,        # 跟风（原 -1：回测跟风 T+3 胜率 51.3% 反优于龙头，惩罚无依据 → 归零）
    "turn_bad": -1.0,     # 换手 <5% 或 >20% 降权
    "lhb": -3.0,          # 上龙虎榜降多权（回测：上榜票 T+3 胜率 42.5% vs 涨停全体 49.0%，罚对了）
    "hot_mid": 1.0,       # 热榜 40~100 适当加权（回测无差异，待复核）
    "limit_up": 7.0,      # 涨停加权（回测 +6.3pp，方向对；2026-12-23 用户要求）
    # 龙头/跟风：40 天涨停板内回测，龙头 T+3 胜率 43.4% 反低于跟风 51.3%（差 -7.9pp）。
    # 机制 = T+1 开盘买入时龙头的隔夜溢价已经付掉。数据与"龙头最强"直觉冲突，
    # 用户 2026-12-24 裁定「冲突项先折中」→ 两者都归零，只作展示信息、不参与排序。
    "leader": 0.0,        # 龙头（原 +3，回测反向，折中归零）
    "two_board": 2.0,     # 两连板加权（2026-12-23 用户改 +2；新口径未验）
}


def _rank_score(r: Dict[str, Any]) -> float:
    """候选行排序分（确定性加权；降/加权只影响展示顺序）。"""
    w = 0.0
    lead = r.get("lead_type")
    if lead == "龙头":
        w += _RANK_W["leader"]
    elif lead == "跟风":
        w += _RANK_W["follow"]
    is_limit = bool(r.get("limit_up"))
    if is_limit:
        w += _RANK_W["limit_up"]
        seal = _num(r.get("seal_yi"))
        if seal is None or seal < 0.5:
            w += _RANK_W["seal_small"]
    if int(_num(r.get("open_count")) or 0) > 2:
        w += _RANK_W["open_gt2"]
    turn = _num(r.get("turnover"))
    if turn is not None and (turn < 5 or turn > 20):
        w += _RANK_W["turn_bad"]
    if "lhb" in (r.get("pools") or []):
        w += _RANK_W["lhb"]
    hr = _num(r.get("hot_rank"))
    if hr is not None and 40 <= hr <= 100:
        w += _RANK_W["hot_mid"]
    if int(_num(r.get("zt_streak")) or 0) == 2:
        w += _RANK_W["two_board"]
    return w


def _universe_rank_score(rec: Dict[str, Any]) -> float:
    """universe 原始记录的排序分（无 lead_type 时只算可得的 7 项）。"""
    w = 0.0
    pools = rec.get("pools") or []
    is_zt = "zt" in pools
    if is_zt:
        w += _RANK_W["limit_up"]
        seal = _num(_yi(rec.get("seal_amount")))
        if seal is None or seal < 0.5:
            w += _RANK_W["seal_small"]
    if int(_num(rec.get("open_count")) or 0) > 2:
        w += _RANK_W["open_gt2"]
    turn = _num(rec.get("turnover_rate"))
    if turn is not None and (turn < 5 or turn > 20):
        w += _RANK_W["turn_bad"]
    if "lhb" in pools:
        w += _RANK_W["lhb"]
    hr = _num(rec.get("hot_rank"))
    if hr is not None and 40 <= hr <= 100:
        w += _RANK_W["hot_mid"]
    if int(_num(rec.get("zt_streak")) or 0) == 2:
        w += _RANK_W["two_board"]
    return w


def _pool_order(r: Dict[str, Any]) -> tuple:
    """候选行排序（加权分降序；同分涨停优先；再走稳定复现序；定档仍按 SKILL.md）。"""
    return (-_rank_score(r),
            0 if r.get("limit_up") else 1,
            _LEAD_TIER.get(r.get("lead_type"), 2),
            abs(2 - int(r.get("zt_streak") or 0)),
            -(r.get("seal_yi") or 0.0),
            r["code"])


def _run_candidates(day: str = "", max_candidates: int = 10,
        codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """六池 → 候选全集 → 每票事实与形态（取数 + 算术；定档/排序/否决在 SKILL.md）。

    两段式（2026-12-23 用户裁定「全池紧凑行 + 按需明细」）：
      · 不传 `codes`（默认）：返回**全池紧凑事实行**（每只一行：池归属/龙头时间序/
        连板封单开板/收盘/均线结构/位置/乖离/资金 r1r5r20/买点区间+止损），
        由模型自行挑选与排序；
      · 传 `codes=[...]`：只对这些代码补**明细**（states 形态、筹码、
        盘中分钟分段与 VWAP/实时位置），供出报告的「为什么」与「现在能不能买」。

    ⚠ 本函数**不定档、不排序、不否决、不落判定库**：verdict / horizons / expect /
    summary / 资金闸 pass 全部回 `skills/market-screener/SKILL.md` 由模型判断；
    盘后回评走 `chain/judgment.extract_pending` 从**最终回答**里抽 code/verdict/expect。

    Args:
        day: 目标交易日 YYYY-MM-DD；空 = 当前数据日（盘前/盘中锚上一交易日）
        max_candidates: 明细模式可点名的代码上限（默认 10），也是「买几只」的提示
        codes: 需要明细的股票代码（6 位裸码）；空 = 只返回全池紧凑事实
    """
    day = _resolve_day(day)
    session = _session(day)
    intraday = bool(session.get("is_intraday"))
    max_n = max(1, min(int(max_candidates or 10), 10))
    want = [str(c).strip()[:6] for c in (codes or []) if str(c).strip()][:max_n]
    detail_mode = bool(want)
    unknowns: List[str] = []
    source_errors: Dict[str, str] = {}
    cache_hits: List[str] = []
    today = datetime.now().strftime("%Y-%m-%d")

    # ── 1. 市场源（串行：并发会互抢连接池，把单段耗时搅成不可复现的噪声）
    lhb_ready = _lhb_ready(day, session["hhmm"], today)
    if not lhb_ready:
        unknowns.append(f"龙虎榜未发布（{day} 17:00 后才出）：lhb 池本轮不纳入")
    screen, e_sp, hit = _fetch_screen(day, lhb_ready)
    if hit:
        cache_hits.append("screen_pool")
    limit_res, e_lim, hit = _fetch_limit(day)
    if hit:
        cache_hits.append("stock_rank")
    flow_rt, e_rt, hit = _fetch_flow_rt(intraday, day, intraday)
    if hit:
        cache_hits.append("market_flow_realtime")
    flow_daily, e_dl, hit = _fetch_flow_daily(_envi("QD_SCR_FLOW_DAYS", 5), day)
    if hit:
        cache_hits.append("market_flow_daily")
    sector: Dict[str, dict] = {}
    if not intraday:
        sector, e_sec = _fetch_sector_daily(day, _envi("QD_SCR_SECTOR_DAYS", 20))
        for k, v in (e_sec or {}).items():
            source_errors[f"sector_flow_daily[{k}]"] = v
    for key, err in (("screen_pool", e_sp), ("stock_rank", e_lim),
                     ("market_flow_realtime", e_rt), ("market_flow_daily", e_dl)):
        if err:
            source_errors[key] = err
    if e_sp:
        unknowns.append("候选宇宙未获取（screen_pool 失败）")
    if e_lim:
        unknowns.append("涨停/炸板计数未获取")
    if e_rt or e_dl:
        unknowns.append("大盘资金方向未获取")

    market = _market_view(limit_res, flow_rt, flow_daily)
    focus = _sector_focus(flow_rt, sector, intraday)

    # 两层事实（大盘→板块）：盘中用实时快照；非盘中（盘前=上一交易日盘后）用
    # 数据日收盘可复核事实。**非盘中不再留空**——留空会让模型去调 market_breadth/
    # sector_board 补，而那些工具盘前取当天池必超时（2026-12-23 实测）。
    regime: Dict[str, Any] = {}
    if intraday:
        from ....data_sources.screen_query import snapshot_latest
        _snap, e_snap = _safe("snapshot_latest", snapshot_latest)
        if e_snap:
            unknowns.append(f"盘中大盘/板块强度未获取：{e_snap}")
        elif _snap:
            regime = _intraday_regime(_snap, focus)
    else:
        regime = _offhours_regime(market, focus)

    pools = (screen or {}).get("pools") or {}
    kept = (screen or {}).get("kept") or {}
    daily_map = (screen or {}).get("daily") or {}
    zt_map = pools.get("zt") or {}
    broken_map = pools.get("broken") or {}

    # 盘中"资金为王"观察面：在六池全量大池（已随 screen_pool 落盘缓存）上按实时资金
    # 排序。仅池模式返回；明细模式不需要，跳过 cross_section（省一次全市场聚合）。
    live_watch: List[dict] = []
    watch_scored = watch_ranked = 0
    if intraday and not detail_mode:
        ranked, e_watch = _live_watch(pools, kept)
        if e_watch:
            unknowns.append(f"盘中资金前列未获取：{e_watch}")
        live_watch = ranked[:_envi("QD_SCR_LIVE_TOPN", 30)]
        watch_scored = len(ranked)
        watch_ranked = len(live_watch)

    # ── 2. 候选池（非封板 + 封板，盘中标 tradable）+ 龙头档
    # 龙头输入 = 当日「触及涨停」全表（封板 ∪ 炸板，时间取分时首次涨停）。
    touch = _touch_map(zt_map, broken_map)
    live: Dict[str, Dict[str, float]] = {}
    if intraday and touch:
        live, e_live = _live_quotes(list(touch))
        if e_live:
            source_errors["cross_section"] = e_live
            unknowns.append("盘中实时量价未获取：龙头退回按分时涨停时间认定")
        elif not live:
            unknowns.append("盘中实时量价为空（快照断档）：龙头退回按分时涨停时间认定")
    rows = _kept_rows(kept, zt_map, broken_map, include_zt=True)
    if intraday:
        for _r in rows:
            _r["tradable"] = not bool(_r.get("limit_up"))
    themes = _theme_map([r["code"] for r in rows] + list(touch), touch,
                        live=live, intraday=intraday)
    for r in rows:
        r.update(themes.get(r["code"]) or {})
    if not rows:
        unknowns.append("候选为空：六池未产出或过滤后无票（空也是结论）")

    # ── 3. 个股日线资金**事实**（r1/r5/r20）：池模式查全池，明细模式只查点名的
    flow_codes = want if detail_mode else [r["code"] for r in rows]
    flow1, e_f1, hit1 = _fetch_stock_flow_daily(flow_codes, day)
    if hit1:
        cache_hits.append(f"stock_flow_daily({hit1})")
    if e_f1:
        source_errors["stock_flow_daily"] = e_f1
    flow_of = {c: _flow_facts(flow1.get(c)) for c in flow_codes}

    valid_to = _valid_to_map(day)

    def _compact(r: dict, f: dict, full: bool = False) -> dict:
        """事实行。`full=False`（池模式）：**只留定档必需字段**——全池 100+ 行、
        观测层 8KB 一窗，字段越少 read_artifact 次数越少（2026-12-23 实测全字段
        80KB→12 次窗读）；`full=True`（明细模式）：补 ma/ret5/vol/池归属等。

        另带三个**由事实派生的布尔标记**（不是定档，把「硬否决」判据前移成一眼可查
        的位，防模型漏判——实测模型曾把 pos20=100/乖离>15% 判成可买）：
          · `high_position`：pos20>85 或 dist_ma20_pct>15
          · `flow_double_negative`：r5<0 且 r20<0
          · `flow_still_out`：r1<0
        三者任一数据缺失即 null（未获取，不猜）。
        """
        bz = _buy_zone(f)
        fl = flow_of.get(r["code"]) or _flow_facts(None)
        high = _is_high_position(f.get("pos20"), f.get("dist_ma20_pct"))
        r5, r20, r1 = fl.get("r5"), fl.get("r20"), fl.get("r1")
        dn = (None if r5 is None or r20 is None else bool(r5 < 0 and r20 < 0))
        still = (None if r1 is None else bool(r1 < 0))
        out = {
            "code": r["code"], "name": r.get("name"),
            "t3_win_rate": r.get("t3_win_rate"),
            "t3_risk": r.get("t3_risk"),
            "prev_zt_grade": r.get("prev_zt_grade"),
            "theme": r.get("theme"), "theme_kind": r.get("theme_kind"),
            "lead_type": r.get("lead_type"), "lead_role": r.get("lead_role"),
            "lead_kind": r.get("lead_kind"),
            "zt_streak": r.get("zt_streak"),
            "wave_days": r.get("wave_days"), "wave_zt": r.get("wave_zt"),
            "seal_yi": r.get("seal_yi"),
            "open_count": r.get("open_count"),
            # 热榜名次：回测显示榜两端（<40 或 >100）T+3 42.5% 是次差一档，
            # 池模式必须带上才能让 SKILL.md 的剔除规则落地（2026-12-24）。
            "hot_rank": r.get("hot_rank"),
            "pos20": f.get("pos20"), "dist_ma20_pct": f.get("dist_ma20_pct"),
            "structure": f.get("structure"),
            "flow": fl,
            "high_position": high,
            "flow_double_negative": dn,
            "flow_still_out": still,
            "buy_zone": bz["zone"], "stop": bz["stop"],
            "limit_up": bool(r.get("limit_up")), "tradable": r.get("tradable"),
        }
        if full:
            out.update({
                "pools": r.get("pools") or [],
                "leader_basis": r.get("leader_basis"),
                "theme_zt_count": r.get("theme_zt_count"),
                "lead_rank": r.get("lead_rank"), "turnover": r.get("turnover"),
                "close": f.get("close"), "ma5": f.get("ma5"), "ma10": f.get("ma10"),
                "ma20": f.get("ma20"), "ret5_pct": f.get("ret5_pct"),
                "vol_ratio": f.get("vol_ratio"),
                "live_change_pct": r.get("live_change_pct"),
                "live_fund_ratio": r.get("live_fund_ratio"),
            })
        return out

    # ── 4a. 池模式：数组化表格（列名一次 + 每行数组），按复现序截断前 N
    # 体积主因是 JSON 每行重复字段名；「数组化 + 前 QD_SCR_POOL_MAX(40) 行」把
    # 126 行 ~82KB 压到几 KB（一次观测读完，不再 read_artifact 风暴）。
    # 顺序=龙头档→|2−连板|→封单↓→代码，仅为**截断用的稳定复现序，不是买卖结论**。
    if not detail_mode:
        cap = _envi("QD_SCR_POOL_MAX", 0)   # 0 = 不截断（默认全量候选）
        ordered = sorted(rows, key=_pool_order)
        sel = ordered if cap <= 0 else ordered[:cap]
        arr: List[list] = []
        for r in sel:
            d_info = daily_map.get(r["code"])
            f = {k: v for k, v in d_info.items() if k != "ta"} \
                if isinstance(d_info, dict) else {}
            d = _compact(r, f)
            fl = d["flow"]
            arr.append([
                d["code"], d["name"], d["t3_win_rate"], d["t3_risk"], d["prev_zt_grade"],
                d["theme"], d["theme_kind"],
                d["lead_type"],
                d["lead_kind"], d["zt_streak"], d["wave_days"], d["wave_zt"],
                d["seal_yi"], d["open_count"], d["hot_rank"],
                d["pos20"], d["dist_ma20_pct"], d["structure"],
                fl.get("r1"), fl.get("r5"), fl.get("r20"), fl.get("heavy"),
                d["high_position"], d["flow_double_negative"], d["flow_still_out"],
                d["limit_up"],
            ])
        if not intraday and not sector:
            unknowns.append("板块日线资金未获取（板块资金聚焦为空）")
        return {
            "ok": True, "mode": "pool", "day": day, "next_trade_day": _next_day(day),
            "session": session, "valid_to": valid_to,
            "market": market, "sector_focus": focus, "regime": regime,
            "candidates": {"columns": list(_POOL_COLUMNS), "rows": arr},
            "live_watch": live_watch,
            "counts": {
                "universe": ((screen or {}).get("counts") or {}).get("universe"),
                "kept": ((screen or {}).get("counts") or {}).get("kept"),
                "pools": ((screen or {}).get("counts") or {}).get("pools") or {},
                "pool_rows": len(rows),
                "pool_returned": len(arr),
                "watch_scored": watch_scored,
                "watch_ranked": watch_ranked,
            },
            "unknowns": unknowns, "source_errors": source_errors,
            "cache_hits": cache_hits,
        }

    # ── 4b. 明细模式：只对点名的代码补形态/筹码/分段/实时位置
    by_code = {r["code"]: r for r in rows}
    miss = [c for c in want if c not in by_code]
    if miss:
        unknowns.append(f"以下代码不在候选池（未纳入明细）：{','.join(miss)}")
    picked = [by_code[c] for c in want if c in by_code]
    codes_p = [r["code"] for r in picked]
    # K 线：daily 缺失才回退 get_kline≤20
    missing_daily = [c for c in codes_p if c not in daily_map]
    kline = None
    if missing_daily:
        kline, e_kl, hit = _fetch_kline(missing_daily, day)
        if hit:
            cache_hits.append("get_kline")
        if e_kl:
            source_errors["get_kline"] = e_kl
            unknowns.append("候选 K 线未获取（结构/位置/买点不可算）")
    # 盘中分钟分段（段1/段2）
    seg_map: Dict[str, dict] = {}
    if intraday and codes_p:
        rt_map, e_rt2, hit = _fetch_stock_flow_rt(codes_p, day, intraday)
        if hit:
            cache_hits.append("stock_flow_realtime")
        if e_rt2:
            source_errors["stock_flow_realtime"] = e_rt2
        for c in codes_p:
            seg_map[c] = _segments(rt_map.get(c), _envi("QD_SCR_SEG_MIN", 5))
        if not any(v.get("available") for v in seg_map.values()):
            unknowns.append("分钟级资金序列未获取（段1/段2 缺失）")
    # 筹码（分布代理）：只对点名代码算
    chip_map, e_chip, _ch = _fetch_chip(codes_p, day)
    if e_chip:
        source_errors["chip_distribution"] = e_chip
    if not chip_map:
        unknowns.append("筹码分布未获取（成本/集中度缺失）")
    # 盘中 VWAP（现价与均价关系）
    vwap_map: Dict[str, dict] = {}
    if intraday and codes_p:
        vwap_map, e_vw = _vwap_intraday(codes_p, str(session.get("hhmm") or ""))
        if e_vw:
            source_errors["snap_panel"] = e_vw
        elif not vwap_map:
            unknowns.append("盘中 VWAP 未获取（快照断档）：现价与均价关系缺失")
    details: Dict[str, dict] = {}
    for r in picked:
        d_info = daily_map.get(r["code"])
        if isinstance(d_info, dict):
            f = {k: v for k, v in d_info.items() if k != "ta"}
            ta_forms = d_info.get("ta") if isinstance(d_info.get("ta"), dict) else None
        else:
            f = _facts(r["code"], kline)
            ta_forms = None
        flowd = flow1.get(r["code"]) or {}
        rec_c = chip_map.get(r["code"])
        st = _states(f, flowd, rec_c, f.get("close"), ta=ta_forms)
        if r.get("lead_rank"):
            st["theme_rank"] = f"{r['lead_rank']}/{r.get('theme_zt_count') or 0}"
        vw = vwap_map.get(r["code"])
        if vw:
            st["vwap"] = vw["vwap"]
            st["dist_vwap_pct"] = vw["dist_vwap_pct"]
            st["px_vs_vwap"] = vw["px_vs_vwap"]
        seg = seg_map.get(r["code"]) or {}
        item = _compact(r, f, full=True)
        item.update({
            "states": st,
            "chip": _chip_block(rec_c, f.get("close")),
            "seg1_yi": seg.get("seg1_yi"), "seg2_yi": seg.get("seg2_yi"),
            "rt_as_of": seg.get("as_of"),
        })
        if intraday:
            item["live"] = _live_state(item, vw or {})
        details[r["code"]] = item
    return {
        "ok": True, "mode": "detail", "day": day, "next_trade_day": _next_day(day),
        "session": session, "valid_to": valid_to,
        "details": details, "missing": miss,
        "counts": {"requested": len(want), "returned": len(details)},
        "unknowns": unknowns, "source_errors": source_errors, "cache_hits": cache_hits,
    }
