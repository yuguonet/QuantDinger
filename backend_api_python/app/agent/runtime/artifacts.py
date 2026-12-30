# -*- coding: utf-8 -*-
"""artifact 通用原语：目录/命名、原子写、受限读取。

边界：本模块只拥有 artifact 的物理路径与 I/O，不知道工具开窗、业务数据或模型提示。
`tools/_observe.py` 继续拥有工具观测策略；code_call 与 read_artifact 复用这里的同一
artifact 根，避免第二套 tmp 目录和路径规则。所有读取默认限制在 artifact 根内。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from ..paths import AGENT_ROOT
from .budget import obs_budget

_UNSAFE_SEG = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def artifact_root(root=None) -> Path:
    """返回 artifact 根；显式 root 优先，其次 QD_OBS_DIR，最后 agent 内默认目录。"""
    from ..agent_config import ObserveConfig
    value = root or ObserveConfig.from_env().obs_dir
    return Path(value).resolve()


def safe_segment(value: object, fallback: str = "run") -> str:
    """把 run/job 名收敛成 Windows/POSIX 都可用的单路径段。"""
    seg = _UNSAFE_SEG.sub("_", str(value or "")).strip().rstrip(" .")
    return seg or fallback


def artifact_run_dir(run_id: str, root=None, *, create: bool = False) -> Path:
    path = artifact_root(root) / ("run_" + safe_segment(run_id))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def create_artifact_dir(run_id: str, *, prefix: str = "job", root=None) -> Path:
    """在所属 run 下创建冲突概率可忽略的执行目录。"""
    name = "%s_%s_%s" % (
        safe_segment(prefix, "job"), time.strftime("%Y%m%d-%H%M%S"),
        hashlib.sha256(os.urandom(16)).hexdigest()[:8])
    path = artifact_run_dir(run_id, root, create=True) / name
    path.mkdir(parents=True, exist_ok=False)
    return path


def atomic_write_text(path, text: str) -> Path:
    """同目录唯一临时名 + os.replace，避免并发 writer 共用 .tmp 导致撕裂。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        "%s.%s.%s.tmp" % (target.name, os.getpid(),
                          hashlib.sha256(os.urandom(8)).hexdigest()[:8]))
    try:
        # newline="" 禁止 Windows 把 \n 改写为 \r\n；否则磁盘 bytes/SHA 与返回值不一致。
        tmp.write_text(str(text), encoding="utf-8", newline="")
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return target


