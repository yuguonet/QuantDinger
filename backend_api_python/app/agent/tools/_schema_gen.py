# -*- coding: utf-8 -*-
"""OpenAI Function Calling schema 生成 + 「什么是工具函数」判据。

★ 来源：从 `tools/_base.py`（1025 行）拆出（2026-10-13，P4）。

★ 为什么这两件事放同一个文件
  `_is_tool_function` 是**注册与声明体检共用的唯一判据**——单独抽出来就是为了让
  两处不漂移（2026-09-21 判据漂移事故：两套装载路径各写一份判据）。
  2026-12-22 元工具表已删除，现在只剩 `_register_module_functions` 一个消费方；
  判据仍留在这里，供未来新增装载入口复用（别再各写一份）。
  它和 schema 生成同属「工具面元信息」层，放一起便于一眼看全判据。

★ 易错点（都踩过）
  1. `func_to_openai_schema` **排除 Args 段**；Returns 段按 A 轨（2026-12-09 拍板）：
     结构化返回（默认）**退役 Returns 契约**——结构由结果 JSON 自描述，工具 docstring
     不必写 Returns 段；仅非结构返回（声明 Output-Format: tsv/text）才从 docstring 抽结构。
     兼容处理：若 docstring 仍写了 Returns 段，会机械压缩后并入 description（结构型先去
     {...} 块、留 prose/⚠指路/口径），≤ QD_SCHEMA_RETURNS_MAX_CHARS（首句 + 顶层键名）。
     历史教训：2026-09-15 前旧解析器把空行后仍当 args、把 'Returns:' 当参数行跳过 ⇒
     工具返回结构进不了 schema（实测对 dict 切片烧步数）；根因是解析边界，非 Returns 契约。
  2. 本模块的 `func_to_openai_schema` 是"公开 + 有 docstring" ⇒ **完全符合工具函数
     判据**。故本文件名为 `_schema_gen.py`（下划线前缀）：扫描器天然跳过，
     不依赖任何名单。
  3. `_is_tool_function` 的判据**只看函数本身**，不看模块级名单。
     ★ P2-a（2026-12-19）：判据本身不变，但"声明期体检"由 `tool_decl_issues`
       承担——缺 Args 段/缺个别参数描述不再静默生成无 description 的 schema，
       由 `_provider.py` 登记到 `_TOOL_DECL_ISSUES`、smoke 断言为空。
       体检与判据分开：判据决定"注册不注册"，体检只决定"报不报警"，互不改写。
     ★ 2026-10-13 P10：此前两套模块级逃生门均已删除 —— `_NOT_TOOLS`（P9 后
     零声明者）与 `_ENTRY_NAME_DENY`（唯一命中在被跳过的模块）。非工具模块靠
     `_` 前缀退出扫描，而不是靠名单：名单要手工同步，忘了是静默的。
"""
from __future__ import annotations

import inspect
import os
import re
import typing
from typing import Any, Callable, Dict, List, get_type_hints

# Returns 段机械压缩上限（§11.3）：首句 + 顶层键名，≤此值，超长截断标 ...
_RETURNS_MAX_CHARS = int(os.getenv("QD_SCHEMA_RETURNS_MAX_CHARS", "200"))


_TYPE_MAP = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    tuple: "array",
    dict: "object",
}


def _python_type_to_json(tp) -> Dict[str, Any]:
    """Python 类型 → JSON Schema type。"""
    origin = getattr(tp, "__origin__", None)
    if origin is type(None):
        return {"type": "string"}
    if origin is dict:
        return {"type": "object"}
    if origin in (list, tuple):
        args = getattr(tp, "__args__", None)
        if args:
            return {"type": "array", "items": _python_type_to_json(args[0])}
        return {"type": "array"}
    if origin is typing.Union:
        args = getattr(tp, "__args__", ())
        non_none = [a for a in args if a is not type(None)]
        if non_none:
            return _python_type_to_json(non_none[0])
        return {"type": "string"}
    return {"type": _TYPE_MAP.get(tp, "string")}


