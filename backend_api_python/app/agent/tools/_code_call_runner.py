# -*- coding: utf-8 -*-
"""code_call 子进程 bootstrap；以脚本运行，全部项目导入使用 app.agent 绝对路径。

模型代码获得两个项目 helper（同一实现，两种用法）：
  - `tools.<工具名>(**params)`：按工具名取到**解析后的数据**（dict/list/str），
    `dir(tools)` 可发现本轮注册表里的全部工具名；失败 **抛异常**（可 try/except）。
  - `call_tool(name, **params)`：显式派发，返回结果字典
    `{ok, tool, out_file, error, observation, payload}`（兼容旧写法）。

【为什么不再只回句柄·2026-12-19 提智 P0】
  旧实现只回 `{ok, out_file, error}`：代码里拿到的是文件路径，每个嵌套调用都要
  再 `json.load(open(out_file))` 才能用，且这一步对上下文毫无节省（代码在子进程跑，
  打印什么由模型决定）——纯人机工程损失。现直接返回 payload。
  完整原件仍落 out_file（sha256 可验），`observation` 仍是喂 LLM 的窗口文本。

【为什么 tools 是惰性代理】
  注册表首次构建实测 ~4.5s（含 pandas 等重依赖）。纯计算片段不该为此付费，
  故 `tools` 只在首次属性访问 / dir() 时才建注册表；`call_tool` 路径不变。

【易错点】
  1. 变量遮蔽：模型常把 helper 名当变量赋值（`tools = ...`），AST 预清洗会把它
     改成 `_qd_tools_value`，helper 本身仍可用；不做清洗会让后续调用报
     "'dict' object is not callable"，属高频 LLM 行为 bug。
  2. payload 只是**便捷视图**，权威真源仍是 out_file；非 JSON 落盘文件（jsonl/txt）
     解析失败时回退成原文本，超 QD_CODE_CALL_PAYLOAD_MAX_BYTES 则回 None（不读盘）。
  3. 失败语义：`tools.<name>` 抛 ToolCallFailed（异常进 stderr 与 result.error），
     `call_tool` 不抛、回 ok=False（保留旧契约，便于批量调用时逐条收集）。
  该进程不是安全边界。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import types
from pathlib import Path

from app.agent.exec.job_runner import touch_progress
from app.agent.tools._runner import run_tool

_MANIFEST_LOCK = threading.Lock()

# payload 内联上限：超过则只回 out_file（防把百 MB 原件读进内存）。
_PAYLOAD_MAX_BYTES = int(os.getenv("QD_CODE_CALL_PAYLOAD_MAX_BYTES", str(8 * 1024 * 1024)))


class ToolCallFailed(RuntimeError):
    """嵌套工具调用失败（ok=False / 未知工具 / 带确认闸）。"""


def _load_payload(out_file) -> object:
    """out_file → 解析后的数据；JSON 优先，失败回退原文；超限/缺失 → None。"""
    if not out_file:
        return None
    try:
        path = Path(str(out_file))
        if not path.is_file() or path.stat().st_size > _PAYLOAD_MAX_BYTES:
            return None
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        raise SystemExit("usage: _code_call_runner.py <snippet.py.txt>")
    snippet = Path(args[0]).resolve()
    job_dir = Path(os.environ["QD_CODE_CALL_JOB_DIR"]).resolve()
    manifest = job_dir / "calls.jsonl"

    def call_tool(name: str, **params):
        """按名执行只读工具；返回 payload/observation（完整原件在 out_file）。"""
        started = time.perf_counter()
        result = run_tool(str(name), dict(params))
        row = {
            "tool": str(name), "params": dict(params), "ok": bool(result.get("ok")),
            "elapsed_ms": int(result.get("elapsed_ms") or 0),
            "out_file": result.get("out_file"), "error": result.get("error"),
        }
        if "elapsed_ms" not in row or not row["elapsed_ms"]:
            row["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        # 台账只留引用与状态（不写观测正文）；返回给片段的是**另一份**富字典。
        with _MANIFEST_LOCK:
            with manifest.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        touch_progress(job_dir)
        rich = dict(row)
        rich["observation"] = str(result.get("observation") or "")
        rich["payload"] = _load_payload(result.get("out_file"))
        return rich

    class _ToolsProxy:
        """代码面工具命名空间：tools.<name>(**params) → 解析后的数据。"""

        def __init__(self):
            self._names_cache = None
            self._provider = None

        def _provider_obj(self):
            if self._provider is None:
                from app.agent.tools._provider import ToolProvider
                self._provider = ToolProvider.get_or_build()
            return self._provider

        def _names(self) -> list:
            if self._names_cache is None:
                self._names_cache = list(self._provider_obj().get_tool_names())
            return self._names_cache

        def __dir__(self):
            return self._names()

        def __getattr__(self, name: str):
            if name.startswith("_"):
                raise AttributeError(name)
            names = self._names()
            if name not in names:
                raise AttributeError(
                    f"tools 无此工具: {name}（共 {len(names)} 个，用 dir(tools) 查看）")
            return self._make(name)

        def _make(self, name: str):
            def _call(**params):
                res = call_tool(name, **params)
                if not res["ok"]:
                    raise ToolCallFailed(
                        f"{name} 失败: {res.get('error') or res.get('observation') or '未知原因'}")
                payload = res.get("payload")
                return payload if payload is not None else res.get("observation")

            func = self._provider_obj().get(name)
            _call.__name__ = name
            _call.__qualname__ = name
            if func is not None:
                import inspect
                _call.__doc__ = inspect.getdoc(func) or ""
                try:
                    _call.__signature__ = inspect.signature(func)
                except (TypeError, ValueError):
                    pass
            return _call

        def __repr__(self) -> str:
            return "<tools: 按需加载>"

    tools = _ToolsProxy()

    # 自然导入与直接注入共享同一实现，不增加第二套执行器或 manifest。
    helper_module = types.ModuleType("call_tool")
    helper_module.__doc__ = "code_call 子进程内预注入的只读工具入口。"
    helper_module.call_tool = call_tool
    helper_module.tools = tools
    sys.modules["call_tool"] = helper_module

    namespace = {
        "__name__": "__main__", "__file__": str(snippet),
        "call_tool": call_tool,
        "tools": tools,
        # 保留名预清洗后的用户变量初始别名；赋值只覆盖别名，不覆盖真正 helper。
        "_qd_call_tool_value": call_tool,
        "_qd_tools_value": tools,
    }
    source = snippet.read_text(encoding="utf-8")
    # 冷导入完成后、用户片段开始前记真实活性，避免看门狗误用父级建文件时间。
    touch_progress(job_dir)
    try:
        exec(compile(source, str(snippet), "exec"), namespace, namespace)
    finally:
        touch_progress(job_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())