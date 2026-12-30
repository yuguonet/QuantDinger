# -*- coding: utf-8 -*-
"""artifact 取回工具薄包装（窗口/批量/重复熔断能力在 `runtime/artifact_view.py`）。

四层分工：artifact 读取能力与策略在组件层；这里只保留模型可见的 `read_artifact`
工具函数（schema/docstring）与 ToolResult 错误映射。
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from ._base import ToolResult
from ._observe import _resolve_run_id
from ..runtime.artifact_view import ArtifactViewError, read_artifact_window
from ..runtime.artifacts import artifact_run_dir
from ..runtime.workspace import workspace_root


def read_artifact(path: str, offset: int = 1, byte_offset: int = -1,
                  max_bytes: Optional[int] = None, max_lines: int = 0,
                  json_path: str = "", json_paths: str = ""):
    """读取工具/code_call 已落盘 artifact 的一个窗口，而非把原文整份塞入上下文。

    Output-Kind: reference

    ★ 定向读取应当"一次给足"（2026-12-21）：默认窗口从 2KB 提到 8KB
      （`QD_ARTIFACT_READ_BYTES`，与硬上限 `QD_OBS_READ_MAX_BYTES` 同值，避免
      "设了却被夹"的迷惑），`max_lines` 未指定时按 `QD_OBS_MAX_LINES`（默认 2000）。
      此前默认 2KB 让 20KB 的涨停池要读 10 次，白烧 8-10 个步数配额（实盘一次
      会话因此触发 step_wrapped）。**observe() 的初显窗口仍是 2KB，不受影响**
      —— 两者语义不同：初显要克制，定向读要够用。

    Args:
        path: observe 或 code_call 返回的 artifact 绝对路径；也接受 artifact 根内相对路径。
        offset: JSONL/TXT 的 1-based 起始行，默认 1；显式 byte_offset 时改用字节模式。
        byte_offset: 0-based UTF-8 边界字节游标；长文本用 footer 的 next_byte_offset 续读。
        max_bytes: 本次最多返回的原始字节；未指定时用 `QD_ARTIFACT_READ_BYTES`（默认 8192），
            json_path 模式默认给到读取硬上限 QD_OBS_READ_MAX_BYTES。
        max_lines: JSONL 单次最多行数；0=用 `QD_OBS_MAX_LINES`（默认 2000）。字节预算仍然优先。
        json_path: JSON 子树路径（点分 + 可选 [下标]，如 `data.002888.technical`
            或 `data.002888.news[0]`）；给空则按原样窗口读取。路径不存在时报错并
            列出该层可用键，直接换正确路径即可，不必再猜。
        json_paths: 批量子树路径（逗号或换行分隔，最多 16 段），一次返回多段
            （多候选核对时用，避免对同一 artifact 反复调用）。给值时忽略 json_path；
            单段失败不影响其它段。总预算按段均分。

    Returns:
        带 path/类型/真实 footer 的有界文本窗口；失败时返回 ToolResult(success=False)。
    """
    # Codex 风格工作区：允许模型传相对工作区的 data/x.json（等价于先 cd workspace）。
    try:
        _p = Path(str(path or "").strip())
        if not _p.is_absolute():
            _rid = _resolve_run_id(None)
            _cands = [workspace_root(_rid, create=False) / _p,
                      artifact_run_dir(_rid, create=False) / _p]
            for _c in _cands:
                if _c.is_file():
                    path = str(_c)
                    break
    except Exception:
        pass
    try:
        return read_artifact_window(
            path, offset=offset, byte_offset=byte_offset, max_bytes=max_bytes,
            max_lines=max_lines, json_path=json_path, json_paths=json_paths)
    except ArtifactViewError as e:
        return ToolResult(success=False, error=str(e), metadata={"correctable": True})


__all__ = ["read_artifact"]
