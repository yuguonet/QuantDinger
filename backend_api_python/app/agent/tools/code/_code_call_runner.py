# -*- coding: utf-8 -*-
"""code_call 子进程 bootstrap；以脚本运行，全部项目导入使用 app.agent 绝对路径。

模型代码只获得 call_tool 这一个项目 helper。每次嵌套调用仍由 _runner/FnToolAdapter/
observe 执行；manifest 只写引用与状态，不写 observation 正文。该进程不是安全边界。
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


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        raise SystemExit("usage: _code_call_runner.py <snippet.py.txt>")
    snippet = Path(args[0]).resolve()
    job_dir = Path(os.environ["QD_CODE_CALL_JOB_DIR"]).resolve()
    manifest = job_dir / "calls.jsonl"

    def call_tool(name: str, **params):
        """代码内只读工具面；完整结果经 out_file 取回，不自动打印观测正文。"""
        started = time.perf_counter()
        result = run_tool(str(name), dict(params))
        row = {
            "tool": str(name), "params": dict(params), "ok": bool(result.get("ok")),
            "elapsed_ms": int(result.get("elapsed_ms") or 0),
            "out_file": result.get("out_file"), "error": result.get("error"),
        }
        if "elapsed_ms" not in row or not row["elapsed_ms"]:
            row["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        with _MANIFEST_LOCK:
            with manifest.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        touch_progress(job_dir)
        return row

    # 自然导入与直接注入共享同一闭包，不增加第二套执行器或 manifest。
    helper_module = types.ModuleType("call_tool")
    helper_module.__doc__ = "code_call 子进程内预注入的只读工具入口。"
    helper_module.call_tool = call_tool
    sys.modules["call_tool"] = helper_module

    namespace = {
        "__name__": "__main__", "__file__": str(snippet),
        "call_tool": call_tool,
        # 保留名预清洗后的用户变量初始别名；赋值只覆盖别名，不覆盖真正 helper。
        "_qd_call_tool_value": call_tool,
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
