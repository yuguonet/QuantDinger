"""工具描述（*.txt）加载器 —— 内核只做"按名找文件"，不认识任何域事实。

【资源边界（P3-10，2026-12-19）】内核只负责**内核自己的** txt（task.txt /
read.txt）；上层工具（如 tools/code 的 bash/edit/write/glob/grep）的 txt 属
该插件自己的资源，由调用方把自身目录作为 `root` 传进来：
`load_tool_prompt("glob", root=Path(__file__).parent)`。
内核不拼任何上层路径、不认任何 pack 名 —— 目录布局变化只影响资源归属方，
内核可独立抽取复用。

【OS/shell 判断与本模块无关】bash 的 `${os}/${shell}` 渲染已随域资源归
`tools/code/bash.py`；本模块保持纯 loader（零 →runtime、零 →上层 tools）。
"""
from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).parent


@cache
def load_tool_prompt(name: str, root: Optional[Path] = None) -> str:
    """Load a verbatim tool description from `root`（缺省 = 内核 tools 目录）。

    `root` 必须由资源所属层显式传入；内核不持有任何上层目录的知识。
    """
    base = Path(root) if root is not None else _ROOT
    p = base / f"{name}.txt"
    if not p.is_file():
        raise FileNotFoundError(f"tool prompt {name}.txt 不在 {base}")
    return p.read_text(encoding="utf-8")