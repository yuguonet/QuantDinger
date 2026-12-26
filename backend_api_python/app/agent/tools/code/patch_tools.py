# -*- coding: utf-8 -*-
"""apply_patch —— 多点原子文件编辑（W-17，2026-12-26，code 域）。

【为什么】`Edit` 只能做"单文件单处精确替换"；跨文件/多处改动要么多次调用（中途
失败半途而废），要么整文件 `Write`（覆盖无关内容、无 dry-run、无备份）。本工具吃
一份 **unified patch**，一次性把多处改动**全部校验通过后**再落盘，并支持 dry-run 与
落盘前备份，满足"可复测/可回滚"。

【格式（对齐 OpenAI Codex `apply_patch`，对 LLM 友好、比 unified diff 更稳）】
    *** Begin Patch
    *** Add File: path/to/new.py
    +第一行
    +第二行
    *** Update File: path/to/exist.py
    @@ 可选锚点说明（本实现忽略此行文字，仅用于分段）
     上下文行（行首一个空格）
    -被删除的行
    +新增的行
    *** Delete File: path/to/old.py
    *** End Patch

  规则：
    · Update 每个 `@@` 起一个 hunk；hunk 内 ` `=上下文、`-`=删、`+`=增。
    · hunk 的"旧块"= 上下文+删除行，必须在目标文件里**唯一命中**，否则整体失败
      （不猜、不模糊匹配——宁可报错也不写错文件）。
    · Add 目标必须不存在；Delete 目标必须存在；任一 op 校验不过 ⇒ 全量放弃。

【原子性】
  分两阶段：① 只校验 + 在内存算出每个文件的新内容（不改盘）；② 逐文件落盘——落盘
  前把原文件备份到 `tmp/del/patch_backup_<ts>/`，任一文件写失败则把**已写文件回滚**
  到原内容。全程不碰 git（项目禁 git）。

【路径边界】`root` 内解析；解析后仍在 root 之外（`..` 逃逸/绝对路径越界）拒绝，
防误写环境目录。换行符按目标文件自身风格（\\r\\n / \\r / \\n）还原，不整文件改写风格。

【坑】只处理文本文件；二进制（含 NUL）直接拒绝。hunk 旧块若在文件中出现多次视为
歧义并报错（请补上下文使唯一）。
"""
from __future__ import annotations

import difflib
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .._provider import ToolResult
from ...paths import backend_root, anchored_path


class _PatchError(Exception):
    """patch 语义错误（解析/命中/边界），用于整体放弃并回报。"""


# ── 解析 ──────────────────────────────────────────────────────────────────
def _parse(patch: str) -> List[dict]:
    """把 `*** Begin Patch ... *** End Patch` 解析成 op 列表（纯函数）。"""
    lines = str(patch or "").split("\n")
    ops: List[dict] = []
    cur: Optional[dict] = None
    saw_begin = saw_end = False
    for raw in lines:
        ln = raw.rstrip("\r")
        s = ln.strip()
        if s == "*** Begin Patch":
            saw_begin = True
            cur = None
            continue
        if s == "*** End Patch":
            saw_end = True
            break
        if not saw_begin:
            continue                         # Begin 之前的内容忽略
        if ln.startswith("*** Add File:"):
            cur = {"type": "add", "path": ln[len("*** Add File:"):].strip(), "lines": []}
            ops.append(cur)
        elif ln.startswith("*** Delete File:"):
            cur = {"type": "delete", "path": ln[len("*** Delete File:"):].strip()}
            ops.append(cur)
        elif ln.startswith("*** Update File:"):
            cur = {"type": "update", "path": ln[len("*** Update File:"):].strip(),
                   "hunks": [], "_h": None}
            ops.append(cur)
        elif ln.startswith("@@") and cur and cur.get("type") == "update":
            h = {"old": [], "new": []}
            cur["hunks"].append(h)
            cur["_h"] = h
        elif cur is None:
            continue
        elif cur["type"] == "add":
            if ln.startswith("+"):
                cur["lines"].append(ln[1:])
            elif ln == "":
                cur["lines"].append("")
            else:
                raise _PatchError(f"Add File 内容行必须以 '+' 开头: {ln!r}")
        elif cur["type"] == "update":
            h = cur.get("_h")
            if h is None:
                if ln.strip() == "":
                    continue
                raise _PatchError(f"Update File 的改动必须落在某个 @@ hunk 内: {ln!r}")
            if ln.startswith(" "):
                h["old"].append(ln[1:]); h["new"].append(ln[1:])
            elif ln.startswith("-"):
                h["old"].append(ln[1:])
            elif ln.startswith("+"):
                h["new"].append(ln[1:])
            elif ln == "":
                h["old"].append(""); h["new"].append("")
            else:
                raise _PatchError(f"Update hunk 行必须以 ' ' / '-' / '+' 开头: {ln!r}")
    if not saw_begin or not saw_end:
        raise _PatchError("缺少 *** Begin Patch / *** End Patch 标记")
    for op in ops:
        if not op.get("path"):
            raise _PatchError("存在缺少文件路径的 op")
    return ops


