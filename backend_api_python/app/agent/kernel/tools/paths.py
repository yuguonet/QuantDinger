"""Path helpers for the agent-local MiMo session cwd."""

# ══ QD 补丁（已并入内核代码；原 patches/mimoagent_windows.patch）══════════
# 【根因】上游 resolve_path 只认 POSIX 绝对路径（startswith("/")），Windows 的
# `C:\xxx` / `\\server\share` 会被当成相对路径拼到 cwd 后面 ⇒ 原生 read/write/edit
# 在 Windows 上传绝对路径必炸 FileNotFoundError。这里在函数入口加 Windows 绝对
# 形态分支（盘符 / UNC）→ ntpath 规范化，其余分支与上游**逐字节一致**。
# 【平台】仅 os.name == "nt" 走新分支；Linux/macOS 行为与未打补丁时完全相同。
# ════════════════════════════════════════════════════════════════════════

import ntpath
import os
import posixpath
from typing import Any


def session_cwd(context: dict[str, Any] | None) -> str:
    context = context or {}
    state = context.get("state")
    if isinstance(state, dict) and state.get("cwd"):
        return str(state["cwd"])
    env_config = getattr(context.get("env"), "config", None)
    return str(getattr(env_config, "cwd", "") or "")


def resolve_path(path: str, context: dict[str, Any] | None) -> str:
    """Resolve a model path against the agent-local cwd, using POSIX paths."""
    if os.name == "nt":  # [QD] Windows 绝对形态（盘符/UNC）→ ntpath 规范化
        p = str(path)
        if ntpath.isabs(p) or p.startswith("\\\\"):
            return ntpath.normpath(p)
    if path.startswith("/"):
        return posixpath.normpath(path)
    base = session_cwd(context)
    return posixpath.normpath(posixpath.join(base or ".", path))
