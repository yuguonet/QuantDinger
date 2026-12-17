# -*- coding: utf-8 -*-
"""
Indicator tools — 单接口四模式：list / params / run / analysis。

Wraps indicator.py execution engine and safe_exec sandbox into
Agent-callable tool.
"""
from __future__ import annotations

import json
from ...log import logger
from .._provider import ToolResult
from ._analysis_utils import _truncated_codes
from typing import Any, Dict, List, Literal, Optional

# 显式依赖检查
try:
    from app.utils.db import get_db_connection
    _INDICATOR_DEPS_OK = True
    _INDICATOR_DEPS_ERROR = None
except ImportError as _e:
    _INDICATOR_DEPS_OK = False
    _INDICATOR_DEPS_ERROR = str(_e)
    logger.warning("[indicator_tools] 依赖缺失: %s — 指标功能不可用", _e)

# tushare 名: stk_factor / indicator_* （近似，非一一对应）
@_truncated_codes(limit=20)
def indicator(mode: Literal["list", "params", "run", "analysis"] = "list",
              indicator_id: Optional[int] = None,
              codes: str = "",
              stock_code: str = "",
              timeframe: Literal["1D", "1H", "4H", "1W"] = "1D",
              days: int = 60,
              user_id: int = 1,
              params: Optional[Dict[str, Any]] = None,
              include_params: bool = False) -> Dict[str, Any]:
    """指标策略四合一：mode=list 列表 / params 参数 / run 单股执行 / analysis 批量分析。

    Args:
        mode: list（默认）| params | run | analysis
        indicator_id: params/run 模式的指标 ID
        codes: analysis 模式的股票代码（逗号分隔）；run 模式可选批量
        stock_code: run 模式的单股代码
        timeframe: run 模式的 K 线周期，默认 1D（可选 1H, 4H, 1W）
        days: run 模式的 K 线天数，默认 60
        user_id: 用户 ID，默认 1
        params: run 模式的指标参数覆盖（可选）
        include_params: list 模式是否附带每项参数（默认 False）
    """
    if not _INDICATOR_DEPS_OK:
        return ToolResult(success=False, error=f"指标依赖缺失: {_INDICATOR_DEPS_ERROR}")

    if mode == "list":
        return _indicator_list(user_id, include_params)
    if mode == "params":
        if indicator_id is None:
            return ToolResult(success=False, error="indicator_id 必填（mode=params）")
        return _indicator_params(indicator_id, user_id)
    if mode == "run":
        if indicator_id is None:
            return ToolResult(success=False, error="indicator_id 必填（mode=run）")
        if not stock_code and not codes:
            return ToolResult(success=False, error="stock_code 或 codes 必填（mode=run）")
        if codes and codes.strip():
            return _indicator_run_batch(indicator_id, codes, timeframe, days, user_id, params)
        return _indicator_run_single(indicator_id, stock_code, timeframe, days, user_id, params)
    if mode == "analysis":
        if not codes:
            return ToolResult(success=False, error="codes 必填（mode=analysis）")
        return _indicator_analysis(codes, user_id)
    return ToolResult(success=False, error=f"mode 无效: {mode!r}，可选 list|params|run|analysis")


# ── 内部实现 ──

def _indicator_list(user_id: int = 1, include_params: bool = False) -> Dict[str, Any]:
    """指标策略列表。"""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, user_id, is_buy, name, description, publish_to_community, "
                "pricing_type, price, createtime, updatetime "
                "FROM qd_indicator_codes "
                "WHERE user_id = %s OR publish_to_community = 1 "
                "ORDER BY id DESC",
                (user_id,),
            )
            rows = cur.fetchall() or []
            cur.close()

        indicators = []
        for r in rows:
            d = dict(r)
            for ts_field in ("createtime", "updatetime"):
                if d.get(ts_field) and hasattr(d[ts_field], "isoformat"):
                    d[ts_field] = d[ts_field].isoformat()
            if d.get("price") is not None:
                d["price"] = float(d["price"])
            indicators.append(d)

        if include_params:
            for d in indicators:
                try:
                    p = _indicator_params(int(d.get("id")), user_id)
                    d["params"] = p.get("params", [])
                except Exception as e:
                    d["params"] = []
                    d["params_error"] = str(e)

        as_of = max((d.get("updatetime") or "") for d in indicators) if indicators else None
        return {"indicators": indicators, "count": len(indicators),
                "source": "qd_indicator_codes(db)", "as_of": as_of}
    except Exception as e:
        logger.error("indicator list failed: %s", e, exc_info=True)
        return ToolResult(success=False, error=str(e))


