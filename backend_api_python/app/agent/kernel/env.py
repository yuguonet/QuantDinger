# -*- coding: utf-8 -*-
"""内核 · 环境契约（抽象 + 传输错误类型）。

【职责边界（K2-c）】内核只定义 `Environment` 抽象与 `TransportError` 控制异常；
具体 `LocalEnvironment` 实现（Windows/Git-Bash 补丁、PATH 前置、`get_environment`
工厂）已迁到 `runtime/env.py`。构建与注入由调用方完成：`qd_service` 用
`runtime.env.get_environment` 构造环境实例后，作为 `env` 参数注入 agent ——
内核的执行循环只面向 `Environment` 协议，不构造具体环境。

【依赖方向】runtime.env → kernel.env（导入本文件的 TransportError）；本文件
**不** import runtime，避免环。
"""
from .protocols import Environment


class TransportError(RuntimeError):
    """Env exec stream transport failure — unrecoverable infrastructure issue.

    Raised by an ``Environment.execute()`` when the transport cannot be
    established or is interrupted mid-transfer.
    """


__all__ = ["Environment", "TransportError"]