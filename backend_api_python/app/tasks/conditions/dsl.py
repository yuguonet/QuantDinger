# -*- coding: utf-8 -*-
"""
dsl.py — 条件表达式安全求值引擎（契约 §C 语法 / 设计 §4、§12.4、§13.1#1）

作用：前端/Agent 产出的条件表达式 → 编译（校验）→ 三态求值。是「安全表达式 DSL」
     的唯一实现：非法表达式在编译期拒绝；求值期缺数据一律 UNDECIDABLE，绝不猜。

关键设计：
  1. **两段式**：先用 Python `ast.parse` 只做语法解析（不执行任何代码），按 AST 节点
     白名单 + 名称/函数白名单校验；再用 simpleeval.SimpleEval 子类做求值调度，
     覆写全部运算符 handler 实现**三值逻辑**（Kleene：False and U = False，
     True and U = U，not U = U）。simpleeval 的未知节点兜底（FeatureNotAvailable）
     是第二道防线，不是第一道。
  2. **三态**：结果 EvalResult.TRUE/FALSE/UNDECIDABLE。UNDECIDABLE ≠ False：
     缺字段/缺历史/指标窗口不足/状态词未知/除零 → UNDECIDABLE（数据不足），
     只有确定性 False 才是 False。
  3. **CROSS 算子**：`CROSSUP(a,b)`/`CROSSDOWN(a,b)` 为函数形；另支持中缀写法
     `a CROSSUP b`、`a 上穿 b`（编译期改写为函数形，见 `_rewrite_cross_infix`）。
     语义按**定型 bar**：需要当前 bar 与前一 bar 两拍（bar_offset=0/1）求值：
       CROSSUP  := prev_a <= prev_b and cur_a >  cur_b
       CROSSDOWN:= prev_a >= prev_b and cur_a <  cur_b
     任一拍 UNDECIDABLE → 整体 UNDECIDABLE。链式 `a 上穿 b 下穿 c` 非法（不猜结合性）。
  4. **编译缓存**：`compile_expr` 对同一表达式文本只解析一次（LRU 512，线程安全）。
     扫描器每 tick 对同一表达式求值 N 次时只付解析一次的成本。

坑点（都是踩过的方向，勿删）：
  · 不要用 `eval`/`exec`，也不要在求值期"兜底返回 False"——那会把"没数据"静默变成
    "不触发"，漏单不可见（types.py 文件头三态约定）。
  · 中缀 CROSS 关键字两侧必须有分隔（空格/括号/运算符）：`MA(5)上穿MA(20)` 会被
    Python 词法吞成单个标识符 `上穿MA` → 编译期报"未知名称"（拒绝而非猜测）。合法
    写法 `MA(5) 上穿 MA(20)` 或 `MA(5)上穿(MA(20))`。
  · 归一化：名称大小写不敏感（CLOSE==close）；状态词别名 涨停→zt / 跌停→dt /
    停牌→suspended。字符串字面量内容不参与归一化。
  · 比较不支持链式 `a < b < c`（语义歧义，拒绝）；算术只允许 + - * / 与一元 ±。
  · 算术除零/溢出 → UNDECIDABLE（数据驱动的坏值，不抛异常）；类型错（如字符串参与
    大小比较）→ 抛 ExprEvalError（用户表达式 bug，交给扫描器记 run error）。
  · 依赖 simpleeval 的 `SimpleEval.eval(expr, previously_parsed=tree.body)` 公开
    参数绕过二次解析；若 simpleeval 升级改掉该参数，测试会第一时间红。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

import ast
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field as dc_field
from typing import Any, Callable, Dict, List, Optional, Protocol, Set, Tuple

import simpleeval

from app.tasks.types import EvalResult

__all__ = [
    "UNDECIDABLE",
    "CompiledExpr",
    "EvalEnv",
    "ExprError",
    "ExprEvalError",
    "ExprSyntaxError",
    "ExprInfo",
    "SimpleEvalEnv",
    "compile_expr",
    "clear_cache",
    "cache_stats",
]


# ═══════════════════════════════════════════════════════════════
#  异常与三态哨兵
# ═══════════════════════════════════════════════════════════════

class ExprError(Exception):
    """DSL 相关错误基类。"""


class ExprSyntaxError(ExprError):
    """编译期拒绝：非法表达式。创建任务时报错，绝不进入求值。"""


class ExprEvalError(ExprError):
    """求值期错误：类型错等用户表达式 bug（不是数据问题，不吞成 UNDECIDABLE）。"""


class _Undecidable:
    """UNDECIDABLE 哨兵（单例）。注意：禁止 __bool__，防止被当 False 用。"""

    _instance: Optional["_Undecidable"] = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNDECIDABLE"

    def __bool__(self):
        raise TypeError("UNDECIDABLE 不能作布尔判断（≠ False，见 types.py 三态约定）")


#: 三态之一：数据不足，不可判定。绝不等价于 False。
UNDECIDABLE = _Undecidable()


# ═══════════════════════════════════════════════════════════════
#  词表（契约 §C）与归一化
# ═══════════════════════════════════════════════════════════════

#: 行情字段（TickContext 标量）
FIELD_NAMES: Set[str] = {
    "price", "open", "high", "low", "close", "volume", "amount", "pct_chg",
}

#: 状态词 → 归一化名（data_quality/状态源提供；未知=UNDECIDABLE）
_STATUS_ALIAS: Dict[str, str] = {
    "st": "st", "zt": "zt", "dt": "dt", "suspended": "suspended",
    "涨停": "zt", "跌停": "dt", "停牌": "suspended",
}
STATUS_NAMES: Set[str] = set(_STATUS_ALIAS.values())

#: 指标函数 → (最少参数, 最多参数)。参数形：(n) | (field, n)；MACD 系 () | (field)
INDICATOR_SPECS: Dict[str, Tuple[int, int]] = {
    "MA": (1, 2),
    "EMA": (1, 2),
    "RSI": (1, 2),
    "BOLL": (1, 2),
    "BOLL_UP": (1, 3),
    "BOLL_LOW": (1, 3),
    "MACD": (0, 1),
    "MACD_SIGNAL": (0, 1),
    "MACD_HIST": (0, 1),
}

#: 形态算子（函数形；中缀形见 CROSS_INFIX）
CROSS_FUNCS: Dict[str, int] = {"CROSSUP": 2, "CROSSDOWN": 2}

#: 中缀写法 → 函数名
CROSS_INFIX: Dict[str, str] = {
    "CROSSUP": "CROSSUP", "CROSSDOWN": "CROSSDOWN",
    "上穿": "CROSSUP", "下穿": "CROSSDOWN",
}

#: market-level 聚合函数（设计 §13.5#16）→ (最少参数, 最多参数)
AGGREGATE_SPECS: Dict[str, Tuple[int, int]] = {
    "LIMIT_UP_COUNT": (0, 0),
    "LIMIT_DOWN_COUNT": (0, 0),
    "SECTOR_HOT": (0, 1),
}

_TRUE_NAMES = {"true"}
_FALSE_NAMES = {"false"}

_MAX_STR_LEN = 256


def _norm_name(name: str) -> str:
    """名称归一化：去空白 + 小写 + 状态词别名折叠（大小写不敏感，CLOSE==close）。"""
    key = name.strip().lower()
    return _STATUS_ALIAS.get(key, key)


def _norm_func(name: str) -> str:
    """函数名归一化（大小写不敏感：ma(5)==MA(5)）。"""
    return name.strip().upper()


# ═══════════════════════════════════════════════════════════════
#  中缀 CROSS 改写（词法层，先于 ast.parse）
# ═══════════════════════════════════════════════════════════════

_STR_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
_BOUNDARY_RE = re.compile(r"<=|>=|==|!=|<|>|\b(?:and|or|not)\b|,")
_CROSS_RE = re.compile(
    r"\bCROSSUP\b|\bCROSSDOWN\b|(?<![\w])上穿(?![\w])|(?<![\w])下穿(?![\w])"
)
_PAREN_PAIR = {"(": ")"}


def _mask_strings(text: str) -> Tuple[str, List[str]]:
    """把字符串字面量替换为 \\x01<i>\\x01 占位符，避免词法改写碰字面量内容。"""
    table: List[str] = []

    def _sub(m: "re.Match[str]") -> str:
        table.append(m.group())
        return "\x01%d\x01" % (len(table) - 1)

    return _STR_RE.sub(_sub, text), table


def _unmask_strings(text: str, table: List[str]) -> str:
    for i, s in enumerate(table):
        text = text.replace("\x01%d\x01" % i, s)
    return text


def _find_matching_paren(s: str, start: int) -> int:
    """从 s[start]=='(' 起找配对右括号下标；不配对 → ExprSyntaxError。"""
    depth = 0
    for i in range(start, len(s)):
        c = s[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
    raise ExprSyntaxError("括号不配对")


def _split_boundaries(s: str) -> List[Tuple[str, Optional[str]]]:
    """在括号深度 0 处按边界记号（比较/逻辑/逗号）切段。返回 [(段, 边界|None)]。"""
    parts: List[Tuple[str, Optional[str]]] = []
    depth = 0
    last = 0
    for m in _BOUNDARY_RE.finditer(s):
        seg = s[last:m.start()]
        depth += seg.count("(") - seg.count(")")
        if depth == 0:
            parts.append((s[last:m.start()], m.group()))
            last = m.end()
    parts.append((s[last:], None))
    return parts


def _rewrite_cross_infix(text: str) -> str:
    """把中缀 CROSS（CROSSUP/上穿/...）改写为函数形。同层链式 CROSS 直接拒绝。"""
    masked, table = _mask_strings(text)
    out = _rewrite_level(masked)
    return _unmask_strings(out, table)


def _rewrite_level(s: str) -> str:
    parts = _split_boundaries(s)
    out: List[str] = []
    for seg, tok in parts:
        out.append(_rewrite_segment(seg))
        if tok is not None:
            out.append(tok)
    return "".join(out)


def _rewrite_parens(seg: str) -> str:
    """括号内部是独立一层：递归处理其中的中缀 CROSS。"""
    out: List[str] = []
    i = 0
    while i < len(seg):
        c = seg[i]
        if c == "(":
            j = _find_matching_paren(seg, i)
            inner = seg[i + 1:j]
            out.append("(" + _rewrite_level(inner) + ")")
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _has_toplevel_comma(s: str) -> bool:
    """括号深度 0 处是否有逗号（函数参数里的逗号不算）。"""
    depth = 0
    for c in s:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            return True
    return False


def _rewrite_segment(seg: str) -> str:
    seg = _rewrite_parens(seg)
    hits: List["re.Match[str]"] = []
    depth = 0
    last = 0
    for m in _CROSS_RE.finditer(seg):
        between = seg[last:m.start()]
        depth += between.count("(") - between.count(")")
        last = m.end()
        if depth != 0:
            continue
        rest = seg[m.end():].lstrip()
        prefix = seg[:m.start()].strip()
        if rest.startswith("(") and prefix == "":
            # 函数形 CROSSUP(a, b)：前缀为空 + 直接跟左括号 → 不是中缀
            continue
        hits.append(m)
    if len(hits) > 1:
        raise ExprSyntaxError(
            "链式 CROSS 算子非法（结合性不猜）：请用括号明确分组，如 (a 上穿 b)"
        )
    if not hits:
        return seg
    m = hits[0]
    left = seg[:m.start()].strip()
    right = seg[m.end():].strip()
    if not left or not right:
        raise ExprSyntaxError("CROSS 算子缺少操作数")
    if _has_toplevel_comma(left) or _has_toplevel_comma(right):
        raise ExprSyntaxError("逗号只允许出现在函数调用参数中")
    fn = CROSS_INFIX[m.group()]
    return "%s(%s, %s)" % (fn, _rewrite_level(left), _rewrite_level(right))


# ═══════════════════════════════════════════════════════════════
#  AST 白名单校验（编译期）
# ═══════════════════════════════════════════════════════════════

_ALLOWED_NODES = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or,
    ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.Call, ast.Name, ast.Constant, ast.Load,
)


@dataclass
class ExprInfo:
    """编译期提取的表达式元信息（parser 粗筛、eval_snapshot 留痕用）。"""
    names: Set[str] = dc_field(default_factory=set)
    fields: Set[str] = dc_field(default_factory=set)
    statuses: Set[str] = dc_field(default_factory=set)
    indicator_calls: List[Tuple[str, str, Optional[float], Tuple[float, ...]]] = dc_field(default_factory=list)
    cross_calls: Set[str] = dc_field(default_factory=set)
    aggregates: Set[str] = dc_field(default_factory=set)


def _fail(node: ast.AST, msg: str) -> "ExprSyntaxError":
    pos = ""
    if hasattr(node, "lineno"):
        pos = "（第 %s 行第 %s 列）" % (getattr(node, "lineno", "?"), getattr(node, "col_offset", "?"))
    return ExprSyntaxError(msg + pos)


def _validate_number_const(node: ast.AST, what: str, allow_float: bool = True) -> float:
    if not isinstance(node, ast.Constant) or isinstance(node.value, bool):
        raise _fail(node, "%s 必须是数字常量" % what)
    v = node.value
    if not isinstance(v, (int, float)):
        raise _fail(node, "%s 必须是数字常量" % what)
    if not math.isfinite(v) or v <= 0:
        raise _fail(node, "%s 必须是有限正数" % what)
    if not allow_float and not float(v).is_integer():
        raise _fail(node, "%s 必须是整数" % what)
    return float(v)


def _validate_indicator_call(node: ast.Call, fname: str, info: ExprInfo) -> None:
    args = node.args
    min_a, max_a = INDICATOR_SPECS[fname]
    if not (min_a <= len(args) <= max_a):
        raise _fail(node, "%s 参数个数应为 %s~%s" % (fname, min_a, max_a))
    field = "close"
    num_args: List[ast.AST] = list(args)
    if args and isinstance(args[0], ast.Name):
        field = _norm_name(args[0].id)
        if field not in FIELD_NAMES:
            raise _fail(args[0], "%s 的字段参数必须是行情字段（price/open/high/low/close/volume/amount/pct_chg）" % fname)
        num_args = list(args[1:])
    elif args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, bool):
        raise _fail(args[0], "%s 参数不能是布尔值" % fname)
    # MACD 系只收 (field)；其余收窗口参数
    if fname.startswith("MACD"):
        if num_args:
            raise _fail(node, "%s 至多接受一个字段参数，不接受窗口参数" % fname)
        window = None
        extra: Tuple[float, ...] = ()
    else:
        if not num_args:
            raise _fail(node, "%s 缺少窗口参数" % fname)
        window = _validate_number_const(num_args[0], "%s 窗口" % fname, allow_float=False)
        extra_list = []
        for a in num_args[1:]:
            extra_list.append(_validate_number_const(a, "%s 参数" % fname))
        extra = tuple(extra_list)
    info.indicator_calls.append((fname, field, window, extra))


def _validate_call(node: ast.Call, info: ExprInfo) -> None:
    if not isinstance(node.func, ast.Name):
        raise _fail(node, "只允许直接函数调用（不允许属性/lambda 调用）")
    if node.keywords:
        raise _fail(node, "不允许关键字参数")
    fname = _norm_func(node.func.id)
    if fname in CROSS_FUNCS:
        if len(node.args) != CROSS_FUNCS[fname]:
            raise _fail(node, "%s 需要 2 个操作数" % fname.upper())
        info.cross_calls.add(fname)
        for a in node.args:
            _validate_node(a, info)
        return
    if fname in INDICATOR_SPECS:
        _validate_indicator_call(node, fname, info)
        return
    if fname in AGGREGATE_SPECS:
        min_a, max_a = AGGREGATE_SPECS[fname]
        if not (min_a <= len(node.args) <= max_a):
            raise _fail(node, "%s 参数个数应为 %s~%s" % (fname, min_a, max_a))
        if node.args:
            a0 = node.args[0]
            if not (isinstance(a0, ast.Constant) and isinstance(a0.value, str)):
                raise _fail(a0, "%s 的参数必须是字符串常量（板块名）" % fname)
        info.aggregates.add(fname)
        return
    raise _fail(node, "未知函数：%s（白名单：指标 %s / 形态 %s / 聚合 %s）" % (
        fname, ",".join(sorted(INDICATOR_SPECS)), ",".join(sorted(CROSS_FUNCS)),
        ",".join(sorted(AGGREGATE_SPECS))))


def _validate_name(node: ast.Name, info: ExprInfo) -> None:
    raw = node.id.strip()
    if raw.startswith("_"):
        raise _fail(node, "不允许下划线开头的名称")
    name = _norm_name(raw)
    if name in _TRUE_NAMES or name in _FALSE_NAMES:
        return
    if name in FIELD_NAMES:
        info.names.add(name)
        info.fields.add(name)
        return
    if name in STATUS_NAMES:
        info.names.add(name)
        info.statuses.add(name)
        return
    raise _fail(node, "未知名称：%s（可用：行情字段 %s / 状态词 ST,ZT,DT,SUSPENDED,涨停,跌停,停牌 / true,false）" % (
        raw, ",".join(sorted(FIELD_NAMES))))


def _validate_node(node: ast.AST, info: ExprInfo) -> None:
    if not isinstance(node, _ALLOWED_NODES):
        raise _fail(node, "非法语法节点：%s（白名单外的语法一律拒绝）" % type(node).__name__)
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1:
            raise _fail(node, "不支持链式比较（如 a < b < c），请拆开写")
    elif isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, float) and not math.isfinite(v):
            raise _fail(node, "数字常量必须有限")
        if isinstance(v, str) and len(v) > _MAX_STR_LEN:
            raise _fail(node, "字符串常量过长")
        if not isinstance(v, (bool, int, float, str)):
            raise _fail(node, "不支持的常量类型：%s" % type(v).__name__)
    elif isinstance(node, ast.Name):
        _validate_name(node, info)
        return
    elif isinstance(node, ast.Call):
        _validate_call(node, info)
        return
    for child in ast.iter_child_nodes(node):
        _validate_node(child, info)


def _parse_text(text: str) -> Tuple[ast.Expression, ExprInfo]:
    if not isinstance(text, str) or not text.strip():
        raise ExprSyntaxError("表达式为空")
    if ";" in text:
        raise ExprSyntaxError("表达式不允许分号")
    if "{" in text or "}" in text:
        raise ExprSyntaxError("表达式不允许花括号/推导式")
    if '"""' in text or "'''" in text:
        raise ExprSyntaxError("不支持三引号字符串")
    rewritten = _rewrite_cross_infix(text)
    try:
        tree = ast.parse(rewritten.strip(), mode="eval")
    except SyntaxError as e:
        raise ExprSyntaxError("语法错误：%s" % e.msg) from e
    if isinstance(tree.body, ast.Tuple):
        raise ExprSyntaxError("不允许多表达式/元组")
    info = ExprInfo()
    _validate_node(tree, info)
    return tree, info


