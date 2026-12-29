# -*- coding: utf-8 -*-
"""code_call：把组合/计算/批处理放进可杀树的 CPython 子进程。

不是安全边界，不使用 AST import 白名单。AST 仅用于隔离 `call_tool`/`tools`
保留名赋值。嵌套函数工具复用 _runner；BaseTool 的 write/edit/bash 不在该辅助面，
requires_confirm 继续由 _runner 拒绝。原始/执行 snippet、输出与逐调用 manifest 全部外置。
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

from ..exec.job_runner import JobStalled, run_job
from ..kernel.tool import BaseTool, ToolConfig, ToolException, ToolOutput
from ..paths import backend_root
from ..runtime.artifacts import create_artifact_dir, write_artifact_text
from ._observe import _resolve_run_id


_RESERVED_HELPERS = ("call_tool", "tools")


def _preclean_reserved_assignment(code: str,
                                  reserved=_RESERVED_HELPERS) -> str:
    """若用户给 helper 名赋值，则改名用户变量；**调用/属性访问**仍指向真 helper。

    模型把保留 helper 名当变量赋值是高频行为 bug（`tools = [...]` / `call_tool = r`）。
    清洗规则（两级，改写范围最小）：
      · 赋值目标与**裸引用** → `_qd_<name>_value`（runner 预置别名，初始指向真 helper）；
      · `tools.x(...)` 的属性基名、`call_tool(...)` 的直接被调名 → **保持原样**。
    这样 `tools = [...]` 之后，`print(tools)` 打印用户列表，而 `tools.get_kline(...)`
    仍可用——旧实现把调用点一并改名，赋值后再调用就 `'list' object is not callable`。
    """
    if isinstance(reserved, str):
        reserved = (reserved,)
    tree = ast.parse(code)
    assigned = {node.id for node in ast.walk(tree)
                if isinstance(node, ast.Name) and node.id in reserved
                and isinstance(node.ctx, (ast.Store, ast.Del))}
    if not assigned:
        return code

    keep = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            keep.add(id(node.func))
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            keep.add(id(node.value))

    class RenameReserved(ast.NodeTransformer):
        def visit_Name(self, node):
            if node.id in assigned and id(node) not in keep:
                return ast.copy_location(
                    ast.Name(id=f"_qd_{node.id}_value", ctx=node.ctx), node)
            return node

    return ast.unparse(ast.fix_missing_locations(RenameReserved().visit(tree))) + "\n"


def _tail_preview(text: str, max_bytes: int) -> tuple[str, bool]:
    raw = str(text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return str(text or ""), False
    start = len(raw) - max(1, int(max_bytes))
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1  # 越过尾部窗口内不完整的 UTF-8 前导片段，不用 ignore 静默删字。
    return raw[start:].decode("utf-8"), True


@dataclass
class CodeCallToolConfig(ToolConfig):
    timeout: int = int(os.getenv("QD_CODE_CALL_TIMEOUT_SECONDS", "120"))
    max_timeout: int = int(os.getenv("QD_CODE_CALL_MAX_TIMEOUT_SECONDS", "900"))
    # 回显窗口。512 字节装不下"15 只票 × 三视界"这类多字段结果，模型看不到
    # 就会重写 snippet 再试一次（实测 2026-12-21 一轮 4 次 code_call，第 3 次
    # 只换回 31 字符）；提到 2KB 与"一次写完"配合，仍只回尾部以免灌爆上下文。
    # 2026-12-28 再调：2KB 仍装不下常见 3~4KB 的逐票清单（实测一轮 5 次 code_call
    # 反复改格式缩输出），提到 8KB 覆盖绝大多数结构化打印；仍只回尾部，更大输出
    # 走 stdout 落盘 + read_artifact。
    preview_bytes: int = int(os.getenv("QD_CODE_CALL_PREVIEW_BYTES", "8192"))
    max_code_bytes: int = int(os.getenv("QD_CODE_CALL_MAX_CODE_BYTES", "131072"))

    def __post_init__(self) -> None:
        if self.timeout <= 0 or self.max_timeout < self.timeout:
            raise ValueError("code_call timeout/max_timeout 配置非法")
        if self.preview_bytes <= 0 or self.max_code_bytes <= 0:
            raise ValueError("code_call preview/max_code 配置必须为正")


class CodeCallTool(BaseTool):
    # 混合动作是跨域通用机制，不是编码域专属。
    # ★ 目录即归属（2026-12-21 用户定）：`tools/` 根 = common 公共域（任何时候
    #   都加载），`tools/code/` = 编码领域，`tools/finance/` = 金融领域。
    #   本文件已从 tools/code/ 移到根目录 —— 此前"位置在 code 域、domain 写
    #   common"会让领域工具占全域名额（finance 域也能看到），那才是越界；
    #   现在放根目录，常驻是名实相符。
    domain = "common"

    def _create_config(self, config_dict: dict[str, Any]) -> CodeCallToolConfig:
        return CodeCallToolConfig(**config_dict)

    @property
    def name(self) -> str:
        return "code_call"

    @property
    def description(self) -> str:
        return (
            "Execute Python for composition, exact calculation and batch reads. "
            "Pre-injected helpers: `tools.<tool_name>(**params)` returns parsed data "
            "(dict/list/str) and raises on failure; `dir(tools)` lists available tool names. "
            "Every tool is also callable as `call_tool(name, **params)`, which never raises and "
            "returns {ok, payload, observation, out_file, error}. payload is a convenience view; "
            "the full original stays in out_file. "
            "★ Write the COMPLETE logic in ONE snippet: load the artifacts, transform, "
            "compute and print the final compact result in a single call. Do NOT send a "
            "chain of small snippets that each print one field to explore — that burns "
            "the step budget and typically ends in truncation. If you need to know the "
            "structure, inspect it inside that same snippet (load once, then print keys "
            "and the processed result together). "
            "snippet/stdout/stderr/calls manifest are saved as artifacts; only a small "
            "output tail is returned, so print only the fields you will cite. "
            "If the output you need is already an artifact, continue reading it with "
            "read_artifact(offset=...) — do NOT re-run the snippet to re-read the same "
            "content; cite line numbers only from on-disk reads (read/grep/read_artifact). "
            "write/edit/bash and confirmation-gated business writes are not available through "
            "call_tool. On syntax/execution failure, fix the whole snippet and rerun once."
        )

    def get_function_parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python source to execute"},
                "timeout_s": {"type": "integer", "minimum": 1,
                              "maximum": self.config.max_timeout,
                              "default": self.config.timeout},
            },
            "required": ["code"],
            "additionalProperties": False,
        }

    @staticmethod
    def _params(params: Any) -> tuple[str, int]:
        if not isinstance(params, dict):
            raise ToolException("code_call 参数必须是对象")
        code = params.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ToolException("code_call.code 必须是非空 Python 字符串")
        return code, int(params.get("timeout_s") or 0)

    def execute(self, params: Any, context: dict[str, Any] | None = None) -> ToolOutput:
        code, requested_timeout = self._params(params)
        if len(code.encode("utf-8")) > self.config.max_code_bytes:
            raise ToolException("code_call.code 超过 max_code_bytes")
        timeout_s = self.config.timeout if requested_timeout <= 0 else min(
            requested_timeout, self.config.max_timeout)
        run_id = _resolve_run_id(None)
        job_dir = create_artifact_dir(run_id, prefix="code_call")
        snippet_meta = write_artifact_text(job_dir / "snippet.py.txt", code)
        error = ""
        try:
            executed = _preclean_reserved_assignment(code)
        except SyntaxError as exc:
            executed = code
            error = "code_call 语法错误: %s" % exc
        executed_meta = write_artifact_text(job_dir / "snippet.executed.py.txt", executed)
        stdout_path, stderr_path = job_dir / "stdout.txt", job_dir / "stderr.txt"
        calls_path = job_dir / "calls.jsonl"
        result_path = job_dir / "result.json"
        env = os.environ.copy()
        env["QD_RUN_ID"] = run_id
        env["QD_CODE_CALL_JOB_DIR"] = str(job_dir)
        env["PYTHONPATH"] = str(backend_root()) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        started = time.perf_counter()
        out = err = ""
        rc = None
        if not error:
            try:
                out, err, rc = run_job(
                    [sys.executable, "-m", "app.agent.tools._code_call_runner",
                     str(job_dir / "snippet.executed.py.txt")],
                    job_dir=job_dir, timeout_s=timeout_s, env=env,
                    cwd=backend_root(), check_rc=False)
                if rc != 0:
                    error = "子进程退出码 %s" % rc
            except subprocess.TimeoutExpired as exc:
                error = "code_call 超时（%ss），已杀进程树" % timeout_s
                out, err = str(exc.stdout or ""), str(exc.stderr or "")
            except JobStalled as exc:
                out, err = exc.stdout, exc.stderr
                error = exc.reason
            except Exception as exc:
                error = "code_call 执行失败：%s: %s" % (type(exc).__name__, exc)
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        stdout_meta = write_artifact_text(stdout_path, out)
        stderr_meta = write_artifact_text(stderr_path, err)
        if not calls_path.exists():
            write_artifact_text(calls_path, "")
        calls_meta = write_artifact_text(calls_path, calls_path.read_text(encoding="utf-8"))
        call_rows = []
        try:
            for line in calls_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    call_rows.append(json.loads(line))
        except Exception as exc:
            error = error or "calls manifest 解析失败：%s" % exc
        failed_calls = sum(1 for row in call_rows if not row.get("ok"))
        success = rc == 0 and not error
        result = {
            "tool": self.name, "run_id": run_id, "success": success,
            "returncode": rc, "elapsed_ms": elapsed_ms,
            "nested_calls": len(call_rows), "failed_nested_calls": failed_calls,
            "snippet_sha256": snippet_meta["sha256"],
            "executed_snippet_sha256": executed_meta["sha256"],
            "artifacts": {
                "snippet": snippet_meta["path"], "executed_snippet": executed_meta["path"],
                "stdout": stdout_meta["path"], "stderr": stderr_meta["path"],
                "calls": calls_meta["path"], "result": str(result_path),
            },
            "error": error or None,
        }
        result_meta = write_artifact_text(
            result_path, json.dumps(result, ensure_ascii=False, indent=2))
        preview_source = err if error and err else out
        preview, preview_capped = _tail_preview(preview_source, self.config.preview_bytes)
        output = [
            "[code_call success=%s returncode=%s elapsed_ms=%d nested_calls=%d failed_nested=%d]"
            % (success, rc, elapsed_ms, len(call_rows), failed_calls),
            "result_path: " + result_meta["path"],
            "snippet_path: " + snippet_meta["path"],
            "stdout_path: " + stdout_meta["path"],
            "stderr_path: " + stderr_meta["path"],
            "calls_path: " + calls_meta["path"],
        ]
        if error:
            output.append("error: " + error)
        if preview:
            output.extend(["output_tail_preview:", preview])
            if preview_capped:
                output.append(
                    "(Only the tail preview is inline. Read exact output with "
                    "read_artifact(path=%s, offset=...) — do NOT re-run this snippet to "
                    "re-read or re-format the same output; if you must print again, "
                    "print a compact one-line-per-item summary within the preview budget.)"
                    % (stdout_meta["path"],))
        elif preview_source:
            output.append("(Preview empty at the configured UTF-8 byte budget; use read_artifact.)")
        elif not error:
            output.append("(No stdout. Inspect result/calls artifacts or print a compact final result.)")
        output.append("Use read_artifact for exact windows; do not paste large intermediate data into the answer.")
        return ToolOutput(
            output="\n".join(output), success=success,
            metadata={
                "tool": self.name, "out_file": result_meta["path"], "qd_run_id": run_id,
                "call_manifest": calls_meta["path"], "nested_calls": len(call_rows),
                "failed_nested_calls": failed_calls, "returncode": rc,
                "elapsed_ms": elapsed_ms, "snippet_sha256": snippet_meta["sha256"],
                "artifacts": result["artifacts"], "preview_bytes": len(preview.encode("utf-8")),
            })


__all__ = ["CodeCallTool", "CodeCallToolConfig"]