def _parse_docstring_params(doc: str) -> Dict[str, str]:
    """解析 docstring 中的参数描述（无 Args 段与空 Args 段同返回 {}）。"""
    return _doc_args_section(doc) or {}


def _doc_args_section(doc: str) -> Dict[str, str] | None:
    """解析 Args 段 → {参数名: 描述}；**没有 Args 段**返回 None。

    为什么要区分 None 与 {}（P2-a 声明期体检）：`_parse_docstring_params` 的调用
    方只关心"有哪些描述"，两者等价；但体检要判"有没有写 Args 段"，零参数的函数
    （合法、无需 Args）与"有参数却忘写 Args"必须分开——混成一个空 dict 就会把
    后者也当成合格。
    """
    if not doc:
        return None
    param_descs: Dict[str, str] = {}
    in_args = False
    found = False
    for line in doc.strip().split("\n"):
        stripped = line.strip()
        if stripped.lower().rstrip(":") in ("args", "parameters", "参数"):
            in_args = True
            found = True
            continue
        if in_args:
            if stripped and not line[0].isspace() and ":" not in stripped:
                in_args = False
                continue
            if stripped and ":" in stripped:
                parts = stripped.split(":", 1)
                pname = parts[0].strip().split("(")[0].strip()
                pdesc = parts[1].strip()
                if pname:
                    param_descs[pname] = pdesc
                continue
    return param_descs if found else None


def _compress_returns(text: str, max_chars: int = _RETURNS_MAX_CHARS) -> str:
    """Returns 段机械压缩（§11.3）：首句 + 顶层键名 + ⚠ 指路段，≤max_chars，尾部截断。

    为什么压缩不删除：模型在**调用前**需要知道返回形态（§11.3 二次修正），删掉会
    让它调用后才发现形状；全量保留又白烧 token（实测 25 行级）。
    ⚠ 指路段（"要这口径去哪个工具"）是契约关键——v17k 契约测试锁它不得丢，
    故与首句/键名同保留，超长从尾部截断。
    """
    text = (text or "").strip()
    if not text:
        return ""
    warn = ""
    wm = re.search(r"⚠.*", text, re.S)
    if wm:
        warn = wm.group(0).strip()
    m = re.search(r"^(.+?[。.])", text)
    first = (m.group(1) if m else text.splitlines()[0]).strip()
    keys = ""
    bm = re.search(r"\{(.+?)\}", text, re.S)
    if bm:
        inner = bm.group(1)
        top, depth, cur = [], 0, ""
        for ch in inner:
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
            if ch == "," and depth == 0:
                top.append(cur.strip())
                cur = ""
                continue
            cur += ch
        if cur.strip():
            top.append(cur.strip())
        keys = "→ {" + ", ".join(t for t in top if t) + "}"
    out = first + (" " + keys if keys else "")
    if warn:
        # 指路段压成紧凑「指路」行：提取 backtick 工具名，保留"缺口径去哪"的契约，
        # 不整段保留（v17k 契约测试锁 stock_profile/_technical_analysis 不得丢）。
        names = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", warn)
        names = list(dict.fromkeys(names))
        if names:
            out += "\n⚠ 指路: " + ", ".join(names)
        else:
            out += "\n" + warn
    if len(out) > max_chars:
        out = out[: max_chars - 3].rstrip() + "..."
    return out


# ── A 轨（返回形态分轨，2026-12-09 拍板）──────────────────────────────
# 结构化返回（默认）**退役** Returns: 契约：结构由结果 JSON 自描述；非结构返回
# （docstring 声明 Output-Format: tsv/text）才从 docstring 抽结构压缩并入描述。
# 备选（暂不实现，仅记于此）：LLM + docstring + 数据 做一步独立识别 —— 调用前一次
#   LLM 把 docstring 非结构说明 + 样例数据喂模型识别列/字段结构；费一步 LLM，不写进 schema。
def _strip_brace_blocks(text: str) -> str:
    """去掉 Returns 文本里的 {…} 结构块（含嵌套），保留块外 prose/⚠指路/口径说明（A 轨结构型用）。"""
    out, depth = [], 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _payload_track(doc: str) -> str:
    """判定返回形态轨：docstring 声明 'Output-Format: tsv|text' → 'nonstruct'；否则 'struct'。"""
    for line in (doc or "").split("\n"):
        s = line.strip().lower()
        if s.startswith("output-format:") or s.startswith("输出格式:"):
            if any(k in s for k in ("tsv", "text", "txt", "非结构")):
                return "nonstruct"
    return "struct"


