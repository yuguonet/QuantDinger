"""MiMo non-Codex Bash tool.

The execution path is intentionally close to the copied CC tool. MiMo's
session cwd is supplied by the agent context; Bash itself starts a fresh shell.
【W-18，2026-12-26】命令**以 `cd <dir>` 开头且执行成功**时，本工具把目标目录写回
`context["state"]["cwd"]`，使后续调用从同一目录开始（历史：`cd` 不跨调用持久）。

Output is bounded here with MiMo-Code's budgets (``bash.ts``: 2000 lines /
50 KB) but in the head+tail shape of the agent-level ``truncate_middle``: the
beginning and the end survive, with a marker stating what was cut between
them. bash.ts itself keeps only the tail and points the model at a spool file
holding the full output; this harness has no such file, so dropping the head
would lose a test run's first traceback for good. ``MimocodeAgentConfig`` sets
``max_observation_length`` to 0 so this is the only cut.

【OS/shell 判断归本工具】`_detect_os_shell()` 从加载方（实际执行环境）判断
`${os}`/`${shell}` 的渲染值，再由本模块的 `_load_bash_prompt` 渲染 —— P3-10
（2026-12-19）后渲染与 txt 资源都归本插件，内核 loader 只做"按名找文件"。

【本模块的辅助函数一律 `_` 前缀】本文件住在 `app/agent/tools/code/`（ToolProvider
的自发现目录）——公开函数会被 `_is_tool_function` 注册成函数工具
（keep_tail 之类会污染工具面）。故实现细节必须以下划线开头。
"""

import os
import re
from dataclasses import dataclass
from typing import Any

from functools import cache
from pathlib import Path

from ...kernel.env import TransportError
from ...kernel.tool import BaseTool, ToolConfig, ToolException, ToolOutput
from ...kernel.tools.paths import resolve_path, session_cwd
from ...kernel.tools.prompts import load_tool_prompt

TRUNCATION_PREFIX = "...output truncated...\n"


@dataclass
class BashToolConfig(ToolConfig):
    # 默认 120s / 封顶 900s（QD 口径，2026-12-06 实测）：runner 批执行
    # （`python -m ..._runner @<batch>`）冷启动 ≈5s + 多工具取数，上游默认
    # 30s/300s 偏紧；且模型常自行压小 timeout 把批执行打断（2.txt exit 124）。
    # 封顶与父 agent 墙钟 QD_AGENT_WALL=900s 对齐。默认值归本插件（拔插点），
    # 装配层不再逐工具点名注入 config——改这两个数只改这里。
    timeout: int = 120
    max_timeout: int = 900
    cwd: str = ""
    # MiMo-Code's bash budget (Hh / th in bash.ts), shared between head and tail.
    max_output_lines: int = 2000
    max_output_bytes: int = 51200

    def __post_init__(self) -> None:
        if self.max_timeout < self.timeout:
            raise ValueError(f"Bash max_timeout ({self.max_timeout}s) must be >= default timeout ({self.timeout}s)")
        if self.max_output_lines < 1 or self.max_output_bytes < 1:
            raise ValueError("Bash max_output_lines and max_output_bytes must be positive")


def _detect_os_shell() -> tuple[str, str]:
    """从实际执行环境判断 bash 工具的 OS/shell 字段（加载方视角）。

    上游把这两项写死为 linux/bash —— 其 sandbox 恒为 Linux pod。但 LocalEnvironment
    在 Windows 上执行时，沙箱事实是 Windows + Git Bash：告诉模型 "OS: linux" 会诱导
    它按 GNU/Linux 假设行事（llm_inputs.log 实证：模型敢用 `python3 -c`，命中
    WindowsApps Store 占位 stub，rc=49 零输出）。
    仅 `os.name == "nt"` 时渲染真实值，其余平台与上游逐字节一致。
    """
    if os.name != "nt":
        return "linux", "bash"  # 上游原值：sandbox 恒 Linux pod 的假设
    shell = "cmd.exe"           # local 无 Git Bash 时的回退执行通道
    try:
        from ...runtime.env import _GIT_BASH
        shell = "Git Bash" if _GIT_BASH else "cmd.exe"
    except Exception:  # 导入失败不致命：至少 OS 要报真
        pass
    return "windows", shell


