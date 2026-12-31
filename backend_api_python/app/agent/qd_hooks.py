# -*- coding: utf-8 -*-
"""会话钩子表 —— run 生命周期内的外部注入点（事件回调 / 每步检查 / 中断探针）。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。承载原先混在执行核里的钩子注册与
线程局部绑定。

【为什么用 ContextVar + 全局表两层（F7，2026-10-17 由 threading.local 改）】
run 跑在 `to_thread` 出来的工作线程里，而注册者是请求线程 ⇒ **同一个
session_id 可能并发**、且线程会复用（线程池）。若只存 session_id 到线程局部
（threading.local），线程复用时可能残留**上一次**的 session_id（张冠李戴）。
`ContextVar` 配合 `asyncio.to_thread` 的 `copy_context()`：绑定随上下文进工作
线程、每次调用都是新副本 ⇒ 不串号、并发任务间天然隔离。全局表仅作「活跃会话
索引」（按 session_id 存钩子字典）；`bind_run_session(session_id)` 仍保留，
用于换线程/换任务后重新绑定。

【对外 API 名】与退役的 `agents/task_agent.py` 保持一致，`message_queue` 只需
换 import 行。三个语义：
  · event_cb    —— 过程事件（→ SSE 推送给前端）
  · step_checks —— 每步开头检查，**可抛错中止**（异常原样上抛，由调用方收口）
  · probes      —— 工具派发前中断探针（命中转 `_ProbeInterrupt` 终止 run）

易错点：`_hooks_now()` 返回的是**表内字典本身**（不是拷贝），
`run()` 往里写 `active_agent` 就是靠这个。别改成返回拷贝，否则
`run()` 的 `finally` 清理会失效（active_agent 永远在表里）。
"""
from __future__ import annotations

import contextvars
import threading
from typing import Optional

from .errors import TerminatingException
from .log import logger


class _UserInterruptError(RuntimeError):
    """用户协作中断（Ctrl+C / request_stop），P4-3（2026-12-14）从 message_queue
    局部类提模块级——qd_agent 探针 except 用 isinstance 而非字符串匹配契约。"""


class _ProbeInterrupt(TerminatingException):
    """探针命中（用户停止）→ 终止 run，状态名即类名。

    ★ 类名即契约：`qd_service.py:496` 用 `status == "_ProbeInterrupt"` 匹配，
    改名必须同步改那里。
    """


# P1-1（2026-12-15）：钩子表键 session_id → run_id（根治并发会话误覆盖——
# run B 注册/注销不再伤同会话 run A）；_run_id 为 P1-1 主键，session 旧键保回退
# （未绑 run_id 的旧路径仍可查，行为冻结）。
_HOOKS: dict = {}          # run_id(主) / session_id(回退) -> {event_cb, step_checks, probes, active_agent}
# _HOOKS 受 _HOOKS_LOCK 互斥保护
_HOOKS_LOCK = threading.Lock()
# 当前上下文的会话绑定（F7）：ContextVar 而非 threading.local。
_RUN_SESSION: contextvars.ContextVar = contextvars.ContextVar(
    "qd_hooks_session", default=None)


def bind_run_session(session_id: str) -> None:
    """把当前上下文绑定到 session_id（换线程/换任务后必须重新绑）。None ⇒ 解绑。"""
    _RUN_SESSION.set(str(session_id) if session_id else None)


def register_run_hooks(session_id: str, *, event_cb=None, step_checks=None, probes=None) -> None:
    """注册钩子——P1-1 键 run_id（未绑 run_id 的旧路径回落 session 键，行为冻结）。"""
    with _HOOKS_LOCK:
        key = str(current_run_id() or session_id or "")
        _HOOKS[key] = {
            "event_cb": event_cb,
            "step_checks": list(step_checks or ()),
            "probes": list(probes or ()),
        }


def unregister_run_hooks(session_id: str) -> None:
    """注销钩子——P1-1 按 run_id（未绑则 session 回退键），删本 run 键不伤邻居 run。"""
    with _HOOKS_LOCK:
        key = str(current_run_id() or session_id or "")
        _HOOKS.pop(key, None)


def _hooks_now() -> dict:
    """当前上下文绑定的钩子——P1-1 主键 run_id（current_run_id），未绑回落
    session_id（行为冻结：旧路径仍可查）。均未绑定 → 空字典（钩子点 no-op）。"""
    rid = current_run_id()
    if rid is not None:
        with _HOOKS_LOCK:
            h = _HOOKS.get(str(rid))
            if h is not None:
                return h
    sid = _RUN_SESSION.get()
    if sid is None:
        return {}
    with _HOOKS_LOCK:
        return _HOOKS.get(sid) or {}


def current_session_id() -> Optional[str]:
    """当前上下文绑定的 session_id（未绑定 → None）。

    F7：对外暴露绑定读取入口，替代原先外部直接读 `_HOOKS_LOCAL.session_id`
    （threading.local 私有属性）。调用方自行决定 None 的回落（如 qd_aftercare
    用 "default"）。
    """
    return _RUN_SESSION.get()


