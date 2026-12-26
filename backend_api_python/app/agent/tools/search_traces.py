# -*- coding: utf-8 -*-
"""search_traces —— 按关键词检索近期运行轨迹（W-15，2026-12-26）。

【为什么需要它】`traces/qd_agent_runs.jsonl` 是每次 run 的事件审计流（工具调用、
错误、状态、prefetch 留痕…）。此前只有人肉 grep 才能回溯"上一轮为什么失败/走没走
某工具"，模型自己无法查证，只能凭记忆瞎猜。本工具把这份台账**只读**地暴露给模型，
支撑"先查历史再决策"，也让失败归因（W-14）有据可循。

【数据边界】
  · 只读，绝不写 trace；写口仍是 TraceAdapter / _observe 台账。
  · trace 含用户问句等正文——本工具按"用户显式要求检索"语义返回，但每条记录做了
    定长截断（避免把整段正文灌回上下文），超长字段裁到 `_FIELD_CLIP` 字符。
  · 文件不存在 / 无命中 → 返回空表 + reason，fail-open，不抛异常打断 agent。

【路径口径】复用 `paths.anchored_path("QD_TRACE_DIR", "traces")`——与 TraceAdapter
落盘同一锚点（见 paths.py 注释：不同 CWD 会落到两个文件的历史坑）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List

from ._base import ToolResult
from ..paths import anchored_path

_TRACE_FILE = "qd_agent_runs.jsonl"
_FIELD_CLIP = 240                     # 单字段截断（防正文灌回上下文）


def _trace_path():
    """trace 事件流文件（锚定 AGENT_ROOT；QD_TRACE_DIR 可覆盖目录）。"""
    return anchored_path("QD_TRACE_DIR", "traces") / _TRACE_FILE


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _clip(v: Any) -> Any:
    """字符串字段定长截断（非字符串原样返回）。"""
    if isinstance(v, str) and len(v) > _FIELD_CLIP:
        return v[:_FIELD_CLIP] + "…"
    return v


def _compact(e: dict) -> dict:
    """一条事件 → 精简记录（保留审计关键字段，长文本裁剪）。"""
    keep = ("ts", "time", "run_id", "session_id", "event", "tool", "status",
            "error", "exc", "reason", "step", "kind", "decision", "action")
    out: Dict[str, Any] = {k: _clip(e.get(k)) for k in keep if k in e}
    if not out:                                  # 无已知字段 → 退化为裁剪后的全量
        out = {k: _clip(v) for k, v in e.items()}
    return out


def search_traces(query: str = "", kind: str = "", limit: int = 20) -> Any:
    """按关键词检索近期运行轨迹（trace 事件流），用于回溯失败/工具调用/状态变更。

    检索语义：`query` 按空白切成多个关键词，**全部命中**（AND，大小写不敏感）
    才算匹配；`query` 为空则按 `kind` 过滤后返回最近的记录。`kind` 是事件类型
    过滤（如 `tool_call` / `tool_banned` / `step_error` / `prefetch`，前缀匹配）。

    Args:
        query: 关键词（可多词，空格分隔；空则不过滤内容）
        kind: 事件类型过滤（事件名或其前缀；空则不限）
        limit: 最多返回条数（受环境变量 QD_TRACE_SEARCH_MAX 封顶）

    Returns:
        {"count": N, "matches": [{ts, run_id, event, tool, status, ...}, ...],
         "scanned": 扫描行数, "reason": 说明}
    """
    cap = max(1, _env_int("QD_TRACE_SEARCH_MAX", 50))
    limit = min(max(1, int(limit or 20)), cap)
    max_lines = max(100, _env_int("QD_TRACE_SEARCH_LINES", 5000))
    path = _trace_path()
    if not path.is_file():
        return ToolResult(success=False, error=f"trace 文件不存在: {path}")
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    except Exception as e:                       # noqa: BLE001 —— 读侧 fail-open
        return ToolResult(success=False, error=f"读取 trace 失败: {e}")
    tokens: List[str] = [t.lower() for t in str(query or "").split() if t]
    kd = str(kind or "").strip().lower()
    matches: List[dict] = []
    # 倒序扫描（最近的在前），凑够 limit 即停
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if not isinstance(e, dict):
            continue
        ev = str(e.get("event") or "").lower()
        if kd and not ev.startswith(kd):
            continue
        if tokens:
            hay = line.lower()
            if not all(t in hay for t in tokens):
                continue
        matches.append(_compact(e))
        if len(matches) >= limit:
            break
    reason = ("无命中" if not matches
              else f"命中 {len(matches)} 条（扫描最近 {len(lines)} 行）")
    return {"count": len(matches), "matches": matches,
            "scanned": len(lines), "reason": reason}