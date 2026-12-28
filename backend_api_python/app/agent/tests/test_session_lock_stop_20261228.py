# -*- coding: utf-8 -*-
"""P0-1 残余守卫（2026-12-28）：会话锁等待必须可被"放弃"打断。

三条被守住的契约：
  1. `_acquire_session_lock` 在**本 run 停止位已置**时立刻返回（不再傻等
     `QD_SESSION_LOCK_TIMEOUT`）——否则 MQ 4 个 worker 会被几个弃等线程饿死；
  2. `QD_SESSION_LOCK_TIMEOUT` 到期仍按原语义返回 None（切片轮询没把超时弄丢）；
  3. `run_agent` 直调入口启动即清残留停止位；`_run_sync` 拿到锁后发现已被放弃
     则整轮跳过（不白烧 prefetch + 首个 LLM），锁仍由 finally 释放。

不依赖真实 LLM/数据库：`QDAgentService()` 只建会话字典与锁表。
"""
from __future__ import annotations

import threading
import time

import pytest

from app.agent.qd_service import QDAgentService
from app.agent.message_queue import (clear_stop_run, is_stop_requested_run,
                                     request_stop_run)


@pytest.fixture()
def svc() -> QDAgentService:
    return QDAgentService()


def test_waiter_aborts_immediately_when_stop_requested(svc):
    """停止位已置 ⇒ 不等锁，立刻放弃并回滚在途登记。"""
    sid, rid = "__p0_1_a__", "__p0_1_a_run__"
    lk = svc._session_lock(sid)
    lk.acquire()                      # 模拟僵尸 run 占锁
    request_stop_run(rid)             # 其调用方已墙钟超时
    try:
        t0 = time.monotonic()
        got = svc._acquire_session_lock(sid, run_id=rid)
        elapsed = time.monotonic() - t0
        assert got is None
        assert elapsed < 2.0, "停止位已置却仍在排队（耗时 %.2fs）" % elapsed
        assert sid not in svc._session_inflight, "放弃后必须回滚在途登记"
    finally:
        lk.release()
        clear_stop_run(rid)


def test_lock_timeout_still_honoured(svc, monkeypatch):
    """无停止位 ⇒ 仍按 QD_SESSION_LOCK_TIMEOUT 超时返回 None（轮询不吞超时）。"""
    monkeypatch.setenv("QD_SESSION_LOCK_TIMEOUT", "1")
    sid = "__p0_1_b__"
    lk = svc._session_lock(sid)
    lk.acquire()
    try:
        t0 = time.monotonic()
        got = svc._acquire_session_lock(sid, run_id="__p0_1_b_run__")
        elapsed = time.monotonic() - t0
        assert got is None
        assert 0.8 <= elapsed < 3.0, "超时语义漂移（耗时 %.2fs）" % elapsed
        assert sid not in svc._session_inflight
    finally:
        lk.release()


def test_run_sync_skips_round_when_abandoned_after_lock(svc, monkeypatch):
    """拿到锁后才发现已被放弃 ⇒ 不跑整轮，返回空串且释放锁。"""
    sid, rid = "__p0_1_c__", "__p0_1_c_run__"
    lk = svc._session_lock(sid)

    def _fake_acquire(session_id, run_id=""):
        lk.acquire()
        request_stop_run(str(run_id))     # 竞态窗口：acquire 成功后才置位
        return lk

    monkeypatch.setattr(svc, "_acquire_session_lock", _fake_acquire)
    from app.agent.qd_hooks import bind_run_id
    box = {}

    def _target():
        bind_run_id(rid)                  # 与 run_agent 同口径（同 run_id 继承）
        try:
            box["out"] = svc._run_sync("hi", sid)
        except BaseException as e:        # noqa: BLE001 —— 失败信息带回主线程断言
            box["err"] = e
        finally:
            bind_run_id(None)

    th = threading.Thread(target=_target, daemon=True)
    th.start()
    th.join(10)
    try:
        assert not th.is_alive(), "_run_sync 未在放弃后退出"
        assert "err" not in box, box.get("err")
        assert box.get("out") == ""
        assert not lk.locked(), "finally 必须释放会话锁"
    finally:
        clear_stop_run(rid)


def test_run_agent_clears_stale_stop_flag(monkeypatch):
    """直调入口复用旧 run_id 时，上一轮残留停止位不得秒杀本轮。"""
    from app.agent import agent as _agent_mod
    from app.agent.qd_hooks import bind_run_id

    rid = "__p0_1_stale__"
    seen = {}

    async def _fake_chat(message, session_id=None, **kwargs):
        seen["stopped"] = is_stop_requested_run(rid)

        class _Resp:
            content = "ok"
        return _Resp()

    bind_run_id(rid)                      # 模拟 Flask 线程 ContextVar 跨请求残留
    request_stop_run(rid)
    monkeypatch.setattr(_agent_mod.agent, "chat", _fake_chat)
    try:
        assert _agent_mod.run_agent("hi", session_id="__p0_1_sess__", timeout=5) == "ok"
        assert seen.get("stopped") is False, "启动未清残留停止位（本轮被秒杀）"
    finally:
        bind_run_id(None)
        clear_stop_run(rid)