def _indicator_params(indicator_id: int, user_id: int = 1) -> Dict[str, Any]:
    """指标参数：解析 # @param 注释，返回参数列表及默认值。"""
    from app.services.indicator_params import IndicatorParamsParser

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT code, name FROM qd_indicator_codes "
                "WHERE id = %s AND (user_id = %s OR publish_to_community = 1)",
                (indicator_id, user_id),
            )
            row = cur.fetchone()
            cur.close()

        if not row:
            return ToolResult(success=False, error=f"指标 {indicator_id} 不存在或无权限")

        code = row.get("code") or ""
        name = row.get("name") or ""
        params = IndicatorParamsParser.parse_params(code)

        return {
            "indicator_id": indicator_id,
            "indicator_name": name,
            "params": params,
            "count": len(params),
            "source": "qd_indicator_codes(db)", "as_of": None,
        }
    except Exception as e:
        logger.error("indicator params failed: %s", e, exc_info=True)
        return ToolResult(success=False, error=str(e))


def _indicator_run_single(
    indicator_id: int, stock_code: str,
    timeframe: Literal["1D", "1H", "4H", "1W"], days: int,
    user_id: int, params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """单股执行指标策略：沙箱执行 + 信号提取。"""
    import pandas as pd
    import numpy as np
    from app.services.indicator_params import IndicatorParamsParser
    from app.utils.safe_exec import build_safe_builtins, safe_exec_with_validation
    from app.services.kline import KlineService

    days = min(max(days, 10), 500)

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT code, name FROM qd_indicator_codes "
                "WHERE id = %s AND (user_id = %s OR publish_to_community = 1)",
                (indicator_id, user_id),
            )
            row = cur.fetchone()
            cur.close()
        if not row:
            return ToolResult(success=False, error=f"指标 {indicator_id} 不存在或无权限")
        indicator_code = row.get("code") or ""
        indicator_name = row.get("name") or f"Indicator #{indicator_id}"
    except Exception as e:
        return ToolResult(success=False, error=f"加载指标失败: {e}")

    if not indicator_code.strip():
        return ToolResult(success=False, error="指标代码为空")

    try:
        kline_svc = KlineService()
        klines = kline_svc.get_kline(market="CNStock", symbol=stock_code, timeframe=timeframe, limit=days)
        if not klines or len(klines) < 10:
            return ToolResult(success=False, error=f"{stock_code} K线数据不足（{len(klines) if klines else 0}条）")
    except Exception as e:
        return ToolResult(success=False, error=f"获取K线失败: {e}")

    df = pd.DataFrame(klines)
    for col in ("open", "high", "low", "close", "volume"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        else:
            df[col] = 0.0

    declared_params = IndicatorParamsParser.parse_params(indicator_code)
    merged_params = IndicatorParamsParser.merge_params(declared_params, params or {})

    exec_env = {
        "df": df.copy(), "pd": pd, "np": np,
        "params": merged_params, "output": None,
    }
    exec_env["__builtins__"] = build_safe_builtins()

    exec_result = safe_exec_with_validation(
        code=indicator_code, exec_globals=exec_env,
        exec_locals=exec_env, timeout=30,
    )

    if not exec_result.get("success"):
        return ToolResult(
            success=False,
            error=f"指标执行失败: {exec_result.get('error', '未知错误')}",
            metadata={"indicator_name": indicator_name})

    executed_df = exec_env.get("df", df)
    output = exec_env.get("output") or {}

    has_buy = has_sell = False
    buy_price = sell_price = None
    current_price = float(executed_df["close"].iloc[-1]) if len(executed_df) > 0 else None
    total_bars = len(executed_df)

    last5_buy = [False] * 5
    last5_sell = [False] * 5
    last5_close = []

    if "buy" in executed_df.columns:
        buy_series = executed_df["buy"].astype(bool)
        if buy_series.any():
            has_buy = True
            last_buy_idx = buy_series[buy_series].index[-1]
            try:
                buy_price = float(executed_df.loc[last_buy_idx, "close"])
            except Exception:
                pass
        for i in range(min(5, total_bars)):
            bar_idx = total_bars - 1 - i
            if bar_idx >= 0:
                last5_buy[i] = bool(buy_series.iloc[bar_idx])

    if "sell" in executed_df.columns:
        sell_series = executed_df["sell"].astype(bool)
        if sell_series.any():
            has_sell = True
            last_sell_idx = sell_series[sell_series].index[-1]
            try:
                sell_price = float(executed_df.loc[last_sell_idx, "close"])
            except Exception:
                pass
        for i in range(min(5, total_bars)):
            bar_idx = total_bars - 1 - i
            if bar_idx >= 0:
                last5_sell[i] = bool(sell_series.iloc[bar_idx])

    for i in range(min(5, total_bars)):
        bar_idx = total_bars - 1 - i
        if bar_idx >= 0:
            last5_close.append(float(executed_df["close"].iloc[bar_idx]))

    plots_summary = []
    for p in output.get("plots", []):
        plot_data = p.get("data", [])
        recent = plot_data[-10:] if len(plot_data) > 10 else plot_data
        plots_summary.append({
            "name": p.get("name", ""), "color": p.get("color", ""),
            "overlay": p.get("overlay", True),
            "recent_values": [round(v, 4) if isinstance(v, (int, float)) else v for v in recent],
        })

    signals_summary = []
    for s in output.get("signals", []):
        sig_data = s.get("data", [])
        non_null = [(i, v) for i, v in enumerate(sig_data[-20:]) if v is not None]
        signals_summary.append({
            "type": s.get("type", ""),
            "recent_signals": non_null[-5:] if non_null else [],
        })

    if has_buy and not has_sell:
        signal_status = "买入信号"
    elif has_sell and not has_buy:
        signal_status = "卖出信号"
    elif has_buy and has_sell:
        signal_status = "买卖信号均有（需判断先后）"
    else:
        signal_status = "无信号"

    return {
        "success": True, "stock_code": stock_code,
        "indicator_id": indicator_id, "indicator_name": indicator_name,
        "current_price": current_price,
        "has_buy": has_buy, "has_sell": has_sell,
        "buy_price": buy_price, "sell_price": sell_price,
        "signal_status": signal_status,
        "plots": plots_summary, "signals": signals_summary,
        "data_points": len(executed_df),
        "last5_buy": last5_buy, "last5_sell": last5_sell, "last5_close": last5_close,
        "source": "kline_service",
        "as_of": (klines[-1].get("date") or klines[-1].get("time")) if klines else None,
        "trade_date": (klines[-1].get("date") or klines[-1].get("time")) if klines else None,
    }


def _indicator_run_batch(
    indicator_id: int, codes: str,
    timeframe: Literal["1D", "1H", "4H", "1W"], days: int,
    user_id: int, params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """批量执行指标策略。"""
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    data: Dict[str, Any] = {}
    for c in code_list:
        try:
            data[c] = _indicator_run_single(
                indicator_id, c, timeframe, days, user_id, params)
        except Exception as e:
            # 单票失败占位：**不给 score/direction**（否则模型会把伪 50 分当中性结论）
            data[c] = {"status": "error", "error": str(e)}
    out: Dict[str, Any] = {"count": len(data), "data": data}
    if len(code_list) == 1:
        out["report"] = data[code_list[0]]
    return out


def _indicator_analysis(codes: str, user_id: int = 1) -> dict:
    """批量分析：对多只股票执行用户指标，返回买卖评分。"""
    indicators = _list_user_indicators(user_id)
    if not indicators:
        return _neutral("无用户指标", "用户未创建或购买任何指标策略")

    evaluated = []
    for ind in indicators[:5]:
        result = _evaluate_indicator(ind["id"], codes, user_id)
        if result:
            evaluated.append(result)

    if not evaluated:
        return _neutral("指标执行无结果", f"共 {len(indicators)} 个指标，执行均未产生有效信号")

    active_buy = [ev for ev in evaluated if ev["has_recent_buy"]]
    active_sell = [ev for ev in evaluated if ev["has_recent_sell"]]
    no_signal = [ev for ev in evaluated if not ev["has_recent_buy"] and not ev["has_recent_sell"]]

    if not active_buy and not active_sell:
        return {
            "score": 50, "direction": "neutral", "confidence": 0.3,
            "signal": "无近期信号",
            "factors": _build_no_signal_factors(evaluated),
            "analysis": f"共 {len(evaluated)} 个指标，最近5天均无买卖信号",
            "status": "ok",
            "source": "indicator_sandbox(backtest)", "as_of": None,
            "output_data": {"evaluated": evaluated},
        }

    factors = []
    score_delta = 0.0
    total_weight = 0.0

    for ev in active_buy:
        score, conf, label = _calc_signal_score(ev, "buy")
        decay = ev.get("decay", 1.0)
        decay_reason = ev.get("decay_reason", "")
        score *= decay
        conf *= decay
        if decay_reason:
            label += f" [{decay_reason}]"
        score_delta += (score - 50.0) * conf
        total_weight += conf
        factors.append({
            "name": f"{ev['name']}:买入", "value": label,
            "score": int(score), "direction": "bullish",
            "confidence": round(conf, 2),
        })

    for ev in active_sell:
        score, conf, label = _calc_signal_score(ev, "sell")
        decay = ev.get("decay", 1.0)
        decay_reason = ev.get("decay_reason", "")
        score *= decay
        conf *= decay
        if decay_reason:
            label += f" [{decay_reason}]"
        score_delta -= (score - 50.0) * conf
        total_weight += conf
        factors.append({
            "name": f"{ev['name']}:卖出", "value": label,
            "score": int(100 - score), "direction": "bearish",
            "confidence": round(conf, 2),
        })

    if total_weight > 0:
        final_score = max(0, min(100, 50.0 + score_delta / total_weight))
    else:
        final_score = 50

    if active_buy and not active_sell:
        direction = "bullish"
    elif active_sell and not active_buy:
        direction = "bearish"
    elif len(active_buy) > len(active_sell):
        direction = "bullish"
    elif len(active_sell) > len(active_buy):
        direction = "bearish"
    else:
        direction = "neutral"

    avg_win_rate = _avg_win_rate(evaluated)
    signal_count = len(active_buy) + len(active_sell)
    confidence = min(1.0, max(0.3, avg_win_rate * 0.7 + (signal_count / 5) * 0.3))
    signal = _build_signal_summary(active_buy, active_sell)

    for ev in no_signal:
        factors.append({
            "name": f"{ev['name']}:无信号", "value": "观望",
            "score": 50, "direction": "neutral",
        })

    decayed = [e for e in active_buy + active_sell if e.get("decay", 1.0) < 1.0]
    decay_info = f"，{len(decayed)}个信号有衰减" if decayed else ""

    dir_map = {"bullish": "看多", "bearish": "看空", "neutral": "中性"}
    md = f"指标分析 {final_score:.0f}分 {dir_map.get(direction, direction)}"
    if factors:
        md += "\n" + " ".join(f"{f['name']}:{f['score']}" for f in factors[:4])
    signals = signal.split(" | ") if signal and signal != "无近期信号" else []
    if signals:
        md += "\n" + " ".join(signals[:3])
    md += f"\n买{len(active_buy)} 卖{len(active_sell)} 胜率{avg_win_rate:.0%}"

    return {
        "score": round(final_score), "direction": direction,
        "confidence": round(confidence, 2), "signal": signal,
        "factors": factors, "analysis": md, "status": "ok",
        "source": "indicator_sandbox(backtest)", "as_of": None,
        "output_data": {
            "indicators_total": len(indicators),
            "evaluated": len(evaluated),
            "active_buy": [e["name"] for e in active_buy],
            "active_sell": [e["name"] for e in active_sell],
            "no_signal": [e["name"] for e in no_signal],
        },
    }


# ── 辅助函数 ──

def _evaluate_indicator(indicator_id: int, codes: str, user_id: int) -> Optional[Dict[str, Any]]:
    """对单个指标执行沙箱分析 + 回测。"""
    from app.services.indicator_analyzer import analyze_indicator
    market = "CNStock"

    result = analyze_indicator(
        indicator_id=indicator_id, user_id=user_id,
        symbol=codes, market=market, timeframe="1D", bars=300,
    )

    if not result.get("success"):
        logger.warning("[Indicator] 指标 %d 失败: %s", indicator_id, result.get("error"))
        return None

    signal_stats = result.get("behavioral_stats", {})
    backtest = result.get("backtest_preview", {})

    _codes = [c.strip() for c in str(codes or "").split(",") if c.strip()]
    sig = _indicator_run_single(
        indicator_id=indicator_id,
        stock_code=_codes[0] if _codes else "",
        timeframe="1D", days=10, user_id=user_id, params=None,
    )

    if not sig.get("success"):
        return None

    last5_buy = sig.get("last5_buy", [False] * 5)
    last5_sell = sig.get("last5_sell", [False] * 5)
    last5_close = sig.get("last5_close", [])
    current_price = sig.get("current_price")

    has_today_buy = last5_buy[0] if last5_buy else False
    has_today_sell = last5_sell[0] if last5_sell else False

    recent_buy_day = -1
    recent_sell_day = -1
    for i in range(5):
        if last5_buy[i]:
            recent_buy_day = i
            break
    for i in range(5):
        if last5_sell[i]:
            recent_sell_day = i
            break

    has_recent_buy = recent_buy_day >= 0
    has_recent_sell = recent_sell_day >= 0
    has_conflict = has_recent_buy and has_recent_sell

    signal_price = sig.get("buy_price") if has_recent_buy else sig.get("sell_price")
    price_deviation = 0.0
    if signal_price and current_price and signal_price > 0:
        price_deviation = abs(current_price - signal_price) / signal_price

    decay = 1.0
    decay_reason = ""

    if has_conflict:
        decay *= 0.5
        decay_reason = "买卖信号冲突"
    elif has_recent_buy and not has_today_buy:
        decay *= _bar_decay(recent_buy_day)
        decay_reason = f"买入信号{recent_buy_day}天前"
    elif has_recent_sell and not has_today_sell:
        decay *= _bar_decay(recent_sell_day)
        decay_reason = f"卖出信号{recent_sell_day}天前"

    if price_deviation > 0.10:
        decay *= 0.6
        decay_reason += f" 价格偏离{price_deviation:.0%}"
    elif price_deviation > 0.05:
        decay *= 0.8
        decay_reason += f" 价格偏离{price_deviation:.0%}"

    win_rate = backtest.get("win_rate", 0)
    total_return = backtest.get("total_return_pct", 0)
    trades = backtest.get("trades", 0)
    profit_factor = backtest.get("profit_factor", 0)

    return {
        "indicator_id": indicator_id,
        "name": result.get("name", f"指标{indicator_id}"),
        "has_today_buy": has_today_buy, "has_today_sell": has_today_sell,
        "has_recent_buy": has_recent_buy, "has_recent_sell": has_recent_sell,
        "has_conflict": has_conflict,
        "recent_buy_day": recent_buy_day, "recent_sell_day": recent_sell_day,
        "price_deviation": round(price_deviation, 4),
        "decay": round(decay, 2), "decay_reason": decay_reason.strip(),
        "buy_price": sig.get("buy_price"), "sell_price": sig.get("sell_price"),
        "current_price": current_price,
        "win_rate": win_rate, "total_return": total_return,
        "trades": trades, "profit_factor": profit_factor,
        "buy_count": signal_stats.get("buy_count", 0),
        "sell_count": signal_stats.get("sell_count", 0),
        "avg_hold_bars": signal_stats.get("avg_hold_bars", 0),
    }


def _bar_decay(days_ago: int) -> float:
    return max(0.70, 1.0 - days_ago * 0.05)


def _calc_signal_score(ev: Dict[str, Any], signal_type: str) -> tuple:
    win_rate = ev.get("win_rate", 0)
    total_return = ev.get("total_return", 0)
    trades = ev.get("trades", 0)
    profit_factor = ev.get("profit_factor", 0)

    base_score = 60
    if trades >= 5:
        if win_rate >= 0.7:
            confidence = 0.9; base_score = 80
        elif win_rate >= 0.6:
            confidence = 0.75; base_score = 70
        elif win_rate >= 0.5:
            confidence = 0.6; base_score = 65
        elif win_rate >= 0.4:
            confidence = 0.45; base_score = 55
        else:
            confidence = 0.3; base_score = 45
    elif trades >= 2:
        confidence = max(0.3, win_rate * 0.6); base_score = 55
    else:
        confidence = 0.3; base_score = 50

    if total_return > 20:
        base_score = min(100, base_score + 10)
    elif total_return > 10:
        base_score = min(100, base_score + 5)
    elif total_return < -10:
        base_score = max(0, base_score - 10)

    if profit_factor >= 2.0:
        confidence = min(1.0, confidence + 0.1)
    elif profit_factor >= 1.5:
        confidence = min(1.0, confidence + 0.05)

    price = ev.get("buy_price") if signal_type == "buy" else ev.get("sell_price")
    price_str = f"价格{price:.2f}" if price else ""
    label = f"胜率{win_rate:.0%} 收益{total_return:+.1f}% {trades}笔 {price_str}"
    return base_score, confidence, label


def _avg_win_rate(evaluated: List[Dict]) -> float:
    rates = [e["win_rate"] for e in evaluated if e.get("trades", 0) >= 2]
    return sum(rates) / len(rates) if rates else 0.0


def _neutral(signal: str, analysis: str) -> Dict[str, Any]:
    return {
        "score": 50, "direction": "neutral", "confidence": 0.3,
        "signal": signal, "factors": [], "analysis": analysis, "status": "ok",
        "source": "indicator_sandbox(backtest)", "as_of": None,
    }


def _build_no_signal_factors(evaluated: List[Dict]) -> List[Dict]:
    factors = []
    for ev in evaluated:
        win_rate = ev.get("win_rate", 0)
        trades = ev.get("trades", 0)
        value = f"历史胜率{win_rate:.0%}({trades}笔)" if trades >= 2 else "无近期信号"
        factors.append({
            "name": f"{ev['name']}:观望", "value": value,
            "score": 50, "direction": "neutral",
        })
    return factors


def _build_signal_summary(active_buy: List[Dict], active_sell: List[Dict]) -> str:
    parts = []
    if active_buy:
        names = [e["name"] for e in active_buy[:3]]
        parts.append(f"买入:{','.join(names)}")
    if active_sell:
        names = [e["name"] for e in active_sell[:3]]
        parts.append(f"卖出:{','.join(names)}")
    return " | ".join(parts) if parts else "无信号"


def _list_user_indicators(user_id: int = 1) -> List[Dict[str, Any]]:
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, name, description FROM qd_indicator_codes "
                "WHERE user_id = %s AND (review_status = 'approved' OR review_status IS NULL) "
                "ORDER BY id DESC",
                (user_id,),
            )
            rows = cur.fetchall() or []
            cur.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning("[Indicator] 加载指标列表失败: %s", e)
        return []