def tool_dimensions(doc: str) -> List[str]:
    """P2-4（2026-12-14）：工具 docstring 自述维度（`dimension: quote,kline`）——
    finance 插件自声明（方案 P2-4：维度信息由工具自述，plan 按维度聚合）；
    tool_plan 从注册表读自述、回退硬编码表（渐进基建，pack 化时整体迁）。"""
    out: List[str] = []
    for line in (doc or "").split("\n"):
        s = line.strip().lower()
        if s.startswith("dimension:") or s.startswith("维度:"):
            for tok in s.split(":", 1)[1].split(","):
                tok = tok.strip()
                if tok:
                    out.append(tok)
    return out


def func_to_openai_schema(func: Callable) -> Dict[str, Any]:
    """函数 → OpenAI Function Calling JSON Schema（A 轨：结构型免 Returns、非结构才抽）。"""
    sig = inspect.signature(func)
    doc = inspect.getdoc(func) or ""
    track = _payload_track(doc)

    # 解析描述（排除 Args 段落；Returns 段机械压缩后并入描述——§11.3）
    desc_lines = []
    returns_lines: list[str] = []
    in_args = False
    in_returns = False
    for line in doc.strip().split("\n") if doc else []:
        stripped = line.strip()
        header = stripped.lower().rstrip(":")
        _low = stripped.lower()
        if _low.startswith(("output-format:", "output-kind:", "output-capture:",
                            "dimension:")) \
                or stripped.startswith(("输出格式:", "输出种类:", "输出捕获:", "维度:")):
            continue  # 内部元数据标记（A轨/输出种类/捕获/维度）不进 LLM description
        if header in ("args", "parameters", "参数"):
            in_args = True
            in_returns = False
            continue
        if header in ("returns", "return", "返回"):
            in_args = False          # Returns 段退出 args；内容压缩后并入描述
            in_returns = True
            continue
        if in_returns:
            returns_lines.append(line)
            continue
        if in_args:
            if stripped and not line[0].isspace() and ":" not in stripped:
                in_args = False
                desc_lines.append(line)
                continue
            if stripped and ":" in stripped:
                continue
        if not in_args:
            desc_lines.append(line)
    description = "\n".join(desc_lines).strip()
    # P1-4a（2026-12-13）：正文先截（上限 env 可调）、Returns 段后拼——此前
    # 末尾 [:1024] 硬截会把 Returns 契约段切掉（模型不知返回形态）。
    try:
        _dmax = int(os.getenv("QD_SCHEMA_DESC_MAX", "1024"))
    except ValueError:
        _dmax = 1024
    description = description[:_dmax]
    if returns_lines:
        _ret = "\n".join(returns_lines)
        if track != "nonstruct":
            _ret = _strip_brace_blocks(_ret)   # 结构型：去 {结构} 块、留 prose/⚠指路/口径（A 轨）
        _comp = _compress_returns(_ret)
        if _comp:
            description += "\n" + _comp
    if not description:
        description = doc.split("\n")[0][:500] if doc else func.__name__

    param_descs = _parse_docstring_params(doc)
    try:
        hints = get_type_hints(func)
    except Exception:
        hints = {}

    properties = {}
    required = []
    for pname, param in sig.parameters.items():
        if pname in ("self", "cls"):
            continue
        if pname.startswith("_"):
            continue
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            continue

        ptype = hints.get(pname, str)
        prop = _python_type_to_json(ptype)
        if pname in param_descs:
            prop["description"] = param_descs[pname]
        # 枚举值检测（Literal 注解）
        origin = getattr(ptype, "__origin__", None)
        if origin is typing.Literal:
            prop["enum"] = list(getattr(ptype, "__args__", ()))
        properties[pname] = prop
        if param.default is inspect.Parameter.empty:
            required.append(pname)

    parameters = {"type": "object", "properties": properties}
    if required:
        parameters["required"] = required

    return {
        "type": "function",
        "function": {
            "name": func.__name__,
            "description": description,
            "parameters": parameters,
        },
    }


