"""MiMo-Code structural code search tool (ast-grep).

来源：OpenClaw agent | 2026-12-27 | ast_grep 工具薄接入（方案见
`app/agent/ast_grep工具薄接入方案_20261227.md`）。

公开契约与 `grep` 同形（pattern/path/include + 语义差异见 ast_grep.txt），
模型可低成本迁移；差异点：pattern 是 **AST 代码片段 + `$META` 占位**（非正则），
新增 `lang`（必填）与 `rewrite`（改写预览，**永不落盘**——落盘走 edit/patch/bash，
保持"搜索工具不写文件"的单一职责）。

【双轨路由（与 grep 的分工，工具描述首条已声明）】
  文本/日志/文档/配置/字符串/注释提及 → grep；代码结构查询（谁调用了 X、
  某签名的所有 def）/批量改写预览 → ast_grep。

【输出口径】对齐 GrepTool：`Found N matches` + 按文件分组 `Line X: <行文本>`，
附 AST 捕获组 `[A=x]`；上限 100 条 / 2000 字符截断。无匹配 = "No files found"。

【易错点】
  · pattern 跨多行匹配时只回显首行（grep 单行语义不破坏）；需要全文用 bash。
  · `include` 映射 `--globs`（逗号分隔可多值）；ast-grep 默认跳过隐藏文件，
    本工具加 `--no-ignore hidden` 与 grep(rg --hidden) 对齐，但仍尊重 .gitignore。
  · 退出码 0/1 视为成功（1=无匹配，与 rg 同语义）；≥2 按 CLI 错误透出。

【结构】单文件自持：工具类 + 主机侧二进制定位器（原独立 `_ast_grep.py`，
单消费者不配独立模块，2026-12-27 按用户意见合并；旧件移入 `del/`）。
"""

import json
import os
import platform
import posixpath
import shlex
import shutil
import sys
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from ...kernel.tool import BaseTool, ToolException, ToolOutput
from ...kernel.tools.paths import resolve_path, session_cwd
from ...kernel.tools.prompts import load_tool_prompt
from ._ripgrep import _is_runnable, _lock, _unlock

_AST_GREP_DEST = "/usr/local/bin/ast-grep"

_MAX_LINE_LENGTH = 2000
_MAX_MATCHES = 100
_MAX_REWRITE_PREVIEW_LINES = 400


