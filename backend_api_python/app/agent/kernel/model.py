# -*- coding: utf-8 -*-
"""内核 · 模型契约（协议 + 用量统计）。

【职责边界（K2-c）】本文件只保留引擎需要的模型**契约**：`Model` 协议（re-export）
与用量类型 `TokenStats` / `GlobalModelStats`。**provider 选择工厂**
（`get_model` / `get_model_name` / `get_model_class`）已迁到 `runtime/model.py`；
内核不再 import 任何具体模型客户端（`app/agent/models/`），消除 kernel→models 反向依赖。

【易错点】`httpx` 静音在此保留：各 provider 客户端都 import 本模块的 `TokenStats`，
从而触发此处把 httpx 的 INFO 噪音降到 WARNING（否则批量日志被每次请求的
"HTTP Request: POST ..." 刷屏）。
"""
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any

from .protocols import Model

logging.getLogger("httpx").setLevel(logging.WARNING)


@dataclass
class TokenStats:
    """Token usage statistics."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_creation_tokens


class GlobalModelStats:
    """Aggregated model statistics tracker with optional call limit.

    Not a process singleton: the caller decides the aggregation scope by
    creating an instance and injecting it into models via ``shared_stats``
    (e.g. one per batch run). A model without an injected instance only
    tracks its own ``token_stats`` and is subject to no call limit.
    """

    def __init__(self):
        self._input_tokens = 0
        self._output_tokens = 0
        self._cache_read_tokens = 0
        self._cache_creation_tokens = 0
        self._n_calls = 0
        self._lock = threading.Lock()
        self.call_limit = int(os.getenv("MIMOAGENT_GLOBAL_CALL_LIMIT", "0"))
        if self.call_limit > 0 and not os.getenv("MIMOAGENT_SILENT_STARTUP"):
            print(f"Global call limit: {self.call_limit}")

    def add(self, token_stats) -> None:
        """Add a model call with its token stats, checking limits."""
        with self._lock:
            self._input_tokens += token_stats.input_tokens
            self._output_tokens += token_stats.output_tokens
            self._cache_read_tokens += token_stats.cache_read_tokens
            self._cache_creation_tokens += token_stats.cache_creation_tokens
            self._n_calls += 1
        if 0 < self.call_limit < self._n_calls + 1:
            raise RuntimeError(f"Global call limit exceeded: {self._n_calls + 1}")

    @property
    def input_tokens(self) -> int:
        return self._input_tokens

    @property
    def output_tokens(self) -> int:
        return self._output_tokens

    @property
    def cache_read_tokens(self) -> int:
        return self._cache_read_tokens

    @property
    def cache_creation_tokens(self) -> int:
        return self._cache_creation_tokens

    @property
    def total_tokens(self) -> int:
        return self._input_tokens + self._output_tokens + self._cache_read_tokens + self._cache_creation_tokens

    @property
    def n_calls(self) -> int:
        return self._n_calls


# ─── 模型用量读取（契约归属协议，不散落在上层）───────────────────────────
# 【为什么在内核】`token_stats` 是 Model 协议的一部分，读取口径应跟契约同址。
# 上层（llm 观测 / aftercare 落库 / 评估）只调用这三个函数，不再各自 getattr。
# 【易错点】`read_cache_tokens` 的 None 表示「网关未上报」，与真实 0 严格区分：
#   None 一路透到落库即 NULL；写成 0 会把缓存命中率算成 0%。

def read_token_stats(model: Any) -> TokenStats | None:
    """模型实例上的 `token_stats`；没有该属性 → None（调用方按"未上报"处理）。"""
    return getattr(model, "token_stats", None)


def read_total_tokens(model: Any) -> int:
    """累计 total_tokens（含缓存命中）；缺失 → 0。"""
    st = read_token_stats(model)
    if st is None:
        return 0
    return int(getattr(st, "total_tokens", 0) or 0)


def read_cache_tokens(model: Any) -> int | None:
    """前缀缓存命中的 input token（含在 total 内）；未上报/缺失 → None（≠ 真实 0）。"""
    st = read_token_stats(model)
    if st is None:
        return None
    val = getattr(st, "cache_read_tokens", None)
    return None if val is None else int(val)


__all__ = ["Model", "TokenStats", "GlobalModelStats",
           "read_token_stats", "read_total_tokens", "read_cache_tokens"]