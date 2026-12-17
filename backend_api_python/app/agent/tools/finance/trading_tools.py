# -*- coding: utf-8 -*-
"""
Trading tools — 单接口五模式：list / detail / start / stop / trades。

Wraps TradingExecutor and StrategyService into Agent-callable tool.
依赖：app.services.strategy, app.TradingExecutor
"""
from __future__ import annotations

from ...log import logger
from .._provider import ToolResult
from typing import Any, Dict, Literal

# 显式依赖检查
try:
    from app.services.strategy import StrategyService
    _TRADING_DEPS_OK = True
    _TRADING_DEPS_ERROR = None
except ImportError as _e:
    _TRADING_DEPS_OK = False
    _TRADING_DEPS_ERROR = str(_e)
    logger.warning("[trading_tools] 依赖缺失: %s — 交易功能不可用", _e)

# tushare 名: strategy_*
def strategy(mode: Literal["list", "detail", "start", "stop", "trades"] = "list",
            strategy_id: int = 0,
            user_id: int = 1,
            confirm: bool = False,
            limit: int = 0) -> dict:
    """策略五合一：mode=list 列表 / detail 详情 / start 启动 / stop 停止 / trades 交易记录。

    Args:
        mode: list（默认）| detail | start | stop | trades
        strategy_id: detail/start/stop/trades 模式的策略 ID
        user_id: 用户 ID，默认 1
        confirm: start 模式是否已获用户明确同意（默认 False = 只展示不执行）
        limit: trades 模式返回条数，默认 0=全量
    """
    if not _TRADING_DEPS_OK:
        return ToolResult(success=False, error=f"交易依赖缺失: {_TRADING_DEPS_ERROR}")

    if mode == "list":
        return _strategy_list(user_id)
    if mode == "detail":
        if not strategy_id:
            return ToolResult(success=False, error="strategy_id 必填（mode=detail）")
        return _strategy_detail(strategy_id, user_id)
    if mode == "start":
        if not strategy_id:
            return ToolResult(success=False, error="strategy_id 必填（mode=start）")
        return _strategy_start(strategy_id, user_id, confirm)
    if mode == "stop":
        if not strategy_id:
            return ToolResult(success=False, error="strategy_id 必填（mode=stop）")
        return _strategy_stop(strategy_id, user_id)
    if mode == "trades":
        if not strategy_id:
            return ToolResult(success=False, error="strategy_id 必填（mode=trades）")
        return _strategy_trades(strategy_id, user_id, limit)
    return ToolResult(success=False, error=f"mode 无效: {mode!r}，可选 list|detail|start|stop|trades")


# ── 内部实现 ──

def _strategy_list(user_id: int = 1) -> dict:
    try:
        svc = StrategyService()
        items = svc.list_strategies(user_id=user_id)

        strategies = []
        for s in items or []:
            strategies.append({
                "id": s.get("id"),
                "name": s.get("name", ""),
                "strategy_type": s.get("strategy_type", ""),
                "status": s.get("status", ""),
                "symbol": s.get("symbol", ""),
                "market": s.get("market", ""),
                "timeframe": s.get("timeframe", ""),
                "created_at": str(s.get("created_at", "")),
            })

        return {"strategies": strategies, "count": len(strategies), "source": "qd_strategies"}
    except Exception as e:
        logger.error("strategy list failed: %s", e, exc_info=True)
        return ToolResult(success=False, error=str(e))


def _strategy_detail(strategy_id: int, user_id: int = 1) -> dict:
    try:
        svc = StrategyService()
        st = svc.get_strategy(strategy_id, user_id=user_id)
        if not st:
            return ToolResult(success=False, error=f"策略 {strategy_id} 不存在")

        safe = dict(st)
        safe.pop("api_key", None)
        safe.pop("secret_key", None)
        safe.pop("passphrase", None)

        return {"success": True, "strategy": safe, "source": "qd_strategies"}
    except Exception as e:
        logger.error("strategy detail failed: %s", e, exc_info=True)
        return ToolResult(success=False, error=str(e))


