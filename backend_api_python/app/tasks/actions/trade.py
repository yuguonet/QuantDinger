# -*- coding: utf-8 -*-
"""trade.py — 交易动作（契约 G / §13.5#14 / §12.2 / §12.7：⚠ 资金安全核心）。

作用：自动买卖动作。**不 import app.services**（依赖铁律）——真实交易执行走启动期注入
     的 executor（泛化 set_alert_notifier 模式）；paper（模拟盘）默认**内置撮合**：
     触发参考价 ± 滑点 bps（可配），成交记虚拟账本（qd_risk_state 的 paper.* 键）。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · client_order_id = f"qd-{job_id}-{run_id}-{idx}"（契约 G）端到端贯穿到挂单/交易所层，
    挂单层凭此查重——即使上层幂等被绕过，双发仍有第二道防线（§13.5#14）。
  · **调用前查 qd_action_idem（已落地不重放）**：走 idempotency.claim 的同款状态机
    （认领与查重一体；与 actions/base.py 包装器嵌套时同进程重入放行，不重复插账）。
    trade 失败/异常 → needs_manual（人工核对，永不自动重放，宁可漏单不双单）。
  · mode=paper 默认；mode=live 需 **QD_ALLOW_LIVE_TRADING=1 + admin 白名单双重开启**
    （§12.2 默认裁定）——本模块在执行前再复查一次（risk.live_switch_open 同一真源），
    即使风控闸被绕过也发不出 live 单（资金安全双保险，无副作用可双拦）。
  · paper 撮合口径（§12.7 开放项的本实现裁定）：
      买 = ref × (1 + slip_bps/1e4)，卖 = ref × (1 - slip_bps/1e4)；
      amount_spec: {"kind": "fixed_cash"|"fixed_qty"|"pct_portfolio", "value": v}
      （pct_portfolio 的 value 为百分数，按账户权益折算）；lot_size=0 默认可零股，
      >0 时按手取整（不足一手报错，不猜）。
      账本：paper:{u}:cash / paper:{u}:pos:{symbol}={{qty, avg_cost}}（qd_risk_state）。
      卖出实现盈亏 → risk.report_trade_result（熔断输入）。
  · 参考价只认显式来源：匹配 symbol 的 TickContext（price/close）或 action["ref_price"]，
    缺失即报错（不猜）。不成交/校验失败不动账本。
  · 本模块永不抛异常（错误全部进 ActionResult）；ok=False 时 data["needs_manual"]=True
    表示需人工核对（executor 半途异常时订单是否已发**不可知**，按已发处理最安全）。
"""
from __future__ import annotations

import logging
import os  # noqa: F401  (live 开关经 risk.live_switch_open 判定，此处不直接读 env)
from typing import Any, Callable, Dict, Optional, Tuple

from ..types import ActionResult, TriggerContext
from .. import idempotency, risk
from . import base

logger = logging.getLogger(__name__)

__all__ = ["TradeAction", "set_trade_executor", "reset_trade_executor",
           "set_paper_config", "set_slippage_bps", "DEFAULT_SLIPPAGE_BPS"]

#: 默认滑点（bps）：成交价 = 触发参考价 ± 滑点（§12.7 口径可配）
DEFAULT_SLIPPAGE_BPS = 5.0
_slippage_bps = DEFAULT_SLIPPAGE_BPS
_paper_initial_cash = risk.PAPER_INITIAL_CASH
_paper_lot_size = 0          # 0=允许零股；>0 按手取整（A 股 100 股/手可配）

_executor: Optional[Callable[..., Any]] = None


def set_trade_executor(executor: Callable[..., Any]) -> None:
    """注入交易执行器（live 必需）：

    executor(side=..., symbol=..., amount_spec=..., client_order_id=..., mode=...) -> dict
    · client_order_id 必须原样传到挂单/交易所层（幂等键，§13.5#14）。
    · 返回 dict：{"ok": bool, "status": str, "realized_pnl": float, ...}；
      含 realized_pnl/pnl 数值时自动上报熔断账（risk.report_trade_result）。
    """
    global _executor
    _executor = executor


def reset_trade_executor() -> None:
    global _executor
    _executor = None


