# -*- coding: utf-8 -*-
"""
components.py — 组件注册中心（启动期注入，泛化 set_alert_notifier 模式）

作用：app/tasks 底座层的**能力注入总线**。执行机（worker）只依赖本注册中心
     取能力实现，永不 import app.agent / app.services（依赖铁律）；agent、
     交易、行情等能力由各自宿主在**启动期**注册进来（B/C 工作流调用
     register_* 注入实现）。同时提供热插拔函数的动态加载（resolve_callable）。

注册面（B/C 工作流按此注入，签名见各 register_* docstring）：
  · register_condition_eval / get_condition_eval     —— 条件求值器（B）
  · register_data_quality_gate / get_data_quality_gate —— 数据质量闸（B，§13.4）
  · register_action_adapter / get_action_adapter     —— 动作适配器（C，按动作类型）
  · register_trigger_adapter / get_trigger_adapter   —— 触发适配器（B/编排者，按触发形态）
  · register_risk_gate / get_risk_gate               —— 风控闸（C，trade 必经）
  · register_alert_notifier / get_alert_notifier     —— 告警推送（app 启动期注入）
  · register_agent_prompt_handler / get_agent_prompt_handler —— agent_prompt 动作
  · register_trace_emitter / get_trace_emitter       —— trace 留痕（可选）
  · register_health_provider / get_health_providers  —— health 观测指标（§13.3#12）
  · set_dry_run_hook / get_dry_run_hook              —— 条件历史回放（B 实现）

关键设计 / 坑点：
  · **组件缺失时 fail-loud**：worker 在管线需要某组件而注册表为空时记 error /
    blocked 并留痕，**绝不静默降级**（尤其 trade 缺风控闸 ⇒ 一律拒绝执行，
    资金安全边界）。
  · 唯一允许"缺省跳过"的是数据质量闸（get_data_quality_gate 可空）——设计
    §13.4 定为 B 的全局机制，P0 期未注入时跳过并留注释，不算故障。
  · 注册是**启动期行为**，后注册者覆盖先注册者（内置兜底实现最先注册，
    宿主注入的实现优先）；运行期反复注册不做保护（不建议）。
  · 线程安全：注册/读取走同一把锁（worker 线程与启动线程并发）。
  · **DB 口径契约（2026-12-01 评审R2 修，接线必读）**：注入 DB 访问能力只认三种口——
    ①短事务 `with conn_factory() as conn`（= app.utils.db.get_db_connection 式，
    PgStateStore/agent_trigger/bridge 统一口径）；②长持有 `hold_conn_factory() -> 裸连接`
    （= get_pg_connection_sync 式，仅 PgAdvisoryLeader，advisory lock 必须持会话）；
    ③rows 语义 `set_db_exec(sql, params) -> rows`（idempotency/risk 专用）。
    三者不得混用；传错口径 fail-fast，禁止静默降级（详见 scanner.py 模块头）。

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
"""
from __future__ import annotations

import importlib
import logging
import threading
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()

_condition_eval: Optional[Any] = None
_data_quality_gate: Optional[Callable] = None
_risk_gate: Optional[Any] = None
_alert_notifier: Optional[Callable] = None
_agent_prompt_handler: Optional[Callable] = None
_trace_emitter: Optional[Callable] = None
_dry_run_hook: Optional[Callable] = None
_fire_function: Optional[Callable] = None
_action_adapters: Dict[str, Any] = {}
_trigger_adapters: Dict[str, Any] = {}
_health_providers: List[Callable] = []


# ═══════════════════════════════════════════════════════════════
#  注册 / 读取
# ═══════════════════════════════════════════════════════════════

def register_condition_eval(evaluator) -> None:
    """注入条件求值器（契约 E：ConditionEval 协议，evaluate(job, ctx) -> EvalResult）。

    B 工作流的表达式 DSL/指标求值实现由此注入；结构化单子句告警条件由
    worker 内置的 alert_eval 兜底，不受本注册影响。
    """
    global _condition_eval
    with _lock:
        _condition_eval = evaluator


def get_condition_eval():
    return _condition_eval


def register_data_quality_gate(fn: Callable) -> None:
    """注入数据质量闸（设计 §13.4）。签名：fn(ctx: TriggerContext) -> DataQuality。

    三态 CONFIRMED/DEGRADED/BLOCKED；BLOCKED ⇒ 不求值、run 记 data_unavailable；
    DEGRADED ⇒ 仅 alert 类动作放行，trade 冻结。
    """
    global _data_quality_gate
    with _lock:
        _data_quality_gate = fn


