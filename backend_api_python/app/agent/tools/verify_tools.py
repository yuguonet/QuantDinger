# -*- coding: utf-8 -*-
"""verify —— 通用校验工具族（W-07，2026-12-26）：`verify(kind=..., target=...)`。

【为什么是"一个工具 + kind 分发"而不是一堆小工具】
  校验类需求高度相似（给我个东西、告诉我它对不对），差别只在解析器。若做成
  `check_python` / `check_json` / `check_yaml` / `check_path` 四个工具，既占工具
  名额又让模型猜该挑哪个。收成一个 `verify` + `kind` 枚举，schema 只暴露一处，
  新增校验种类**只加一个 handler**、对工具面零影响（拔插式，符合目录零名单纪律）。

【kind 注册表】
  `_KINDS: kind -> handler(target, extra) -> dict`。handler 一律返回
  `{"ok": bool, "kind": ..., "target": ..., "reason": ...}`，异常由 `verify`
  统一兜成 `ok=False`（不把内部异常抛给执行器）。
  内置：`python_syntax` / `json` / `yaml` / `path_exists`。扩展只需 `@_register("新kind")`。

【target 语义：文件或字面量二选一】
  `target` 指向**已存在文件**时读文件内容校验；否则把 `target` 当**字面量**校验
  （如 `target='{"a":1}'` 走 json 解析、`target='x = ('` 走语法检查）。这一条对
  `path_exists` 无意义（它本就看路径是否存在），单独处理。

【坑】读取文件按 utf-8 容错解码；`yaml` 依赖 PyYAML，缺失时返回明确原因而非崩溃。
"""
from __future__ import annotations

import ast
import builtins
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List

from ._base import ToolResult

# kind -> handler(target, extra) -> dict
_KINDS: Dict[str, Callable[[str, str], dict]] = {}


def _register(kind: str):
    """登记一个校验 handler（下划线函数，不会进工具面）。"""
    def _deco(fn):
        _KINDS[kind] = fn
        return fn
    return _deco


def _read_or_literal(target: str) -> tuple[str, bool]:
    """target 是文件则返回 (文件内容, True)，否则返回 (target 字面量, False)。"""
    p = Path(target).expanduser()
    try:
        if target and p.is_file():
            return p.read_text(encoding="utf-8", errors="replace"), True
    except OSError:
        pass
    return target, False


@_register("python_syntax")
def _verify_python_syntax(target: str, extra: str) -> dict:
    """Python 语法检查：编译通过即 ok（不执行）。文件或代码片段均可。"""
    src, is_file = _read_or_literal(target)
    if not src:
        return {"ok": False, "kind": "python_syntax", "target": target,
                "reason": "内容为空"}
    label = str(Path(target)) if is_file else "<snippet>"
    try:
        compile(src, label, "exec")
    except SyntaxError as e:
        return {"ok": False, "kind": "python_syntax", "target": target,
                "reason": f"语法错误: {e.msg}", "line": e.lineno,
                "offset": e.offset}
    return {"ok": True, "kind": "python_syntax", "target": target,
            "reason": "语法检查通过"}


@_register("json")
def _verify_json(target: str, extra: str) -> dict:
    """JSON 解析检查：`json.loads` 通过即 ok。文件或字面量均可。"""
    src, _is_file = _read_or_literal(target)
    if not str(src).strip():
        return {"ok": False, "kind": "json", "target": target, "reason": "内容为空"}
    try:
        json.loads(src)
    except json.JSONDecodeError as e:
        return {"ok": False, "kind": "json", "target": target,
                "reason": f"JSON 非法: {e.msg}", "line": e.lineno,
                "col": e.colno}
    return {"ok": True, "kind": "json", "target": target, "reason": "JSON 合法"}


@_register("yaml")
def _verify_yaml(target: str, extra: str) -> dict:
    """YAML 解析检查：`yaml.safe_load` 通过即 ok。文件或字面量均可。"""
    try:
        import yaml  # noqa: F401 —— 惰性导入，PyYAML 缺失时给出明确原因
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "kind": "yaml", "target": target,
                "reason": f"PyYAML 不可用: {type(e).__name__}"}
    src, _is_file = _read_or_literal(target)
    if not str(src).strip():
        return {"ok": False, "kind": "yaml", "target": target, "reason": "内容为空"}
    try:
        yaml.safe_load(src)
    except Exception as e:  # noqa: BLE001 —— yaml 的异常类型随版本不同，统一兜
        return {"ok": False, "kind": "yaml", "target": target,
                "reason": f"YAML 非法: {type(e).__name__}: {e}"}
    return {"ok": True, "kind": "yaml", "target": target, "reason": "YAML 合法"}


