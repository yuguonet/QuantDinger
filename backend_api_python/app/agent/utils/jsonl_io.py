# -*- coding: utf-8 -*-
"""jsonl_io — JSONL 并发安全读写（S2，2026-12-10）。

## 为什么放 utils（叶子层）
链路上多处追加/整写 JSONL（aggregator、context_frame、plan_stats、qd_aftercare、
evaluator…；旧的 utils.tracing 已于 2026-12-19 退役），gunicorn 多 worker / 多进程
并发写时「读全→改→整文件重写」会**静默丢行**。统一在此收口：跨线程 + 跨进程文件锁 + 原子写。

放在 `utils`（叶子，不 import chain/plan）而非 `chain/_jsonl`，是为了让 chain / plan /
agent 各层都能复用而不产生 `utils → chain` 的反向依赖（否则与 chain→utils 成环）。

## 契约
- `read_jsonl`：文件不存在→[]；空行跳过；坏行跳过（不抛，C 类数据不可重建）。
- `write_jsonl_atomic`：同目录 tmp + fsync + os.replace（崩溃不留半文件）。
- `update_jsonl`：锁内 read→mutate→atomic-write（RMW 原子，防并发丢行）。
- `append_jsonl`：锁内 append + flush + fsync（单/多行追加不丢）。
- 跨进程锁：POSIX fcntl.flock / Windows msvcrt.locking；都不可用 ⇒ 退化为进程内锁（不阻断写）。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List

try:
    import fcntl  # type: ignore  # POSIX
except Exception:
    fcntl = None  # type: ignore
try:
    import msvcrt  # type: ignore  # Windows
except Exception:
    msvcrt = None  # type: ignore

_THREAD_LOCKS: Dict[str, "threading.Lock"] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(key: str) -> "threading.Lock":
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _THREAD_LOCKS[key] = lk
        return lk


@contextmanager
def file_lock(path: "Path"):
    """跨进程 + 跨线程互斥（写 JSONL 的读-改-写整段持锁）。锁文件 = `<path>.lock`。"""
    lock_path = str(path) + ".lock"
    parent = Path(lock_path).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    with _thread_lock_for(lock_path):
        fh = open(lock_path, "a+b")
        locked = False
        try:
            try:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    locked = True
                elif msvcrt is not None:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"0")
                        fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    locked = True
            except Exception:
                # 跨进程锁不可用 ⇒ 退化为进程内锁（已持有），不阻断写
                pass
            yield
        finally:
            if locked:
                try:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            fh.close()


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """读 JSONL 为 dict 列表（契约见模块 docstring）。"""
    path = Path(path)
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            out.append(json.loads(s))
        except (ValueError, TypeError):
            continue
    return out


def write_jsonl_atomic(path: Path, rows: List[Dict[str, Any]]) -> None:
    """整文件原子写：同目录 tmp + fsync + os.replace（崩溃不留残行/半文件）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows)
    if rows:
        body += "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass


def update_jsonl(path: Path, mutate, read_fn=None) -> None:
    """在文件锁内做 read→mutate→atomic-write（RMW 原子，防并发丢行）。

    Args:
        mutate: 接收 rows(List[dict]) 并在原地修改（append / 过滤 / 排序）。
        read_fn: 读函数（默认 `read_jsonl`；`context_frame` 可传自己的 `_read`）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    reader = read_fn or read_jsonl
    with file_lock(path):
        rows = list(reader(path))
        mutate(rows)
        write_jsonl_atomic(path, rows)


def append_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    """在文件锁内追加若干行（flush + fsync），并发追加不丢行。"""
    recs = list(records or [])
    if not recs:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in recs) + "\n"
    with file_lock(path):
        with open(path, "a", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