@cache
def _load_bash_prompt(
    default_timeout_s: int,
    max_timeout_s: int,
    max_output_lines: int,
    max_output_bytes: int,
    os_name: str,
    shell_name: str,
) -> str:
    """渲染本工具 prompt 的动态字段（P3-10：资源与渲染随插件走，内核零 bash 知识）。

    上游资源写死 120000ms 默认值：模型看到"两分钟"就不会显式传 timeout，
    再把 kill 误读成测试失败；输出预算同理——prompt 必须描述工具真实的截断。
    """
    return (
        load_tool_prompt("bash", root=Path(__file__).parent)
        .replace("${os}", os_name)
        .replace("${shell}", shell_name)
        .replace("${default_timeout_ms}", str(default_timeout_s * 1000))
        .replace("${max_timeout_ms}", str(max_timeout_s * 1000))
        .replace("${max_output_lines}", str(max_output_lines))
        .replace("${max_output_bytes}", str(max_output_bytes))
    )


def _keep_tail(text: str, max_lines: int, max_bytes: int) -> tuple[str, bool]:
    """Return ``(text, False)`` when it fits, else the last lines within both budgets and ``True``.

    Mirrors MiMo-Code's tail truncation: walk lines from the end, stop at the
    first line that would overflow either budget. A single line that is itself
    over the byte budget keeps its last ``max_bytes`` bytes on a UTF-8 boundary,
    so an oversized one-line dump still shows its ending.
    """
    lines = text.split("\n")
    if len(lines) <= max_lines and len(text.encode("utf-8")) <= max_bytes:
        return text, False
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        if len(kept) >= max_lines:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if size + line_bytes > max_bytes:
            if size == 0:
                # Nothing but the empty field after a trailing newline is kept
                # yet, so this oversized line is the whole observation. (bash.ts
                # only does this when the trailing field is absent and returns
                # an empty body otherwise.)
                available = max_bytes - (1 if kept else 0)
                if available > 0:  # bytes[-0:] would be the whole line
                    kept.append(line.encode("utf-8")[-available:].decode("utf-8", errors="ignore"))
            break
        kept.append(line)
        size += line_bytes
    kept.reverse()
    return "\n".join(kept), True


def _keep_head(text: str, max_lines: int, max_bytes: int) -> str:
    """The first lines of ``text`` within both budgets."""
    kept: list[str] = []
    size = 0
    for line in text.split("\n"):
        if len(kept) >= max_lines:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if size + line_bytes > max_bytes:
            break
        kept.append(line)
        size += line_bytes
    return "\n".join(kept)