@_register("path_exists")
def _verify_path_exists(target: str, extra: str) -> dict:
    """路径存在性检查：返回是否存在、是文件还是目录、文件大小。`extra` 未用。"""
    raw = str(target or "").strip()
    if not raw:
        return {"ok": False, "kind": "path_exists", "target": target,
                "reason": "路径为空"}
    p = Path(raw).expanduser()
    if not p.exists():
        return {"ok": False, "kind": "path_exists", "target": raw,
                "reason": "路径不存在"}
    info: dict = {"ok": True, "kind": "path_exists", "target": raw,
                  "reason": "路径存在"}
    if p.is_file():
        info["type"] = "file"
        try:
            info["size"] = p.stat().st_size
        except OSError:
            pass
    elif p.is_dir():
        info["type"] = "dir"
    else:
        info["type"] = "other"
    return info


def _parse_checks(checks: str, default: set) -> set:
    """`checks` 逗号串 → 启用的检查集合（空 ⇒ default）。"""
    raw = {c.strip().lower() for c in str(checks or "").split(",") if c.strip()}
    return raw or set(default)


def _env_int(name: str, dflt: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or dflt)
    except (TypeError, ValueError):
        return dflt


# ── kind=code：静态诊断（零依赖，stdlib ast）────────────────────────────────
_CODE_SKIP = {"__pycache__", ".git", "node_modules", ".venv", "venv", "dist",
              "build", ".mypy_cache", ".pytest_cache", "tmp", "del"}
_CODE_CHECKS = {"syntax", "f821", "bare_except", "long_func"}
_CHECK_ALIAS = {"compile": "syntax", "undefined": "f821", "undefined_name": "f821",
                "bare": "bare_except", "long": "long_func", "long_funcs": "long_func"}


def _py_files_of(target: str):
    p = Path(target or ".").expanduser()
    if p.is_file():
        return [p]
    out = []
    if p.is_dir():
        for dp, dns, fns in os.walk(p):
            dns[:] = [d for d in dns if d not in _CODE_SKIP]
            for f in fns:
                if f.endswith(".py"):
                    out.append(Path(dp) / f)
    return out


def _all_arg_names(args: ast.arguments) -> List[str]:
    names = [a.arg for a in getattr(args, "posonlyargs", [])] + [a.arg for a in args.args]
    names += [a.arg for a in args.kwonlyargs]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return names


