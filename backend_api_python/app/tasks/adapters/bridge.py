# -*- coding: utf-8 -*-
"""
bridge.py — market_cn 调度收编桥（多形态任务调度集成F）

作用：market_cn.scheduler.TASKS 的**收编 = 登记 + 统一入口 + 事件转发**，不是硬迁移：
  ① collect_task_metadata / sync_system_jobs —— 把 TASKS 的任务元数据（名称/间隔/
     触发时刻/trading_only/once_per_day）登记为 qd_jobs 的 **system 任务**（function 型，
     function_path 指向 market_cn 既有函数，解析走 registry 同款受限机制
     components.resolve_callable）。登记行 **enabled=False**：只做可见性/统一入口，
     **不参与执行** —— market_cn 既有调度循环继续原样运行（稳定性优先），避免双跑。
     硬迁移开关 = 把 enabled 翻 true（前提是先退役调度循环里对应 Task）。
  ② mark_event_to_bus / install_event_forwarder —— market_cn 的 mark_event 事件
     （auto/events.py 的订阅桥）转发到 app/tasks/bus（KIND_CUSTOM），作为事件型任务
     的触发源。§13.5#15：**事件只是唤醒，状态真源在 DB**——消费方拿到事件后应读
     表内最新状态再求值，丢事件 = 晚一拍被兜底唤醒，不漏判。
  ③ install —— 集成F 启动接线（market_cn.scheduler.start 的桥钩子唯一调用点）：
     ①② + 触发适配器注册（agent → AgentTriggerAdapter；price/indicator/market →
     B 的 MarketTriggerAdapter，顺带让 worker._unschedule_aps 的 'market' disarm
     钩子可达）。见文件头「取舍」。

设计取舍（详见 .openclaw/tmp/report_integration_f.md）：
  · 登记为 **disabled 的 system qd_jobs 行** vs 独立系统任务视图：选前者——
    统一入口（REST /jobs?include_disabled=1 与任务中心一张表可见）、不加表不加列
    不改 worker（侵入度最小）、硬迁移时翻 enabled 即切；代价是**用户误启用会与
    调度循环双跑**，故 description 写明警告、name 加 market_cn. 前缀隔离。
  · once_per_slot（knife_scan 多触发点）触发时刻是 auto/sched.py 动态分段声明的，
    qd_jobs 登记无法表达 ⇒ 登记 interval 兜底形态 + description 注明，仅可见性。

坑点：
  · **惰性 import**：app.market_cn / app.utils.db 只在函数体内导入——本模块属于
    app.tasks 子树，必须保证无 Flask/无 DB 环境下整包可 import（冒烟约束）。
  · name 前缀 `market_cn.`：只匹配 owner_kind='system' **且**同前缀的行做 upsert，
    绝不碰用户任务；更新时**不覆盖 enabled**（尊重用户显式启停）。
  · mark_event 回调跑在数据任务收尾线程上，必须快速返回——publish 永不阻塞
    永不抛（bus 合约），回调内不做任何重活。
  · Task.fn 的函数路径用 `fn.__name__` 拼 `app.market_cn.scheduler.<name>`；若 TASKS
    里塞了非本模块函数（闭包/lambdas）会在 resolve 校验期被拒并记录（不猜）。

来源：OpenClaw assistant / 集成F / 2026-11-29
"""
from __future__ import annotations

import importlib
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

SYSTEM_OWNER = "system"
NAME_PREFIX = "market_cn."
SCHED_MODULE = "app.market_cn.scheduler"
EVENTS_MODULE = "app.market_cn.auto.events"

#: 登记行的固定参数（执行由 market_cn 调度循环负责，这些值只影响 qd_jobs 展示/
#: 将来硬迁移后的执行形态）
_DEFAULT_TIMEOUT_SEC = 300
_SYSTEM_PRIORITY = 5

_forwarder_installed = False
_forwarder_lock = threading.Lock()


def _db_conn_factory():
    """默认连接工厂（惰性 import app.utils.db；口径 `with conn_factory() as conn`）。"""
    def _factory():
        from app.utils.db import get_db_connection
        return get_db_connection()
    return _factory


