# -*- coding: utf-8 -*-
"""
Fund Flow Tools — 资金流向（个股/板块/大盘）。

个股分层取数（2026-12-11 扩展，全部本地零外网）：
  盘中（竞价/连续竞价/午休） → realtime_snapshot 分钟级派生（快照 60s/拍）
  盘后（当日 1m 已定稿）      → kline_1m 当日全天派生（优先，见 _fund_flow_stock_realtime）
  盘前/非交易日              → kline_1m 最近已定稿交易日
  逐笔真实主动买卖（可选）    → tape.get_fund_flow_from_ticks（仅交易时段）
口径统一是「价格方向净额」，**不是**主力/机构资金；返回值必带 source/trade_date/as_of/
stale，本地数据时间有效性由 _freshness 核验（缺失维度不猜、不编造）。
板块/大盘：远端多源（market_cn.index 已内置多源容灾）。
"""
from __future__ import annotations
from typing import Union
from .._provider import ToolResult
import json

from datetime import datetime, time as _dtime

from ...log import logger
from typing import Any, Dict, List, Literal
from ...utils.md_format import _batch_execute, _to_md
from ._analysis_utils import _truncated_codes

_STOCK_FLOW_CALIBER = "价格方向净额近似（按涨跌方向分配成交额；非真实主力/机构资金分类）"

# ── 指数级资金流真源：kline_index_fflow ──────────────────────────────────────
# 口径（source=EM fflow）：1 分钟粒度、**当日累计值**、四档拆分（super/big/mid/small），
# 主力 = 超大单 + 大单；四档净额合计 ≈ 0（互为对手盘）。
# 时效：盘中经 delay host 轮询，**实测滞后约 15 分钟**，故 stale 阈值比个股快照放宽；
#      每 5 分钟由 scheduler 全量重写当日（幂等），盘后 sync_index_fflow 定稿。
# 这是「大盘实时资金流」的唯一真源；qd_fund_flow_market 是 kline_1m 量价派生（近似）。
_INDEX_FFLOW_INDICES = (
    ("000001", "上证指数"), ("399001", "深证成指"), ("399006", "创业板指"),
    ("000300", "沪深300"), ("000016", "上证50"), ("000905", "中证500"),
    ("000852", "中证1000"), ("399005", "中小100"), ("000688", "科创50"),
)
_FFLOW_LAG_TOL_MIN = 25          # EM delay host 实测滞后 ~15 分钟 + 10 分钟余量
# caliber 用机器可读短码（与既有 price_direction_full_day/board_aggregated_intraday 同风格），
# 长描述放 caliber_note —— 下游（market_flow 等）按前缀分流，不能靠中文长句。
_FFLOW_CALIBER = "index_component_main_flow"
_FFLOW_CALIBER_NOTE = (
    "指数成分股主力净额（主力=超大单+大单，当日累计，亿元，EM fflow 口径）；"
    "四档净额合计≈0（互为对手盘）；指数成分口径≠全市场合计，"
    "与板块汇总/qd_fund_flow_market 量价近似不可互比")

# 盘中本地快照时效阈值：快照 60s/拍，落后超过 10 分钟（≈10 拍）即判不新鲜。
# 只对竞价/连续竞价判定；午休无新拍属正常，不做滞后判定（只判数据日）。
_STALE_MINUTES = 10
_TYPE_TICK_NOTE = ("逐笔主动买卖统计（真实方向），仅交易时段可用；"
                   "与量价近似口径不同，不可混算或互相印证")


# 板块资金流合法时间维度已随 get_sector_fund_flow 退役由 sector_flow_realtime/daily 承担。


