# -*- coding: utf-8 -*-
"""tool_runner — 工具批量执行的通用入口（脚本化取数的确定性通道）。

【为什么要有它】工具结果逐条进 LLM 上下文，多对象任务会把预算烧穿（实测
「明天买什么股」13 步 prompt 4k→81k、17 步 budget_wrapped）。runner 让 agent
用 bash 一次调用覆盖多对象：结果落盘、stdout 只回观测——上下文增量受控，
数据在盘上不怕大小；脚本 + 产物落盘 = 可重放（可复测 KPI）。

【★观测层统一（规格《观测层落盘与分页开窗》§4.2/§11.4）】runner **不再自带**
落盘 / digest / preview：`_fn_adapter.execute()` 已把数据路由到 `observe()`
（全系统唯一裁切点 + 唯一落盘点）——工具全量 → observe() 落盘 + 开窗（≤
QD_OBS_MAX_BYTES）→ 返回「指针行 + 窗口 + footer」观测文本。runner 只负责：
  ① 解析注册表 + 执行（同 schema 校验、同幻觉参数容忍）；
  ② 把 observe() 产出的观测文本原样回 stdout（模型直接消费）；
  ③ 从 metadata 取 out_file 供脚本/模型定位全量原件。
落盘目录/台账/命名/footer 全由 observe() 统一口径，runner 无第二套摘要机制。

【同源同口径】按工具名从注册表解析并经 `FnToolAdapter.execute` 执行——与
LLM 工具调用同一条适配路径。提示词只点名本入口，不点名任何工具/模块路径
（app/agent/约束.md 第 5 条：拔插 + 扫描+docstring，禁硬连接）。

【安全红线】`requires_confirm` 的工具（trading 人工确认闸）**拒绝**经 runner
执行——runner 不经过 ActionInterceptor，放行即绕过确认闸。

【用法】（cwd = backend_api_python）
  python -m app.agent.tools._runner --list [关键词]          # 列注册表工具名
  python -m app.agent.tools._runner <tool_name> ['{"json":"args"}']
  python -m app.agent.tools._runner @batch.json              # 批模式
观测文本（指针行 + 窗口 + footer）直出 stdout；全量原件在 tmp/tool_output/run_<id>/。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..log import logger  # noqa: F401  统一日志口径


def resolve_adapter(name: str, provider=None) -> Tuple[Optional[Any], Optional[str]]:
    """按名解析注册表工具 → (FnToolAdapter, None)；未知 → (None, 错误说明)。"""
    try:
        from ._provider import ToolProvider
        provider = provider or ToolProvider.get_or_build()
        funcs = provider.get_functions()
        if name not in funcs:
            return None, (f"未知工具 {name}（注册表共 {len(funcs)} 个）。"
                          "用 search_resources 查名，或 --list 直接列。")
        adapter = FnToolAdapterLazy(funcs[name], domain=provider.get_domain(name))
        return adapter, None
    except Exception as e:
        return None, f"注册表解析失败: {type(e).__name__}: {e}"


class FnToolAdapterLazy:
    """延迟构造的 FnToolAdapter 薄壳（import mimoagent 是重依赖，按需加载）。"""

    def __init__(self, func, domain: str):
        self._func = func
        self._domain = domain
        self._adapter = None

    def _real(self):
        if self._adapter is None:
            from ._fn_adapter import FnToolAdapter
            self._adapter = FnToolAdapter(self._func, domain=self._domain)
        return self._adapter

    @property
    def name(self) -> str:
        return self._real().name

    @property
    def requires_confirm(self) -> bool:
        return bool(getattr(self._real(), "requires_confirm", False))

    def execute(self, params: Any):
        # execute() 内部已走 observe()（唯一裁切点+落盘点），返回观测文本
        return self._real().execute(params)


def run_tool(name: str, params: Optional[Dict[str, Any]] = None, *,
             provider=None) -> Dict[str, Any]:
    """按名执行工具：观测由 observe() 统一产出，runner 只回观测文本 + 原件路径。

    Returns:
        {"ok": bool, "tool": str, "elapsed_ms": int, "out_file": str|None,
         "observation": str, "error": str?}
        observation = observe() 产出的「指针行 + 窗口 + footer」（喂 LLM 的形态）；
        out_file = 全量原件路径（脚本/模型定位用，来自 observe() metadata）。
    """
    adapter, err = resolve_adapter(name, provider=provider)
    if err:
        return {"ok": False, "tool": name, "elapsed_ms": 0, "out_file": None,
                "observation": f"[runner] {err}", "error": err}
    if adapter.requires_confirm:
        msg = (f"工具 {name} 带人工确认闸（requires_confirm），不可经 runner 执行——"
               "请在对话内直接调用，走交易确认流程。")
        return {"ok": False, "tool": name, "elapsed_ms": 0, "out_file": None,
                "observation": f"[runner] {msg}", "error": msg}

    t0 = time.perf_counter()
    out = adapter.execute(params or {})
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    observation = str(getattr(out, "output", "") or "")
    ok = bool(getattr(out, "success", True))
    meta = dict(getattr(out, "metadata", {}) or {})
    out_file = meta.get("out_file")
    res = {"ok": ok, "tool": name, "elapsed_ms": elapsed_ms,
           "out_file": out_file, "observation": observation}
    if not ok:
        res["error"] = observation[:300]
    return res


def _batch_view(obs: str) -> str:
    """批模式压缩观测：只保留 <path> 指针行 + footer（不含 content 窗口，K8）。

    批模式一次调用多个工具，stdout 经 bash `_bound_output` 会二次裁切；整段观测
    会被拦腰截断。此处只回「指针行 + footer」，让模型凭指针去 read 落盘原件。
    """
    lines = (obs or "").splitlines()
    path = next((l for l in lines if l.startswith("<path>")), "")
    ftr = ""
    for l in reversed(lines):
        s = l.strip()
        if s and s != "</content>":
            ftr = l
            break
    return (path + "\n" + ftr) if path else (obs or "")[:500]


def _run_batch(calls: list, provider=None) -> Dict[str, Any]:
    """批模式：一次 runner 进程执行多个 (tool, params) 调用。

    calls 元素形态宽容：{"tool": str, "args": dict} / {"tool": str, "params": dict} /
    {"tool": str, **顶层参数} / [tool, params]。每调用独立观测（observe() 独立落盘），
    任一失败不中断后续。
    """
    results = []
    for i, call in enumerate(calls or [], 1):
        tool, params = "", {}
        try:
            if isinstance(call, dict):
                tool = str(call.get("tool") or call.get("name") or "").strip()
                inner = call.get("args") if "args" in call else call.get("params")
                params = dict(inner) if isinstance(inner, dict) else \
                    {k: v for k, v in call.items()
                     if k not in ("tool", "name", "args", "params")}
            elif isinstance(call, (list, tuple)) and len(call) >= 2:
                tool = str(call[0]).strip()
                params = dict(call[1]) if isinstance(call[1], dict) else {}
        except Exception:
            pass
        if not tool:
            results.append({"ok": False, "tool": "", "call_index": i,
                            "observation": f"[runner] 批第 {i} 项无 tool 名，跳过",
                            "error": f"批第 {i} 项无 tool 名"})
            continue
        res = run_tool(tool, params, provider=provider)
        res["call_index"] = i
        results.append(res)
    ok_n = sum(1 for r in results if r.get("ok"))
    return {"ok": ok_n == len(results) and bool(results), "batch": True,
            "results": results}


def _read_params_text(raw_params: str) -> str:
    """读取 runner 参数文本（支持 `@文件`），并做 Windows POSIX 绝对路径回退。

    model 常把 batch.json 由 git-bash 写到 POSIX 绝对路径（如 /tmp/agent_work/batch.json），
    而 runner 是原生 Windows Python，`Path("/tmp/...")` 会解析成当前盘 `\\tmp\\...`、
    未必等于 bash 那边写的真实目录 → 旧版 read_text 抛 FileNotFoundError 直接崩栈。
    这里按「原样 → cwd 相对 → TEMP 映射」逐个候选尝试，全部失败才抛 OSError。
    """
    if not raw_params or not raw_params.startswith("@"):
        return raw_params
    p = raw_params[1:]
    candidates = [p]
    try:
        from ..paths import backend_root
        _backend = str(backend_root())   # backend 根（向上搜索，不依赖深度）
    except Exception:
        _backend = ""
    if os.name == "nt" and p.startswith("/"):
        candidates.append(p.lstrip("/"))                 # 相对 cwd
        tail = p[len("/tmp/"):] if p.startswith("/tmp/") else os.path.basename(p)
        candidates.append(os.path.join(tempfile.gettempdir(), tail))  # git-bash /tmp ≈ TEMP
    elif _backend:
        bname = os.path.basename(p)
        candidates += [os.path.join(_backend, p),
                       os.path.join(_backend, "tmp", p),
                       os.path.join(_backend, "tmp", bname)]
    last = None
    for c in candidates:
        try:
            return Path(c).read_text(encoding="utf-8-sig")
        except OSError as e:
            last = e
    raise FileNotFoundError(f"{p}（已尝试: {candidates}）") from last


def _parse_concat_json_objects(text: str) -> list:
    """把「多个 JSON 对象并列」的文本解析为对象列表——宽容计划示例的非法写法。"""
    if not text or not text.strip():
        return []
    dec = json.JSONDecoder()
    idx, n, out = 0, len(text), []
    while idx < n:
        while idx < n and text[idx] in " \t\r\n,":
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = dec.raw_decode(text, idx)
        except ValueError:
            return []
        out.append(obj)
        idx = end
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.agent.tools._runner",
        description="工具批量执行通用入口：观测由 observe() 统一产出，stdout 回观测文本。")
    parser.add_argument("tool", nargs="?", help="工具名（注册表按名解析）")
    parser.add_argument("params", nargs="?", default="{}",
                        help="参数 JSON 串，或 '@文件路径'（推荐：先写参数文件再引用）")
    parser.add_argument("--list", nargs="?", const="", default=None, metavar="KW",
                        help="列出注册表工具名（可选关键词过滤）")
    args = parser.parse_args(argv)

    from ._provider import ToolProvider
    provider = ToolProvider.get_or_build()

    if args.list is not None:
        names = sorted(provider.get_functions())
        if args.list:
            names = [n for n in names if args.list.lower() in n.lower()]
        print(f"[runner] {len(names)} tools")
        for n in names:
            print("  " + n)
        return 0

    if not args.tool:
        parser.error("缺少工具名（或用 --list 查看可用工具）")
    # 位置宽容：只给 `@file` 时 argparse 会把它当 tool——此处回正为 params 文件
    if isinstance(args.tool, str) and args.tool.startswith("@"):
        args.params, args.tool = args.tool, ""
    raw_params = (args.params or "").strip()
    try:
        raw_text = _read_params_text(raw_params)
    except OSError as e:
        print(f"[runner] 参数文件读取失败: {e}——若为 /tmp 等 POSIX 绝对路径，"
              "请改用相对路径 tmp/... 或确认文件确实存在", file=sys.stderr)
        return 2
    try:
        params = json.loads(raw_text) if raw_text.strip() else {}
    except json.JSONDecodeError as e:
        objs = _parse_concat_json_objects(raw_text)
        if len(objs) >= 1 and all(isinstance(o, (dict, list, tuple)) for o in objs):
            batch = _run_batch(objs, provider=provider)
            for r in batch.get("results", []):
                print(_batch_view(r.get("observation", "")))
            return 0 if batch.get("ok") else 1
        print(f"[runner] 参数 JSON 解析失败: {e}", file=sys.stderr)
        return 2

    # 批模式：{"calls":[...]} / {"tasks":[...]} / 裸数组 [...]
    if isinstance(params, list):
        batch_calls = list(params)
    elif isinstance(params, dict) and "tool" not in params:
        if isinstance(params.get("calls"), (list, tuple)):
            batch_calls = list(params["calls"])
        elif isinstance(params.get("tasks"), (list, tuple)):
            batch_calls = list(params["tasks"])
        else:
            batch_calls = None
    else:
        batch_calls = None
    if batch_calls is not None:
        batch = _run_batch(batch_calls, provider=provider)
        for r in batch.get("results", []):
            print(_batch_view(r.get("observation", "")))
        return 0 if batch.get("ok") else 1

    if not isinstance(params, dict):
        params = {"_raw": params}

    # 入参形态宽容：模型天然把参数写成 LLM tool_call 形态 {"tool":"x","args":{...}}
    if isinstance(params.get("tool"), str):
        file_tool = str(params["tool"]).strip()
        inner = params.get("args") if "args" in params else params.get("params")
        params = dict(inner) if isinstance(inner, dict) else \
            {k: v for k, v in params.items() if k not in ("tool", "args", "params")}
        if not args.tool:
            args.tool = file_tool
        elif args.tool != file_tool:
            print(f"[runner] 警告：位置工具 {args.tool} 与文件内 tool {file_tool} 不一致，"
                  "以文件为准", file=sys.stderr)
            args.tool = file_tool

    res = run_tool(args.tool, params, provider=provider)
    print(res.get("observation", ""))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
