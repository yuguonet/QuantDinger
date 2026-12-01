# -*- coding: utf-8 -*-
"""risk.py — 风控横切层（契约 H 中间件链 / 设计 §7、§13.2#6、§13.2#7、§12.2）。

作用：trade 动作必经的风控闸链（live_switch → frequency → position → state → circuit
     → budget），所有计数/额度持久化 qd_risk_state（重启不丢，§13.2#6）；全局触发预算
     与风暴降载（§13.2#7）；熔断（连亏/当日亏损 → 自动 disable 该用户 live 任务并告警）。
     同时是 qd_risk_state KV 与 paper 虚拟账本键的**词汇聚聚点**（trade.py 复用键/读法）。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · **链每 run 每 action 只能调用一次**：frequency/budget 按 run 计费（last_run_id 去重）、
    position 按 action 计费——重复调用会多扣额度（position 无去重标记：恢复重跑双计
    是**保守方向**，宁可少买；给错 idx 去重才是资金事故方向）。
  · 计费统一**延后到全闸放行后**（check 通过才 charge）：被后置闸拒绝时不白扣额度。
  · state 闸（涨跌停/ST/停牌）：状态词只认 TickContext.extra["state"]（list[str] 或
    dict[str,bool]）；**缺失/未知词一律按 UNDECIDABLE 拒绝交易，不猜**（设计 §13.4 no
    data, no decision）。
  · live 双重开启（§12.2 默认裁定）：QD_ALLOW_LIVE_TRADING=1 + admin 白名单（rules 中
    live_whitelist_users）同时满足才放行；默认全关。
  · 熔断触发 → set_job_disabler 注入的回调 disable 用户全部 live 任务；未注入且有 DB 时
    直接 UPDATE qd_jobs 兜底；都没有则记 `risk:{u}:disable_live_requested` 待办并告警。
  · 规则（RiskRules）持久化 qd_risk_state 的 `risk:rules` 键（admin PATCH /api/cron/risk/rules
    可落库重启保留）；计数键规范：`risk:{user_id}:{date}:{counter}` / `budget:{date}`
    （契约 D/H）。
  · DB 注入与 idempotency.py **同一个** set_db_exec（qd_risk_state/qd_action_idem 共用）；
    无 DB 内存降级（测试用）。
  · 已知取舍：读-改-写计数跨进程非行锁（PG 路径无 SELECT FOR UPDATE），单 worker 幂；
    多 worker 并发下预算计数可能轻微漂移（保守方向可接受，见报告偏离清单）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .types import RiskGateVerdict, TriggerContext

# DB 注入与 idempotency 共用同一执行器（「同样的 db 注入」，任务 #6/#7）
from .idempotency import get_db_exec, set_db_exec  # noqa: F401  (re-export)

logger = logging.getLogger(__name__)

__all__ = [
    "RiskRules", "RiskChain", "get_rules", "update_rules", "reset_rules",
    "set_db_exec", "set_alert_emitter", "set_job_disabler", "check",
    "report_trade_result", "get_risk_state", "reset_counter", "reset_circuit",
    "reset_budget", "reset_user_day", "reset_state", "live_switch_open",
    "state_get", "state_set", "state_delete", "state_keys",
    "paper_cash_key", "paper_pos_key", "paper_pos_prefix", "paper_equity",
    "PAPER_INITIAL_CASH",
]

LOCK = threading.RLock()


# ═══════════════════════════════════════════════════════════════
#  qd_risk_state KV（key TEXT PRIMARY KEY, value JSONB, updated_at）
# ═══════════════════════════════════════════════════════════════

_S_GET = "SELECT value FROM qd_risk_state WHERE key = %s"
_S_SET = ("INSERT INTO qd_risk_state (key, value, updated_at) VALUES (%s, %s::jsonb, NOW()) "
          "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()")
_S_DEL = "DELETE FROM qd_risk_state WHERE key = %s"
_S_LIST = "SELECT key, value FROM qd_risk_state WHERE key LIKE %s ORDER BY key"

_mem_state: Dict[str, Any] = {}


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def state_get(key: str, default: Any = None) -> Any:
    ex = get_db_exec()
    if ex is not None:
        rows = ex(_S_GET, (key,))
        if not rows:
            return default
        return _decode(rows[0][0])
    with LOCK:
        return _mem_state.get(key, default)


def state_set(key: str, value: Any) -> None:
    ex = get_db_exec()
    if ex is not None:
        ex(_S_SET, (key, json.dumps(value, ensure_ascii=False, default=str)))
        return
    with LOCK:
        _mem_state[key] = value


def state_delete(key: str) -> None:
    ex = get_db_exec()
    if ex is not None:
        ex(_S_DEL, (key,))
        return
    with LOCK:
        _mem_state.pop(key, None)


def state_keys(prefix: str) -> List[str]:
    ex = get_db_exec()
    if ex is not None:
        return [r[0] for r in ex(_S_LIST, (f"{prefix}%",))]
    with LOCK:
        return sorted(k for k in _mem_state if k.startswith(prefix))


def reset_state() -> None:
    """清空内存 KV（测试/管理用；不影响注入的 db 执行器）。"""
    with LOCK:
        _mem_state.clear()


# ═══════════════════════════════════════════════════════════════
#  键规范（契约 D/H）+ paper 虚拟账本词汇聚聚
# ═══════════════════════════════════════════════════════════════

def _today() -> str:
    return datetime.now().date().isoformat()


def _user_key(user_id: Any) -> str:
    return "sys" if user_id is None else str(user_id)


def risk_key(user_id: Any, counter: str, date: Optional[str] = None) -> str:
    """`risk:{user_id}:{date}:{counter}`（契约 key 规范）。"""
    return f"risk:{_user_key(user_id)}:{date or _today()}:{counter}"


def budget_key(date: Optional[str] = None) -> str:
    """`budget:{date}`（契约 key 规范）。"""
    return f"budget:{date or _today()}"


#: paper 虚拟账本默认初始资金（§12.7 撮合口径的一部分，trade.py 复用此常量）
PAPER_INITIAL_CASH = 1_000_000.0


def paper_cash_key(user_id: Any) -> str:
    return f"paper:{_user_key(user_id)}:cash"


def paper_pos_key(user_id: Any, symbol: str) -> str:
    return f"paper:{_user_key(user_id)}:pos:{symbol}"


def paper_pos_prefix(user_id: Any) -> str:
    return f"paper:{_user_key(user_id)}:pos:"


def paper_equity(user_id: Any, ref_price: Optional[float] = None,
                 symbol: Optional[str] = None) -> float:
    """paper 账户权益 = 现金 + Σ 持仓估值。

    估值口径（§12.7 开放项的本实现裁定）：给定 symbol 用 ref_price（触发参考价），
    其余持仓按 avg_cost 成本计价（保守、不猜市价）；现金缺省按 PAPER_INITIAL_CASH
    （账本未初始化时的口径，trade.py 首次成交前会显式写入）。
    """
    cash = state_get(paper_cash_key(user_id))
    if cash is None:
        cash = PAPER_INITIAL_CASH
    total = float(cash)
    prefix = paper_pos_prefix(user_id)
    for key in state_keys(prefix):
        pos = state_get(key) or {}
        qty = float(pos.get("qty") or 0.0)
        sym = key[len(prefix):]
        px = ref_price if (symbol is not None and sym == symbol and ref_price) else float(pos.get("avg_cost") or 0.0)
        total += qty * px
    return total


# ═══════════════════════════════════════════════════════════════
#  风控规则（admin 可配，持久化 risk:rules）
# ═══════════════════════════════════════════════════════════════

@dataclass
class RiskRules:
    """风控规则配置（持久化 qd_risk_state 的 `risk:rules` 键，JSON 形态即 asdict）。

    字段语义见契约 H / 设计 §7；None=不限制。
    """
    # live 双重开启（§12.2）：env QD_ALLOW_LIVE_TRADING=1 且 user 在白名单
    live_whitelist_users: Tuple[int, ...] = ()
    live_env_var: str = "QD_ALLOW_LIVE_TRADING"
    # 频率闸
    cooldown_sec_default: int = 0
    max_fires_per_day_default: Optional[int] = None
    # 仓位闸（per user；计价货币）
    max_single_amount: Optional[float] = None
    max_daily_buy_amount: Optional[float] = None
    # 状态闸（禁交易状态词）
    blocked_states: Tuple[str, ...] = ("ZT", "DT", "ST", "SUSPENDED")
    # 熔断闸
    circuit_consec_losses: int = 3
    circuit_daily_loss: Optional[float] = 2000.0
    # 熔断闸（默认全停：熔断=该用户全部交易动作暂停；live 任务额外被 disable）。
    # 设观察期可置 False（paper 继续跑、live 照旧停）。
    circuit_blocks_paper: bool = True
    # 全局预算/风暴降载（§13.2#7）
    budget_per_minute: int = 60
    budget_daily_total: int = 5000
    budget_keep_priority: int = 3          # priority ≤ 此值保送（1 高 ~ 9 低），其余丢弃
    budget_alert_cooldown_sec: int = 300

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RiskRules":
        known = {f for f in cls.__dataclass_fields__}
        kwargs = {}
        for k, v in (d or {}).items():
            if k in known and v is not None:
                kwargs[k] = tuple(v) if k in ("live_whitelist_users", "blocked_states") else v
        return cls(**kwargs)


_rules_cache: Optional[RiskRules] = None
RULES_STATE_KEY = "risk:rules"


def get_rules() -> RiskRules:
    """读规则（内存缓存 → qd_risk_state → 默认值）。"""
    global _rules_cache
    if _rules_cache is not None:
        return _rules_cache
    with LOCK:
        if _rules_cache is not None:
            return _rules_cache
        saved = state_get(RULES_STATE_KEY)
        _rules_cache = RiskRules.from_dict(saved) if saved else RiskRules()
        return _rules_cache


def update_rules(**kwargs: Any) -> RiskRules:
    """admin：更新规则并持久化（PATCH /api/cron/risk/rules 的后端口）。"""
    global _rules_cache
    rules = get_rules()
    data = asdict(rules)
    for k, v in kwargs.items():
        if k not in RiskRules.__dataclass_fields__:
            raise ValueError(f"未知风控规则字段: {k}")
        if v is not None and k in ("live_whitelist_users", "blocked_states"):
            v = tuple(v)
        data[k] = v
    _rules_cache = RiskRules.from_dict(data)
    state_set(RULES_STATE_KEY, asdict(_rules_cache))
    return _rules_cache


def reset_rules() -> RiskRules:
    """恢复默认规则（并清持久化）。测试/管理用。"""
    global _rules_cache
    state_delete(RULES_STATE_KEY)
    _rules_cache = RiskRules()
    return _rules_cache


# ═══════════════════════════════════════════════════════════════
#  注入点：告警发射 / live 任务禁用
# ═══════════════════════════════════════════════════════════════

_alert_emitter: Optional[Callable[..., Any]] = None
_job_disabler: Optional[Callable[..., Any]] = None


def set_alert_emitter(fn: Callable[..., Any]) -> None:
    """注入风控告警推送：fn(user_id=..., title=..., message=...) -> Any。

    ⚠ 与 actions/alert.py 的通知通道是**两个注入点**（risk 不 import actions，防环）；
    集成期可指向同一 SignalNotifier 封装。
    """
    global _alert_emitter
    _alert_emitter = fn


def set_job_disabler(fn: Callable[..., Any]) -> None:
    """注入 live 任务禁用回调（熔断用）：fn(user_id=...) -> Any。

    集成期指向 registry 的「按用户禁用全部 live 交易任务」实现。
    """
    global _job_disabler
    _job_disabler = fn


def _emit_alert(user_id: Any, title: str, message: str) -> None:
    if _alert_emitter is None:
        logger.warning("[Risk] 告警未注入（set_alert_emitter）：%s | %s", title, message)
        return
    try:
        _alert_emitter(user_id=user_id, title=title, message=message)
    except Exception as e:  # noqa: BLE001 — 告警失败不阻断风控判定
        logger.error("[Risk] 告警发送失败: %s", e)


def _disable_live_jobs(user_id: Any, reason: str) -> str:
    """熔断联动：disable 该用户全部 live 任务。返回处置方式（留痕）。"""
    if _job_disabler is not None:
        try:
            _job_disabler(user_id=user_id)
            return "disabler"
        except Exception as e:  # noqa: BLE001
            logger.error("[Risk] job_disabler 失败: %s", e)
    ex = get_db_exec()
    if ex is not None:
        # 兜底：直接按契约 D 的 qd_jobs 行结构禁用（actions JSONB 含 live trade 的任务）
        try:
            ex("UPDATE qd_jobs SET enabled = FALSE, updated_at = NOW() "
               "WHERE user_id = %s AND enabled = TRUE "
               "AND actions @> '[{\"type\": \"trade\", \"mode\": \"live\"}]'::jsonb", (user_id,))
            return "sql"
        except Exception as e:  # noqa: BLE001
            logger.error("[Risk] SQL 禁用 live 任务失败: %s", e)
    # 无 DB/回调：记待办（不静默）
    state_set(f"risk:{_user_key(user_id)}:disable_live_requested",
              {"ts": datetime.now().isoformat(), "reason": reason})
    return "pending"


# ═══════════════════════════════════════════════════════════════
#  中间件链（契约 H，顺序固定）
# ═══════════════════════════════════════════════════════════════

#: 状态词词表（契约 C 状态词 + 别名）。未知词=状态不可判 → 拒绝交易。
_STATE_ALIASES = {
    "ZT": "ZT", "LIMIT_UP": "ZT", "涨停": "ZT",
    "DT": "DT", "LIMIT_DOWN": "DT", "跌停": "DT",
    "ST": "ST", "*ST": "ST",
    "SUSPENDED": "SUSPENDED", "SUSPEND": "SUSPENDED", "停牌": "SUSPENDED",
    "NORMAL": "NORMAL",
}


def _is_trade(action: Dict[str, Any]) -> bool:
    return (action or {}).get("type") == "trade"


def live_switch_open(user_id: Any) -> Tuple[bool, str]:
    """live 双重开启判定（§12.2）：env QD_ALLOW_LIVE_TRADING=1 + admin 白名单。

    返回 (是否放行, 原因)。risk 闸与 actions/trade.py 的防御性复查共用此实现
    （资金安全逻辑单一真源，不复制两份）。"""
    rules = get_rules()
    env_on = os.environ.get(rules.live_env_var, "") == "1"
    whitelisted = user_id is not None and user_id in tuple(rules.live_whitelist_users)
    if env_on and whitelisted:
        return True, "live 双重开启已满足"
    why = []
    if not env_on:
        why.append(f"{rules.live_env_var}!=1")
    if not whitelisted:
        why.append("用户不在 admin 白名单")
    return False, "、".join(why)


def _parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _trade_notional(action: Dict[str, Any], ctx: TriggerContext) -> Optional[float]:
    """交易名义金额（仓位闸用）。不可判返回 None（拒绝，不猜）。

    amount_spec：{"kind": "fixed_cash"|"fixed_qty"|"pct_portfolio", "value": v}
    （§4 示例口径；pct_portfolio 的 value 为百分数，如 10 = 10%）
    """
    spec = action.get("amount_spec") or action.get("amount") or {}
    kind = (spec.get("kind") if isinstance(spec, dict) else None) or "fixed_cash"
    try:
        value = float(spec.get("value"))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if kind == "fixed_cash":
        return value
    # 需要参考价的口径
    px = None
    symbol = action.get("symbol")
    for tick in ctx.ticks or ():
        if symbol is None or tick.symbol == symbol:
            px = tick.price or tick.close
            break
    if px is None:
        px = action.get("ref_price")
    if not px:
        return None
    if kind == "fixed_qty":
        return value * float(px)
    if kind == "pct_portfolio":
        return value / 100.0 * paper_equity(ctx.job.user_id, ref_price=float(px), symbol=symbol)
    return None


def _action_state_words(tick: Any) -> Optional[set]:
    """从 TickContext.extra['state'] 解析状态词集合。缺失/非法 → None（UNDECIDABLE）。"""
    extra = getattr(tick, "extra", None) or {}
    raw = extra.get("state")
    words: set = set()
    if isinstance(raw, dict):
        items = [k for k, v in raw.items() if v]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    elif isinstance(raw, str):
        items = [raw]
    else:
        return None
    for item in items:
        norm = str(item).strip().upper()
        if norm not in _STATE_ALIASES:
            return None                      # 未知状态词 → 状态不可判
        words.add(_STATE_ALIASES[norm])
    return words


class RiskChain:
    """契约 H 风控中间件链（RiskGate 协议：check(ctx, action) -> RiskGateVerdict）。

    顺序：live_switch → frequency → position → state → circuit → budget。
    全闸放行后才统一计费（frequency/position/budget）。
    """

    def __init__(self, alert_emitter: Optional[Callable[..., Any]] = None,
                 job_disabler: Optional[Callable[..., Any]] = None):
        self._local_alert = alert_emitter
        self._local_disabler = job_disabler

    # ── 对外入口 ───────────────────────────────────────────────
    def check(self, ctx: TriggerContext, action: Dict[str, Any]) -> RiskGateVerdict:
        try:
            run_id = _resolve_run_id_safe(ctx, action)
        except ValueError as e:
            return RiskGateVerdict(allowed=False, reason=str(e), rule="")
        try:
            for gate in (self._gate_live_switch, self._gate_frequency, self._gate_position,
                         self._gate_state, self._gate_circuit, self._gate_budget):
                verdict = gate(ctx, action, run_id)
                if verdict is not None:
                    return verdict
            # 全闸放行 → 计费（延后计费：被拒不扣额度）
            self._charge_frequency(ctx, run_id)
            self._charge_position(ctx, action)
            self._charge_budget(ctx, run_id)
            return RiskGateVerdict(allowed=True)
        except Exception as e:  # noqa: BLE001 — 风控自身异常=不可判，拒绝放行（不猜）
            logger.exception("[Risk] 风控链异常，按拒绝处理")
            return RiskGateVerdict(allowed=False, reason=f"风控链异常: {e}", rule="")

    # ── 各闸（返回 None=放行；返回 RiskGateVerdict=拒绝）────────
    def _gate_live_switch(self, ctx: TriggerContext, action: Dict[str, Any], run_id: Any
                          ) -> Optional[RiskGateVerdict]:
        if not _is_trade(action):
            return None
        if (action.get("mode") or "paper").lower() != "live":
            return None
        ok, why = live_switch_open(ctx.job.user_id)
        if not ok:
            return RiskGateVerdict(allowed=False, rule="live_switch",
                                   reason="live 交易默认关闭（§12.2 双重开启）：" + why)
        return None

    def _gate_frequency(self, ctx: TriggerContext, action: Dict[str, Any], run_id: Any
                        ) -> Optional[RiskGateVerdict]:
        job = ctx.job
        key = risk_key(job.user_id, f"job{job.id}:fires")
        rec = state_get(key) or {}
        if rec.get("last_run_id") == run_id:
            return None                     # 本 run 已计费（多动作 run 只计一次）
        rules = get_rules()
        cooldown = job.cooldown_sec or rules.cooldown_sec_default
        last_fire = _parse_ts(rec.get("last_fire"))
        if cooldown and last_fire:
            wait = cooldown - (datetime.now() - last_fire).total_seconds()
            if wait > 0:
                return RiskGateVerdict(allowed=False, rule="frequency",
                                       reason=f"cooldown 未到（剩余 {wait:.0f}s，cooldown={cooldown}s）")
        max_fires = job.max_fires_per_day if job.max_fires_per_day is not None else rules.max_fires_per_day_default
        count = int(rec.get("count") or 0)
        if max_fires is not None and count + 1 > max_fires:
            return RiskGateVerdict(allowed=False, rule="frequency",
                                   reason=f"当日触发次数超限（{count}/{max_fires}，max_fires_per_day）")
        return None

    def _gate_position(self, ctx: TriggerContext, action: Dict[str, Any], run_id: Any
                       ) -> Optional[RiskGateVerdict]:
        if not _is_trade(action):
            return None
        rules = get_rules()
        if rules.max_single_amount is None and rules.max_daily_buy_amount is None:
            return None
        notional = _trade_notional(action, ctx)
        if notional is None:
            return RiskGateVerdict(allowed=False, rule="position",
                                   reason="交易金额不可判（amount_spec/参考价缺失），按 UNDECIDABLE 拒绝（不猜）")
        if rules.max_single_amount is not None and notional > rules.max_single_amount:
            return RiskGateVerdict(allowed=False, rule="position",
                                   reason=f"单笔金额超限（{notional:.2f} > {rules.max_single_amount:.2f}）")
        side = (action.get("side") or "").lower()
        if side == "buy" and rules.max_daily_buy_amount is not None:
            total = float(state_get(risk_key(ctx.job.user_id, "buy_total"), 0) or 0)
            if total + notional > rules.max_daily_buy_amount:
                return RiskGateVerdict(allowed=False, rule="position",
                                       reason=f"当日累计买入超限（{total:.2f}+{notional:.2f} "
                                              f"> {rules.max_daily_buy_amount:.2f}）")
        return None

    def _gate_state(self, ctx: TriggerContext, action: Dict[str, Any], run_id: Any
                    ) -> Optional[RiskGateVerdict]:
        if not _is_trade(action):
            return None
        symbol = action.get("symbol")
        tick = None
        for t in ctx.ticks or ():
            if symbol is not None and t.symbol == symbol:
                tick = t
                break
        words = _action_state_words(tick) if tick is not None else None
        if words is None:
            return RiskGateVerdict(allowed=False, rule="state",
                                   reason=f"标的状态字段缺失/未知（TickContext.extra['state']，symbol={symbol}），"
                                          "按 UNDECIDABLE 拒绝交易（§13.4 不猜）")
        hits = words & set(get_rules().blocked_states)
        if hits:
            return RiskGateVerdict(allowed=False, rule="state",
                                   reason=f"标的状态禁交易：{'/'.join(sorted(hits))}（涨跌停/ST/停牌不交易）")
        return None

    def _gate_circuit(self, ctx: TriggerContext, action: Dict[str, Any], run_id: Any
                      ) -> Optional[RiskGateVerdict]:
        if not _is_trade(action):
            return None
        user_id = ctx.job.user_id
        rules = get_rules()
        mode = (action.get("mode") or "paper").lower()
        blocks = mode == "live" or rules.circuit_blocks_paper
        if not blocks:
            return None
        # 熔断判定单一真源在 report_trade_result（盈亏唯一入口，越界即原子置位）；
        # 本闸只读置位标志——不做越界重算，否则 admin 解除后会立刻重弹（重置悖论）。
        key = f"risk:{_user_key(user_id)}:circuit"
        circ = state_get(key) or {}
        if not circ.get("open"):
            return None
        return RiskGateVerdict(allowed=False, rule="circuit",
                               reason=f"熔断中（{circ.get('ts', '?')}，{circ.get('reason', '')}），"
                                      "已 disable 该用户 live 任务并告警")

    def _gate_budget(self, ctx: TriggerContext, action: Dict[str, Any], run_id: Any
                     ) -> Optional[RiskGateVerdict]:
        rules = get_rules()
        key = budget_key()
        rec = state_get(key) or {}
        if rec.get("last_run_id") == run_id:
            return None                     # 本 run 已计费
        minute_start = int(time.time() // 60)
        minute_count = int(rec.get("minute_count") or 0) if rec.get("minute_start") == minute_start else 0
        day_total = int(rec.get("day_total") or 0)
        over_min = minute_count + 1 > rules.budget_per_minute
        over_day = day_total + 1 > rules.budget_daily_total
        priority = int(getattr(ctx.job.trigger_spec, "priority", 5) or 5)
        if (over_min or over_day) and priority > rules.budget_keep_priority:
            self._budget_alert(key, rec, rules, over_min, over_day, priority)
            why = "每分钟" if over_min else "每日"
            return RiskGateVerdict(allowed=False, rule="budget",
                                   reason=f"全局预算超限（{why}），风暴降载丢弃低优先级任务"
                                          f"（priority={priority} > {rules.budget_keep_priority}）")
        return None

    # ── 计费（全闸放行后）──────────────────────────────────────
    def _charge_frequency(self, ctx: TriggerContext, run_id: Any) -> None:
        job = ctx.job
        key = risk_key(job.user_id, f"job{job.id}:fires")
        with LOCK:
            rec = state_get(key) or {}
            if rec.get("last_run_id") == run_id:
                return
            rec["count"] = int(rec.get("count") or 0) + 1
            rec["last_fire"] = datetime.now().isoformat()
            rec["last_run_id"] = run_id
            state_set(key, rec)

    def _charge_position(self, ctx: TriggerContext, action: Dict[str, Any]) -> None:
        if not _is_trade(action):
            return
        if (action.get("side") or "").lower() != "buy":
            return
        rules = get_rules()
        if rules.max_daily_buy_amount is None and rules.max_single_amount is None:
            return
        notional = _trade_notional(action, ctx)
        if notional is None:
            return
        key = risk_key(ctx.job.user_id, "buy_total")
        with LOCK:
            total = float(state_get(key, 0) or 0) + notional
            state_set(key, total)

    def _charge_budget(self, ctx: TriggerContext, run_id: Any) -> None:
        key = budget_key()
        with LOCK:
            rec = state_get(key) or {}
            if rec.get("last_run_id") == run_id:
                return
            minute_start = int(time.time() // 60)
            if rec.get("minute_start") != minute_start:
                rec["minute_start"] = minute_start
                rec["minute_count"] = 0
            rec["minute_count"] = int(rec.get("minute_count") or 0) + 1
            rec["day_total"] = int(rec.get("day_total") or 0) + 1
            rec["last_run_id"] = run_id
            state_set(key, rec)

    # ── 熔断 / 降载告警 ────────────────────────────────────────
    def _open_circuit(self, user_id: Any, reason: str, key: Optional[str] = None) -> None:
        key = key or f"risk:{_user_key(user_id)}:circuit"
        how = self._disable_live_jobs(user_id, reason)
        state_set(key, {"open": True, "ts": datetime.now().isoformat(),
                        "reason": reason, "disable_how": how})
        logger.warning("[Risk] 熔断开启 user=%s：%s（disable=%s）", user_id, reason, how)
        self._emit(user_id, "风控熔断触发",
                   f"用户 {user_id} 熔断：{reason}\n已自动 disable 全部 live 交易任务（处置：{how}）")

    def _disable_live_jobs(self, user_id: Any, reason: str) -> str:
        if self._local_disabler is not None:
            try:
                self._local_disabler(user_id=user_id)
                return "disabler"
            except Exception as e:  # noqa: BLE001
                logger.error("[Risk] job_disabler 失败: %s", e)
        return _disable_live_jobs(user_id, reason)

    def _emit(self, user_id: Any, title: str, message: str) -> None:
        if self._local_alert is not None:
            try:
                self._local_alert(user_id=user_id, title=title, message=message)
                return
            except Exception as e:  # noqa: BLE001
                logger.error("[Risk] 告警发送失败: %s", e)
        _emit_alert(user_id, title, message)

    def _budget_alert(self, key: str, rec: Dict[str, Any], rules: RiskRules,
                      over_min: bool, over_day: bool, priority: int) -> None:
        now = datetime.now()
        last = _parse_ts(rec.get("shed_alert_ts"))
        if last and (now - last).total_seconds() < rules.budget_alert_cooldown_sec:
            return
        rec["shed_alert_ts"] = now.isoformat()
        state_set(key, rec)
        self._emit(None, "任务风暴降载",
                   f"全局触发预算超限（每分钟限 {rules.budget_per_minute}/每日限 "
                   f"{rules.budget_daily_total}），已丢弃低优先级任务（priority={priority}）")


def _resolve_run_id_safe(ctx: TriggerContext, action: Dict[str, Any]) -> Any:
    from .idempotency import resolve_run_id
    return resolve_run_id(ctx, action, required=True)


# ═══════════════════════════════════════════════════════════════
#  模块级便捷入口（worker 用默认链；测试可自建 RiskChain 实例）
# ═══════════════════════════════════════════════════════════════

_default_chain = RiskChain()


def check(ctx: TriggerContext, action: Dict[str, Any]) -> RiskGateVerdict:
    """默认链入口（契约 H）。trade 动作必经；建议 worker 对每个 run 至少调用一次
    （任意动作类型），使 frequency/budget 计费与风暴降载全局生效。"""
    return _default_chain.check(ctx, action)


# ═══════════════════════════════════════════════════════════════
#  盈亏上报（熔断输入，§7.5）
# ═══════════════════════════════════════════════════════════════

def report_trade_result(user_id: Any, pnl: float, mode: str = "paper",
                        action_key: Optional[str] = None) -> Dict[str, Any]:
    """交易盈亏上报（trade.py 成交后调用；live 链路也可由集成方上报）。

    · action_key 去重：同一动作不重复计盈亏（恢复重放防线）。
    · 连亏 N 次 / 当日亏损超阈值 → 熔断（disable live 任务 + 告警）。
    """
    pnl = float(pnl)
    date = _today()
    dedupe_key = None
    if action_key:
        dedupe_key = risk_key(user_id, f"pnl_charged:{action_key}", date)
        with LOCK:
            if state_get(dedupe_key):
                return {"skipped": "duplicate", "action_key": action_key}
            state_set(dedupe_key, {"pnl": pnl, "ts": datetime.now().isoformat()})

    rules = get_rules()
    total_key = risk_key(user_id, "pnl_total", date)
    consec_key = risk_key(user_id, "consec_losses", date)
    with LOCK:
        total = float(state_get(total_key, 0) or 0) + pnl
        consec = int(state_get(consec_key, 0) or 0)
        if pnl < 0:
            consec += 1
        elif pnl > 0:
            consec = 0
        state_set(total_key, total)
        state_set(consec_key, consec)

    tripped = consec >= rules.circuit_consec_losses or (
        rules.circuit_daily_loss is not None and total <= -abs(rules.circuit_daily_loss))
    summary = {"pnl_total": total, "consec_losses": consec, "circuit": tripped, "mode": mode}
    if tripped:
        circ_key = f"risk:{_user_key(user_id)}:circuit"
        if not (state_get(circ_key) or {}).get("open"):
            _default_chain._open_circuit(
                user_id, reason=f"连亏{consec}次/当日{total:.2f}（阈值 "
                                f"{rules.circuit_consec_losses}次/{rules.circuit_daily_loss}）")
    return summary


# ═══════════════════════════════════════════════════════════════
#  admin 查询 / 重置（契约 F：GET/PATCH /api/cron/risk/*）
# ═══════════════════════════════════════════════════════════════

def get_risk_state(user_id: Optional[Any] = None, prefix: str = "") -> Dict[str, Any]:
    """admin：查风控状态。指定 user_id 则只看该用户前缀；prefix 覆盖一切。"""
    if prefix:
        keys = state_keys(prefix)
    elif user_id is not None:
        keys = state_keys(f"risk:{_user_key(user_id)}:") + state_keys(f"paper:{_user_key(user_id)}:")
    else:
        keys = state_keys("risk:") + state_keys("budget:") + state_keys("paper:")
    return {k: state_get(k) for k in keys}


def reset_counter(key: str) -> None:
    """admin：重置任意计数键（精确 key）。"""
    state_delete(key)


def reset_circuit(user_id: Any) -> None:
    """admin：解除熔断（人工确认风险出清后）。

    同时清零连亏计数（人工复位=承认现状重新计数，否则下一笔亏损立刻重弹）；
    当日盈亏总额是账目，保留不抹。
    """
    state_delete(f"risk:{_user_key(user_id)}:circuit")
    state_delete(f"risk:{_user_key(user_id)}:disable_live_requested")
    state_delete(risk_key(user_id, "consec_losses"))


def reset_budget(date: Optional[str] = None) -> None:
    state_delete(budget_key(date))


def reset_user_day(user_id: Any, date: Optional[str] = None) -> None:
    """admin：重置某用户当日全部计数（fires/buy_total/pnl/consec/charged）。"""
    prefix = f"risk:{_user_key(user_id)}:{date or _today()}:"
    for key in state_keys(prefix):
        state_delete(key)
