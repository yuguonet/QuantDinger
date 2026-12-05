# -*- coding: utf-8 -*-
"""会话命名与写侧分桶（P2，2026-12-03）。

背景（实测 2026-12-03）：`qd_agent_messages` 中 session_id='default' 累计 357 条，
最近一条仍在产生，且内容混杂三类：
  · 定时播报（同一句「现在买什么股?」每 5 分钟一条）；
  · 自选股操作（「将重点关注的股放到自选股中」）；
  · 交互问答（「300324 该如何防守?如何进攻?」）。
根因：`message_queue.submit()` / CLI / `run_agent()` 三处入口的**默认会话名都是
同一个 'default'**，而定时播报以独立短进程（新起 Python 进程 → 新 MQ → CLI 默认
会话）触发，于是与交互问答写进同一个历史桶。读取侧即便按 session 过滤，写入侧
先污染了单一事实源。

分桶规则（本模块是唯一真源）：
  · 空 / None / legacy 'default' → **派生独立桶**，绝不落共享桶；
  · `cron:<job_id>`（定时任务 worker 已产）→ 原样保留；
  · `user:<ns>:<sid>`（Web 多用户命名空间）→ 原样保留；
  · `cli:<pid>`（交互 CLI 进程级：同一进程多轮共享，跨进程隔离）；
  · 其余显式名 → 原样保留。

只依赖标准库，避免与 agent/message_queue 形成循环 import。
"""
from __future__ import annotations

import os
import uuid

#: 历史共享桶名（保留常量用于识别与迁移提示，但**不再作为新写入的落点**）。
LEGACY_DEFAULT = "default"


def adhoc_session(prefix: str = "adhoc") -> str:
    """派生一次性独立桶（形如 adhoc:1a2b3c4d5e6f），用于未指定会话的一次性执行。"""
    return f"{prefix}:{uuid.uuid4().hex[:12]}"


def cli_session(pid: int = None) -> str:
    """交互 CLI 的进程级会话：同一进程多轮共享历史，跨进程（含定时播报短进程）隔离。"""
    return f"cli:{int(pid or os.getpid())}"


def normalize_session_id(session_id, *, source: str = "adhoc") -> str:
    """把入口传入的会话名规范成安全桶名。

    Args:
        session_id: 调用方传入的会话名（可能 None / "" / "default"）。
        source: 派生桶前缀（如 "adhoc" / "cron"），仅在该值需要派生时使用。

    Returns:
        可直接用于 memory 写入与锁分区的会话名；空值与 legacy 'default' 一律
        派生为 `"<source>:<uuid12>"`，保证互不串桶。
    """
    if isinstance(session_id, str):
        sid = session_id.strip()
    else:
        sid = session_id
    if not sid or sid == LEGACY_DEFAULT:
        return adhoc_session(source)
    return str(sid)