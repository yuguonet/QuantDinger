# -*- coding: utf-8 -*-
"""D5：异步收尾 pending 强引用在完成/退出两条路径都必须释放。"""
import gc
import threading
import weakref
from concurrent.futures import Future

import pytest

from app.agent import qd_aftercare as aftercare


class _Agent:
    _pending_tail = None


@pytest.fixture(autouse=True)
def _clean_pending():
    with aftercare._TAIL_PENDING_LOCK:
        saved = list(aftercare._TAIL_PENDING)
        aftercare._TAIL_PENDING.clear()
    try:
        yield
    finally:
        with aftercare._TAIL_PENDING_LOCK:
            aftercare._TAIL_PENDING[:] = saved


def test_completed_tails_release_pending_agents_for_gc():
    pairs = []
    for _ in range(6):
        agent = _Agent()
        fut = Future()
        agent._pending_tail = fut
        aftercare._register_pending_tail(agent, fut)
        pairs.append((agent, fut))
    refs = [weakref.ref(agent) for agent, _fut in pairs]
    assert len(aftercare._TAIL_PENDING) == 6
    for _agent, fut in pairs:
        fut.set_result(None)
    assert aftercare._TAIL_PENDING == []
    pairs.clear()
    agent = fut = _agent = None  # 解除测试循环变量对最后一个 agent 的持有
    gc.collect()
    assert all(ref() is None for ref in refs)


def test_stale_future_completion_does_not_remove_current_tail():
    agent = _Agent()
    old = Future()
    agent._pending_tail = old
    aftercare._register_pending_tail(agent, old)
    current = Future()
    agent._pending_tail = current
    aftercare._register_pending_tail(agent, current)
    old.set_result(None)
    assert aftercare._TAIL_PENDING == [agent]
    current.set_result(None)
    assert aftercare._TAIL_PENDING == []


def test_atexit_path_still_waits_for_pending_future():
    class _SignalFuture(Future):
        entered = None

        def result(self, timeout=None):
            self.entered.set()
            return super().result(timeout=timeout)

    agent = _Agent()
    fut = _SignalFuture()
    fut.entered = threading.Event()
    agent._pending_tail = fut
    aftercare._register_pending_tail(agent, fut)
    waiter = threading.Thread(target=aftercare._wait_pending_tails, daemon=True)
    waiter.start()
    assert fut.entered.wait(2), "atexit 路径没有进入 Future.result 等待"
    fut.set_result(None)
    waiter.join(2)
    assert not waiter.is_alive()
    assert aftercare._TAIL_PENDING == []