class AstGrepTool(BaseTool):
    """Search code structure with ast-grep (MiMo-Code-compatible contract)."""

    domain = "code"

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        # Per-tool-instance lock: parallel AstGrep calls in one turn must not
        # race a half-staged binary (same as GrepTool).
        self._sg_lock = threading.Lock()
        self._sg_ready_envs: set[int] = set()

    @property
    def name(self) -> str:
        return "ast_grep"

    @property
    def description(self) -> str:
        return load_tool_prompt("ast_grep", root=Path(__file__).parent)

    def get_function_parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": (
                        "AST pattern as a code snippet with $META placeholders "
                        "(e.g. 'record_forge($A)'). This is NOT a regex."
                    ),
                },
                "lang": {
                    "type": "string",
                    "description": (
                        "Language of the pattern/target files, e.g. python, "
                        "javascript, typescript, tsx, go, rust, java, c, cpp, bash, yaml"
                    ),
                },
                "path": {
                    "type": "string",
                    "description": "The directory or file to search in. Defaults to the current working directory.",
                },
                "include": {
                    "type": "string",
                    "description": 'Glob pattern to filter files (e.g. "*.py", "*.{ts,tsx}")',
                },
                "rewrite": {
                    "type": "string",
                    "description": (
                        "Rewrite template with $META placeholders (e.g. 'forge.record_forge($A)'). "
                        "Returns a diff preview only and never modifies files."
                    ),
                },
            },
            "required": ["pattern", "lang"],
            "additionalProperties": False,
        }

    def execute(self, params: Any, context: dict[str, Any] | None = None) -> ToolOutput:
        env = (context or {}).get("env")
        if not env:
            raise ToolException("No environment provided for ast_grep execution")
        if not isinstance(params, dict):
            raise ToolException(f"Parameters must be a dictionary, got {type(params).__name__}")

        pattern = params.get("pattern")
        if not pattern:
            raise ToolException("Missing required parameter: pattern")
        lang = params.get("lang")
        if not lang:
            raise ToolException("Missing required parameter: lang")
        rewrite = params.get("rewrite")

        self._ensure_ast_grep(env)
        requested_path = resolve_path(str(params["path"]), context) if params.get("path") else session_cwd(context)
        requested_path = requested_path or "."
        path_type = self._path_type(env, requested_path, context)
        if path_type == "NOTFOUND":
            return ToolOutput(output=f"Error: Path does not exist: {requested_path}", success=False)
        if path_type not in ("FILE", "DIR"):
            return ToolOutput(output=f"Error: Could not inspect path: {requested_path}", success=False)

        if path_type == "DIR":
            search_cwd = requested_path
            search_target = "."
        else:
            search_cwd = posixpath.dirname(requested_path) or "/"
            search_target = posixpath.basename(requested_path)

        argv = [
            "ast-grep", "run",
            "--pattern", str(pattern),
            "--lang", str(lang),
            "--no-ignore", "hidden",  # 与 grep(rg --hidden) 对齐；.gitignore 仍生效
        ]
        include = params.get("include")
        if include:
            argv.extend(["--globs", str(include)])
        if rewrite:
            argv.extend(["--rewrite", str(rewrite)])
        else:
            argv.append("--json=stream")
        argv.append(search_target)
        command = " ".join(shlex.quote(arg) for arg in argv)
        result = env.execute(command, cwd=search_cwd)
        returncode = result.get("returncode", 1)
        output = str(result.get("output", "") or "")
        if returncode not in (0, 1):
            return ToolOutput(
                output=f"Error: ast-grep failed with exit code {returncode}: {output.strip()[:500]}",
                success=False,
            )

        if rewrite:
            return self._rewrite_preview(output)
        return self._format_matches(output, search_cwd)

    # ── 结果格式化 ────────────────────────────────────────────────

    def _rewrite_preview(self, raw: str) -> ToolOutput:
        """改写模式：返回 diff 预览文本，不落盘（单一职责，见模块 docstring）。"""
        lines = raw.splitlines()
        truncated = len(lines) > _MAX_REWRITE_PREVIEW_LINES
        body = "\n".join(lines[:_MAX_REWRITE_PREVIEW_LINES])
        parts = [
            "Rewrite preview (no files were modified):",
            body or "(no matches)",
        ]
        if truncated:
            parts.append(f"(preview truncated at {_MAX_REWRITE_PREVIEW_LINES} lines)")
        parts.append("To apply: use edit/patch tools, or run via bash: ast-grep run -p <pattern> -r <rewrite> --update-all")
        return ToolOutput(
            output="\n".join(parts),
            success=True,
            metadata={"rewrite_preview": True, "truncated": truncated},
        )

    def _format_matches(self, raw: str, search_cwd: str) -> ToolOutput:
        rows = self._parse_matches(raw, search_cwd)
        if not rows:
            return ToolOutput(output="No files found", success=True, metadata={"matches": 0, "truncated": False})

        total = len(rows)
        truncated = total > _MAX_MATCHES
        shown = rows[:_MAX_MATCHES]
        output = [f"Found {total} matches" + (f" (showing first {_MAX_MATCHES})" if truncated else "")]

        current_path = ""
        for row in shown:
            path = row["path"]
            if current_path != path:
                if current_path:
                    output.append("")
                current_path = path
                output.append(f"{path}:")
            line = row["text"]
            if len(line) > _MAX_LINE_LENGTH:
                line = line[:_MAX_LINE_LENGTH] + "..."
            suffix = f"  [{row['captures']}]" if row["captures"] else ""
            output.append(f"  Line {row['line']}: {line}{suffix}")

        if truncated:
            output.extend(
                [
                    "",
                    (
                        f"(Results truncated: showing {_MAX_MATCHES} of {total} matches "
                        f"({total - _MAX_MATCHES} hidden). Use a narrower pattern, path or include.)"
                    ),
                ]
            )
        return ToolOutput(
            output="\n".join(output),
            success=True,
            metadata={"matches": total, "truncated": truncated},
        )

    @staticmethod
    def _parse_matches(output: str, search_cwd: str) -> list[dict[str, Any]]:
        """解析 `--json=stream` 逐行事件；行文本取 `lines` 首行，捕获组取 single。"""
        rows: list[dict[str, Any]] = []
        for raw_line in output.splitlines():
            raw_line = raw_line.strip()
            if not raw_line.startswith("{"):
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            raw_path = str(event.get("file") or "").replace("\\", "/")
            if not raw_path:
                continue
            path = raw_path if raw_path.startswith("/") else posixpath.normpath(posixpath.join(search_cwd, raw_path))
            text = str(event.get("lines") or event.get("text") or "").splitlines()
            first_line = text[0] if text else ""
            line_no = int(((event.get("range") or {}).get("start") or {}).get("line") or 0) + 1
            singles = ((event.get("metaVariables") or {}).get("single") or {})
            captures = " ".join(
                f"{k}={v.get('text')}" for k, v in sorted(singles.items()) if isinstance(v, dict)
            )
            rows.append({"path": path, "line": line_no, "text": first_line, "captures": captures})
        return rows

    # ── 环境准备（与 GrepTool._ensure_rg 同构）──────────────────────

    @staticmethod
    def _path_type(env: Any, path: str, context: dict[str, Any] | None) -> str:
        quoted = shlex.quote(path)
        probe = f"if [ -f {quoted} ]; then echo FILE; elif [ -d {quoted} ]; then echo DIR; else echo NOTFOUND; fi"
        return env.execute(probe, cwd=session_cwd(context) or None).get("output", "").strip()

    def _ensure_ast_grep(self, env: Any) -> None:
        """Make sure ``ast-grep`` is runnable in ``env``, staging a host binary on
        first use if the environment doesn't ship one (lazy, per-env memo)."""
        env_key = id(env)
        if env_key in self._sg_ready_envs:
            return
        with self._sg_lock:
            if env_key in self._sg_ready_envs:
                return
            which = env.execute("command -v ast-grep || true").get("output", "").strip()
            if which:
                self._sg_ready_envs.add(env_key)
                return
            try:
                host_sg = _resolve_host_ast_grep()
            except AstGrepUnavailable as e:
                raise ToolException(
                    f"ast-grep is not installed in this environment and no binary could be resolved on the "
                    f"host: {e}. The ast_grep tool requires ast-grep; fall back to grep for text search."
                ) from e
            try:
                env.copy_to(str(host_sg), _AST_GREP_DEST)
            except Exception as e:
                raise ToolException(f"Failed to stage ast-grep into the environment: {e}")
            res = env.execute(f"chmod +x {shlex.quote(_AST_GREP_DEST)} && command -v ast-grep")
            if res.get("returncode", 1) != 0 or not res.get("output", "").strip():
                raise ToolException(
                    f"Staged ast-grep at {_AST_GREP_DEST} but it is not runnable: {res.get('output', '')[:300]}"
                )
            self._sg_ready_envs.add(env_key)


