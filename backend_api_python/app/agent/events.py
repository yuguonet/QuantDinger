# -*- coding: utf-8 -*-
"""进程内事件总线（agent 层）—— 跨层"通知"的唯一通道（2026-12-19）。

【为什么需要】chain（盘后 runner）要触发 plan（周级共现权重重建），而 plan 不得
反向 import chain。把这条"调度通知"改成事件：发布方只 emit、不认识订阅方；
订阅方在宿主装配期（`app/agent/__init__`）注册。plan 与 chain 因此零互引。

【口径（P3 边界收口）】
  · 只承载**无返回值语义**的通知（调度、观测、重建触发）——多个订阅者 = 广播；
  · **查询类依赖禁止走这里**（要返回值参与计算）：必须显式 import 共同下层，
    否则依赖从静态可见变成运行时可见，正是 P3-10 那类"隐藏越界"的放大版；
  · 订阅在宿主装配期注册；`app/agent/__init__` 的注册用**惰性 import**，
    不在包导入期拉起 plan（避免把工具表扫描提前到启动）。
  · 异常语义：订阅者异常原样上抛，由发布方隔离（如 maintenance 的逐 job try）——
    盘后重建失败必须可见，不做 fail-open 吞异常。
"""
from __future__ import annotations

from typing import Any, Callable, List

from .kernel.hook import HookRegistry

_BUS = HookRegistry()


def subscribe(subscriber: str, event: str, fn: Callable[[dict], Any], *,
              priority: int = 50) -> None:
    """注册一条事件订阅（同 subscriber+event 幂等替换，防重复注册）。"""
    _BUS.register(subscriber, event, fn, priority=priority)


def emit(event: str, **fields: Any) -> List[Any]:
    """同步发布事件，按优先级返回各订阅者结果；无订阅 ⇒ 空列表。

    注意：调用方据此判断"是否有人处理"（空列表 = 无订阅），不得把空当成功。
    """
    return [sub.fn(dict(fields)) for sub in _BUS.subscriptions(event)]


def subscriber_count(event: str) -> int:
    """当前事件订阅数（用于发布方区分"无订阅"与"订阅方跳过"）。"""
    return len(_BUS.subscriptions(event))