def _bound_output(text: str, max_lines: int, max_bytes: int) -> tuple[str, bool]:
    """Return ``(observation, truncated)`` for a command's output.

    Within budget the text passes through. Otherwise the head gets up to half
    of each budget, the tail whatever is left, and a marker between them says
    how much was cut. The head is a prefix and the tail a suffix of the
    original with no overlap, so the marker always names a real gap.
    """
    if len(text.split("\n")) <= max_lines and len(text.encode("utf-8")) <= max_bytes:
        return text, False
    head = _keep_head(text, max_lines // 2, max_bytes // 2)
    rest = text[len(head) :]
    if head and rest.startswith("\n"):
        rest = rest[1:]
    head_lines = head.count("\n") + 1 if head else 0
    tail, _ = _keep_tail(rest, max_lines - head_lines, max_bytes - len(head.encode("utf-8")))
    middle = rest[: len(rest) - len(tail)]
    if tail and middle.endswith("\n"):
        middle = middle[:-1]
    omitted_bytes = len(middle.encode("utf-8"))
    omitted_lines = middle.count("\n") + 1 if middle else 0
    marker = f"...{omitted_lines} lines ({omitted_bytes} bytes) omitted here...\n"
    return f"{TRUNCATION_PREFIX}{head}\n{marker}{tail}" if head else f"{TRUNCATION_PREFIX}{marker}{tail}", True


class BashTool(BaseTool):
    """Execute one shell command in the current session directory."""

    domain = "code"

    def _create_config(self, config_dict: dict[str, Any]) -> BashToolConfig:
        return BashToolConfig(**config_dict)

    @property
    def name(self) -> str:
        return "bash"

    @property
    def description(self) -> str:
        os_name, shell_name = _detect_os_shell()
        return _load_bash_prompt(
            self.config.timeout,
            self.config.max_timeout,
            self.config.max_output_lines,
            self.config.max_output_bytes,
            os_name,
            shell_name,
        )

    def get_function_parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command to execute"},
                "timeout": {
                    "type": "number",
                    "description": f"Optional timeout in milliseconds (capped at {self.config.max_timeout * 1000})",
                },
                "workdir": {
                    "type": "string",
                    "description": "Working directory for the command.",
                },
                "description": {
                    "type": "string",
                    "description": "A concise 5-10 word description of the command",
                },
            },
            "required": ["command", "description"],
        }

    def execute(self, params: Any, context: dict[str, Any] | None = None) -> ToolOutput:
        env = (context or {}).get("env")
        if not env:
            raise ToolException("No environment provided for bash execution")
        command = self._extract_command(params)
        timeout_s = self._resolve_timeout(
            params.get("timeout") if isinstance(params, dict) else None,
            self.config.timeout,
            self.config.max_timeout,
        )
        workdir = params.get("workdir") if isinstance(params, dict) else None
        cwd = resolve_path(str(workdir), context) if workdir else str(session_cwd(context) or self.config.cwd or "")
        try:
            result = env.execute(command, cwd=cwd, timeout=timeout_s)
        except TransportError:
            raise
        except Exception as e:
            raise ToolException(f"Failed to execute command: {e}")

        output = result.get("output", "")
        returncode = result.get("returncode")
        reason = result.get("reason", "ok")
        metadata = {"returncode": returncode, "reason": reason, "cwd": cwd}
        output, _truncated = _bound_output(output, self.config.max_output_lines, self.config.max_output_bytes)
        if reason in ("pod_timeout", "client_timeout"):
            return ToolOutput(
                output=f"Error: Command timed out after {timeout_s}s. Partial output below.\n{output}",
                success=False,
                metadata=metadata,
            )
        if reason == "transport_error":
            return ToolOutput(
                output=f"Error: Transport error while executing command:\n{output}",
                success=False,
                metadata=metadata,
            )
        rc = returncode if returncode is not None else -1
        if rc == 0:
            self._persist_cwd(command, cwd, context)
        output = output or "(no output)"
        if rc != 0:
            # Metadata is not rendered, and for `false` / `test -e` / `grep -q`
            # the exit code is the entire result. Neutral wording: non-zero is
            # not always failure.
            output += f"\n(exit code {rc})"
        return ToolOutput(output=output, success=rc == 0, metadata={**metadata, "returncode": rc})

    @staticmethod
    def _persist_cwd(command: str, cur_cwd: str, context: Any) -> None:
        """W-18：成功执行后，若命令以 `cd <dir>` 开头（含 `cd x && ...`），把目标目录
        写回 `context["state"]["cwd"]`，让后续调用从同一目录开始。

        只认**开头**的 `cd`（`a && cd b` 这种中段 cd 不改后续会话目录，语义难保证）；
        `-` / 空 / 不存在目录一律不写（保持 fail-safe，绝不把会话指向坏路径）。
        """
        m = re.match(r"^\s*cd\s+(.+?)\s*(?:&&|;|\|\||$)", command)
        if not m:
            return
        target = m.group(1).strip().strip("'\"")
        if not target or target == "-":
            return
        try:
            if os.path.isabs(target) or target.startswith("~"):
                target = os.path.expanduser(target)
            else:
                target = os.path.normpath(os.path.join(cur_cwd or os.getcwd(), target))
        except (OSError, ValueError):
            return
        if os.path.isdir(target) and isinstance(context, dict):
            st = context.get("state")
            if isinstance(st, dict):
                st["cwd"] = target

    @staticmethod
    def _extract_command(params: Any) -> str:
        if not isinstance(params, dict):
            raise ToolException(f"Bash tool params must be a dictionary, got {type(params).__name__}")
        command = (params.get("command") or "").strip()
        if not command:
            raise ToolException("Bash tool requires a non-empty 'command' parameter")
        return command

    @staticmethod
    def _resolve_timeout(raw_ms: Any, default_s: int, max_s: int) -> int:
        if raw_ms is None:
            return default_s
        try:
            requested_s = float(raw_ms) / 1000.0
        except (TypeError, ValueError):
            return default_s
        return max(1, min(int(requested_s), max_s))
