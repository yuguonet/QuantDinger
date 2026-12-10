# -*- coding: utf-8 -*-
"""_jsonl — chain 侧 JSONL 读写统一入口（实现已上移到 `utils/jsonl_io`，S2 2026-12-10）。

保留本模块只为**不破坏既有 `from ._jsonl import read_jsonl` 调用点**（aggregator/
context_frame 等）。实现与完整契约见 `app/agent/utils/jsonl_io.py`：
跨线程 + 跨进程文件锁、tmp+fsync+os.replace 原子写、RMW 与 append 并发安全。
"""
from __future__ import annotations

from ..utils.jsonl_io import (  # noqa: F401  —— 再导出保持向后兼容
    append_jsonl,
    file_lock,
    read_jsonl,
    update_jsonl,
    write_jsonl_atomic,
)

__all__ = [
    "read_jsonl", "write_jsonl_atomic", "update_jsonl", "append_jsonl", "file_lock",
]
