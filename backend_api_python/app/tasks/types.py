# -*- coding: utf-8 -*-
"""
types.py — 多形态任务调度共享类型与协议（契约冻结层）

作用：全模块的唯一类型真源。各工作流（执行机/条件/动作/风控/适配器）只 import 本
     文件的类型，互相不 import 实现，保证可并行开发、可独立测试。
来源：多形态任务调度实现任务（OpenClaw assistant）/ 2026-11-28（契约文件，勿修改）

关键设计点 / 坑点：
  · 条件求值是**三态**（TRUE/FALSE/UNDECIDABLE）而非二态——数据不足 ≠ 条件不成立，
    UNDECIDABLE 绝不可当 False 用（会让"没数据"静默变成"不触发"，漏单不可见）。
  · DataQuality.BLOCKED/DEGRADED 时 trade 动作必须冻结（设计 §13.4 数据质量闸），
    只有 CONFIRMED 才允许全动作。
  · TriggerSpec.confirm="bar_close" 且盘中命中 ⇒ 预警态，仅 alert 类动作放行
    （设计 §4 信号确认两态，防未定型 bar 重画导致误触发）。
  · ActionAdapter.execute 的幂等责任在动作层：先查 action_key（G 通则），trade 另带
    client_order_id 贯穿到挂单层（设计 §13.5#14，防双发）。
  · app.tasks 域内禁止 import app.agent / app.services（依赖铁律）；需要 agent/交易
    能力时走启动期注入 handler（泛化 set_alert_notifier 模式），见 ActionHandle。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, runtime_checkable


# ═══════════════════════════════════════════════════════════════
#  枚举
# ═══════════════════════════════════════════════════════════════

class TriggerType(str, Enum):
    """触发形态（设计 §4）。"""
    CRON = "cron"
    INTERVAL = "interval"
    ONCE = "once"
    PRICE = "price"
    INDICATOR = "indicator"
    AGENT = "agent"
    EVENT = "event"


class TriggerMode(str, Enum):
    """触发语义（设计 §13.1#1）：edge=复位后才能再触发；level=持续满足按 remind 间隔重复。"""
    EDGE = "edge"
    LEVEL = "level"


class ConfirmMode(str, Enum):
    """信号确认（设计 §4）：bar_close=收盘定型才放行交易；realtime=盘中即可信。"""
    BAR_CLOSE = "bar_close"
    REALTIME = "realtime"


class DataQuality(str, Enum):
    """数据质量闸三态（设计 §13.4）。DEGRADED 仅 alert；BLOCKED 不求值。"""
    CONFIRMED = "confirmed"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


class EvalResult(str, Enum):
    """条件求值三态。UNDECIDABLE ≠ False（见文件头坑点）。"""
    TRUE = "true"
    FALSE = "false"
    UNDECIDABLE = "undecidable"


class RunStatus(str, Enum):
    OK = "ok"
    ERROR = "error"
    SKIPPED = "skipped"
    BLOCKED = "blocked"          # 风控/数据质量闸拒绝
    UNDECIDABLE = "undecidable"


class TriggerSource(str, Enum):
    CRON = "cron"
    CATCHUP = "catchup"
    MANUAL = "manual"
    DATA_EVENT = "data_event"
    AGENT_EVENT = "agent_event"
    MARKET_EVENT = "market_event"


# ═══════════════════════════════════════════════════════════════
#  数据结构
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class TriggerSpec:
    """任务触发定义（JSONB trigger_spec 的内存形态，schema_version=1，契约 B）。"""
    schema_version: int = 1
    type: TriggerType = TriggerType.CRON
    # 时间型
    cron: Optional[str] = None              # 5 段，支持 `|` 多段；7=周日归一化 0
    interval_sec: Optional[int] = None
    at: Optional[str] = None                # once 型 ISO 时间（必须严格在未来且 ≤365 天）
    # 行情/形态型
    symbols: tuple = ()
    timeframe: str = "1m"                   # 1m | 1d
    expr: Optional[str] = None              # 形态表达式（indicator 型）
    metric: Optional[str] = None            # price 型（等价 condition 的简写）
    op: Optional[str] = None
    value: Optional[float] = None
    session: str = "trading"                # trading | any
    # 事件型 / Agent 型
    event: Optional[str] = None
    agent_filter: Optional[Dict[str, Any]] = None
    # 通用语义
    trigger_mode: TriggerMode = TriggerMode.EDGE
    remind_interval_sec: int = 1800
    confirm: ConfirmMode = ConfirmMode.BAR_CLOSE
    priority: int = 5                       # 1 高 ~ 9 低（风暴降载保高优先级）

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "TriggerSpec":
        """JSONB → TriggerSpec。未知字段忽略（向前兼容），缺省走默认值。"""
        known = {f for f in cls.__dataclass_fields__}
        kwargs = {}
        for k, v in (d or {}).items():
            if k in known and v is not None:
                kwargs[k] = v
        if "type" in kwargs:
            kwargs["type"] = TriggerType(kwargs["type"])
        if "trigger_mode" in kwargs:
            kwargs["trigger_mode"] = TriggerMode(kwargs["trigger_mode"])
        if "confirm" in kwargs:
            kwargs["confirm"] = ConfirmMode(kwargs["confirm"])
        if "symbols" in kwargs:
            kwargs["symbols"] = tuple(kwargs["symbols"])
        return cls(**kwargs)


