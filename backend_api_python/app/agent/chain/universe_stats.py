# -*- coding: utf-8 -*-
"""universe_stats — 横截面分位统计（排序型追责判定的基准，2026-12-02）。

【为什么存在】
2026-12-02 回测诊断（192,512 样本零前视回测）实锤：predict_next_day 的次日**方向**
准确率 48.3%（=抛硬币，基线涨率 48.9%），但**排序能力真实存在**——T+3 Spearman
RankIC 0.162、top10% 对 bottom10% spread 387bp。方向口径（±0.3% 涨跌判定）与
模型能力错配，追责样本因此没有信息量。判定口径改为**横截面相对强弱**：
hit = 入选当日全市场 top decile（bearish = bottom decile），中位数作 partial/miss 界。

【宇宙定义】
决策日 exec_date 有 bar 且 exit 日（exec_date 之后第 hold_days 个交易日）有 bar、
entry close > 0 的**全部股票**。含次新/ST（当日真实可交易即为诚实样本）；
决策日到 exit 日之间停牌/退市的股票自然缺席（无 exit bar），不人为补。

【为什么直连市场库而不是门面 get_kline】
门面是单标的接口（每只一次往返），横截面统计约 5000 只 × 2 个日期，
走门面 = 5000 次调用。批量横截面查询是分析型查询，门面无批量接口——
与部分技能直读库同性质（专用场景，不并入门面）。

【fail-soft】
任何取数/日历失败 ⇒ 返回 None ⇒ 调用方回退绝对方向判定（旧口径），
不阻塞 resolution 落库。进程级缓存 (exec_date, hold_days, top) → stats。
"""
from __future__ import annotations

import os
from datetime import date
from typing import Dict, Optional

from . import label_spec
from ..utils.env_helpers import _warn_once as _uw

def _warn_once(tag):
    _uw(f'{date.today()}:{tag}', '[universe_stats] %s ⇒ 回退绝对方向判定（fail-soft）', tag)

logger = __import__("logging").getLogger(__name__)

_CACHE: Dict[tuple, Dict[str, float]] = {}


def _pool():
    from app.utils.db_market import get_market_db_manager
    return get_market_db_manager()._get_pool("CNStock")


def _years_tables(d0: date, d1: date) -> list:
    """两个日期涉及的年度表（跨年窗口 UNION，2026-12-02）。

    P2-5a（2026-12-15）：表名收口进 FinanceAdapter.kline_1d_tables
    （kline_1D_%d 是 A 股表名判据；pack 化时表名声明随 finance pack）。
    """
    from .adapter import domain_adapter
    _ad = domain_adapter()
    if _ad is None:
        return []
    return _ad.kline_1d_tables(d0.year, d1.year)


def _sel(years: list) -> str:
    inner = " UNION ALL ".join(
        'SELECT symbol, "time", close FROM "%s"' % t for t in years)
    return 'SELECT symbol, close FROM (%s) AS b WHERE "time"::date = %%(d)s' % inner


def _percentile(sorted_rets: list, q: float) -> float:
    n = len(sorted_rets)
    if n == 0:
        return 0.0
    i = min(n - 1, max(0, int(round(q * (n - 1)))))
    return sorted_rets[i]


def rank_top() -> float:
    """排序型判定的分位宽度 `top`（env `QD_RANK_TOP`，默认 0.10，夹在 [0.01, 1]）。

    单一真源：`rank_stats` 取分位门槛、`accuracy_baseline` 算零假设基线都读它。
    两处各写一份 env 解析 + 同样夹逼必然漂移，而 top 一变两种判定的零假设跟着变。
    """
    try:
        top = float(os.getenv("QD_RANK_TOP", "0.10"))
    except (TypeError, ValueError):
        top = 0.10
    return min(1.0, max(0.01, top))


def rank_stats(exec_date: date, hold_days: int,
               top: Optional[float] = None) -> Optional[Dict[str, float]]:
    """取 (exec_date, hold_days) 当日全市场横截面收益的分位统计。

    Args:
        exec_date: 决策日（claim 的 judgment 基准日）
        hold_days: 持有交易日数（主窗口或附加窗口）
        top: top 分位阈值（默认 QD_RANK_TOP=0.10，即 top decile）

    Returns:
        {"n": int, "p_hi": float, "p_mid": float, "p_lo": float}
        —— p_hi = 入选 top `top`分位 的收益门槛；p_mid = 中位数；p_lo = bottom 分位门槛。
        任何失败返回 None（调用方回退绝对方向判定）。
    """
    if top is None:
        top = rank_top()
    top = min(1.0, max(0.01, top))
    key = (str(exec_date), int(hold_days), round(top, 4))
    if key in _CACHE:
        return _CACHE[key]

    try:
        from app.utils.trading_calendar import nth_trading_day
        exit_date = nth_trading_day(exec_date, int(hold_days))
    except Exception as e:
        _warn_once("calendar_unavailable:%s" % e)
        return None
    if exit_date is None:
        _warn_once("calendar_none:%s" % key)
        return None

    sql = (
        "WITH entry AS (%s), exitx AS (%s) "
        "SELECT (exitx.close / entry.close - 1) AS ret "
        "FROM entry JOIN exitx ON exitx.symbol = entry.symbol "
        "WHERE entry.close > 0"
        % (_sel(_years_tables(exec_date, exit_date)).replace("%(d)s", "%(d0)s"),
           _sel(_years_tables(exec_date, exit_date)).replace("%(d)s", "%(d1)s"))
    )
    try:
        with _pool().cursor() as c:
            c.execute(sql, {"d0": exec_date, "d1": exit_date})
            rets = [float(r[0]) for r in c.fetchall() if r[0] is not None]
    except Exception as e:
        _warn_once("db_error:%s" % e)
        return None

    if len(rets) < 50:
        _warn_once("universe_too_small:%d" % len(rets))
        return None
    rets.sort()
    stats = {
        "n": len(rets),
        "p_hi": _percentile(rets, 1.0 - top),
        "p_mid": _percentile(rets, 0.5),
        "p_lo": _percentile(rets, top),
    }
    _CACHE[key] = stats
    return stats