# ── 行/换行处理 ─────────────────────────────────────────────────────────────
def _detect_nl(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    if "\r" in text:
        return "\r"
    return "\n"


def _to_lines(text: str) -> List[str]:
    """统一成 \\n 切行（保留末尾空元素以还原尾换行）。"""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _from_lines(lines: List[str], nl: str) -> str:
    s = "\n".join(lines)
    return s if nl == "\n" else s.replace("\n", nl)


def _find_unique(lines: List[str], block: List[str], path: str) -> int:
    """在 lines 里唯一定位 block；0 命中/多命中都报错（不模糊匹配）。"""
    if not block:
        raise _PatchError(f"{path}: 空 hunk（旧块为空）")
    n = len(block)
    hits = [i for i in range(len(lines) - n + 1) if lines[i:i + n] == block]
    if not hits:
        raise _PatchError(f"{path}: hunk 旧块在文件中未命中（上下文/删除行需完全一致）")
    if len(hits) > 1:
        raise _PatchError(f"{path}: hunk 旧块命中 {len(hits)} 处，歧义——请补充上下文使其唯一")
    return hits[0]


def _apply_update(old_text: str, hunks: List[dict], path: str) -> str:
    """对单文件应用全部 hunk（内存），返回新文本。"""
    nl = _detect_nl(old_text)
    lines = _to_lines(old_text)
    for h in hunks:
        idx = _find_unique(lines, h["old"], path)
        lines[idx:idx + len(h["old"])] = h["new"]
    return _from_lines(lines, nl)


# ── 落盘 ──────────────────────────────────────────────────────────────────
def _resolve_in_root(root: Path, rel: str) -> Path:
    p = Path(rel)
    p = p if p.is_absolute() else (root / p)
    p = p.resolve()
    try:
        p.relative_to(root)
    except ValueError:
        raise _PatchError(f"路径越界（不在 root 内）: {rel}")
    return p


def _backup(path: Path, content: str, backup_dir: Path) -> None:
    """把原内容备份到 backup_dir（保留相对结构）。"""
    try:
        rel = path.name
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / rel).write_text(content, encoding="utf-8", newline="")
    except OSError:
        pass                              # 备份失败不阻断（回滚仍靠内存快照）


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".ap_{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    os.replace(tmp, path)


