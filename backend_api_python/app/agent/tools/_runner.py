# -*- coding: utf-8 -*-
"""tool_runner — 工具批量执行的通用入口（脚本化取数的确定性通道）。

【为什么要有它】工具结果逐条进 LLM 上下文，多对象任务会把预算烧穿（实测
「明天买什么股」13 步 prompt 4k→81k、17 步 budget_wrapped）。runner 让 agent
用 bash 一次调用覆盖多对象：结果落盘 `tmp/tool_output/`，stdout 只回摘要与
文件路径——上下文增量约 300 tokens，数据在盘上不怕大小；脚本 + 产物落盘 =
可重放（可复测 KPI）。落盘的是 `ToolOutput.output`（与 LLM 观测逐字同格式）。

【同源同口径】按工具名从注册表解析并经 `FnToolAdapter.execute` 执行——与
LLM 工具调用同一条适配路径（同 schema 校验、同幻觉参数容忍、同序列化）。
提示词只点名本入口，不点名任何工具/模块路径（app/agent/约束.md 第 5 条：
拔插 + 扫描+docstring，禁硬连接）。

【安全红线】`requires_confirm` 的工具（trading 人工确认闸）**拒绝**经 runner
执行——runner 不经过 ActionInterceptor，放行即绕过确认闸。

【用法】（cwd = backend_api_python）
  python -m app.agent.tools._runner --list [关键词]          # 列注册表工具名
  python -m app.agent.tools._runner <tool_name> ['{"json":"args"}'] [--limit 600]
  python -m app.agent.tools._runner @batch.json              # 批模式（2026-12-05）
结果文件：`tmp/tool_output/<tool>_<args-hash8>_<时间戳>.txt`；
观测日志：`tmp/tool_output/runner_log.jsonl`（逐次追加，供跨轮追责）。
落盘的是 `ToolOutput.output`（与 LLM 观测逐字同格式）。

【批模式】batch.json = {"calls":[{"tool":"get_fund_flow","args":{"codes":"600519,000858"}},
{"tool":"technical_analysis","args":{"codes":"600519,000858"}},...]}——**一次进程跑完
多个工具调用**（省逐工具的子进程启动 ≈2~3s/次）；每调用独立落盘、独立 ok，
任一失败不中断后续。多标的 codes 传逗号分隔**一次传完**（工具层支持多只，
逐只调用会复制整条取数管道打数据源限流）。

【与防线的关系】runner 是"多对象取数"的首选路径；单对象小结果直接调工具
依旧合理。步间压缩（qd_budgeting）与同参数重复提醒（qd_agent）保留为兜底
——防线不依赖模型是否选用 runner。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..log import logger  # noqa: F401  统一日志口径

#: stdout 摘要里观测文本的默认预览长度（字符）。全文在落盘文件里。
DEFAULT_PREVIEW_CHARS = 600
#: 观测日志与产物默认目录（相对 cwd=backend_api_python）
DEFAULT_OUT_DIR = "tmp/tool_output"


def resolve_adapter(name: str, provider=None) -> Tuple[Optional[Any], Optional[str]]:
    """按名解析注册表工具 → (FnToolAdapter, None)；未知 → (None, 错误说明)。"""
    try:
        from ._provider import ToolProvider
        provider = provider or ToolProvider.get_or_build()
        funcs = provider.get_functions()
        if name not in funcs:
            return None, (f"未知工具 {name}（注册表共 {len(funcs)} 个）。"
                          "用 search_tools/search_resources 查名，或 --list 直接列。")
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

    @property
    def capture_raw(self) -> bool:
        return getattr(self._real(), "capture_raw", False)

    @capture_raw.setter
    def capture_raw(self, v: bool) -> None:
        self._real().capture_raw = bool(v)

    def execute(self, params: Any):
        return self._real().execute(params)


def run_tool(name: str, params: Optional[Dict[str, Any]] = None, *,
             provider=None, out_dir: Optional[str] = None,
             limit: int = DEFAULT_PREVIEW_CHARS) -> Dict[str, Any]:
    """按名执行工具：结果落盘，返回摘要 dict（stdout 呈现由 main 负责）。

    Returns:
        {"ok": bool, "tool": str, "elapsed_ms": int, "bytes": int,
         "out_file": str|None, "summary_lines": [str, ...], "error": str?}
    """
    adapter, err = resolve_adapter(name, provider=provider)
    if err:
        return {"ok": False, "tool": name, "error": err, "summary_lines": [f"[runner] {err}"]}
    if adapter.requires_confirm:
        msg = (f"工具 {name} 带人工确认闸（requires_confirm），不可经 runner 执行——"
               "请在对话内直接调用，走交易确认流程。")
        return {"ok": False, "tool": name, "error": msg, "summary_lines": [f"[runner] {msg}"]}

    t0 = time.perf_counter()
    try:
        adapter.capture_raw = True          # 结构化快照（脚本消费用；主循环不受影响）
    except Exception:
        pass
    out = adapter.execute(params or {})
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    text = str(getattr(out, "output", "") or "")
    ok = bool(getattr(out, "success", True))
    meta = dict(getattr(out, "metadata", {}) or {})
    raw_json = meta.get("qd_raw_json")

    out_dir_p = Path(out_dir) if out_dir else Path(DEFAULT_OUT_DIR)
    out_dir_p.mkdir(parents=True, exist_ok=True)
    fp = hashlib.sha1(
        (name + json.dumps(params or {}, sort_keys=True, ensure_ascii=False)).encode("utf-8")
    ).hexdigest()[:8]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    fpath = out_dir_p / f"{name}_{fp}_{stamp}.txt"
    fpath.write_text(text, encoding="utf-8")
    # 结构化产物（2026-12-04）：脚本消费的**首选**——python -c/json.load 直接解析，
    # 不用猜文本格式（实测模型对 TSV/混合文本反复猜字段名，重试到超预算）。
    data_path = None
    if raw_json:
        data_path = fpath.with_suffix(".json")
        data_path.write_text(raw_json, encoding="utf-8")

    # 观测日志（跨轮追责：与 trace 互补；runner 不在 LLM 循环里，没有 run 级 trace）
    try:
        with (out_dir_p / "runner_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "tool": name, "ok": ok, "elapsed_ms": elapsed_ms,
                "bytes": len(text.encode("utf-8")), "out_file": str(fpath),
                "params_keys": sorted((params or {}).keys()),
                "domain": meta.get("domain", ""),
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass

    preview = text[: max(0, int(limit))]
    tail = "" if len(text) <= limit else \
        f"\n…[预览截断，全文 {len(text)} 字符见上方文件]"
    summary_lines = [
        f"[runner] tool={name} ok={ok} elapsed_ms={elapsed_ms} bytes={len(text.encode('utf-8'))}",
        # 参数回显（2026-12-04）：模型据此立即看到参数是否生效，不再盲重试
        "[runner] params_used=" + json.dumps(params or {}, ensure_ascii=False)[:300],
        f"[runner] saved={fpath}",
    ]
    if meta.get("dropped_params"):
        # 丢弃告警进 **stdout**（run K 教训：只进 stderr 模型看不到，误以为参数生效）
        summary_lines.append(
            f"[runner] ⚠ 已丢弃未知参数 {list(meta['dropped_params'])}——"
            "如需生效请核对工具参数名（当前按默认参数执行）")
    if data_path is not None:
        summary_lines.append(f"[runner] data={data_path}（结构化 JSON，脚本消费首选）")
    summary_lines += [
        f"[runner] preview<<\n{preview}{tail}\n>>",
        # 读取纪律（2026-12-04 实测：模型 runner 用对了，但 cat/read 全文把省下的
        # 上下文又搬回去；且猜文本格式反复重试）。产物读取方式在**工具自身输出面**
        # 声明（约束第 5 条：权威面=扫描+docstring/工具输出，不塞提示词文件）。
        "[runner] 读取提示：脚本消费用 data 那个 JSON（python -c \"import json;...\"）；"
        "文本细节用 grep/head 过滤——**不要 cat/read 全文**（全文进上下文会吃掉 runner 省下的预算）。",
    ]
    res = {"ok": ok, "tool": name, "elapsed_ms": elapsed_ms,
           "bytes": len(text.encode("utf-8")), "out_file": str(fpath),
           "summary_lines": summary_lines}
    if meta.get("dropped_params"):
        res["dropped_params"] = meta["dropped_params"]   # 幻觉参数留痕（与对话内调用同口径）
    if not ok:
        res["error"] = text[:200]
    return res


def _run_batch(calls: list, provider=None, out_dir: Optional[str] = None,
               limit: int = DEFAULT_PREVIEW_CHARS) -> Dict[str, Any]:
    """批模式：一次 runner 进程执行多个 (tool, params) 调用（2026-12-05）。

    【为什么】实测模型对 phases 的 channel=runner 步是**逐工具开 bash 子进程**
    （3 个工具 = 3 次 `python -m ..._runner <tool> @params`），每次都付一遍
    解释器启动 + 注册表冷启动 ≈2~3s；且每工具一个参数文件，写盘指令琐碎。
    批模式一次进程跑完 calls 数组，逐调用独立落盘（与单模式同文件名规范），
    stdout 只回一份合并摘要。

    calls 元素形态宽容（与单模式入参宽容同源）：
      {"tool": str, "args": dict} / {"tool": str, **顶层参数} / [tool, params]；
    任一调用失败不中断后续（逐条独立 ok 标记）。
    """
    results = []
    for i, call in enumerate(calls or [], 1):
        tool, params = "", {}
        try:
            if isinstance(call, dict):
                tool = str(call.get("tool") or call.get("name") or "").strip()
                inner = call.get("args")
                params = dict(inner) if isinstance(inner, dict) else \
                    {k: v for k, v in call.items() if k not in ("tool", "name")}
            elif isinstance(call, (list, tuple)) and len(call) >= 2:
                tool = str(call[0]).strip()
                params = dict(call[1]) if isinstance(call[1], dict) else {}
        except Exception:
            pass
        if not tool:
            results.append({"ok": False, "tool": "", "error": f"批第 {i} 项无 tool 名",
                            "summary_lines": [f"[runner] 批第 {i} 项无 tool 名，跳过"]})
            continue
        res = run_tool(tool, params, provider=provider, out_dir=out_dir, limit=limit)
        res["call_index"] = i
        results.append(res)
    ok_n = sum(1 for r in results if r.get("ok"))
    summary_lines = [
        f"[runner] 批模式：{ok_n}/{len(results)} 个调用成功",
    ]
    for r in results:
        head = next((l for l in r.get("summary_lines", []) if l.startswith("[runner] tool=")), "")
        saved = next((l for l in r.get("summary_lines", []) if l.startswith("[runner] saved=")), "")
        data = next((l for l in r.get("summary_lines", []) if l.startswith("[runner] data=")), "")
        err = r.get("error") or ""
        summary_lines.append(f"  #{r.get('call_index')} {head or '[runner] tool=' + r.get('tool','')} "
                             f"{('FAIL: ' + str(err)[:120]) if err else 'ok'}")
        if saved:
            summary_lines.append(f"    {saved}")
        if data:
            summary_lines.append(f"    {data}")
    return {"ok": ok_n == len(results) and bool(results), "batch": True,
            "results": results, "summary_lines": summary_lines}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.agent.tools._runner",
        description="工具批量执行通用入口：结果落盘 tmp/tool_output/，stdout 只回摘要。")
    parser.add_argument("tool", nargs="?", help="工具名（注册表按名解析）")
    parser.add_argument("params", nargs="?", default="{}",
                        help="参数 JSON 串，或 '@文件路径'（推荐：先写参数文件再引用，"
                             "避开 shell 引号转义）")
    parser.add_argument("--limit", type=int, default=DEFAULT_PREVIEW_CHARS,
                        help="stdout 预览字符数（默认 600；全文在落盘文件）")
    parser.add_argument("--out-dir", default=None, help="产物目录（默认 tmp/tool_output）")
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
    # 位置宽容（2026-12-04）：只给 `@file` 时 argparse 会把它当 tool——此处回正为
    # params 文件（tool 在文件内 {"tool":...}）。模型两种写法都自然：
    #   `<tool> @params.json` 或  `@call.json`（文件带 tool）。
    if isinstance(args.tool, str) and args.tool.startswith("@"):
        args.params, args.tool = args.tool, ""
    raw_params = (args.params or "").strip()
    try:
        if raw_params.startswith("@"):
            # utf-8-sig：兼容带 BOM 的参数文件（Windows 记事本/PowerShell 写出常见）
            params = json.loads(Path(raw_params[1:]).read_text(encoding="utf-8-sig"))
        else:
            params = json.loads(raw_params) if raw_params else {}
        if not isinstance(params, dict):
            params = {"_raw": params}
    except json.JSONDecodeError as e:
        print(f"[runner] 参数 JSON 解析失败: {e}", file=sys.stderr)
        return 2

    # ── 批模式（2026-12-05）：{"calls":[{tool,args},...]} 一次进程跑多工具 ──
    # 触发判据：顶层只带 calls 键且是 list ⇒ 批；单模式其余行为零改动。
    # 实测痛点：模型对 channel=runner 步逐工具开 bash 子进程（3 工具=3 次启动
    # +3 个参数文件），批模式一次进程跑完，每调用独立落盘同单模式文件名规范。
    if isinstance(params.get("calls"), (list, tuple)) and "tool" not in params:
        batch = _run_batch(list(params["calls"]), provider=provider,
                           out_dir=args.out_dir, limit=args.limit)
        for line in batch.get("summary_lines", []):
            print(line)
        return 0 if batch.get("ok") else 1

    # 入参形态宽容（2026-12-04）：模型天然把参数写成 LLM tool_call 形态
    # {"tool":"x","args":{...}}（实测 run K 因此被当"幻觉参数"丢弃、默认参数执行、
    # 反复重试到超预算）。此处接受两种形态并统一成 (tool, 纯参数 dict)：
    #   ① 位置参数给了 tool + 文件是纯参数对象（原契约）
    #   ② 文件自带 {"tool":...,"args":{...}}（tool 可省略）或 {"tool":..., <顶层参数>}
    if isinstance(params.get("tool"), str):
        file_tool = str(params["tool"]).strip()
        inner = params.get("args")
        params = dict(inner) if isinstance(inner, dict) else \
            {k: v for k, v in params.items() if k != "tool"}
        if not args.tool:
            args.tool = file_tool
        elif args.tool != file_tool:
            print(f"[runner] 警告：位置工具 {args.tool} 与文件内 tool {file_tool} 不一致，"
                  "以文件为准", file=sys.stderr)
            args.tool = file_tool

    res = run_tool(args.tool, params, provider=provider, out_dir=args.out_dir,
                   limit=args.limit)
    for line in res.get("summary_lines", []):
        print(line)
    if res.get("dropped_params"):
        print(f"[runner] dropped_params（幻觉参数已丢弃，与对话内调用同口径）: {res['dropped_params']}",
              file=sys.stderr)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