def write_artifact_text(path, text: str) -> dict:
    target = atomic_write_text(path, text)
    raw = str(text).encode("utf-8")
    return {"path": str(target), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def write_artifact_bytes(path, data: bytes) -> dict:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        "%s.%s.%s.tmp" % (target.name, os.getpid(),
                          hashlib.sha256(os.urandom(8)).hexdigest()[:8]))
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return {"path": str(target), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def artifact_pointer(path: str, root=None) -> str:
    """把 out_file 收敛成 ``read_artifact`` **可解析**的句柄：根内回相对路径，否则原样。

    【为什么需要它】压缩只保留自然语言摘要，模型手里若只剩 basename（旧台账写法），
    `resolve_artifact` 按 artifact 根解析后必然找不到 ⇒ 只能重查数据（重付 token +
    重等）。指针必须是一个**能直接喂回 read_artifact** 的字符串。
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        base = artifact_root(root)
        try:
            return str(Path(raw).resolve().relative_to(base))
        except ValueError:
            return raw
    except Exception:
        return raw


def resolve_artifact(path: str, root=None) -> Path:
    """把句柄解析为根内已存在文件；相对路径按 artifact 根解释，拒绝逃逸。"""
    base = artifact_root(root)
    raw = Path(str(path or "").strip())
    candidate = raw if raw.is_absolute() else base / raw
    resolved = candidate.resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError("artifact 路径越出允许根目录") from exc
    if not resolved.is_file():
        raise FileNotFoundError(str(resolved))
    return resolved


def _byte_window(raw: bytes, byte_offset: int, max_bytes: int,
                 total_records: int) -> dict:
    """UTF-8 边界内的字节窗口；非法起点/过小预算 fail-loud，不静默丢字。"""
    total = len(raw)
    start = max(0, min(int(byte_offset), total))
    if start < total and (raw[start] & 0xC0) == 0x80:
        raise ValueError("byte_offset 必须落在 UTF-8 字符边界")
    end = min(total, start + max_bytes)
    while end > start and end < total and (raw[end] & 0xC0) == 0x80:
        end -= 1
    if end == start and start < total:
        raise ValueError("max_bytes 不足以容纳下一个完整 UTF-8 字符，请至少提高到 4")
    chunk = raw[start:end]
    return {
        "content": chunk.decode("utf-8"),
        "capped": end < total,
        "next_byte_offset": end if end < total else None,
        "next_offset": None,
        "total_bytes": total,
        "total_records": int(total_records),
        "shown_bytes": len(chunk),
        "offset": 1,
        "byte_offset": start,
    }


def utf8_prefix(text: str, max_bytes: int) -> tuple[str, int]:
    """供 observe 等预览方复用的 UTF-8 安全前缀，返回文本与实际消费字节数。"""
    view = _byte_window(str(text or "").encode("utf-8"), 0, int(max_bytes), 1)
    return view["content"], view["shown_bytes"]


def read_artifact_text(path: str, *, offset: int = 1, byte_offset: int = -1,
                       max_bytes: Optional[int] = None, max_lines: int = 100,
                       root=None) -> dict:
    """JSONL/TXT 默认按行；显式 byte_offset 与其它文本按 UTF-8 边界字节读取。"""
    target = resolve_artifact(path, root)
    default_bytes = int(obs_budget()["window_bytes"])
    from ..agent_config import ObserveConfig
    hard_cap = max(1, int(ObserveConfig.from_env().read_max_bytes))
    requested = default_bytes if max_bytes is None else int(max_bytes)
    budget = max(1, min(requested, max(1, hard_cap)))
    raw = target.read_bytes()
    if b"\x00" in raw:
        raise ValueError("artifact 含 NUL，按二进制拒绝文本读取")
    text = raw.decode("utf-8")  # 严格校验，禁止 errors=ignore 静默丢字节。
    line_based = target.suffix.lower() in (".jsonl", ".txt")
    lines = text.splitlines(keepends=True) if line_based else []
    if not line_based or int(byte_offset) >= 0:
        records = len(lines) if line_based else 1
        return _byte_window(raw, max(0, int(byte_offset)), budget, records)

    start = max(0, int(offset) - 1)
    selected, used = [], 0
    for line in lines[start:]:
        if len(selected) >= max(1, int(max_lines)):
            break
        size = len(line.encode("utf-8"))
        if selected and used + size > budget:
            break
        if not selected and size > budget:
            # 单条记录超预算时从该行的真实字节起点读，保留真实记录总数。
            line_start = sum(len(item.encode("utf-8")) for item in lines[:start])
            return _byte_window(raw, line_start, budget, len(lines))
        selected.append(line)
        used += size
    next_row = start + len(selected) + 1
    capped = next_row <= len(lines)
    return {
        "content": "".join(selected),
        "capped": capped,
        "next_byte_offset": None,
        "next_offset": next_row if capped else None,
        "total_bytes": len(raw),
        "total_records": len(lines),
        "shown_bytes": used,
        "offset": start + 1,
        "byte_offset": -1,
    }


_JSON_TOKENS = re.compile(r"\[(\d+)\]|([^.\[\]]+)")


def _json_path_tokens(json_path: str) -> list:
    """`a.b[0].c` → `["a", "b", 0, "c"]`；空路径 = 取整份。"""
    out = []
    for idx, key in _JSON_TOKENS.findall(str(json_path or "")):
        out.append(int(idx) if idx else key)
    return out


def _select_json(node, tokens: list, json_path: str):
    """按 token 序列取子树；不存在/越界抛 ValueError（附该层可用键，供模型一次纠正）。"""
    cur = node
    for tok in tokens:
        if isinstance(tok, int):
            if not isinstance(cur, list) or not (-len(cur) <= tok < len(cur)):
                raise ValueError(
                    "json_path %r 在 %r 处越界：当前类型=%s 长度=%s"
                    % (json_path, str(tok), type(cur).__name__,
                       len(cur) if isinstance(cur, (list, dict)) else "-"))
            cur = cur[tok]
        else:
            if not isinstance(cur, dict) or tok not in cur:
                keys = list(cur)[:12] if isinstance(cur, dict) else []
                raise ValueError(
                    "json_path %r 的键 %r 不存在；该层可用键=%s"
                    % (json_path, tok, keys if keys else "（非对象，无键）"))
            cur = cur[tok]
    return cur


def read_json_subtree(path: str, json_path: str, *, max_bytes: Optional[int] = None,
                      root=None) -> dict:
    """按 JSON 路径取子树并按 UTF-8 字节预算开窗（read_artifact 的 json_path 后端）。

    与 `read_artifact_text` 的区别：不是原样滑窗，而是**先按路径投影再裁**——
    23KB 的分析结果只取 `data.<code>.technical` 时不必把整份读进上下文。
    默认预算 = 读取硬上限（定向取数给足以减少轮次）；显式 `max_bytes` 仍受硬上限约束。
    """
    target = resolve_artifact(path, root)
    from ..agent_config import ObserveConfig
    hard_cap = max(1, int(ObserveConfig.from_env().read_max_bytes))
    requested = hard_cap if max_bytes is None else int(max_bytes)
    budget = max(1, min(requested, hard_cap))
    raw = target.read_bytes()
    if b"\x00" in raw:
        raise ValueError("artifact 含 NUL，按二进制拒绝文本读取")
    try:
        payload = json.loads(raw.decode("utf-8"), strict=False)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("artifact 不是合法 JSON：%s" % exc) from exc
    node = _select_json(payload, _json_path_tokens(json_path), json_path)
    text = json.dumps(node, ensure_ascii=False, separators=(",", ":"))
    encoded = text.encode("utf-8")
    view = _byte_window(encoded, 0, budget, 1)
    view["json_path"] = str(json_path)
    view["subtree_bytes"] = len(encoded)
    return view


def json_block_paths(node, *, max_depth: int = 3, limit: int = 12) -> list:
    """列出可整段取用的块路径（供摘要提示 read_artifact(json_path=...) 用）。

    只收 dict / list 节点，不收标量叶子——标量在原文预览里已可见，模型真正需要的
    是"哪些块能一次整段取"。有界（深度 + 条数 + 走访节点数），确定性、不读盘、
    不猜业务字段。

    选块规则（2026-12-26）：按紧凑序列化字节数**从大到小**取，不再按插入顺序
    深度优先——旧规则会被浅层小容器（如 sector_focus 的父子块）占满 12 个名额，
    把真正占体积的块挤出 `[json_paths]`（实测 screen_candidates 池结果：candidates
    7,163B 从未入列，模型看不到路径，只能按 8KB 字节窗翻页读 3 次）。
    「大块入选后跳过其子块」只在入选块本身 ≤ 读取硬上限（QD_OBS_READ_MAX_BYTES，
    默认 8192）时生效：一次读就能连子块一起覆盖；超过硬上限的容器（如按码大 map）
    仍保留子块，供模型按码下钻。
    """
    from ..agent_config import ObserveConfig
    hard_cap = max(1, int(ObserveConfig.from_env().read_max_bytes))
    max_nodes = 256
    blocks: list = []          # [(path, compact_bytes)]

    def _size(value) -> int:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return 0
        return len(text.encode("utf-8"))

    def walk(cur, prefix: str, depth: int) -> None:
        if not isinstance(cur, dict) or depth >= max_depth or len(blocks) >= max_nodes:
            return
        for key, value in cur.items():
            if len(blocks) >= max_nodes:
                return
            path = "%s.%s" % (prefix, key) if prefix else str(key)
            if isinstance(value, (dict, list)):
                blocks.append((path, _size(value)))
                walk(value, path, depth + 1)

    walk(node, "", 0)
    ranked = sorted(blocks, key=lambda item: -item[1])   # 稳定排序 → 同体积保持插入序
    picked: list = []                                     # [(path, size)]
    for path, size in ranked:
        if any(path.startswith(p + ".") and sz <= hard_cap for p, sz in picked):
            continue
        picked.append((path, size))
        if len(picked) >= limit:
            break
    if len(picked) < 2 and len(ranked) >= 2:
        # 单块（≤ 硬上限）把子块全吞掉时，摘要只在 ≥2 条才打印 [json_paths]
        # （_shape_summary 的 len(hints) >= 2）⇒ 退回不抑制的排序列表，保证给出可照抄的路径。
        picked = ranked[:limit]
    return [p for p, _ in picked]


__all__ = [
    "artifact_root", "safe_segment", "artifact_run_dir", "create_artifact_dir",
    "atomic_write_text", "write_artifact_text", "write_artifact_bytes",
    "resolve_artifact", "utf8_prefix", "read_artifact_text", "read_json_subtree",
    "json_block_paths",
]