# ── R3：per-turn run 标识（turn = 一次 chat()）─────────────────────────────────
# 旧：run_id = session（同会话多轮共用一个台账，对拍把不同轮混在一起）。R3：`<session>_<turn>`。
# turn 用**进程内全局单调计数**（一次 chat() 递增一次，thread-safe；不按 session 重置，
# 避免同会话相邻两轮撞同名）。完整 run_id 绑到 ContextVar，observe() 与 aftercare 同源读取
# ⇒ 对拍 run_id 与 tool_io 台账必一致。
_RUN_ID: contextvars.ContextVar = contextvars.ContextVar("qd_hooks_run_id", default=None)
_TURN_LOCK = threading.Lock()
_TURN_SEQ = [0]


def next_run_turn() -> int:
    """分配下一个 turn 序号（一次 chat() 调用一次，全局单调）。"""
    with _TURN_LOCK:
        _TURN_SEQ[0] += 1
        return _TURN_SEQ[0]


def bind_run_id(run_id: Optional[str]) -> None:
    """把当前上下文绑定到完整 run_id（`<session>_<turn>`）；空 ⇒ 解绑。"""
    _RUN_ID.set(str(run_id) if run_id else None)


def current_run_id() -> Optional[str]:
    """当前上下文绑定的完整 run_id（未绑定 → None，调用方回落 session 旧口径）。"""
    return _RUN_ID.get()


def ensure_run_id(session_id: str) -> str:
    """沿用调用方的 run_id；直调入口没有绑定时才分配本地 turn ID。"""
    run_id = current_run_id()
    if run_id:
        return run_id
    run_id = f"{session_id}_{next_run_turn()}"
    bind_run_id(run_id)
    return run_id


# ── run 级停止位（2026-12-31 从 message_queue.py 迁入）─────────────────────
# 停止位是 **run 粒度**（不是 session 粒度）：每个 submit 分配一个 run_id，停止位
# 登记在 run_id 上。原因——同会话可并发多个 run（多标签页 / cron 多 job），若按
# session 登记，一个 run 超时 `request_stop(session)` 会把同会话**其他正常运行的
# run 一并误杀**（审计 A-02「误杀邻居」）。
# 映射：_active[run_id] = session_id（worker 拉到任务时登记、结束时注销），供
# `request_stop(session)` 把"用户停会话"翻译成"停该会话当前所有活跃 run"——
# 已结束 / 尚未开始的 run 不受影响（既不误杀邻居，也不会因新任务启动把停止位误留）。
_STOP_RUNS: set = set()              # 已请求停止的 run_id
_ACTIVE_RUNS: dict = {}              # run_id -> session_id（当前正在执行的任务）
_STOP_LOCK = threading.Lock()


def request_stop(session_id: str) -> None:
    """停止指定会话**当前正在执行**的所有任务（按 run 粒度，互不误杀）。

    任何终端都可以调用：CLI Ctrl+C / Flask 端点 / Cron。把 session 翻译成当前活跃
    run 后登记停止位；已结束或尚未开始的 run 不受影响。
    """
    if not session_id:
        return
    with _STOP_LOCK:
        targets = [rid for rid, sid in _ACTIVE_RUNS.items() if sid == str(session_id)]
        _STOP_RUNS.update(targets)
    logger.warning("[QD] 已请求停止会话 %s 的当前任务（run=%s）", session_id, targets)


def request_stop_run(run_id: str) -> None:
    """停止单个 run（worker 超时分支用：只停自己的 run，不波及其他）。"""
    if not run_id:
        return
    with _STOP_LOCK:
        _STOP_RUNS.add(str(run_id))


def clear_stop_run(run_id: str) -> None:
    """清除单个 run 的停止位（任务真正开始执行时调用，防止残留位误杀新任务）。"""
    with _STOP_LOCK:
        _STOP_RUNS.discard(str(run_id))


def is_stop_requested_run(run_id: str) -> bool:
    with _STOP_LOCK:
        return str(run_id) in _STOP_RUNS


def is_session_stop_requested(session_id: str) -> bool:
    """是否有**活跃** run 属于该会话且已被请求停止（供 CLI 轮询判定）。

    已结束 run 已注销 active ⇒ 返回 False，避免把历史停止位误判为"仍在停"。
    """
    sid = str(session_id)
    with _STOP_LOCK:
        return any(s == sid and rid in _STOP_RUNS for rid, s in _ACTIVE_RUNS.items())


def _register_active(run_id: str, session_id: str) -> None:
    with _STOP_LOCK:
        _ACTIVE_RUNS[str(run_id)] = str(session_id)


def _clear_active(run_id: str) -> None:
    with _STOP_LOCK:
        _ACTIVE_RUNS.pop(str(run_id), None)
