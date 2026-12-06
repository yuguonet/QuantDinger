# -*- coding: utf-8 -*-
"""Phase 1 第一步：六池取数 + 代码归一化 + 多池出现统计。

六池（全部按日线口径，经 data_sources 层取数，本文件零 SQL）：
  a 龙虎榜   cnd_dragon_tiger_list  保留买入/卖出/买卖席位数（发布时效 D 日 17:00+）
  b 热榜     cnd_hot_rank_list      前 100，保留 rank
  c 炸板池   cnd_limit_pool_list    保留 zt_time/open_count，丢 open_count>5
  d 涨停池   cnd_limit_pool_list    zt_time/seal_amount/turnover_rate/continuous_zt_days
  e 连板池   由 d 的历史 10 日派生：涨停天数 >= 8 天（滚动窗口，非连续）
  f 历史 pool   本 skill _history（JSON/Parquet）近 5 日已入选

阈值全部走 QD_SCR_* env，禁硬编码。失败语义：源故障 fail-fast 抛错，
不把「取不到」伪装成「那天没票」（与 cn_stock_ext.limit_pool 同纪律）。
"""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set

from app.utils.logger import get_logger

logger = get_logger(__name__)


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("[SCR] %s 非整数 %r，用默认 %d", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("[SCR] %s 非数值 %r，用默认 %f", name, raw, default)
        return default


def norm_code(raw: Any) -> str:
    """代码归一化为 6 位裸码：去后缀、去空格、补前导零。非 6 位数字返回空串。"""
    s = str(raw or "").strip().split(".")[0].strip()
    if not s:
        return ""
    if s.isdigit():
        return s.zfill(6) if len(s) < 6 else s[:6]
    return ""


def _prev_trading_days(end: str, n: int) -> List[str]:
    """从 end 往前取 n 个自然日字符串（交易日过滤交给下游池接口，空日返回 []）。"""
    try:
        d = datetime.strptime(str(end)[:10], "%Y-%m-%d")
    except ValueError:
        return []
    return [(d - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]


def load_lhb(day: str) -> Dict[str, Dict[str, Any]]:
    """a 龙虎榜：按日取，保留 buy/sell_amount 与 buy/sell_seat_count。

    ⚠ 发布时效：D 日榜 17:00-17:30 才出。若 day 当天榜未发布，调用方应显式
    传上一交易日；本函数不代为裁剪（与 cn_stock_ext.lhb 契约一致）。
    """
    from app.data_sources.cn_stock_ext import lhb
    rows = lhb(trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = norm_code(r.get("stock_code"))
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


def load_hot(day: str, top: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """b 热榜：前 top 名，{code: {rank, stock_name}}（rank 越小越热）。"""
    from app.data_sources.dragon_tiger_local import query_hot_rank
    n = top if top is not None else _env_int("QD_SCR_HOT_TOP", 100)
    rows = query_hot_rank(trade_date=day)
    rows = sorted(rows, key=lambda r: int(r.get("rank") or 9999))
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows[:n]:
        code = norm_code(r.get("stock_code"))
        if code:
            out[code] = {
                "rank": int(r.get("rank") or 0),
                "stock_name": str(r.get("stock_name") or ""),
            }
    return out


def load_broken(day: str) -> Dict[str, Dict[str, Any]]:
    """c 炸板池：保留 zt_time/open_count，丢 open_count > QD_SCR_BROKEN_MAX 的烂板。"""
    from app.data_sources.cn_stock_ext import limit_pool
    cap = _env_int("QD_SCR_BROKEN_MAX", 5)
    rows = limit_pool("broken_board_pool", trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = norm_code(r.get("stock_code"))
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


def load_zt(day: str) -> Dict[str, Dict[str, Any]]:
    """d 涨停池：zt_time/seal_amount/turnover_rate/continuous_zt_days/sector。

    追加波次派生（2026-12-04 v2，用户裁定口径）：wave_start/wave_days/wave_zt/
    wave_density/wave_low_price = 从**K线低位启动的首板**起统计的「N天M板」波次，
    断板密度 < QD_SCR_WAVE_MIN_DENSITY(默认50%) 的部分不并入——5天2板(40%)
    这类散板不算高度。**高度判定用 wave_zt，continuous_zt_days 只表达"连续"**
    （断一天即归零，会把高位反包股压成 1~2 板）。涨停判定口径与 load_lianban
    完全一致（close/prev_close 达该板阈值 + 容差），不新增第二套阈值；
    K 线取数失败时该批字段缺失（下游回退连续口径）。
    """
    from app.data_sources.cn_stock_ext import limit_pool
    rows = limit_pool("limit_up_pool", trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = norm_code(r.get("stock_code"))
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
        for code, rec in _zt_wave_stats(day, list(out)).items():
            out[code].update(rec)
    return out


def _zt_wave_stats(day: str, codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """从K线低位首板起统计「N天M板」波次（不按固定窗口）。

    口径（2026-12-04 用户裁定，替代废弃的固定 M5/M7/M10）：
      · 波首 = 低位启动的首板：从最近一个涨停日向回扩展窗口，只要窗口内
        涨停密度（涨停数/交易日数）仍 >= QD_SCR_WAVE_MIN_DENSITY（默认 0.5）
        就继续向前扩；跌破即停，窗口内首个涨停日即波首。
      · 断板占比过高的散板（如 5天2板 = 40% < 50%）不并入本波 ⇒ 不算高度。
      · wave_low_price = 波首前一交易日收盘（低位启动价）。
    为什么必须重算：continuous_zt_days 是**严格连续**口径，断一天即归零，
    高位分批/反包形态会被显著低估（2026-12-03 002642：连续=2，实际
    10天7板）。涨停判定复用 load_lianban 既有口径，不引入第二套阈值。
    """
    from app.data_sources.screen_query import kline_batch
    from app.agent.wheels.gbdt_tail.score import limit_up_threshold
    tol = _env_float("QD_SCR_LB_TOL", 0.2)
    min_density = _env_float("QD_SCR_WAVE_MIN_DENSITY", 0.5)
    lookback = _env_int("QD_SCR_WAVE_LOOKBACK", 60)
    try:
        bars = kline_batch(sorted(set(codes)), days=lookback, as_of=day)["codes"]
    except Exception as e:
        logger.warning("[SCR] 波次统计取数失败（回退连续口径）: %s", e)
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for code in codes:
        arr = sorted((b for b in (bars.get(code) or [])
                      if float(b.get("close") or 0) > 0),
                     key=lambda b: str(b.get("time") or ""))
        if len(arr) < 2:
            continue
        flags: List[int] = []
        for i in range(1, len(arr)):
            prev_close = float(arr[i - 1].get("close") or 0)
            close = float(arr[i].get("close") or 0)
            if prev_close <= 0 or close <= 0:
                flags.append(0)
                continue
            pct = (close - prev_close) / prev_close * 100
            flags.append(1 if pct >= limit_up_threshold(code) * 100.0 - tol else 0)
        zt_idx = [i for i, f in enumerate(flags) if f == 1]
        if not zt_idx:
            continue
        last = zt_idx[-1]
        # 从最近涨停日向回扩展：密度仍 >= 阈值才并入（低位散板被切在波外）
        lo = last
        cnt = 1
        for j in range(last - 1, -1, -1):
            new_cnt = cnt + flags[j]
            new_days = last - j + 1
            if new_cnt >= min_density * new_days:
                lo = j
                cnt = new_cnt
            else:
                break
        # 波首 = 窗口内首个涨停日（flags[k] 的涨幅实现日是 arr[k+1]，
        # 故日期取 arr[first+1]、低位启动价取波首前一日收盘 arr[first]）
        first = next(i for i in range(lo, last + 1) if flags[i] == 1)
        wave_days = last - first + 1
        wave_zt = sum(flags[first:last + 1])
        density = wave_zt / float(wave_days) if wave_days else 0.0
        out[code] = {
            "wave_start": str(arr[first + 1].get("time") or "")[:10],
            "wave_days": int(wave_days),
            "wave_zt": int(wave_zt),
            "wave_density": round(density, 2),
            "wave_valid": bool(density >= min_density),
            "wave_low_price": float(arr[first].get("close") or 0),
        }
    return out


def load_lianban(day: str, window: Optional[int] = None,
                 minimum: Optional[int] = None) -> Dict[str, int]:
    """e 连板池：最近 window 个交易日内涨停天数 >= minimum 的股票。

    口径按用户裁定「涨停天数占 80%或以上」= 滚动 10 日涨停 >= 8 天，
    容忍中间断板（与 continuous_zt_days 的严格连续口径不同）。
    涨停判定用日线 close/prev_close 涨幅达到该板涨跌停阈值（容差 env）。
    """
    from app.data_sources.screen_query import kline_batch
    from app.agent.wheels.gbdt_tail.score import board_of, limit_up_threshold

    w = window if window is not None else _env_int("QD_SCR_LB_WINDOW", 10)
    m = minimum if minimum is not None else _env_int("QD_SCR_LB_MIN", 8)
    tol = _env_float("QD_SCR_LB_TOL", 0.2)

    days = _prev_trading_days(day, w + 12)
    if not days:
        return {}
    universe: Set[str] = set()
    for d in days:
        try:
            from app.data_sources.cn_stock_ext import limit_pool
            for r in limit_pool("limit_up_pool", trade_date=d, with_remote=False):
                code = norm_code(r.get("stock_code"))
                if code:
                    universe.add(code)
        except Exception as e:
            logger.debug("[SCR] 连板池扫描日 %s 库读失败: %s", d, e)
    if not universe:
        return {}

    bars = kline_batch(universe, days=w + 12, as_of=day)["codes"]
    out: Dict[str, int] = {}
    for code, arr in bars.items():
        if len(arr) < 2:
            continue
        cnt = 0
        for i in range(1, len(arr)):
            prev_close = float(arr[i - 1].get("close") or 0)
            close = float(arr[i].get("close") or 0)
            if prev_close <= 0 or close <= 0:
                continue
            pct = (close - prev_close) / prev_close * 100
            if pct >= limit_up_threshold(code) * 100.0 - tol:
                cnt += 1
        if cnt >= m:
            out[code] = cnt
    return out


def load_history(day: str, days: Optional[int] = None) -> List[str]:
    """f 历史池：最近 N 日内已入选的股票代码（去重）。"""
    import importlib
    from app.utils.trading_calendar import prev_trading_day, trade_date_range
    history = importlib.import_module("app.agent.skills.market-screener._history")
    n = days if days is not None else _env_int("QD_SCR_HIST_DAYS", 5)
    trade_days = trade_date_range(prev_trading_day(day, n), prev_trading_day(day, 1))
    out = history.read(days=n, end_day=day, selected_only=True, trade_days=trade_days)
    codes: Set[str] = set()
    for r in out["rows"]:
        code = norm_code(r.get("stock_code"))
        if code:
            codes.add(code)
    return sorted(codes)


def _names_from_basic(codes: Set[str]) -> Dict[str, str]:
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
            return {norm_code(s): str(n or "") for s, n in cur.fetchall()}
    except Exception as e:
        logger.warning("[SCR] stock_basic_info 名称补齐失败: %s", e)
        return {}


def collect(day: str, *, with_lhb: bool = True) -> Dict[str, Any]:
    """第一步总入口：六池取数 → 代码归一化 → 统计每票在哪些池出现。

    Args:
        day: 目标交易日 YYYY-MM-DD
        with_lhb: False 时跳过龙虎榜（盘中当日榜未发布时用）

    Returns:
        {
          "day", "universe": {code: {pools:[...], pool_count, ...各池字段}},
          "pools": {lhb/hot/broken/zt/lianban/history: {code: val}},
          "missing": [...]
        }
    """
    lhb = load_lhb(day) if with_lhb else {}
    hot = load_hot(day)
    broken = load_broken(day)
    zt = load_zt(day)
    lianban = load_lianban(day)
    history = load_history(day)

    names: Dict[str, str] = {}
    for m in (lhb, broken, hot, zt):
        for code, rec in m.items():
            nm = rec.get("stock_name") if isinstance(rec, dict) else ""
            if nm:
                names[code] = str(nm)

    pool_maps = {
        "lhb": lhb, "hot": hot, "broken": broken, "zt": zt,
        "lianban": lianban, "history": {c: 1 for c in history},
    }
    universe: Dict[str, Dict[str, Any]] = {}
    for name, m in pool_maps.items():
        for code in m:
            rec = universe.setdefault(code, {"pools": [], "pool_count": 0})
            rec["pools"].append(name)
    lack = {c for c in universe if not names.get(c)}
    if lack:
        names.update({k: v for k, v in _names_from_basic(lack).items() if v})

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
        rec["stock_name"] = names.get(code, "")

    return {
        "day": day,
        "universe": universe,
        "pools": pool_maps,
        "missing": [],
    }