# ═══════════════════════════════════════════════════════════
#  主机侧二进制定位器（原 _ast_grep.py；与 `._ripgrep` 同构，QD 口径）
# ═══════════════════════════════════════════════════════════
# 解析顺序：env 显式路径 → Windows PATH → 用户缓存 → 下载。
# `_is_runnable/_lock/_unlock` 复用自 `._ripgrep`（同段逻辑两处调用即抽统一接口）。
#
# 【与 ripgrep 的三处不同（实测 2026-12-27，ast-grep 0.51.4）】
#   1. 资产全为 zip（`app-<target-triple>.zip`）；内含 `ast-grep` 与 `sg` 两个二进制，
#      **只取 `ast-grep`**：`sg` 是废弃转发壳（运行即打 deprecation banner）。
#   2. **linux 默认资产取 gnu 构建**：musl 构建动态链接，在 glibc 容器上报
#      `libc.so: invalid ELF header`（实测）；gnu 构建正常。项目 docker 基底为
#      debian/glibc，gnu 为正确选择。
#   3. 归档内二进制名 = `ast-grep`（Windows 为 `ast-grep.exe`），缓存名同。
#
# 【易错点】平台键用 sys.platform（linux/win32/darwin）：os.name 是 posix/nt，
# 与资产三元组口径不同（实测踩过）。下载 URL 可用 MIMOAGENT_AST_GREP_URL 覆盖。

AST_GREP_VERSION = "0.51.4"
AST_GREP_PATH_ENV = "MIMOAGENT_AST_GREP_PATH"
AST_GREP_URL_ENV = "MIMOAGENT_AST_GREP_URL"

