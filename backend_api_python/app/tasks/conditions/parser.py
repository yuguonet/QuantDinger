# -*- coding: utf-8 -*-
"""
parser.py — 条件/触发定义编译分层（设计 §13.2#5 分桶索引 / §13.5#16 market-level）

作用：TriggerSpec + condition 文本 → CompiledJob（可分桶的编译对象）。
     编译期做三件事：
       1. 表达式编译校验（dsl.compile_expr，非法=创建期拒绝）；
       2. 提取 symbol 集合 + **粗筛谓词**（字段级阈值，便宜到每 tick 先跑）；
       3. market-level 聚合条件分流（LIMIT_UP_COUNT/LIMIT_DOWN_COUNT/SECTOR_HOT）
          → kind='market'，走独立求值路径（挂市场级数据刷新事件，不进 symbol 桶）。

关键设计：
  · **粗筛谓词只从顶层 AND 合取项提取**：`A and B` 的每个合取项都是命中必要条件，
    拿来做廉价拒绝是安全的；OR 分支/NOT 内部一律不提取（那会把真命中筛掉=漏单）。
    字段必须与当前 tick 同源（offset=0 的行情字段），指标/状态词不提取。
  · 粗筛语义是"必要条件"，宁可放过不可错杀：字段值缺失（None）→ 放行到精算。
  · 价格型（metric/op/value）折叠为 粗筛谓词 + 等价条件表达式，与 condition 的
    顶层 AND 合并（去重），不改变求值语义（trigger_expr 仍独立求值）。
  · market-level 与逐标的字段**不许混用**（同表达式里既有 LIMIT_UP_COUNT 又有
    price=未定义语义）→ 编译期拒绝，不猜。

坑点：
  · trigger_expr（形态/价格）与 condition（复合条件）是**两个独立表达式**，求值时
    必须都为 TRUE 才算命中；UNDECIDABLE 传播规则见 dsl.py。
  · coarse 的 op 方向：`5 < price` 会被归一化为 `price > 5`（反转比较），别忘。
  · schema_version != 1 的 spec 直接拒绝（设计 §13.3#11：不猜语义、提示迁移）。
  · spec.symbols 为空 = 通配（该 timeframe 全市场），进通配桶；market 级条件忽略
    symbols 字段。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field as dc_field
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from app.tasks.conditions import dsl
from app.tasks.types import ConfirmMode, TriggerMode, TriggerSpec, TriggerType

__all__ = ["CoarsePredicate", "CompiledJob", "compile_job", "bucket_key"]

#: 比较算子反转表（常量在左时用）
_REVERSE_OP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}
_OP_FUNC = {
    "==": lambda a, b: a == b, "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b, ">=": lambda a, b: a >= b,
}
_OP_STR = {
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
}
_PRICE_OPS = set(_OP_FUNC)

#: market-level 聚合函数全集（§13.5#16）
MARKET_AGGREGATES = frozenset(dsl.AGGREGATE_SPECS)


def bucket_key(symbol: str, timeframe: str) -> Tuple[str, str]:
    """symbol 分桶键（§13.2#5）。"""
    return (symbol, timeframe)


@dataclass(frozen=True)
class CoarsePredicate:
    """字段级粗筛谓词（必要条件）。字段缺失时 might_match=True（宁可精算不可错杀）。"""
    field: str
    op: str
    value: float

    def might_match(self, fields: Dict[str, Any]) -> bool:
        v = fields.get(self.field)
        if v is None or isinstance(v, bool):
            return True
        if not isinstance(v, (int, float)):
            return True
        try:
            return bool(_OP_FUNC[self.op](float(v), self.value))
        except TypeError:
            return True

    def __str__(self) -> str:
        return "%s %s %s" % (self.field, self.op, self.value)


@dataclass
class CompiledJob:
    """编译后的条件任务：分桶路由 + 粗筛 + 精算表达式。"""
    job_id: int
    name: str
    kind: str                                   # 'symbol' | 'market'
    symbols: FrozenSet[str]                     # 空=通配
    timeframe: str
    trigger_expr: Optional[dsl.CompiledExpr] = None
    condition_expr: Optional[dsl.CompiledExpr] = None
    coarse: Tuple[CoarsePredicate, ...] = ()
    aggregates: FrozenSet[str] = frozenset()
    trigger_mode: TriggerMode = TriggerMode.EDGE
    remind_interval_sec: int = 1800
    confirm: ConfirmMode = ConfirmMode.BAR_CLOSE
    priority: int = 5
    one_shot: bool = False
    session: str = "trading"
    trigger_type: str = "indicator"
    meta: Dict[str, Any] = dc_field(default_factory=dict)

    def might_match(self, fields: Dict[str, Any]) -> bool:
        """粗筛：全部谓词必要条件通过才值得精算。"""
        return all(p.might_match(fields) for p in self.coarse)

    def covers(self, symbol: str) -> bool:
        return (self.kind == "symbol"
                and (not self.symbols or symbol in self.symbols))

    @property
    def bucket_keys(self) -> Tuple[Tuple[str, str], ...]:
        if self.kind != "symbol" or not self.symbols:
            return ()
        return tuple(bucket_key(s, self.timeframe) for s in self.symbols)


