# -*- coding: utf-8 -*-
"""Phase 2 第一步：市场层面事实快照（大盘资金 / 指数日内强弱 / 板块强弱 / 涨跌停情绪）。

判断逻辑复制自已归档的 v8.5.0 market-screener
（del/market-screener_v850_abandoned_20261101/_facts.py::market_state），
取数改走现行数据层（app.market_cn + cn_stock_ext），阈值全部走 QD_SCR_MKT_* env。

关键设计点 / 易误解点：
  · mood / mood_score / intraday_bias / cautious 都是**描述性标签**，不是入场规则；
    怎么用由调用方（Phase 3 的 chain / 人）决定，本模块不砍任何候选。
  · 目标交易日用 current_data_day()（非交易日回落上一交易日）；三池按该日取数，
    否则周末/节假日会把 zt_count=0 当成情绪冰点。
  · 源失败显性化（2026-12-14 修）：涨跌停/炸板池取数失败 => 计数置 **None(未获取)** 并写入
    source_errors + pool_status，**不降级为 0**；炸板率在涨停池缺失（失败或 0）时分母不完整
    => None(未知)，绝不用 max(1,…) 算出 100% 假值。空池（真无票）与失败已可区分。
  · 进程内 memo TTL 默认 60s（QD_SCR_MKT_TTL，0=关闭），键含目标交易日故跨日不复用。
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger
from ...utils.env_helpers import _env_int as _env_int_impl, _env_float as _env_float_impl

def _env_int(name, default):
    return _env_int_impl(name, default, min_value=None, log=True)

def _env_float(name, default):
    return _env_float_impl(name, default, min_value=None, log=True)

logger = get_logger(__name__)

_MARKET_MEMO: Dict[str, Any] = {"at": 0.0, "day": "", "data": None}


def _env_str_list(name: str, default: str) -> List[str]:
    raw = (os.getenv(name, "") or "").strip()
    return [x.strip() for x in (raw or default).split(",") if x.strip()]


def _load_dt(day: str) -> Dict[str, Dict[str, Any]]:
    """跌停池：与 _pools._load_zt 同纪律（fail-fast 由调用方捕获后降级留痕）。"""
    import importlib
    from app.data_sources.cn_stock_ext import limit_pool
    _pools = importlib.import_module("app.agent.tools.finance.screen_pool")
    rows = limit_pool("limit_down_pool", trade_date=day)
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = _pools._norm_code(r.get("stock_code"))
        if code:
            out[code] = {"stock_name": str(r.get("stock_name") or "")}
    return out


def market_state(day: Optional[str] = None) -> Dict[str, Any]:
    """市场层面客观事实，按**日线 / 实时**两个口径分块返回。

    realtime 块（盘中实时滚动，收盘后=当日最终值）：当日资金净额、指数日内强弱、
        涨停/跌停/炸板计数与炸板率、板块今日强弱、mood/mood_score、intraday_bias、
        cautious —— 全部派生自实时快照/实时池。
    daily 块（日线/多日历史口径）：fund_flow_days 含近5日方向序列 direction_seq、
        末日单日净额 last_day_net_yi(亿)、近5日净额合计 net5_sum_yi(亿)。
        market_flow_summary.net_yi 是末日单日值，不是 5 日累计，故不沿用裸 net_yi
        字段名（曾致下游误读成「近5日累计」）；两者口径不同不得互替。
        历史日的当日净额以 fund_flow_day 补（kline_1m 全天定稿口径，
        realtime 块资金对历史日恒 None）。

    早盘（10:00 前）涨停/炸板计数未成熟时，realtime 块里的先行信号 = 指数相对开盘
    强弱 + 当日资金方向（同为描述性事实，非入场规则）。

    Returns:
        {"day", "realtime": {...}, "daily": {...}, "source_errors": [...]}
    """
    from app.utils.trading_calendar import current_data_day
    d = str(day or current_data_day())[:10]

    ttl = _env_float("QD_SCR_MKT_TTL", 60.0)
    memo = _MARKET_MEMO
    if ttl > 0 and memo["data"] is not None and memo["day"] == d \
            and (time.time() - memo["at"]) < ttl:
        return memo["data"]

    src_errors: List[str] = []

    # 当日判定：非当日（历史回放）时 realtime 资金/指数不可得（源无日期参数，
    # 拉的是「现在」的实时值）——显式置 None/不适用，绝不拿今天的实时值冒充历史日
    from datetime import datetime as _dt
    is_today = (d == _dt.now().strftime("%Y-%m-%d"))

    # 大盘当日资金（元口径）；失败如实记 None 并留痕，不冒充「净流出」
    net_inflow: Optional[float] = None
    if is_today:
        try:
            from app.market_cn.fund_flow_api import market_fund_flow_realtime
            mf = market_fund_flow_realtime()
            if mf.get("error"):
                src_errors.append(f"大盘资金流: {mf['error']}")
            else:
                net_inflow = float(mf.get("main_net") or 0)
        except Exception as e:
            src_errors.append(f"大盘资金流源失败: {type(e).__name__}: {e}")
            logger.warning("[SCR] 大盘资金流获取失败: %s", e)
    else:
        src_errors.append(f"大盘当日资金流: {d} 非当日，实时口径不适用（fund_flow=None）")

    # 涨停/跌停/炸板三池计数（各自独立取数）
    # ★2026-12-14 修：源失败 ≠ 确为 0。失败置 None(未获取) 并显式 source_errors，绝不降级成 0；
    #   炸板率在涨停池缺失(失败或 0)时分母不完整 => None(未知)，不再用 max(1,…) 算出 100% 假值。
    import importlib as _il
    _pools = _il.import_module("app.agent.tools.finance.screen_pool")
    zt_pool: Dict[str, Any] = {}
    dt_pool: Dict[str, Any] = {}
    broken: Dict[str, Any] = {}
    zt_ok = dt_ok = broken_ok = True
    try:
        zt_pool = _pools._load_zt(d)
    except Exception as e:
        zt_ok = False
        src_errors.append(f"涨停池取数失败: {type(e).__name__}: {e}")
        logger.warning("[SCR] 涨停池取数失败: %s", e)
    try:
        broken = _pools._load_broken(d)
    except Exception as e:
        broken_ok = False
        src_errors.append(f"炸板池取数失败: {type(e).__name__}: {e}")
        logger.warning("[SCR] 炸板池取数失败: %s", e)
    try:
        dt_pool = _load_dt(d)
    except Exception as e:
        dt_ok = False
        src_errors.append(f"跌停池取数失败: {type(e).__name__}: {e}")
        logger.warning("[SCR] 跌停池取数失败: %s", e)
    zt_count = len(zt_pool) if zt_ok else None
    dt_count = len(dt_pool) if dt_ok else None
    broken_count = len(broken) if broken_ok else None
    # 炸板率 = 炸板 / (涨停 + 炸板)：涨停缺失时（失败 or 0）分母不完整 => None，绝不产 100% 假值
    if zt_ok and broken_ok and zt_count:
        broken_rate = round(broken_count / (zt_count + broken_count) * 100, 1)
    else:
        broken_rate = None
        if zt_ok and zt_count == 0 and broken_ok and broken_count:
            src_errors.append(
                f"炸板率未计算：{d} 涨停池为 0（疑似源未产出，非真实零涨停），分母不完整")
    if zt_ok and not zt_pool:
        src_errors.append(f"涨停池 {d} 为空：源未产出或该日确无涨停")
    if dt_ok and not dt_pool:
        src_errors.append(f"跌停池 {d} 为空：源未产出或该日确无跌停")
    pool_status = {"zt": ("ok" if zt_ok else "fail"),
                   "dt": ("ok" if dt_ok else "fail"),
                   "broken": ("ok" if broken_ok else "fail")}

    # 板块强弱（行业资金流行自带 change_pct，按涨跌分桶；行序=主力净流入降序）
    strong_sectors: List[Dict] = []
    weak_sectors: List[Dict] = []
    top_n = _env_int("QD_SCR_MKT_SECTOR_TOP", 10)
    try:
        from app.market_cn.index import get_sector_fund_flow
        for s in (get_sector_fund_flow("今日") or [])[:top_n]:
            item = {"name": s.get("name"), "change_pct": s.get("change_pct"),
                    "main_net_yi": round(float(s.get("main_net") or 0) / 1e8, 2)}
            (strong_sectors if (s.get("change_pct") or 0) > 0 else weak_sectors).append(item)
    except Exception as e:
        src_errors.append(f"板块强弱源失败: {type(e).__name__}: {e}")

    # 指数日内强弱（相对开盘位置 = 日内先行信号）；仅当日有效，历史日不适用
    index_rows: List[Dict] = []
    if is_today:
        try:
            from app.market_cn.index import get_index_realtime
            for r in (get_index_realtime(_env_str_list("QD_SCR_MKT_INDEX_CODES",
                                                       "000001,399001,399006")) or []):
                try:
                    price = float(r.get("price") or 0)
                    opn = float(r.get("open") or 0)
                except (TypeError, ValueError):
                    price = opn = 0.0
                index_rows.append({
                    "code": r.get("code"), "name": r.get("name"),
                    "change_pct": r.get("change_percent"),
                    "vs_open_pct": round((price - opn) / opn * 100, 2) if price and opn else None,
                })
        except Exception as e:
            src_errors.append(f"指数日内源失败: {type(e).__name__}: {e}")
    else:
        src_errors.append(f"指数日内强弱: {d} 非当日，实时口径不适用（index_intraday=[]）")

    # 大盘资金近5日方向（看持续性，3 日连流出 ⇒ cautious）
    # ★ as_of=d（2026-12-03 补）：不带锚点时窗口相对「现在」取最近5日，历史回放会把
    #   今天视角的资金方向错配给目标日；锚到 d 后两口径才对齐。
    # 同时从同一份 history 里抽目标日当日的 daily 口径净额（kline_1m 派生、已落库）
    #   补历史日「当日大盘资金」——realtime 块的资金对历史日恒不可得，daily 块可补，
    #   两块口径不同（realtime_snapshot 盘中滚动 vs kline_1m 全天定稿），不得混用。
    fund_days: Dict[str, Any] = {}
    fund_day: Dict[str, Any] = {}
    try:
        from app.market_cn.fund_flow_api import market_flow_summary
        ms = market_flow_summary(days=5, as_of=d) or {}
        hist_net = [float(h["net_yi"]) for h in (ms.get("history") or [])
                    if h.get("net_yi") is not None]
        fund_days = {
            "direction": ms.get("direction"),
            "direction_seq": ms.get("direction_seq"),
            "last_day_net_yi": ms.get("net_yi"),
            "net5_sum_yi": round(sum(hist_net), 2) if hist_net else None,
        }
        if not is_today:
            row = next((r for r in (ms.get("history") or [])
                        if str(r.get("trade_date") or "")[:10] == d), None)
            if row:
                fund_day = {"net_yi": row.get("net_yi"),
                            "direction": row.get("direction"),
                            "source": row.get("source"),
                            "caliber": "kline_1m_daily"}
            else:
                src_errors.append(
                    f"大盘当日资金(daily口径)无 {d} 本地行（1m 未覆盖或未落库）")
    except Exception as e:
        src_errors.append(f"大盘资金多日源失败: {type(e).__name__}: {e}")

    # 描述性日内倾向：指数全在开盘下方=偏弱、全上方=偏强；否则按当日资金定温和偏向；
    # 指数与资金都不可得（历史日/源故障）⇒ 显式「未知」，不按震荡硬猜
    vs_opens = [r.get("vs_open_pct") for r in index_rows if r.get("vs_open_pct") is not None]
    if not is_today and not vs_opens:
        bias = "未知"
    elif vs_opens:
        n_all = len(vs_opens)
        if all(v < 0 for v in vs_opens):
            bias = "偏弱"
        elif all(v > 0 for v in vs_opens):
            bias = "偏强"
        elif net_inflow is not None and net_inflow < 0 and sum(1 for v in vs_opens if v < 0) >= n_all * 2 / 3:
            bias = "偏弱"
        elif net_inflow is not None and net_inflow > 0 and sum(1 for v in vs_opens if v > 0) >= n_all * 2 / 3:
            bias = "偏强"
        else:
            bias = "震荡"
    else:
        bias = "震荡" if net_inflow is not None else "未知"
    seq = fund_days.get("direction_seq") or []
    persistent_out = len(seq) >= 3 and all(s == "outflow" for s in seq[-3:])
    cautious = (bias == "偏弱") or persistent_out

    # 描述性情绪分（v850 原公式，阈值走 env）；当日资金不可得时该项计 0 基线
    mood_score = 50.0
    if net_inflow is not None:
        if net_inflow > 0:
            mood_score += min(20.0, net_inflow / 1e7)
        else:
            mood_score += max(-20.0, net_inflow / 1e7)
    if zt_count is not None and zt_count > _env_int("QD_SCR_MKT_ZT_STRONG", 30):
        mood_score += 10
    elif zt_count is not None and zt_count < _env_int("QD_SCR_MKT_ZT_WEAK", 15):
        mood_score -= 10
    if dt_count is not None and dt_count > _env_int("QD_SCR_MKT_DT_BAD", 20):
        mood_score -= 15
    if broken_rate is not None and broken_rate > _env_float("QD_SCR_MKT_BROKEN_HI", 40):
        mood_score -= 10
    elif broken_rate is not None and broken_rate < _env_float("QD_SCR_MKT_BROKEN_LO", 20):
        mood_score += 5
    mood_score = max(0, min(100, mood_score))
    mood = ("偏强" if mood_score >= 70 else
            ("中性" if mood_score >= 50 else
             ("偏弱" if mood_score >= 30 else "弱势")))

    out = {
        "day": d,
        # ── realtime 块：盘中实时滚动口径，收盘后=当日最终值 ──
        "realtime": {
            "fund_flow": net_inflow,
            "mood": mood,
            "mood_score": mood_score,
            "strong_sectors": strong_sectors,
            "weak_sectors": weak_sectors,
            "zt_count": zt_count,
            "dt_count": dt_count,
            "broken_count": broken_count,
            "broken_rate": broken_rate,
            "pool_status": pool_status,
            "index_intraday": index_rows,
            "intraday_bias": bias,
            "cautious": cautious,
        },
        # ── daily 块：日线/多日历史口径 ──
        "daily": {
            "fund_flow_days": fund_days,
            "fund_flow_day": fund_day,
        },
        "source_errors": src_errors,
    }
    if ttl > 0:
        memo.update({"at": time.time(), "day": d, "data": out})
    return out
