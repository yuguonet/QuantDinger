# -*- coding: utf-8 -*-
"""code_call 子进程 bootstrap；以脚本运行，全部项目导入使用 app.agent 绝对路径。

模型代码获得三个项目 helper（同一实现，多种用法）：
  - `tools.<工具名>(**params)`：按工具名取到**解析后的数据**（dict/list/str），
    `dir(tools)` 可发现本轮注册表里的全部工具名；失败 **抛异常**（可 try/except）。
  - `call_tool(name, **params)`：显式派发，返回结果字典
    `{ok, tool, out_file, error, observation, payload}`（兼容旧写法）。
  - `parallel_call(specs, max_workers=None)`：并发派发多个
    `(name, params)` / `{"name":..., "params":...}`，返回同序的 call_tool 结果列表。
    **便利封装**（保序 + 逐项容错 + 省 token），不是并发治理手段。
  - `gate_stats()`：返回并发闸门计数快照（inflight/peak_inflight/dispatches/
    wait_ms_total/cap），供片段内自证并发是否受限。

【并发治理装在哪·2027-01-01】
  并发上限由 call_tool → run_tool 路径上的进程级 Semaphore 统一管控，
  **与模型写法无关**：模型自写 `ThreadPoolExecutor` 调 call_tool，同样被闸住。
  此前只在 parallel_call 里限并发，而它 ① max_workers 可被模型自行调大（实测
  100 并发，配置上限 4 失效）；② 模型自写并发连它都不经过 —— 护栏装在可选 helper 上，
  等于让被监管者自定监管上限。现治理下沉到必经路径，是否用 parallel_call 由模型自己决定。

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

import hashlib
import json
import os
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.agent.exec.job_runner import touch_progress
from app.agent.runtime.artifacts import artifact_run_dir, atomic_write_text
from app.agent.tools._runner import run_tool

_MANIFEST_LOCK = threading.Lock()
# 代码内并发工具调用的**硬上限**（对齐框架层 tool_parallel_workers 口径：重工具
# 并发过高会打爆数据源限流）。语义（2027-01-01 明确）：
#   · 这是**上限**而非“默认值”——操作者用 QD_CODE_CALL_PARALLEL_WORKERS 调整它；
#   · 模型无法绕过：它不再是 parallel_call 的默认参数，而是 call_tool 内的进程级闸门；
#   · 模型可以写 stdlib 并发（ThreadPoolExecutor 等），同样受此闸门约束。
_PARALLEL_WORKERS = max(1, int(os.getenv("QD_CODE_CALL_PARALLEL_WORKERS", "4")))

# 派发闸门：装在 call_tool → run_tool 这条**唯一必经路径**上，而非可选的 parallel_call。
# 旧实现只在 parallel_call 里限并发，而：① parallel_call 的 max_workers 可被模型自行调大
# （实测 max_workers=100 → 100 并发，配置上限 4 失效）；② 模型自写 ThreadPoolExecutor
# 连 parallel_call 都不经过。护栏装在“可选的便利 helper”上等于让被监管者自定监管上限。
# 现改为：并发治理与写法无关——不管模型怎么写并发，真正派发都过这里。
_TOOL_GATE = threading.Semaphore(_PARALLEL_WORKERS)

# 闸门可观测性：没有这个数字就无法知道闸门在生产里是否真的生效。
_GATE_STATS_LOCK = threading.Lock()
_GATE_STATS = {"inflight": 0, "peak_inflight": 0, "dispatches": 0,
               "wait_ms_total": 0, "cap": _PARALLEL_WORKERS}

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


def gate_stats() -> dict:
    """当前闸门计数快照（inflight / peak_inflight / dispatches / wait_ms_total / cap）。

    供片段内自证并发是否被限流，也供测试断言“模型自写并发同样受约束”。
    """
    with _GATE_STATS_LOCK:
        return dict(_GATE_STATS)


def _dispatch_gated(name: str, params: dict) -> dict:
    """经并发闸门派发一次工具调用；这是**唯一**真正打数据源的路径。

    为什么不把闸门包在整个 call_tool 上：缓存命中路径不碰数据源，把它也串行化
    只会白白拖慢廉价的重复调用，且与“保护数据源限流”的目的无关。
    故闸门只包 run_tool 这一层。
    """
    wait_started = time.perf_counter()
    with _TOOL_GATE:
        waited_ms = int((time.perf_counter() - wait_started) * 1000)
        with _GATE_STATS_LOCK:
            _GATE_STATS["inflight"] += 1
            _GATE_STATS["dispatches"] += 1
            _GATE_STATS["wait_ms_total"] += waited_ms
            if _GATE_STATS["inflight"] > _GATE_STATS["peak_inflight"]:
                _GATE_STATS["peak_inflight"] = _GATE_STATS["inflight"]
        try:
            return run_tool(str(name), dict(params))
        finally:
            with _GATE_STATS_LOCK:
                _GATE_STATS["inflight"] -= 1


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        raise SystemExit("usage: _code_call_runner.py <snippet.py.txt>")
    snippet = Path(args[0]).resolve()
    job_dir = Path(os.environ["QD_CODE_CALL_JOB_DIR"]).resolve()
    manifest = job_dir / "calls.jsonl"
    _run_id = (os.getenv("QD_RUN_ID") or "").strip()
    _cache_dir = (artifact_run_dir(_run_id, create=True) / "_code_call_cache"
                  if _run_id else None)

    def _cache_path(name: str, params: dict):
        if _cache_dir is None:
            return None
        raw = json.dumps({"tool": str(name), "params": dict(params)},
                         ensure_ascii=False, sort_keys=True, default=str)
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return _cache_dir / (key + ".json")

    def _cache_load(name: str, params: dict):
        p = _cache_path(name, params)
        if p is None or not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        out_file = data.get("out_file")
        if out_file and not Path(str(out_file)).is_file():
            return None
        return data

    def _cache_store(name: str, params: dict, row: dict):
        p = _cache_path(name, params)
        if p is None or not row.get("ok"):
            return
        try:
            atomic_write_text(p, json.dumps({
                "tool": str(name), "ok": True, "out_file": row.get("out_file"),
                "error": row.get("error"), "observation": row.get("observation") or "",
            }, ensure_ascii=False, default=str))
        except Exception:
            pass

    def call_tool(name: str, **params):
        """按名执行只读工具；返回 payload/observation（完整原件在 out_file）。"""
        cached = _cache_load(name, params)
        if cached is not None:
            row = {"tool": str(name), "ok": True, "elapsed_ms": 0,
                   "out_file": cached.get("out_file"), "error": None,
                   "cached": True}
            touch_progress(job_dir)
            rich = dict(row)
            rich["observation"] = str(cached.get("observation") or "")
            rich["payload"] = _load_payload(row.get("out_file"))
            return rich
        started = time.perf_counter()
        result = _dispatch_gated(name, params)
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
        _cache_store(name, params, rich)
        return rich

    def parallel_call(specs, max_workers=None):
        """并发执行多个只读工具调用，返回与 specs 同序的 call_tool 结果列表。

        specs 形态宽容：[(name, params), ...] 或 [{"name":..., "params":...}, ...]，
        元素可省略 params（默认 {}）。用于把互不依赖的取数/搜索合并到一个 code_call
        里并发执行，缩短墙钟时间；失败不中断其余调用（逐项独立记录到 calls 台账）。

        定位（2027-01-01 调整）：本函数是**便利封装**（保序返回 + 逐项容错 + 省 token），
        **不是并发治理手段**。并发上限由 call_tool 内的进程级闸门统一管控，
        故模型自写 ThreadPoolExecutor 也同样受限；要不要用本函数由模型自己决定。

        max_workers 现在被**钳制**到配置上限 QD_CODE_CALL_PARALLEL_WORKERS：
        调小有效（更保守），调大无效（此前可自行调到任意值，实测 max_workers=100
        得到 100 并发，使该配置的限流保护失效）。即便这里开了更多线程，超出的线程
        也会阻塞在闸门上，不会形成真实并发。
        """
        items = list(specs or [])
        if not items:
            return []
        normalized = []
        for spec in items:
            if isinstance(spec, dict):
                name = spec.get("name") or spec.get("tool")
                params = spec.get("params") or spec.get("args") or {}
            elif isinstance(spec, (list, tuple)) and len(spec) >= 1:
                name = spec[0]
                params = spec[1] if len(spec) > 1 else {}
            else:
                continue
            normalized.append((str(name or "").strip(),
                               dict(params or {})))
        normalized = [(n, p) for n, p in normalized if n]
        if not normalized:
            return []
        workers = int(max_workers or _PARALLEL_WORKERS)
        # 硬钳制：不超过配置上限，也不超过任务数；下限 1。
        workers = max(1, min(workers, len(normalized), _PARALLEL_WORKERS))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            return list(executor.map(lambda item: call_tool(item[0], **item[1]),
                                     normalized))

    class _ToolsProxy:
        """代码面工具命名空间：tools.<name>(**params) → 解析后的数据。

        同时把 code_call 注入的 helper（`call_tool` / `parallel_call`）挂在
        `tools` 上：模型习惯以 `tools.<name>` 方式访问一切入口，此前只提供
        裸全局名，模型写 `tools.parallel_call(...)` 会报「无此工具」。两种写法
        等价，保留裸名兼容旧代码。
        """

        def __init__(self, helpers=None):
            self._names_cache = None
            self._provider = None
            self._helpers = dict(helpers or {})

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
            helper = self._helpers.get(name)
            if helper is not None:
                return helper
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

    tools = _ToolsProxy(helpers={"call_tool": call_tool, "parallel_call": parallel_call})

    # 自然导入与直接注入共享同一实现，不增加第二套执行器或 manifest。
    helper_module = types.ModuleType("call_tool")
    helper_module.__doc__ = "code_call 子进程内预注入的只读工具入口。"
    helper_module.call_tool = call_tool
    helper_module.parallel_call = parallel_call
    helper_module.tools = tools
    helper_module.gate_stats = gate_stats
    sys.modules["call_tool"] = helper_module

    # 让 `import tools` / `from tools import <name>` 也成立（Codex 风格下模型常写 import）。
    # 只是把同一 _ToolsProxy 暴露成模块；不引入第二套实现。
    tools_module = types.ModuleType("tools")
    tools_module.__doc__ = "code_call 子进程内预注入的只读工具命名空间（等同全局 tools）。"
    tools_module.__getattr__ = lambda name: getattr(tools, name)
    tools_module.__dir__ = lambda: dir(tools)
    sys.modules["tools"] = tools_module

    namespace = {
        "__name__": "__main__", "__file__": str(snippet),
        "call_tool": call_tool,
        "parallel_call": parallel_call,
        "tools": tools,
        "gate_stats": gate_stats,
        # 保留名预清洗后的用户变量初始别名；赋值只覆盖别名，不覆盖真正 helper。
        "_qd_call_tool_value": call_tool,
        "_qd_tools_value": tools,
        "_qd_parallel_call_value": parallel_call,
        "_qd_gate_stats_value": gate_stats,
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