# ═══════════════════════════════════════════════════════════════
#  求值环境（与 TickContext / 指标库解耦的窄接口）
# ═══════════════════════════════════════════════════════════════

class EvalEnv(Protocol):
    """求值环境协议：数据缺失必须返回 None 或 UNDECIDABLE（→ 三态 UNDECIDABLE）。"""

    def field(self, name: str, bar_offset: int) -> Any:
        """行情字段在 bar_offset（0=当前 bar，1=前一 bar…）的取值。"""

    def status(self, name: str) -> Any:
        """状态词（st/zt/dt/suspended）取值：bool 或 None/UNDECIDABLE（未知）。"""

    def indicator(self, name: str, field: str, window: Optional[float],
                  extra: Tuple[float, ...], bar_offset: int) -> Any:
        """指标值。窗口不足/缺历史 → None/UNDECIDABLE。"""

    def aggregate(self, name: str, args: Tuple[Any, ...]) -> Any:
        """market-level 聚合值（LIMIT_UP_COUNT 等）。缺失 → None/UNDECIDABLE。"""


class SimpleEvalEnv:
    """EvalEnv 的字典/回调实现（scanner 用 TickContext 组装；测试可直接构造）。

    · fields:      当前 bar 标量（缺 key=None → UNDECIDABLE）
    · statuses:    状态词 bool（缺 key=None → UNDECIDABLE，未知≠False）
    · field_fn:    (name, bar_offset>0) 的历史取值回调（缺历史 → None）
    · indicator_fn:(name, field, window, extra, bar_offset) → 数值或 None
    · aggregates:  dict（值可为标量或 callable(name,args)）或 callable
    """

    def __init__(self, fields: Optional[Dict[str, Any]] = None,
                 statuses: Optional[Dict[str, Any]] = None,
                 indicator_fn: Optional[Callable[..., Any]] = None,
                 field_fn: Optional[Callable[..., Any]] = None,
                 aggregates: Any = None):
        self._fields = dict(fields or {})
        self._statuses = dict(statuses or {})
        self._indicator_fn = indicator_fn
        self._field_fn = field_fn
        self._aggregates = aggregates

    # -- EvalEnv 协议 -------------------------------------------------
    def field(self, name: str, bar_offset: int) -> Any:
        if bar_offset <= 0:
            return self._fields.get(name)
        if self._field_fn is not None:
            return self._field_fn(name, bar_offset)
        return None

    def status(self, name: str) -> Any:
        return self._statuses.get(name)

    def indicator(self, name: str, field: str, window: Optional[float],
                  extra: Tuple[float, ...], bar_offset: int) -> Any:
        if self._indicator_fn is None:
            return None
        return self._indicator_fn(name, field, window, extra, bar_offset)

    def aggregate(self, name: str, args: Tuple[Any, ...]) -> Any:
        src = self._aggregates
        if src is None:
            return None
        if callable(src):
            return src(name, args)
        if isinstance(src, dict):
            # 键大小写不敏感：LIMIT_UP_COUNT() 对 limit_up_count 取值（落库键风格）
            v = src.get(name)
            if v is None:
                low = name.lower()
                for k, kv in src.items():
                    if str(k).lower() == low:
                        v = kv
                        break
            if callable(v):
                return v(name, args)
            return v
        return None


