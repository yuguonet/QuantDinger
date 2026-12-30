# -*- coding: utf-8 -*-
"""artifact_view —— read_artifact 的窗口读取组件（2026-12-29 从 tools/artifact_tools.py 下沉）。

四层分工：窗口选择/批量 json_paths/同参重复熔断是能力（本组件）；`tools/artifact_tools.py`
只保留模型可见的 read_artifact 工具函数与 schema/错误映射。
"""
from __future__ import annotations

import os
from collections import OrderedDict
from typing import Optional
import re
import time

from .artifacts import read_artifact_text, read_json_subtree
from ..agent_config import ObserveConfig

# 单次批量上限：防止模型把几十个路径塞进一次调用把上下文预算吃穿
_MAX_BATCH_PATHS = 16

# 同参数重复读取熔断（学 Claude Code 的 truncation banner：「不要重复同样的调用」）：
# 实测 2026-12-24 一轮里 step6/7/8 三次 read_artifact 参数一字不差（args_sha 相同），
# 白占三次往返与三份等价上下文。窗口外的重复仍放行（compact 后重读是合理需求）。
_REPEAT_WINDOW_SEC = 180
_RECENT_LIMIT = 64
_RECENT_READS: "OrderedDict[tuple, float]" = OrderedDict()

# 同 artifact 重复读取护栏（2026-12-29「代码即结果」配套）：实测同一 artifact 被
# 逐页翻读 2–18 次（不同 byte_offset/offset，同参熔断失明），白烧步数与 token。
# 同一 artifact 在窗口内读满上限后，不再逐页翻读，强制改用 json_paths 批量取块。
_REREAD_MAX_DEFAULT = 4
_RECENT_PATH_READS: "OrderedDict[str, tuple]" = OrderedDict()  # path -> (count, last_ts)


def _reread_max() -> int:
    """同 artifact 重复读取上限（env 可覆盖）：默认 4（实测合法续读 2–3 次，冗余翻读 ≥4）。"""
    try:
        return max(1, int(str(os.getenv("QD_ARTIFACT_REREAD_MAX", "")).strip() or 0))
    except ValueError:
        return _REREAD_MAX_DEFAULT


def _path_reads(path: str) -> int:
    """窗口内该 artifact 已成功读取次数（超窗视为 0）。"""
    rec = _RECENT_PATH_READS.get(path)
    if rec is None:
        return 0
    count, last = rec
    if time.time() - last > _REPEAT_WINDOW_SEC:
        return 0
    return count


def _bump_path_read(path: str) -> None:
    """记录一次成功读取（失败不计数，与 _remember_read 同语义）。"""
    now = time.time()
    if path in _RECENT_PATH_READS:
        count, _ = _RECENT_PATH_READS[path]
        _RECENT_PATH_READS[path] = (count + 1, now)
        _RECENT_PATH_READS.move_to_end(path)
    else:
        _RECENT_PATH_READS[path] = (1, now)
    while len(_RECENT_PATH_READS) > _RECENT_LIMIT:
        _RECENT_PATH_READS.popitem(last=False)


def _reread_block(path: str, count: int) -> str:
    """同 artifact 读满上限的短路提示：停止逐页翻读，改用 json_paths 批量取块。"""
    return ("<path>%s</path>\n<type>reread_blocked</type>\n<content>\n"
            "This artifact has already been read %d times in this session. "
            "Stop paging through it with offset/byte_offset. Consolidate: call "
            "read_artifact once with json_paths=\"a.b,c.d\" (up to 16 subtrees in a "
            "single call), or rely on the conclusion-level summary already returned.\n"
            "</content>" % (path, count))


class ArtifactViewError(ValueError):
    """参数/读取类可修正错误（工具层映射为 ToolResult(correctable=True)）。"""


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


def _record_read(key: tuple, path: str) -> None:
    """成功读取的统一记账：同参熔断键 + 同 artifact 计数。"""
    _remember_read(key)
    _bump_path_read(path)


def _read_subtrees(path: str, paths: list, max_bytes: int) -> str:
    """批量 json_paths：逐段投影 + 均分预算，单段失败不中断（错误随段返回）。"""
    if len(paths) > _MAX_BATCH_PATHS:
        raise ArtifactViewError(
            "json_paths 最多 %d 段（收到 %d），请分批读取"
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


def read_artifact_window(path: str, offset: int = 1, byte_offset: int = -1,
                         max_bytes: Optional[int] = None, max_lines: int = 0,
                         json_path: str = "", json_paths: str = "") -> str:
    """返回 artifact 的有界文本窗口（与旧 read_artifact 输出逐字一致）。"""
    _oc = ObserveConfig.from_env()
    if max_bytes is None:
        max_bytes = int(_oc.read_default_bytes)
    if not max_lines:
        max_lines = int(_oc.max_lines) or 2000
    # 熔断键保留 max_bytes/offset：放宽窗口是**合法续读**（8KB 硬上限下必须放行），
    # 只拦「完全同参」的重复。
    _key = (str(path), int(offset), int(byte_offset), int(max_bytes), int(max_lines),
            str(json_path or "").strip(), str(json_paths or "").strip())
    if _is_repeat(_key):
        return ("<path>%s</path>\n<type>repeat</type>\n<content>\n"
                "(Identical read already performed recently; content unchanged. "
                "Do NOT repeat the same call - use a different json_paths / offset / "
                "max_bytes to fetch different data.)\n</content>" % path)
    # 同 artifact 重复读取护栏：窗口内同一 artifact 读满上限后，停止逐页翻读，
    # 强制改用 json_paths 批量取块（判据仅按 artifact 路径计数，领域无关）。
    _p = str(path)
    if _path_reads(_p) >= _reread_max():
        return _reread_block(_p, _path_reads(_p))
    _batch = [p.strip() for p in re.split(r"[,\n]", str(json_paths or "")) if p.strip()]
    if len(_batch) > 1:
        _res = _read_subtrees(path, _batch, max_bytes)
        _record_read(_key, str(path))
        return _res
    if len(_batch) == 1 and not str(json_path or "").strip():
        json_path = _batch[0]
    if str(json_path or "").strip():
        try:
            view = read_json_subtree(path, json_path, max_bytes=max_bytes)
        except (OSError, ValueError, TypeError) as exc:
            raise ArtifactViewError(f"json_path 读取失败: {exc}") from exc
        if view.get("next_byte_offset") is not None:
            footer = ("(JSON subtree capped: showing %d of %d bytes. "
                      "Use a deeper json_path or raise max_bytes to continue.)"
                      % (view["shown_bytes"], view["subtree_bytes"]))
        else:
            footer = "(End of subtree - %d bytes)" % view["subtree_bytes"]
        _out = ("<path>%s</path>\n<type>json:subtree</type>\n<content>\n%s\n%s\n</content>"
                % (path, view["content"], footer))
        _record_read(_key, str(path))
        return _out
    try:
        view = read_artifact_text(path, offset=offset, byte_offset=byte_offset,
                                  max_bytes=max_bytes, max_lines=max_lines)
    except (OSError, ValueError, TypeError) as exc:
        raise ArtifactViewError(f"artifact 读取失败: {exc}") from exc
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
    _record_read(_key, str(path))
    return _out


__all__ = ["ArtifactViewError", "read_artifact_window"]
