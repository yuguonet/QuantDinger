# -*- coding: utf-8 -*-
"""内核 · 异常分类学（压平自 mimoagent.agents.base 的异常类）。

语义（BaseAgent.run 的退出契约，**不得改**）：
- ``NonTerminatingException``：可恢复，错误文本作为 user 消息回灌后**继续跑**；
- ``TerminatingException``：异常终止，run 返回 ``(类名, 文本)``；
- 正常空闲退出（step 返回 None）不是异常，run 返回 ``("Idle", 最后助手文本)``。
"""
from __future__ import annotations


class NonTerminatingException(Exception):
    """Recoverable condition — the loop continues after showing the message to the model."""


class FormatError(NonTerminatingException):
    """Model output did not match the expected format."""


class TerminatingException(Exception):
    """Abnormal termination — ends the run with a non-``Idle`` status."""


class LimitsExceeded(TerminatingException):
    """Step or cost limit reached."""


class ModelQueryError(TerminatingException):
    """Model query failed unrecoverably."""


class InfraError(TerminatingException):
    """Unrecoverable infrastructure failure (e.g., pod connection timeout)."""


__all__ = [
    "NonTerminatingException",
    "FormatError",
    "TerminatingException",
    "LimitsExceeded",
    "ModelQueryError",
    "InfraError",
]