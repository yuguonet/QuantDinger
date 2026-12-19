# -*- coding: utf-8 -*-
"""通用生命周期 hook 注册表。

只负责订阅的排序、幂等更新与异常信封，不理解卡片、预算或其他上层语义。
同一 ``subscriber + hook`` 重复注册时替换旧订阅，避免强制重载后重复执行。
``HookExecutionError.error`` 保留原生订阅者的原异常；宿主须在卡片 fail-open
边界之外还原抛出，避免把主链的终止异常误吞成卡片降级。
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Any, Callable


HookFn = Callable[[dict], Any]


@dataclass(frozen=True)
class HookSubscription:
    """一条有序订阅；``owner`` 由宿主解释，注册表不依赖其类型。"""

    subscriber: str
    hook: str
    fn: HookFn
    priority: int
    owner: Any = None


class HookExecutionError(RuntimeError):
    """原生订阅者异常信封；卡片异常不得经此通道（卡片自有 fail-mode）。"""

    def __init__(self, subscription: HookSubscription, error: Exception):
        super().__init__(f"hook {subscription.subscriber}.{subscription.hook} failed: {error}")
        self.subscription = subscription
        self.error = error


class HookRegistry:
    """线程安全的 hook 表：优先级降序，同优先级按订阅者名稳定排序。"""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], HookSubscription] = {}
        self._lock = RLock()

    def register(self, subscriber: str, hook: str, fn: HookFn, *,
                 priority: int = 50, owner: Any = None) -> HookSubscription:
        """注册或替换一条订阅；订阅者和 hook 名不能为空。"""
        subscriber = str(subscriber or "").strip()
        hook = str(hook or "").strip()
        if not subscriber or not hook:
            raise ValueError("subscriber and hook must be non-empty")
        item = HookSubscription(subscriber, hook, fn, int(priority), owner)
        with self._lock:
            self._items[(subscriber, hook)] = item
        return item

    def subscriptions(self, hook: str) -> list[HookSubscription]:
        """返回指定 hook 的确定性执行快照；调用期间不持有注册表锁。"""
        with self._lock:
            items = [item for item in self._items.values() if item.hook == hook]
        return sorted(items, key=lambda item: (-item.priority, item.subscriber))
