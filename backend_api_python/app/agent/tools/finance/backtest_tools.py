# -*- coding: utf-8 -*-
"""
Backtest tools — run backtests and query history.

Wraps BacktestService into Agent-callable tools.
依赖：app.services.strategy, app.services.backtest, app.services.strategy_snapshot
"""
from __future__ import annotations

from ...log import logger
from datetime import datetime
from typing import Any, Dict, List, Optional, Literal, Union
from ...utils.md_format import _to_md
from .._provider import ToolResult
# 显式依赖检查
try:
    from app.services.strategy import StrategyService
    from app.services.backtest import BacktestService
    from app.services.strategy_snapshot import StrategySnapshotResolver
    _BACKTEST_DEPS_OK = True
    _BACKTEST_DEPS_ERROR = None
except ImportError as _e:
    _BACKTEST_DEPS_OK = False
    _BACKTEST_DEPS_ERROR = str(_e)
    logger.warning("[backtest_tools] 依赖缺失: %s — 回测功能不可用", _e)

# Tool functions

# 绩效指标键名以 BacktestService._calculate_metrics 为准：**camelCase**，且由
# _format_result 平铺在 result **顶层**（不是嵌在 metrics/summary 下）。
# 易错： 前这里按 snake_case 取 `total_return_pct` —— 该键根本不存在，
# 取数**恒为 0**（静默失效，且因为结果没回传而没被发现）。
_METRIC_KEYS = (
    "totalReturn", "annualReturn", "maxDrawdown", "sharpeRatio",
    "winRate", "profitFactor", "totalTrades", "totalProfit", "totalCommission",
)
# 单笔交易里值得回给模型的字段（与 BacktestService 落库 qd_backtest_trades 用的同一批键）
_TRADE_KEYS = ("time", "type", "price", "amount", "profit", "reason")


def _backtest_run(
    strategy_id: int,
    stock_code: str,
    start_date: str,
    end_date: str,
    timeframe: Literal["1m", "5m", "15m", "30m", "1H", "4H", "1D", "1W"] = "1D",
    user_id: int = 1,
) -> Dict[str, Any]:
    """内部：指定策略在某股某区间的回测执行（backtest(mode="run") 的实现）。"""
    if not _BACKTEST_DEPS_OK:
        return ToolResult(success=False, error=f"回测依赖缺失: {_BACKTEST_DEPS_ERROR}")

    # 参数校验
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    except ValueError:
        return ToolResult(success=False, error="日期格式错误，请使用 YYYY-MM-DD")

    if end_dt <= start_dt:
        return ToolResult(success=False, error="结束日期必须晚于开始日期")

    days_diff = (end_dt - start_dt).days
    tf_limits = {"1m": 30, "5m": 180, "15m": 365, "30m": 365, "1H": 730, "4H": 730, "1D": 1095, "1W": 1095}
    max_days = tf_limits.get(timeframe, 1095)
    if days_diff > max_days:
        return ToolResult(success=False, error=f"{timeframe} 周期最多回测 {max_days} 天，您选择了 {days_diff} 天")

    # 获取策略
    try:
        svc = StrategyService()
        strategy = svc.get_strategy(strategy_id, user_id=user_id)
        if not strategy:
            return ToolResult(success=False, error=f"策略 {strategy_id} 不存在")
    except Exception as e:
        return ToolResult(success=False, error=f"获取策略失败: {e}")

    # 构建快照
    try:
        resolver = StrategySnapshotResolver(user_id=user_id)
        # 易错（前）：这里传的是空 override，**`stock_code` / `timeframe` 两个
        # 入参被静默忽略** —— 回测实际跑在策略自己配置的标的与周期上，与工具签名和描述
        # 承诺的不一致（"回测 600519"可能跑的是 000858）。resolve 的第二个参数就是
        # override 钩子（见 strategy_snapshot.resolve 的 override.get("symbol"/"timeframe")）。
        snapshot = resolver.resolve(strategy, {"symbol": stock_code, "timeframe": timeframe})
        snapshot["user_id"] = user_id
    except Exception as e:
        return ToolResult(success=False, error=f"构建策略快照失败: {e}")

    # 跑回测
    try:
        bt_svc = BacktestService()
        result = bt_svc.run_strategy_snapshot(snapshot, start_date=start_dt, end_date=end_dt)

        if not result:
            return ToolResult(success=False, error="回测返回空结果")
        if result.get("error"):
            # script 类策略的失败路径直接返回 {"error": ...}（无 success 键）
            return ToolResult(success=False, error=str(result["error"]))

        # 绩效指标：平铺在 result 顶层（camelCase，见 _METRIC_KEYS 注释）。
        # script 类策略的 output 键由脚本自定义，可能一个标准指标都没有 → 明确说明，
        # 免得模型以为"回测成功了但指标是空的"。
        summary = {k: result[k] for k in _METRIC_KEYS if k in result}
        if not summary:
            summary = {"note": "该策略未输出标准绩效指标（script 类策略的 output 键由脚本自定义）"}

        # 交易明细摘要：trades 可能有上千笔，只回最近 10 笔的要点字段。
        # equityCurve 是完整资金曲线——**如实返回全量**，落盘与开窗交给观测层
        # observe()（规格 §7：退役「刻意不回传」屏蔽，工具不预判调用方预算）。
        trades = result.get("trades") or []
        recent_trades = [
            {k: t[k] for k in _TRADE_KEYS if t.get(k) is not None}
            for t in trades[-10:]
        ]
        return {
            "success": True,
            "source": "backtest_service",
            "summary": summary,
            "trade_count": len(trades),
            "recent_trades": recent_trades,
            # 资金曲线如实返回全量（退役「刻意不回传」屏蔽，规格 §7）；开窗裁切归 observe()
            "equityCurve": result.get("equityCurve") or [],
        }
    except Exception as e:
        logger.error("_backtest_run failed: %s", e, exc_info=True)
        return ToolResult(success=False, error=f"回测执行失败: {e}")

