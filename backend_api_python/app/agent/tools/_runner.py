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

【批模式】batch.json 入参宽容三种顶层形态：
  {"calls":[{"tool":"get_fund_flow","args":{"codes":"600519,000858"}}, ...]}、
  {"tasks":[...]}、以及裸数组 `[{"tool":..., "params":{...}}, ...]`（计划示例写法）；
  单条元素键名 `args` / `params` 均可。**一次进程跑完多个工具调用**（省逐工具子进程
  启动 ≈2~3s/次）；每调用独立落盘、独立 ok，任一失败不中断后续。多标的 codes 传逗号
  分隔**一次传完**（工具层支持多只，逐只调用会复制整条取数管道打数据源限流）。

【与防线的关系】runner 是"多对象取数"的首选路径；单对象小结果直接调工具
依旧合理。步间压缩（qd_budgeting）与同参数重复提醒（qd_agent）保留为兜底
——防线不依赖模型是否选用 runner。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..log import logger  # noqa: F401  统一日志口径

#stdout 摘要里观测文本的默认预览长度（字符）。全文在落盘文件里。
DEFAULT_PREVIEW_CHARS = 600
#观测日志与产物默认目录（相对 cwd=backend_api_python）
DEFAULT_OUT_DIR = "tmp/tool_output"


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

    @property
    def capture_raw(self) -> bool:
        return getattr(self._real(), "capture_raw", False)

    @capture_raw.setter
    def capture_raw(self, v: bool) -> None:
        self._real().capture_raw = bool(v)

    def execute(self, params: Any):
        return self._real().execute(params)


# digest 摘要封顶：每条记录取有限「标量短字段」，总记录数/总字符双封顶。
# 目的：让 stdout 直接带够汇总用的关键字段，模型不必再开 bash 回读 JSON
#（2026-12-06 2.txt 实测：批执行跑通后模型连开 3~4 次 bash 分文件读 JSON，
# 触发 bash 螺旋断路，多花 3 步）。通用结构识别，不绑任何领域/字段名。
_DIGEST_MAX_RECORDS = 40
_DIGEST_MAX_FIELDS = 10
_DIGEST_MAX_CHARS = 4000
# 顶层标量凑不够 max_fields 时，向下钻探嵌套 dict 的最大层数。
# 覆盖 get_capital_summary 这类「单记录、关键字段全在 summary.margin/block_trade 里」
# 的结构：只取顶层会得空摘要 → 模型被迫 cat 全文（2026-12-06 单股 run 实证）。
_DIGEST_NESTED_DEPTH = 2


def _is_digest_scalar(v: Any) -> bool:
    """digest 采不采集该值：布尔/数值/≤24 字短串（跳过 None、dict/list、长文本）。"""
    return (isinstance(v, bool)
            or isinstance(v, (int, float))
            or (isinstance(v, str) and 0 < len(v) <= 24))


def _fmt_kv(k: str, v: Any) -> str:
    return f"{k}={str(v).lower() if isinstance(v, bool) else v}"


def _iter_nested_leaves(d: dict, *, max_depth: int, _depth: int = 0, _prefix: str = ""):
    """在嵌套 dict 内递归取标量叶子，键名用点号串起（如 summary.margin.rz_balance_yi）。"""
    for k, v in d.items():
        if _is_digest_scalar(v):
            yield f"{_prefix}{k}", v
        elif isinstance(v, dict) and _depth < max_depth:
            yield from _iter_nested_leaves(v, max_depth=max_depth,
                                           _depth=_depth + 1, _prefix=f"{_prefix}{k}.")