# ═══════════════════════════════════════════════════════════════
#  三态求值器（simpleeval.SimpleEval 子类，覆写全部运算符 handler）
# ═══════════════════════════════════════════════════════════════

_COMPARE_OPS = {
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
}


def _norm_value(v: Any) -> Any:
    """None/NaN → UNDECIDABLE；其余原样（bool 先于 int 判定）。"""
    if v is None or v is UNDECIDABLE:
        return UNDECIDABLE
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if isinstance(v, float) and math.isnan(v):
            return UNDECIDABLE
        return v
    return v


def _as_number(v: Any, what: str) -> float:
    if isinstance(v, bool):
        raise ExprEvalError("%s 必须是数值，得到布尔" % what)
    if isinstance(v, (int, float)):
        return float(v)
    raise ExprEvalError("%s 必须是数值，得到 %s" % (what, type(v).__name__))


def _truthy(v: Any, what: str = "布尔上下文") -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    raise ExprEvalError("%s 只接受布尔/数值，得到 %s" % (what, type(v).__name__))


class _TriStateEval(simpleeval.SimpleEval):
    """simpleeval 扩展：三值逻辑 + 环境驱动的名称/函数解析 + CROSS 形态算子。"""

    def __init__(self, env: EvalEnv, bar_offset: int = 0):
        super().__init__(operators={}, functions={}, names={})
        # 节点白名单二道防线：只留我们覆写过的 handler
        allowed = (
            ast.Expr, ast.Name, ast.Constant, ast.UnaryOp, ast.BinOp,
            ast.BoolOp, ast.Compare, ast.Call,
        )
        self.nodes = {k: v for k, v in self.nodes.items() if k in allowed}
        self.env = env
        self._offset = bar_offset

    # -- 基础节点 ------------------------------------------------------
    def _eval_name(self, node):
        name = _norm_name(node.id)
        if name in _TRUE_NAMES:
            return True
        if name in _FALSE_NAMES:
            return False
        if name in FIELD_NAMES:
            return _norm_value(self.env.field(name, self._offset))
        if name in STATUS_NAMES:
            return _norm_value(self.env.status(name))
        raise ExprEvalError("未知名称：%s" % node.id)

    def _eval_constant(self, node):
        return node.value

    # -- 三值逻辑 ------------------------------------------------------
    def _eval_boolop(self, node):
        und = False
        if isinstance(node.op, ast.And):
            for v in (self._eval(x) for x in node.values):
                if v is UNDECIDABLE:
                    und = True
                    continue
                if not _truthy(v, "and 左侧"):
                    return False
            return UNDECIDABLE if und else True
        if isinstance(node.op, ast.Or):
            for v in (self._eval(x) for x in node.values):
                if v is UNDECIDABLE:
                    und = True
                    continue
                if _truthy(v, "or 左侧"):
                    return True
            return UNDECIDABLE if und else False
        raise ExprEvalError("未知布尔算子")

    def _eval_unaryop(self, node):
        v = _norm_value(self._eval(node.operand))
        if isinstance(node.op, ast.Not):
            if v is UNDECIDABLE:
                return UNDECIDABLE
            return not _truthy(v, "not 操作数")
        if v is UNDECIDABLE:
            return UNDECIDABLE
        n = _as_number(v, "一元算术操作数")
        if isinstance(node.op, ast.USub):
            return -n
        if isinstance(node.op, ast.UAdd):
            return n
        raise ExprEvalError("未知一元算子")

    def _eval_binop(self, node):
        left = _norm_value(self._eval(node.left))
        right = _norm_value(self._eval(node.right))
        if left is UNDECIDABLE or right is UNDECIDABLE:
            return UNDECIDABLE
        a = _as_number(left, "算术左操作数")
        b = _as_number(right, "算术右操作数")
        try:
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                if b == 0:
                    # 数据驱动坏值（如 volume=0）→ 不可判定，不是 False
                    return UNDECIDABLE
                return a / b
        except OverflowError:
            return UNDECIDABLE
        raise ExprEvalError("未知算术算子（只允许 + - * /）")

    def _eval_compare(self, node):
        left = _norm_value(self._eval(node.left))
        right = _norm_value(self._eval(node.comparators[0]))
        if left is UNDECIDABLE or right is UNDECIDABLE:
            return UNDECIDABLE
        op_fn = _COMPARE_OPS.get(type(node.ops[0]))
        if op_fn is None:
            raise ExprEvalError("未知比较算子")
        try:
            return bool(op_fn(left, right))
        except TypeError as e:
            raise ExprEvalError("比较类型不匹配：%s" % e) from e

    # -- 函数调用（CROSS / 指标 / 聚合）---------------------------------
    def _eval_call(self, node):
        if not isinstance(node.func, ast.Name):
            raise ExprEvalError("只允许直接函数调用")
        fname = _norm_func(node.func.id)
        if fname in CROSS_FUNCS:
            return self._eval_cross(fname, node)
        if fname in INDICATOR_SPECS:
            return self._eval_indicator(fname, node)
        if fname in AGGREGATE_SPECS:
            args = tuple(_norm_value(self._eval(a)) for a in node.args)
            return _norm_value(self.env.aggregate(fname, args))
        raise ExprEvalError("未知函数：%s" % fname)

    def _eval_at(self, node, bar_offset: int) -> Any:
        saved = self._offset
        self._offset = bar_offset
        try:
            return _norm_value(self._eval(node))
        finally:
            self._offset = saved

    def _eval_cross(self, fname: str, node: ast.Call) -> Any:
        a_tree, b_tree = node.args
        o = self._offset
        a_now = self._eval_at(a_tree, o)
        b_now = self._eval_at(b_tree, o)
        a_prev = self._eval_at(a_tree, o + 1)
        b_prev = self._eval_at(b_tree, o + 1)
        if UNDECIDABLE in (a_now, b_now, a_prev, b_prev):
            return UNDECIDABLE
        an = _as_number(a_now, "CROSS 左操作数")
        bn = _as_number(b_now, "CROSS 右操作数")
        ap = _as_number(a_prev, "CROSS 左操作数(前bar)")
        bp = _as_number(b_prev, "CROSS 右操作数(前bar)")
        if fname == "CROSSUP":
            return ap <= bp and an > bn
        return ap >= bp and an < bn

    def _eval_indicator(self, fname: str, node: ast.Call) -> Any:
        args = node.args
        field = "close"
        num_nodes: List[ast.AST] = list(args)
        if args and isinstance(args[0], ast.Name):
            field = _norm_name(args[0].id)
            num_nodes = list(args[1:])
        nums: List[float] = []
        for a in num_nodes:
            if isinstance(a, ast.Constant) and isinstance(a.value, (int, float)) \
                    and not isinstance(a.value, bool):
                nums.append(float(a.value))
            else:
                raise ExprEvalError("%s 参数必须是数字常量" % fname)
        window = nums[0] if nums else None
        extra = tuple(nums[1:])
        return _norm_value(self.env.indicator(fname, field, window, extra, self._offset))


