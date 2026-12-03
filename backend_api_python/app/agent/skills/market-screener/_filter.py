# -*- coding: utf-8 -*-
"""Phase 1 第二步：MA10/MA20 向上排列 + 换手率 >= 4%。

MA 判定（日线口径，kline_1D 分年表，经 screen_query.kline_batch 只读）：
  · 多头排列：MA10 > MA20；
  · 向上：MA10[t] > MA10[t-1] 且 MA20[t] > MA20[t-1]（斜率向上）。
换手率：
  · 优先用涨停池/炸板池自带的 turnover_rate（收盘终值，日线口径）；
  · 缺失时用 screen_query.cross_section(turnover_pct) 盘中快照补，并在
    caliber 标注 snapshot 口径（与日线混排的偏差显式可见，不静默）。
阈值走 QD_SCR_MA_FAST / QD_SCR_MA_SLOW / QD_SCR_TURNOVER_MIN env。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Set, Tuple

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


def _ma(vals: List[float], period: int) -> Optional[float]:
    if len(vals) < period:
        return None
    return sum(vals[-period:]) / period


def apply(universe: Dict[str, Dict[str, Any]], day: str) -> Dict[str, Any]:
    """第二步过滤，返回 {kept: {code: rec}, rejected: {code: reason}, meta}。

    universe 来自 _pools.collect()["universe"]。 MA 取数失败的代码进 rejected，
    不静默丢弃（宁可漏掉不能错）。
    """
    fast = _env_int("QD_SCR_MA_FAST", 10)
    slow = _env_int("QD_SCR_MA_SLOW", 20)
    min_turn = _env_float("QD_SCR_TURNOVER_MIN", 4.0)

    codes = sorted(universe)
    if not codes:
        return {"kept": {}, "rejected": {}, "meta": {"caliber": "empty", "count": 0}}

    from app.data_sources.screen_query import kline_batch
    kd = kline_batch(codes, days=slow + 12, as_of=day)
    bars_map = kd["codes"]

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

    return {
        "kept": kept,
        "rejected": rejected,
        "meta": {"caliber": caliber, "input": len(universe),
                 "kept": len(kept), "fast": fast, "slow": slow,
                 "turnover_min": min_turn, "day": day},
    }