def _digest_records(raw_json: Optional[str], *, max_records: int = _DIGEST_MAX_RECORDS,
                    max_fields: int = _DIGEST_MAX_FIELDS,
                    max_chars: int = _DIGEST_MAX_CHARS) -> str:
    """结构化 JSON → 精简「关键字段摘要」（供 stdout 直接汇总，免回读文件）。

    结构识别（通用、不绑领域）：优先把顶层 records 容器取出——`results`/`data`/
    `boards`/`stocks`/`rows`/`items` 键下的 dict-of-dict 或 list-of-dict；否则顶层
    本身是 dict-of-dict 或 list。
    字段采集两遍制（保证不退步）：
      ① 先取顶层「标量短字段」（数值/布尔/≤24字短串）——与旧行为逐字一致；
      ② 顶层凑不够 max_fields 时，才下钻嵌套 dict 取叶子（键名点号串接），
         专门救 get_capital_summary 这类「关键字段全在 summary.* 里」的单记录结构。
    跳过 None、list、长文本；总记录数与总字符封顶。
    无法识别为结构化记录 → 返回空串（调用方回退到 preview）。
    """
    if not raw_json:
        return ""
    try:
        obj = json.loads(raw_json)
    except (ValueError, TypeError):
        return ""

    def _records(o):
        if isinstance(o, list):
            return [(None, r) for r in o if isinstance(r, dict)]
        if isinstance(o, dict):
            for key in ("results", "data", "boards", "stocks", "rows", "items"):
                v = o.get(key)
                if isinstance(v, dict) and v and all(isinstance(x, dict) for x in v.values()):
                    return [(k, x) for k, x in v.items()]
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    return [(None, x) for x in v]
            vals = [x for x in o.values() if isinstance(x, dict)]
            if vals and len(vals) == len(o):        # 顶层即 dict-of-dict
                return [(k, x) for k, x in o.items()]
            return [(None, o)]                       # 单条记录
        return []

    recs = _records(obj)
    if not recs:
        return ""

    def _rid(rid, rec):
        if rid is not None:
            return str(rid)
        for k in ("code", "symbol", "stock_code", "name", "date", "board"):
            v = rec.get(k)
            if isinstance(v, (str, int)) and not isinstance(v, bool):
                return str(v)
        return ""

    out, used = [], 0
    for rid, rec in recs:
        if len(out) >= max_records:
            out.append(f"…（共 {len(recs)} 条，摘要已截断；完整字段见落盘文件）")
            break
        parts, n = [], 0
        # ① 顶层标量：与旧行为逐字一致（嵌套叶子不得挤占顶层关键字段 → 不倒退回退）
        for k, v in rec.items():
            if n >= max_fields:
                break
            if _is_digest_scalar(v):
                parts.append(_fmt_kv(k, v)); n += 1
        # ② 顶层不足时，下钻嵌套 dict 取叶子（救 get_capital_summary 这类单记录嵌套结构）
        if n < max_fields:
            for k, v in rec.items():
                if n >= max_fields:
                    break
                if isinstance(v, dict):
                    for lk, lv in _iter_nested_leaves(v, max_depth=_DIGEST_NESTED_DEPTH):
                        if n >= max_fields:
                            break
                        parts.append(_fmt_kv(lk, lv)); n += 1
        if not parts:
            continue
        rid_s = _rid(rid, rec)
        line = (f"{rid_s}  " if rid_s else "") + " ".join(parts)
        if used + len(line) + 1 > max_chars:
            out.append("…（摘要超长，已截断；完整字段见落盘文件）")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def run_tool(name: str, params: Optional[Dict[str, Any]] = None, *,
             provider=None, out_dir: Optional[str] = None,
             limit: int = DEFAULT_PREVIEW_CHARS) -> Dict[str, Any]:
    """按名执行工具：结果落盘，返回摘要 dict（stdout 呈现由 main 负责）。

    Returns:
        {"ok": bool, "tool": str, "elapsed_ms": int, "bytes": int,
         "out_file": str|None, "digest": str, "summary_lines": [str, ...], "error": str?}
        digest 为结构化 JSON 的关键字段摘要（一记录一行，供 stdout 直接汇总）。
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
    digest = _digest_records(raw_json)

    out_dir_p = Path(out_dir) if out_dir else Path(DEFAULT_OUT_DIR)
    out_dir_p.mkdir(parents=True, exist_ok=True)
    fp = hashlib.sha1(
        (name + json.dumps(params or {}, sort_keys=True, ensure_ascii=False)).encode("utf-8")
    ).hexdigest()[:8]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    fpath = out_dir_p / f"{name}_{fp}_{stamp}.txt"
    fpath.write_text(text, encoding="utf-8")
    # 结构化产物：脚本消费的**首选**——python -c/json.load 直接解析，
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
        # 参数回显：模型据此立即看到参数是否生效，不再盲重试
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
    if digest:
        # 关键字段已在 stdout：据此直接汇总即可，避免再开 bash 回读 JSON（省步数/上下文）
        summary_lines.append(f"[runner] digest<<\n{digest}\n>>")
    summary_lines += [
        f"[runner] preview<<\n{preview}{tail}\n>>",
        # 读取纪律（ 实测：模型 runner 用对了，但 cat/read 全文把省下的
        # 上下文又搬回去；且猜文本格式反复重试）。产物读取方式在**工具自身输出面**
        # 声明（约束第 5 条：权威面=扫描+docstring/工具输出，不塞提示词文件）。
        ("[runner] 读取提示：上面的 digest 已含关键字段，**据此汇总即可、不要再回读文件**；"
         "确需某字段明细时用 grep/head 过滤单个 data= 文件，**不要 cat/read 全文**。"),
    ]
    res = {"ok": ok, "tool": name, "elapsed_ms": elapsed_ms,
           "bytes": len(text.encode("utf-8")), "out_file": str(fpath),
           "digest": digest,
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
      {"tool": str, "args": dict} / {"tool": str, "params": dict} /
      {"tool": str, **顶层参数} / [tool, params]；
    顶层本身可为 {"calls":[...]} / {"tasks":[...]} / 裸数组（main 分流）；
    任一调用失败不中断后续（逐条独立 ok 标记）。
    """
    results = []
    for i, call in enumerate(calls or [], 1):
        tool, params = "", {}
        try:
            if isinstance(call, dict):
                tool = str(call.get("tool") or call.get("name") or "").strip()
                # 键名宽容：args（runner 原生）/ params（计划示例常见写法）都接受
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
        digest = r.get("digest")
        if digest:
            # 每调用直接带关键字段（一记录一行），模型无需再开 bash 读 JSON
            summary_lines.append("    digest<<")
            summary_lines += ["      " + ln for ln in digest.splitlines()]
            summary_lines.append("    >>")
    return {"ok": ok_n == len(results) and bool(results), "batch": True,
            "results": results, "summary_lines": summary_lines}


