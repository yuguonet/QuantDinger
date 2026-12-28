# -*- coding: utf-8 -*-
"""qd_run_state.py — QDAgent 运行态单一容器（P1-3 收口，2026-12-28）。

【为什么（缺陷分析 P1-3）】
旧实现把 run 级状态散落在 QDAgent 的 35 个 `self._qd_*` 属性上：
  · 生命周期规则不一致（多数 run 入口归零，`_qd_banned_tools`/`_qd_format_streak`
    因 W-04 跨回炉存活，靠注释记忆）；
  · 并行工具（ThreadPoolExecutor 8 workers）执行期间共享 dict/list/计数器无锁改写；
  · 下一轮 `run()` 的入口重置与后台 `_tail_executor` 收尾竞争同一实例（`_copy(host)`
    浅拷贝把可变容器共享给 tail）。

本模块把运行态收进一个显式对象：
  · `RunState`：字段集中 + 唯一锁（`lock`，RLock）+ 两个显式重置入口
    `reset_for_run()`（请求级）/ `reset_for_round()`（回炉轮级）；
  · `TailSnapshot`（frozen dataclass）：tail 收尾只读不可变快照
    （`RunState.snapshot_tail()` 在 spawn 时构造，深拷贝可变容器）。

【生命周期（唯一事实源）】
  · 会话级（永不随 run 清零）：`_qd_anchor_state`、`_qd_session_domains`；
  · 跨请求传递（run 末写、下轮读）：`_qd_prev_corpus`、`_qd_prev_user_query`；
  · plan_prerun 暂存（run 入口一次性转移后清空）：`_qd_pending_run_domains`、
    `_qd_inherit_evidence_pending`、`_qd_pending_last_query`；
  · 请求级（run 入口 `reset_for_run`）：其余全部（含 `_qd_banned_tools`/
    `_qd_format_streak` 跨回炉存活，只在请求入口清）；
  · 轮次级（`_run_inner` 开头 `reset_for_round`）：`_qd_run_ctx`、`_qd_deviation_count`、
    `_qd_task_mode`、`_qd_future_date_notified`、`_qd_step_wrapup_notified`、
    `_qd_uncovered`、`_qd_delivery_acc`、`_qd_continuation_used`、`_qd_plan_touched`、
    `_qd_tool_hints`。

QDAgent 通过动态 property 把这些名字映射到 `self._qd_state.<name>`（外部调用点与
测试 stub 的 `host._qd_*` 访问方式不变）；`_spawn_tail` 把 `tail_host._qd_state`
替换为 `TailSnapshot` ⇒ 后台写入会直接抛 FrozenInstanceError（纪律从注释变成强制）。
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

from .run_context import RunContext

#: QDAgent 运行态字段（全部以 `_qd_` 前缀命名，与 QDAgent property 同名映射）
FIELDS = (
    "_qd_anchor_state",
    "_qd_banned_tools",
    "_qd_cards_active",
    "_qd_cards_injected",
    "_qd_continuation_used",
    "_qd_delivery_acc",
    "_qd_deviation_count",
    "_qd_domain_mismatches",
    "_qd_force_replan",
    "_qd_format_streak",
    "_qd_future_date_notified",
    "_qd_inherit_evidence",
    "_qd_inherit_evidence_pending",
    "_qd_last_skill_fp",
    "_qd_output_char_limit",
    "_qd_pending_last_query",
    "_qd_pending_run_domains",
    "_qd_plan_touched",
    "_qd_prev_corpus",
    "_qd_prev_user_query",
    "_qd_round_no",
    "_qd_run_ctx",
    "_qd_run_domains",
    "_qd_run_key",
    "_qd_run_msg_anchor",
    "_qd_run_steps_total",
    "_qd_run_tokens",
    "_qd_run_tool_calls",
    "_qd_session_domains",
    "_qd_spiral_banned_skills",
    "_qd_step_limit_orig",
    "_qd_step_wrapup_notified",
    "_qd_task_mode",
    "_qd_tool_hints",
    "_qd_uncovered",
)


@dataclass(frozen=True)
class TailSnapshot:
    """tail 收尾只读快照（frozen；可变容器在构造时已复制）。"""
    _qd_anchor_state: Dict[str, Any]
    _qd_banned_tools: Dict[str, Any]
    _qd_cards_active: List[str]
    _qd_cards_injected: List[str]
    _qd_continuation_used: bool
    _qd_delivery_acc: Optional[Dict[str, Any]]
    _qd_deviation_count: Dict[str, Any]
    _qd_domain_mismatches: List[Any]
    _qd_force_replan: str
    _qd_format_streak: Dict[str, Any]
    _qd_future_date_notified: bool
    _qd_inherit_evidence: bool
    _qd_inherit_evidence_pending: bool
    _qd_last_skill_fp: str
    _qd_output_char_limit: int
    _qd_pending_last_query: str
    _qd_pending_run_domains: List[str]
    _qd_plan_touched: bool
    _qd_prev_corpus: str
    _qd_prev_user_query: str
    _qd_round_no: int
    _qd_run_ctx: Any
    _qd_run_domains: List[str]
    _qd_run_key: str
    _qd_run_msg_anchor: Any
    _qd_run_steps_total: int
    _qd_run_tokens: int
    _qd_run_tool_calls: int
    _qd_session_domains: List[str]
    _qd_spiral_banned_skills: Set[str]
    _qd_step_limit_orig: int
    _qd_step_wrapup_notified: bool
    _qd_task_mode: str
    _qd_tool_hints: Set[str]
    _qd_uncovered: Any


def _copy_val(v: Any) -> Any:
    """快照复制：容器深拷贝；RunContext 用新对象（__slots__ 无 __dict__）。"""
    if isinstance(v, RunContext):
        new = RunContext()
        for slot in RunContext.__slots__:
            try:
                setattr(new, slot, copy.deepcopy(getattr(v, slot)))
            except Exception:
                pass
        return new
    if isinstance(v, (dict, list, set)):
        try:
            return copy.deepcopy(v)
        except Exception:
            return copy.copy(v)
    return v


class RunState:
    """QDAgent 运行态容器（唯一锁 + 显式生命周期重置）。"""

    FIELDS = FIELDS

    def __init__(self) -> None:
        self.lock = threading.RLock()
        # 会话级（不随 run 清零）
        self._qd_anchor_state: Dict[str, Any] = {"files": {}, "pointers": [], "lines": []}
        self._qd_session_domains: List[str] = []
        # 跨请求传递
        self._qd_prev_corpus: str = ""
        self._qd_prev_user_query: str = ""
        # plan_prerun 暂存（run 入口转移后清空）
        self._qd_pending_run_domains: List[str] = []
        self._qd_inherit_evidence_pending: bool = False
        self._qd_pending_last_query: str = ""
        # 请求级
        self._qd_banned_tools: Dict[str, Any] = {}
        self._qd_cards_active: List[str] = []
        self._qd_cards_injected: List[str] = []
        self._qd_domain_mismatches: List[Any] = []
        self._qd_force_replan: str = ""
        self._qd_format_streak: Dict[str, Any] = {}
        self._qd_inherit_evidence: bool = False
        self._qd_last_skill_fp: str = ""
        self._qd_output_char_limit: int = 0
        self._qd_run_domains: List[str] = []
        self._qd_run_key: str = ""
        self._qd_run_msg_anchor: Any = None
        self._qd_run_steps_total: int = 0
        self._qd_run_tokens: int = 0
        self._qd_run_tool_calls: int = 0
        self._qd_spiral_banned_skills: Set[str] = set()
        self._qd_step_limit_orig: int = 0
        # 轮次级
        self._qd_continuation_used: bool = False
        self._qd_delivery_acc: Optional[Dict[str, Any]] = None
        self._qd_deviation_count: Dict[str, Any] = {}
        self._qd_future_date_notified: bool = False
        self._qd_plan_touched: bool = False
        self._qd_round_no: int = 0
        self._qd_run_ctx: Any = RunContext()
        self._qd_step_wrapup_notified: bool = False
        self._qd_task_mode: str = "数据"
        self._qd_tool_hints: Set[str] = set()
        self._qd_uncovered: Any = None

    # ── 显式重置（唯一入口）──────────────────────────────────────────────
    def reset_for_run(self, step_limit: int = 0) -> None:
        """请求级重置（`QDAgent.run()` 入口）。

        保留：会话级（anchor_state/session_domains）、跨请求（prev_corpus/prev_user_query）、
        plan_prerun 暂存（pending_*，由 run() 转移后清空）。
        2026-12-28 P1-3：`_qd_domain_mismatches` 改为按 run 清零（原构造期建后跨请求累计，
        导致 metrics 的 domain_mismatch 计数是会话累计值）。
        """
        with self.lock:
            self._qd_banned_tools = {}
            self._qd_cards_active = []
            self._qd_cards_injected = []
            self._qd_domain_mismatches = []
            self._qd_force_replan = ""
            self._qd_format_streak = {}
            self._qd_inherit_evidence = False
            self._qd_last_skill_fp = ""
            self._qd_output_char_limit = 0
            self._qd_run_domains = []
            self._qd_run_key = ""
            self._qd_run_msg_anchor = None
            self._qd_run_steps_total = 0
            self._qd_run_tokens = 0
            self._qd_run_tool_calls = 0
            self._qd_spiral_banned_skills = set()
            self._qd_step_limit_orig = int(step_limit or 0)
            self._qd_continuation_used = False
            self._qd_delivery_acc = None
            self._qd_deviation_count = {}
            self._qd_future_date_notified = False
            self._qd_plan_touched = False
            self._qd_round_no = 0
            self._qd_run_ctx = RunContext()
            self._qd_step_wrapup_notified = False
            self._qd_task_mode = "数据"
            self._qd_tool_hints = set()
            self._qd_uncovered = None

    def reset_for_round(self) -> None:
        """回炉轮级重置（`_run_inner` 开头）。

        不重置：`_qd_banned_tools` / `_qd_format_streak`（W-04：跨回炉存活）、
        成本计数器（按请求累计）、以及所有请求级/会话级字段。
        """
        with self.lock:
            self._qd_run_ctx = RunContext()
            self._qd_deviation_count = {}
            self._qd_task_mode = "数据"
            self._qd_future_date_notified = False
            self._qd_step_wrapup_notified = False
            self._qd_uncovered = None
            self._qd_delivery_acc = None
            self._qd_continuation_used = False
            self._qd_plan_touched = False
            self._qd_tool_hints = set()

    def snapshot_tail(self) -> TailSnapshot:
        """tail 收尾用不可变快照（spawn 时一次性取值，后台不得再读活宿主）。"""
        with self.lock:
            vals = {name: _copy_val(getattr(self, name)) for name in FIELDS}
        return TailSnapshot(**vals)