_REPO = "https://github.com/ast-grep/ast-grep/releases/download"
# (machine 前缀, 资产名) —— linux 用 gnu 构建（见上方实测 2）。
_ASSETS = {
    ("x86_64", "linux"): f"app-x86_64-unknown-linux-gnu.zip",
    ("aarch64", "linux"): f"app-aarch64-unknown-linux-gnu.zip",
    ("x86_64", "win32"): f"app-x86_64-pc-windows-msvc.zip",
    ("aarch64", "win32"): f"app-aarch64-pc-windows-msvc.zip",
    ("x86_64", "darwin"): f"app-x86_64-apple-darwin.zip",
    ("aarch64", "darwin"): f"app-aarch64-apple-darwin.zip",
}


class AstGrepUnavailable(RuntimeError):
    """No usable ``ast-grep`` binary could be resolved for staging."""


def _binary_name() -> str:
    return "ast-grep.exe" if os.name == "nt" else "ast-grep"


def _cache_dir() -> Path:
    """镜像 `._ripgrep._cache_dir` 的基目录口径，子目录换 ast-grep/<version>。"""
    if os.name == "nt":
        base = os.getenv("MIMOAGENT_CACHE_DIR") or os.path.join(
            os.path.expanduser("~"), ".cache", "mimoagent-qd")
        return Path(base) / "ast-grep" / AST_GREP_VERSION
    base = os.getenv("MIMOAGENT_CACHE_DIR") or str(
        Path(os.getenv("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "mimoagent")
    return Path(base) / "ast-grep" / AST_GREP_VERSION


def _asset_name() -> str:
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    key = (machine, sys.platform)
    if key not in _ASSETS:
        raise AstGrepUnavailable(
            f"unsupported platform {platform.machine()}/{sys.platform}: no pinned ast-grep asset. "
            f"Set {AST_GREP_PATH_ENV} to a local ast-grep binary.")
    return _ASSETS[key]


def _download(url: str, dest: Path) -> None:
    """Fetch the release zip and extract ``ast-grep`` to ``dest`` (atomic rename).

    归档内另有废弃的 `sg` 转发壳，按 `dest.name` 精确取件不误收。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        archive = Path(tmp) / "ast-grep.zip"
        with urllib.request.urlopen(url, timeout=120) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out)
        extracted = Path(tmp) / "extracted"
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(extracted)
        candidates = list(extracted.rglob(dest.name))
        if not candidates:
            raise AstGrepUnavailable(f"{url} does not contain a {dest.name} binary")
        staged = Path(tmp) / dest.name
        shutil.copy2(candidates[0], staged)
        staged.chmod(0o755)
        os.replace(staged, dest)


def _resolve_host_ast_grep(*, download: bool = True) -> Path:
    """Return a runnable ``ast-grep`` binary on the host, downloading it if needed.

    Args:
        download: 本地无缓存/无 PATH 命中时是否允许联网下载（False 只查现成件）。

    Raises :class:`AstGrepUnavailable` with instructions when no binary can be
    obtained (offline hosts: set ``MIMOAGENT_AST_GREP_PATH``).
    """
    explicit = os.getenv(AST_GREP_PATH_ENV)
    if explicit:
        path = Path(explicit).expanduser()
        if _is_runnable(path):
            return path
        raise AstGrepUnavailable(f"{AST_GREP_PATH_ENV}={explicit} is not a runnable ast-grep binary")

    if os.name == "nt":
        on_path = shutil.which("ast-grep.exe") or shutil.which("ast-grep")
        if on_path and _is_runnable(Path(on_path)):
            return Path(on_path)

    cached = _cache_dir() / _binary_name()
    if _is_runnable(cached):
        return cached
    if not download:
        raise AstGrepUnavailable(f"no cached ast-grep at {cached}")

    asset = _asset_name()
    url = os.getenv(AST_GREP_URL_ENV) or f"{_REPO}/{AST_GREP_VERSION}/{asset}"
    lock_path = cached.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        _lock(lock)
        try:
            if not _is_runnable(cached):
                try:
                    _download(url, cached)
                except (OSError, zipfile.BadZipFile) as e:
                    raise AstGrepUnavailable(
                        f"could not download ast-grep from {url}: {e}. Set {AST_GREP_PATH_ENV} to a local "
                        f"ast-grep binary, or {AST_GREP_URL_ENV} to a mirror of {asset}."
                    ) from e
        finally:
            _unlock(lock)
    if not _is_runnable(cached):
        raise AstGrepUnavailable(f"downloaded ast-grep at {cached} is not runnable on this host")
    return cached