def _is_tool_function(obj, module) -> bool:
    """模块里哪些公开函数算"工具函数"——注册与声明体检**共用同一判据**。

    2026-12-22 起唯一生产消费方是 `_register_module_functions`（元工具表已删）；
    独立成函数是为了后续任何新增装载入口都复用它，不得各写一份判据（2026-09-21
    判据漂移事故的教训）。

    【判据只剩"函数本身"三条·2026-10-13 P10】
    此前还有两条**模块级逃生门**，都已作废：

      - `_NOT_TOOLS`（模块级退出注册名单）：P9 把预选管线（tool_plan /
        plan_cooc / plan_stats）迁出 `tools/` 后，**零模块声明它** ——
        纯读取代码在空转。
      - `_ENTRY_NAME_DENY`（入口名黑名单 main/cli/serve…）：全 `tools/` 树唯一
        命中是 `mcp_bridge.serve`，而 mcp_bridge 本就在 `_SKIP_FILES` 里 ⇒
        双重冗余，挡了个寂寞。P10 连 mcp_bridge 一并删了。

    为什么不再补新名单：**"非工具模块不该住在自发现目录里"应该由目录解决**
    （P10 起非工具模块改 `_` 前缀，扫描器天然跳过），而不是靠函数级名单 ——
    名单要手工同步，忘了是静默的（2026-10-13 实证：`_SKIP_FILES` 两份已漂移，
    mcp 侧漏登记 availability ⇒ 启动期自检函数被暴露成 MCP 工具）。
    """
    if not inspect.isfunction(obj) or not inspect.getdoc(obj):
        return False
    if getattr(obj, "__module__", "") != module.__name__:
        return False
    return not getattr(obj, "__name__", "_").startswith("_")


def tool_decl_issues(func: Callable) -> List[str]:
    """工具声明期体检（P2-a，2026-12-19）：docstring 是否把签名讲清楚。

    返回问题清单（空 = 合格）。**只报不拦**：注册照旧进行，缺口由
    `_provider.py` 记进 `_TOOL_DECL_ISSUES`，再由 `qd_smoke.py::test_30` 断言为空。

    为什么需要（对照 smolagents `validate_arguments` / DocstringParsingException）：
    `func_to_openai_schema` 对"缺参数描述"是**静默无 description**（`_parse_docstring_params`
    取不到就跳过），模型只能靠参数名猜语义；一旦有人新增工具忘写 Args，schema 表面
    完整、实际缺语义，属工具面漂移的入口。上游对此直接抛异常，本项目取"登记 + smoke
    断言"（与 `_TOOL_MODULE_IMPORT_FAILURES` 同款），不打断注册（fail-open）。
    """
    sig = inspect.signature(func)
    params = [
        p.name for p in sig.parameters.values()
        if p.name not in ("self", "cls")
        and not p.name.startswith("_")
        and p.kind not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
    ]
    doc = inspect.getdoc(func) or ""
    args = _doc_args_section(doc)

    issues: List[str] = []
    if not params:
        # 无参函数：Args 段可有可无，不做要求（写了空段也不报）。
        return issues
    if args is None:
        issues.append("缺 Args 段")
        return issues
    missing = [p for p in params if p not in args]
    if missing:
        issues.append("缺参数描述: " + ", ".join(missing))
    # 为什么**不**查"Args 段里有、签名里没有"的参数（2026-12-19 实测 20 条里 18 条
    # 全是它）：`_doc_args_section` 的段边界只认"无冒号的行"，`Returns:` 这类
    # 带冒号的段头会被当成一条参数读进来（实测读出 `Returns`、`{"name"`、`常用 ETF`）。
    # 那属于解析器边界问题，不是工具作者的错；拿它去报警只会训练人忽略这条检查。
    # 缺描述（本函数的 only issue）不受影响：泄漏出来的键只会**多**、不会少。
    return issues
