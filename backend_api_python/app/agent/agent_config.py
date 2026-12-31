# -*- coding: utf-8 -*-
"""Agent 配置（P1-4 四组开关收敛 + Agent 配置类，2026-12-31 清理批次 2b 重建/迁入）。

四组配置对象：RouteConfig / DeliveryConfig / BudgetConfig / ObserveConfig。
统一 `from_env()`；读取优先级：新组 env > 旧 env 兼容 > 默认值。
契约表 `CONTRACT` 与四组 dataclass 字段一一对应（`app/agent/tests/test_agent_config_contract_20261228.py` 守）。

⚠ 2026-12-31 重建说明：本文件在一次迁移脚本中被误覆盖（原含四组配置），
  按 `tmp/tool_output/.../stdout.txt` 留存的 120-250 行原文 + 调用点/契约测试重建；
  字段/默认值/环境名与原实现一致，契约表 behavior/diff 文案为重建时补写。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields as _dc_fields
from pathlib import Path
from typing import Any, Dict, List, Optional

from .antihack import AntiHackConfig

# ── Agent 配置类（原 kernel/loop|step|agent 的配置基类，2026-12-31 迁入）─────────
_DEFAULT_SYSTEM_TEMPLATE = "You are a helpful assistant that can interact with a computer using tools."
MIMOCODE_CORE_TOOL_NAMES = ("read", "task")

_AGENT_ROOT = Path(__file__).resolve().parent
_DEFAULT_OBS_DIR = str(_AGENT_ROOT / "tmp" / "tool_output")
_DEFAULT_LEDGER_DIR = str(_AGENT_ROOT / "traces" / "tool_io")


def env_str(name: str, default: str) -> str:
    raw = (os.getenv(name) or "").strip()
    return raw if raw else default


def env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return bool(default)
    if raw in ("1", "true", "yes", "on", "enabled", "active"):
        return True
    if raw in ("0", "false", "no", "off", "disabled", "none"):
        return False
    return bool(default)


def env_int(name: str, default: int, *, min_value: Optional[int] = None,
            max_value: Optional[int] = None) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        val = int(raw) if raw else int(default)
    except ValueError:
        val = int(default)
    if min_value is not None and val < min_value:
        val = int(min_value)
    if max_value is not None and val > max_value:
        val = int(max_value)
    return val


def env_float(name: str, default: float, *, min_value: Optional[float] = None,
              max_value: Optional[float] = None) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        val = float(raw) if raw else float(default)
    except ValueError:
        val = float(default)
    if min_value is not None and val < min_value:
        val = float(min_value)
    if max_value is not None and val > max_value:
        val = float(max_value)
    return val


@dataclass
class AgentConfig:
    """Base config shared by every agent. Subclasses extend with tool-specific fields."""

    system_template: str = "You are a helpful assistant."
    instance_template: str = "Your task: {{task}}"
    step_limit: int = 0


@dataclass
class DefaultAgentConfig(AgentConfig):
    system_template: str = "You are a helpful assistant that can interact with a computer using tools."
    instance_template: str = "Your task: {{task}}"

    tools: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"tool": "bash"},
            {"tool": "read"},
            {"tool": "write"},
            {"tool": "edit"},
            {"tool": "agent"},
        ]
    )
    show_tool_metadata: bool = True
    max_observation_length: int = 40000
    tool_parallel_workers: int = 8
    wrap_up_hint: bool = False
    wrap_up_hint_fraction: float = 0.9
    wrap_up_hint_context_window: Optional[int] = None
    tool_error_discipline: bool = True


@dataclass
class MimocodeAgentConfig(DefaultAgentConfig):
    system_template: str = _DEFAULT_SYSTEM_TEMPLATE
    tools: list[dict[str, Any]] = field(
        default_factory=lambda: [{"tool": name} for name in MIMOCODE_CORE_TOOL_NAMES])
    max_observation_length: int = 0
    show_tool_metadata: bool = False
    tool_parallel_workers: int = 8
    actor_max_concurrency: int = 1
    compaction_context_window: int = 1_000_000
    compaction_buffer_tokens: int = 10_000
    compaction_threshold_tokens: Optional[int] = None
    compaction_tail_max_chars: int = 8000
    show_context_usage: bool = True
    context_usage_warn_fraction: float = 0.8
    compaction_summary_prompt: Optional[str] = None
    antihack: Any = field(default_factory=AntiHackConfig)
    extra_tool_classes: dict = field(default_factory=dict)


# ── P1-4 四组配置对象 ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class RouteConfig:
    """域路由 / 实体解析 / web_ref 组。"""
    web_ref: str = "off"
    web_ref_ttl: float = 600.0
    web_ref_count: int = 3
    web_ref_max_chars: int = 700
    domain_route: bool = True
    domain_route_chat: bool = True
    domain_route_llm: bool = True
    domain_route_pattern_first: bool = True
    resolver: bool = True
    resolver_clarify: bool = True

    @classmethod
    def from_env(cls) -> "RouteConfig":
        return cls(
            web_ref=env_str("QD_WEB_REF", "off"),
            web_ref_ttl=env_float("QD_WEB_REF_TTL", 600.0, min_value=1.0),
            web_ref_count=env_int("QD_WEBREF_COUNT", 3, min_value=1),
            web_ref_max_chars=env_int("QD_WEBREF_MAX_CHARS", 700, min_value=1),
            domain_route=env_bool("QD_DOMAIN_ROUTE", True),
            domain_route_chat=env_bool("QD_DOMAIN_ROUTE_CHAT", True),
            domain_route_llm=env_bool("QD_DOMAIN_ROUTE_LLM", True),
            domain_route_pattern_first=env_bool("QD_DOMAIN_ROUTE_PATTERN_FIRST", True),
            resolver=env_bool("QD_RESOLVER", True),
            resolver_clarify=env_bool("QD_RESOLVER_CLARIFY", True),
        )


@dataclass(frozen=True)
class DeliveryConfig:
    """交付前校验 / 自审 / 追责 / 收尾组。"""
    evidence_review: bool = True
    evidence_corpus_chars: int = 6000
    deliver_repair: bool = True
    accountability: bool = True
    c3p_enabled: bool = True
    tool_fail_ban: bool = True
    code_call_retry_max: int = 1
    output_length_max_retries: int = 2
    tail_async: bool = True
    tail_wait_s: float = 300.0
    tail_exit_grace_s: float = 30.0

    @classmethod
    def from_env(cls) -> "DeliveryConfig":
        return cls(
            evidence_review=env_bool("QD_EVIDENCE_REVIEW", True),
            evidence_corpus_chars=env_int("QD_EVIDENCE_CORPUS_CHARS", 6000),
            deliver_repair=env_bool("QD_DELIVER_REPAIR", True),
            accountability=env_bool("QD_ACCOUNTABILITY", True),
            c3p_enabled=env_bool("QD_C3P_ENABLED", True),
            tool_fail_ban=env_bool("QD_TOOL_FAIL_BAN", True),
            code_call_retry_max=env_int(
                "QD_CODE_CALL_RETRY_MAX", 1, min_value=0),
            output_length_max_retries=env_int(
                "QD_OUTPUT_LENGTH_MAX_RETRIES", 2, min_value=1),
            tail_async=env_bool("QD_TAIL_ASYNC", True),
            tail_wait_s=env_float("QD_TAIL_WAIT_S", 300.0),
            tail_exit_grace_s=env_float("QD_TAIL_EXIT_GRACE_S", 30.0),
        )


@dataclass(frozen=True)
class BudgetConfig:
    """上下文窗口 / 压缩 / 步数 / 并行度组。"""
    context_window: int = 65536
    compaction_threshold: int = 36044
    compact_ratio: float = 0.55
    turn_compact: bool = True
    turn_compact_ratio: float = 0.40
    turn_compact_threshold: int = 26214
    compact_keep_tool: int = 6
    compact_tail_chars: int = 8000
    compact_anchor_bytes: int = 2000
    step_limit: int = 0
    step_limit_explicit: bool = False
    run_step_cap: int = 0
    run_step_grace: int = 3
    step_scale: int = 3
    plan_rounds: int = 3
    plan_reflow: bool = True
    tool_parallel_workers: int = 4
    max_observation_chars: int = 0
    run_tool_call_budget: int = 60
    card_ctx_budget: int = 4000
    card_calls_budget: int = 4
    max_active_tools: int = 20

    @classmethod
    def from_env(cls) -> "BudgetConfig":
        # 派生值走 runtime.budget 单一事实源（避免在这里复制比例公式）
        try:
            from .runtime import budget as _b
            _win = int(_b.context_window_tokens())
            _thr = int(_b.compaction_threshold_tokens())
            _turn = int(_b.turn_compact_threshold_tokens())
            _tail = int(_b.tail_chars())
            _anchor = int(_b.anchor_bytes())
        except Exception:
            _win, _thr, _turn, _tail, _anchor = 65536, 36044, 26214, 8000, 2000
        return cls(
            context_window=_win,
            compaction_threshold=_thr,
            compact_ratio=env_float("QD_COMPACT_RATIO", 0.55, min_value=0.10, max_value=0.95),
            turn_compact=env_bool("QD_TURN_COMPACT", True),
            turn_compact_ratio=env_float("QD_TURN_COMPACT_RATIO", 0.40, min_value=0.05, max_value=0.95),
            turn_compact_threshold=_turn,
            compact_keep_tool=env_int("QD_COMPACT_KEEP_TOOL", 6),
            compact_tail_chars=_tail,
            compact_anchor_bytes=_anchor,
            step_limit=env_int("QD_STEP_LIMIT", 0),
            step_limit_explicit=bool(env_str("QD_STEP_LIMIT", "")),
            run_step_cap=env_int("QD_RUN_STEP_CAP", 0),
            run_step_grace=env_int("QD_RUN_STEP_GRACE", 3),
            step_scale=env_int("QD_STEP_SCALE", 3),
            plan_rounds=env_int("QD_PLAN_ROUNDS", 3, min_value=1),
            plan_reflow=env_bool("QD_PLAN_REFLOW", True),
            tool_parallel_workers=env_int("QD_TOOL_PARALLEL_WORKERS", 4, min_value=0),
            max_observation_chars=env_int("QD_MAX_OBSERVATION_CHARS", 0),
            run_tool_call_budget=env_int("AGENT_RUN_TOOL_CALL_BUDGET", 60),
            card_ctx_budget=env_int("QD_CARD_CTX_BUDGET", 4000),
            card_calls_budget=env_int("QD_CARD_CALLS_BUDGET", 4),
            max_active_tools=env_int("QD_MAX_ACTIVE_TOOLS", 20),
        )


@dataclass(frozen=True)
class ObserveConfig:
    """观测落盘 / 工具目录 / 诊断开关组。"""
    obs_dir: str = _DEFAULT_OBS_DIR
    obs_ledger_dir: str = _DEFAULT_LEDGER_DIR
    window_bytes: int = 2048
    inline_max_bytes: int = 0
    preview_bytes: int = 1024
    summary_key_bytes: int = 96
    summary_bytes: int = 1024
    max_lines: int = 2000
    spill_bytes: int = 64 * 1024 * 1024
    read_max_bytes: int = 8192
    read_default_bytes: int = 8192
    table_rows: int = 8
    table_fields: int = 12
    table_str_max: int = 40
    obs_min_free_mb: int = 100
    obs_retention_days: int = 7
    obs_spill_always: bool = True
    obs_name_rand: int = 6
    trace_max_bytes: int = 20000000
    tool_directory: bool = True
    tool_directory_max: int = 80
    tool_directory_desc: int = 200
    step_debug: bool = False
    ground_timing: bool = False
    health_flush_sec: float = 5.0

    @classmethod
    def from_env(cls) -> "ObserveConfig":
        try:
            from .runtime import budget as _b
            _ob = _b.obs_budget() or {}
        except Exception:
            _ob = {}
        return cls(
            obs_dir=env_str("QD_OBS_DIR", _DEFAULT_OBS_DIR),
            obs_ledger_dir=env_str("QD_OBS_LEDGER_DIR", _DEFAULT_LEDGER_DIR),
            window_bytes=int(_ob.get("window_bytes", 2048)),
            inline_max_bytes=int(_ob.get("inline_max_bytes", 0)),
            preview_bytes=int(_ob.get("preview_bytes", 1024)),
            summary_key_bytes=int(_ob.get("summary_key_bytes", 96)),
            summary_bytes=int(_ob.get("summary_bytes", 1024)),
            max_lines=int(_ob.get("max_lines", 2000)),
            spill_bytes=int(_ob.get("spill_bytes", 64 * 1024 * 1024)),
            read_max_bytes=int(_ob.get("read_max_bytes", 8192)),
            read_default_bytes=int(_ob.get("read_default_bytes", 8192)),
            table_rows=int(_ob.get("table_rows", 8)),
            table_fields=int(_ob.get("table_fields", 12)),
            table_str_max=int(_ob.get("table_str_max", 40)),
            obs_min_free_mb=env_int("QD_OBS_MIN_FREE_MB", 100),
            obs_retention_days=env_int("QD_OBS_RETENTION_DAYS", 7),
            obs_spill_always=env_bool("QD_OBS_SPILL_ALWAYS", True),
            obs_name_rand=env_int("QD_OBS_NAME_RAND", 6),
            trace_max_bytes=env_int("QD_OBS_TRACE_MAX_BYTES", 20000000),
            tool_directory=env_bool("QD_TOOL_DIRECTORY", True),
            tool_directory_max=env_int("QD_TOOL_DIRECTORY_MAX", 80),
            tool_directory_desc=env_int("QD_TOOL_DIRECTORY_DESC", 200),
            step_debug=env_bool("QD_STEP_DEBUG", False),
            ground_timing=env_bool("QD_GROUND_TIMING", False),
            health_flush_sec=env_float("QD_HEALTH_FLUSH_SEC", 5.0),
        )


# ── 契约表（字段 ↔ env ↔ 默认值）────────────────────────────────────────────
# 每行：group / field / env / default / behavior / diff（均非空；测试守）

_ENV_BY_FIELD = {
    # route
    "web_ref": "QD_WEB_REF",
    "web_ref_ttl": "QD_WEB_REF_TTL",
    "web_ref_count": "QD_WEBREF_COUNT",
    "web_ref_max_chars": "QD_WEBREF_MAX_CHARS",
    "domain_route": "QD_DOMAIN_ROUTE",
    "domain_route_chat": "QD_DOMAIN_ROUTE_CHAT",
    "domain_route_llm": "QD_DOMAIN_ROUTE_LLM",
    "domain_route_pattern_first": "QD_DOMAIN_ROUTE_PATTERN_FIRST",
    "resolver": "QD_RESOLVER",
    "resolver_clarify": "QD_RESOLVER_CLARIFY",
    # delivery
    "evidence_review": "QD_EVIDENCE_REVIEW",
    "evidence_corpus_chars": "QD_EVIDENCE_CORPUS_CHARS",
    "deliver_repair": "QD_DELIVER_REPAIR",
    "accountability": "QD_ACCOUNTABILITY",
    "c3p_enabled": "QD_C3P_ENABLED",
    "tool_fail_ban": "QD_TOOL_FAIL_BAN",
    "code_call_retry_max": "QD_CODE_CALL_RETRY_MAX",
    "output_length_max_retries": "QD_OUTPUT_LENGTH_MAX_RETRIES",
    "tail_async": "QD_TAIL_ASYNC",
    "tail_wait_s": "QD_TAIL_WAIT_S",
    "tail_exit_grace_s": "QD_TAIL_EXIT_GRACE_S",
    # budget
    "context_window": "QD_CONTEXT_WINDOW",
    "compaction_threshold": "QD_COMPACT_THRESHOLD",
    "compact_ratio": "QD_COMPACT_RATIO",
    "turn_compact": "QD_TURN_COMPACT",
    "turn_compact_ratio": "QD_TURN_COMPACT_RATIO",
    "turn_compact_threshold": "QD_TURN_COMPACT_THRESHOLD",
    "compact_keep_tool": "QD_COMPACT_KEEP_TOOL",
    "compact_tail_chars": "QD_COMPACT_TAIL_CHARS",
    "compact_anchor_bytes": "QD_COMPACT_ANCHOR_BYTES",
    "step_limit": "QD_STEP_LIMIT",
    "step_limit_explicit": "QD_STEP_LIMIT",
    "run_step_cap": "QD_RUN_STEP_CAP",
    "run_step_grace": "QD_RUN_STEP_GRACE",
    "step_scale": "QD_STEP_SCALE",
    "plan_rounds": "QD_PLAN_ROUNDS",
    "plan_reflow": "QD_PLAN_REFLOW",
    "tool_parallel_workers": "QD_TOOL_PARALLEL_WORKERS",
    "max_observation_chars": "QD_MAX_OBSERVATION_CHARS",
    "run_tool_call_budget": "AGENT_RUN_TOOL_CALL_BUDGET",
    "card_ctx_budget": "QD_CARD_CTX_BUDGET",
    "card_calls_budget": "QD_CARD_CALLS_BUDGET",
    "max_active_tools": "QD_MAX_ACTIVE_TOOLS",
    # observe
    "obs_dir": "QD_OBS_DIR",
    "obs_ledger_dir": "QD_OBS_LEDGER_DIR",
    "window_bytes": "QD_OBS_MAX_BYTES",
    "inline_max_bytes": "QD_OBS_INLINE_MAX_BYTES",
    "preview_bytes": "QD_OBS_PREVIEW_BYTES",
    "summary_key_bytes": "QD_OBS_SUMMARY_KEY_BYTES",
    "summary_bytes": "QD_OBS_SUMMARY_BYTES",
    "max_lines": "QD_OBS_MAX_LINES",
    "spill_bytes": "QD_OBS_MAX_SPILL_BYTES",
    "read_max_bytes": "QD_OBS_READ_MAX_BYTES",
    "read_default_bytes": "QD_ARTIFACT_READ_BYTES",
    "table_rows": "QD_OBS_TABLE_ROWS",
    "table_fields": "QD_OBS_TABLE_FIELDS",
    "table_str_max": "QD_OBS_TABLE_STR_MAX",
    "obs_min_free_mb": "QD_OBS_MIN_FREE_MB",
    "obs_retention_days": "QD_OBS_RETENTION_DAYS",
    "obs_spill_always": "QD_OBS_SPILL_ALWAYS",
    "obs_name_rand": "QD_OBS_NAME_RAND",
    "trace_max_bytes": "QD_OBS_TRACE_MAX_BYTES",
    "tool_directory": "QD_TOOL_DIRECTORY",
    "tool_directory_max": "QD_TOOL_DIRECTORY_MAX",
    "tool_directory_desc": "QD_TOOL_DIRECTORY_DESC",
    "step_debug": "QD_STEP_DEBUG",
    "ground_timing": "QD_GROUND_TIMING",
    "health_flush_sec": "QD_HEALTH_FLUSH_SEC",
}

_GROUPS = {
    "route": RouteConfig,
    "delivery": DeliveryConfig,
    "budget": BudgetConfig,
    "observe": ObserveConfig,
}


def _build_contract() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for g, cls in _GROUPS.items():
        inst = cls()
        for f in _dc_fields(cls):
            name = f.name
            val = getattr(inst, name)
            rows.append({
                "group": g,
                "field": name,
                "env": _ENV_BY_FIELD[name],
                "default": repr(val),
                "behavior": ("默认 %r；env 可覆盖" % (val,)),
                "diff": ("0/1 开关" if isinstance(val, bool) else "按 env 覆盖（类型同默认值）"),
            })
    return rows


CONTRACT: List[Dict[str, Any]] = _build_contract()


def dataclass_fields(group: str) -> List[str]:
    return [f.name for f in _dc_fields(_GROUPS[group])]


def contract_fields(group: str) -> List[str]:
    return [r["field"] for r in CONTRACT if r["group"] == group]


__all__ = [
    "RouteConfig", "DeliveryConfig", "BudgetConfig", "ObserveConfig",
    "CONTRACT", "dataclass_fields", "contract_fields",
    "AgentConfig", "DefaultAgentConfig", "MimocodeAgentConfig",
    "MIMOCODE_CORE_TOOL_NAMES", "env_str", "env_bool", "env_int", "env_float",
]
