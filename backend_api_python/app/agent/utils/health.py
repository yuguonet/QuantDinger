# -*- coding: utf-8 -*-
"""utils/health.py — fail-open 降级/失败计数 + 健康度落盘（P1-5，2026-12-28）。

【为什么需要（缺陷分析 P1-5）】全仓 fail-open 是合理取向，但 `_warn_once` 按 key
去重后**只响一次**，持续性故障（trace 落盘失败 / 记忆写入失败 / resolver 故障…）
之后完全静默。对一个靠 trace/claims/cases 喂学习的系统，观测链路自身故障静默 =
学习数据污染且不可察觉。本模块给所有 fail-open 汇点一个**进程内累计计数**，并把
快照落 `tmp/health.json`（哪怕只用于事后排查）。

【边界】
  · 自身完全 fail-open：任何异常吞掉，绝不反向拖垮主链；
  · 不改变任何 fail-open 语义，只增加可观测性；
  · 写入节流：同进程内按 `QD_HEALTH_FLUSH_SEC`（默认 5 秒）落盘一次，避免热路径
    持续失败时每次调用都写盘；
  · 落盘用 tmp + `os.replace` 原子替换，避免读方看到半份 JSON。

用法：
    from app.agent.utils.health import record_degraded, snapshot
    record_degraded("component:key", "detail")
    snapshot()   # {"updated_at": ..., "degraded": {key: {count, first_ts, last_ts, last_detail}}}
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict

_LOCK = threading.Lock()
_COUNTS: Dict[str, Dict[str, Any]] = {}
_LAST_FLUSH = [0.0]


def _health_path() -> Path:
    try:
        from ..paths import AGENT_ROOT
        return Path(AGENT_ROOT) / "tmp" / "health.json"
    except Exception:
        return Path(__file__).resolve().parents[1] / "tmp" / "health.json"


def _flush_interval() -> float:
    try:
        from ..agent_config import ObserveConfig
        return float(ObserveConfig.from_env().health_flush_sec)
    except Exception:
        return 5.0


def _snapshot_locked() -> Dict[str, Any]:
    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "degraded": {k: dict(v) for k, v in sorted(_COUNTS.items())},
    }


def _write(snap: Dict[str, Any]) -> None:
    try:
        p = _health_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def record_degraded(component: str, detail: str = "") -> None:
    """累计一次降级/失败（component 归组；detail 只保留最近一条样本）。永不抛。"""
    try:
        key = str(component or "unknown")[:120]
        now = time.time()
        with _LOCK:
            row = _COUNTS.get(key)
            if row is None:
                row = _COUNTS[key] = {
                    "count": 0, "first_ts": now, "last_ts": now, "last_detail": ""}
            row["count"] += 1
            row["last_ts"] = now
            if detail:
                row["last_detail"] = str(detail)[:200]
            if now - _LAST_FLUSH[0] < _flush_interval():
                return
            _LAST_FLUSH[0] = now
            snap = _snapshot_locked()
        _write(snap)
    except Exception:
        pass


def snapshot() -> Dict[str, Any]:
    """当前进程内降级计数快照（只读；不触发落盘）。"""
    with _LOCK:
        return _snapshot_locked()


def reset() -> None:
    """清空计数与节流状态（测试用）。"""
    with _LOCK:
        _COUNTS.clear()
        _LAST_FLUSH[0] = 0.0