def _strategy_start(strategy_id: int, user_id: int = 1, confirm: bool = False) -> dict:
    try:
        svc = StrategyService()
        st = svc.get_strategy(strategy_id, user_id=user_id)
        if not st:
            return {"success": False, "error": f"策略 {strategy_id} 不存在"}

        strategy_type = svc.get_strategy_type(strategy_id)
        if strategy_type == "PromptBasedStrategy":
            return {"success": False, "error": "AI 策略暂不支持直接启动，请使用指标策略"}

        if not confirm:
            logger.warning("[Trading][AUDIT] strategy start 未确认拒绝 user_id=%s strategy_id=%s name=%s",
                           user_id, strategy_id, st.get("name", ""))
            return {
                "success": False,
                "requires_confirmation": True,
                "strategy_id": strategy_id,
                "strategy_name": st.get("name", ""),
                "message": ("启动后将按指标信号自动执行买卖并**实盘成交**（真实资金动作）。"
                            "请先向用户说明风险并获得明确同意，再以 confirm=true 重新调用。"),
            }
        logger.warning("[Trading][AUDIT] strategy start 确认执行 user_id=%s strategy_id=%s name=%s",
                       user_id, strategy_id, st.get("name", ""))

        svc.update_strategy_status(strategy_id, "running", user_id=user_id)

        try:
            from app import get_trading_executor
            executor = get_trading_executor()
        except ImportError as ie:
            svc.update_strategy_status(strategy_id, "stopped", user_id=user_id)
            return {"success": False, "error": f"交易执行器不可用: {ie}"}
        success = executor.start_strategy(strategy_id)

        if not success:
            svc.update_strategy_status(strategy_id, "stopped", user_id=user_id)
            return {"success": False, "error": "策略执行器启动失败"}

        return {"success": True, "strategy_id": strategy_id,
                "strategy_name": st.get("name", ""), "message": "策略已启动"}
    except Exception as e:
        logger.error("strategy start failed: %s", e, exc_info=True)
        return {"success": False, "error": f"启动失败: {e}"}


def _strategy_stop(strategy_id: int, user_id: int = 1) -> dict:
    try:
        svc = StrategyService()
        st = svc.get_strategy(strategy_id, user_id=user_id)
        if not st:
            return {"success": False, "error": f"策略 {strategy_id} 不存在"}

        strategy_type = svc.get_strategy_type(strategy_id)
        if strategy_type == "PromptBasedStrategy":
            return {"success": False, "error": "AI 策略暂不支持"}

        logger.warning("[Trading][AUDIT] strategy stop 执行 user_id=%s strategy_id=%s name=%s",
                       user_id, strategy_id, st.get("name", ""))

        try:
            from app import get_trading_executor
            executor = get_trading_executor()
        except ImportError as ie:
            return {"success": False, "error": f"交易执行器不可用: {ie}"}
        executor.stop_strategy(strategy_id)

        svc.update_strategy_status(strategy_id, "stopped", user_id=user_id)

        return {"success": True, "strategy_id": strategy_id,
                "strategy_name": st.get("name", ""), "message": "策略已停止"}
    except Exception as e:
        logger.error("strategy stop failed: %s", e, exc_info=True)
        return {"success": False, "error": f"停止失败: {e}"}


def _strategy_trades(strategy_id: int, user_id: int = 1, limit: int = 0) -> dict:
    from app.utils.db import get_db_connection

    if limit > 0:
        limit = min(limit, 100)
    else:
        limit = 1000000

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, symbol, type, price, amount, value, commission, profit, created_at "
                "FROM qd_strategy_trades "
                "WHERE strategy_id = %s ORDER BY id DESC LIMIT %s",
                (strategy_id, limit),
            )
            rows = cur.fetchall() or []
            cur.close()

        trades = []
        for r in rows:
            d = dict(r)
            if d.get("created_at") and hasattr(d["created_at"], "isoformat"):
                d["created_at"] = d["created_at"].isoformat()
            for k in ("price", "amount", "value", "commission", "profit"):
                if d.get(k) is not None:
                    d[k] = float(d[k])
            trades.append(d)

        return {"trades": trades, "count": len(trades), "source": "qd_strategy_trades"}
    except Exception as e:
        logger.error("strategy trades failed: %s", e, exc_info=True)
        return {"trades": [], "count": 0, "error": str(e)}
