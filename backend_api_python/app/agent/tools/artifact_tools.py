# -*- coding: utf-8 -*-
"""artifact 取回工具：只在模型明确需要时把一个有界窗口送入上下文。

两种读取方式：
  · 默认 = 原样窗口（JSONL/TXT 按行、其余按 UTF-8 字节游标续读）；
  · `json_path` = 先按 JSON 路径投影子树再裁（大 JSON 只取需要的那一块，
    避免 23KB 结果分十几次滑窗才读完——实测 2026-12-20 一轮 16 次 code_call 全在翻文件）。
"""
from __future__ import annotations

from typing import Optional
import os

from ._base import ToolResult
from ..runtime.artifacts import read_artifact_text, read_json_subtree


def read_artifact(path: str, offset: int = 1, byte_offset: int = -1,
                  max_bytes: Optional[int] = None, max_lines: int = 0,
                  json_path: str = ""):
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

    Returns:
        带 path/类型/真实 footer 的有界文本窗口；失败时返回 ToolResult(success=False)。
    """
    def _env_int(name: str, default: int) -> int:
        try:
            v = int(os.getenv(name, "") or default)
            return v if v > 0 else default
        except (TypeError, ValueError):
            return default

    if max_bytes is None:
        max_bytes = _env_int("QD_ARTIFACT_READ_BYTES", 8192)
    if not max_lines:
        max_lines = _env_int("QD_OBS_MAX_LINES", 2000)
    if str(json_path or "").strip():
        try:
            view = read_json_subtree(path, json_path, max_bytes=max_bytes)
        except (OSError, ValueError, TypeError) as exc:
            return ToolResult(success=False, error=f"json_path 读取失败: {exc}")
        if view.get("next_byte_offset") is not None:
            footer = ("(JSON subtree capped: showing %d of %d bytes. "
                      "Use a deeper json_path or raise max_bytes to continue.)"
                      % (view["shown_bytes"], view["subtree_bytes"]))
        else:
            footer = "(End of subtree - %d bytes)" % view["subtree_bytes"]
        return ("<path>%s</path>\n<type>json:subtree</type>\n<content>\n%s\n%s\n</content>"
                % (path, view["content"], footer))
    try:
        view = read_artifact_text(path, offset=offset, byte_offset=byte_offset,
                                  max_bytes=max_bytes, max_lines=max_lines)
    except (OSError, ValueError, TypeError) as exc:
        return ToolResult(success=False, error=f"artifact 读取失败: {exc}")
    suffix = path.rsplit(".", 1)[-1].lower() if "." in path else "text"
    if view.get("next_offset") is not None:
        footer = "(Output capped. Use read_artifact offset=%s to continue.)" % view["next_offset"]
    elif view.get("next_byte_offset") is not None:
        footer = "(Output capped. Use read_artifact byte_offset=%s to continue.)" % view["next_byte_offset"]
    else:
        footer = "(End of data - total %s records)" % view["total_records"]
    return ("<path>%s</path>\n<type>%s</type>\n<content>\n%s\n%s\n</content>"
            % (path, suffix, view["content"], footer))


__all__ = ["read_artifact"]