# ═══════════════════════════════════════════════════════════════
#  ① TASKS 元数据 → qd_jobs 登记
# ═══════════════════════════════════════════════════════════════

def _function_path_of(task: Mapping[str, Any]) -> str:
    fn = task.get("fn")
    name = getattr(fn, "__name__", "") or ""
    return f"{SCHED_MODULE}.{name}" if name else ""


def _trigger_spec_of(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Task 元数据 → trigger_spec（契约 B 结构；仅登记/展示口径）。

    · trigger_hour >= 0（定时日任务）→ cron 型（每天 trigger_hour:trigger_minute）
    · 其余（轮询型 / once_per_slot 动态多触发点）→ interval 型兜底
    """
    spec: Dict[str, Any] = {"schema_version": 1}
    hour = int(task.get("trigger_hour", -1))
    minute = int(task.get("trigger_minute", 0) or 0)
    if hour >= 0:
        spec["type"] = "cron"
        spec["cron"] = f"{minute} {hour} * * *"
    else:
        spec["type"] = "interval"
        spec["interval_sec"] = max(60, int(task.get("interval", 300) or 300))
    spec["session"] = "trading" if task.get("trading_only") else "any"
    return spec


def collect_task_metadata(tasks: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    """读 market_cn.scheduler.TASKS → 任务元数据列表（只读，不改 TASKS 逻辑）。

    返回 [{"name","function_path","trigger_spec","trading_days_only",
           "once_per_day","once_per_slot","interval","trigger_hour","trigger_minute"}]
    """
    if tasks is None:
        mod = importlib.import_module(SCHED_MODULE)
        tasks = list(getattr(mod, "TASKS", ()) or ())
    out: List[Dict[str, Any]] = []
    for t in tasks:
        raw_name = getattr(t, "name", "") or ""
        fn = getattr(t, "fn", None)
        item = {
            "name": NAME_PREFIX + raw_name,
            "raw_name": raw_name,
            "function_path": _function_path_of({"fn": fn}),
            "trigger_spec": _trigger_spec_of({
                "trigger_hour": getattr(t, "trigger_hour", -1),
                "trigger_minute": getattr(t, "trigger_minute", 0),
                "interval": getattr(t, "interval", 300),
                "trading_only": getattr(t, "trading_only", True),
            }),
            "trading_days_only": bool(getattr(t, "trading_only", True)),
            "once_per_day": bool(getattr(t, "once_per_day", False)),
            "once_per_slot": bool(getattr(t, "once_per_slot", False)),
            "interval": int(getattr(t, "interval", 300) or 300),
            "trigger_hour": int(getattr(t, "trigger_hour", -1)),
            "trigger_minute": int(getattr(t, "trigger_minute", 0) or 0),
        }
        out.append(item)
    return out


def _description_of(item: Mapping[str, Any]) -> str:
    parts = [
        f"market_cn 数据管道桥接登记（集成F 2026-11-29）：执行仍在 market_cn.scheduler"
        f" 调度循环（原样运行），本行仅登记/可见性/统一入口。",
        f"原始参数: interval={item['interval']}s trigger="
        f"{item['trigger_hour']}:{item['trigger_minute']:02d}"
        f" once_per_day={item['once_per_day']} once_per_slot={item['once_per_slot']}"
        f" trading_only={item['trading_days_only']}。",
    ]
    if item["once_per_slot"]:
        parts.append("once_per_slot：触发时刻由 app/market_cn/auto/sched.py 动态分段"
                     "声明（config.json schedule 段为事实源），qd_jobs 无法表达，"
                     "interval 形态仅兜底展示。")
    parts.append("⚠ 启用（enabled=true）前必须先停用调度循环中的同名任务，否则双跑。")
    return "".join(parts)


def sync_system_jobs(conn_factory: Optional[Callable[[], Any]] = None,
                     tasks: Optional[List[Any]] = None,
                     verify: bool = True) -> Dict[str, Any]:
    """把 TASKS 元数据 upsert 为 qd_jobs 的 system 任务（enabled=False）。

    Returns:
        {"registered": [name...], "updated": [name...], "skipped": [...],
         "errors": {name: msg}, "seen": n}
    """
    conn_factory = conn_factory or _db_conn_factory()
    items = collect_task_metadata(tasks)
    report: Dict[str, Any] = {"registered": [], "updated": [], "skipped": [],
                              "errors": {}, "seen": len(items)}
    for item in items:
        name = item["name"]
        path = item["function_path"]
        if not path:
            report["errors"][name] = "函数名不可解析（Task.fn 非模块级函数？）"
            report["skipped"].append(name)
            continue
        if verify:
            try:
                from .. import components
                components.resolve_callable(path)     # registry 同款受限机制
            except Exception as e:                    # noqa: BLE001
                report["errors"][name] = f"函数路径校验失败: {e}"
                report["skipped"].append(name)
                continue
        actions = [{"type": "function", "function_path": path,
                    "note": "system 桥接：执行由 market_cn 调度循环负责（见 description）"}]
        desc = _description_of(item)
        spec_json = json.dumps(item["trigger_spec"], ensure_ascii=False)
        actions_json = json.dumps(actions, ensure_ascii=False)
        try:
            with conn_factory() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, enabled FROM qd_jobs"
                    " WHERE owner_kind = %s AND name = %s",
                    (SYSTEM_OWNER, name))
                row = cur.fetchone()
                if row is not None:
                    row_id = row["id"] if isinstance(row, Mapping) else row[0]
                    # 更新元数据，**不覆盖 enabled**（尊重用户显式启停）
                    cur.execute(
                        "UPDATE qd_jobs SET trigger_spec = %s, actions = %s,"
                        "       description = %s, trading_days_only = %s,"
                        "       updated_at = NOW()"
                        " WHERE id = %s AND owner_kind = %s",
                        (spec_json, actions_json, desc,
                         item["trading_days_only"], row_id, SYSTEM_OWNER))
                    conn.commit()
                    report["updated"].append(name)
                else:
                    cur.execute(
                        "INSERT INTO qd_jobs (name, user_id, owner_kind,"
                        "   schema_version, trigger_spec, actions, trigger_mode,"
                        "   confirm_mode, priority, one_shot, enabled, description,"
                        "   trading_days_only, timeout_seconds)"
                        " VALUES (%s, NULL, %s, 1, %s, %s, 'edge', 'bar_close',"
                        "   %s, FALSE, FALSE, %s, %s, %s) RETURNING id",
                        (name, SYSTEM_OWNER, spec_json, actions_json,
                         _SYSTEM_PRIORITY, desc, item["trading_days_only"],
                         _DEFAULT_TIMEOUT_SEC))
                    conn.commit()
                    report["registered"].append(name)
                if hasattr(cur, "close"):
                    cur.close()
        except Exception as e:                          # noqa: BLE001
            report["errors"][name] = f"{type(e).__name__}: {e}"
            logger.warning("[qd_bridge] 登记失败 %s: %s", name, e)
    logger.info("[qd_bridge] system 任务登记: +%d ~%d skip=%d err=%d",
                len(report["registered"]), len(report["updated"]),
                len(report["skipped"]), len(report["errors"]))
    return report


# ═══════════════════════════════════════════════════════════════
#  ② mark_event → app/tasks/bus 转发
# ═══════════════════════════════════════════════════════════════

def mark_event_to_bus(name: str, date: str, bus: Any = None) -> bool:
    """把 market_cn 的 mark_event 事件转发为数据事件（KIND_CUSTOM）。

    **事件转发的唯一真源**（2026-12-01 起；原 market_cn_bridge.forward_mark_event
    薄门面已删，全仓零调用方且 docstring 与事实不符）。真实事件流：
        market_cn.scheduler._mark_event → auto.events.mark_event → _notify
        → install_event_forwarder 的订阅回调 → 本函数 → app/tasks/bus
    ⚠ 勿在 _mark_event 内联直转（曾内联导致双重发事件，已回退，见
    market_cn/scheduler.py _mark_event 注释）。

    §13.5#15：事件只是唤醒提示（payload 仅带事件名/日期），状态真源在 DB。
    publish 永不阻塞/永不抛（bus 合约）；失败返回 False，不影响数据任务。
    """
    try:
        from ..bus import DataEvent, KIND_CUSTOM
        if bus is None:
            from ..scanner import get_default_scanner
            bus = get_default_scanner().bus
        ev = DataEvent(
            kind=KIND_CUSTOM,
            ts=datetime.now(timezone.utc),
            payload={"event": str(name), "date": str(date or ""),
                     "source": "market_cn.mark_event",
                     "event_id": f"mark:{name}:{date}"},
        )
        return bool(bus.publish(ev))
    except Exception as e:                              # noqa: BLE001
        logger.warning("[qd_bridge] mark_event 转发失败 %s@%s: %s", name, date, e)
        return False


def _on_mark_event(name: str, date: str, bus: Any = None) -> None:
    """events.subscribe 回调（跑在数据任务收尾线程，必须快速返回）。"""
    mark_event_to_bus(name, date, bus)


def install_event_forwarder(bus: Any = None) -> bool:
    """订阅 market_cn.auto.events 的 mark_event → 转发到 app/tasks/bus（幂等）。"""
    global _forwarder_installed
    with _forwarder_lock:
        if _forwarder_installed:
            return True
        events = importlib.import_module(EVENTS_MODULE)
        subscribe = getattr(events, "subscribe", None)
        if not callable(subscribe):
            logger.warning("[qd_bridge] %s 无 subscribe 接口，事件转发未安装", EVENTS_MODULE)
            return False
        def _cb(name: str, date: str):
            _on_mark_event(name, date, bus)
        _cb.__name__ = "qd_bridge_mark_event_forwarder"
        subscribe(_cb)
        _forwarder_installed = True
    logger.info("[qd_bridge] mark_event → app/tasks/bus 转发已安装")
    return True


# ═══════════════════════════════════════════════════════════════
#  ③ 启动接线（market_cn.scheduler.start 的桥钩子唯一调用点）
# ═══════════════════════════════════════════════════════════════

def list_system_tasks() -> List[Dict[str, Any]]:
    """market_cn.scheduler.TASKS 元数据 → 系统任务视图（只读，软失败）。

    输出供 registry/前端的任务中心做统一可见性（系统任务徽标）；不含执行逻辑。
    2026-12-01 自 market_cn_bridge.py 并入（该文件已删，见 del/tasks_bridge_cleanup_20261201/）。
    """
    try:
        from app.market_cn.scheduler import TASKS
    except Exception as e:                          # noqa: BLE001
        logger.warning("[market_cn_bridge] TASKS 元数据不可用: %s", e)
        return []
    out: List[Dict[str, Any]] = []
    for t in TASKS:
        out.append({
            "name": getattr(t, "name", str(t)),
            "owner_kind": "system",
            "interval": getattr(t, "interval", None),
            "trading_only": getattr(t, "trading_only", False),
            "once_per_day": getattr(t, "once_per_day", False),
            "trigger_hour": getattr(t, "trigger_hour", None),
            "trigger_minute": getattr(t, "trigger_minute", None),
            "source": "market_cn.scheduler",
        })
    return out


def _db_exec(sql: str, params: tuple = ()):
    """幂等/风控状态执行器（契约见 tasks/idempotency.set_db_exec）。

    ★ 2026-12-16 修（四条缺陷，逐个都会让动作型任务全线失败）：
      1. `with conn.cursor() as cur` 曾撞 TypeError（包装游标缺上下文管理器协议），
         已由 db_postgres.PostgresCursor 补齐 `__enter__/__exit__`，此处保留契约写法；
      2. **写语句必须显式 commit**——get_db_connection 归还连接前统一 rollback，
         不 commit 等于「认领了幂等键又悄悄回滚」，qd_action_idem/qd_risk_state
         永不落库 → 幂等形同虚设（重复下单/预算清零风险）；
      3. UPDATE/DELETE 无结果集，无条件 fetchall() 会抛
         `ProgrammingError: no results to fetch`，故按 cur.description 判有无结果集；
      4. 契约要求**元组行**（消费方 risk.state_get 用 `rows[0][0]`、
         idem._get_row 用 `rows[0][:3]` 解包），而连接层是 RealDictCursor 的字典行，
         必须在本层适配成元组；且 INSERT…RETURNING 的首行被游标包装吃掉
         （留给 lastrowid，见 PostgresCursor.execute docstring），要补回结果行里。

    放在模块级（不在 install 闭包里）是为了可被冒烟/回归直接实调——注入体本身
    必须能被单独验证，否则只能靠跑整轮调度才发现它坏。
    """
    from app.utils.db import get_db_connection       # 惰性 import：保持无 DB 环境可 import

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            if cur.description is None:              # 无结果集（UPDATE/DELETE/DDL）
                rows = []
            else:
                rows = cur.fetchall()
                cached = cur.returning_row           # INSERT…RETURNING 首行（被包装缓存）
                if cached is not None:
                    rows = [cached] + rows
        conn.commit()
        # 字典行 → 元组行（按结果集列序；RealDictRow 保留列序）
        return [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in rows]


def install(conn_factory: Optional[Callable[[], Any]] = None) -> Dict[str, Any]:
    """集成F 启动接线：①system 登记 ②事件转发 ③触发适配器注册 ④动作适配器/风控闸/fire_fn/scanner/agent sweep。

    逐项容错，任何一项失败都不影响 market_cn 调度循环。
    """
    report: Dict[str, Any] = {"system_jobs": None, "event_forwarder": False,
                              "trigger_adapters": [], "action_adapters": [],
                              "risk_gate": False, "fire_function": False,
                              "scanner_thread": False, "agent_sweep_thread": False,
                              "db_exec": False,
                              "errors": []}

    # ── ⓪ DB 执行器注入（idempotency/risk state 持久化的前提）──
    #    未注入时幂等和风控状态全是内存态，重启丢失 → 可能重复下单/预算清零
    try:
        from ..idempotency import set_db_exec

        set_db_exec(_db_exec)
        report["db_exec"] = True
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"db_exec: {type(e).__name__}: {e}")
    try:
        report["system_jobs"] = sync_system_jobs(conn_factory=conn_factory)
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"system_jobs: {type(e).__name__}: {e}")
    try:
        report["event_forwarder"] = install_event_forwarder()
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"event_forwarder: {type(e).__name__}: {e}")

    # ── ③ 触发适配器注册 ──
    try:
        from .. import components
        from ..triggers.agent_trigger import get_default_agent_trigger
        adapter = get_default_agent_trigger()
        if conn_factory is not None:
            adapter.set_conn_factory(conn_factory)
        components.register_trigger_adapter("agent", adapter)
        report["trigger_adapters"].append("agent")
        from ..triggers.market_trigger import MarketTriggerAdapter
        market = MarketTriggerAdapter()
        for key in ("price", "indicator", "market"):
            components.register_trigger_adapter(key, market)
            report["trigger_adapters"].append(key)
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"trigger_adapters: {type(e).__name__}: {e}")

    # ── ④ 动作适配器注册（actions 包四类动作 → components.get_action_adapter）──
    try:
        from .. import components
        from ..actions import (
            AlertAction, AgentPromptAction, FunctionAction, TradeAction,
        )
        components.register_action_adapter("alert", AlertAction())
        components.register_action_adapter("agent_prompt", AgentPromptAction())
        components.register_action_adapter("function", FunctionAction())
        components.register_action_adapter("trade", TradeAction())
        report["action_adapters"] = ["alert", "agent_prompt", "function", "trade"]

        # ── RCE 白名单配置（§12.2：模块前缀放行 + user 任务 admin 白名单）──
        from ..actions import function as _fn
        from ..config import get_tasks_config
        cfg = get_tasks_config()
        # 模块白名单：默认 app. 前缀；可通过 TASKS_FUNCTION_MODULE_PREFIXES env 追加
        prefixes = ("app.",)
        if cfg.function_module_prefixes:
            prefixes = tuple(p.strip() for p in cfg.function_module_prefixes.split(",") if p.strip())
        _fn.set_allowed_module_prefixes(prefixes)
        # user 任务 admin 白名单：默认空=全禁；可通过 TASKS_ADMIN_FUNCTION_WHITELIST env 配置
        if cfg.admin_function_whitelist:
            _fn.set_admin_function_whitelist(
                tuple(p.strip() for p in cfg.admin_function_whitelist.split(",") if p.strip()))

        # ── paper 账本配置（§12.7：初始资金 / 手数 / 滑点）──
        from ..actions import trade as _trade
        _trade.set_paper_config(
            initial_cash=cfg.paper_initial_cash,
            lot_size=cfg.paper_lot_size,
        )
        _trade.set_slippage_bps(cfg.paper_slippage_bps)
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"action_adapters: {type(e).__name__}: {e}")

    # ── ⑤ 风控闸注册（RiskChain → components.get_risk_gate）──
    try:
        from .. import components
        from ..risk import RiskChain
        components.register_risk_gate(RiskChain())
        report["risk_gate"] = True
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"risk_gate: {type(e).__name__}: {e}")

    # ── ⑥ fire_function 注册（scanner 命中 → worker._run_job）──
    try:
        from .. import components
        from .. import worker as _worker
        from ..registry import get_job_row

        def _fire_fn(ctx):
            """scanner 命中入口：ctx.job.id → DB row → _run_job(data_event, external_ctx=ctx)。

            external_ctx 携带 scanner 算好的 confirm_state/data_quality/eval_snapshot，
            不丢现场。
            """
            job_id = getattr(getattr(ctx, "job", None), "id", 0) or 0
            if not job_id:
                return
            row = get_job_row(job_id)
            if row is None:
                return
            _worker._run_job(row, trigger_source="data_event", external_ctx=ctx)

        components.set_fire_function(_fire_fn)
        report["fire_function"] = True
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"fire_function: {type(e).__name__}: {e}")

    # ── ⑦ scanner 消费线程启动（bus.stream → scanner.on_event）──
    #    同时注入 tick_provider（DB realtime_snapshot 真源），否则 _scan_fallback() 永远 return []
    try:
        from ..scanner import get_default_scanner
        from ..types import TickContext
        from datetime import datetime, timezone

        scanner = get_default_scanner()

        def _tick_provider(symbol: str, timeframe: str):
            """从 DB realtime_snapshot 表取最新一行，包装成 TickContext。"""
            try:
                from app.utils.db_market import get_market_db_manager
                mgr = get_market_db_manager()
                pool = mgr._get_pool("CNStock")
                with pool.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            'SELECT symbol, time, "last", open, high, low, volume '
                            'FROM realtime_snapshot WHERE symbol = %s '
                            'ORDER BY time DESC LIMIT 1',
                            (symbol,))
                        row = cur.fetchone()
                if row is None:
                    return None
                return TickContext(
                    symbol=str(row[0]),
                    ts=row[1].replace(tzinfo=timezone.utc) if row[1] else datetime.now(timezone.utc),
                    timeframe=timeframe,
                    price=float(row[2]) if row[2] is not None else None,
                    open=float(row[3]) if row[3] is not None else None,
                    high=float(row[4]) if row[4] is not None else None,
                    low=float(row[5]) if row[5] is not None else None,
                    close=float(row[2]) if row[2] is not None else None,
                    volume=float(row[6]) if row[6] is not None else None,
                )
            except Exception:                          # noqa: BLE001
                return None

        scanner.tick_provider = _tick_provider
        stop_event = threading.Event()
        t = threading.Thread(
            target=scanner.run_forever, args=(stop_event,),
            name="qd-scanner", daemon=True,
        )
        t.start()
        report["scanner_thread"] = True
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"scanner_thread: {type(e).__name__}: {e}")

    # ── ⑧ agent_trigger sweep 兜底线程（定时读 DB 新结论）──
    try:
        from ..triggers.agent_trigger import get_default_agent_trigger
        adapter = get_default_agent_trigger()

        def _sweep_loop():
            import time as _time
            while True:
                try:
                    adapter.sweep()
                except Exception:                        # noqa: BLE001
                    pass
                _time.sleep(30)

        t = threading.Thread(target=_sweep_loop, name="qd-agent-sweep", daemon=True)
        t.start()
        report["agent_sweep_thread"] = True
    except Exception as e:                              # noqa: BLE001
        report["errors"].append(f"agent_sweep_thread: {type(e).__name__}: {e}")

    logger.info("[qd_bridge] 集成F 启动接线完成: %s", report)
    return report
