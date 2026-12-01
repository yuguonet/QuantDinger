# -*- coding: utf-8 -*-
"""alert.py — 告警动作（契约 G / 设计 §12.3）。

作用：条件命中后的通知推送。推送实现走启动期注入的 notifier（泛化现有
     set_alert_notifier 模式，与 app/agent/cron/cron_worker.py 的钩子同签名，可复用
     同一个 `_alert_notify` 包装）；带降噪：同一 job 同一条件内容 N 分钟内只发一次。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · **fail-loud**（遗留审计 H2 教训）：命中但未注入 notifier ⇒ ok=False 显式报错，
    绝不静默记成功。推送异常同样 ok=False。
  · 降噪（§12.3 默认裁定）：key = hash(job_id + 条件内容)，存 qd_risk_state
    （`alert:dedup:{job_id}:{hash}`），窗口内重复命中只发一次。⚠ 内容指纹默认取
    「job 条件 + title + symbol」等**稳定字段**——message 里嵌时间戳会让每次指纹都变、
    降噪失效，故 message 不进默认指纹；需要更强去重时用 action["dedup_key"] 显式指定。
  · notifier 多通道注册：set_alert_notifier(fn) 注入默认实现（同遗留签名
    fn(user_id,title,message,channels,targets,symbol,alert_name)），register_notifier
    (name, fn) 可按名注入多套，action["notifier"] 选择。
  · user_id 缺省口径沿遗留单用户约定=1（notify.user_id / job.user_id 可覆盖）。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from ..types import ActionResult, TriggerContext
from .. import risk
from . import base

logger = logging.getLogger(__name__)

__all__ = ["AlertAction", "set_alert_notifier", "register_notifier", "unregister_notifier",
           "reset_notifiers", "set_dedup_window", "DEFAULT_NOTIFIER"]

DEFAULT_NOTIFIER = "default"
#: 降噪默认窗口（秒）：同一 job 同一条件内容窗口内只发一次（§12.3「N 分钟」默认裁定）
DEFAULT_DEDUP_WINDOW_SEC = 600

_notifiers: Dict[str, Callable[..., Any]] = {}
_dedup_window_sec = DEFAULT_DEDUP_WINDOW_SEC


def set_alert_notifier(fn: Callable[..., Any]) -> None:
    """注入默认告警推送（同遗留 set_alert_notifier 签名，可直接复用现有 _alert_notify）。

    fn(user_id=..., title=..., message=..., channels=..., targets=...,
       symbol=..., alert_name=...) -> dict
    """
    register_notifier(DEFAULT_NOTIFIER, fn)


def register_notifier(name: str, fn: Callable[..., Any]) -> None:
    """按名注册推送实现（多通道扩展）。"""
    if not name:
        raise ValueError("notifier 名不能为空")
    _notifiers[name] = fn


def unregister_notifier(name: str) -> None:
    _notifiers.pop(name, None)


def reset_notifiers() -> None:
    _notifiers.clear()


def set_dedup_window(sec: int) -> None:
    """配置降噪窗口（秒）。0=关降噪。"""
    global _dedup_window_sec
    _dedup_window_sec = max(0, int(sec))


def _content_fingerprint(job_id: Any, ctx: TriggerContext, action: Dict[str, Any]) -> str:
    """降噪指纹：稳定字段哈希（见模块坑点）。"""
    if action.get("dedup_key"):
        basis = str(action["dedup_key"])
    else:
        symbol = action.get("symbol")
        if symbol is None:
            for tick in ctx.ticks or ():
                symbol = tick.symbol
                break
        basis = json.dumps({
            "job": job_id,
            "condition": ctx.job.condition,
            "title": action.get("title"),
            "symbol": symbol,
            "channels": action.get("channels"),
        }, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(f"{job_id}|{basis}".encode("utf-8")).hexdigest()[:24]


from .base import self_guarded


@self_guarded
class AlertAction:
    """告警动作适配器（ActionAdapter 协议）。"""

    action_type = "alert"

    def execute(self, ctx: TriggerContext, action: Dict[str, Any]) -> ActionResult:
        job = ctx.job
        key = action.get("_action_key") or ""
        notify_cfg = action.get("notify") or {}
        user_id = action.get("user_id") or notify_cfg.get("user_id") or job.user_id or 1
        channels = action.get("channels") or notify_cfg.get("channels") or ["browser"]
        targets = action.get("targets") or notify_cfg.get("targets") or {}
        symbol = action.get("symbol")
        if symbol is None:
            for tick in ctx.ticks or ():
                symbol = tick.symbol
                break
        symbol = symbol or ""
        name = job.name or "告警"
        title = action.get("title") or f"告警触发：{name}"
        message = action.get("message") or self._default_message(ctx, action, name, symbol)

        # ── 降噪（§12.3）：同 job 同条件内容 N 分钟只发一次 ──
        window = int(action.get("dedup_window_sec", _dedup_window_sec))
        fp = _content_fingerprint(job.id, ctx, action)
        dedup_key = f"alert:dedup:{job.id}:{fp}"
        if window > 0:
            rec = risk.state_get(dedup_key) or {}
            ts = rec.get("ts")
            if ts:
                try:
                    age = (datetime.now() - datetime.fromisoformat(ts)).total_seconds()
                except ValueError:
                    age = None
                if age is not None and 0 <= age < window:
                    return ActionResult(
                        action_type=self.action_type, ok=True, action_key=key,
                        detail=f"降噪跳过：同条件内容 {window}s 内已发送（{age:.0f}s 前）",
                        data={"outcome": "duplicate", "deduped": True, "dedup_key": dedup_key})

        # ── 选推送实现（fail-loud）──
        impl_name = action.get("notifier") or DEFAULT_NOTIFIER
        notifier = _notifiers.get(impl_name)
        if notifier is None:
            return ActionResult(
                action_type=self.action_type, ok=False, action_key=key,
                detail=f"告警已命中但未注入推送实现（notifier={impl_name}，启动期需 set_alert_notifier/"
                       "register_notifier），fail-loud 不静默",
                data={"outcome": "error", "notifier": impl_name})

        try:
            notify_result = notifier(
                user_id=user_id, title=title, message=message,
                channels=channels, targets=targets,
                symbol=symbol, alert_name=name,
            )
        except Exception as e:  # noqa: BLE001 — 推送失败必须可见（H2 教训）
            return ActionResult(
                action_type=self.action_type, ok=False, action_key=key,
                detail=f"告警推送异常: {e}",
                data={"outcome": "error", "error": str(e)})

        if window > 0:
            risk.state_set(dedup_key, {"ts": datetime.now().isoformat(), "title": title})
        return ActionResult(
            action_type=self.action_type, ok=True, action_key=key,
            detail=f"告警已推送（channels={channels}）",
            data={"outcome": "executed", "notified": True, "notifier": impl_name,
                  "notify_result": notify_result, "dedup_key": dedup_key})

    @staticmethod
    def _default_message(ctx: TriggerContext, action: Dict[str, Any],
                         name: str, symbol: str) -> str:
        parts = [f"{name}（{symbol}）条件满足"]
        snap = ctx.eval_snapshot or {}
        if snap.get("detail"):
            parts.append(str(snap["detail"]))
        for tick in ctx.ticks or ():
            if tick.price is not None:
                parts.append(f"{tick.symbol} 现价 {tick.price}")
        parts.append(f"触发时间: {ctx.fired_at.isoformat()}")
        return "\n".join(parts)


base.register_action(AlertAction())
