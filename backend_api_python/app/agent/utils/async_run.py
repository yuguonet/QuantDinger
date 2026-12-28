# -*- coding: utf-8 -*-
"""utils/async_run.py — 协程在专用线程里自带 event loop 执行（超时只 join，不 cancel）。

【解决什么（P0-1，2026-12-28）】两个同步入口（`agent.run_agent` / `message_queue`
worker）原先各自在**调用线程**上 `new_event_loop()` + `run_until_complete(wait_for(...))`，
并在 `finally: loop.close()`。实测后果有两条：

  ① `chat` 内部是 `await asyncio.to_thread(self._run_sync)`；超时后 `wait_for` 只取消
     等待侧，`to_thread` 的工作线程仍在跑整轮（继续写记忆/决策），而它完成时要回到
     **已被 close 的 loop** 上落 future ⇒ `Event loop is closed` 噪音 + future 悬空。
  ② 调用线程自建的 loop 被关闭后，同线程后续复用者拿到的是关掉的 loop。

【修法】协程交**专用 daemon 线程**：该线程自建 loop、跑完自关（loop 与协程严格同域，
不再有关掉别人在用 loop 的问题）；调用线程只 `join(timeout)`。超时 ⇒ 调用方置本 run
停止位（`request_stop_run`，由 run 在步边界协作自停）+ 提前返回，不 cancel 别人的协程。

【易错点】
  · 必须 `contextvars.copy_context()`：run_id/session 绑定是 ContextVar（qd_hooks），
    新线程不继承调用线程上下文；不复制就会在 `_run_sync` 里重新分配 run_id，与
    `_register_active` 登记的 id 不一致（停止位落空）。
  · 线程必须 daemon：超时后调用方提前返回、孤儿 run 仍在跑，非 daemon 会阻塞进程退出。
  · `timeout<=0` = 不超时（与 `run_agent(timeout=0)` 语义一致），join 到底。
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from typing import Callable, Tuple

logger = logging.getLogger(__name__)


def run_coro_blocking(
    coro_factory: Callable[[], object],
    timeout: float = 0.0,
    thread_name: str = "qd-async-run",
) -> Tuple[bool, object, BaseException | None]:
    """在专用线程里跑协程，返回 `(是否跑完, 返回值, 异常)`。

    Args:
        coro_factory: 无参可调用，**在专用线程内**被调用以创建协程。
        timeout: 等待秒数；<=0 表示一直等到跑完。
        thread_name: 线程名（排查用）。

    Returns:
        (True, value, None)   正常跑完；
        (True, None, exc)     协程抛异常（原样返回，调用方决定 raise/吞）；
        (False, None, None)   join 超时 —— 协程仍在专用线程里跑，调用方应置停止位。
    """
    box: dict = {}
    ctx = contextvars.copy_context()   # 见文件头「易错点①」

    def _target() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            box["value"] = loop.run_until_complete(coro_factory())
        except BaseException as e:     # noqa: BLE001 —— 原样交回调用线程判定
            box["error"] = e
        finally:
            # loop 与本协程严格同域：协程结束后才关。
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except BaseException:      # noqa: BLE001 —— 关停异常不影响结果回传
                pass
            try:
                asyncio.set_event_loop(None)
            except BaseException:      # noqa: BLE001
                pass
            loop.close()

    th = threading.Thread(target=ctx.run, args=(_target,), daemon=True,
                          name=thread_name)
    th.start()
    th.join(None if timeout <= 0 else float(timeout))
    if th.is_alive():
        return False, None, None
    return True, box.get("value"), box.get("error")