def _bound_names(tree: ast.AST) -> set:
    """模块内**任意位置**被绑定的名字集合（偏宽 ⇒ 少误报 F821，可能漏报）。"""
    bound: set = set()

    def add_target(t):
        if isinstance(t, ast.Name):
            bound.add(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                add_target(e)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if a.name == "*":
                    bound.add("*")
                else:
                    bound.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            if not isinstance(node, ast.ClassDef):
                bound.update(_all_arg_names(node.args))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                add_target(t)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            add_target(node.target)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            add_target(node.target)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            add_target(node.optional_vars)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            add_target(node.target)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
    return bound


_BUILTINS = set(dir(builtins)) | {"__name__", "__file__", "__doc__",
                                  "__package__", "__builtins__", "__spec__"}


def _undefined_diags(tree: ast.AST, path: str) -> List[dict]:
    """启发式 F821：Load 的名字既非模块内绑定、也非内置 ⇒ 疑似未定义（偏保守）。"""
    bound = _bound_names(tree)
    if "*" in bound:                      # star-import：无法静态判定，整体跳过
        return []
    out, seen = [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in bound or node.id in _BUILTINS:
                continue
            key = (node.id, node.lineno)
            if key in seen:
                continue
            seen.add(key)
            out.append({"file": path, "line": node.lineno, "col": node.col_offset,
                        "code": "F821", "severity": "error",
                        "msg": f"疑似未定义的名字: {node.id}",
                        "hint": "启发式引用检查；确认是否为动态绑定/star-import 引入"})
    return out


def _bare_except_diags(tree: ast.AST, path: str) -> List[dict]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for h in node.handlers:
                if h.type is None:
                    out.append({"file": path, "line": getattr(h, "lineno", 0),
                                "col": getattr(h, "col_offset", 0), "code": "E722",
                                "severity": "warning", "msg": "裸 except（吞所有异常）",
                                "hint": "改为 except Exception as e 并记录/处理"})
    return out


def _long_func_diags(tree: ast.AST, path: str, threshold: int) -> List[dict]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = getattr(node, "lineno", 0)
            end = getattr(node, "end_lineno", start) or start
            if end - start > threshold:
                out.append({"file": path, "line": start, "col": 0, "code": "W001",
                            "severity": "warning",
                            "msg": f"函数 {node.name} 过长（{end - start} 行 > {threshold}）",
                            "hint": "拆分或提取子函数"})
    return out


def _verify_code(target: str, checks: str) -> dict:
    base = Path(target or ".").expanduser()
    if not base.exists():
        return {"ok": False, "kind": "code", "target": str(base), "reason": "路径不存在"}
    files = _py_files_of(target)
    if not files:
        return {"ok": False, "kind": "code", "target": str(base),
                "reason": "无 .py 文件可检查"}
    enabled = {_CHECK_ALIAS.get(c, c) for c in _parse_checks(checks, _CODE_CHECKS)}
    threshold = max(10, _env_int("QD_LONG_FUNC_LINES", 80))
    diags: List[dict] = []
    checked = 0
    for fp in files:
        checked += 1
        try:
            src = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(fp)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as e:
            diags.append({"file": rel, "line": e.lineno, "col": e.offset, "code": "E999",
                          "severity": "error", "msg": f"语法错误: {e.msg}",
                          "hint": "先修语法再谈其它"})
            continue
        if "syntax" in enabled:
            try:
                compile(src, rel, "exec")
            except SyntaxError as e:      # 极少见：ast 过但 compile 拒
                diags.append({"file": rel, "line": e.lineno, "col": e.offset,
                              "code": "E999", "severity": "error",
                              "msg": f"编译错误: {e.msg}", "hint": "先修语法"})
        if "f821" in enabled:
            diags.extend(_undefined_diags(tree, rel))
        if "bare_except" in enabled:
            diags.extend(_bare_except_diags(tree, rel))
        if "long_func" in enabled:
            diags.extend(_long_func_diags(tree, rel, threshold))
    errors = sum(1 for d in diags if d.get("severity") == "error")
    warnings = sum(1 for d in diags if d.get("severity") == "warning")
    return {"ok": errors == 0, "kind": "code", "target": str(base),
            "checked_files": checked, "diagnostics": diags[:200],
            "summary": {"errors": errors, "warnings": warnings,
                        "checks": sorted(enabled)}}


# ── kind=draft：交付前答案自查（复用既有件）─────────────────────────────────
def _last_assistant_text(agent) -> str:
    for m in reversed(getattr(agent, "messages", []) or []):
        if m.get("role") == "assistant":
            c = m.get("content")
            if isinstance(c, list):
                return "".join(str(p.get("text") or "") if isinstance(p, dict) else str(p)
                               for p in c)
            return str(c or "")
    return ""


def _last_user_text(agent) -> str:
    for m in reversed(getattr(agent, "messages", []) or []):
        if m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def _verify_draft(target: str, checks: str, context) -> dict:
    agent = (context or {}).get("agent") if isinstance(context, dict) else None
    text = str(target or "").strip() or _last_assistant_text(agent)
    if not text:
        return {"ok": False, "kind": "draft", "target": "",
                "reason": "target 为空且无可用的上一轮回答"}
    enabled = _parse_checks(checks, {"length", "future_date", "promise",
                                     "grounding", "coverage"})
    diags: List[dict] = []
    skipped: List[str] = []
    # 字数
    if "length" in enabled:
        try:
            from ..utils.output_contract import answer_char_limit
            limit = answer_char_limit(_last_user_text(agent))
            if limit and len(text) > limit:
                diags.append({"code": "LEN", "severity": "warning",
                              "msg": f"文本 {len(text)} 字 > 上限 {limit}",
                              "hint": "按结论优先压缩"})
        except Exception as e:            # noqa: BLE001
            skipped.append(f"length: {type(e).__name__}")
    # 未来日期（编造检测）
    if "future_date" in enabled:
        try:
            import datetime
            from ..qd_agent import _future_mmdd_in
            fut = _future_mmdd_in(text, datetime.date.today())
            if fut:
                diags.append({"code": "FUTURE_DATE", "severity": "error",
                              "msg": f"含晚于今天的 MM-DD 日期: {fut}",
                              "hint": "工具不会给未来数据，核实是否编造"})
        except Exception as e:            # noqa: BLE001
            skipped.append(f"future_date: {type(e).__name__}")
    # 禁用承诺
    if "promise" in enabled:
        try:
            from ..qd_grounding import GroundingService
            v = GroundingService._banned_violation(text)
            if v:
                diags.append({"code": "PROMISE", "severity": "error",
                              "msg": f"含禁用承诺: {v}", "hint": "改为条件化/风险提示"})
        except Exception as e:            # noqa: BLE001
            skipped.append(f"promise: {type(e).__name__}")
    # 数字溯源
    if "grounding" in enabled:
        try:
            from ..utils.grounding import check_grounding
            corpus = ""
            g = getattr(agent, "_grounding", None)
            if g is not None and hasattr(g, "_observation_corpus"):
                corpus = g._observation_corpus()
            # H4 修复 2026-12-26：`check_grounding` 返回 `(ok, guide)` 二元组
            # （旧代码按 dict 判 ⇒ 恒不进分支，数字溯源静默全放行）。
            ok, guide = check_grounding(text, corpus)
            if not ok:
                diags.append({"code": "GROUNDING", "severity": "error",
                              "msg": guide or "数字缺溯源",
                              "hint": "补取数或标注来源"})
        except Exception as e:            # noqa: BLE001
            skipped.append(f"grounding: {type(e).__name__}")
    # 交付覆盖
    if "coverage" in enabled:
        try:
            from ..utils.delivery_coverage import delivery_verdicts
            dels = (getattr(agent, "_qd_deliverables", None)
                    or getattr(agent, "last_deliverables", None) or [])
            if not dels:
                skipped.append("coverage: 无 deliverables 上下文")
            else:
                for v in delivery_verdicts(text, dels):
                    if v.get("verdict") == "missing":
                        diags.append({"code": "COVERAGE", "severity": "warning",
                                      "msg": "未覆盖交付要求: " + str(v.get("deliverable")),
                                      "hint": "补交付该项"})
        except Exception as e:            # noqa: BLE001
            skipped.append(f"coverage: {type(e).__name__}")
    errors = sum(1 for d in diags if d.get("severity") == "error")
    warnings = sum(1 for d in diags if d.get("severity") == "warning")
    return {"ok": errors == 0, "kind": "draft", "checked": True,
            "diagnostics": diags, "skipped_checks": skipped,
            "summary": {"errors": errors, "warnings": warnings,
                        "checks": sorted(enabled)}}


def verify(kind: str, target: str = "", checks: str = "", extra: str = "",
           _context: Any = None) -> Any:
    """确定性校验：`kind=code` 静态诊断 / `kind=draft` 交付前自查 / 通用格式校验。

    统一的"交付前自检"入口，只校验、**不执行、不修改**任何东西：
      · `code`：对 `.py` 文件/目录做 compileall + AST 诊断（语法 E999 / 疑似未定义名
        F821 / 裸 except E722 / 超长函数 W001），返回结构化 `diagnostics`。
      · `draft`：对答案文本（省略 target 则取上一轮回答）做 字数 / 未来日期 / 禁用承诺
        / 数字溯源 / 交付覆盖 自查（复用既有件，缺上下文的分项记入 skipped_checks）。
      · `python_syntax` / `json` / `yaml` / `path_exists`：单点格式/路径校验。

    Args:
        kind: 校验种类（code / draft / python_syntax / json / yaml / path_exists）。
        target: 校验对象（code 为文件或目录；draft 为文本，空则取上一轮回答；
            其它为文件路径或内容字面量）。
        checks: 逗号分隔的启用项（code: syntax,f821,bare_except,long_func；
            draft: length,future_date,promise,grounding,coverage；空=全开）。
        extra: 预留附加参数（当前各 kind 未使用，可空）。

    Returns:
        {"ok": bool, "kind", "target", "diagnostics": [...], "summary": {...}, ...}；
        kind 未知或处理异常时返回 ToolResult(success=False)（附可用 kind 列表）。
    """
    kd = str(kind or "").strip().lower()
    try:
        if kd == "code":
            return _verify_code(target, checks)
        if kd == "draft":
            return _verify_draft(target, checks, _context)
        handler = _KINDS.get(kd)
        if handler is None:
            avail = sorted(set(_KINDS) | {"code", "draft"})
            return ToolResult(success=False,
                              error=f"不支持的 kind: {kind!r}；可用: {', '.join(avail)}")
        return handler(str(target or ""), str(extra or ""))
    except Exception as e:                # noqa: BLE001 —— 校验异常统一兜，不打断执行器
        return {"ok": False, "kind": kd, "target": str(target or ""),
                "reason": f"校验异常: {type(e).__name__}: {e}"}