def get_data_quality_gate() -> Optional[Callable]:
    """可空：P0 期未注入时 worker 跳过该闸（§13.4 定为 B 的全局机制）。"""
    return _data_quality_gate


def register_risk_gate(gate) -> None:
    """注入风控闸（契约 H：RiskGate 协议，check(ctx, action) -> RiskGateVerdict）。"""
    global _risk_gate
    with _lock:
        _risk_gate = gate


def get_risk_gate():
    return _risk_gate


def register_action_adapter(action_type: str, adapter) -> None:
    """注入动作适配器（契约 E/G：ActionAdapter 协议，execute(ctx, action) -> ActionResult）。

    action_type ∈ alert | agent_prompt | function | trade（后续可扩展）。
    后注册者覆盖先注册者（宿主注入覆盖内置兜底）。
    """
    with _lock:
        _action_adapters[str(action_type)] = adapter


def get_action_adapter(action_type: str):
    return _action_adapters.get(str(action_type))


def register_trigger_adapter(trigger_type: str, adapter) -> None:
    """注入触发适配器（契约 E：TriggerAdapter 协议，arm(job)/disarm(job_id)）。

    时间型（cron/interval/once）由 worker 内置 APScheduler 武装；行情/形态/事件/
    agent 型由 B/编排者注入，worker 武装时分派。
    """
    with _lock:
        _trigger_adapters[str(trigger_type)] = adapter


def get_trigger_adapter(trigger_type: str):
    """取形态适配器；未注册时按内置映射**动态加载**默认实现（2026-11-29 集成）。

    内置映射：price/indicator → market_trigger.MarketTriggerAdapter；
    agent → agent_trigger 单例。映射外的形态（event 等）由启动期显式注册。
    懒加载在调用期发生（非 import 期），不会与适配器→components 的引用成环。
    """
    key = str(trigger_type)
    with _lock:
        adapter = _trigger_adapters.get(key)
    if adapter is not None:
        return adapter
    if key in ("price", "indicator"):
        try:
            from app.tasks.triggers.market_trigger import MarketTriggerAdapter
            adapter = MarketTriggerAdapter()
        except Exception:                           # noqa: BLE001
            return None
    elif key == "agent":
        try:
            from app.tasks.triggers.agent_trigger import get_default_agent_trigger
            adapter = get_default_agent_trigger()
        except Exception:                           # noqa: BLE001
            return None
    elif key == "event":
        try:
            from app.tasks.triggers.event_trigger import get_default_adapter
            adapter = get_default_adapter()
        except Exception:                           # noqa: BLE001
            return None
    else:
        return None
    register_trigger_adapter(key, adapter)
    return adapter


def register_alert_notifier(fn: Callable) -> None:
    """注入告警推送实现（泛化 set_alert_notifier）。

    fn(user_id, title, message, channels, targets, symbol, alert_name) -> dict
    """
    global _alert_notifier
    with _lock:
        _alert_notifier = fn


def get_alert_notifier() -> Optional[Callable]:
    return _alert_notifier


def register_agent_prompt_handler(fn: Callable) -> None:
    """注入 agent_prompt 动作处理器（app 启动期由 app.agent.message_queue 包装）。

    fn(prompt, session_id=None, timeout=300) -> str（同步返回执行摘要）
    """
    global _agent_prompt_handler
    with _lock:
        _agent_prompt_handler = fn


def get_agent_prompt_handler() -> Optional[Callable]:
    return _agent_prompt_handler


def register_trace_emitter(fn: Callable) -> None:
    """注入 trace 留痕（可选）。fn(event, **fields) -> None。"""
    global _trace_emitter
    with _lock:
        _trace_emitter = fn


def get_trace_emitter() -> Optional[Callable]:
    return _trace_emitter


def register_health_provider(fn: Callable) -> None:
    """注入 health 观测指标提供方（设计 §13.3#12：扫描延迟/事件积压/预算余量等）。

    fn() -> dict（返回可 JSON 化的观测字典，health 端点逐个合并）。
    """
    with _lock:
        if fn not in _health_providers:
            _health_providers.append(fn)


def get_health_providers() -> List[Callable]:
    return list(_health_providers)