def compile_job(spec: TriggerSpec, condition: Optional[str] = None, *,
                job_id: int = 0, name: str = "",
                one_shot: bool = False) -> CompiledJob:
    """TriggerSpec + condition → CompiledJob。非法输入抛 dsl.ExprSyntaxError。"""
    if spec.schema_version != 1:
        raise dsl.ExprSyntaxError(
            "schema_version=%s 不受支持（仅支持 1；请迁移后执行，不猜语义）" % spec.schema_version)

    trigger_text = _trigger_expr_text(spec)
    trigger_expr = dsl.compile_expr(trigger_text) if trigger_text else None
    condition_expr = dsl.compile_expr(condition) if condition and condition.strip() else None

    aggregates: FrozenSet[str] = frozenset()
    fields_used: set = set()
    for expr in (trigger_expr, condition_expr):
        if expr is None:
            continue
        aggregates = aggregates | frozenset(expr.info.aggregates)
        fields_used |= expr.info.fields

    # market-level 与逐标的字段混用 = 语义未定义 → 拒绝
    if aggregates and fields_used:
        raise dsl.ExprSyntaxError(
            "market-level 聚合（%s）不可与逐标的行情字段混用于同一条件集" % ",".join(sorted(aggregates)))
    kind = "market" if aggregates else "symbol"

    coarse = _extract_coarse(trigger_expr, condition_expr)
    if spec.type is TriggerType.PRICE:
        pred = _price_predicate(spec)
        if not any(_same_pred(pred, p) for p in coarse):
            coarse.append(pred)

    symbols = frozenset(s.strip() for s in (spec.symbols or ()) if str(s).strip())
    session = spec.session if spec.session in ("trading", "any") else "trading"

    return CompiledJob(
        job_id=job_id,
        name=name,
        kind=kind,
        symbols=symbols,
        timeframe=spec.timeframe or "1m",
        trigger_expr=trigger_expr,
        condition_expr=condition_expr,
        coarse=tuple(coarse),
        aggregates=aggregates,
        trigger_mode=spec.trigger_mode,
        remind_interval_sec=int(spec.remind_interval_sec if spec.remind_interval_sec is not None else 1800),
        confirm=spec.confirm,
        priority=int(spec.priority if spec.priority is not None else 5),
        one_shot=bool(one_shot),
        session=session,
        trigger_type=spec.type.value if isinstance(spec.type, TriggerType) else str(spec.type),
    )


# ═══════════════════════════════════════════════════════════════
#  内部：触发表达式文本 / 粗筛提取
# ═══════════════════════════════════════════════════════════════

def _trigger_expr_text(spec: TriggerSpec) -> Optional[str]:
    if spec.type in (TriggerType.PRICE, TriggerType.INDICATOR):
        if spec.type is TriggerType.INDICATOR:
            if not spec.expr or not spec.expr.strip():
                raise dsl.ExprSyntaxError("indicator 型触发缺少 expr（形态表达式）")
            return spec.expr.strip()
        # price 型：metric/op/value 简写
        pred = _price_predicate(spec)
        return "%s %s %s" % (pred.field, pred.op, _fmt_num(pred.value))
    if spec.expr:
        # 非行情型但带了 expr：只作为附加条件编译（不猜触发语义，交由调用方决定是否使用）
        return spec.expr.strip()
    return None


def _price_predicate(spec: TriggerSpec) -> CoarsePredicate:
    metric = (spec.metric or "").strip().lower()
    if metric not in dsl.FIELD_NAMES:
        raise dsl.ExprSyntaxError(
            "price 型 metric 必须是行情字段（%s），得到 %r" % (",".join(sorted(dsl.FIELD_NAMES)), spec.metric))
    op = (spec.op or "").strip()
    if op not in _PRICE_OPS:
        raise dsl.ExprSyntaxError("price 型 op 非法：%r（可用 < <= > >= == !=）" % spec.op)
    v = spec.value
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise dsl.ExprSyntaxError("price 型 value 必须是有限数字")
    return CoarsePredicate(metric, op, float(v))


def _fmt_num(v: float) -> str:
    return repr(float(v))


def _same_pred(a: CoarsePredicate, b: CoarsePredicate) -> bool:
    return a.field == b.field and a.op == b.op and a.value == b.value


def _extract_coarse(*exprs: Optional[dsl.CompiledExpr]) -> List[CoarsePredicate]:
    """从表达式树提取粗筛谓词：只看顶层 AND 合取项的 字段⋈常量 比较。"""
    preds: List[CoarsePredicate] = []
    for expr in exprs:
        if expr is None:
            continue
        for conjunct in _flatten_and(expr.tree.body):
            p = _conjunct_predicate(conjunct)
            if p is not None and not any(_same_pred(p, q) for q in preds):
                preds.append(p)
    return preds


def _flatten_and(node: ast.AST) -> List[ast.AST]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        out: List[ast.AST] = []
        for v in node.values:
            out.extend(_flatten_and(v))
        return out
    return [node]


def _conjunct_predicate(node: ast.AST) -> Optional[CoarsePredicate]:
    """单个合取项 → 必要条件谓词。形态算子/指标/NOT/OR 一律不提取。"""
    if not isinstance(node, ast.Compare) or len(node.ops) != 1:
        return None
    op = _OP_STR.get(type(node.ops[0]))
    if op is None:
        return None
    left, right = node.left, node.comparators[0]
    field_node, const_node, op_str = left, right, op
    if isinstance(left, ast.Constant) and isinstance(right, ast.Name):
        field_node, const_node, op_str = right, left, _REVERSE_OP[op]
    if not (isinstance(field_node, ast.Name) and isinstance(const_node, ast.Constant)):
        return None
    fname = field_node.id.strip().lower()
    if fname not in dsl.FIELD_NAMES:
        return None
    val = const_node.value
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return CoarsePredicate(fname, op_str, float(val))
