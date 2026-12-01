# -*- coding: utf-8 -*-
"""
event_trigger.py — 事件型 TriggerAdapter（契约 B trigger_spec 的 event 形态）

作用：订阅数据事件总线上的业务事件（mark_event 收编事件，bus.KIND_CUSTOM），按
     事件名匹配已武装的 event 任务并产出 TriggerContext 交给执行管线。
     设计 §3「事件型适配器」、§13.5#15（事件只是唤醒，状态真源在 DB）。
来源：OpenClaw assistant / 集成F·编排者亲写 / 2026-11-29

事件约定（与 bridge.mark_event_to_bus 同口径，2026-12-01 起转发真源唯一）：
    DataEvent(kind=KIND_CUSTOM, payload={"event": "<事件名>", ...})
  · 任务 trigger_spec.event 与 payload["event"] **精确匹配**（不猜）
  · 事件是离散发生 ⇒ 天然 edge 语义；one_shot 消费由 worker 管

坑点：
  · 总线取默认 scanner 的 bus（懒解析，可注入）；fire 管线经
    components.get_fire_function()（scanner 同款约定），缺失拒绝并计数，不静默丢。
  · 订阅回调只做轻活（匹配+fire），异常不拖垮总线（bus.publish 侧已兜底）。
  · KIND_FALLBACK（兜底唤醒）不匹配业务事件——否则 45s 兜底会重复触发。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.tasks.types import Job, TriggerContext, TriggerSource, TriggerType

__all__ = ["EventTriggerAdapter", "get_default_adapter"]

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EventTriggerAdapter:
    """事件型触发适配器（types.TriggerAdapter 实现）。线程安全。"""

    def __init__(self, bus=None,
                 fire_fn: Optional[Callable[[TriggerContext], Any]] = None) -> None:
        self._lock = threading.RLock()
        self._armed: Dict[int, Job] = {}
        self._bus = bus
        self._fire_fn = fire_fn
        self._subscribed = False
        self._stats = {"events": 0, "matched": 0, "fired": 0, "fire_errors": 0}

    # ── TriggerAdapter 协议 ──────────────────────────────────────────

    def arm(self, job: Job) -> None:
        spec = job.trigger_spec
        if spec.type != TriggerType.EVENT:
            raise ValueError("EventTriggerAdapter 只接 event 形态，得到 %s"
                             % spec.type.value)
        with self._lock:
            self._armed[job.id] = job
        self._ensure_subscribed()

    def disarm(self, job_id: int) -> None:
        with self._lock:
            self._armed.pop(job_id, None)

    # ── 总线回调 ─────────────────────────────────────────────────────

    def on_event(self, ev) -> None:
        """bus 订阅回调：业务事件匹配武装任务并 fire。"""
        from app.tasks.bus import KIND_CUSTOM
        if getattr(ev, "kind", None) != KIND_CUSTOM:
            return                                      # 兜底唤醒/行情拍不在此层
        payload = getattr(ev, "payload", None) or {}
        name = payload.get("event")
        if not name:
            return
        with self._lock:
            self._stats["events"] += 1
            jobs = [j for j in self._armed.values()
                    if (j.trigger_spec.event or "") == name]
            self._stats["matched"] += len(jobs)
        for job in jobs:
            ctx = TriggerContext(
                job=job,
                source=TriggerSource.MARKET_EVENT,
                fired_at=_utcnow(),
                eval_snapshot={"event": name, "payload": _shrink(payload)},
            )
            fn = self._resolve_fire_fn()
            if fn is None:
                with self._lock:
                    self._stats["fire_errors"] += 1
                logger.error("[EventTrigger] 执行管线未就绪，job=%s 事件 %s 触发被拒绝"
                             "——不静默丢", job.id, name)
                continue
            try:
                fn(ctx)
                with self._lock:
                    self._stats["fired"] += 1
            except Exception as e:                      # noqa: BLE001
                with self._lock:
                    self._stats["fire_errors"] += 1
                logger.error("[EventTrigger] fire 失败 job=%s: %s", job.id, e)

    # ── 观测 ─────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            out = dict(self._stats)
            out["armed"] = len(self._armed)
        return out

    # ── 内部 ─────────────────────────────────────────────────────────

    def _ensure_subscribed(self) -> None:
        with self._lock:
            if self._subscribed:
                return
            bus = self._bus
        if bus is None:
            try:
                from app.tasks.scanner import get_default_scanner
                bus = get_default_scanner().bus
            except Exception:                           # noqa: BLE001
                logger.warning("[EventTrigger] 总线不可用，事件订阅延后（arm 时重试）")
                return
        bus.subscribe(self.on_event)
        with self._lock:
            self._bus = bus
            self._subscribed = True

    def _resolve_fire_fn(self) -> Optional[Callable[[TriggerContext], Any]]:
        if self._fire_fn is not None:
            return self._fire_fn
        try:
            from app.tasks import components
            getter = getattr(components, "get_fire_function", None)
            if callable(getter):
                fn = getter()
                if callable(fn):
                    return fn
        except Exception:                           # noqa: BLE001
            pass
        return None


def _shrink(payload: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in list(payload.items())[:12]:
        out[k] = v if isinstance(v, (int, float, bool, str)) else str(v)[:120]
    return out


_default = EventTriggerAdapter()


def get_default_adapter() -> EventTriggerAdapter:
    return _default
