# -*- coding: utf-8 -*-
"""env 解析与去重告警的统一实现（2026-12-08 审计修复④）。

消除 15 份 _env_int / 8 份 _env_float / 4 份 _warn_once 复制粘贴漂移。
统一函数支持所有历史变体（可选 min_value/lo/hi/clamp/log），
调用方按需传参，行为与各自原实现一致。
"""
from __future__ import annotations

import os
import logging
from typing import Any

logger = logging.getLogger(__name__)

_WARNED: set[str] = set()


def _env_int(
    name: str,
    default: int,
    *,
    min_value: int | None = 1,
    lo: int | None = None,
    hi: int | None = None,
    clamp: bool = False,
    log: bool = False,
) -> int:
    """统一 env int 解析。

    min_value=1（默认）→ v <= 0 回 default（chain/* 系列行为）。
    min_value=None → 接受任意整数（market-screener/* 系列行为）。
    lo/hi + clamp=True → 钳位到 [lo, hi]（_deliver 行为）。
    lo/hi + clamp=False → 越界回 default（evaluator 行为）。
    log=True → 解析失败/越界时打 warning。
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
    except ValueError:
        if log:
            logger.warning("[env] %s=%r 非法整数, 回退 %d", name, raw, default)
        return default
    if min_value is not None and v < min_value and not clamp:
        return default
    if lo is not None and hi is not None:
        if clamp:
            return max(lo, min(hi, v))
        if not lo <= v <= hi:
            if log:
                logger.warning("[env] %s=%d 越界[%d,%d], 回退 %d", name, v, lo, hi, default)
            return default
    return v


def _env_float(name: str, default: float, *, min_value: float | None = 0.0,
               log: bool = False) -> float:
    """统一 env float 解析。空/非法 → default。

    min_value=0.0（默认）→ v <= 0 回 default（c3p/calib_feed _series行为）。
    min_value=None → 接受任意浮点（market-screener 系列行为）。
    log=True → 解析失败时打 warning。
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        if log:
            logger.warning("[env] %s=%r 非法浮点, 回退 %f", name, raw, default)
        return default
    if min_value is not None and v <= min_value:
        return default
    return v


def _warn_once(key: str, msg: str, *args: Any) -> None:
    """同类消息只警告一次（key 去重）；**每次调用都累计 degraded 计数**（P1-5）。

    缺陷分析 P1-5：warn-once 后持续性故障只剩一声告警、之后静默；观测链路自身
    故障不可察觉。现改为「warn-once + 计数」：日志仍只响一次（防刷屏），但
    `utils.health.record_degraded` 每次调用都累计，健康度落 `tmp/health.json`。
    """
    try:
        from . import health as _health
        _detail = ""
        try:
            _detail = (msg % args) if args else str(msg)
        except Exception:
            _detail = str(msg)
        _health.record_degraded("warn_once:" + str(key)[:80], _detail)
    except Exception:
        pass
    if key in _WARNED:
        return
    _WARNED.add(key)
    try:
        logger.warning(msg, *args)
    except Exception:
        pass