# ═══════════════════════════════════════════════════════════════
#  编译缓存 + 公共 API
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class CompiledExpr:
    """编译后的表达式：校验通过的 AST + 元信息 + 三态求值入口。"""
    text: str
    tree: ast.Expression
    info: ExprInfo

    def eval_value(self, env: EvalEnv) -> Any:
        """求原始值（bool/数值/UNDECIDABLE）。类型错抛 ExprEvalError。"""
        ev = _TriStateEval(env)
        try:
            return _norm_value(ev.eval(self.text, previously_parsed=self.tree.body))
        except ExprError:
            raise
        except simpleeval.FeatureNotAvailable as e:
            raise ExprEvalError("非法语法节点兜底拒绝：%s" % e) from e
        except (TypeError, ValueError) as e:
            raise ExprEvalError("求值类型错：%s" % e) from e

    def evaluate(self, env: EvalEnv) -> EvalResult:
        """三态求值。数字结果按 非零=TRUE / 零=FALSE 折算（见 BNF 语义注）。"""
        v = self.eval_value(env)
        if v is UNDECIDABLE:
            return EvalResult.UNDECIDABLE
        if isinstance(v, bool):
            return EvalResult.TRUE if v else EvalResult.FALSE
        if isinstance(v, (int, float)):
            return EvalResult.FALSE if v == 0 else EvalResult.TRUE
        raise ExprEvalError("条件结果必须是布尔/数值，得到 %s" % type(v).__name__)


_CACHE_MAX = 512
_cache_lock = threading.Lock()
_cache: "OrderedDict[str, CompiledExpr]" = OrderedDict()
_cache_stats = {"hits": 0, "misses": 0}


def compile_expr(text: str) -> CompiledExpr:
    """编译表达式（带缓存）。非法表达式抛 ExprSyntaxError（创建期拒绝）。"""
    key = text.strip()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            _cache_stats["hits"] += 1
            return hit
        _cache_stats["misses"] += 1
    tree, info = _parse_text(text)   # 编译放锁外：避免慢编译阻塞其他线程
    compiled = CompiledExpr(text=key, tree=tree, info=info)
    with _cache_lock:
        _cache[key] = compiled
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    return compiled


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _cache_stats["hits"] = 0
        _cache_stats["misses"] = 0


def cache_stats() -> Dict[str, int]:
    with _cache_lock:
        return dict(_cache_stats, size=len(_cache))
