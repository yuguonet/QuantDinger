# -*- coding: utf-8 -*-
"""artifact 取回工具：只在模型明确需要时把一个有界窗口送入上下文。"""
from __future__ import annotations

from typing import Optional

from ._base import ToolResult
from ..runtime.artifacts import read_artifact_text


def read_artifact(path: str, offset: int = 1, byte_offset: int = -1,
                  max_bytes: Optional[int] = None, max_lines: int = 100):
    """读取工具/code_call 已落盘 artifact 的一个窗口，而非把原文整份塞入上下文。

    Output-Kind: reference

    Args:
        path: observe 或 code_call 返回的 artifact 绝对路径；也接受 artifact 根内相对路径。
        offset: JSONL/TXT 的 1-based 起始行，默认 1；显式 byte_offset 时改用字节模式。
        byte_offset: 0-based UTF-8 边界字节游标；长文本用 footer 的 next_byte_offset 续读。
        max_bytes: 本次最多返回的原始字节；未指定继承 QD_OBS_MAX_BYTES，受读取硬上限约束。
        max_lines: JSONL 单次最多行数，默认 100；字节预算仍然优先。

    Returns:
        带 path/类型/真实 footer 的有界文本窗口；失败时返回 ToolResult(success=False)。
    """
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
