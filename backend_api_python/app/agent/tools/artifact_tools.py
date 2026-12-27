# -*- coding: utf-8 -*-
"""artifact 取回工具：只在模型明确需要时把一个有界窗口送入上下文。

三种读取方式：
  · 默认 = 原样窗口（JSONL/TXT 按行、其余按 UTF-8 字节游标续读）；
  · `json_path` = 先按 JSON 路径投影子树再裁（大 JSON 只取需要的那一块，
    避免 23KB 结果分十几次滑窗才读完——实测 2026-12-20 一轮 16 次 code_call 全在翻文件）；
  · `json_paths` = 一次取多个子树（逗号/换行分隔），多候选批量核对时省掉逐条往返
    （实测 2026-12-24 选股轮紧凑化后仍串行读 5 次，同一份 artifact 反复开窗）。

⚠ 批量模式的总预算 `max_bytes` 在 N 段间均分（每段下限 1024B），不跨段回填——
  要单段更多预算就直接传 `max_bytes`，别指望某段变短后自动补给其它段。
"""
from __future__ import annotations

from collections import OrderedDict
from typing import Optional
import os
import re
import time

from ._base import ToolResult
from ..runtime.artifacts import read_artifact_text, read_json_subtree
from ..runtime.budget import obs_budget, read_default_bytes

# 单次批量上限：防止模型把几十个路径塞进一次调用把上下文预算吃穿
_MAX_BATCH_PATHS = 16

# 同参数重复读取熔断（学 Claude Code 的 truncation banner：「不要重复同样的调用」）：
# 实测 2026-12-24 一轮里 step6/7/8 三次 read_artifact 参数一字不差（args_sha 相同），
# 白占三次往返与三份等价上下文。窗口外的重复仍放行（compact 后重读是合理需求）。
_REPEAT_WINDOW_SEC = 180
_RECENT_LIMIT = 64
_RECENT_READS: "OrderedDict[tuple, float]" = OrderedDict()


def _is_repeat(key: tuple) -> bool:
    """同参数读取在窗口内重复 → True（内容未变，重复送上下文纯浪费 token）。"""
    now = time.time()
    ts = _RECENT_READS.get(key)
    return bool(ts is not None and now - ts < _REPEAT_WINDOW_SEC)


def _remember_read(key: tuple) -> None:
    """记录一次**成功**读取（M13 修复 2026-12-26：失败不占坑，防失败重试被伪报 repeat）。"""
    now = time.time()
    if key in _RECENT_READS:
        _RECENT_READS.move_to_end(key)
    _RECENT_READS[key] = now
    while len(_RECENT_READS) > _RECENT_LIMIT:
        _RECENT_READS.popitem(last=False)


def _read_subtrees(path: str, paths: list, max_bytes: int) -> str:
    """批量 json_paths：逐段投影 + 均分预算，单段失败不中断（错误随段返回）。"""
    if len(paths) > _MAX_BATCH_PATHS:
        return ToolResult(
            success=False,
            error="json_paths 最多 %d 段（收到 %d），请分批读取"
                  % (_MAX_BATCH_PATHS, len(paths)))
    per = max(1024, int(max_bytes) // len(paths))
    blocks = []
    for i, jp in enumerate(paths, 1):
        try:
            view = read_json_subtree(path, jp, max_bytes=per)
        except (OSError, ValueError, TypeError) as exc:
            blocks.append("## [%d] %s\n<error>%s</error>" % (i, jp, exc))
            continue
        tail = ""
        if view.get("next_byte_offset") is not None:
            tail = "\n(subtree capped: %d of %d bytes)" % (
                view["shown_bytes"], view["subtree_bytes"])
        blocks.append("## [%d] %s\n%s%s" % (i, jp, view["content"], tail))
    return ("<path>%s</path>\n<type>json:subtrees(%d)</type>\n<content>\n%s\n</content>"
            % (path, len(paths), "\n".join(blocks)))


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
    def _env_int(name: str, default: int) -> int:
        try:
            v = int(os.getenv(name, "") or default)
            return v if v > 0 else default
        except (TypeError, ValueError):
            return default

    if max_bytes is None:
        max_bytes = _env_int("QD_ARTIFACT_READ_BYTES", 0) or int(read_default_bytes())
    if not max_lines:
        max_lines = int(obs_budget()["max_lines"]) or 2000
    # 熔断键保留 max_bytes/offset：放宽窗口是**合法续读**（8KB 硬上限下必须放行），
    # 只拦「完全同参」的重复。
    _key = (str(path), int(offset), int(byte_offset), int(max_bytes), int(max_lines),
            str(json_path or "").strip(), str(json_paths or "").strip())
    if _is_repeat(_key):
        return ("<path>%s</path>\n<type>repeat</type>\n<content>\n"
                "(Identical read already performed recently; content unchanged. "
                "Do NOT repeat the same call - use a different json_paths / offset / "
                "max_bytes to fetch different data.)\n</content>" % path)
    _batch = [p.strip() for p in re.split(r"[,\n]", str(json_paths or "")) if p.strip()]
    if len(_batch) > 1:
        _res = _read_subtrees(path, _batch, max_bytes)
        if not (isinstance(_res, ToolResult) and not _res.success):
            _remember_read(_key)
        return _res
    if len(_batch) == 1 and not str(json_path or "").strip():
        json_path = _batch[0]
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
        _out = ("<path>%s</path>\n<type>json:subtree</type>\n<content>\n%s\n%s\n</content>"
                % (path, view["content"], footer))
        _remember_read(_key)
        return _out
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
        if suffix == "json":
            footer += (' Do NOT repeat the same call; request a narrower window instead: '
                       'json_paths="a.b,c.d" (see the [json_paths] line above) '
                       'or a different offset.')
    else:
        footer = "(End of data - total %s records)" % view["total_records"]
    _out = ("<path>%s</path>\n<type>%s</type>\n<content>\n%s\n%s\n</content>"
            % (path, suffix, view["content"], footer))
    _remember_read(_key)
    return _out


__all__ = ["read_artifact"]