def set_dry_run_hook(fn: Callable) -> None:
    """注入条件历史回放实现（设计 §13.3#9，B 实现）。

    fn(spec: dict, days: int) -> {"triggers": [...]}；registry.dry_run 负责
    校验 spec，本 hook 只管回放。
    """
    global _dry_run_hook
    with _lock:
        _dry_run_hook = fn


def get_dry_run_hook() -> Optional[Callable]:
    return _dry_run_hook


def set_fire_function(fn: Callable[[Any], Any]) -> None:
    """注入条件命中后的执行入口（scanner/trigger 的 fire_fn，A 工作流 worker）。

    签名：fn(ctx: TriggerContext) -> Any。scanner._resolve_fire_fn 通过
    getattr(components, "get_fire_function", None) duck-typing 查找。
    启动期由 bridge.install 注入 worker._run_job 的薄包装。
    """
    global _fire_function
    with _lock:
        _fire_function = fn


def get_fire_function() -> Optional[Callable]:
    """取 fire_fn；未注入时 None（scanner 走 fire_unavailable 计数，不炸）。"""
    return _fire_function


def component_status() -> Dict[str, Any]:
    """组件注入状态（health 用；值只报有无，不泄露实现细节）。"""
    with _lock:
        return {
            "condition_eval": _condition_eval is not None,
            "data_quality_gate": _data_quality_gate is not None,
            "risk_gate": _risk_gate is not None,
            "alert_notifier": _alert_notifier is not None,
            "agent_prompt_handler": _agent_prompt_handler is not None,
            "trace_emitter": _trace_emitter is not None,
            "dry_run_hook": _dry_run_hook is not None,
            "fire_function": _fire_function is not None,
            "action_adapters": sorted(_action_adapters),
            "trigger_adapters": sorted(_trigger_adapters),
            "health_providers": len(_health_providers),
        }


def reset() -> None:
    """清空全部注册（测试隔离用；生产代码勿调）。"""
    global _condition_eval, _data_quality_gate, _risk_gate
    global _alert_notifier, _agent_prompt_handler, _trace_emitter, _dry_run_hook
    with _lock:
        _condition_eval = None
        _data_quality_gate = None
        _risk_gate = None
        _alert_notifier = None
        _agent_prompt_handler = None
        _trace_emitter = None
        _dry_run_hook = None
        _action_adapters.clear()
        _trigger_adapters.clear()
        _health_providers.clear()


# ═══════════════════════════════════════════════════════════════
#  热插拔函数动态加载（resolve_function_path 模式，契约 A 口径）
# ═══════════════════════════════════════════════════════════════

#: 历史包名（P6 改名前）→ 现包名，只为兜住存量数据里的字符串
_ALIAS_PKGS = ("app.agent_legacy",)
#: 存量 function_path 裸名（如 `cron.cron_tools.xxx`）的归属包
_LEGACY_BARE_PKG = "app.agent"


def resolve_module_path(module_name: str) -> str:
    """把"可能的裸名"解析成绝对模块名。

    复刻 `app/agent/modpath.resolve` 的解析规则（依赖铁律禁止 app.tasks
    import app.agent，故此处为**带出处的复制**，规则改动须两处同步）：
      · `app.*` 绝对名 → 原样
      · `app.agent_legacy.*`（历史全名）→ 归一化为 `app.agent.*`
      · 其余裸名 → 前置 `app.agent.`

    注：cron 域已拆到 app.tasks（app/agent/cron/ 已删除），无存量数据需迁移，
    本函数不再做 cron 模块映射。
    """
    name = (module_name or "").strip()
    if not name:
        return name
    if name == "app" or name.startswith("app."):
        for alias in _ALIAS_PKGS:
            if name == alias or name.startswith(alias + "."):
                return "app.agent" + name[len(alias):]
        return name
    return _LEGACY_BARE_PKG + "." + name


def resolve_callable(path: str):
    """按 `module.func` 路径动态加载可调用对象（热插拔，契约 A 口径）。

    Returns:
        (module_path, func_name)；空路径返回 ("", "")。
    Raises:
        ImportError / AttributeError / TypeError —— 路径无效或不可调用。
    """
    path = (path or "").strip()
    if not path:
        return "", ""
    module_path, _, func_name = path.rpartition(".")
    if not module_path or not func_name:
        raise ValueError(f"函数路径格式应为 module.func，收到: {path!r}")
    module_path = resolve_module_path(module_path)
    mod = importlib.import_module(module_path)
    fn = getattr(mod, func_name)
    if not callable(fn):
        raise TypeError(f"{path} is not callable")
    return module_path, func_name
