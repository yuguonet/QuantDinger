"""
Memory 记忆系统

管理 Agent 的对话历史，支持多种后端。

注：RedisMemory 后端已退役归档（del/memory_redis_retired_20270101/）——
全仓无任何实例化调用，属未接入的死代码。当前活跃后端为
LocalMemory（进程内）与 PostgresMemory（持久化）。
"""
from .base import MemoryBase, MemoryMessage
from .local_memory import LocalMemory
from .postgres_memory import PostgresMemory

__all__ = ["MemoryBase", "MemoryMessage", "LocalMemory", "PostgresMemory"]
