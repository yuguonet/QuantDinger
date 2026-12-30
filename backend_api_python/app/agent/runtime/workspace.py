# -*- coding: utf-8 -*-
"""run 级工作区（Codex 风格：cwd + 文件持久，替代把结果塞回上下文/专门 artifact 协议）。

Codex 的工作流核心不是“一个巨型数据文件”，而是：一个持久 cwd、工具输出落文件、
模型用代码/文件工具按需读取。本模块只提供路径约定：
  run_<id>/workspace/{data,scripts,out}
  - data/   嵌套工具/observe 的落盘结果（code_call 子进程内 QD_WORKSPACE 生效）
  - scripts/ 可选保存的分析脚本
  - out/     最终结果文件
`code_call` 以 workspace 为 cwd；模型可直接 open("data/...") / json.load(...)。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from .artifacts import artifact_run_dir


def workspace_root(run_id: str, *, create: bool = True) -> Path:
    """run 级工作区根。create=True 时确保 data/scripts/out 存在。"""
    root = artifact_run_dir(run_id, create=create) / "workspace"
    if create:
        root.mkdir(parents=True, exist_ok=True)
        for sub in ("data", "scripts", "out"):
            (root / sub).mkdir(exist_ok=True)
    return root


def current_workspace(*, create: bool = False) -> Optional[Path]:
    """code_call 子进程内由 QD_WORKSPACE 指定；未设置返回 None（保持旧路径）。"""
    raw = (os.getenv("QD_WORKSPACE") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if create:
        (p / "data").mkdir(parents=True, exist_ok=True)
    return p