def _backtest_history(
    strategy_id: int,
    user_id: int = 1,
    limit: int = 0,
    include_result: bool = False,
) -> Dict[str, Any]:
    """内部：指定策略过往回测记录（backtest(mode="history") 的实现）。"""
    if not _BACKTEST_DEPS_OK:
        return ToolResult(success=False, error=f"回测依赖缺失: {_BACKTEST_DEPS_ERROR}")

    if limit > 0:
        limit = min(limit, 50)
    else:
        limit = 1000000  # 0=全量

    try:
        bt_svc = BacktestService()
        rows = bt_svc.list_runs(
            user_id=user_id,
            strategy_id=strategy_id,
            limit=limit,
            offset=0,
        )

        runs = []
        for r in rows or []:
            d = dict(r)
            for ts_field in ("created_at", "started_at", "completed_at"):
                if d.get(ts_field) and hasattr(d[ts_field], "isoformat"):
                    d[ts_field] = d[ts_field].isoformat()
            # 绩效指标直接读行上的扁平字段：BacktestService._hydrate_run_row 已把
            # result_json 里的 totalReturn/winRate/... 抽成 total_return/win_rate/... 落在行上。
            # 易错： 前这里自己解 result 并按 `total_return_pct` 取（键不存在 ⇒ 恒 0），
            # 既失效又与行上已有的字段重复。
            if not include_result:
                # 完整 result（权益曲线等）体积大且已存库；列表场景默认不带，
                # 需要时 include_result=true（结果全量落盘、上下文只读窗口）。
                d.pop("result", None)
            runs.append(d)

        _r = {"runs": runs, "count": len(runs), "source": "backtest_service"}
        return _r
    except Exception as e:
        logger.error("_backtest_history failed: %s", e, exc_info=True)
        return ToolResult(success=False, error=str(e))


def backtest(
    mode: Literal["run", "history"] = "run",
    strategy_id: int = 0,
    stock_code: str = "",
    start_date: str = "",
    end_date: str = "",
    timeframe: Literal["1m", "5m", "15m", "30m", "1H", "4H", "1D", "1W"] = "1D",
    user_id: int = 1,
    limit: int = 0,
    include_result: bool = False,
) -> Union[Dict[str, Any], ToolResult]:
    """回测（指标/脚本策略链，BacktestService → qd_backtest_runs）：mode=run 对指定策略在某股
    某区间跑回测（胜率/盈亏比/最大回撤/交易次数/权益曲线）；mode=history 查该策略过往回测记录。
    只验证已有策略，不做策略生成、不下单。

    Args:
        mode: run=跑一次回测 | history=查历史记录
        strategy_id: 策略 ID（两模式必填）
        stock_code: 回测标的（run 必填；如 600519 或 BTC/USDT）
        start_date: 回测起始日 YYYY-MM-DD（run 必填）
        end_date: 回测结束日 YYYY-MM-DD（run 必填）
        timeframe: K 线周期（run 用），默认 1D
        user_id: 用户 ID，默认 1
        limit: history 返回条数；0（默认）=全量，正数上限 50
        include_result: history 是否附带每次完整 result（含权益曲线，体积大，落盘承载）
    """
    try:
        sid = int(strategy_id or 0)
    except (TypeError, ValueError):
        return ToolResult(success=False, error=f"strategy_id 必须是整数: {strategy_id!r}")
    if mode == "history":
        return _backtest_history(strategy_id=sid, user_id=user_id,
                                 limit=limit, include_result=include_result)
    if mode != "run":
        return ToolResult(success=False, error=f"mode 必须是 run|history: {mode!r}")
    return _backtest_run(strategy_id=sid, stock_code=stock_code, start_date=start_date,
                         end_date=end_date, timeframe=timeframe, user_id=user_id)

