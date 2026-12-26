# -*- coding: utf-8 -*-
"""code 域 —— 项目结构与调用关系静态分析（who_calls / project_map / find_unreferenced）。

【为什么需要它】此前 agent 想搞清楚"这个函数谁在调 / 这个目录是干嘛的 / 哪段是死代码"，
只能靠 `grep` 文本碰运气：`grep` 会把**定义、注释、字符串字面量**一起命中，得到大量
噪声，且无法区分"调用"与"提及"。本模块用 Python `ast` 做**语义级**静态扫描——只认
真正的 `Call` 节点，并回溯到所在的外层函数，得到"谁在调、在哪一行、在哪个函数里"。

【与 grep 的分工】
  · `grep`             = 词面搜索（含注释/字符串/任意语言），找字符串或非 Python 用。
  · `who_calls`        = 符号级：定义点 + 调用点 + 非调用引用点 + 是否死代码。
  · `project_map`      = 目录地图（结构 + 文件量），先看全局再决定钻哪个目录。
  · `find_unreferenced`= 全项目死代码体检（零调用方的函数/模块）。

【W-16 补强（2026-12-26，对齐《code域高阶能力_缺口与落地设计》§3）】
  · `who_calls` 从"只给调用者"升级为 `defined_at / callers / referenced_at /
    is_dead / suspected_dynamic`——能回答"这个符号是不是死代码"。
  · 新增 `find_unreferenced`：零调用方体检。
  · **动态加载红线**：项目约定"快速拔插文件必须动态加载"（`domain_packs/wiring.py`、
    `fragment_patch`、`importlib` 寻址），静态 AST 一定会漏引用。凡符号名出现在
    **字符串字面量**、或项目存在动态加载器（`importlib`/`__import__`/
    `spec_from_file_location`/`import_module`）时，一律标 `suspected_dynamic=True`
    **且不判死**——交模型判断，绝不自动删（误删活代码是本模块的红线）。

【边界与坑】
  · 只读、零副作用；不改任何文件。
  · 仅解析 `.py`；解析失败（语法错误/编码）的**单文件跳过**，不打断整体扫描
    （fail-open，登记到 `skipped` 供观察）。
  · 大仓库防爆：默认跳过 .git/node_modules/__pycache__ 等目录，且用
    `QD_SCAN_MAX_FILES`（默认 3000）+ `QD_WHO_CALLS_MAX`（默认 200）双重封顶。
  · **同名跨模块误判（已知、偏安全）**：`find_unreferenced` 按**名字**全局计数引用。
    同名符号在别处的引用会抬高一并视为"被引用"⇒ 可能**漏报**死代码，但**不会误报**
    （误报=误删风险，这里是刻意取舍：宁漏不误）。
  · 内部辅助函数一律下划线开头，避免被 `_is_tool_function` 误注册成工具。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from .._provider import ToolResult
from ...paths import backend_root

# 扫描时跳过的大目录（可被 env QD_SCAN_SKIP 以逗号追加/覆盖）
_DEFAULT_SKIP = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "env",
    "dist", "build", ".mypy_cache", ".pytest_cache", ".idea", ".vscode",
    "tmp", "del", "traces",
}

# 动态加载器的记号：命中即认为"项目里存在按名字动态找符号"的路径（死代码不可判）
_DYNAMIC_NAME_TOKENS = {"__import__", "import_module", "spec_from_file_location",
                        "exec_module", "load_module"}

# 永不判死的名字（入口 / 约定钩子）；调用方向由框架/装饰器驱动，静态看不到
_NEVER_DEAD = {"main", "__init__", "__enter__", "__exit__", "__call__", "setUp",
               "tearDown", "register", "setup", "teardown"}
_DUNDER_BOTH = ("__", "__")


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _skip_names() -> set:
    """跳过目录名集合（默认表 + env QD_SCAN_SKIP 追加）。"""
    extra = (os.getenv("QD_SCAN_SKIP") or "").strip()
    names = set(_DEFAULT_SKIP)
    if extra:
        names |= {s.strip() for s in extra.split(",") if s.strip()}
    return names


def _resolve_root(root: str) -> Path:
    """解析扫描根：显式路径 > 默认 backend_root()。"""
    raw = str(root or "").strip()
    p = Path(raw).expanduser() if raw else backend_root()
    return p.resolve()


def _iter_py_files(base: Path, max_files: int):
    """遍历 base 下的 .py 文件（跳过 _skip_names() 目录，受 max_files 封顶）。"""
    skip = _skip_names()
    n = 0
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            if n >= max_files:
                return
            n += 1
            yield Path(dirpath) / fn, n


# ══ who_calls：单符号定向扫描 ═══════════════════════════════════════════════
class _SymbolVisitor(ast.NodeVisitor):
    """收集单个符号的定义点、调用点、非调用引用点、字符串名引用与动态加载信号。"""

    def __init__(self, symbol: str):
        self.symbol = symbol
        self.stack: List[str] = []
        self.defs: List[dict] = []           # [{line, kind}]
        self.calls: List[dict] = []          # [{line, col, enclosing}]
        self.refs: List[dict] = []           # [{line, kind}]  kind=name|attribute|import
        self.string_hit = False              # 符号名出现在字符串字面量
        self.dynamic_loader = False          # 文件里出现动态加载器记号

    def _callee(self, node: ast.Call) -> Optional[str]:
        f = node.func
        if isinstance(f, ast.Name):
            return f.id
        if isinstance(f, ast.Attribute):
            return f.attr
        return None

    def _visit_def(self, node, kind: str):
        if getattr(node, "name", "") == self.symbol:
            self.defs.append({"line": getattr(node, "lineno", 0), "kind": kind})
        self.stack.append(getattr(node, "name", ""))
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):  # noqa: N802
        self._visit_def(node, "def")

    def visit_AsyncFunctionDef(self, node):  # noqa: N802
        self._visit_def(node, "def")

    def visit_ClassDef(self, node):  # noqa: N802
        self._visit_def(node, "class")

    def visit_Call(self, node):  # noqa: N802
        if self._callee(node) == self.symbol:
            self.calls.append({
                "line": getattr(node, "lineno", 0),
                "col": getattr(node, "col_offset", 0),
                "enclosing": ".".join(reversed(self.stack)) or "<module>",
            })
        self.generic_visit(node)

    def visit_Name(self, node):  # noqa: N802
        if node.id in _DYNAMIC_NAME_TOKENS:
            self.dynamic_loader = True
        if isinstance(node.ctx, ast.Load) and node.id == self.symbol:
            self.refs.append({"line": getattr(node, "lineno", 0), "kind": "name"})
        self.generic_visit(node)

    def visit_Attribute(self, node):  # noqa: N802
        if node.attr in _DYNAMIC_NAME_TOKENS:
            self.dynamic_loader = True
        if node.attr == self.symbol:
            self.refs.append({"line": getattr(node, "lineno", 0), "kind": "attribute"})
        self.generic_visit(node)

    def visit_ImportFrom(self, node):  # noqa: N802
        for alias in node.names or []:
            if alias.name == self.symbol or alias.asname == self.symbol:
                self.refs.append({"line": getattr(node, "lineno", 0), "kind": "import"})
        self.generic_visit(node)

    def visit_Constant(self, node):  # noqa: N802
        if isinstance(node.value, str) and node.value == self.symbol:
            self.string_hit = True
        self.generic_visit(node)


def who_calls(symbol: str, root: str = "") -> Any:
    """静态定位某 Python 符号的**定义点 / 调用点 / 引用点 / 是否死代码**（AST 级）。

    与 `grep` 的区别：不会命中注释；`obj.foo(...)` 与 `foo(...)` 都识别为对 `foo` 的
    调用；每条调用回溯外层函数名。`is_dead` 仅在"有定义、且全项目无任何调用/引用、
    且符号名不在字符串字面量、且项目无动态加载器"时为真。动态迹象分两级：
    `suspected_dynamic`（该符号名出现在字符串里 = 很可能被按名动态引用）与
    `project_uses_dynamic_loading`（项目用了 importlib 等）——任一成立都**放弃判死**。

    Args:
        symbol: 目标符号名（不含括号与参数），如 "search_traces"、"load_cards"。
        root: 扫描根目录；为空则默认项目 backend 根。

    Returns:
        {"symbol", "root", "defined_at": [{file,line,kind}], "callers": [...],
         "referenced_at": [{file,line,kind}], "is_dead", "suspected_dynamic",
         "project_uses_dynamic_loading", "count", "scanned_files", "skipped"}；
        符号为空/根不存在返回 ToolResult(success=False)。
    """
    sym = str(symbol or "").strip().split("(")[0].strip()
    if not sym:
        return ToolResult(success=False, error="symbol 为空")
    base = _resolve_root(root)
    if not base.is_dir():
        return ToolResult(success=False, error=f"根目录不存在: {base}")
    max_files = max(1, _env_int("QD_SCAN_MAX_FILES", 3000))
    cap = max(1, _env_int("QD_WHO_CALLS_MAX", 200))
    defined_at: List[dict] = []
    callers: List[dict] = []
    referenced_at: List[dict] = []
    skipped: List[str] = []
    scanned = 0
    string_hit = False              # 目标符号名出现在字符串字面量（精确的"按名引用"信号）
    project_dynamic = False         # 项目里存在动态加载器（项目级 caveat，不单独判某符号）
    for fp, _n in _iter_py_files(base, max_files):
        scanned += 1
        try:
            src = fp.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(fp))
        except (SyntaxError, ValueError, OSError):
            skipped.append(str(fp.relative_to(base)))
            continue
        sv = _SymbolVisitor(sym)
        sv.visit(tree)
        rel = str(fp.relative_to(base))
        if sv.string_hit:
            string_hit = True
        if sv.dynamic_loader:
            project_dynamic = True
        for d in sv.defs:
            defined_at.append({"file": rel, **d})
        for c in sv.calls:
            callers.append({"file": rel, **c})
        for r in sv.refs:
            referenced_at.append({"file": rel, **r})
        if len(callers) >= cap:
            break
    # 死代码判定：有定义 + 无调用 + 无引用 + 名字不在字符串 + 项目无动态加载器。
    # 项目级动态加载器（importlib 等）存在 ⇒ 静态无法判死，一律不判（交模型看候选）。
    suspected_dynamic = string_hit
    is_dead = (bool(defined_at) and not callers and not referenced_at
               and not suspected_dynamic and not project_dynamic)
    return {"symbol": sym, "root": str(base),
            "defined_at": defined_at, "callers": callers,
            "referenced_at": referenced_at,
            "is_dead": is_dead, "suspected_dynamic": suspected_dynamic,
            "project_uses_dynamic_loading": project_dynamic,
            "count": len(callers), "scanned_files": scanned, "skipped": skipped[:20]}


# ══ find_unreferenced：全项目死代码体检 ════════════════════════════════════
class _Index:
    """全项目一次扫描的索引（defs + 名字引用计数 + 字符串字面量 + 导入目标）。"""

    def __init__(self):
        self.defs: List[dict] = []           # [{name, file, line, kind, decorated, private, module_level, qualname}]
        self.name_refs: Dict[str, int] = {}
        self.string_refs: set = set()
        self.module_imports: set = set()
        self.dynamic_loader = False
        self.scanned = 0
        self.skipped: List[str] = []

    def bump(self, name: str) -> None:
        if name:
            self.name_refs[name] = self.name_refs.get(name, 0) + 1


class _IndexVisitor(ast.NodeVisitor):
    """单文件索引收集；defs 的 file 由调用方回填。"""

    def __init__(self, idx: _Index):
        self.idx = idx
        self.stack: List[str] = []

    def _visit_def(self, node, kind: str):
        name = getattr(node, "name", "")
        self.idx.defs.append({
            "name": name, "line": getattr(node, "lineno", 0), "kind": kind,
            "decorated": bool(getattr(node, "decorator_list", []) or []),
            "private": name.startswith("_"),
            "module_level": len(self.stack) == 0,
            "qualname": ".".join(self.stack + [name]),
        })
        self.stack.append(name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):  # noqa: N802
        self._visit_def(node, "def")

    def visit_AsyncFunctionDef(self, node):  # noqa: N802
        self._visit_def(node, "def")

    def visit_ClassDef(self, node):  # noqa: N802
        self._visit_def(node, "class")

    def visit_Name(self, node):  # noqa: N802
        if node.id in _DYNAMIC_NAME_TOKENS:
            self.idx.dynamic_loader = True
        if isinstance(node.ctx, ast.Load):
            self.idx.bump(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node):  # noqa: N802
        if node.attr in _DYNAMIC_NAME_TOKENS:
            self.idx.dynamic_loader = True
        self.idx.bump(node.attr)          # 属性访问也算引用（偏安全：少报死代码）
        self.generic_visit(node)

    def visit_ImportFrom(self, node):  # noqa: N802
        if node.module:
            self.idx.module_imports.add(node.module)
        for alias in node.names or []:
            if alias.name and alias.name != "*":
                self.idx.bump(alias.name)
                if alias.asname:
                    self.idx.bump(alias.asname)
        self.generic_visit(node)

    def visit_Import(self, node):  # noqa: N802
        for alias in node.names or []:
            self.idx.module_imports.add(alias.name)
            self.idx.bump(alias.asname or alias.name.split(".")[0])
        self.generic_visit(node)

    def visit_Constant(self, node):  # noqa: N802
        if isinstance(node.value, str) and 0 < len(node.value) <= 120:
            self.idx.string_refs.add(node.value)
        self.generic_visit(node)


def _build_index(base: Path, max_files: int) -> _Index:
    """全项目扫一遍建索引（单 pass；解析失败单文件跳过）。"""
    idx = _Index()
    for fp, _n in _iter_py_files(base, max_files):
        # 测试文件逐个由 pytest 按名调用（无静态引用）⇒ 对死代码体检只会制造噪声，跳过。
        if fp.name.startswith("test_") or fp.name == "conftest.py":
            continue
        idx.scanned += 1
        try:
            src = fp.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(fp))
        except (SyntaxError, ValueError, OSError):
            idx.skipped.append(str(fp.relative_to(base)))
            continue
        before = len(idx.defs)
        _IndexVisitor(idx).visit(tree)
        rel = str(fp.relative_to(base))
        for d in idx.defs[before:]:
            d["file"] = rel
    return idx


def find_unreferenced(root: str = "", kind: str = "function",
                      include_private: bool = False,
                      include_methods: bool = False) -> Any:
    """全项目死代码体检：找出**零调用方**的函数（或模块），输出为"候选"交模型判断。

    判定（偏安全，宁漏不误）：有定义 · 非 dunder/入口名 · 无装饰器（装饰器常意味着
    注册回调）· 全项目按名字无任何调用/引用 · 名字不在任何字符串字面量里 ·
    项目无动态加载器迹象 ⇒ 才算候选死代码。任一动态迹象 ⇒ `suspected_dynamic=True`
    且 `confidence="low"`，**不判死**（防误删动态加载的活代码）。

    Args:
        root: 扫描根目录；为空则默认项目 backend 根。
        kind: "function"（默认，模块级函数）或 "module"（模块级文件近似）。
        include_private: 是否包含 `_` 开头的私有函数（默认不含，降噪）。
        include_methods: kind=function 时是否包含类方法（默认为 False，方法多由框架调用）。

    Returns:
        {"root","kind","count","candidates":[{file,line,name,qualname,kind,
         suspected_dynamic,confidence}],"scanned_files","skipped","dynamic_loader","truncated"}；
        根不存在返回 ToolResult(success=False)。
    """
    base = _resolve_root(root)
    if not base.is_dir():
        return ToolResult(success=False, error=f"根目录不存在: {base}")
    kd = str(kind or "function").strip().lower()
    if kd not in ("function", "module"):
        return ToolResult(success=False, error=f"不支持的 kind: {kind!r}（function|module）")
    max_files = max(1, _env_int("QD_SCAN_MAX_FILES", 3000))
    cap = max(1, _env_int("QD_FIND_UNREF_MAX", 300))
    idx = _build_index(base, max_files)
    candidates: List[dict] = []
    truncated = False
    if kd == "function":
        for d in idx.defs:
            if d["kind"] != "def":
                continue
            if not d["module_level"] and not include_methods:
                continue
            if d["decorated"]:
                continue                      # 装饰器 ⇒ 可能是注册回调，不判死
            name = d["name"]
            if not include_private and d["private"]:
                continue
            if name.startswith("test_"):
                continue                  # pytest 按名调用，无静态引用
            if name in _NEVER_DEAD or (name.startswith(_DUNDER_BOTH[0]) and name.endswith(_DUNDER_BOTH[1])):
                continue
            if idx.name_refs.get(name, 0) > 0:
                continue
            suspected = name in idx.string_refs      # 该名出现在字符串里 = 可能按名动态引用
            candidates.append({
                "file": d["file"], "line": d["line"], "name": name,
                "qualname": d["qualname"], "kind": "function",
                "suspected_dynamic": bool(suspected),
                "confidence": "low" if (suspected or idx.dynamic_loader) else "high",
            })
            if len(candidates) >= cap:
                truncated = True
                break
    else:  # module（近似：文件名 stem 从未出现在任何 import 目标里）
        for fp, _n in _iter_py_files(base, max_files):
            stem = fp.stem
            if stem in ("__init__", "__main__"):
                continue
            imported = any(stem in (m or "") for m in idx.module_imports)
            if imported:
                continue
            suspected = stem in idx.string_refs
            candidates.append({
                "file": str(fp.relative_to(base)), "line": 1, "name": stem,
                "qualname": stem, "kind": "module",
                "suspected_dynamic": bool(suspected),
                "confidence": "low",
            })
            if len(candidates) >= cap:
                truncated = True
                break
    return {"root": str(base), "kind": kd, "count": len(candidates),
            "candidates": candidates, "scanned_files": idx.scanned,
            "skipped": idx.skipped[:20], "dynamic_loader": idx.dynamic_loader,
            "truncated": truncated}


# ══ project_map：目录地图 + 模块依赖图 ══════════════════════════════════════
def _dotted_of(rel: str) -> str:
    """相对路径 → 点分模块名（`app/agent/x.py`→app.agent.x；`.../__init__.py`→父包）。"""
    parts = rel.replace("\\", "/").split("/")
    if parts and parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts:
        parts[-1] = parts[-1][:-3]
    return ".".join(p for p in parts if p)


def _resolve_module(modstr: str, mod_map: Dict[str, str]) -> Optional[str]:
    """把 import 的模块串解析到文件相对路径（精确优先，其次后缀匹配；解析不到返回 None）。"""
    if not modstr:
        return None
    if modstr in mod_map:
        return mod_map[modstr]
    for k, v in mod_map.items():
        if k.endswith("." + modstr) or modstr.endswith("." + k):
            return v
    return None


def _analyze_modules(base: Path, max_files: int, long_func: int):
    """逐文件模块分析：行数/类数/函数数/导入目标/doc 首行 + 依赖边 + 统计。

    只解析 `.py`；解析失败单文件跳过。依赖边只解析**绝对导入**（相对导入无包上下文，
    无法可靠还原，跳过——偏保守，边可能不全，但不产生错误边）。
    """
    parsed = []
    mod_map: Dict[str, str] = {}
    for fp, _n in _iter_py_files(base, max_files):
        rel = str(fp.relative_to(base))
        try:
            src = fp.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(fp))
        except (SyntaxError, ValueError, OSError):
            continue
        parsed.append((rel, tree, src))
        dotted = _dotted_of(rel)
        if dotted and dotted not in mod_map:
            mod_map[dotted] = rel
    modules: List[dict] = []
    edge_set = set()
    total_lines = 0
    long_funcs = 0
    for rel, tree, src in parsed:
        n_lines = len(src.splitlines())
        total_lines += n_lines
        classes = funcs = 0
        imports: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                classes += 1
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs += 1
                start = getattr(node, "lineno", 0)
                end = getattr(node, "end_lineno", start) or start
                if end - start > long_func:
                    long_funcs += 1
            elif isinstance(node, ast.Import):
                for a in node.names:
                    imports.append(a.name)
            elif isinstance(node, ast.ImportFrom):
                if getattr(node, "level", 0) == 0 and node.module:
                    imports.append(node.module)
        doc = ast.get_docstring(tree) or ""
        doc_head = (doc.strip().splitlines()[0].strip() if doc.strip() else "")[:100]
        uniq_imports = sorted(set(imports))
        modules.append({"path": rel, "lines": n_lines, "classes": classes,
                        "functions": funcs, "imports": uniq_imports,
                        "doc_head": doc_head})
        for m in uniq_imports:
            dst = _resolve_module(m, mod_map)
            if dst and dst != rel:
                edge_set.add((rel, dst))
    edges = [[a, b] for a, b in sorted(edge_set)]
    stats = {"files": len(modules), "lines": total_lines,
             "long_funcs": long_funcs, "long_func_threshold": long_func}
    return modules, edges, stats


def project_map(root: str = "", max_depth: int = 2, max_entries: int = 200,
                include_graph: bool = True) -> Any:
    """项目地图：目录结构 + （可选）模块清单/导入依赖边/符号统计。

    `dirs/total_files` 是目录级结构地图（快、只统计文件数）；`include_graph=True` 时
    额外逐文件解析出 `modules`（每文件行数/类数/函数数/导入目标/doc 首行）、
    `edges`（模块间绝对导入边）与 `stats`（files/lines/long_funcs），用于"先看地图、
    再决定钻哪个目录/符号"。大仓库可用真值做影响面评估。

    Args:
        root: 扫描根目录；为空则默认项目 backend 根。
        max_depth: 目录地图的最大深度（默认 2，≥1）。
        max_entries: 目录地图最多条目数（默认 200，受 QD_MAP_MAX 封顶）。
        include_graph: 是否解析模块依赖图与符号统计（默认 True；False 只出目录地图）。

    Returns:
        {"root", "dirs", "total_files", "truncated",
         "modules": [{path,lines,classes,functions,imports,doc_head}],
         "edges": [[src,dst]], "stats": {files,lines,long_funcs}}；
        根不存在时返回 ToolResult(success=False)。
    """
    base = _resolve_root(root)
    if not base.is_dir():
        return ToolResult(success=False, error=f"根目录不存在: {base}")
    depth = max(1, int(max_depth or 2))
    cap = min(max(1, int(max_entries or 200)), max(1, _env_int("QD_MAP_MAX", 500)))
    skip = _skip_names()
    dirs: List[dict] = []
    total = 0
    truncated = False
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        cur = Path(dirpath)
        rel = cur.relative_to(base)
        depth_here = 0 if str(rel) == "." else len(rel.parts)
        if depth_here > depth:
            dirnames[:] = []
            continue
        by_ext: Dict[str, int] = {}
        for fn in filenames:
            ext = Path(fn).suffix.lower() or "(noext)"
            by_ext[ext] = by_ext.get(ext, 0) + 1
            total += 1
        dirs.append({"path": str(rel) if str(rel) != "." else ".",
                     "files": len(filenames), "by_ext": by_ext,
                     "subdirs": len(dirnames)})
        if len(dirs) >= cap:
            truncated = True
            break
    out = {"root": str(base), "dirs": dirs, "total_files": total,
           "truncated": truncated}
    if include_graph:
        max_files = max(1, _env_int("QD_SCAN_MAX_FILES", 3000))
        long_func = max(10, _env_int("QD_LONG_FUNC_LINES", 80))
        modules, edges, stats = _analyze_modules(base, max_files, long_func)
        out.update({"modules": modules, "edges": edges, "stats": stats})
    return out