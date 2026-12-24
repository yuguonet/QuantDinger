# -*- coding: utf-8 -*-
"""QDAgent —— QuantDinger × mimoagent 执行核（run 生命周期主干）。

设计定调（2026-09-30 用户拍板）：
  **mimo 原版为主、增强为辅，不做强行嫁接。**
  - Agent 循环 / 工具调度 / 并行 / 上下文 / 容错 / 轨迹 → mimoagent DefaultAgent 原版
  - 规划 → mimo 原版方式（模型在循环内自规划，system template 承载纪律），
    不引入外部 Planner/phases/StateGraph——在原版基础上增强的是"金融域纪律"
    （数字溯源、交易确认、输出格式），不是替换它的规划机制
  - 保留：tools/（FnToolAdapter 零改动挂载）、skills/、三个闭环
    ① skill 酿造（chain/，与执行核解耦）② 数字溯源+审计（qd_grounding 门
    + audit/trace_adapter.py）③ 交易人工确认（qd_guards + 函数内 confirm 硬闸）

╔══ 2026-10-13 P3 拆分：本文件只留 **run 主干** ══════════════════════════╗
║ 原先 1486 行 / 41 方法是注册+预选+安全+循环+账本+收尾+轨迹七件事的补丁堆叠 ║
║ 现场。职责已按下面这张表拆到 `qd_*.py`，本文件只剩循环骨架与编排：      ║
║                                                                        ║
║   qd_hooks.py      会话钩子表（线程局部绑定）                           ║
║   qd_config.py     QDAgentConfig + 上下文窗口/压缩阈值单一口径           ║
║   qd_guards.py     交易确认闸 + 危险面守卫（action interceptor）        ║
║   qd_budgeting.py  成本记账 + 硬熔断                                    ║
║   qd_plan.py  工具预选（点名 + lint + 域兜底）                     ║
║   qd_tool_face.py  工具注册 / 分层 / 激活 / 预热 / 地图                 ║
║   qd_aftercare.py  收尾旁路（轨迹 / 追责 / C3P / 案例记忆）              ║
║   qd_grounding.py  数字溯源门                                          ║
║                                                                        ║
║ ★ 组装方式是 **显式服务组合**：QDAgent 只继承 MimocodeAgent，持有六个   ║
║   Service。通知走统一 HookRegistry；工具核心工厂与 grounding 重写执行器  ║
║   显式注入；Guard 保持 action interceptor。运行状态仍只存 QDAgent。      ║
║   组合 owner / 核心工厂注入由 test_v6_qd_agent_split.py 守护。          ║
║                                                                        ║
║ ★ 本文件对外 re-export 的名字（`qd_service` 从这里转给 `message_queue`） ║
║   不能动：QDAgent / QDAgentConfig / hooks 四件套 / _QD_COMPACT_NOTES。   ║
╚════════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations
from .tools._provider import _SKILL_DISPATCH_TOOL

import hashlib
import json
import sys
import logging
import os
import re
import time as _time
from typing import Any, Callable, Optional

# ⚠ 本模块**没有**沿用项目 `from log import logger` 的写法：cli 直跑与单元测试两种
# 入口下 `log` 不一定在 sys.path，一旦缺失就是 NameError（ 实测：新增的
# 上下文窗口校验分支在 smoke test 7 里以 NameError("name 'logger' is not defined")
# 静默炸掉，而该分支本该是 fail-open 的）。标准 logging 在任何入口都成立。
logger = logging.getLogger(__name__)

from . import mimo_boot

from .kernel.agent import MimocodeAgent
from .kernel.errors import FormatError, TerminatingException
from .kernel.hook import HookExecutionError
from .kernel.tool import ToolOutput
from .audit.trace_adapter import TraceAdapter
# 工具面快照（T1/T2 埋点）：纯计算函数，写 trace 仍走 trace.emit
from .trace_collector import tool_face_snapshot

# 职责模块（详见文件头拆分表）
from .qd_config import (QDAgentConfig, CORE_TOOL_DOMAINS, _QD_COMPACT_NOTES,
                        _compaction_threshold, compute_run_step_cap,
                        is_transient_control, is_budget_wrapup,
                        control_message, M_PLAN_EXEC,
                        _safe_env_int, _safe_env_float)
from .run_context import RunContext
from .breakers import breaker_env as _breaker_env
from .breakers.no_progress import check as _no_progress_check
from .breakers.tool_fail import precheck as _tf_precheck
from .breakers.tool_fail import on_failure as _tf_on_failure
from .breakers.bash_spiral import check as _bash_spiral_check
from .breakers.swap_spiral import check as _swap_spiral_check
from .breakers.spiral_replan import check as _spiral_replan_check
from .breakers.fabricated_entity import check as _fe_check
from .breakers.fabricated_entity import user_codes_of as _fe_user_codes
from .breakers.format_error import build_correction as _fe_build_correction
from .breakers.format_error import should_ban as _fe_should_ban
from .breakers.methodology_gate import check as _mg_check
from .breakers.skill_deviation import check as _sd_check
from .qd_hooks import _ProbeInterrupt, _UserInterruptError, _hooks_now, bind_run_session, bind_run_id, register_run_hooks, unregister_run_hooks
from .chain.run_status import RunStatus as _RunStatus  # P1-2 状态字面量单源
from .qd_tool_face import warmup_tool_face, ToolFaceService
from .qd_plan import PlanService
from .qd_guards import GuardService
from .qd_budgeting import BudgetService, register_budget_hooks
from .qd_aftercare import AftercareService, _strip_prefetch, register_aftercare_hooks
from .qd_grounding import GroundingService, _label_hold


# 注入类 effect（inject_context / rewrite）的「是否真正应用」取决于调用方是否
# 消费 `_card_apply` 的返回串：pre_plan/pre_action/post_action/on_replan/
# pre_deliver 都会把它并入上下文或交付文本；post_deliver/on_trace 的返回值被
# 丢弃 ⇒ 不能记 injected（否则注入率虚高，P3 2026-12-20）。
_INJECT_CONSUMED_HOOKS = frozenset({
    "pre_plan", "pre_action", "post_action", "on_replan", "pre_deliver",
})

def _purge_transient_control(messages: list) -> int:
    """从会话消息里清除**上一轮遗留**的瞬态控制消息（防跨轮污染，2026-10-14）。

    会话复用同一 QDAgent，mimo 会把每条控制指令 / 兜底文案
    （`add_message('user', ...)`）永久留在 `self.messages`，让**下一轮**的模型把
    "已停止继续探索 / 不要再展开新的取数" 当成对本轮的约束 —— 实测「分析002866」
    因此零工具调用、全字段「未获取」（见 qd_config.TRANSIENT_CONTROL_MARKERS）。

    本函数在每轮 run 开头、本轮 task 尚未入队时调用：只删**内容命中瞬态指纹**的
    user/assistant 消息，不动真正的对话；返回删除条数（供测试与埋点）。
    """
    before = len(messages)
    messages[:] = [
        m for m in messages
        if m.get("role") not in ("user", "assistant")
        or not is_transient_control(m.get("content"))
    ]
    return before - len(messages)

# 成本熔断后的一次性收尾 prompt。
# ★ 必须**以预算提示前缀开头**：它会被当作 user 消息追加进 self.messages，
#   下一轮开头由 `_purge_transient_control` 清掉（否则残留污染下一轮）。
# 搜索 `_budget_summary_turn` 可定位消费点。
#  外置 prompts/wrapup.yaml（与 budget 路径合二为一减少冗余）；
#   前缀「（本轮已触及成本上限」不可删。
from .prompts import load_prompt_doc as _load_prompt_doc
_WRAPUP_PROMPTS = _load_prompt_doc("wrapup")
_WRAPUP_SUMMARY_PROMPT = _WRAPUP_PROMPTS["summary"]
_WRAPUP_STEP_SUMMARY_PROMPT = _WRAPUP_PROMPTS["step_summary"]
_WRAPUP_LENGTH_PROMPT = _WRAPUP_PROMPTS["length_summary"]

# 结构化闭合核对
# 【为什么】框架此前唯一的收尾校验是 grounding（数字溯源）——散文式回答
#   （不含可溯源数字）可以直接通过。plan 层产出的 deliverables 是结构化
#   技能 deliverables 是结构化交付要求，但从未被消费。核对做成：最终文本对 deliverables 逐条做词面
#   覆盖判定，未覆盖即续跑。判定是抽象的（通用词表+标识串），领域词零硬编码。
_DELIVERY_CHECK_PROMPT = (
    "（交付核对）你的上一轮回答未覆盖技能中的以下交付要求：{items}。"
    "请补交付后收尾；环境描述只是铺垫，不构成任务完成。"
)

# 日期编造检测（2026-12-11 事故）：弱模型在「资金流曲线」类交付里拼出含未来
# 日期的表格（今天 12-11 却出现 12-12~12-16，工具不可能给出未来数据）。只查
# **MM-DD 短日期**（编造的日线序列表用此格式；解禁日历等合法未来信息一律用
# YYYY-MM-DD 全日期，不受影响）。月份/日期超范围的（版本号/区间）不算日期。
_FUTURE_MMDD_RE = re.compile(r"(?<![\d\-+/.])(\d{1,2})-(\d{1,2})(?![\d])")


def _future_mmdd_in(text: str, today) -> list:
    """最终文本里晚于今天的 **MM-DD 短日期**（编造检测，fail-open 空表）。

    Args:
        text: 最终交付文本
        today: datetime.date（或 None → 不判，返回空）

    Returns:
        晚于今天的 MM-DD 单元格列表（去重，保持出现顺序）
    """
    if not text or today is None:
        return []
    out: list = []
    for m in _FUTURE_MMDD_RE.finditer(str(text)):
        try:
            mo, d = int(m.group(1)), int(m.group(2))
        except ValueError:
            continue
        if 1 <= mo <= 12 and 1 <= d <= 31 and (mo, d) > (today.month, today.day):
            cell = m.group(0)
            if cell not in out:
                out.append(cell)
    return out


def _last_assistant_text(messages: list) -> str:
    """最后一条 assistant 消息的纯文本（content 兼容 str / list-of-parts）。"""
    for m in reversed(messages):
        if m.get("role") == "assistant":
            c = m.get("content")
            if isinstance(c, list):
                parts = []
                for piece in c:
                    if isinstance(piece, dict):
                        parts.append(piece.get("text") or piece.get("content") or "")
                    else:
                        parts.append(str(piece))
                return "".join(parts)
            return c or ""
    return ""


# 逐条交付判定（评审切片  收尾，署名：Loomy agent）：判据
# 迁至 utils/delivery_coverage（纯函数零重依赖，可在无 mimoagent 环境单测；
# qd_agent 顶层 import 太重，纯函数放这里才能测）。迁出时判据**逐字不变**，
# 改判据语义请同时改 tests/test_delivery_coverage.py。
from .utils.delivery_coverage import (  # noqa: F401  _uncovered_deliverables 为兼容 re-export（step() 现走 delivery_verdicts 明细）
    _uncovered_deliverables, delivery_verdicts)
from .utils.output_contract import COMPACT_HOLD_LABEL, answer_char_limit


def _tool_fail_ban_enabled() -> bool:
    """工具失败熔断开关（2026-12-05 用户拍板：默认严格，1 次失败本轮禁用）。

    `QD_TOOL_FAIL_BAN=0` 回退旧行为（连败 ≥3 次提示一次）。
    """
    return str(os.getenv("QD_TOOL_FAIL_BAN", "1")).strip().lower() not in ("0", "false", "off")


def _plan_rounds_cap() -> int:
    """plan 轮次上限（默认 3；QD_PLAN_ROUNDS 可调；<=0 视为 1）。"""
    try:
        return max(1, int((os.getenv("QD_PLAN_ROUNDS") or "3").strip()))
    except ValueError:
        return 3


class QDAgent(MimocodeAgent):
    """QuantDinger 执行核：唯一继承 MimocodeAgent，六个能力由服务显式组合。

    通知走统一 HookRegistry；同步决策、工具构造与 grounding 重写执行器显式传参。
    服务只持有宿主引用，运行状态仍在本实例；公开 facade 保持稳定，不暴露服务装配细节。
    """

    def __init__(self, model, env, *, config_class: Callable = QDAgentConfig,
                 config=None, **kwargs):
        # Phase A：能力卡在 super().__init__ 之前装载——system 组装
        # （qd_config._load_system_template）要拿 prompt 卡的 active 文本。
        from .cards.runtime import get_runtime, load_cards
        self._tool_face = ToolFaceService(self)
        self._plan = PlanService(self)
        self._guards = GuardService(self)
        self._qd_budget = BudgetService(self)
        self._aftercare = AftercareService(self)
        self._grounding = GroundingService(self)
        register_budget_hooks(get_runtime())
        register_aftercare_hooks(get_runtime())
        try:
            load_cards()
        except Exception as _e:
            logger.warning("[card] 启动装载失败(fail-open): %s", _e)
        self._card_ctx: dict = {}
        super().__init__(model, env, config_class=config_class, **kwargs)
        # config 实例透传：上游只接受 config_class(**kwargs)，
        # 调用方拼好的实例无法直接传入 ⇒ 构造后
        # 覆盖。MimocodeAgent.__init__ 已按**默认** config 建了 antihack/semaphore，
        # 这里按新 config 重建，并摘掉拦截器列表里的旧 antihack 实例。
        if config is not None:
            self.config = config
            try:
                from .kernel.antihack import AntiHackGuard
                old = getattr(self, "antihack", None)
                if old is not None:
                    try:
                        self._action_interceptors.remove(old)
                    except ValueError:
                        pass
                self.antihack = AntiHackGuard(self.config.antihack)
                self.add_action_interceptor(self.antihack)
                import threading as _threading
                self.actor_semaphore = _threading.Semaphore(
                    max(1, int(self.config.actor_max_concurrency)))
            except Exception as e:
                logger.warning("[config] 实例覆盖后重建 antihack/semaphore 失败(fail-open): %s", e)
        self.interrupt_switch = False  # 旧 interrupt_switch 语义兼容（message_queue 探针读取）
        # 成本累计量
        # 按「请求」计：_run_inner 开头归零，重试轮**不**归零（见 _account_budget）。
        # ⚠️ 命名红线：`_run_tool_calls` **不能用** ——
        # mimoagent `DefaultAgent._run_tool_calls(tool_calls)` 是**方法**
        # （default.py:245；mimocode_agent.py:161 调用它）。这里若设成 int，
        # 实例属性会覆盖祖先方法 ⇒ 模型第一次调任何工具即
        # `TypeError: 'int' object is not callable`，整轮崩溃。
        # ⇒ 本项目自加的实例属性一律 `qd_` 前缀，与框架命名空间隔离。
        self._qd_run_tokens = 0
        self._qd_run_steps_total = 0
        self._qd_run_tool_calls = 0
        # 工具失败熔断（严格，1 次失败本轮禁用）：
        # name → 失败摘要。每 run 重置。
        self._qd_banned_tools: dict = {}
        self.trace = TraceAdapter(self.config.trace_dir or None) if self.config.trace_enabled else None
        # 工具分层台账（在 registry 建好后立刻快照）
        # _defs_by_name：全量定义（按需激活时从此取）；_core_names：每轮必下发；
        # _activated：按需层已激活工具（F24 按来源优先级栈淘汰，见 qd_tool_face）
        self._defs_by_name: dict = {}
        self._all_defs: list = []
        self._core_names: list = []
        self._activated: list = []
        self.last_plan_report: dict = {}
        # 压缩阈值兜底：dataclass default_factory 已算好，仅在显式传 None 时补。
        if not getattr(self.config, "compaction_threshold_tokens", None):
            self.config.compaction_threshold_tokens = _compaction_threshold()
        # 累计步数上限兜底：显式 cap 优先；否则 step_limit>0
        # 才推成 step_limit+grace；step_limit=0（默认）⇒ 保持 0（不限制）——
        # 不要用固定 3 步上限凑数；推导见 qd_config.compute_run_step_cap。
        if not getattr(self.config, "run_step_cap", 0):
            self.config.run_step_cap = compute_run_step_cap(
                getattr(self.config, "step_limit", 0),
                getattr(self.config, "run_step_grace", 3), 0)
        self._tool_face._sync_tool_tiers()
        if self.config.trading_confirm:
            self.add_action_interceptor(self._guards._trading_confirm_guard)
        if self.config.danger_guard:
            self.add_action_interceptor(self._guards._danger_guard)
        # bash 文件操作拦截器：MiMo-Code bash 描述已写"DO NOT use for file
        # operations"，但模型仍用 cat/grep/find 读文件——描述是建议，
        # 拦截器是强制。命中文件操作模式 ⇒ 返回错误指引专用工具。
        self.add_action_interceptor(self._bash_fileop_guard)
        # write 参数容错（2026-12-07）：模型偶尔把 content 传成 list（实测
        # "content must be of type string, got list"）——强制拍平为 string。
        self.add_action_interceptor(self._write_param_fix)
        # run_skill 参数容错（2026-12-09）：模型把 arguments 传成 dict（实测 "must be
        # of type string, got dict" → 连续参数熔断烧步），强制 json 序列化为 string。
        self.add_action_interceptor(self._skill_args_param_fix)

    def _build_tool_registry(self):
        """覆写内核构造点；核心工厂显式注入工具面服务。"""
        return self._tool_face._build_tool_registry(super()._build_tool_registry)

    def get_model_query_kwargs(self, *, no_tools: bool = False) -> dict:
        return self._tool_face.get_model_query_kwargs(no_tools=no_tools)

    def activate_tools(self, names, *, source: str = "named") -> dict:
        return self._tool_face.activate_tools(names, source=source)

    def active_tool_names(self) -> list:
        return self._tool_face.active_tool_names()

    def plan_prerun(self, task: str | dict) -> dict:
        return self._plan.plan_prerun(task)

    def supplement_skill_declared(self, skill_name: str, extra_selected=None) -> list:
        return self._plan.supplement_skill_declared(skill_name, extra_selected)

    @property
    def _plan_prerun(self) -> bool:
        return self._plan._plan_prerun

    @_plan_prerun.setter
    def _plan_prerun(self, value: bool) -> None:
        self._plan._plan_prerun = value

    def wait_tail(self, timeout: Optional[float] = None) -> bool:
        """等待本轮后台收尾；公开入口，具体调度归 AftercareService。"""
        return self._aftercare.wait_tail(timeout)

    _BASH_FILEOP_CMDS = frozenset({"cat", "grep", "find", "head", "tail",
                                    "sed", "awk", "less", "more"})
    _BASH_HEAD_RE = re.compile(
        r"^\s*(?P<cmd>" + "|".join(sorted(_BASH_FILEOP_CMDS | {"echo"}))
        + r")\b(?P<rest>.*)$",
        re.DOTALL)
    _BASH_TOKEN_RE = re.compile(r"\"[^\"]*\"|'[^']*'|\S+")
    _BASH_EXCLUDE = ("/dev/", "/proc/", "tmp/tool_output/", "tmp/skill_output/")

    def _bash_fileop_guard(self, action: dict) -> Optional[dict]:
        if action.get("tool") != "bash":
            return None
        cmd = str((action.get("params") or {}).get("command") or "")
        if not cmd:
            return None
        for seg in re.split(r"&&|\|\||;|\n", cmd):
            head = seg.split("|", 1)[0]
            m = self._BASH_HEAD_RE.match(head)
            if not m:
                continue
            name = m.group("cmd")
            rest = m.group("rest")
            if name == "echo":
                target = self._bash_echo_write_target(rest)
                if target and not self._bash_path_excluded(target):
                    return self._bash_fileop_deny(name, target, write=True)
                continue
            operand = self._bash_first_operand(rest)
            if operand and not self._bash_path_excluded(operand):
                return self._bash_fileop_deny(name, operand, write=False)
        return None

    def _bash_first_operand(self, rest: str) -> str:
        """第一个非选项、非纯数实参（去引号）；无实参返回 ""。"""
        for tok in self._BASH_TOKEN_RE.findall(rest):
            t = tok.strip()
            if not t or t.startswith("-"):
                continue
            if re.fullmatch(r"[-+]?\d+(\.\d+)?", t):
                continue
            if re.fullmatch(r"[<>]+", t):
                continue
            return t.strip("\"'")
        return ""

    def _bash_echo_write_target(self, rest: str) -> str:
        cleaned = re.sub(r"\$\(\(.*?\)\)", "", rest)
        toks = self._BASH_TOKEN_RE.findall(cleaned)
        for i, tok in enumerate(toks):
            if tok.startswith(("'", '"')):
                continue
            m = re.search(r"(?<!\\)(?:\d)?>>?", tok)
            if not m:
                continue
            tail = tok[m.end():]
            if tail.startswith("&"):
                continue
            if tail:
                return tail.strip("\"'")
            if i + 1 < len(toks):
                nxt = toks[i + 1]
                if not nxt.startswith("&"):
                    return nxt.strip("\"'")
        return ""

    def _bash_path_excluded(self, path: str) -> bool:
        """放行面：系统路径（前缀）+ runner/技能产物目录（子串，绝对相对皆可）。"""
        p = path.replace("\\", "/")
        if p.startswith("/dev/") or p.startswith("/proc/"):
            return True
        return any(x in p for x in self._BASH_EXCLUDE[2:])

    def _bash_fileop_deny(self, cmd: str, operand: str, write: bool) -> dict:
        hint = ("写文件用 `write` 工具。" if write else
                "读文件用 `read` 工具，搜内容用 `grep` 工具，"
                "找文件用 `glob` 工具。")
        # ⚠ 必须走 ToolOutput 契约（`output` 键）：DefaultAgent._format_observation
        # 只渲染 output ⇒ 此前返回裸 `{"error": ...}` 时模型看到的是**空**工具结果
        # （被拦了却不知道原因、也不知道该换哪个工具，直接重试同一 call）。
        # 2026-12-17 实测（smoke test_6）修正。
        return ToolOutput(
            output=(f"Error: bash 不应用于文件操作（{cmd} {operand[:40]}）。"
                    f"{hint}bash 仅用于终端操作"
                    "（git/npm/python 脚本/runner 批调用）。"),
            success=False,
            metadata={"tool": "bash", "intercepted": "bash_fileop_guard",
                      "retriable": False},
        ).to_dict()


    # ── write 参数容错（2026-12-07）──────────────────────────────────────
    # 模型偶尔把 content 传成 list（实测 "content must be of type string,
    # got list"）——强制拍平为 string，不让参数序列化错误浪费一轮。
    def _write_param_fix(self, action: dict) -> Optional[dict]:
        if action.get("tool") != "write":
            return None
        params = action.get("params") or {}
        content = params.get("content")
        if isinstance(content, (list, tuple)):
            params["content"] = "\n".join(str(x) for x in content)
            action["params"] = params
        return None

    # ── run_skill 参数容错（2026-12-09）──────────────────────────────────
    # run_skill 签名是 arguments: str（子进程实参）；模型常直接传 dict（实测
    # "parameter 'arguments' must be of type string, got dict" → 参数熔断连发、
    # 烧 3 步）。dict/list ⇒ json.dumps 成 string，省掉空转。
    def _skill_args_param_fix(self, action: dict) -> Optional[dict]:
        if action.get("tool") != _SKILL_DISPATCH_TOOL:
            return None
        params = action.get("params") or {}
        a = params.get("arguments")
        if isinstance(a, (dict, list)):
            params["arguments"] = json.dumps(a, ensure_ascii=False)
            action["params"] = params
        return None

    # ---- Phase A capability cards (host hook bus) ---------------------
    def _run_domains(self) -> list:
        """本轮域集合（K4 卡片按域装配；空 = 域未知 ⇒ 通用卡照跑）。

        【2026-12-20 修正】原来只认 `_qd_task_spec`：spec 每 run 清空且 plan 之后
        才有值 ⇒ `pre_plan`（plan 之前）恒拿不到域（首轮空列表；会话复用则把
        **上一轮** spec.domain 混进来）。现在：
          1. `_qd_run_domains` = 本 run 的路由域事实（run() 重置；plan_prerun 写入，
             pre_plan 即可用）；
          2. spec 存在时再补 plan 自声明域（spec 仍以本轮为准，已不再跨 run 残留）。
        """
        out = [str(d).strip() for d in (getattr(self, "_qd_run_domains", None) or [])
               if str(d).strip()]
        spec = getattr(self, "_qd_task_spec", None)
        if isinstance(spec, dict):
            rep = getattr(self, "last_plan_report", None) or {}
            doms = rep.get("domains")
            if isinstance(doms, (list, tuple)):
                for d in doms:
                    d = str(d).strip()
                    if d and d not in out:
                        out.append(d)
            d0 = str(spec.get("domain") or "").strip()
            if d0 and d0 not in out:
                out.insert(0, d0)
        return out

    def _run_scoped_messages(self) -> list:
        """本轮消息窗口：run 起始锚点**之后**的消息（证据门唯一读取面的来源）。

        锚点匹配用**对象身份**（`is`）而非内容相等：重复提问时同内容消息不会被
        误当锚点。锚点被 `_purge_transient_control` 删掉（极罕见）⇒ 回落全历史；
        fail-open 方向是"多给证据"，不因窗口计算失败而误拦交付。
        """
        msgs = getattr(self, "messages", None) or []
        anchor = getattr(self, "_qd_run_msg_anchor", None)
        if anchor is None:
            return msgs
        for i, m in enumerate(msgs):
            if m is anchor:
                return msgs[i + 1:]
        return msgs

    def _delivery_check_enabled(self) -> bool:
        """交付词面核对是否适用（域卡片 `policy.delivery_check`，默认适用）。

        代码审查的交付是自由文本清单，词面比对天然误判（实测交付物写
        "严重等级"、表头写"等级" ⇒ 判未覆盖 ⇒ 回炉重读全文）。代码域在
        `domain_profiles/code.py` 声明 False：只记录，不驱动续跑/回炉。
        """
        spec = getattr(self, "_qd_task_spec", None) or {}
        doms = spec.get("domains")
        if not isinstance(doms, (list, tuple)) or not doms:
            _d = str(spec.get("domain") or "").strip()
            doms = [_d] if _d else []
        if not doms:
            return True
        try:
            from .domain_profiles import load_profile
            # 多域：任一域要求核对就核对——code+finance 不能因主域是 code 就整体跳过；
            # 反之 code-only 仍跳过（代码交付词面比对天然误判）。
            return any(bool(load_profile(str(d)).policy.get("delivery_check", True))
                       for d in doms if str(d).strip())
        except Exception:  # noqa: BLE001 —— 卡片不可用按旧行为
            return True

    def _card_emit(self, hook: str, **ctx):
        """调用统一能力总线；卡片异常 fail-open，原生订阅异常原样上抛。"""
        try:
            from .cards.runtime import get_runtime
            from .qd_hooks import current_run_id
            rt = get_runtime()
            rid = str(ctx.get("run_id") or current_run_id() or "")
            if rid and getattr(self, "_card_turn_started", "") != rid:
                rt.begin_turn(rid)
                self._card_turn_started = rid
            ctx.setdefault("run_id", rid)
            ctx.setdefault("agent", self)
            ctx.setdefault("trace", self.trace)
            ctx.setdefault("step", getattr(self, "_steps_taken", 0))
            ctx.setdefault("step_limit", int(getattr(self.config, "step_limit", 0) or 0))
            ctx.setdefault("domains", self._run_domains())   # K4：卡片按域装配
            return rt.emit(hook, ctx)
        except HookExecutionError as e:
            # 原生能力是主链，不是可降级卡片；尤其 LimitsExceeded 必须原样进入 run 的终止语义。
            raise e.error.with_traceback(e.error.__traceback__)
        except Exception as e:
            logger.debug("[card] emit %s 失败(fail-open): %s", hook, e)
            return []

    def _card_metric(self, payload: Any, card) -> None:
        try:
            data = dict(payload or {}) if isinstance(payload, dict) else {"value": payload}
            data.setdefault("card_id", getattr(card, "id", ""))
            data.setdefault("card_version", getattr(card, "version", 1))
            data.setdefault("ts", _time.strftime("%Y-%m-%dT%H:%M:%S"))
            if self.trace is not None:
                try:
                    self.trace.emit("card_metric", **data)
                except Exception:
                    pass
            try:
                from pathlib import Path
                from .utils.jsonl_io import append_jsonl
                p = Path(__file__).resolve().parent / "tmp" / "card_metrics.jsonl"
                append_jsonl(p, [data])
            except Exception:
                pass
        except Exception:
            pass

    def _card_apply(self, emissions, phase: str = ""):
        """应用 active 卡的 Effect；shadow 只落 card_shadow 观测。

        §16 A 口径（2026-12-20 校正）：
          · cards_active   = 本轮**以 active 身份执行过**的卡（并集，含 post_deliver）；
          · cards_injected = 效果**真正应用**的卡——advise 进 messages，或
            inject_context/rewrite 被调用方消费（`_INJECT_CONSUMED_HOOKS`）。
        两者都按 run 并集累计，供 run_finish/aftercare 的对照基线读取。
        """
        block = None
        injects = []
        _active, _injected = set(), set()
        # 注入是否被消费：post_deliver/on_trace 的返回串无人接收（run() 忽略
        # 返回值），这些 hook 的 inject 不算「已注入」。
        _inject_consumed = phase in _INJECT_CONSUMED_HOOKS
        for em in emissions or []:
            card = getattr(em, "card", None)
            status = getattr(em, "status", "")
            effects = getattr(em, "effects", []) or []
            if status != "active":
                # shadow 也落指标（metrics JSONL 是 shadow 对照的原料），但不应用
                for e in effects:
                    if e.kind == "metric":
                        self._card_metric(e.payload, card)
                if effects and self.trace is not None:
                    try:
                        self.trace.emit(
                            "card_shadow",
                            card=getattr(card, "id", ""),
                            version=getattr(card, "version", 1),
                            kinds=[e.kind for e in effects],
                            preview=str(effects[0].payload)[:160])
                    except Exception:
                        pass
                continue
            _active.add(getattr(card, "id", "") or "")
            for e in effects:
                if e.kind == "metric":
                    self._card_metric(e.payload, card)
                elif e.kind == "advise":
                    try:
                        self.add_message("user", str(e.payload))
                        _injected.add(getattr(card, "id", "") or "")
                    except Exception:
                        pass
                elif e.kind == "block" and e.terminal:
                    msg = (e.payload.get("message") if isinstance(e.payload, dict)
                           else str(e.payload)) or f"card {getattr(card, 'id', '')} blocked"
                    block = {"output": msg, "success": False,
                             "metadata": {"card": getattr(card, "id", "")}}
                elif e.kind == "annotate":
                    if self.trace is not None:
                        try:
                            self.trace.emit("card_annotate", card=getattr(card, "id", ""),
                                            issue=str(e.payload)[:200])
                        except Exception:
                            pass
                elif e.kind in ("inject_context", "rewrite"):
                    # 2026-12-20：注入/改写在真正并入上下文时才记 cards_injected
                    # （此前只有 advise 记 ⇒ ledger 台账注入在注入率里恒缺席）。
                    _txt = str(e.payload or "")
                    injects.append(_txt)
                    if _txt.strip() and _inject_consumed:
                        _injected.add(getattr(card, "id", "") or "")
        try:
            # §16 A（2026-12-17 复核）：按 run **累计**（并集），不是每次 hook 覆盖——
            # 一轮有 7 处 dispatch，覆盖式写入只剩最后一个 hook 的集合，落库不可信。
            # 生命周期：run() 循环前重置（本 run 生效/注入全集）。
            self._qd_cards_active = sorted(
                set(getattr(self, "_qd_cards_active", None) or []) | _active)
            self._qd_cards_injected = sorted(
                set(getattr(self, "_qd_cards_injected", None) or []) | _injected)
        except Exception:
            pass
        return block, ("\n\n".join(x for x in injects if x) if injects else "")

    def _card_dispatch(self, hook: str, **ctx):
        ems = self._card_emit(hook, **ctx)
        return self._card_apply(ems, phase=hook)

    def execute_action(self, action: dict) -> dict:
        # Phase A：pre_action 能力卡（shadow 只观测；active 可 block/advise）
        # P3-1（2026-12-19）：inject 此前无条件丢弃——按 pre_plan 同口径注入为
        # user 消息（模型下一步可见）；当前无卡在该 hook 产出 inject，行为不变。
        _block, _pinj = self._card_dispatch("pre_action", action=action)
        if _pinj:
            self.add_message("user", _pinj)
        if _block:
            return _block
        try:
            result = self._execute_action_impl(action)
        except Exception as e:
            # P3-2（2026-12-19）：异常路径同样派发 post_action——否则 ledger 只统计
            # 正常返回，失败调用漏记（ledger_coverage 虚高）、actionable_error 收不到
            # 失败样本。派发本身 fail-open，绝不遮蔽原异常。
            try:
                self._card_dispatch("post_action", action=action,
                                    result={"success": False, "output": str(e)})
            except Exception:
                pass
            raise
        _, _ainj = self._card_dispatch("post_action", action=action, result=result)
        if _ainj:
            self.add_message("user", _ainj)
        return result

    # 事件钩子：审计轨迹（闭环②）
    def _emit(self, event: str, **fields) -> None:
        """trace emit 单一守卫（fail-open 幂等）——P4-1 收敛去重 8 处样板。"""
        if self.trace is None:
            return
        try:
            self.trace.emit(event, **fields)
        except Exception:
            pass

    # ── 换参回炉（2026-12-17）：helper 抽到 _execute_action_impl 外，保持调度体精简 ──
    def _spiral_gate(self, action: dict, name: str):
        """run_skill 换参回炉闸：已禁用技能直接拒；同名换参连续 K ⇒ 判死禁用 + 置回炉理由。

        非 run_skill：仅清零本闸计数（互不干扰）后返回 None。
        """
        if name != _SKILL_DISPATCH_TOOL:
            _spiral_replan_check(action, self._qd_run_ctx)
            return None
        params = action.get("params") or {}
        _sk = str(params.get("name") or params.get("skill") or "").strip()
        banned = getattr(self, "_qd_spiral_banned_skills", None) or set()
        if _sk and _sk in banned:
            return {"output": (
                f"[已禁用·换参回炉] 本轮已判定 run_skill({_sk}) 换参死螺旋，禁止再调——"
                "直接据已取结果写结论，或改走别的工具/技能；已有 full_path 请据其读明细。"),
                "success": False,
                "metadata": {"tool": _SKILL_DISPATCH_TOOL, "spiral_banned": True, "skill": _sk}}
        _sr = _spiral_replan_check(action, self._qd_run_ctx)
        if not _sr:
            return None
        _bsk = str(_sr.get("ban_skill") or "")
        if _bsk:
            if not hasattr(self, "_qd_spiral_banned_skills"):
                self._qd_spiral_banned_skills = set()
            self._qd_spiral_banned_skills.add(_bsk)
            # A1：纠偏归因——同名换参连续失败被判死螺旋，说明该片段的入口/参数
            # 口径容易误用，记一条 quirk 供下次注入时提示（shadow 默认只观测）。
            try:
                from .fragment_patch import record_quirk
                _streak = int((((_sr.get("block") or {}).get("metadata") or {})
                               .get("streak", 0)) or 0)
                record_quirk(
                    _bsk, f"换参连续失败被判死螺旋（streak={_streak}）："
                          "入口/参数口径可能有歧义，派发前先对齐声明用法")
            except Exception:
                pass
        self._qd_force_replan = _sr.get("replan_reason") or getattr(self, "_qd_force_replan", "")
        try:
            self._emit("spiral_replan", tool=_SKILL_DISPATCH_TOOL, skill=_bsk,
                       streak=int((_sr.get("block", {}).get("metadata") or {}).get("streak", 0)),
                       step=self._steps_taken)
        except Exception:
            pass
        return _sr["block"]

    def _note_bash_kill_replan(self) -> None:
        """bash 末级（bash_spiral kill）：disable 已生效，补置回炉理由。"""
        self._qd_force_replan = (getattr(self, "_qd_force_replan", "") or
            "bash 连续调用未收敛已被禁用——改走非 shell 路径，或用已取结果收尾写结论")

    def get_tool_context(self) -> dict:
        """工具上下文 + `step_budget`（P1-b，2026-12-19）。

        对齐 smolagents 把 `remaining_steps` 写进规划模板的做法（`agents.py:707`）：
        让"还能跑几步"成为**可计算**的约束，而不是模型的感觉。内核 `update_plan`
        只认 `context["step_budget"]`（`kernel/caps/plan_tool.py`），不知道 QD 的
        env/预算推导——数字口径在这里给，内核保持领域无关。

        口径：`used` = `_qd_run_steps_total`（`qd_budgeting._account_budget` 每步 +1，
        与 `run_step_cap` 硬闸**同一计数器**；不用 `_steps_taken`，后者在空回复轻推
        轮会被归零，算出来的"剩余"会虚高）。`cap=0`（未设上限）时不注入。

        env：`QD_PLAN_REFLOW=0` 关闭（连同计划角色切换一起回退旧行为）。
        """
        ctx = super().get_tool_context()
        if not _safe_env_int("QD_PLAN_REFLOW", 1):
            return ctx
        cap = int(getattr(self.config, "run_step_cap", 0) or 0)
        if cap > 0:
            ctx["step_budget"] = {
                "used": int(getattr(self, "_qd_run_steps_total", 0) or 0),
                "cap": cap,
            }
        return ctx

    def _capture_skill_fp(self, name: str, result) -> None:
        """记录最近一次成功 run_skill 的 full_path（回炉 hint 复用锚点，勿整段重跑）。"""
        if name == _SKILL_DISPATCH_TOOL and isinstance(result, dict):
            _fp = result.get("full_path")
            if _fp:
                self._qd_last_skill_fp = str(_fp)

    def _notify_tool_called(self, action: dict, result, started: float, error=None) -> None:
        """在工具返回/抛错原位置发通知；具体旁路由统一注册表订阅。"""
        self._card_dispatch("on_tool_call", action=action, result=result,
                            elapsed_ms=(_time.perf_counter() - started) * 1000, error=error)

    def _execute_action_impl(self, action: dict) -> dict:
        """拦截器之前先跑中断探针（旧 _interrupt_probe 语义）。"""
        for probe in _hooks_now().get("probes") or ():
            try:
                probe()
            except Exception as e:
                # P4-3（2026-12-14）：字符串匹配契约脆性改 isinstance——_UserInterruptError
                # 提模块级（qd_hooks），改任何类名/重命名不再静默破坏中断契约。
                if isinstance(e, _UserInterruptError):
                    raise _ProbeInterrupt(str(e) or "user interrupted") from e
                raise
        # 分层 fail-open：模型可能直接点名了"已注册但本轮未激活"的按需
        # 工具（上一轮文档里见过名字/网关透传）。原版会抛 ToolException(Unknown tool)
        # 让它卡住重试；这里就地激活放行——多花一步 schema，好过整轮死胡同。
        name = action.get("tool", "")
        # ① 假造实体断路器——判据/文案已迁 breakers/fabricated_entity.py
        _fe = _fe_check(action, _fe_user_codes(getattr(self, "messages", None)))
        if _fe is not None:
            self._emit("fabricated_entity", tool=_SKILL_DISPATCH_TOOL,
                        codes=_fe["metadata"]["codes"], step=self._steps_taken)
            return _fe
        # 任务类型门控（2026-12-10 架构修复）——已迁 breakers/methodology_gate.py
        _mg = _mg_check(action, getattr(self, "_qd_task_mode", "数据"), self.tool_registry)
        if _mg is not None:
            self._emit("methodology_gate", tool=name,
                        domain=_mg["metadata"]["domain"], step=self._steps_taken)
            return _mg
        # P1（2026-12-10 审计）技能调用语句偏离检测——已迁 breakers/skill_deviation.py
        _sd = _sd_check(action, getattr(self, "_qd_declared_calls", None),
                        getattr(self, "_qd_deviation_count", {}))
        if _sd["block"] is not None:
            self._emit("skill_call_deviation", tool=name,
                        step=self._steps_taken,
                        deviations=[],
                        occurrence=_sd["block"]["metadata"]["occurrence"])
            return _sd["block"]
        if _sd["advise"]:
            self.add_message("user", _sd["advise"])
        # 无进展断路器（67 步病灶）——判据/文案已迁 breakers/no_progress.py
        _np = _no_progress_check(action, self._qd_run_ctx)
        if _np is not None:
            return _np
        # 工具失败熔断（严格，1 次失败即本轮禁用）——判据已迁 breakers/tool_fail.py
        _tf = _tf_precheck(action, self._qd_banned_tools)
        if _tf is not None:
            self._emit("tool_banned", tool=name, error=_tf["metadata"]["error"],
                       step=self._steps_taken, rehit=True)
            return _tf
        # 螺旋回炉闸（禁用拦截 + run_skill 同名换参连续 K → 判死禁用+置回炉理由）
        _sg = self._spiral_gate(action, name)
        if _sg is not None:
            return _sg
        #  收尾（评审切片，署名：Loomy agent）：update_plan 触达
        if name == "update_plan":
            self._qd_plan_touched = True
        if (self.config.tool_tier_mode == "tiered" and name in self._defs_by_name
                and name not in self._core_names and name not in self._activated):
            self.activate_tools([name])
        # bash 螺旋断路器（2026-12-10 升级·真短路）——递进阶梯已迁 breakers/bash_spiral.py
        _bs = _bash_spiral_check(action, self._qd_run_ctx,
                                 getattr(self, "_disabled_names", None))
        if _bs["block"] is not None:
            if _bs["kill"]:
                self._emit("bash_spiral_disable",
                           step=self._steps_taken, streak=self._qd_run_ctx.bash_streak)
                # bash 末级：disable 已生效（bash_spiral 已把 bash 摘出工具面）+ 置回炉理由
                self._note_bash_kill_replan()
            return _bs["block"]
        if _bs["advise"]:
            self.add_message("user", _bs["advise"])
        # 换参螺旋断路（补盲区）——判据/文案已迁 breakers/swap_spiral.py
        _sp_msg = _swap_spiral_check(action, self._qd_run_ctx)
        if _sp_msg:
            self.add_message("user", _sp_msg)
        t0 = _time.perf_counter()
        try:
            result = super().execute_action(action)
        except Exception as e:
            self._notify_tool_called(action, None, t0, error=str(e))
            raise
        self._notify_tool_called(action, result, t0)
        self._capture_skill_fp(name, result)   # 搬运锚点：记录 run_skill full_path 供回炉复用
        # 工具失败判定（修正判据）——判据/文案已迁 breakers/tool_fail.py
        _tf_banned, _tf_msg = _tf_on_failure(action, result, self._qd_run_ctx,
                                            self._qd_banned_tools,
                                            _tool_fail_ban_enabled())
        if _tf_banned:
            self._emit("tool_banned", tool=name,
                       error=self._qd_banned_tools.get(name) or "执行失败",
                       step=self._steps_taken, rehit=False)
        if _tf_msg:
            self.add_message("user", _tf_msg)
        # 每步调试输出：P0-1（2026-12-14）从 stdout 改 stderr+env 开关，
        _obs = str(result.get("output", "")) if isinstance(result, dict) else str(result)
        if os.getenv("QD_STEP_DEBUG", "").strip() not in ("", "0", "false"):
            sys.stderr.write(
                f"[STEP] tool={name} | args={json.dumps(action.get('params', {}), ensure_ascii=False, default=str)[:200]} | obs={_obs[:500]}\n")
        return result

    # 参数级失败熔断（write 螺旋病灶）
    def _parse_tool_call(self, call):
        """mimo 的 schema 校验在此抛 FormatError —— 在 execute_action **之前**，
        故 execute_action 里的工具失败熔断看不到参数级失败（实测「明天买什么股」
        write 60+ 次螺旋：filePath 大小写 / content 传 dict，每次都是校验错误，
        熔断台账全盲）。这里补登记：同工具参数连败 2 次 ⇒ 进熔断台账 + 注入
        纠正指令；首败只给一次修正机会（与 bash 断路器"给足合法前奏"同哲学）。
        """
        try:
            return super()._parse_tool_call(call)
        except FormatError as e:
            self._qd_on_format_error(call, e)
            raise                                   # mimo 流程照旧（观测回填教学信号）

    def _qd_on_format_error(self, call, exc) -> None:
        """FormatError → 台账登记 + 纠正指令（不改 mimo 的上抛语义）。

        【根因·2026-12-05】按需层工具（如 write）的 schema **不在**模型上下文里
        （T2 降级），模型凭训练先验编造参数名（实测 filePath 驼峰 / content 传
        dict）→ 校验失败 → 回填观测只有一行短错误、上下文里始终没有正确 schema
        ⇒ 模型无法修正，连发 60+ 次烧穿步数。故首败就把**正确 schema** 注入
        纠正指令——熔断止损，schema 注入给可修正性。
        """
        # call 是 OpenAI 信封 {"id","type","function":{"name","arguments"}}，
        # 不是 action dict {"tool","params"}（DefaultAgent._parse_tool_call 里解包）。
        fn = (call or {}).get("function") or {}
        name = str(fn.get("name") or (call or {}).get("tool") or "")
        if not name:
            return
        streak = getattr(self, "_qd_format_streak", None) or {}
        n = int(streak.get(name, 0)) + 1
        streak[name] = n
        self._qd_format_streak = streak
        # ⑦ 文案收敛已迁 breakers/format_error.py（方案 P4-1 步 5：首败给
        # 正确 schema、二偏熔断——台账登记/trace emit 留本方法薄接线）
        _ban_on = _fe_should_ban(n, _tool_fail_ban_enabled())
        head = _fe_build_correction(name, exc, n,
                                    self._qd_render_params(name),
                                    _tool_fail_ban_enabled())
        if _ban_on:
            self._qd_banned_tools[name] = str(exc)[:200]
            self._emit("tool_banned", tool=name, error=str(exc),
                       step=self._steps_taken, rehit=False)
        self.add_message("user", head)

    def _qd_render_params(self, name: str) -> str:
        """按需层工具的正确参数清单（首败纠正指令用；取不到返回空串）。"""
        try:
            tool = self.tool_registry.get(name)
            params = tool.get_function_parameters() or {}
        except Exception:
            return ""
        props = params.get("properties") or {}
        if not props:
            return ""
        bits = []
        for pname, pdef in props.items():
            ptype = str((pdef or {}).get("type") or "any")
            bits.append(f"{pname}: {ptype}")
        return ", ".join(bits)

    def after_step(self) -> None:
        # 原生预算订阅必须在埋点**之前**：超预算就直接终止，不再往下走。
        self._card_dispatch("after_step")
        # 收尾守卫（2026-12-11）：步数将尽（余量 ≤2）时注入交付指令——mimo 步数
        # 打满是**硬截断**（LimitsExceeded，base.py），模型没机会基于已取数据合成
        # 交付、证据全丢、回炉重来（对照预算熔断有 _budget_summary_turn 纯文字
        # 收尾，步数此前无对等物）。早一轮提醒，给模型一个纯收尾回合。
        _sl = int(getattr(self.config, "step_limit", 0) or 0)
        if _sl > 0 and self._steps_taken >= _sl - 2 \
                and not getattr(self, "_qd_step_wrapup_notified", False):
            self._qd_step_wrapup_notified = True
            if self.trace is not None:
                try:
                    self.trace.emit("step_wrapup",
                                step=self._steps_taken, limit=_sl)
                except Exception:
                    pass
            self.add_message("user",
                "（步数将尽）剩余步骤不足——停止新的取证，基于**已取到的数据**"
                "直接合成交付；缺的维度如实标注「该维度未获取」，"
                "不要为补维度再开新工具。本条之后无取证回合。")
        super().after_step()
        if self.trace is not None:
            try:
                self.trace.on_step(self, self._steps_taken)
            except Exception:
                pass
        self._emit_action_step()

    def _emit_action_step(self) -> None:
        ev_cb = _hooks_now().get("event_cb")
        if ev_cb is None:
            return
        try:
            tools: list = []
            code_action = ""
            for msg in reversed(self.messages):
                if msg.get("role") == "assistant":
                    for tc in msg.get("tool_calls") or []:
                        fn = (tc or {}).get("function") or {}
                        if fn.get("name"):
                            tools.append(fn["name"])
                    code_action = str(msg.get("content") or "")[:200]
                    break
            err = "" if not (self.tool_call_errors and self.tool_call_errors[-1]) else "tool call format error"
            ev_cb({
                "kind": "action_step",
                "step_number": self._steps_taken,
                "tools": tools,
                "code_action": code_action,
                "error": err or None,
            })
        except Exception:
            pass

    def _no_tool_summary_turn(self, hint: str, prompt: str, success_status: str,
                              label: str) -> tuple[str, str]:
        """预算/步数终止共用的一次性纯文字合成；不经过主循环和 after_step。"""
        while (self.messages and self.messages[-1].get("role") == "user"
               and is_transient_control(self.messages[-1].get("content"))):
            self.messages.pop()
        self.add_message("user", prompt)
        text = ""
        try:
            response = self.model.query(
                self.messages, **self.get_model_query_kwargs(no_tools=True))
            content = response.get("content") if isinstance(response, dict) else None
            if isinstance(content, list):
                content = "".join(
                    str(p.get("text") or p.get("content") or "") if isinstance(p, dict) else str(p)
                    for p in content)
            text = str(content or "").strip()
        except Exception as e:
            logger.warning("[%s] 纯文字收尾查询失败(fail-open): %s: %s",
                           label, type(e).__name__, e)
        if text:
            try:
                self.add_message("assistant", content=text)
            except Exception:
                pass
            return success_status, text
        return "truncated", hint

    def _enforce_output_length(self, status: str, message: str) -> tuple[str, str]:
        """显式总字数约束：带实际字数反馈的有界压缩，不机械截断语义。"""
        max_chars = int(getattr(self, "_qd_output_char_limit", 0) or 0)
        if max_chars <= 0 or status not in (
                _RunStatus.IDLE.value, _RunStatus.BUDGET_WRAPPED.value,
                _RunStatus.STEP_WRAPPED.value):
            return status, message
        # 交付缺口/换参本来就会回炉，等最后一轮再压缩，避免每轮重复调用 LLM。
        if status == _RunStatus.IDLE.value and (
                (getattr(self, "_qd_uncovered", None)
                 and getattr(self, "_qd_task_mode", "数据") != "方法论")
                or getattr(self, "_qd_force_replan", "")):
            return status, message
        body_limit = max(1, max_chars - len(COMPACT_HOLD_LABEL))
        original_chars = len(str(message or "").strip())
        if original_chars <= body_limit:
            return status, message
        max_attempts = max(1, _safe_env_int("QD_OUTPUT_LENGTH_MAX_RETRIES", 2))
        current = str(message or "")
        delivered_chars = original_chars
        attempts_made = 0
        for attempt in range(1, max_attempts + 1):
            attempts_made = attempt
            prompt = _WRAPUP_LENGTH_PROMPT.format(
                body_limit=body_limit, max_chars=max_chars,
                actual_chars=len(current.strip()))
            new_status, text = self._no_tool_summary_turn(
                "输出长度压缩失败", prompt, status, "output-length")
            delivered_chars = len(str(text or "").strip())
            if new_status == status and text and delivered_chars <= body_limit:
                if self.trace is not None:
                    try:
                        self.trace.emit("output_length_check", verdict="compressed",
                                        max_chars=max_chars, body_limit=body_limit,
                                        original_chars=original_chars,
                                        delivered_chars=delivered_chars,
                                        attempts=attempts_made)
                    except Exception:
                        pass
                return status, text
            if new_status != status:
                break
            current = str(text or current)
        if self.trace is not None:
            try:
                self.trace.emit("output_length_check", verdict="truncated",
                                max_chars=max_chars, body_limit=body_limit,
                                original_chars=original_chars,
                                delivered_chars=delivered_chars,
                                attempts=attempts_made)
            except Exception:
                pass
        return _RunStatus.TRUNCATED.value, (
            "输出未满足用户指定的 %d 字上限，未交付超长草稿。" % max_chars)

    def _budget_summary_turn(self, hint: str) -> tuple[str, str]:
        """成本熔断收尾：冻结预算、禁工具，只根据本轮已有证据合成部分结论。"""
        return self._no_tool_summary_turn(
            hint, _WRAPUP_SUMMARY_PROMPT, "budget_wrapped", "budget-wrapup")

    def _step_limit_summary_turn(self, hint: str) -> tuple[str, str]:
        """步数打满同样交付一次无工具合成，不再把已取证据直接丢成重试文案。"""
        # BaseAgent 对空 LimitsExceeded 会追加一条空 user；先去掉再追加收尾 prompt。
        if (self.messages and self.messages[-1].get("role") == "user"
                and not str(self.messages[-1].get("content") or "").strip()):
            self.messages.pop()
        return self._no_tool_summary_turn(
            hint, _WRAPUP_STEP_SUMMARY_PROMPT, "step_wrapped", "step-wrapup")

    def step(self) -> dict | None:
        # 协作取消检查（旧 _cancel_check 语义）：每步开头跑 step_checks，
        # 命中即抛错中止——P4-3 改 isinstance(e, _UserInterruptError)（qd_hooks 模块级）。
        for check in _hooks_now().get("step_checks") or ():
            check(None)
        try:
            result = super().step()
        except Exception as e:
            if self.trace is not None:
                try:
                    self.trace.on_error(self._steps_taken, e)
                except Exception:
                    pass
            raise
        # 结构化闭合核对：模型输出无工具调用（即将 Idle 收工）前，
        # 把最终文本与**本轮技能**（plan 层产出的 deliverables）做覆盖对账——
        # 框架此前缺的就是这次对账。参照物是结构化的（不是事后撞正则），
        # 未覆盖 ⇒ 注入续跑指令再走一轮（每轮至多一次）。
        #  收尾（评审切片，署名：Loomy agent）：逐条判定明细落
        # `delivery_check` trace——续跑前后各落一次（第二次 = 续跑后的最终状态），
        # 覆盖率可按 run 聚合进 evaluator。
        if result is None:
            spec = getattr(self, "_qd_task_spec", None)
            if spec and spec.get("deliverables"):
                verdicts = delivery_verdicts(
                    _last_assistant_text(self.messages), spec["deliverables"])
                uncovered = [v["deliverable"] for v in verdicts
                             if v["verdict"] == "missing"]
                _cont = getattr(self, "_qd_continuation_used", False)
                # 每次 Idle 收工前都记「本轮最终未覆盖」——续跑后会再核一次覆盖此值
                # （补齐=None / 仍缺=列表），供 run 判断「Idle + 未覆盖 ⇒ 回炉 plan 出新 skill」；
                # 否则 run 读到的是"续跑前旧 uncovered"，会对已补齐的轮次误判回炉。
                self._qd_uncovered = uncovered or None
                if verdicts and self.trace is not None:
                    try:
                        self.trace.emit(
                            "delivery_check",
                            total=len(verdicts),
                            covered=sum(1 for v in verdicts
                                        if v["verdict"] == "covered"),
                            uncovered=[str(u)[:60] for u in uncovered[:12]],
                            continuation=bool(uncovered) and not _cont,
                        )
                    except Exception:
                        pass
                if uncovered and not _cont and (
                        getattr(self, "_qd_task_mode", "数据") != "方法论"
                        and self._delivery_check_enabled()):
                    # 方法论轮 / 域声明不核对（2026-12-10 / 2026-12-19）：合成式
                    # 散文与自由文本清单的词面覆盖天然脆弱，只记录不续跑，避免
                    # "已补齐仍回炉"的框架漂移与整轮重读。
                    self._qd_continuation_used = True
                    self.add_message("user", _DELIVERY_CHECK_PROMPT.format(
                        items="；".join(uncovered)))
                    return {"outcomes": []}   # 非 None ⇒ 基类继续循环（带上续跑指令）
        # 日期编造检测（2026-12-11 事故，只在 Idle 收工判）：最终文本里出现
        # 晚于今天的 MM-DD 单元格（工具不可能给出未来数据）⇒ 纠偏注入一次，
        # 逼模型如实标注「该序列未获取」或用工具实际返回的日期重述。每 run 至多
        # 一次，不阻断收尾。
        if result is None:
            try:
                import datetime as _dt
                _fd = _future_mmdd_in(
                    _last_assistant_text(self.messages), _dt.date.today())
                if _fd and not getattr(self, "_qd_future_date_notified", False):
                    self._qd_future_date_notified = True
                    if self.trace is not None:
                        try:
                            self.trace.emit("future_dates_fabricated",
                                        dates=_fd[:10], step=self._steps_taken)
                        except Exception:
                            pass
                    self.add_message("user",
                        "（日期溯源核对）上一轮回答里出现了晚于今天的日期："
                        + "、".join(_fd[:6]) + "。工具不可能给出未来日期的数据——"
                        "这些序列是凭印象拼出的。请如实重写：该序列未获取就标注"
                        "「该序列未获取」；确需曲线请改用工具实际返回的日期重述，"
                        "不要再列未来日期。")
                    return {"outcomes": []}   # 非 None ⇒ 基类继续循环（带上纠偏指令）
            except Exception:
                pass
        return result

    def observation_corpus(self) -> str:
        """评测/审计的只读语料快照；GroundingService 仍是唯一语料生产 owner。

        仅供 run 后评分与对账，不把完整工具原文重新注入模型上下文。调用方不得
        再以 `hasattr` 静默置空——接口缺失应明确失败，避免质量测量失真。
        """
        return self._grounding._observation_corpus()

    # run：数字溯源门（闭环②）+ 轨迹
    def run(self, task: str | dict, **kwargs) -> tuple[str, str]:
        hooks = _hooks_now()
        if hooks:
            hooks["active_agent"] = self
        try:
            # plan ↔ execute 循环
            # plan_next 字段已删（去 JSON 骨架）。回炉逻辑简化：
            #   Idle（成功）⇒ 结束；非 Idle（失败/截断）⇒ 带摘要回炉重新规划。
            #   上限 QD_PLAN_ROUNDS（默认 3）。
            self._replan_hint = ""       # 每条消息只带本轮产生的回炉摘要（防跨消息残留）
            self._qd_force_s_name = ""   # R4：锻造成功后，下一轮强制用新技能走 S（机器强制，不等 LLM 判）
            self._qd_forged_name = None  # 本轮锻造产物技能名（跨轮消费一次）
            # 换参回炉（2026-12-17）：run 级、跨回炉轮存活，新请求重置
            self._qd_spiral_banned_skills = set()   # 本轮判死禁用的 run_skill 技能名
            self._qd_force_replan = ""              # 换参回炉理由（拼进 hint 后消费一次清空）
            self._qd_last_skill_fp = ""             # 最近成功 run_skill 的 full_path 锚点（复用）
            # 自适应步数预算：显式 QD_STEP_LIMIT（>0）优先；否则由
            # `_run_inner` 按「## 执行阶段」步骤数设 5×step+4（上限 QD_PLAN_STEP_CAP=64），
            # run 结束在 `_run_inner` 的恢复点还原原值。
            self._qd_step_limit_orig = int(getattr(self.config, "step_limit", 0) or 0)
            self._qd_plan_body_paths = []
            _cap = _plan_rounds_cap()
            # H10 修复（2026-12-17 审计）：三成本计数器按**请求**归零（此前每回炉轮
            # 清零 ⇒ 实际预算 = 标称 × 回炉轮数）——单请求内跨回炉轮累计，预算语义真实。
            self._qd_run_tokens = 0
            self._qd_run_steps_total = 0
            self._qd_run_tool_calls = 0
            # 原始用户问题的最终总字数硬约束；续跑/回炉不得改用摘要重新解析。
            self._qd_output_char_limit = answer_char_limit(
                str(getattr(self, "last_user_query", "") or task))
            # §16 A：卡片生效/注入集合按 run 累计（_card_apply 并集写入），此处重置
            self._qd_cards_active = []
            self._qd_cards_injected = []
            # K4（2026-12-20）：本 run 的路由域事实（plan_prerun 写入；pre_plan 前即可用）
            self._qd_run_domains = []
            # P1（2026-12-20）：证据门按 run 隔离。锚点 = 本请求开始前最后一条消息，
            # 之后产生的 tool 消息才属于本轮语料（旧请求数字/工具域不得借道）。
            # 续问继承由 plan_prerun 置 pending，此处**一次性转移**（plan_prerun 在
            # service 侧先跑，故用 pending 而非直接读）。
            # ⚠ 用 getattr：单元测试/精简宿主可能没有 messages 属性。
            _msgs_now = getattr(self, "messages", None) or []
            self._qd_run_msg_anchor = _msgs_now[-1] if _msgs_now else None
            self._qd_inherit_evidence = bool(getattr(
                self, "_qd_inherit_evidence_pending", False))
            self._qd_inherit_evidence_pending = False
            # 证据门的域词面信号：`last_user_query` 此前只有 qd_service 链路会设，
            # 直调 run()（CLI/脚本/smoke）恒为空 ⇒ 域词面失效、只能靠工具域 ⇒
            # demo/native 工具场景放行编造数字（test_4 回归根因）。
            # 每 run 重设（防会话复用残留）；续写内联版由 plan_prerun 放 pending 优先。
            _pq = str(getattr(self, "_qd_pending_last_query", "") or "")
            # 回炉轮的 task 是 prefetch 拼装块（记忆/RAG/技能正文 + `[用户问题]`）。
            # 直接落成 last_user_query 会让下游把技能正文当用户问句：实测
            # 2026-12-23 web_ref 检索词被污染成 `[相关技能：market-screener]…`，
            # 预选 goal 同样被带偏。统一剥成用户原问再挂（与 qd_aftercare 同源）。
            self.last_user_query = _pq or _strip_prefetch(str(task or ""))
            self._qd_pending_last_query = ""
            _round = 0
            # 续跑轮合并到原 root（2026-12-22）：同一 run 的所有轮次共享 run_key，
            # 落库时按它找回第一轮的 root 行做合并，而不是每轮新开一棵树。
            import uuid as _uuid
            self._qd_run_key = _uuid.uuid4().hex
            self._qd_round_no = 0
            status, message = "empty", ""
            while True:
                _round += 1
                self._qd_round_no = _round
                # I（瘦身）：第1轮传完整 prefetch task（含记忆/RAG/技能卡，模型首轮需要）；
                #   第2轮起只传回炉摘要（上一轮结论/未覆盖）——避免整 task 逐轮重追加造成
                #   token 复利 + 旧技能卡残留（history 里首轮 task 仍在，模型据它接着做）。
                _cur_task = task if _round == 1 else (f"（续跑第{_round}轮）{self._replan_hint}")
                # H2：中断/异常若穿透 _run_inner，run() 不能直接抛——否则下方
                # `_spawn_tail` 整段跳过 ⇒ flush/intake/C3P/案例全不执行、该 run 无
                # trace 根/decisions，T+N 追责断档。此处转成 status 走正常收尾；
                # 一旦命中即 break（中断/异常不参与回炉重试），保证收尾必达。
                try:
                    status, message = self._run_inner(_cur_task, **kwargs)
                except Exception as _e:
                    _nm = type(_e).__name__
                    if isinstance(_e, _UserInterruptError):
                        status = _RunStatus.INTERRUPTED.value
                    elif isinstance(_e, TerminatingException):
                        # 终止类只说明主链中止，不代表用户取消：仅探针中断归 INTERRUPTED；
                        # LimitsExceeded / ModelQueryError / InfraError 等穿透均归 ERROR。
                        status = (_RunStatus.INTERRUPTED.value if isinstance(_e, _ProbeInterrupt)
                                  else _RunStatus.ERROR.value)
                    else:
                        status = _RunStatus.ERROR.value
                    message = f"[run_error] {_nm}: {_e}"
                    if self.trace is not None:
                        try:
                            self.trace.emit("run_exception", status=status, exc=_nm)
                        except Exception:
                            pass
                    break
                # 预算/步数收尾已是本轮终态：不能再被外层当普通失败回炉开工具。
                # P1-1（2026-12-19）：用户停止/探针中断同为终态——不得回炉。
                if status in (_RunStatus.BUDGET_WRAPPED.value, _RunStatus.STEP_WRAPPED.value,
                              _RunStatus.TRUNCATED.value, _RunStatus.INTERRUPTED.value):
                    break
                _forged = getattr(self, "_qd_forged_name", None)
                if _forged:
                    self._qd_force_s_name = _forged   # R4：下一轮机器强制 S（用新锻造技能交付）
                self._qd_forged_name = None
                _uncovered = getattr(self, "_qd_uncovered", None) or []
                # Idle=成功但交付核对仍有未覆盖 ⇒ 也回炉（让 plan 层出新 skill 补交付）；
                # 非 Idle（失败/截断）本就回炉。二者同受 QD_PLAN_ROUNDS 同一上限管。
                # 方法论轮（2026-12-10）：未覆盖交付项不回炉——方法论答案是合成散文，
                # 词面核对脆弱，补交付已覆盖仍被外层回炉（1.log seq21 六维漂五维）。
                # P1-2（2026-12-14）：状态字面量收敛 RunStatus 单源
                _failed = (status not in (_RunStatus.IDLE.value,)
                          or (bool(_uncovered)
                              and getattr(self, "_qd_task_mode", "数据") != "方法论"
                              and self._delivery_check_enabled())
                          or bool(getattr(self, "_qd_force_replan", "")))
                if not _failed:
                    break
                if _round >= _cap:
                    break
                # 回炉：带完成摘要 / 错误 / 未覆盖项，让规划层重新规划。
                # 框架结构携带（2026-12-10）：首轮规划的维度/步骤框架原文带进回炉
                # 提示——否则规划器从零重规划，首轮六维框架漂成五维（1.log seq21）。
                try:
                    _prior_text = str(((getattr(self, "_qd_task_spec", None) or {})
                                       .get("plan_text") or ""))[:1500]
                except Exception:
                    _prior_text = ""
                self._plan_prerun = False
                _rec, _rinj = self._card_dispatch("on_replan", round=_round,
                                                     status=status,
                                                     uncovered=list(_uncovered or []))
                # CR-3 修复（2026-12-17 审计）：ledger 回炉台账摘要注入 replan_hint——
                # 此前 inject_context 全丢弃（无条件 `_`），台账外置记忆断电。
                # ★ 2026-12-22 修复哑炮：原先在此处 append，随后下面 `_replan_hint = ...`
                #   整段赋值把它覆盖 ⇒ 任何 on_replan 注入（台账/外部参考）都进不了下一轮。
                #   现改为**等 hint 组装完**再拼接（见下方 1332 附近），注入不再被吞。
                if _uncovered:
                    self._replan_hint = (
                        f"第{_round}轮 Idle 但交付核对未覆盖："
                        f"{'；'.join(str(u) for u in _uncovered[:8])}；\n"
                        f"请针对这些缺口重新规划（必要时改选/新出一份 skill）。\n"
                        f"上一轮结论摘要：{(message or '')[:1200]}")
                else:
                    self._replan_hint = (
                        f"第{_round}轮状态={status}；\n"
                        f"上一轮结论摘要：{(message or '')[:1500]}")
                if _prior_text:
                    self._replan_hint += (
                        "\n上一轮规划框架（保持其维度结构，勿漂移）：\n"
                        + _prior_text[:1200])
                # 换参回炉（2026-12-17）：把失败手段 + 禁用 + full_path 锚点带进下一轮 task，
                # 让规划层真改路、执行层真禁用（否则回炉复读同一 skill）。
                _fr = str(getattr(self, "_qd_force_replan", "") or "")
                if _fr:
                    self._replan_hint += "\n【换参回炉·必须改路】" + _fr
                    _banned = sorted(getattr(self, "_qd_spiral_banned_skills", set()) or set())
                    if _banned:
                        self._replan_hint += (
                            "\n本轮禁用技能（禁止再选/再调 run_skill）：" + ",".join(_banned))
                    _fp = str(getattr(self, "_qd_last_skill_fp", "") or "")
                    if _fp:
                        self._replan_hint += (
                            f"\n已有结果落盘(full_path)：{_fp}；据其读明细，勿整段重跑技能。")
                    self._qd_force_replan = ""   # 消费一次（禁用名单/锚点跨轮保留）
                # on_replan 卡片注入（ledger 台账 / web_ref 外部参考）在 hint 组装完
                # 之后拼接：此前先拼后赋值被覆盖，属哑炮（2026-12-22 修）。
                if _rinj:
                    self._replan_hint = (self._replan_hint or "") + "\n" + _rinj
                if self.trace is not None:
                    try:
                        self.trace.emit("plan_replan", round=_round, status=status)
                    except Exception:
                        pass
            # P1（2026-12-20）：保存本轮语料，供**下一次显式续问**继承（不扫全历史）。
            # 先关继承标志，避免把已继承的上一轮语料滚雪球复制进 prev；
            # 只保留尾部 200k（最新取数更相关，且防止会话内存无限膨胀）。
            try:
                self._qd_inherit_evidence = False
                _corpus_now = self._grounding._observation_corpus()
                self._qd_prev_corpus = _corpus_now[-200000:]
                self._qd_prev_user_query = str(getattr(self, "last_user_query", "") or "")
            except Exception:
                pass
            # Phase A：交付前/后能力卡（num_linter annotate、ledger flush/metric）
            _dblock, dinj = self._card_dispatch("pre_deliver", message=message,
                                                status=status)
            # CR-3 修复（2026-12-17 审计）：pre_deliver 的 inject（如 ledger 台账摘要）
            # 追加交付文本——此前 inject_context 全丢弃。
            if _dblock:
                message = (str(_dblock) + "\n\n" + (message or ""))
            if dinj:
                # P2（2026-12-20）：卡片注入在 `_run_inner` 的三道硬约束**之后**发生，
                # 追加前必须对追加段做确定性终审（字数/禁用承诺/数字溯源），否则
                # `QD_CARD_LEDGER=active` 时台账摘要可绕过 grounding 进最终交付。
                # block 段不在此列：它是 fail-closed 卡的安全文案，丢弃会改变阻断语义。
                _why = self._grounding.guard_deliver_segment(
                    dinj, base_len=len(str(message or "")),
                    max_total=int(getattr(self, "_qd_output_char_limit", 0) or 0))
                if _why:
                    self._emit("card_inject_rejected", kind="inject_context",
                               reason=_why, chars=len(str(dinj)))
                else:
                    message = ((message or "") + "\n\n" + dinj)
            # 收尾只在**最后一轮**（多轮 run 不重复写案例/决策树/trace）
            try:
                self.trace.emit("tool_face_final", **tool_face_snapshot(self))
            except Exception:
                pass
            # 2026-12-20（P3）：post_deliver/on_trace 也属于「本轮生效卡片」的一部分
            # （anti_pattern 就在 post_deliver），必须先派发再让 `_spawn_tail` 快照
            # cards_active/cards_injected——否则默认漏记 post_deliver 卡。
            # ⚠ post_deliver 的返回串仍按既有契约丢弃（交付文本已定稿）。
            self._card_dispatch("post_deliver", message=message, status=status)
            # 判定登记已移到**盘后**（`chain/judgment.extract_pending`，由 EvalWorker
            # 调用）：主链路不再为此多跑一次 LLM —— 盘后对实时性无要求，且多轮对话
            # 可合并进同一次调用，总调用数最少（2026-12-21 用户裁定）。
            # on_trace 当前无卡订阅（扩展点，非死链）：保留单一派发点，订阅方加卡即生效。
            self._card_dispatch("on_trace", message=message, status=status)
            self._aftercare._spawn_tail(message, status, self.trace)
            return status, message
        finally:
            try:
                self.config.step_limit = int(getattr(self, "_qd_step_limit_orig", 0) or 0)
            except Exception:
                pass
            for _path in getattr(self, "_qd_plan_body_paths", []):
                try:
                    os.remove(_path)
                except FileNotFoundError:
                    pass
                except OSError as _e:
                    logger.warning("[plan] 清理临时规划文件失败: %s: %s",
                                   _path, _e)
            self._qd_plan_body_paths = []
            if hooks and hooks.get("active_agent") is self:
                hooks.pop("active_agent", None)
            # Phase A：释放本 run 的卡片预算/状态（防 _turn_usage 跨会话累积）
            try:
                from .cards.runtime import get_runtime
                from .qd_hooks import current_run_id
                get_runtime().end_turn(str(current_run_id() or ""))
                self._card_turn_started = ""
            except Exception:
                pass

    def _run_inner(self, task: str | dict, **kwargs) -> tuple[str, str]:
        # ★ 首轮 system 必须**在这里** seed（2026-12-17 回归修复）
        #   根因：mimo `base.py:210` 用 `first_turn = not self.messages` 判是否
        #   seed system，而本方法在 `super().run()` 之前会注入 pre_plan/工作记忆
        #   user 消息（见下 `add_message("user", _pblock)`）⇒ 首轮 first_turn 恒
        #   False ⇒ **system 模板（含工具纪律/可用性）从未进上下文**，模型只看到
        #   user 块（smoke test_8/19 实测：messages 里 0 条 system）。
        #   这里先 seed ⇒ base.run 的 first_turn 分支不动（仍只 seed 一次）。
        #   ⚠ 首轮因此走"非首轮"分支：task 原样进 user，不再套
        #   `instance_template`（"Your task: {{task}}"）——qd 的 task 文本本就自带
        #   `[用户问题]`/prefetch 结构，套壳无信息增量，故不额外复刻。
        #   `tool_availability` 是进程内不变量、只在首个 run 渲染（F9），故先挂上。
        if not self.messages:
            try:
                self.extra_template_vars["tool_availability"] = self._tool_face._tool_availability_text()
            except Exception:
                pass
            self.add_message("system", self.render_template(self.config.system_template))
        # 修复（用户实测：带上下文的会话空结果静默退出）：
        # mimo 的 step_limit 是「单次 run 预算」，而我们会话复用同一 agent，
        # _steps_taken 跨请求累积 → 轮次多了新消息一进来就 LimitsExceeded()
        # 且 str(e)=="" → 空结果退出。每轮 run 前归零，预算语义改为按请求。
        self._steps_taken = 0
        # 跨轮防泄漏：先清掉**上一轮**残留的预算/步数/溯源/空回复/教训/案例
        # 控制消息，否则模型会把"已停止继续探索"当成对本轮的约束（002866 零调用根因）。
        # 2026-12-17 复核：必须在 pre_plan **派发之前** 清——pre_plan 卡片（memory_loop/
        # fewshot）的 advise 在派发时即写入 messages，若之后清，本轮的教训/案例会被
        # 自己的清理器吃掉（memory_loop 转 active 后零效果即此因）。
        purged = _purge_transient_control(self.messages)
        if purged and self.trace is not None:
            try:
                self.trace.emit("purge_transient_control", removed=purged)
            except Exception:
                pass
        # K4（2026-12-20）：任务规格必须**在 pre_plan 之前**清空——否则 pre_plan
        # 的 `_run_domains()` 会读到上一轮残留 spec.domain，把金融卡串进本轮
        # code/闲聊（域隔离 K4 被绕过）。本轮域事实走 `_qd_run_domains`。
        self._qd_task_spec = None
        # Phase A：pre_plan（每轮规划前；能力卡可注入/观测）
        _pblock, pinj = self._card_dispatch("pre_plan", task=task)
        # CR-3 修复（2026-12-17 审计）：pre_plan 的 ledger 工作记忆 inject 在 purge 后
        # 注入为 user 消息——本轮模型能看到外置工作记忆（此前 inject 全丢弃）。
        if _pblock:
            # pre_plan block（active 卡拦截规划）：注入拦截文本供本轮规划吸收
            self.add_message("user", str(_pblock))
        if pinj:
            self.add_message("user",
                "【工作记忆注入】\n" + pinj + "\n"
                "以上为外置工作记忆参考——据当前任务选取有用条目，不重复上面已记录的探索；"
                "以本轮工具取数为准。")
        # H10 修复（2026-12-17 审计）：三**成本计数器**（tokens/steps_total/
        # tool_calls）**不在此处归零**——_run_inner 每回炉轮调用，开头清零 ⇒
        # 实际预算 = 标称 × QD_PLAN_ROUNDS（3 轮回炉 ⇒ 步数/工具上限放 3 倍）。
        # 它们按**请求**归零（chat→run 入口，见 run() 循环前）——回炉轮内累计，
        # 单 run 预算语义不被回炉放大。只有 `_steps_taken`（mimo 单轮预算）按轮归零。
        self._qd_run_ctx = RunContext()   # P4-1 步0：轮内断路器状态容器（每 run 新建，
        # 回炉重置=对象生命周期；替代 _qd_* 手工清零）
        self._qd_banned_tools = {}      # 工具失败熔断（每 run 重置，run 级留 agent）
        self._qd_format_streak = {}     # 参数级失败连败计数（每 run 重置）
        # Step 0（2026-12-13）：技能偏离计数此前不在重置块里 → 跨轮累计，
        # 第二次偏离即提前熔断（评审实测）。这里按 run 清零；declared_calls
        # 在 qd_service._run_sync 预选前清零（它由 prefetch 注入，不能在此清）。
        self._qd_deviation_count = {}
        self._qd_budget._maybe_turn_compact()   # F12 轮界主动压缩（fail-open 见 BudgetService）
        self.tool_call_errors = []
        self.current_plan = None       # 计划是 per-run 的（与步数同生命周期）
        self._qd_task_mode = "数据"    # 任务类型（方法论|数据）：方法论轮走轻路径
        self._qd_future_date_notified = False  # 日期编造纠偏（每 run 至多一次）
        self._qd_step_wrapup_notified = False   # 步数将尽收尾守卫（每 run 至多一次）
        self._qd_uncovered = None      # 本轮闭合核对发现的未覆盖 deliverable（供案例记忆）
        self._qd_continuation_used = False  # 交付核对续跑闸（每轮至多一次）
        self._qd_plan_touched = False   # update_plan 是否被模型用过（每轮重置）
        self._qd_run_ctx.tool_fail_streak = {}     # 同工具连续失败计数（每轮重置）
        self._qd_run_ctx.tool_fail_notified = {}    # 本轮已提示过的工具（防反复骚扰）
        self._qd_run_ctx.bash_streak = 0                  # bash 螺旋断路器（每轮重置）
        self._qd_run_ctx.bash_spiral_notified = False     # 本轮已断路提示（每轮至多一次）
        self._qd_run_ctx.last_tool = ""                   # 连续同名工具追踪（换参螺旋断路·每轮重置）
        self._qd_run_ctx.last_tool_streak = 0
        self._qd_run_ctx.spiral_notified = set()        # 每轮重置（容器字段）
        self._qd_forge_mode = False               # 模式 F 锻造轮（每轮重置；plan_mode==F 才置真）
        self._qd_forge_key = ""                    # R5 去重键（本 run 的 F 锻造请求指纹）
        self._qd_forge_gap = ""                    # 本 run 缺口文本（供 record_forge digest）
        if not self._plan._plan_prerun_done():   # skill 进预选：service 已预跑 reset+预选（技能提示必须先于 prefetch）⇒ 跳过；这里再 reset 会清掉预选激活成果
            self._tool_face.reset_run_activation()     # 按 run 清空按需层激活（防跨 run schema 泄漏）
            # 工具预选：必须在 tool_map / tool_availability 渲染**之前**跑，
            # 否则地图里看不到刚被点名激活的工具，模型会以为还得先去 search。
            self.last_plan_report = self._plan._run_external_plan(task)
        # 技能搬运：plan 层产出 skill 级规划文本（去 JSON 骨架）。
        # 2026-12-07 架构裁定：plan 层=选/生成 skill，主 agent=按 skill 干活。
        # plan_text 即本轮 skill 内容（有 skill 选 skill，无 skill 出动态 skill）。
        # 主 agent 只认 skill：skill 给什么就做什么，不考虑问题与答案的关系。
        _rep = self.last_plan_report or {}
        # R4（机器强制 S）：上一轮锻造出新技能 ⇒ 本轮**不重判模式**，直接按 S 用新技能交付
        #   （造→必然用，不依赖 LLM 是否愿再选；plan_text 不贴，避免手册冒充）。
        _force_s = getattr(self, "_qd_force_s_name", "")
        if _force_s:
            _rep = dict(_rep)
            _rep["plan_mode"] = "S"
            _rep["skill"] = _force_s
            self._qd_force_s_name = ""
        _plan_text = str(_rep.get("plan_text") or "").strip()
        _skill = str(_rep.get("skill") or "").strip()
        _plan_mode = str(_rep.get("plan_mode") or "").strip()
        # 任务类型（2026-12-10 架构修复）：方法论轮走轻路径——execute_action 门控
        # 数据工具、交付核对豁免回炉；漏声明默认数据（安全默认）。
        _task_mode = str(_rep.get("task_mode") or "").strip() or "数据"
        _refs = [str(x).strip() for x in (_rep.get("reference_skills") or []) if str(x).strip()]
        _goal = str(_rep.get("goal") or "").strip()
        _dels = [str(d).strip() for d in (_rep.get("deliverables") or []) if str(d).strip()]
        # R5 指纹去重：同一(规范化query + 参考集 + 缺口)已锻造过 ⇒ 直接 S 复用既有技能，不再重复锻造/增殖。
        #   仅在 plan_mode==F 时查；命中即把本轮模式改成 S（用命中技能名），跳过锻造轮。
        self._qd_forge_gap = ""
        try:
            import re as _re5
            _gm5 = _re5.search(r'##\s*缺口\s*\n(.+?)(?:\n##|\Z)', _plan_text or "", _re5.S)
            if _gm5:
                self._qd_forge_gap = _gm5.group(1).strip()[:400]
        except Exception:
            pass
        # Phase A：plan_lint 必须在 refs/goal/缺口解析后派发；query 与 F 锻造去重共用同一变量。
        _dedup_q = str(getattr(self, "last_user_query", "") or "") or _goal
        # P3-1（2026-12-19）：inject 此前整包丢弃（返回值未接收）——与 pre_plan 同口径
        # 注入为 user 消息；当前 route 卡只发 advise(宿主已消费)/metric，行为不变。
        _, _plinj = self._card_dispatch(
            "plan_lint", report=_rep, task=task, query=_dedup_q,
            reference_skills=_refs, gap=self._qd_forge_gap)
        if _plinj:
            self.add_message("user", _plinj)
        self._qd_forge_key = ""
        if _plan_mode == "F":
            try:
                from .chain.skill_forge import forge_key, lookup_forge
                self._qd_forge_key = forge_key(_dedup_q, _refs, self._qd_forge_gap)
                _hit = lookup_forge(self._qd_forge_key)
            except Exception:
                _hit = None
            if _hit and str(_hit.get("skill_name") or "").strip():
                # 去重命中：本轮直接 S 复用既有技能，不再锻造
                _reuse = str(_hit.get("skill_name")).strip()
                _rep = dict(_rep)
                _rep["plan_mode"] = "S"
                _rep["skill"] = _reuse
                _plan_mode = "S"
                _skill = _reuse
            else:
                # 未命中：受限内联锻造（参考正文内联+禁工具+单次出 SKILL.md），不依赖 agent 自由发挥跑偏
                _new = self._forge_round_inline(_refs, self._qd_forge_gap, _dels)
                if _new:
                    self._qd_forged_name = _new
                    self._qd_uncovered = list(_dels or ["（锻造轮禁答，下一轮按其交付）"])
                    return "Idle", ("【锻造完成】已锻造技能 `%s`，覆盖本任务缺口；"
                                    "下一轮按其复用交付。" % _new)
                # 锻造失败 fail-open：退常规规划（本轮按 G 交付），不空转
                _rep = dict(_rep)
                _rep["plan_mode"] = "G"
                _plan_mode = "G"
        if _plan_text or _goal or _dels or _skill:
            self._qd_task_spec = {"goal": _goal, "deliverables": ([] if _plan_mode == "F" else _dels),
                                  "plan_text": _plan_text, "skill": _skill}
            _domains = _rep.get("domains")
            if isinstance(_domains, (list, tuple)) and _domains:
                _doms = [str(d).strip() for d in _domains if str(d).strip()]
                if _doms:
                    # 多域：存全量（delivery/证据等按域策略判定）；domain 保留首个
                    # 兼容单域消费者（历史代码只认 spec["domain"]）。
                    self._qd_task_spec["domains"] = _doms
                    self._qd_task_spec["domain"] = _doms[0]
            self._qd_task_mode = _task_mode
            lines = []
            if _skill:
                # 模式 S（有现成技能）：主 agent 只认技能，**不贴 plan_text 手册**——
                # plan_text 在“有技能”时是越界产能，贴它=手册冒充技能→双流水线。
                lines.append("【技能·本轮】（用下面指定的技能干活；技能给什么就做什么，"
                             "勿手工重跑该技能内部步骤）")
                lines.append(
                    "- 执行型（技能卡片「声明工具」含 run_skill、标「执行型」）⇒ 调 "
                    "`run_skill(name=%r, arguments='{}')`（**不给 fn** ⇒ 走技能默认入口，勿写死 run；"
                    "非 run 入口技能如 predict_market/analyze 靠此生效），按返回包 "
                    "report_guide/market/boards/top/rest 直接写结论，"
                    "**禁止**对技能已产出的标的再逐一调重复取数工具重验、"
                    "禁止手工重跑其内部取数（技能返回即全部证据）。" % _skill)
                lines.append(
                    "- 方法论型（未标执行型）⇒ `read_skill(name=%r)` 读正文，按正文方法执行。" % _skill)
            elif _plan_text:
                # 模式 G（无现成技能）：plan_text 即本轮新造 skill 正文，注入执行。
                # 渐进披露（2026-12-11）：超大规划（> QD_PLAN_BODY_CAP）不整篇灌——
                # 技能 _skill_block 早有此机制（场景+小节清单+按需读路标），plan_text
                # 此前漏接：回测框架级规划 3k+ 字每轮重复注入，挤执行器上下文、抬
                # 压缩水位。存盘 tmp/plan_body_*.md + 场景段内联 + 小节清单外列，
                # 执行到对应节时 read 全文。小规划零成本（逐字不变）。
                _cap = _safe_env_int("QD_PLAN_BODY_CAP", 2200)
                if len(_plan_text) > _cap:
                    import uuid as _uuid
                    _p = os.path.join(
                        os.path.dirname(os.path.abspath(__file__)),
                        "tmp", f"plan_body_{_uuid.uuid4().hex}.md")
                    try:
                        os.makedirs(os.path.dirname(_p), exist_ok=True)
                        with open(_p, "w", encoding="utf-8") as _fh:
                            _fh.write(_plan_text)
                        self._qd_plan_body_paths.append(_p)
                    except Exception:
                        _p = ""   # 存盘失败 ⇒ 退回全量注入（fail-open，不断链）
                    _secs = re.split(r"(?m)^##\s*", _plan_text)
                    _head = (_secs[0].strip() if _secs else "")[:600]
                    _titles = [s.splitlines()[0].strip()
                              for s in _secs[1:]
                              if s.splitlines() and s.splitlines()[0].strip()][:24]
                    lines.append(
                        "【技能·本轮·大规划分节披露】（本轮生成的技能；"
                        "场景与交付要求是硬判据，终审逐条核对）")
                    if _head:
                        lines.append(_head)
                    lines.append(
                        f"[技能大纲] 正文共 {len(_plan_text)} 字符、分 "
                        f"{len(_titles)} 节：{'；'.join(_titles) or '（无小节）'}\n"
                        + (f"[按需读取] 执行到对应步骤时用 "
                           f"read(file_path=\"{_p}\") 读全文小节。"
                           if _p else
                           "[按需读取] 正文过长且存盘失败，按上下文小节标题依序展开。"))
                else:
                    lines.append("【技能·本轮】（本轮生成的技能；skill 给什么就做什么，"
                                 "步骤顺序可按数据实况调整；交付要求是硬判据，终审逐条核对）")
                    lines.append(_plan_text)
            elif _goal:
                lines.append(f"goal={_goal}")
            if _dels and _plan_mode != "F":   # 锻造轮禁答：不列用户交付要求（否则 agent 会去交付而非锻造）
                lines.append("交付要求（交付时须逐条覆盖）：")
                lines += [f"  {i}. {d}" for i, d in enumerate(_dels, 1)]
            # 自适应步数预算：仅模式 G 的「## 执行阶段」按步数放大。
            # 2026-12-23：原正则只认 `### N.`，而 G 模板实际输出 `1.`（task_plan.yaml
            # 执行阶段示例），恒不命中 ⇒ 预算从未放大。改为限定执行阶段段落、兼容
            # `1.` 与 `### 1.` 两种写法（模型两种都会写）。
            import re as _re
            _stage = _re.search(r'^##\s+执行阶段\s*$(.*?)(?=^##\s+|\Z)',
                                _plan_text or '', _re.M | _re.S)
            _step_count = 0 if (_skill or not _stage) else len(
                _re.findall(r'^\s*(?:#{2,4}\s*)?\d+\.', _stage.group(1), _re.M))
            # 放大条件 = 用户**未显式**设 QD_STEP_LIMIT（`step_limit_explicit`）。
            # 不能用 `_qd_step_limit_orig <= 0`：默认档会被 MAX_TOOL_ROUNDS 填成正数，
            # 该判据恒不成立（2026-12-23 实测）。
            if _step_count > 0 and not getattr(self.config, "step_limit_explicit", False):
                # 上限放宽（2026-12-11）：24 → 48（env 可调）——大规划 3k 字
                # 场景（回测框架级）按旧上限 3×步骤+2 会被腰斩；倍数同步 3→4。
                self.config.step_limit = min(
                    _safe_env_int("QD_PLAN_STEP_CAP", 64),
                    _safe_env_int("QD_PLAN_STEP_MULT", 5) * _step_count + 4)
            # 派遣纪律只在模式 G（手工取数）下下发；模式 S 由技能内部处理，勿再催手工 runner。
            # 方法论轮同样不下发（2026-12-10）：不取证、无批量取数，发了就是催模型去取数。
            if (not _skill and not getattr(self, "_qd_forge_mode", False)
                    and _task_mode == "数据"):
                lines.append("【派遣纪律】多标的/多板块的批量取证：**先由你把取数代码段写好**"
                             "（runner 的 batch.json 或一条完整命令），**直接走 runner 批执行**"
                             "（自包含：目标+代码段+期望输出形状），回报成功/部分失败/中断；"
                             "父循环只收结论做汇总。"
                             "不要在对话里逐票串行调十几次取数工具——那会把上下文滚到"
                             "上限、半途被截断。**双合并**：多标的 codes 逗号一次传完，"
                             "多工具合进一次 runner 批调用（@batch.json）。"
                             "【子任务契约】批内单工具连败 2 次即停、如实回报错误，"
                             "**禁止**转读源码/翻目录排查——那是 15 分钟级螺旋"
                             "（实测 grep 螺旋把上下文滚到 91k）；改代码/换策略/重试"
                             "一律由你（主 agent）决定。")
            # P1-b（2026-12-19）：计划回流——本轮技能/计划以 **assistant 身份**在场，
            # 紧跟一条 user「按此执行」做角色切换（对齐 smolagents `memory.py:174-183`：
            # 计划若只以 user 消息贴入，模型容易把它当"用户的要求"继续复述，而不是
            # "自己承诺过的清单"去逐条清账）。只注入一次，不按 interval 重复；
            # `QD_PLAN_REFLOW=0` 回退旧行为（单条 user 消息，逐字不变）。
            _plan_msg = "（技能·本轮）\n" + "\n".join(lines)
            if _safe_env_int("QD_PLAN_REFLOW", 1):
                self.add_message("assistant", _plan_msg)
                self.add_message("user", control_message(
                    M_PLAN_EXEC,
                    "现在按上面的技能/计划执行（步骤顺序可按数据实况调整）；"
                    "交付前逐条核对交付要求，未获取的维度如实标注。"))
            else:
                self.add_message("user", _plan_msg)
        if self.trace is not None:
            try:
                self.trace.emit("tool_plan", **self.last_plan_report)
            except Exception:
                pass
        # 技能卡片 ↔ 工具激活解耦：prefetch 注入执行型技能时，分发卡片
        # 点名 `run_skill`，但它是按需工具、预选看的是剥掉注入后的原始问题 ⇒ 预选不点它
        # ⇒ 模型要白花一轮 `search_resources` 才发现（实测 trace step1）。这里把卡片点名的
        # 工具在**预选之后**以 declared 优先级激活（F24：高于预选/域兜底，不被顶掉），且必须在
        # tool_map / tool_availability 渲染之前 —— 否则地图里看不到，又得去 search。
        _force = list(getattr(self, "prefetch_force_tools", None) or [])
        if _force:
            try:
                act = self.activate_tools(_force, source="declared")
                self.last_plan_report["skill_force"] = list(
                    act.get("activated", [])) + list(act.get("already", []))
            except Exception as e:
                logger.debug("[preselect] 技能点名工具激活失败(fail-open): %s", e)
            finally:
                self.prefetch_force_tools = []
        # ★ F9：system 每会话只 seed 一次（mimo base.py:213）即永久冻结
        #   ⇒ now/tool_map 若留 system 则自 turn2 起陈旧；改注入本轮 task（每轮新进）。
        #   tool_availability 进程内不变，仍留 system（helper 内仅首个 run 算一次）。
        # ★ F23：collector 先于动态上下文建，否则注入头污染 user_query/pairs（实测 42 条）
        self._collector = self._aftercare._make_collector(task)
        task = self._tool_face._dynamic_context_text(task)
        _calib = ""
        try:
            from .chain.weight_hints import snapshot as _ws
            _dc = (_ws() or {}).get("domain_calib") or {}
            _dom = str((getattr(self, "_qd_task_spec", None) or {}).get("domain") or "").strip()
            _dm = _dc.get(_dom) if _dom else None
            if _dm is not None:
                try:
                    _v = float(_dm)
                except (TypeError, ValueError):
                    _v = None
                if _v is not None and 0 <= _v <= 1:
                    _calib = (
                        "【校准参考】你对%s历史预测的概率校准可靠度约 %.0f/100"
                        "——结论给置信度时按此校准（校准质量非胜率，历史统计窗口参考）。"
                        % (_dom, _v * 100))
        except Exception:
            pass
        if _calib and isinstance(task, str):
            task = task + "\n\n" + _calib
        if self.trace is not None:
            # 当轮下发面（装配已完成）；带逐工具 token ⇒ 归档可直接算本轮 schema 成本
            try:
                self.trace.emit("tool_face_ready", **tool_face_snapshot(self))
                self.trace.run_start(self, task if isinstance(task, str) else str(task))
            except Exception:
                pass
        # mimoagent 原版契约：run() → (status, message)
        status, message = super().run(task, **kwargs)
        # P1-1（2026-12-19）：内核 loop.run() 把 TerminatingException 的**类名**当
        # status 返回（kernel/loop.py `return type(e).__name__, str(e)`）。
        # "_ProbeInterrupt" 必须在源头归一为 RunStatus.INTERRUPTED：否则它会穿透
        # run() 的「非 Idle ⇒ 回炉」判定，用户停止后再白付一轮完整预选，最终把
        # "[run_error] ..." 当答复返回并写进 assistant 记忆。
        if status == _ProbeInterrupt.__name__:
            status = _RunStatus.INTERRUPTED.value
        # 空结果兜底：LimitsExceeded 空文案（步数耗尽）/ reasoning-only
        # 空回复 / 网关截断，分别处理：截断给可读文案；空回复轻推一次补结论（带独立预算）。
        msg_text = (message or "").strip()
        if status == "LimitsExceeded" and msg_text == "":
            status, message = self._step_limit_summary_turn(
                "（本轮达到步数上限被截断——请把问题拆小分步重试）")
        elif is_budget_wrapup(msg_text):
            # 成本熔断：控制文案不是结论 —— 冻结预算 + 禁用工具，强制一次
            # 纯文字收尾，把已取到的数据变成部分结论；失败才退回控制文案。
            status, message = self._budget_summary_turn(msg_text)
        elif msg_text in ("", "Empty assistant response"):
            # 只归零**步数**：轻推轮给独立预算，不跟主轮抢。
            # 成本计数器（_qd_run_tokens/_qd_run_steps_total/_qd_run_tool_calls）**不动** ——
            # 累计步数仍受 run_step_cap 约束，工具调用仍受 AGENT_RUN_TOOL_CALL_BUDGET
            # 约束（单 run token 熔断线  已删，token 仅观测不构成闸）。
            self._steps_taken = 0
            status, message = super().run("请用文字直接给出本轮结论（不要再调用工具）。")
            if not (message or "").strip():
                status, message = "empty", "（模型未返回文字内容，请重试或换个问法）"

        # TODO(结果格式化)·**已摘除**，原因：延迟
        # 这里原先挂 `formatters/`（FinanceFormatter 等）。实测它每次答复后**多发一整轮
        # LLM 生成**：稳态 11.7s、首次 21.9s（对比：resolver 95ms、weight_hints 命中缓存 0ms）
        # ⇒ 它一个人占了新增延迟的 99%。而它只是"整理排版"，失败可用原文，不值得用
        #   一轮生成去换。 用户裁定**去掉**（旧实现见 del/agent_formatters_20261001/）。
        # 将来若要捡回来，先满足这三条再接：
        #   ① 必须有超时（全局 llm 实例默认 timeout=180s，无兜底）；
        #   ② 必须用轻量模型 + max_tokens 上限，不能走主模型；
        #   ③ 必须是**可选的**（用户显式要报告时才格式化），不能默认每次都跑。
        # 搜索本标记可定位。
        # TODO(阶段验收)·标记，暂不实现
        # 旧系统在 execute↔finalize 之间插 verify 节点做**阶段验收**（每阶段打分、
        # 部分达标保留、不达标回炉一次），随 nodes.py 退役消失。
        # 现状：grounding gate 覆盖数字溯源与禁用承诺，阶段粒度的是否达标无人判。
        # 用户裁定：**暂不实现**——当前未观察到偏差较大的结果，
        # 且阶段验收的价值主要在"多轮大循环的大项目"里（单轮短任务加了只增成本）。
        # 将来要做的落点就在这里（formatter 之后、grounding 之前），判据与埋点见
        # docs/AGENT_DESIGN_v2_20261001.md §阶段验收（暂缓）。搜索本标记即可定位。
        # 模式 F（锻造轮·禁答）：本轮只造技能、不交付。抽 SKILL.md → 发布(块4 同款跨进程锁) →
        #   禁答并促回炉（置 _qd_uncovered 让 run() 在第2轮按新技能/改选重规划）。
        if getattr(self, "_qd_forge_mode", False):
            import re as _re_f2
            from .chain.skill_forge import extract_skill_md, publish_forged_skill
            _pub = {"ok": False, "status": "no_skill_block"}
            _skmd = extract_skill_md(message)
            if _skmd:
                _nm = _re_f2.search(r'^---[\s\S]*?^name:\s*([A-Za-z0-9_-]+)', _skmd, _re_f2.M)
                _sid = _nm.group(1) if _nm else ""
                if _sid:
                    try:
                        from .chain.store import acquire_run_lock, release_run_lock
                        from .chain.skill_brewer import _BREW_LOCK_NAME, _BREW_LOCK_TTL
                        if acquire_run_lock(_BREW_LOCK_NAME, _BREW_LOCK_TTL):
                            try:
                                _pub = publish_forged_skill(
                                    skill_id=_sid, skmd=_skmd,
                                    sample_name="", active_infos=None)
                            finally:
                                release_run_lock(_BREW_LOCK_NAME)
                        else:
                            _pub = {"ok": False, "status": "locked"}
                    except Exception as _e:
                        _pub = {"ok": False, "status": "publish_error",
                                "issues": [f"{type(_e).__name__}: {_e}"]}
            if _pub.get("ok"):
                message = ("【锻造完成】已登记技能 `%s`，覆盖本任务缺口；"
                           "下一轮按其复用交付。" % _sid)
                self._qd_forged_name = _sid   # R4：记名，供 run() 下一轮机器强制 S
                # R5：登记锻造指纹（同 query+参考集+缺口 下次直接 S 复用，不再重造）。
                try:
                    from .chain.skill_forge import record_forge
                    record_forge(getattr(self, "_qd_forge_key", ""), _sid,
                                 provenance="forged", reference_skills=_refs,
                                 gap_digest=(getattr(self, "_qd_forge_gap", "") or "")[:120])
                except Exception:
                    pass
            else:
                message = ("【锻造轮】未产出可用技能（%s）；下一轮改走常规规划交付。"
                           % str(_pub.get("status") or "fail"))
            self._qd_uncovered = list(_dels or ["（锻造轮不交付，需下一轮交付）"])
            status = "Idle"
            return status, message
        # 用户显式字数是最终交付契约，在 grounding 前先完成一次无工具压缩。
        status, message = self._enforce_output_length(status, message)
        # 溯源 + 合规收尾；异常结束状态不做重写（见 GroundingService）。
        status, message = self._grounding._run_grounding_gate(
            status, message, run_rewrite=super().run)

        #  证据审查回合()
        # grounding 通过后追加一次轻量反问（只审证据强度，不改写正文；异常状态
        # truncated/empty/budget_wrapped/step_wrapped/grounding_failed 不做——主链已处理）。
        # 默认开，env QD_EVIDENCE_REVIEW=0/off/false/no 才关。
        # 2026-12-18 用户裁定：hold **只加标注**（`_label_hold`），不再二次重写/隐藏
        # ——旧重写链只看到 corpus[:1500] 且成功率 24%，让 97 次交付退化成固定文案。
        # P1-2：状态字面量收敛 RunStatus 单源
        if status not in (_RunStatus.TRUNCATED.value, _RunStatus.EMPTY.value,
                         _RunStatus.BUDGET_WRAPPED.value, _RunStatus.STEP_WRAPPED.value,
                         _RunStatus.GROUNDING_FAILED.value, _RunStatus.INTERRUPTED.value,
                         _RunStatus.ERROR.value):
            # §12 A+C（2026-12-16）：消费结构化 verdict；证据摘要按条目+数值行选取。
            _evidence = self._grounding._evidence_digest()
            _review = self._grounding._run_evidence_review_call(message, _evidence)
            _verdict = _review.get("verdict") if isinstance(_review, dict) else "unknown"
            if _verdict == "hold":
                message = _label_hold(
                    message, str(_review.get("reason") or ""),
                    compact=bool(getattr(self, "_qd_output_char_limit", 0)))
            # 埋点：每次自审落 evidence_review trace 事件。
            try:
                self.trace.emit("evidence_review", **{
                    "verdict": _verdict,
                    "reason_head": str(_review.get("reason") or "")[:80],
                    "delivered": "labeled" if _verdict == "hold" else "skipped",
                    "digest_chars": len(_evidence),
                })
            except Exception:
                pass
        # 最终口径含系统短标签；grounding 重写等后续路径也不得绕开用户硬上限。
        _max_out = int(getattr(self, "_qd_output_char_limit", 0) or 0)
        if _max_out > 0 and len(str(message or "").strip()) > _max_out:
            status = _RunStatus.TRUNCATED.value
            message = "输出未满足用户指定的 %d 字上限，未交付超长草稿。" % _max_out
            if self.trace is not None:
                try:
                    self.trace.emit("output_length_check", verdict="truncated_final",
                                    max_chars=_max_out)
                except Exception:
                    pass
        # ① 结果先出：收尾链转后台（C3P 实测 80~155s，原先用户干等）；细节见
        #   `qd_aftercare._spawn_tail`，QD_TAIL_ASYNC=0 回退同步。
        # ★ 收尾移到 `run()` 的 plan 循环**之后**（多轮 run 只收尾一次，
        #   否则每轮回炉都会重复写案例/决策树）。
        return status, message

    def _forge_round_inline(self, refs, gap, dels) -> str:
        """受限内联锻造：参考正文内联 + 禁工具 + 单次 model.query 产 SKILL.md → 发布/登记。

        返回新技能名；失败返回 ""（调用方 fail-open 退 G）。不跑 agent 工具回路——避免 agent
        读了参考后跑偏去抓数据交付、而非产 SKILL.md（真链实测根因）。
        """
        try:
            from .chain.skill_forge import (build_forge_contract, extract_skill_md,
                                            publish_forged_skill, record_forge)
            import re as _r
            refs = [str(r).strip() for r in (refs or []) if str(r).strip()]
            sk = getattr(self, "skills", None)
            bodies = []
            for r in refs:
                b = ""
                try:
                    b = (sk.get_body(r) if sk else "") or ""
                except Exception:
                    b = ""
                bodies.append("=== 参考技能「%s」正文（已内联，禁止再 read_skill）===\n%s" % (r, b[:2500]))
            contract = build_forge_contract(
                user_query=str(getattr(self, "last_user_query", "") or "")[:400],
                reference_skills=refs, gap=gap or "", deliverables=dels or [])
            msgs = [
                {"role": "system", "content": "你是技能锻造器。参考技能正文已内联在用户消息，"
                 "**禁止调用任何工具（含 read_skill）**；严格按锻造契约产出完整 SKILL.md"
                 "（frontmatter + 正文），放在 ```skill 围栏内作为唯一输出。"},
                {"role": "user", "content": contract + "\n\n" + "\n\n".join(bodies)},
            ]
            resp = self.model.query(msgs)
            text = resp.get("content", "") if isinstance(resp, dict) else getattr(resp, "content", "")
            if isinstance(text, list):
                text = "".join(str(getattr(p, "text", p)) for p in text)
            skmd = extract_skill_md(text)
            if not skmd:
                return ""
            m = _r.search(r'^---[\s\S]*?^name:\s*([A-Za-z0-9_-]+)', skmd, _r.M)
            sid = m.group(1) if m else ""
            if not sid:
                return ""
            # 块4 同款跨进程锁包住发布+登记（锁不可用 ⇒ fail-open 直发）
            pub = {"ok": False}
            _lockname = None
            try:
                from .chain.store import acquire_run_lock, release_run_lock
                from .chain.skill_brewer import _BREW_LOCK_NAME, _BREW_LOCK_TTL
                _lockname = _BREW_LOCK_NAME
                if acquire_run_lock(_BREW_LOCK_NAME, _BREW_LOCK_TTL):
                    try:
                        pub = publish_forged_skill(skill_id=sid, skmd=skmd,
                                                   sample_name="", active_infos=None)
                    finally:
                        release_run_lock(_BREW_LOCK_NAME)
                else:
                    return ""
            except Exception:
                pub = publish_forged_skill(skill_id=sid, skmd=skmd, sample_name="", active_infos=None)
            if not pub.get("ok"):
                return ""
            try:
                record_forge(getattr(self, "_qd_forge_key", ""), sid, provenance="forged",
                             reference_skills=refs, gap_digest=(gap or "")[:120])
            except Exception:
                pass
            return sid
        except Exception:
            return ""

    def trace_prefetch(self, report: dict) -> None:
        """预取留痕（2026-10-01）：把"本轮注入了哪些上下文块"落 trace。

        【解决什么】此前调"为什么它会这么说"只能靠猜 —— 记忆近史/技能正文/RAG 命中
        到底注没注、注了多少字、为什么被闸门拦掉，全都无痕。加这一条事件后，
        合谋类问题（被旧话题带偏、技能误命中）从小时级排查降到分钟级。
        """
        self.last_prefetch_report = report or {}
        if self.trace is None:
            return
        try:
            self.trace.emit("prefetch", **self.last_prefetch_report)
        except Exception:
            pass

    # _maybe_format_result（formatters/ 接线）已于  摘除
    # 原因：每次答复多发一整轮 LLM（实测稳态 11.7s），用户裁定去掉。
    # 实现归档在 del/agent_formatters_20261001/；恢复前先读 `_run_inner` 里那个
    #   TODO(结果格式化) 标记的三条前置条件（超时 / 轻量模型 / 可选触发）。
