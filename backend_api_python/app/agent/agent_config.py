# -*- coding: utf-8 -*-
"""agent_config.py — 框架四组 env 开关的统一配置面（P1-4 收敛，2026-12-28）。

【为什么（缺陷分析 P1-4）】全仓 300+ 个 `QD_*` 开关散落在各模块 `os.getenv`，
行为矩阵没有契约覆盖，且开关间有隐式耦合。本模块把**框架核心四组**开关收进
显式 dataclass（读取仍在调用时 `from_env()`，测试 monkeypatch env 立即生效）：

  · RouteConfig    域路由 / 实体解析 / web_ref
  · DeliveryConfig 交付前校验 / 自审 / 追责 / 收尾
  · BudgetConfig   上下文窗口 / 压缩 / 步数 / 并行度
  · ObserveConfig  观测落盘 / 工具目录 / 诊断开关

每个字段在 `CONTRACT` 里有一行「默认态行为 + 关闭/改值差异」，由
`tests/test_agent_config_contract_20261228.py` 强制覆盖（字段缺契约行即失败）。

【语义归一】
  · bool：未设/空串 → 默认值；`0/false/no/off` → False；其余 → True；
  · int/float：非法值回落默认（不抛错）；可选 min/max 钳位；
  · enum：非法值回落默认（如 `QD_WEB_REF` 默认 `off`）。
  · 与旧代码逐点语义差异：旧 `QD_DOMAIN_ROUTE_CHAT` 只认 `"0"`、旧
    `QD_TOOL_DIRECTORY` 只认 `"0"/"false"`；现在统一把 `no/off` 也视作关闭
    （更符合布尔开关直觉，已有测试只使用 0/1/false/off 取值）。

【边界】领域插件（`tools/finance/*`、`domain_packs/*`、`skills/*`、`cards/*` 的
`QD_SCR_*`/`QD_CARD_*` 等）的开关仍由各自 owner 读取——它们是域拔插点配置，
不进框架四组；本模块只收敛框架层开关。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from typing import Any, Dict, Optional, Tuple

from .paths import AGENT_ROOT

_DEFAULT_OBS_DIR = str(AGENT_ROOT / "tmp" / "tool_output")
_DEFAULT_LEDGER_DIR = str(AGENT_ROOT / "traces" / "tool_io")

_FALSE_VALS = ("0", "false", "no", "off")


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return bool(default)
    return str(raw).strip().lower() not in _FALSE_VALS


def env_int(name: str, default: int, *, min_value: Optional[int] = None,
            max_value: Optional[int] = None) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        val = int(default)
    else:
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError):
            val = int(default)
    if min_value is not None:
        val = max(int(min_value), val)
    if max_value is not None:
        val = min(int(max_value), val)
    return val


def env_float(name: str, default: float, *, min_value: Optional[float] = None,
              max_value: Optional[float] = None) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        val = float(default)
    else:
        try:
            val = float(str(raw).strip())
        except (TypeError, ValueError):
            val = float(default)
    if min_value is not None:
        val = max(float(min_value), val)
    if max_value is not None:
        val = min(float(max_value), val)
    return val


def env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return str(default)
    return str(raw).strip()


def env_enum(name: str, choices: Tuple[str, ...], default: str) -> str:
    v = env_str(name, default).lower()
    return v if v in choices else default


@dataclass(frozen=True)
class RouteConfig:
    """域路由 / 实体解析 / web_ref 组。"""
    domain_route: bool = True
    domain_route_llm: bool = True
    domain_route_pattern_first: bool = True
    domain_route_chat: bool = True
    resolver: bool = True
    resolver_clarify: bool = True
    web_ref: str = "off"
    web_ref_ttl: float = 600.0
    web_ref_count: int = 3
    web_ref_max_chars: int = 700

    @classmethod
    def from_env(cls) -> "RouteConfig":
        return cls(
            domain_route=env_bool("QD_DOMAIN_ROUTE", True),
            domain_route_llm=env_bool("QD_DOMAIN_ROUTE_LLM", True),
            domain_route_pattern_first=env_bool("QD_DOMAIN_ROUTE_PATTERN_FIRST", True),
            domain_route_chat=env_bool("QD_DOMAIN_ROUTE_CHAT", True),
            resolver=env_bool("QD_RESOLVER", True),
            resolver_clarify=env_bool("QD_RESOLVER_CLARIFY", True),
            web_ref=env_enum("QD_WEB_REF", ("off", "shadow", "active"), "off"),
            web_ref_ttl=env_float("QD_WEB_REF_TTL", 600.0),
            web_ref_count=env_int("QD_WEBREF_COUNT", 3, min_value=1),
            web_ref_max_chars=env_int("QD_WEBREF_MAX_CHARS", 700, min_value=1),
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
    # 2026-12-29：域插件工具只走代码通道（不下发直调 schema）。默认 on；
    # 0 = 回退旧分层（灰度回滚用）。标记源是 tools/<域>/__init__.py 的 TOOLS_VIA_CODE。
    code_only_tools: bool = True
    step_debug: bool = False
    ground_timing: bool = False
    health_flush_sec: float = 5.0

    @classmethod
    def from_env(cls) -> "ObserveConfig":
        try:
            from .runtime import budget as _b
            ob = _b.obs_budget()
        except Exception:
            ob = {}
        return cls(
            obs_dir=env_str("QD_OBS_DIR", _DEFAULT_OBS_DIR),
            obs_ledger_dir=env_str("QD_OBS_LEDGER_DIR", _DEFAULT_LEDGER_DIR),
            window_bytes=int(ob.get("window_bytes", 2048)),
            inline_max_bytes=int(ob.get("inline_max_bytes", 0)),
            preview_bytes=int(ob.get("preview_bytes", 1024)),
            summary_key_bytes=int(ob.get("summary_key_bytes", 96)),
            summary_bytes=int(ob.get("summary_bytes", 1024)),
            max_lines=int(ob.get("max_lines", 2000)),
            spill_bytes=int(ob.get("spill_bytes", 64 * 1024 * 1024)),
            read_max_bytes=int(ob.get("read_max_bytes", 8192)),
            read_default_bytes=int(ob.get("read_default_bytes", 8192)),
            table_rows=int(ob.get("table_rows", 8)),
            table_fields=int(ob.get("table_fields", 12)),
            table_str_max=int(ob.get("table_str_max", 40)),
            obs_min_free_mb=env_int("QD_OBS_MIN_FREE_MB", 100),
            obs_retention_days=env_int("QD_OBS_RETENTION_DAYS", 7),
            obs_spill_always=env_bool("QD_OBS_SPILL_ALWAYS", True),
            obs_name_rand=env_int("QD_OBS_NAME_RAND", 6),
            trace_max_bytes=env_int("QD_TRACE_MAX_BYTES", 20000000),
            tool_directory=env_bool("QD_TOOL_DIRECTORY", True),
            tool_directory_max=env_int("QD_TOOL_DIRECTORY_MAX", 80, min_value=0),
            tool_directory_desc=env_int("QD_TOOL_DIRECTORY_DESC", 200, min_value=1),
            code_only_tools=env_bool("QD_CODE_ONLY_TOOLS", True),
            step_debug=env_bool("QD_STEP_DEBUG", False),
            ground_timing=env_bool("QD_GROUND_TIMING", False),
            health_flush_sec=env_float("QD_HEALTH_FLUSH_SEC", 5.0, min_value=0.0),
        )


# ── 开关契约表（每行：env → 默认态行为 / 关闭或改值差异）──────────────────
# 由 tests/test_agent_config_contract_20261228.py 强制：四组字段必须逐项有行。
CONTRACT: Tuple[Dict[str, str], ...] = (
    # Route
    {"group": "route", "field": "domain_route", "env": "QD_DOMAIN_ROUTE",
     "default": "on", "behavior": "默认：路由 LLM 判域",
     "diff": "关：一律无域（source=off，路由短路）"},
    {"group": "route", "field": "domain_route_llm", "env": "QD_DOMAIN_ROUTE_LLM",
     "default": "on", "behavior": "默认：未命中正则时调路由 LLM",
     "diff": "关：只用卡片正则/词面兜底（离线测试）"},
    {"group": "route", "field": "domain_route_pattern_first",
     "env": "QD_DOMAIN_ROUTE_PATTERN_FIRST", "default": "on",
     "behavior": "默认：正则单域命中直接定域（省 LLM）",
     "diff": "关：回退 LLM 优先"},
    {"group": "route", "field": "domain_route_chat", "env": "QD_DOMAIN_ROUTE_CHAT",
     "default": "on", "behavior": "默认：空域走主链通用工具",
     "diff": "关：空域走通用报告（旧行为）"},
    {"group": "route", "field": "resolver", "env": "QD_RESOLVER",
     "default": "on", "behavior": "默认：实体解析启用",
     "diff": "关：解析整体关闭（排障）"},
    {"group": "route", "field": "resolver_clarify", "env": "QD_RESOLVER_CLARIFY",
     "default": "on", "behavior": "默认：歧义时反问澄清",
     "diff": "关：取首候选不反问"},
    {"group": "route", "field": "web_ref", "env": "QD_WEB_REF",
     "default": "off", "behavior": "默认 off（2026-12-24 用户裁定）",
     "diff": "shadow=只检索不注入；active=检索并注入"},
    {"group": "route", "field": "web_ref_ttl", "env": "QD_WEB_REF_TTL",
     "default": "600.0", "behavior": "默认：检索缓存 TTL 600s",
     "diff": "改值：缓存过期时间；非法回落 600"},
    {"group": "route", "field": "web_ref_count", "env": "QD_WEBREF_COUNT",
     "default": "3", "behavior": "默认：检索 3 条",
     "diff": "改值：检索条数（>=1）；非法回落 3"},
    {"group": "route", "field": "web_ref_max_chars", "env": "QD_WEBREF_MAX_CHARS",
     "default": "700", "behavior": "默认：参考正文截断 700 字符",
     "diff": "改值：截断字符（>=1）；非法回落 700"},
    # Delivery
    {"group": "delivery", "field": "evidence_review", "env": "QD_EVIDENCE_REVIEW",
     "default": "on", "behavior": "默认：交付前证据自审（+1 LLM）",
     "diff": "关：跳过自审"},
    {"group": "delivery", "field": "evidence_corpus_chars",
     "env": "QD_EVIDENCE_CORPUS_CHARS", "default": "6000",
     "behavior": "默认：证据摘要总预算 6000 字符",
     "diff": "改值：摘要预算；非法回落 6000"},
    {"group": "delivery", "field": "deliver_repair", "env": "QD_DELIVER_REPAIR",
     "default": "on", "behavior": "默认：校验命中先 1 轮定向修复",
     "diff": "关：直接贴拦截横幅"},
    {"group": "delivery", "field": "accountability", "env": "QD_ACCOUNTABILITY",
     "default": "on", "behavior": "默认：决策/claim 入库追责",
     "diff": "关：追责旁路不跑（主对话不变）"},
    {"group": "delivery", "field": "c3p_enabled", "env": "QD_C3P_ENABLED",
     "default": "on", "behavior": "默认：C3P 证据/对照旁路启用",
     "diff": "关：整段跳过"},
    {"group": "delivery", "field": "tool_fail_ban", "env": "QD_TOOL_FAIL_BAN",
     "default": "on", "behavior": "默认：工具失败 1 次即本轮禁用",
     "diff": "关：回退连败≥3 提示一次"},
     {"group": "delivery", "field": "code_call_retry_max",
      "env": "QD_CODE_CALL_RETRY_MAX", "default": "1",
      "behavior": "默认：code_call 失败后给 1 次修代码重跑机会，二败才熔断",
      "diff": "改值：可修复重试次数（>=0）；0 表示首次失败即熔断"},
    {"group": "delivery", "field": "output_length_max_retries",
     "env": "QD_OUTPUT_LENGTH_MAX_RETRIES", "default": "2",
     "behavior": "默认：超字数重写最多 2 次尝试",
     "diff": "改值：尝试次数（>=1）；非法回落 2"},
    {"group": "delivery", "field": "tail_async", "env": "QD_TAIL_ASYNC",
     "default": "on", "behavior": "默认：收尾后台线程（不阻塞返回）",
     "diff": "关：同步收尾"},
    {"group": "delivery", "field": "tail_wait_s", "env": "QD_TAIL_WAIT_S",
     "default": "300.0", "behavior": "默认：atexit 等收尾上限 300s",
     "diff": "改值：等待上限秒"},
    {"group": "delivery", "field": "tail_exit_grace_s",
     "env": "QD_TAIL_EXIT_GRACE_S", "default": "30.0",
     "behavior": "默认：退出点硬等上限 30s",
     "diff": "改值：硬等上限秒"},
    # Budget
    {"group": "budget", "field": "context_window", "env": "QD_CONTEXT_WINDOW",
     "default": "65536", "behavior": "默认：未声明窗口=LEGACY 65536",
     "diff": "声明>=64K：工作窗口=min(声明,262144)，预算按比例派生"},
    {"group": "budget", "field": "compaction_threshold",
     "env": "QD_COMPACT_THRESHOLD", "default": "auto(0.55·W)",
     "behavior": "默认：压缩阈值按比例 0.55·W（夹在 W-reserve 内）",
     "diff": "显式整数：直接作为压缩阈值"},
    {"group": "budget", "field": "compact_ratio", "env": "QD_COMPACT_RATIO",
     "default": "0.55", "behavior": "默认：压缩阈值比例 0.55",
     "diff": "改值：比例（0.10~0.95）"},
    {"group": "budget", "field": "turn_compact", "env": "QD_TURN_COMPACT",
     "default": "on", "behavior": "默认：轮界主动压缩启用",
     "diff": "关（0）：不触发轮界压缩"},
    {"group": "budget", "field": "turn_compact_ratio",
     "env": "QD_TURN_COMPACT_RATIO", "default": "0.40",
     "behavior": "默认：轮界压缩阈值比例 0.40",
     "diff": "改值：比例（0.05~0.95）"},
    {"group": "budget", "field": "turn_compact_threshold",
     "env": "QD_TURN_COMPACT_THRESHOLD", "default": "auto(0.40·W)",
     "behavior": "默认：轮界阈值按比例（不超过压缩阈值）",
     "diff": "显式整数：直接作为轮界阈值"},
    {"group": "budget", "field": "compact_keep_tool", "env": "QD_COMPACT_KEEP_TOOL",
     "default": "6", "behavior": "默认：压缩保留最近 6 条工具原文",
     "diff": "0：不保留（旧行为）"},
    {"group": "budget", "field": "compact_tail_chars",
     "env": "QD_COMPACT_TAIL_CHARS", "default": "8000",
     "behavior": "默认：保留快照字符预算 8000",
     "diff": "改值：快照预算（legacy 生效）"},
    {"group": "budget", "field": "compact_anchor_bytes",
     "env": "QD_COMPACT_ANCHOR_BYTES", "default": "2000",
     "behavior": "默认：压缩锚点块字节预算 2000",
     "diff": "改值：锚点预算（>=256）"},
    {"group": "budget", "field": "step_limit", "env": "QD_STEP_LIMIT",
     "default": "0", "behavior": "默认 0：不设单轮步数硬上限",
     "diff": ">0：单轮步数上限"},
    {"group": "budget", "field": "step_limit_explicit", "env": "QD_STEP_LIMIT",
     "default": "off", "behavior": "默认：QD_STEP_LIMIT 未显式设置（允许自适应放大）",
     "diff": "设置任意值（含 0）：显式指定，不再自适应放大"},
    {"group": "budget", "field": "run_step_cap", "env": "QD_RUN_STEP_CAP",
     "default": "0", "behavior": "默认 0：自动 step_limit+grace",
     "diff": ">0：整请求累计步数硬上限"},
    {"group": "budget", "field": "run_step_grace", "env": "QD_RUN_STEP_GRACE",
     "default": "3", "behavior": "默认：重试轮宽限 3 步",
     "diff": "改值：宽限步数"},
    {"group": "budget", "field": "step_scale", "env": "QD_STEP_SCALE",
     "default": "3", "behavior": "默认：未显式步数时按 3× 规划步数放大",
     "diff": "改值：放大系数"},
    {"group": "budget", "field": "plan_rounds", "env": "QD_PLAN_ROUNDS",
     "default": "3", "behavior": "默认：最多 3 轮回炉",
     "diff": "改值：回炉上限（<=0 视为 1）"},
    {"group": "budget", "field": "plan_reflow", "env": "QD_PLAN_REFLOW",
     "default": "on", "behavior": "默认：tool_context 注入 step_budget",
     "diff": "关：不注入步数预算"},
    {"group": "budget", "field": "tool_parallel_workers",
     "env": "QD_TOOL_PARALLEL_WORKERS", "default": "4",
     "behavior": "默认：同 step 工具并行 4 workers",
     "diff": "0/1：串行（排查限流）"},
    {"group": "budget", "field": "max_observation_chars",
     "env": "QD_MAX_OBSERVATION_CHARS", "default": "0",
     "behavior": "默认 0：关闭框架层字符截断（observe 唯一裁切点）",
     "diff": ">0：实验对照（双重截断风险）"},
    {"group": "budget", "field": "run_tool_call_budget",
     "env": "AGENT_RUN_TOOL_CALL_BUDGET", "default": "60",
     "behavior": "默认：单请求工具调用上限 60",
     "diff": "改值：工具调用硬闸"},
    {"group": "budget", "field": "card_ctx_budget", "env": "QD_CARD_CTX_BUDGET",
     "default": "4000", "behavior": "默认：单轮卡注入总 token 预算 4000",
     "diff": "改值：卡上下文预算"},
    {"group": "budget", "field": "card_calls_budget", "env": "QD_CARD_CALLS_BUDGET",
     "default": "4", "behavior": "默认：单轮卡 LLM 调用预算 4",
     "diff": "改值：卡调用预算"},
    {"group": "budget", "field": "max_active_tools", "env": "QD_MAX_ACTIVE_TOOLS",
     "default": "20", "behavior": "默认：按需工具同时激活上限 20",
     "diff": "改值：激活容量（超限按优先级栈淘汰）"},
    # Observe
    {"group": "observe", "field": "obs_dir", "env": "QD_OBS_DIR",
     "default": "app/agent/tmp/tool_output", "behavior": "默认：artifact 根在 agent tmp",
     "diff": "改值：artifact 根目录"},
    {"group": "observe", "field": "obs_ledger_dir", "env": "QD_OBS_LEDGER_DIR",
     "default": "app/agent/traces/tool_io", "behavior": "默认：台账目录在 traces/tool_io",
     "diff": "改值：台账目录"},
    {"group": "observe", "field": "window_bytes", "env": "QD_OBS_MAX_BYTES",
     "default": "2048", "behavior": "默认（LEGACY）：观测窗口 2KB",
     "diff": "改值：窗口字节（AUTO 模式由 W 派生）"},
    {"group": "observe", "field": "inline_max_bytes",
     "env": "QD_OBS_INLINE_MAX_BYTES", "default": "0",
     "behavior": "默认（LEGACY）0：不内联，走摘要+回读",
     "diff": ">0：小结果整份内联（AUTO 由 W 派生）"},
    {"group": "observe", "field": "preview_bytes", "env": "QD_OBS_PREVIEW_BYTES",
     "default": "1024", "behavior": "默认：原文预览 1KB",
     "diff": "改值：预览字节"},
    {"group": "observe", "field": "summary_key_bytes",
     "env": "QD_OBS_SUMMARY_KEY_BYTES", "default": "96",
     "behavior": "默认：摘要单键 96B", "diff": "改值：单键上限"},
    {"group": "observe", "field": "summary_bytes", "env": "QD_OBS_SUMMARY_BYTES",
     "default": "1024", "behavior": "默认（LEGACY）：摘要预算 1KB",
     "diff": "改值：摘要预算（AUTO 由 W 派生）"},
    {"group": "observe", "field": "max_lines", "env": "QD_OBS_MAX_LINES",
     "default": "2000", "behavior": "默认：文本观测 2000 行上限",
     "diff": "改值：行数上限"},
    {"group": "observe", "field": "spill_bytes", "env": "QD_OBS_MAX_SPILL_BYTES",
     "default": "67108864", "behavior": "默认：单产物落盘上限 64MB",
     "diff": "改值：落盘上限"},
    {"group": "observe", "field": "read_max_bytes", "env": "QD_OBS_READ_MAX_BYTES",
     "default": "8192", "behavior": "默认：read_artifact 硬上限 8KB",
     "diff": "改值：读取硬上限"},
    {"group": "observe", "field": "read_default_bytes",
     "env": "QD_ARTIFACT_READ_BYTES", "default": "8192",
     "behavior": "默认：read_artifact 默认窗口 8KB",
     "diff": "改值：默认读取窗口"},
    {"group": "observe", "field": "table_rows", "env": "QD_OBS_TABLE_ROWS",
     "default": "8", "behavior": "默认：通用表最多 8 行", "diff": "改值：表行数"},
    {"group": "observe", "field": "table_fields", "env": "QD_OBS_TABLE_FIELDS",
     "default": "12", "behavior": "默认：通用表最多 12 字段", "diff": "改值：字段数"},
    {"group": "observe", "field": "table_str_max", "env": "QD_OBS_TABLE_STR_MAX",
     "default": "40", "behavior": "默认：表格短字符串 40 字", "diff": "改值：字符串上限"},
    {"group": "observe", "field": "obs_min_free_mb", "env": "QD_OBS_MIN_FREE_MB",
     "default": "100", "behavior": "默认：磁盘水位守卫 100MB",
     "diff": "低于水位：降级纯窗口不落盘"},
    {"group": "observe", "field": "obs_retention_days",
     "env": "QD_OBS_RETENTION_DAYS", "default": "7",
     "behavior": "默认：观测产物保留 7 天", "diff": "改值：保留天数"},
    {"group": "observe", "field": "obs_spill_always",
     "env": "QD_OBS_SPILL_ALWAYS", "default": "on",
     "behavior": "默认：大结果总是落盘", "diff": "关：不主动落盘"},
    {"group": "observe", "field": "obs_name_rand", "env": "QD_OBS_NAME_RAND",
     "default": "6", "behavior": "默认：产物文件名随机后缀 6 位",
     "diff": "改值：随机位数"},
    {"group": "observe", "field": "trace_max_bytes", "env": "QD_TRACE_MAX_BYTES",
     "default": "20000000", "behavior": "默认：trace 文件上限 20MB",
     "diff": "改值：trace 截断上限"},
    {"group": "observe", "field": "tool_directory", "env": "QD_TOOL_DIRECTORY",
     "default": "on", "behavior": "默认：工具地图附按需层目录",
     "diff": "关：只留分组名单"},
    {"group": "observe", "field": "tool_directory_max",
     "env": "QD_TOOL_DIRECTORY_MAX", "default": "80",
     "behavior": "默认：目录最多 80 条", "diff": "0：不限条数"},
    {"group": "observe", "field": "tool_directory_desc",
     "env": "QD_TOOL_DIRECTORY_DESC", "default": "200",
     "behavior": "默认：目录描述 200 字", "diff": "改值：描述字数上限"},
    {"group": "observe", "field": "code_only_tools",
     "env": "QD_CODE_ONLY_TOOLS", "default": "on",
     "behavior": "默认：TOOLS_VIA_CODE 域工具不进直调面，只走 code_call",
     "diff": "0：回退旧分层（域工具照旧按需直调）"},
    {"group": "observe", "field": "step_debug", "env": "QD_STEP_DEBUG",
     "default": "off", "behavior": "默认：不打印每步调试",
     "diff": "on：stderr 打每步工具/观测摘要"},
    {"group": "observe", "field": "ground_timing", "env": "QD_GROUND_TIMING",
     "default": "off", "behavior": "默认：不记溯源分时埋点",
     "diff": "on：溯源各段打点"},
    {"group": "observe", "field": "health_flush_sec",
     "env": "QD_HEALTH_FLUSH_SEC", "default": "5.0",
     "behavior": "默认：health.json 落盘节流 5s", "diff": "改值：落盘间隔秒"},
)

_GROUP_CLASSES = {
    "route": RouteConfig,
    "delivery": DeliveryConfig,
    "budget": BudgetConfig,
    "observe": ObserveConfig,
}


def contract_fields(group: str) -> Tuple[str, ...]:
    """某组的契约字段（按 CONTRACT 顺序）。"""
    return tuple(r["field"] for r in CONTRACT if r["group"] == group)


def dataclass_fields(group: str) -> Tuple[str, ...]:
    return tuple(f.name for f in fields(_GROUP_CLASSES[group]))


def config_for(group: str):
    return _GROUP_CLASSES[group].from_env()