@dataclass
class Job:
    """qd_jobs 行的内存形态（契约 D）。risk/actions 结构见契约 G/H。"""
    id: int
    name: str
    trigger_spec: TriggerSpec
    actions: List[Dict[str, Any]]
    condition: Optional[str] = None
    risk: Optional[Dict[str, Any]] = None
    user_id: Optional[int] = None
    owner_kind: str = "user"
    one_shot: bool = False
    enabled: bool = True
    max_fires_per_day: Optional[int] = None
    cooldown_sec: int = 0
    fail_streak: int = 0
    last_fire_at: Optional[datetime] = None


@dataclass(frozen=True)
class TickContext:
    """行情求值上下文：单 symbol 的当前拍数据（数据事件或快照读取产出）。"""
    symbol: str
    ts: datetime
    timeframe: str = "1m"
    price: Optional[float] = None
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    close: Optional[float] = None
    volume: Optional[float] = None
    amount: Optional[float] = None
    pct_chg: Optional[float] = None
    quality: DataQuality = DataQuality.CONFIRMED
    extra: Dict[str, Any] = field(default_factory=dict)   # 状态词/聚合指标等


@dataclass(frozen=True)
class TriggerContext:
    """触发上下文：一次触发求值/执行的全部现场（写入 run 的 eval_trace 来源）。"""
    job: Job
    source: TriggerSource
    fired_at: datetime
    ticks: Sequence[TickContext] = ()        # 触发相关的行情拍（可多 symbol）
    confirm_state: str = "confirmed"         # confirmed | pre_alert（预警态，§4）
    data_quality: DataQuality = DataQuality.CONFIRMED
    eval_snapshot: Dict[str, Any] = field(default_factory=dict)  # eval_trace 留痕（§13.3#10）
    parent_run_id: Optional[int] = None      # agent 动作链路留痕（§13.1#3 防回环）


@dataclass(frozen=True)
class ActionResult:
    """单个动作的执行结果。action_key 幂等（契约 G）。"""
    action_type: str
    ok: bool
    action_key: str = ""
    detail: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RiskGateVerdict:
    """风控闸裁决（契约 H）。blocked=True 时 reason 必填且写入 run。"""
    allowed: bool
    reason: str = ""
    rule: str = ""                            # 触发的规则名（live_switch/frequency/position/state/circuit/budget）


# ═══════════════════════════════════════════════════════════════
#  协议（适配器接口）
# ═══════════════════════════════════════════════════════════════

@runtime_checkable
class TriggerAdapter(Protocol):
    """形态适配器：决定'何时进入条件求值'（设计 §6）。arm/disarm 幂等。"""

    def arm(self, job: Job) -> None: ...

    def disarm(self, job_id: int) -> None: ...


@runtime_checkable
class ConditionEval(Protocol):
    """条件求值器：三态结果（见文件头坑点）。ctx 缺数据时返回 UNDECIDABLE。"""

    def evaluate(self, job: Job, ctx: TickContext) -> EvalResult: ...


@runtime_checkable
class ActionAdapter(Protocol):
    """动作适配器。execute 必须幂等（action_key 查重，契约 G）。"""

    action_type: str

    def execute(self, ctx: TriggerContext, action: Dict[str, Any]) -> ActionResult: ...


@runtime_checkable
class RiskGate(Protocol):
    """风控闸：trade 动作必经中间件链（契约 H）。"""

    def check(self, ctx: TriggerContext, action: Dict[str, Any]) -> RiskGateVerdict: ...


#: 启动期注入的句柄类型（泛化 set_alert_notifier 模式；agent_prompt/trade 用此注入实现）
ActionHandle = Callable[..., Any]