def set_paper_config(initial_cash: Optional[float] = None, lot_size: Optional[int] = None) -> None:
    """配置 paper 账本口径（初始资金 / 手数）。"""
    global _paper_initial_cash, _paper_lot_size
    if initial_cash is not None:
        _paper_initial_cash = float(initial_cash)
    if lot_size is not None:
        _paper_lot_size = max(0, int(lot_size))


def set_slippage_bps(bps: float) -> None:
    """配置默认滑点（action["slippage_bps"] 可逐单覆盖）。"""
    global _slippage_bps
    _slippage_bps = max(0.0, float(bps))


def _ref_price(ctx: TriggerContext, action: Dict[str, Any]) -> Optional[float]:
    symbol = action.get("symbol")
    for tick in ctx.ticks or ():
        if symbol is not None and tick.symbol == symbol:
            for cand in (tick.price, tick.close):
                if cand:
                    return float(cand)
    ref = action.get("ref_price")
    return float(ref) if ref else None


def _amount_plan(action: Dict[str, Any], ctx: TriggerContext, fill_px: float,
                 user_id: Any) -> Tuple[Optional[float], Optional[float], str]:
    """解析 amount_spec → (qty, notional, kind)。不可判返回 (None, None, reason)。"""
    spec = action.get("amount_spec") or action.get("amount") or {}
    if not isinstance(spec, dict):
        return None, None, f"amount_spec 非法（需 dict）: {spec!r}"
    kind = spec.get("kind") or "fixed_cash"
    try:
        value = float(spec.get("value"))
    except (TypeError, ValueError):
        return None, None, f"amount_spec.value 非法: {spec.get('value')!r}"
    if value <= 0:
        return None, None, f"amount_spec.value 必须为正: {value}"
    if kind == "fixed_cash":
        notional, qty = value, value / fill_px
    elif kind == "fixed_qty":
        qty, notional = value, value * fill_px
    elif kind == "pct_portfolio":
        equity = risk.paper_equity(user_id, ref_price=fill_px, symbol=action.get("symbol"))
        notional = value / 100.0 * equity
        qty = notional / fill_px
    else:
        return None, None, f"未知 amount kind: {kind}"
    if _paper_lot_size > 0:
        qty = float(_paper_lot_size * int(qty / _paper_lot_size))
        notional = qty * fill_px
        if qty <= 0:
            return None, None, f"不足一手（lot_size={_paper_lot_size}）"
    return qty, notional, kind


from .base import self_guarded


