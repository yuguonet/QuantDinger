"""工具描述（*.txt）加载器 —— 内核只做"按名找文件"，不认识任何域事实。

【为何留在内核】task（内核）与编码域工具（tools/code）共用同一套 txt 资源与
查找顺序，故加载器必须是两边都能依赖的下层（kernel ← app）。

【目录顺序】先内核 `kernel/tools/*.txt`（task.txt / read.txt），再上层
`app/agent/tools/code/*.txt`（bash/edit/write/glob/grep）。只按相对路径 glob，
**不 import** 上层任何模块——依赖方向仍是 app → kernel。

【OS/shell 判断不在这里】旧版 `load_bash_prompt` 内联了 `_detect_os_shell()`
（含 `runtime.env` 惰性 import）⇒ 内核反向依赖运行期实现。现由 bash 工具自己
判断并把 `os_name` / `shell_name` 传进来；本模块保持纯 loader（零 →runtime）。
"""
from __future__ import annotations

from functools import cache
from pathlib import Path

# txt 资源分布：内核机制工具（task.txt / read.txt）在本目录；编码域工具
# （bash/edit/write/glob/grep 的 .txt）随工具装配在 app/agent/tools/code。
_ROOT = Path(__file__).parent
_CODE_TOOLS_DIR = Path(__file__).resolve().parents[2] / "tools" / "code"
_ROOTS = (_ROOT, _CODE_TOOLS_DIR)


@cache
def load_tool_prompt(name: str) -> str:
    """Load a verbatim tool description（task/read 在内核、编码工具在 tools/code）。"""
    for root in _ROOTS:
        p = root / f"{name}.txt"
        if p.exists():
            return p.read_text(encoding="utf-8")
    raise FileNotFoundError(f"tool prompt {name}.txt 不在 {_ROOTS}")


@cache
def load_bash_prompt(
    default_timeout_s: int,
    max_timeout_s: int,
    max_output_lines: int,
    max_output_bytes: int,
    os_name: str,
    shell_name: str,
) -> str:
    """Render the trimmed Bash prompt's dynamic fields.

    The timeout and output budgets come from this tool's config: the upstream
    resource states a fixed 120000ms default, and a model told it has two
    minutes will not pass an explicit timeout, then misreads the kill as a
    failing test. The output budget is rendered for the same reason — the
    prompt must describe the cut the tool actually makes.

    ``os_name`` / ``shell_name`` 由调用方（bash 工具）判断后传入：上游把
    `${os}/${shell}` 写死为 linux/bash（其 sandbox 恒为 Linux pod），但本机
    LocalEnvironment 的实际沙箱可能是 Windows + Git Bash，报错值会诱导模型按
    GNU/Linux 假设行事。判断逻辑归工具自身（见 tools/code/bash.py）。
    """
    return (
        load_tool_prompt("bash")
        .replace("${os}", os_name)
        .replace("${shell}", shell_name)
        .replace("${default_timeout_ms}", str(default_timeout_s * 1000))
        .replace("${max_timeout_ms}", str(max_timeout_s * 1000))
        .replace("${max_output_lines}", str(max_output_lines))
        .replace("${max_output_bytes}", str(max_output_bytes))
    )