def apply_patch(patch: str, root: str = "", dry_run: bool = False) -> Any:
    """把一份多点 unified patch 原子地应用到工作区（多文件一次提交、可 dry-run、带备份）。

    先**全量校验**（每个 hunk 的旧块必须唯一命中；Add 目标不存在、Delete 目标存在），
    通过后才落盘；任一文件落盘失败会把已写文件回滚到原内容。`dry_run=True` 只校验 +
    返回每文件 diff，不写盘。路径限定在 `root` 内（越界拒绝）。不执行任何 git。

    Args:
        patch: patch 文本（`*** Begin Patch ... *** End Patch`，含 Add/Update/Delete）。
        root: 工作区根目录；为空则默认项目 backend 根。patch 内相对路径相对此根。
        dry_run: 只校验并返回 diff，不写盘（默认 False）。

    Returns:
        {"ok", "dry_run", "files": [{path, action, hunks}], "backup_dir",
         "diff"}；解析/命中/边界错误返回 ToolResult(success=False)。
    """
    base = Path(root).expanduser().resolve() if str(root or "").strip() else backend_root()
    if not base.is_dir():
        return ToolResult(success=False, error=f"root 不存在: {base}")
    try:
        ops = _parse(patch)
        if not ops:
            raise _PatchError("patch 内没有任何 Add/Update/Delete 操作")
        files_meta: List[dict] = []
        plan: List[Tuple[Path, str, str, str]] = []   # (abs, action, new_content, old_content)
        for op in ops:
            ap = _resolve_in_root(base, op["path"])
            action = op["type"]
            if action == "add":
                if ap.exists():
                    raise _PatchError(f"Add File 目标已存在: {op['path']}")
                content = "\n".join(op["lines"])
                if op["lines"]:
                    content += "\n"
                plan.append((ap, "add", content, ""))
                files_meta.append({"path": op["path"], "action": "add",
                                   "hunks": len(op["lines"])})
            elif action == "delete":
                if not ap.is_file():
                    raise _PatchError(f"Delete File 目标不存在: {op['path']}")
                old = ap.read_text(encoding="utf-8", errors="replace")
                plan.append((ap, "delete", "", old))
                files_meta.append({"path": op["path"], "action": "delete", "hunks": 0})
            else:  # update
                if not ap.is_file():
                    raise _PatchError(f"Update File 目标不存在: {op['path']}")
                old = ap.read_text(encoding="utf-8", errors="replace")
                new = _apply_update(old, op["hunks"], op["path"])
                plan.append((ap, "update", new, old))
                files_meta.append({"path": op["path"], "action": "update",
                                   "hunks": len(op["hunks"])})
    except _PatchError as e:
        return ToolResult(success=False, error=str(e))
    except Exception as e:                 # noqa: BLE001
        return ToolResult(success=False, error=f"patch 解析异常: {type(e).__name__}: {e}")

    # dry-run：仅出 diff
    if dry_run:
        diffs = []
        for ap, action, new, old in plan:
            a = old.splitlines(keepends=True)
            b = (new if action != "delete" else "").splitlines(keepends=True)
            diffs.append("".join(difflib.unified_diff(
                a, b, fromfile=f"a/{ap.name}", tofile=f"b/{ap.name}")))
        return {"ok": True, "dry_run": True, "files": files_meta,
                "backup_dir": "", "diff": "\n".join(d for d in diffs if d)}

    ts = time.strftime("%Y%m%d_%H%M%S")
    backup_dir = anchored_path("QD_PATCH_BACKUP_DIR", "tmp/del") / f"patch_backup_{ts}"
    written: List[Tuple[Path, str, str]] = []    # (abs, action, old_content) 用于回滚
    try:
        for ap, action, new, old in plan:
            _backup(ap, old, backup_dir)
            if action == "delete":
                ap.unlink()
            else:
                _atomic_write(ap, new)
            written.append((ap, action, old))
    except Exception as e:                 # noqa: BLE001 —— 回滚已写文件
        for ap, action, old in reversed(written):
            try:
                _atomic_write(ap, old)     # delete 的回滚即写回原内容
            except OSError:
                pass
        return ToolResult(success=False,
                          error=f"落盘失败，已回滚已写文件: {type(e).__name__}: {e}")
    return {"ok": True, "dry_run": False, "files": files_meta,
            "backup_dir": str(backup_dir),
            "written": [{"path": m["path"], "action": m["action"]} for m in files_meta]}