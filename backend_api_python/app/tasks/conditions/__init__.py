# -*- coding: utf-8 -*-
"""
conditions/__init__.py — 条件引擎包（后端B 工作流的模块面）

作用：多形态任务调度的「条件求值层」出口。四个模块各管一段：
  · dsl.py          安全表达式 DSL（三态求值，AST 白名单，编译缓存）
  · indicators.py   指标库（ta 封装：MA/EMA/MACD/RSI/BOLL，定型 bar 语义）
  · data_quality.py 数据质量闸（新鲜度/自洽性/源健康 → DataQuality 三态）
  · parser.py       条件/触发定义编译分层（符号分桶 + 粗筛谓词 + market-level）

关键设计（详见各模块头注释）：
  · 求值三态 TRUE/FALSE/UNDECIDABLE；UNDECIDABLE 绝不当 False 用（types.py 坑点）。
  · 表达式非法=编译期拒绝，求值期不猜（缺数据一律 UNDECIDABLE）。
  · 事件只是唤醒提示，状态真源在 DB（设计 §13.5#15）；本包不持有调度状态。

坑点：
  · 本包禁止 import app.agent / app.services（契约 A 依赖铁律）。
  · import 保持轻量：ta/pandas 仅在 indicators.py 内 import，dsl/data_quality/parser
    不依赖 pandas，避免只为表达式求值就拉起重依赖。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from app.tasks.conditions.dsl import (  # noqa: F401
    UNDECIDABLE,
    CompiledExpr,
    ExprError,
    ExprEvalError,
    ExprSyntaxError,
    SimpleEvalEnv,
    compile_expr,
    clear_cache as clear_expr_cache,
    cache_stats as expr_cache_stats,
)
from app.tasks.conditions.data_quality import DataQualityGate, QualityReport  # noqa: F401
from app.tasks.conditions.parser import (  # noqa: F401
    CoarsePredicate,
    CompiledJob,
    compile_job,
)

__all__ = [
    "UNDECIDABLE",
    "CompiledExpr",
    "CompiledJob",
    "CoarsePredicate",
    "DataQualityGate",
    "ExprError",
    "ExprEvalError",
    "ExprSyntaxError",
    "QualityReport",
    "SimpleEvalEnv",
    "clear_expr_cache",
    "compile_expr",
    "compile_job",
    "expr_cache_stats",
]