@self_guarded
class TradeAction:
    """交易动作适配器（ActionAdapter 协议）。"""

    action_type = "trade"

    def execute(self, ctx: TriggerContext, action: Dict[str, Any]) -> ActionResult:
        job = ctx.job
        run_id, idx, key = self._meta(ctx, action)
        if run_id is None:
            return self._fail(key, "缺 run_id/idx：client_order_id 与幂等键无法生成（不猜）",
                              needs_manual=False)

        # ── 调用前查 qd_action_idem（已落地不重放；与 base 包装嵌套时重入放行）──
        claim = idempotency.claim(key, run_id, self.action_type)
        if not claim.claimed:
            if claim.status == idempotency.ST_DONE:
                return ActionResult(action_type=self.action_type, ok=True, action_key=key,
                                    detail=f"幂等跳过：{claim.reason}（client_order_id 已落地）",
                                    data={"outcome": "duplicate", "previous_status": claim.status})
            # 他处在途/已转人工：**不再动状态机**（别人的在途认领不能被我终结）
            return ActionResult(action_type=self.action_type, ok=False, action_key=key,
                                detail=f"幂等拦截：{claim.reason}",
                                data={"outcome": "blocked", "idempotent": True,
                                      "previous_status": claim.status})

        side = (action.get("side") or "").lower()
        symbol = (action.get("symbol") or "").strip()
        mode = (action.get("mode") or "paper").lower()
        if side not in ("buy", "sell"):
            return self._abort(key, f"非法 side: {action.get('side')!r}（buy/sell）")
        if not symbol:
            return self._abort(key, "缺 symbol")
        if mode not in ("paper", "live"):
            return self._abort(key, f"非法 mode: {action.get('mode')!r}（paper/live）")

        client_order_id = idempotency.make_client_order_id(job.id, run_id, idx)

        # ── live 双重开启复查（§12.2，与 risk.live_switch_open 同一真源）──
        if mode == "live":
            ok, why = risk.live_switch_open(job.user_id)
            if not ok:
                return self._abort(key, f"live 交易拒绝（§12.2 双重开启）：{why}",
                                   outcome="blocked", client_order_id=client_order_id)

        # ── 参考价（不猜）──
        ref_px = _ref_price(ctx, action)
        if ref_px is None:
            return self._abort(key, "缺触发参考价（无匹配 TickContext 且无 ref_price），拒绝交易",
                               outcome="blocked", client_order_id=client_order_id)

        slip = float(action.get("slippage_bps", _slippage_bps))
        if mode == "paper":
            return self._execute_paper(ctx, action, key, job.user_id, side, symbol,
                                       client_order_id, ref_px, slip)
        return self._execute_live(action, key, job.user_id, side, symbol,
                                  client_order_id, ref_px)

    # ── paper：内置撮合 + 虚拟账本（§12.7）─────────────────────
    def _execute_paper(self, ctx: TriggerContext, action: Dict[str, Any], key: str,
                       user_id: Any, side: str, symbol: str, client_order_id: str,
                       ref_px: float, slip_bps: float) -> ActionResult:
        fill_px = ref_px * (1 + slip_bps / 1e4) if side == "buy" else ref_px * (1 - slip_bps / 1e4)
        fill_px = round(fill_px, 4)

        cash_key = risk.paper_cash_key(user_id)
        pos_key = risk.paper_pos_key(user_id, symbol)
        # 账本先初始化（pct_portfolio 权益折算要用现金口径，不猜初始资金）
        with risk.LOCK:
            if risk.state_get(cash_key) is None:
                risk.state_set(cash_key, _paper_initial_cash)

        qty, notional, kind = _amount_plan(action, ctx, fill_px, user_id)
        # 注意：_amount_plan 失败时第三个返回值是拒绝原因（不是 kind）——资金安全语义优先，不猜
        if qty is None:
            return self._abort(key, f"金额不可判：{kind}", outcome="blocked",
                               client_order_id=client_order_id)
        notional = round(float(notional), 2)

        with risk.LOCK:
            cash = risk.state_get(cash_key)
            if cash is None:
                cash = _paper_initial_cash
            cash = float(cash)
            pos = risk.state_get(pos_key) or {"qty": 0.0, "avg_cost": 0.0}
            pos_qty = float(pos.get("qty") or 0.0)
            avg_cost = float(pos.get("avg_cost") or 0.0)

            if side == "buy":
                if cash < notional:
                    return self._abort(key,
                                       f"paper 现金不足（{cash:.2f} < {notional:.2f}），不成交",
                                       outcome="blocked", client_order_id=client_order_id)
                cash -= notional
                new_qty = pos_qty + qty
                pos = {"qty": new_qty,
                       "avg_cost": (avg_cost * pos_qty + fill_px * qty) / new_qty if new_qty else 0.0}
                realized = 0.0
            else:
                if pos_qty < qty:
                    return self._abort(key,
                                       f"paper 持仓不足（{pos_qty} < {qty}），不猜不裸卖空",
                                       outcome="blocked", client_order_id=client_order_id)
                realized = round((fill_px - avg_cost) * qty, 2)
                cash += notional
                new_qty = pos_qty - qty
                pos = {"qty": new_qty, "avg_cost": avg_cost if new_qty > 0 else 0.0}

            risk.state_set(cash_key, round(cash, 2))
            risk.state_set(pos_key, pos)

        # 卖出实现盈亏进熔断账（同 action_key 不重复计）
        if side == "sell":
            risk.report_trade_result(user_id, realized, mode="paper", action_key=key)

        idempotency.mark_done(key, f"paper {side} @ {fill_px}")   # 资金路径自落账（双发防线）
        return ActionResult(
            action_type=self.action_type, ok=True, action_key=key,
            detail=f"paper {side} {symbol} qty={qty} @ {fill_px}（ref={ref_px}±{slip_bps}bps）",
            data={"outcome": "executed", "mode": "paper", "side": side, "symbol": symbol,
                  "qty": qty, "fill_price": fill_px, "ref_price": ref_px,
                  "slippage_bps": slip_bps, "notional": notional, "amount_kind": kind,
                  "client_order_id": client_order_id, "realized_pnl": realized,
                  "ledger": {"cash": round(cash, 2), "position": pos}})

    # ── live：注入 executor（at-most-once）─────────────────────
    def _execute_live(self, action: Dict[str, Any], key: str, user_id: Any,
                      side: str, symbol: str, client_order_id: str,
                      ref_px: float) -> ActionResult:
        if _executor is None:
            return self._abort(key,
                               "live 交易需要注入执行器（启动期 set_trade_executor），fail-loud 不静默",
                               outcome="error", needs_manual=True,
                               client_order_id=client_order_id)
        spec = action.get("amount_spec") or action.get("amount") or {}
        amount_spec = {"kind": spec.get("kind") or "fixed_cash", "value": spec.get("value")}
        try:
            result = _executor(side=side, symbol=symbol, amount_spec=amount_spec,
                               client_order_id=client_order_id, mode="live")
        except Exception as e:  # noqa: BLE001 — 订单是否已发不可知，按已发处理转人工
            logger.error("[Trade] live executor 异常（client_order_id=%s）: %s", client_order_id, e)
            return self._fail(key, f"live 执行器异常（订单状态未知，按已发处理转人工）: {e}",
                              needs_manual=True, outcome="error",
                              client_order_id=client_order_id)

        result = result if isinstance(result, dict) else {"result": str(result)[:500]}
        ok = result.get("ok", result.get("status") not in ("rejected", "error", "failed"))
        pnl = result.get("realized_pnl", result.get("pnl"))
        if ok and isinstance(pnl, (int, float)):
            risk.report_trade_result(user_id, float(pnl), mode="live", action_key=key)
        if not ok:
            # 显式被拒（未成交）：标 failed（恢复重放仍按 trade 策略不自动重放）
            return self._fail(key, f"live 执行被拒：{result}", needs_manual=False,
                              outcome="blocked", client_order_id=client_order_id,
                              executor_result=result)
        idempotency.mark_done(key, f"live submitted {client_order_id}")   # 自落账
        return ActionResult(
            action_type=self.action_type, ok=True, action_key=key,
            detail=f"live {side} {symbol} 已提交（client_order_id={client_order_id}）",
            data={"outcome": "executed", "mode": "live", "side": side, "symbol": symbol,
                  "client_order_id": client_order_id, "executor_result": result})

    # ── 小工具 ─────────────────────────────────────────────────
    @staticmethod
    def _meta(ctx: TriggerContext, action: Dict[str, Any]) -> Tuple[Optional[int], int, str]:
        try:
            run_id = idempotency.resolve_run_id(ctx, action, required=True)
        except ValueError:
            return None, 0, ""
        idx = int(action.get("_idx", action.get("idx", 0)) or 0)
        key = action.get("_action_key") or idempotency.make_action_key(run_id, idx)
        return run_id, idx, key

    @staticmethod
    def _fail(key: str, detail: str, needs_manual: bool = True, outcome: str = "error",
              **data: Any) -> ActionResult:
        """执行失败/拦截（可重放性由幂等状态机管：trade 失败一律不重放）。"""
        if needs_manual and key:
            idempotency.mark_needs_manual(key, detail)
        elif key:
            idempotency.mark_failed(key, detail)
        payload = {"outcome": outcome, "needs_manual": needs_manual}
        payload.update(data)
        return ActionResult(action_type=TradeAction.action_type, ok=False,
                            action_key=key, detail=detail, data=payload)

    @classmethod
    def _abort(cls, key: str, detail: str, outcome: str = "blocked",
               needs_manual: bool = False, **data: Any) -> ActionResult:
        """校验/账本类拒绝（未发单、无资金动作）：标 failed，恢复重放按 trade 策略仍不自动重放。"""
        return cls._fail(key, detail, needs_manual=needs_manual, outcome=outcome, **data)


base.register_action(TradeAction())