def _read_params_text(raw_params: str) -> str:
    """读取 runner 参数文本（支持 `@文件`），并做 Windows POSIX 绝对路径回退。

    model 常把 batch.json 由 git-bash 写到 POSIX 绝对路径（如 /tmp/agent_work/batch.json），
    而 runner 是原生 Windows Python，`Path("/tmp/...")` 会解析成当前盘 `\\tmp\\...`、未必
    等于 bash 那边写的真实目录 → 旧版 read_text 抛 FileNotFoundError 直接崩栈（2026-12-06
    单股 run 实证）。这里按「原样 → cwd 相对 → TEMP 映射」逐个候选尝试，全部失败才抛
    OSError（由调用方转成干净错误，不再出 Traceback）。
    """
    if not raw_params or not raw_params.startswith("@"):
        return raw_params
    p = raw_params[1:]
    candidates = [p]
    try:
        _backend = str(Path(__file__).resolve().parents[3])   # backend_api_python 根（_runner.py 在 app/agent/tools/）
    except Exception:
        _backend = ""
    if os.name == "nt" and p.startswith("/"):
        candidates.append(p.lstrip("/"))                 # 相对 cwd
        tail = p[len("/tmp/"):] if p.startswith("/tmp/") else os.path.basename(p)
        candidates.append(os.path.join(tempfile.gettempdir(), tail))  # git-bash /tmp ≈ TEMP
    elif _backend:
        # 相对/裸文件名：补「backend_api_python 根 / tmp 子目录」候选——兼容 git-bash 写、
        # 原生 Windows Python 读时二者 cwd 不一致（实测 `@batch.json` / `@tmp/batch.json` 找不到）。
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
    """把「多个 JSON 对象并列」的文本解析为对象列表——宽容计划示例的非法写法。

    合法 JSON（对象/数组/{"calls":...}）走 json.loads 正常路径；只有 loads 失败
    （典型是 `{..}\\n{..}\\n{..}` 这种对象逐行并列、外层没有数组括号）才回退到这里，
    用 raw_decode 逐个吃掉对象。解析不出 → 返回 []（调用方按原错误处理）。
    """
    if not text or not text.strip():
        return []
    dec = json.JSONDecoder()
    idx, n, out = 0, len(text), []
    while idx < n:
        while idx < n and text[idx] in " \t\r\n,":   # 跳过空白与对象间逗号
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
    # 位置宽容：只给 `@file` 时 argparse 会把它当 tool——此处回正为
    # params 文件（tool 在文件内 {"tool":...}）。模型两种写法都自然：
    #   `<tool> @params.json` 或  `@call.json`（文件带 tool）。
    if isinstance(args.tool, str) and args.tool.startswith("@"):
        args.params, args.tool = args.tool, ""
    raw_params = (args.params or "").strip()
    try:
        raw_text = _read_params_text(raw_params)   # 支持 @文件 + Windows /tmp 回退，失败不崩栈
    except OSError as e:
        print(f"[runner] 参数文件读取失败: {e}——若为 /tmp 等 POSIX 绝对路径，"
              "请改用相对路径 tmp/... 或确认文件确实存在", file=sys.stderr)
        return 2
    try:
        params = json.loads(raw_text) if raw_text.strip() else {}
    except json.JSONDecodeError as e:
        # 宽容：计划示例/模型可能把多个对象逐行并列写进 batch.json（{..}\n{..}，非法数组）。
        # 回退逐个对象解析成列表 → 当批处理；解析不出才按原错误返回（不退步已验证形态）。
        objs = _parse_concat_json_objects(raw_text)
        if len(objs) >= 1 and all(isinstance(o, (dict, list, tuple)) for o in objs):
            batch = _run_batch(objs, provider=provider,
                               out_dir=args.out_dir, limit=args.limit)
            for line in batch.get("summary_lines", []):
                print(line)
            return 0 if batch.get("ok") else 1
        print(f"[runner] 参数 JSON 解析失败: {e}", file=sys.stderr)
        return 2

    # 批模式（2026-12-05；2026-12-06 兼容计划示例的裸数组/params 键）：
    #   入参形态：{"calls":[{tool,args},...]} / {"tasks":[...]} / 直接裸数组 [...]
    #   单条元素：{"tool":..,"args":{..}} 或 {"tool":..,"params":{..}} 均可。
    #   一次性进程跑完，逐调用独立落盘（同单模式文件名规范）。
    # 【为什么补裸数组】计划提示词【多标的批量取证】示例写的是 `[{"tool":..,"params":..}]`
    #   的裸数组；旧实现只认 {"calls":[...]}，于是模型照示例写的 batch.json 被当成
    #   “单工具、空名” ⇒ 恒失败（2026-12-06 2.txt 复现）。这里对齐示例形态。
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
        batch = _run_batch(batch_calls, provider=provider,
                           out_dir=args.out_dir, limit=args.limit)
        for line in batch.get("summary_lines", []):
            print(line)
        return 0 if batch.get("ok") else 1

    if not isinstance(params, dict):
        params = {"_raw": params}

    # 入参形态宽容：模型天然把参数写成 LLM tool_call 形态
    # {"tool":"x","args":{...}}（实测 run K 因此被当"幻觉参数"丢弃、默认参数执行、
    # 反复重试到超预算）。此处接受两种形态并统一成 (tool, 纯参数 dict)：
    #   ① 位置参数给了 tool + 文件是纯参数对象（原契约）
    #   ② 文件自带 {"tool":...,"args":{...}}（tool 可省略）或 {"tool":..., <顶层参数>}
    if isinstance(params.get("tool"), str):
        file_tool = str(params["tool"]).strip()
        # 键名宽容：args（runner 原生）/ params（计划示例写法）都接受
        inner = params.get("args") if "args" in params else params.get("params")
        params = dict(inner) if isinstance(inner, dict) else \
            {k: v for k, v in params.items() if k not in ("tool", "args", "params")}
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