def _f(v) -> float:
    """安全转 float（None/异常 → 0.0）。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _yi(v):
    """元 → 亿元（None 原样返回 None：宁缺勿假，不把缺失读成 0）。"""
    if v is None:
        return None
    try:
        return round(float(v) / 1e8, 2)
    except (TypeError, ValueError):
        return None


def _session_state(now: datetime = None) -> str:
    """当前时段：pre_open|auction|intraday|lunch|post_close|non_trading|unknown。

    与 trading_calendar 的分工：`is_in_quote_session` 回答「要不要向远端再拉一次行情」；
    本函数回答「本地数据此刻该走哪条通道、时效怎么判」。两者不可互替。
    日历不可用返回 unknown —— 调用方不猜时段，只做数据自身时间戳校验（fail-open）。
    """
    now = now or datetime.now()
    try:
        from app.utils.trading_calendar import is_trading_day, is_in_quote_session
        if not is_trading_day(now.date().isoformat()):
            return "non_trading"
        t = now.time()
        if t <= _dtime(9, 15):
            return "pre_open"
        if is_in_quote_session(now):
            return "auction" if t < _dtime(9, 30) else "intraday"
        if t >= _dtime(15, 1):
            return "post_close"
        return "lunch"
    except Exception as e:
        logger.debug("[fund_flow] 交易时段判定不可用: %s", e)
        return "unknown"


def _expected_day(now: datetime = None) -> str:
    """期望数据日：`current_data_day` 唯一口径（盘中/午休=今日，盘前/非交易日=上一交易日）。"""
    now = now or datetime.now()
    try:
        from app.utils.trading_calendar import current_data_day
        return current_data_day(now)
    except Exception:
        return now.strftime("%Y-%m-%d")


def _parse_dt(v):
    """'YYYY-MM-DD HH:MM[:SS]' → datetime；解析不了返回 None。"""
    if not v:
        return None
    s = str(v)[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _freshness(as_of, exp_day: str, state: str, now: datetime = None,
               lag_tol_min: int = _STALE_MINUTES) -> dict:
    """本地数据时间有效性核验：数据日 / 截止时刻 / 是否过期。

    规则（与用户 2026-12-11 裁定一致：宁可标 stale，不得把旧数据当实时）：
      · 竞价/连续竞价：数据日必须=期望日，且滞后 ≤ lag_tol_min；
      · 午休：只判数据日（11:30 后无新拍属正常，不按滞后判死）；
      · 盘后/盘前/非交易日：只判数据日（日频定稿无分钟时刻）。
    lag_tol_min 由调用方按源特性给：个股快照 60s/拍用 10；指数资金流 EM
    delay host 实测滞后 ~15 分钟，用 _FFLOW_LAG_TOL_MIN。
    时间戳缺失 ⇒ stale=True + reason（不静默放行）。
    """
    now = now or datetime.now()
    dt = _parse_dt(as_of)
    out: Dict[str, Any] = {"as_of": as_of, "expected_day": exp_day,
                           "stale": None, "lag_minutes": None}
    if dt is None:
        out["stale"] = True
        out["reason"] = "数据未带可解析时间戳，无法核验时效"
        return out
    data_day = dt.strftime("%Y-%m-%d")
    out["data_day"] = data_day
    if state in ("auction", "intraday"):
        lag = max(0, int((now - dt).total_seconds() // 60))
        out["lag_minutes"] = lag
        if data_day != exp_day:
            out["stale"] = True
            out["reason"] = f"数据日 {data_day} ≠ 期望 {exp_day}（本地快照可能未采集/断档）"
        elif lag > lag_tol_min:
            out["stale"] = True
            out["reason"] = f"数据截止 {dt:%H:%M}，已滞后 {lag} 分钟（阈值 {lag_tol_min}）"
        else:
            out["stale"] = False
    else:
        out["stale"] = data_day != exp_day
        if out["stale"]:
            out["reason"] = f"数据日 {data_day} ≠ 期望 {exp_day}"
    return out


def _mark_stock_flow_caliber(result: dict) -> dict:
    """Make the stock-level proxy caliber explicit alongside legacy main_net names."""
    if isinstance(result, dict) and "error" not in result:
        result["caliber"] = _STOCK_FLOW_CALIBER
        result["approx"] = True
        result["main_net_semantics"] = "价格方向近似值，不代表主力或机构账户净流入"
    return result


def _sum_recent(rows: List[Dict[str, Any]], n: int) -> Dict[str, Any]:
    """最近 n 个交易日的净额累计与「区间净额÷成交额」（%，跨票可比）。"""
    seg = [r for r in (rows or []) if isinstance(r, dict)][-n:]
    if not seg:
        return {"days": 0, "main_net": None, "net_ratio": None}
    net = sum(_f(r.get("main_net")) for r in seg)
    to = sum(_f(r.get("turnover")) for r in seg)
    return {"days": len(seg), "main_net": round(net, 2),
            "net_ratio": (round(net / to * 100, 2) if to else None)}


def _fund_flow_stock_realtime(codes: str, with_ticks: bool = False,
                              include_minutes: bool = True) -> Union[dict, ToolResult]:
    """个股资金流摘要 —— 分层取数 + 时间有效性核验（本地零外网）。

    通道选择：
      · 竞价/连续竞价/午休 → realtime_snapshot 分钟级派生（盘中唯一可得）
      · 盘后               → 当日 kline_1m 定稿优先；未落库才退回快照（final=false）
      · 盘前/非交易日       → kline_1m 最近已定稿交易日
    每只票必带 source / trade_date / as_of / stale（+stale_reason），
    时间戳缺失或数据日≠期望日一律 stale=true，不把旧数据当实时。
    分钟级 `data` 序列**默认输出**（2026-12-11 起）：结果全量落盘、上下文只读窗口，
    中间数据不再为省 token 丢弃；include_minutes=False 可退回只给摘要。
    逐笔真实主动买卖需 with_ticks=True（仅交易时段）。
    口径见日频模式（mode=daily）：比较强度用 main_pct / net_ratio，不用绝对金额。
    私有函数不注册（_ 前缀），仅供 stock_flow_realtime / stock_flow_daily 分发。
    """
    if not codes or not codes.strip():
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    # 资金流唯一出入口（fund_flow_api）：snapshot/kline_1m 派生都在其内部，
    # 工具层不再直连 tape.get_fund_flow_realtime/daily（避免绕开口径收口）。
    from app.market_cn.fund_flow_api import (
        stock_fund_flow_realtime as _rt,
        stock_fund_flow_history as _hist,
    )

    state = _session_state()
    exp_day = _expected_day()
    warnings: List[str] = []
    results: Dict[str, Any] = {}

    def _from_snapshot(code: str):
        rt = _rt(code)
        if not isinstance(rt, dict) or rt.get("error"):
            return None, None
        series = rt.get("data") or []
        as_of = series[-1].get("time") if series else None
        fresh = _freshness(as_of, exp_day, state)
        rec = {
            "code": code,
            "granularity": "minute",
            "source": rt.get("source") or "realtime_snapshot",
            "approx": True,
            "caliber": _STOCK_FLOW_CALIBER,
            "trade_date": fresh.get("data_day"),
            "as_of": as_of,
            "stale": fresh.get("stale"),
            "lag_minutes": fresh.get("lag_minutes"),
            "points": rt.get("points", len(series)),
            "total_main_net": rt.get("total_main_net"),
            "main_net_yi": _yi(rt.get("total_main_net")),
            "total_amount": rt.get("total_amount"),
            "total_amount_yi": _yi(rt.get("total_amount")),
            "main_pct": rt.get("main_pct"),
        }
        if fresh.get("reason"):
            rec["stale_reason"] = fresh["reason"]
        return rec, series

    def _from_kline_day(code: str, hist_rows: List[Dict[str, Any]], want_day: str):
        """最近定稿日；want_day 给定则要求恰为该日，否则取最新一行（空串=不限）。

        hist_rows 由调用方预取一次（days=30）复用，避免同一票重复查库/重复现算 1m。
        """
        if not hist_rows:
            return None
        row = hist_rows[-1]
        day = str(row.get("trade_date") or "")[:10]
        if want_day and day != want_day:
            return None
        rec = {
            "code": code,
            "granularity": "day",
            "source": row.get("source") or "kline_1m",
            "approx": bool(row.get("approx", True)),
            "caliber": _STOCK_FLOW_CALIBER,
            "trade_date": day,
            "as_of": day,
            "stale": day != exp_day,
            "lag_minutes": None,
            "points": 0,
            "total_main_net": row.get("main_net"),
            "main_net_yi": _yi(row.get("main_net")),
            "total_amount": row.get("turnover"),
            "total_amount_yi": _yi(row.get("turnover")),
            "main_pct": row.get("main_pct"),
        }
        if rec["stale"]:
            rec["stale_reason"] = f"定稿日 {day} ≠ 期望 {exp_day}"
        return rec

    for code in code_list:
        try:
            # 30 日历史只取一次：既供「定稿日」判定，也供近 5/20 日累计复用
            try:
                hist30 = _hist(code, days=30) or []
            except Exception as e:
                logger.debug("[fund_flow] %s 历史取数失败: %s", code, e)
                hist30 = []

            rec, series = None, None
            if state == "post_close":
                rec = _from_kline_day(code, hist30, want_day=exp_day)
                if rec is None:
                    rec, series = _from_snapshot(code)
                    if rec is not None:
                        rec["final"] = False
                        warnings.append(
                            f"{code}: 当日 kline_1m 尚未定稿，退回快照累计口径（final=false）")
            elif state in ("pre_open", "non_trading", "unknown"):
                rec = _from_kline_day(code, hist30, want_day="")
                if rec is None:
                    rec, series = _from_snapshot(code)
            else:  # auction / intraday / lunch：本地快照分钟级
                rec, series = _from_snapshot(code)

            if rec is None:
                results[code] = {"error": "本地快照与 1m 均无数据", "code": code}
                continue

            # 多日累计（近 5/20 日）——与日频模式（mode=daily）同口径
            try:
                r5, r20 = _sum_recent(hist30, 5), _sum_recent(hist30, 20)
                rec["recent_5d_main_net"] = r5["main_net"]
                rec["recent_20d_main_net"] = r20["main_net"]
                rec["recent_5d_net_ratio"] = r5["net_ratio"]
                rec["recent_20d_net_ratio"] = r20["net_ratio"]
            except Exception as e:
                logger.debug("[fund_flow] %s daily 汇总失败: %s", code, e)

            # 逐笔真实主动买卖（可选；仅交易时段；独立子结构，不并入量价近似）
            if with_ticks and state in ("auction", "intraday"):
                try:
                    from app.market_cn.tape import get_fund_flow_from_ticks as _ticks
                    tf = _ticks(code, limit=2000)
                    if isinstance(tf, dict) and not tf.get("error"):
                        rec["ticks"] = {
                            "source": "ticks",
                            "ticks_count": tf.get("ticks_count"),
                            "main_net": tf.get("main_net"),
                            "main_net_yi": _yi(tf.get("main_net")),
                            "total_buy": tf.get("total_buy"),
                            "total_sell": tf.get("total_sell"),
                            "note": _TYPE_TICK_NOTE,
                        }
                    else:
                        rec.setdefault("warnings", []).append(
                            "逐笔源不可用（非交易时段或无数据）")
                except Exception as e:
                    rec.setdefault("warnings", []).append(f"逐笔统计失败: {e}")

            # 分钟序列默认裁剪；显式要求时保留（多只时提示体量）
            if include_minutes:
                if series:
                    rec["data"] = series
                else:
                    rec["series_note"] = ("当前为日频定稿通道（kline_1m 日聚合），无分钟序列；"
                                          "分钟结构请用 _get_intraday_structure")
            if rec.get("stale"):
                warnings.append(f"{code}: {rec.get('stale_reason') or '数据不满足实时要求'}")
            results[code] = rec
        except Exception as e:
            results[code] = {"error": str(e), "code": code}

    if include_minutes and len(code_list) > 3:
        warnings.append("已输出多只票的分钟序列（全量落盘、上下文只读窗口；"
                        "若只想看摘要可 include_minutes=false）")
    return {
        "count": len(results),
        "data": results,
        "error": None,
        "mode": "minute",
        "session": state,
        "expected_day": exp_day,
        "note": "盘中=本地快照分钟级；盘后=当日 kline_1m 定稿；均为量价方向近似，"
                "非主力/机构分类。stale=true 表示数据日或滞后不满足实时要求。",
        "warnings": warnings,
    }


def _fund_flow_trend(rows: List[Dict[str, Any]]) -> dict:
    """资金趋势判定（中间结果直出）：从日频 main_net 序列算连续净流入/流出天数+方向。

    口径：取末日符号为方向，向前数连续同号天数；末日为 0 或无数据 → direction=none。
    易错点：空序列/全 0 序列要给 none 而不是 inflow（勿把无数据当净流入）。
    """
    if not rows:
        return {"direction": "none", "streak_days": 0, "as_of": ""}
    as_of = str(rows[-1].get("date", ""))
    signs = [1 if (r.get("main_net") or 0) > 0 else (-1 if (r.get("main_net") or 0) < 0 else 0)
             for r in rows]
    if signs[-1] == 0:
        return {"direction": "none", "streak_days": 0, "as_of": as_of}
    last = signs[-1]
    streak = 0
    for s in reversed(signs):
        if s != last:
            break
        streak += 1
    return {"direction": "inflow" if last > 0 else "outflow",
            "streak_days": streak, "as_of": as_of}


def _fund_flow_boards_view(src: dict) -> dict:
    """sectors/concepts 键统一为 boards（2026-09-27 归组契约）。

    破坏点：旧键不再出现（方案 §3.1 已明写）；只改键名不改行结构。
    """
    if not isinstance(src, dict):
        return src
    out = dict(src)
    for old in ("sectors", "concepts"):
        if old in out:
            out["boards"] = out.pop(old)
    return out


# 个股资金流·实时（盘中 snapshot 分钟级；盘后当日 kline_1m 定稿）
@_truncated_codes(limit=20)
def stock_flow_realtime(codes: str = "", with_ticks: bool = False,
                        include_minutes: bool = True) -> Union[dict, ToolResult]:
    """个股实时资金流：盘中=实时快照分钟级曲线（amount/series 原始序列 + 统计），
    盘后切当日 kline_1m 定稿。每票带 source/trade_date/as_of/stale，stale=true 不得当实时引用。

    Args:
        codes: 股票代码，多股逗号分隔（≤20）
        with_ticks: 附带逐笔主动买卖统计（仅交易时段有数）
        include_minutes: 默认给分钟序列（false 只给摘要）
    """
    if not codes or not codes.strip():
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})
    return _fund_flow_stock_realtime(codes, with_ticks=with_ticks,
                                     include_minutes=include_minutes)


# 个股资金流·日线（近 N 日逐日净额序列 + 统计）
@_truncated_codes(limit=20)
def stock_flow_daily(codes: str = "", days: int = 30) -> Union[dict, ToolResult]:
    """个股日线资金流：近 N 日「价格方向净额」逐日序列 + 区间摘要，带 as_of/stale。

    Args:
        codes: 股票代码，多股逗号分隔（≤20）
        days: 回溯天数（默认 30）
    """
    if not codes or not codes.strip():
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})
    return _stock_fund_flow_daily(codes, days)


def _stock_fund_flow_daily(codes: str, days: int = 30) -> Union[dict, ToolResult]:
    """个股近 N 日「价格方向净额」序列与摘要（内部 helper，不单独注册）。"""
    # days 默认 30 的依据（ 实测；论证不进 docstring：docstring 是
    # 工具契约，模型逐轮读，只该讲"干什么/怎么传/返回什么"）
    #   ① 返回头已有 recent_5d/recent_20d 摘要 ⇒ 30 天覆盖 20 天窗口；
    #   ② 实测 120 天明细 8,496 字符（占单轮输入约 29%），而模型输出只引用 4 个
    #      日期（10-14/10-15/10-20/10-21）⇒ 缩到 30 省约 6,372 字符。
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    def _one(stock_code: str) -> Union[dict, ToolResult]:
        from app.market_cn.tape import get_fund_flow_daily as _get
        try:
            return _mark_stock_flow_caliber(_get(stock_code, days=days))
        except Exception as e:
            logger.warning("get_fund_flow daily(%s) failed: %s", stock_code, e)
            return ToolResult(success=False, error=str(e))

    out = _batch_execute(_one, code_list)
    # 时效核验（2026-12-11）：日频末行必须等于期望数据日，否则显式 stale。
    # 缺失维度不猜：末日取不到 → stale=true + reason，不静默当最新。
    if isinstance(out, dict):
        exp_day = _expected_day()
        for rec in (out.get("data") or {}).values():
            if not isinstance(rec, dict) or rec.get("error"):
                continue
            rows = rec.get("data") or []
            as_of = str((rows[-1] or {}).get("date") or "")[:10] if rows else ""
            rec["as_of"] = as_of or None
            rec["expected_day"] = exp_day
            rec["stale"] = (as_of != exp_day) if as_of else True
            if rec["stale"]:
                rec["stale_reason"] = (f"末日 {as_of} ≠ 期望 {exp_day}" if as_of
                                       else "该股无日频数据")
        out["expected_day"] = exp_day
        out.setdefault("mode", "daily")
        out.setdefault("source", "kline_1m")
        out.setdefault("note", "日频逐日序列+区间摘要；approx=true 为按涨跌方向分配成交额的近似口径")
    return out


# tushare 名: moneyflow_mkt_dc
# 大盘资金流（指数成分主力净额，EM fflow 口径）
def _market_fund_flow(days: int = 0,
                          include_all_intraday: bool = False) -> Union[dict, ToolResult]:
    """大盘资金流：优先读 kline_index_fflow（EM fflow：1 分钟当日累计、四档可拆，
    主力=超大+大单，盘中滞后约 15 分钟），返回当日分时净额曲线 intraday.series
    （[HH:MM,累计净额亿]，默认沪深合计）+ 各指数最新汇总，带 as_of/lag_minutes/stale；
    不可用时降级远端板块汇总。days>0 时给沪深指数成分合计逐日序列+分位。

    Args:
        days: 0（默认）= 当日实时；正数 = 逐日历史序列（上限 60）
        include_all_intraday: 大盘实时时额外给全部指数分时（默认只给沪深合计）
    """
    if days and int(days) > 0:
        return _index_flow_daily(int(days))
    return _get_market_flow_layered(include_all_intraday=include_all_intraday)


# ── 板块行统计/截断 helper（_ 前缀私有，不注册）─────────────────────────
def _board_stats_full(rows: List[Dict[str, Any]], source_label: str,
                      top_n: int = 5) -> Dict[str, Any]:
    """基于全量板块行算标量统计（main_net 元口径）：宽度/守恒比/净额/流入流出 top。
    只产出标量+top，不返全量明细，故体积恒定小，可安全进 observe 窗口首屏。"""
    if not rows:
        return {"source": source_label, "available": False, "count": 0}
    vals: List[tuple] = []
    for r in rows:
        if isinstance(r, dict):
            vals.append((_f(r.get("main_net")), r))
    if not vals:
        return {"source": source_label, "available": False, "count": len(rows)}
    ins = [v for v, _ in vals if v > 0]
    outs = [-v for v, _ in vals if v < 0]
    in_sum, out_sum = sum(ins), sum(outs)
    ordered = sorted(vals, key=lambda x: x[0], reverse=True)

    def _row(v: float, r: Dict[str, Any]) -> Dict[str, Any]:
        return {"name": r.get("name"), "net_yi": round(v / 1e8, 2),
                "main_pct": r.get("main_pct"), "change_pct": r.get("change_pct")}

    return {
        "source": source_label, "available": True, "count": len(vals),
        "in_count": len(ins), "out_count": len(outs),
        "flat_count": len(vals) - len(ins) - len(outs),
        "in_sum_yi": round(in_sum / 1e8, 2), "out_sum_yi": round(out_sum / 1e8, 2),
        "net_sum_yi": round((in_sum - out_sum) / 1e8, 2),
        "conservation_ratio": round(in_sum / out_sum, 4) if out_sum > 0 else None,
        "breadth_in_pct": round(len(ins) / len(vals) * 100, 2),
        "top_inflow": [_row(v, r) for v, r in ordered[:top_n] if v > 0],
        "top_outflow": [_row(v, r) for v, r in ordered[::-1][:top_n] if v < 0],
    }


def _top_boards(rows: List[Dict[str, Any]], n: int = 15) -> List[Dict[str, Any]]:
    """按 main_net 降序取前 n（明细进窗口；全量见 count）。"""
    rr = [r for r in (rows or []) if isinstance(r, dict)]
    return sorted(rr, key=lambda r: _f(r.get("main_net")), reverse=True)[:n]


# 板块·实时资金流（当日累计多源 + 5m 窗口净额曲线；统计标量前置、明细 top15 压体积）
def sector_flow_realtime(board_type: Literal["industry", "concept"] = "concept",
                         windows: int = 1, with_curve: bool = True) -> Union[dict, ToolResult]:
    """板块/概念实时资金流：当日累计（新浪真实成交 + 快照近似，双源并列）
    + 5m 窗口净额曲线（board_window 逐窗聚合，净额降序 top15）。首屏 stats 给全量口径的
    净流入宽度/守恒比/净额/流入流出 top（标量，基于全量板块算）；today/curve 明细仅列 top15，
    全量板块数见 count——避免 404 板块撑爆返回体导致曲线/统计被裁。

    Args:
        board_type: industry=行业 | concept=概念
        windows: 5m 曲线回溯窗口数（默认 1=最新窗；要当日分时多传几窗）
        with_curve: 是否附 curve_5m（全市场 5m 板块窗口聚合，实测 5s+）。只要
            today/stats 的调用方（如大盘判定只读 primary 板块榜）置 False。
    """
    bt = (board_type or "concept").lower()
    if bt not in ("industry", "concept"):
        bt = "concept"
    try:
        from app.utils.trading_calendar import current_data_day
        data_day = current_data_day()
    except Exception:
        data_day = None
    day = str(data_day or "")[:10]

    sina_rows: List[Dict[str, Any]] = []
    try:
        from app.market_cn.index import get_sector_fund_flow as _get_sina
        sina_rows = _get_sina(indicator="今日", board_type=bt) or []
    except Exception as e:
        logger.warning("sector_flow_realtime 新浪源失败(%s): %s", bt, e)
    snap_rows: List[Dict[str, Any]] = []
    try:
        from app.market_cn.fund_flow_api import sector_fund_flow_realtime as _get_snap
        snap_rows = _get_snap(board_type=bt, indicator="今日") or []
    except Exception as e:
        logger.warning("sector_flow_realtime 快照源失败(%s): %s", bt, e)

    # 统计用**全量**算（标量），明细随后截 top15
    sina_stats = _board_stats_full(sina_rows, "sina")
    snap_stats = _board_stats_full(snap_rows, "realtime_snapshot")
    primary = "sina" if (bt == "industry" and sina_rows) else "realtime_snapshot"

    sources: List[Dict[str, Any]] = []
    if sina_rows:
        sources.append({"source": "sina", "caliber": "新浪旧行业分类（48 板块）",
                        "as_of": day, "count": len(sina_rows),
                        "boards": _top_boards(sina_rows, 15)})
    if snap_rows:
        sources.append({"source": "realtime_snapshot",
                        "caliber": "本地快照成分聚合（近似；盘后 1m 定稿覆盖）",
                        "as_of": day, "count": len(snap_rows),
                        "boards": _top_boards(snap_rows, 15)})

    # 5m 窗口净额曲线（board_window 逐窗聚合；每窗 top15；午休窗落空 fail-soft）
    field = "concepts" if bt == "concept" else "industry"
    curve: List[Dict[str, Any]] = []
    if with_curve:
        try:
            from app.data_sources.screen_query import board_window
            for t1, t2 in _recent_5m_windows(day, windows):
                try:
                    w = board_window(day=day, t1=t1, t2=t2, field=field)
                    curve.append({"t1": t1, "t2": t2,
                                  "boards": (w.get("boards") or [])[:15],
                                  "net_min_amt": (w.get("meta") or {}).get("min_amt")})
                except Exception as e:
                    curve.append({"t1": t1, "t2": t2, "boards": [], "error": str(e)})
        except Exception as e:
            logger.warning("sector_flow_realtime board_window 失败: %s", e)

    if not sources and not curve:
        return ToolResult(success=False,
                          error=(f"板块实时资金流不可用（sina/snapshot/board_window 均失败）；"
                                 f"board_type={bt}"),
                          metadata={"retriable": True})
    return {
        # 首屏统计（全量口径的标量，进窗口）
        "stats": {"board_type": bt, "primary": primary,
                  "sina": sina_stats, "snapshot": snap_stats,
                  "note": ("宽度/守恒比/净额/流入流出top 基于**全量**板块算（标量）；"
                           "today.boards/curve 仅列 top15 明细，全量板块数见各源 count；"
                           "sina=行业真实成交、snapshot=快照近似，两源口径不同不可直接比数值")},
        "board_type": bt, "as_of": day,
        "granularity": "今日累计（双源）+ 5m 窗口净额曲线（board_window，净额降序 top15）",
        "today": {"sources": sources, "primary": primary,
                  "caliber_note": ("今日累计：sina=新浪行业真实成交（仅行业）；"
                                   "realtime_snapshot=本地快照聚合近似；两源口径不同不可直接比数值")},
        "curve_5m": curve,
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _recent_5m_windows(day: str, windows: int) -> List[tuple]:
    """最近 windows 个 5 分钟窗口 (t1,t2)，夹在交易时段 [09:31,15:00]；午休窗会落空。"""
    from datetime import datetime as _dt
    try:
        today = _dt.now().strftime("%Y-%m-%d")
    except Exception:
        today = day
    if str(day)[:10] != today:
        total = 15 * 60
    else:
        now = _dt.now()
        total = now.hour * 60 + now.minute
    total = max(9 * 60 + 31, min(total, 15 * 60))
    n = max(1, int(windows))
    out: List[tuple] = []
    for i in range(n):
        t2 = total - 5 * i
        t1 = t2 - 5
        out.append(("%02d:%02d" % (t1 // 60, t1 % 60), "%02d:%02d" % (t2 // 60, t2 % 60)))
    out.reverse()
    return out


# 板块·日线资金流（qd_fund_flow_sector / kline_1m 定稿；唯一 owner）
def sector_flow_daily(board_type: Literal["industry", "concept"] = "industry",
                      days: int = 20) -> Union[dict, ToolResult]:
    """板块/概念日线资金流：近 N 日逐日净额曲线 + 3/5/10/20 日累计与连续净流入天数
    （qd_fund_flow_sector / kline_1m 盘后定稿）。

    Args:
        board_type: industry=行业 | concept=概念
        days: 回溯交易日数（1~20，默认 20）
    """
    bt = (board_type or "industry").lower()
    if bt not in ("industry", "concept"):
        bt = "industry"
    from .sector_analysis_tools import _sector_history
    return _sector_history(board_type=bt, days=days)


def _index_flow_rows(days: int = 1) -> Dict[str, List[Dict[str, Any]]]:
    """读各指数资金流分钟序列（kline_index_fflow；本地优先，断档才远端兜底）。

    走 `cn_stock_ext.index_fflow` 契约（hub.index_fflow 即转调此实现），
    不直连表、不另造读取实现。内部已有新鲜度闸门与远端 300s 熔断。
    """
    from app.data_sources.cn_stock_ext import index_fflow as _hub
    out: Dict[str, List[Dict[str, Any]]] = {}
    for code, _name in _INDEX_FFLOW_INDICES:
        try:
            rows = _hub(code=code, days=days) or []
        except Exception as e:
            logger.debug("[fund_flow] index_fflow(%s) 读取失败: %s", code, e)
            rows = []
        if rows:
            out[code] = rows
    return out


def _index_flow_intraday(rows_by: Dict[str, List[Dict[str, Any]]],
                         include_all: bool = False) -> Dict[str, Any]:
    """当日分时净额曲线（默认沪深合计；include_all=True 时附全部指数）。

    只消费已经取到的当日行（_index_flow_rows(days=1)），不额外查库。
    输出用 [HH:MM, 累计净额(亿元)] 数组而非对象数组，省上下文；全量原文由
    observe 落盘，LLM 侧只读窗口。
    """
    def _series(rows: List[Dict[str, Any]]) -> List[List[Any]]:
        out = []
        for r in rows:
            t = str(r.get("time") or "")
            if len(t) >= 16:
                out.append([t[11:16], _yi(r.get("main_net"))])
        return out

    sh = rows_by.get("000001") or []
    sz = rows_by.get("399001") or []
    sh_sz: List[List[Any]] = []
    if sh and sz:
        sz_map = {str(r.get("time") or "")[11:16]: r.get("main_net") for r in sz}
        for r in sh:
            hm = str(r.get("time") or "")[11:16]
            if hm in sz_map and sz_map[hm] is not None:
                sh_sz.append([hm, _yi(float(r.get("main_net") or 0)
                                      + float(sz_map[hm] or 0))])
    out: Dict[str, Any] = {
        "code": "SH_SZ",
        "label": "沪深指数成分合计",
        "unit": "亿元",
        "points": len(sh_sz),
        "series": sh_sz,
        "note": "当日累计净额分时 [HH:MM, 累计净额]；EM fflow 盘中滞后约15分钟",
    }
    if include_all:
        out["by_index"] = {
            code: {"name": name, "points": len(_series(rows_by.get(code) or [])),
                   "series": _series(rows_by.get(code) or [])}
            for code, name in _INDEX_FFLOW_INDICES if rows_by.get(code)
        }
    return out


def _index_flow_realtime(include_all_intraday: bool = False) -> Union[dict, ToolResult]:
    """大盘（指数维度）实时资金流：kline_index_fflow 最新一拍 + 四档 + 沪深合计。

    这是「大盘实时资金流」的真源（EM fflow，1 分钟当日累计，四档可拆）。
    输出保留旧 market 契约关键键（main_net 元 / main_pct / in_net / out_net /
    timestamp / data），避免既有调用方（market_flow 等）断链；真实口径
    见 caliber/as_of/stale/indices。main_pct 给 None：EM fflow 不给流入/流出总额
    分母，不编造占比。
    """
    rows_by = _index_flow_rows(days=1)
    if not rows_by:
        return ToolResult(success=False, error="kline_index_fflow 无数据")
    state = _session_state()
    exp_day = _expected_day()
    indices: Dict[str, Any] = {}
    as_of = ""
    warnings: List[str] = []
    for code, name in _INDEX_FFLOW_INDICES:
        rows = rows_by.get(code) or []
        if not rows:
            warnings.append(f"{name}({code}) 该日无数据")
            continue
        last = rows[-1]
        t = str(last.get("time") or "")
        indices[code] = {
            "name": name,
            "main_net": last.get("main_net"),
            "main_net_yi": _yi(last.get("main_net")),
            "super_net_yi": _yi(last.get("super_net")),
            "big_net_yi": _yi(last.get("big_net")),
            "mid_net_yi": _yi(last.get("mid_net")),
            "small_net_yi": _yi(last.get("small_net")),
            "as_of": t,
            "bars": len(rows),
        }
        if t > as_of:
            as_of = t
    if not indices:
        return ToolResult(success=False, error="kline_index_fflow 各指数均无数据")

    fresh = _freshness(as_of, exp_day, state, lag_tol_min=_FFLOW_LAG_TOL_MIN)
    # 沪深指数成分合计（000001 与 399001 成分不重叠，可相加；非全市场口径）
    sh = (indices.get("000001") or {}).get("main_net")
    sz = (indices.get("399001") or {}).get("main_net")
    sh_sz = None
    if sh is not None and sz is not None:
        sh_sz = round(float(sh) + float(sz), 2)
    else:
        warnings.append("上证或深证成指缺失，沪深合计不可用")
    if fresh.get("stale"):
        warnings.append(f"数据时效: {fresh.get('reason')}")
    return {
        "source": "kline_index_fflow",
        "caliber": _FFLOW_CALIBER,
        "caliber_note": _FFLOW_CALIBER_NOTE,
        "timestamp": as_of,
        "as_of": as_of,
        "session": state,
        "expected_day": exp_day,
        "stale": fresh.get("stale"),
        "lag_minutes": fresh.get("lag_minutes"),
        "lag_tolerance_min": _FFLOW_LAG_TOL_MIN,
        # 兼容旧 market 契约（既有调用方直接读这几个键）
        "main_net": sh_sz,
        "main_pct": None,
        "in_net": None, "out_net": None,
        "sectors_count": None,
        "data": None,
        "sh_sz_main_net_yi": _yi(sh_sz),
        "indices": indices,
        # 当日分时净额曲线（只给今日；历史日序列用 scope="market_daily"）
        "intraday": _index_flow_intraday(rows_by, include_all_intraday),
        "note": _FFLOW_CALIBER_NOTE,
        "warnings": warnings,
    }


def _index_flow_daily(days: int = 30) -> Union[dict, ToolResult]:
    """大盘资金流按日序列：kline_index_fflow 每日末拍（=当日累计收盘值）。

    默认给「沪深指数成分合计」逐日序列 + 各指数末日摘要 + 方向序列 + 分位。
    每日拍数 < 200（正常约 240）标 suspect —— 残缺日不进方向/分位判定，
    这是 qd_fund_flow_market「写入即定稿」脏行（如 2026-12-01）在真源侧的对照。
    """
    try:
        d = int(days or 30)
    except (TypeError, ValueError):
        d = 30
    if d < 1 or d > 60:
        d = 30
    rows_by = _index_flow_rows(days=d + 5)
    if not rows_by:
        return ToolResult(success=False, error="kline_index_fflow 无数据")

    per_index: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for code, _name in _INDEX_FFLOW_INDICES:
        agg: Dict[str, Dict[str, Any]] = {}
        for r in rows_by.get(code) or []:
            day = str(r.get("time") or "")[:10]
            if not day:
                continue
            slot = agg.get(day)
            if slot is None:
                agg[day] = {"last": r, "bars": 1}
            else:
                slot["last"] = r
                slot["bars"] += 1
        if agg:
            per_index[code] = agg
    if not per_index:
        return ToolResult(success=False, error="kline_index_fflow 无按日数据")

    all_days = sorted({day for agg in per_index.values() for day in agg})[-d:]
    sh_agg = per_index.get("000001") or {}
    sz_agg = per_index.get("399001") or {}
    series: List[Dict[str, Any]] = []
    for day in all_days:
        a, b = sh_agg.get(day), sz_agg.get(day)
        if not a or not b:
            series.append({"date": day, "main_net_yi": None, "suspect": True,
                           "reason": "沪深之一缺该日数据"})
            continue
        la, lb = a["last"], b["last"]
        bars = min(int(a["bars"]), int(b["bars"]))
        # 默认参数捕获当次 la/lb，避免闭包晚绑定到循环末值（同 message_queue task 洞）
        def _sum_yi(field, _a=la, _b=lb):
            return _yi(float(_a.get(field) or 0) + float(_b.get(field) or 0))
        series.append({
            "date": day,
            "main_net_yi": _sum_yi("main_net"),
            "super_net_yi": _sum_yi("super_net"),
            "big_net_yi": _sum_yi("big_net"),
            "mid_net_yi": _sum_yi("mid_net"),
            "small_net_yi": _sum_yi("small_net"),
            "bars": bars,
            "suspect": bars < 200,
        })

    valid = [x for x in series if not x.get("suspect") and x.get("main_net_yi") is not None]
    nets = sorted(float(x["main_net_yi"]) for x in valid)

    def _q(p):
        if not nets:
            return None
        return nets[min(len(nets) - 1, max(0, int(round((len(nets) - 1) * p))))]

    percentile = None
    latest = valid[-1] if valid else None
    if latest and nets:
        rank = sum(1 for v in nets if v <= float(latest["main_net_yi"])) / len(nets)
        percentile = {"p25": _q(.25), "p50": _q(.50), "p75": _q(.75),
                      "latest": latest["main_net_yi"],
                      "latest_rank_pct": round(rank * 100, 1), "sample": len(nets)}

    # 各指数末日摘要（只给最新一天，避免 9×N 全表撑上下文）
    by_index_last_day: Dict[str, Any] = {}
    for code, name in _INDEX_FFLOW_INDICES:
        agg = per_index.get(code) or {}
        last_day = max(agg) if agg else None
        if not last_day:
            continue
        r = agg[last_day]["last"]
        by_index_last_day[code] = {
            "name": name, "date": last_day,
            "main_net_yi": _yi(r.get("main_net")),
            "super_net_yi": _yi(r.get("super_net")),
            "big_net_yi": _yi(r.get("big_net")),
            "bars": agg[last_day]["bars"],
            "suspect": agg[last_day]["bars"] < 200,
        }

    direction_seq = [
        ("inflow" if (x.get("main_net_yi") or 0) > 0 else
         ("outflow" if (x.get("main_net_yi") or 0) < 0 else "flat"))
        for x in series
    ]
    return {
        "source": "kline_index_fflow",
        "caliber": _FFLOW_CALIBER,
        "caliber_note": _FFLOW_CALIBER_NOTE,
        "scope_desc": "沪深指数成分合计（上证+深证成指，成分不重叠；非全市场）",
        "days": len(series),
        "series": series,
        "direction_seq": direction_seq,
        "percentile": percentile,
        "by_index_last_day": by_index_last_day,
        "suspect_days": [x["date"] for x in series if x.get("suspect")],
        "note": _FFLOW_CALIBER_NOTE,
    }


def _get_market_flow_layered(include_all_intraday: bool = False) -> Union[dict, ToolResult]:
    """大盘资金流分层：指数真源 → 远端板块汇总 → qd_fund_flow_market 日行。"""
    local = _index_flow_realtime(include_all_intraday=include_all_intraday)
    if isinstance(local, dict) and not local.get("error"):
        return local
    err = getattr(local, "error", "") or "kline_index_fflow 不可用"
    remote = _get_market_fund_flow()
    if isinstance(remote, dict) and not remote.get("error"):
        out = dict(remote)
        out.setdefault("caliber", "board_aggregated_intraday")
        out["fallback_chain"] = ["kline_index_fflow(failed)", remote.get("source") or "remote"]
        w = list(out.get("warnings") or [])
        w.append(f"指数真源不可用（{err}），已降级为远端板块汇总口径")
        out["warnings"] = w
        return out
    return remote


def _get_market_fund_flow() -> Union[dict, ToolResult]:
    """大盘资金流向：远端板块汇总的当日累计净额，不含主力/散户单型拆分。

    对外表述用「资金净额」，不得写「主力净流出」。
    """
    from app.market_cn.index import get_market_fund_flow_realtime as _get
    try:
        return _get()
    except Exception as e:
        logger.warning("_get_market_fund_flow failed: %s", e)
    # 远端拒连回退本地（2026-12-11 用户裁定）：东财/sina 远端被拒时本地
    # qd_fund_flow_market 表有每日定稿数据——不让整条链断在源上。交本地口径，
    # source/caliber 标注清楚（量价方向净额，与远端板块汇总不同口径），
    # 远端失败不静默吞掉（ToolResult 会让规划器看到「未获取」而非错数据）。
    try:
        from app.market_cn.fund_flow_api import market_flow_summary
        s = market_flow_summary(days=1)
        rows = list(s.get("history") or [])
        if not rows:
            return ToolResult(success=False,
                             error="大盘资金远端与本地表均无数据（本地表可能断档）")
        last = rows[-1]
        net_yi = _f(last.get("net_yi"))
        pct = _f(last.get("pct"))
        return {
            "source": "qd_fund_flow_market",
            "caliber": "price_direction_full_day",
            "timestamp": s.get("trade_date"),
            "main_net": round((net_yi or 0.0) * 1e8, 2),   # 亿 → 元，与远端信封同单位
            "main_pct": pct,
            "in_net": None, "out_net": None,
            "sectors_count": 0,
            "data": rows,
            "fallback": "远端板块汇总不可用，交本地全天量价方向口径；"
                        "与远端板块汇总不同源，不可互相印证比分位",
        }
    except Exception as e2:
        logger.warning("_get_market_fund_flow local fallback failed: %s", e2)
        return ToolResult(success=False, error=f"远端与本地均失败: {e2}")
#  移除 `get_northbound_flow`：上游（同花顺 hexin 实时接口）已不可用，
# 调用恒返回 {"error": ...}。留在工具面只会诱导模型反复试探、白烧步数与 token。
# 底层 `app.market_cn.index.get_northbound_realtime` 仍被 fear_greed_index 与
# cards/overview 依赖，故只摘除 agent 工具层的暴露，不动底层实现。
