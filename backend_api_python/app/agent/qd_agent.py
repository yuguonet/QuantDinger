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
║   qd_preselect.py  工具预选（点名 + lint + 域兜底）                     ║
║   qd_tool_face.py  工具注册 / 分层 / 激活 / 预热 / 地图                 ║
║   qd_aftercare.py  收尾旁路（轨迹 / 追责 / C3P / 案例记忆）              ║
║   qd_grounding.py  数字溯源门                                          ║
║                                                                        ║
║ ★ 组装方式是 **mixin**：`QDAgent(ToolFace, Preselect, Guard, Budget,    ║
║   Aftercare, Grounding, MimocodeAgent)`。MRO 里所有 mixin 必须排在       ║
║   MimocodeAgent **之前**，否则 `ToolFaceMixin._build_tool_registry` 的   ║
║   `super()` 碰不到 mimo 原版 ⇒ 工具面空掉且**不报错**。                 ║
║   守这条的是 tests/test_v6_qd_agent_split.py::test_mro_places_mixins_…  ║
║                                                                        ║
║ ★ 本文件对外 re-export 的名字（`qd_service` 从这里转给 `message_queue`） ║
║   不能动：QDAgent / QDAgentConfig / hooks 四件套 / _QD_COMPACT_NOTES。   ║
╚════════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations

import logging
import os
import time as _time
from typing import Any, Callable
from abc import ABCMeta

# ⚠ 本模块**没有**沿用项目 `from log import logger` 的写法：cli 直跑与单元测试两种
# 入口下 `log` 不一定在 sys.path，一旦缺失就是 NameError（2026-10-01 实测：新增的
# 上下文窗口校验分支在 smoke test 7 里以 NameError("name 'logger' is not defined")
# 静默炸掉，而该分支本该是 fail-open 的）。标准 logging 在任何入口都成立。
logger = logging.getLogger(__name__)

from . import mimo_boot

from mimoagent.agents.mimocode.mimocode_agent import MimocodeAgent
from .audit.trace_adapter import TraceAdapter
# 工具面快照（T1/T2 埋点）：纯计算函数，写 trace 仍走 trace.emit
from .trace_collector import tool_face_snapshot

# ── 职责模块（详见文件头拆分表）──────────────────────────────────
from .qd_config import (QDAgentConfig, CORE_TOOL_DOMAINS, _QD_COMPACT_NOTES,
                        _compaction_threshold, compute_run_step_cap,
                        is_transient_control, is_budget_wrapup)
from .qd_hooks import _ProbeInterrupt, _hooks_now, bind_run_session, register_run_hooks, unregister_run_hooks
from .qd_tool_face import warmup_tool_face, ToolFaceMixin
from .qd_preselect import PreselectMixin
from .qd_guards import GuardMixin
from .qd_budgeting import BudgetMixin
from .qd_aftercare import AftercareMixin
from .qd_grounding import GroundingMixin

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

# 成本熔断后的一次性收尾 prompt（P0 修复，2026-10-14）。
# ★ 必须**以预算提示前缀开头**：它会被当作 user 消息追加进 self.messages，
#   下一轮开头由 `_purge_transient_control` 清掉（否则残留污染下一轮）。
# 搜索 `_budget_summary_turn` 可定位消费点。
# 2026-10-14 外置 prompts/wrapup.yaml（与 budget 路径合二为一减少冗余）；
#   前缀「（本轮已触及成本上限」不可删。
from .prompts import load_prompt_doc as _load_prompt_doc
_WRAPUP_SUMMARY_PROMPT = _load_prompt_doc("wrapup")["summary"]

# ── 结构化闭合核对（2026-12-04）────────────────────────────────────────
# 【为什么】框架此前唯一的收尾校验是 grounding（数字溯源）——散文式回答
#   （不含可溯源数字）可以直接通过。预选 LLM 产出的 deliverables 是结构化
#   任务规格，但从未被消费。核对做成：最终文本对 deliverables 逐条做词面
#   覆盖判定，未覆盖即续跑。判定是抽象的（通用词表+标识串），领域词零硬编码。
_DELIVERY_CHECK_PROMPT = (
    "（交付核对）你的上一轮回答未覆盖任务规格中的以下交付要求：{items}。"
    "请补交付后收尾；环境描述只是铺垫，不构成任务完成。"
)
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


# 逐条交付判定（2026-12-04 评审切片 P0-1 收尾，署名：Loomy agent）：判据
# 迁至 utils/delivery_coverage（纯函数零重依赖，可在无 mimoagent 环境单测；
# qd_agent 顶层 import 太重，纯函数放这里才能测）。迁出时判据**逐字不变**，
# 改判据语义请同时改 tests/test_delivery_coverage.py。
from .utils.delivery_coverage import (  # noqa: F401  _uncovered_deliverables 为兼容 re-export（step() 现走 delivery_verdicts 明细）
    _uncovered_deliverables, delivery_verdicts)


def _tool_fail_ban_enabled() -> bool:
    """工具失败熔断开关（2026-12-05 用户拍板：默认严格，1 次失败本轮禁用）。

    `QD_TOOL_FAIL_BAN=0` 回退旧行为（连败 ≥3 次提示一次）。
    """
    return str(os.getenv("QD_TOOL_FAIL_BAN", "1")).strip().lower() not in ("0", "false", "off")


def _actor_calls_cap() -> int:
    """actor 每 run 派遣上限（默认 3；0/负 = 不限）。

    Run M 实测：父 1 次 actor + 父子各自 bash 螺旋 = 成倍烧预算——上限防"派了
    收不回再派"。`QD_ACTOR_CALLS_MAX` 可调。
    """
    try:
        return max(0, int((os.getenv("QD_ACTOR_CALLS_MAX") or "3").strip()))
    except ValueError:
        return 3


class _CapabilityMeta(ABCMeta):
    """P2-9 能力注入表 metaclass。

    显式能力表(_CAPABILITY_MIXINS)取代"mixin 顺序隐式契约":class 创建时
    把表内 mixin 拼到 bases 前面(MimocodeAgent 仍是末位 base)——MRO 链
    与旧写法完全等价,但 mixin 顺序由表驱动,单文件可查、可单测。

    ★ 必须继承 ABCMeta,不能只继承 type——MimocodeAgent(BaseAgent(ABC))
    是 ABCMeta 后代;Python 3.10+ 派生类 metaclass 必须是 base metaclass 的
    非严格子类,type 不是 ABCMeta 的子类 ⇒ 直接继承 type 会触发
    `TypeError: metaclass conflict`(P2-9 落地时静态 lint 漏掉的真实运行期 bug)
    —— 真跑 import 时才暴露。

    红线:ToolFaceMixin._build_tool_registry 的 super() 必须可达
    MimocodeAgent 原版(否则工具面静默空掉)—— metaclass 拼 bases 时刻
    即把 caps 拼在 MimocodeAgent 之前, 该红线由表序 + metaclass 联合保证。
    """

    def __new__(mcs, name, bases, ns):
        caps = tuple(ns.get("_CAPABILITY_MIXINS", ()) or ())
        if caps:
            bases = (*caps, *bases)
        return super().__new__(mcs, name, bases, ns)


class QDAgent(MimocodeAgent, metaclass=_CapabilityMeta):
    """QuantDinger 执行核:mimoagent MimocodeAgent(MiMo Desktop 引擎)+ 金融域增强。

    ★ P2-9(2026-12-03):mixin 顺序从"class 定义参数隐式契约"改为"显式能力表
       _CAPABILITY_MIXINS" + metaclass 拼 bases, 链等价。本表每行一一对应一个
       职责 mixin, 调整顺序只动此表一处;tests/test_v6_qd_agent_split.py
       新守卫 test_capability_tables_* 锁序。
    """

    # ── 能力注入表(P2-9):每张表一一对应一个 mixin 类 ─────────────────
    # 顺序与原 mixin 继承完全一致:ToolFace → Preselect → Guard → Budget →
    # Aftercare → Grounding → (MimocodeAgent 在 metaclass 拼 bases 末位)。
    TOOLS_FACE = ToolFaceMixin
    PRESELECT = PreselectMixin
    GUARDS = GuardMixin
    BUDGET = BudgetMixin
    AFTERCARE = AftercareMixin
    GROUNDING = GroundingMixin
    _CAPABILITY_MIXINS = (TOOLS_FACE, PRESELECT, GUARDS, BUDGET, AFTERCARE, GROUNDING)

    def __init__(self, model, env, *, config_class: Callable = QDAgentConfig,
                 config=None, **kwargs):
        super().__init__(model, env, config_class=config_class, **kwargs)
        # config 实例透传（2026-12-05 P0-1）：上游只接受 config_class(**kwargs)，
        # 调用方拼好的实例（如 actor 子代理的 12 步封顶）无法直接传入 ⇒ 构造后
        # 覆盖。MimocodeAgent.__init__ 已按**默认** config 建了 antihack/semaphore，
        # 这里按新 config 重建，并摘掉拦截器列表里的旧 antihack 实例。
        if config is not None:
            self.config = config
            try:
                from mimoagent.agents.antihack import AntiHackGuard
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
        # ── 成本累计量（2026-10-12 P0）──
        # 按「请求」计：_run_inner 开头归零，重试轮**不**归零（见 _account_budget）。
        #
        # ⚠️ 命名红线（2026-10-12 血案）：`_run_tool_calls` **不能用** ——
        # mimoagent `DefaultAgent._run_tool_calls(tool_calls)` 是**方法**
        # （default.py:245；mimocode_agent.py:161 调用它）。这里若设成 int，
        # 实例属性会覆盖祖先方法 ⇒ 模型第一次调任何工具即
        # `TypeError: 'int' object is not callable`，整轮崩溃。
        # ⇒ 本项目自加的实例属性一律 `qd_` 前缀，与框架命名空间隔离。
        self._qd_run_tokens = 0
        self._qd_run_steps_total = 0
        self._qd_run_tool_calls = 0
        # 工具失败熔断（2026-12-05 用户拍板：严格，1 次失败本轮禁用）：
        # name → 失败摘要；actor 派遣计数（上限见 _actor_calls_cap）。每 run 重置。
        self._qd_banned_tools: dict = {}
        self._qd_actor_calls = 0
        self.trace = TraceAdapter(self.config.trace_dir or None) if self.config.trace_enabled else None
        # ── 工具分层台账（在 registry 建好后立刻快照）──
        # _defs_by_name：全量定义（按需激活时从此取）；_core_names：每轮必下发；
        # _activated：按需层已激活工具（F24 按来源优先级栈淘汰，见 qd_tool_face）
        self._defs_by_name: dict = {}
        self._all_defs: list = []
        self._core_names: list = []
        self._activated: list = []
        self.last_preselect_report: dict = {}
        # 压缩阈值兜底：dataclass default_factory 已算好，仅在显式传 None 时补。
        if not getattr(self.config, "compaction_threshold_tokens", None):
            self.config.compaction_threshold_tokens = _compaction_threshold()
        # 累计步数上限兜底（2026-12-04 修正）：显式 cap 优先；否则 step_limit>0
        # 才推成 step_limit+grace；step_limit=0（默认）⇒ 保持 0（不限制）——
        # 旧实现会凑出人造的 3 步上限（隐患）。推导见 qd_config.compute_run_step_cap。
        if not getattr(self.config, "run_step_cap", 0):
            self.config.run_step_cap = compute_run_step_cap(
                getattr(self.config, "step_limit", 0),
                getattr(self.config, "run_step_grace", 3), 0)
        self._sync_tool_tiers()
        if self.config.trading_confirm:
            self.add_action_interceptor(self._trading_confirm_guard)
        if self.config.danger_guard:
            self.add_action_interceptor(self._danger_guard)

    # ── 事件钩子：审计轨迹（闭环②）────────────────────────────
    def execute_action(self, action: dict) -> dict:
        """拦截器之前先跑中断探针（旧 _interrupt_probe 语义）。"""
        for probe in _hooks_now().get("probes") or ():
            try:
                probe()
            except Exception as e:
                if type(e).__name__ == "_UserInterruptError":
                    raise _ProbeInterrupt(str(e) or "user interrupted") from e
                raise
        # 分层 fail-open（2026-10-01）：模型可能直接点名了"已注册但本轮未激活"的按需
        # 工具（上一轮文档里见过名字/网关透传）。原版会抛 ToolException(Unknown tool)
        # 让它卡住重试；这里就地激活放行——多花一步 schema，好过整轮死胡同。
        name = action.get("tool", "")
        # ── 子代理墙钟自停（2026-12-05 P0-2 补全）──
        # actor 父侧 join(180s) 超时后，子线程是 daemon 且 hooks 已 reset（拿不到
        # 父探针）⇒ 不设 deadline 会在服务进程里继续烧（Run N：900s 超时里约 12.5
        # 分钟无日志，正是子线程/单步 bash 在后台）。子 agent 每次工具调用前自检，
        # 到点抛 _ProbeInterrupt（TerminatingException ⇒ 子 run 软收尾返回）。
        _dl = getattr(self, "_qd_deadline", None)
        if _dl is not None and _time.time() > _dl:
            raise _ProbeInterrupt("actor 子代理超过墙钟上限，已停止")
        # ── 工具失败熔断（2026-12-05 用户拍板：严格，1 次失败即本轮禁用）──
        # 任一工具本轮报错 ⇒ 之后本轮不再执行它，观测如实回显"该维度未获取"，
        # 模型被要求如实上报或改用其他工具。QD_TOOL_FAIL_BAN=0 回退旧"连败提示"。
        # 为什么不做偶发重试：Run K 实测同一失败空转重试可烧穿整轮预算。
        if _tool_fail_ban_enabled() and name in self._qd_banned_tools:
            _err = self._qd_banned_tools[name]
            if self.trace is not None:
                try:
                    self.trace.emit("tool_banned", tool=name, error=_err,
                                    step=self._steps_taken, rehit=True)
                except Exception:
                    pass
            return {"output": (f"[工具已熔断] {name} 本轮已失败（{_err}），不再调用。"
                               "请如实上报该维度未获取，或改用其他工具完成剩余工作。"),
                    "success": False,
                    "metadata": {"tool": name, "banned": True, "error": _err}}
        # actor 本轮派遣上限（2026-12-05）：Run M 实测父 1 次 actor + 父子各自
        # bash 螺旋 = 成倍烧预算。超限不再执行，促使其基于已取数据收口。
        if name == "actor":
            self._qd_actor_calls = getattr(self, "_qd_actor_calls", 0) + 1
            _cap = _actor_calls_cap()
            if _cap > 0 and self._qd_actor_calls > _cap:
                return {"output": (f"[actor 已达本轮派遣上限 {_cap} 次] 不要再派子代理——"
                                   "基于已取到的数据直接交付，未获取的维度如实标注。"),
                        "success": False,
                        "metadata": {"tool": name, "actor_cap": _cap}}
        # P0-2 收尾（2026-12-04 评审切片，署名：Loomy agent）：update_plan 触达
        # 标记——案例记忆的「计划未清账」只在模型**真的维护过计划**时才记。
        # 播种的 pending 清单在模型未触达时不构成失败信号（否则每个带工作流的
        # run 都会背一个假坑，污染案例记忆的失败标签）。标记在 _run_inner 每轮重置。
        if name == "update_plan":
            self._qd_plan_touched = True
        if (self.config.tool_tier_mode == "tiered" and name in self._defs_by_name
                and name not in self._core_names and name not in self._activated):
            self.activate_tools([name])
        t0 = _time.perf_counter()
        try:
            result = super().execute_action(action)
        except Exception as e:
            self._trace_tool(action, None, (_time.perf_counter() - t0) * 1000, error=str(e))
            raise
        self._trace_tool(action, result, (_time.perf_counter() - t0) * 1000)
        # 工具失败判定（2026-12-05 修正判据）：mimo `ToolOutput.to_dict()` 只有
        # output/success/metadata/media —— **没有 "error" 键**（旧实现判
        # result.get("error") 实际永不命中，连败提示从未触发过）。
        # 现判 success is False；成功调用不进球（也不再清 streak，熔断态不可解除）。
        _failed = isinstance(result, dict) and result.get("success", True) is False
        if _failed:
            _err = str(result.get("output") or "执行失败")[:200].replace("\n", " ").strip()
            if _tool_fail_ban_enabled():
                self._qd_banned_tools[name] = _err or "执行失败"
                if self.trace is not None:
                    try:
                        self.trace.emit("tool_banned", tool=name, error=_err or "执行失败",
                                        step=self._steps_taken, rehit=False)
                    except Exception:
                        pass
            else:
                # 旧行为（env 回退）：同工具连败 ≥3 ⇒ 注入一次"换策略"提示
                streak = (self._qd_tool_fail_streak.get(name, 0) + 1)
                self._qd_tool_fail_streak[name] = streak
                if streak >= 3 and not self._qd_tool_fail_notified.get(name, False):
                    self._qd_tool_fail_notified[name] = True
                    self._qd_tool_fail_streak[name] = 0
                    self.add_message("user",
                        f"（工具连败提示）工具 {name} 已连续失败 3 次。"
                        "请停止原样重试：换用其他工具、简化参数，或改用结构化参数形式。"
                        "同一失败反复重试不会得到不同结果。")
        # bash 螺旋断路器（2026-12-05 实测病灶）：父循环自己也能进 grep/cat
        # 螺旋——实测「明天买什么股」#13-#21 连续 9 次 bash（读源码/翻目录/cat
        # 全文），#21 单步输入 22k→54k，21 步 truncated。actor 子代理有墙钟
        # 超时，父循环此前只有步数上限（无过程保护）。连续 bash ≥4 ⇒ 注入
        # "停止探索"指令：阈值 4 给足 write batch.json + runner 批调用 + 读
        # 输出摘要的合法前奏；非 bash 工具调用即清零。每轮至多一次。
        if name == "bash":
            streak = (getattr(self, "_qd_bash_streak", 0) + 1)
            self._qd_bash_streak = streak
            if (streak >= 4 and not getattr(self, "_qd_bash_spiral_notified", False)):
                self._qd_bash_spiral_notified = True
                self._qd_bash_streak = 0
                self.add_message("user",
                    "（bash 螺旋断路）已连续 4 次 bash 调用——停止读源码、"
                    "翻目录、cat 全文（那会把上下文滚到上限）。用**已取到的"
                    "数据**直接给出结论交付；数据不够就在结论里如实标注"
                    "「该维度未获取」，不要再开新的探索。")
        else:
            self._qd_bash_streak = 0
        return result

    def after_step(self) -> None:
        super().after_step()
        # 成本熔断必须在埋点**之前**：超预算就直接终止，不再往下走。
        self._account_budget()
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

    def _budget_summary_turn(self, hint: str) -> tuple[str, str]:
        """成本熔断后的**一次性**纯文字收尾（P0 修复，2026-10-14）。

        【事故】`_account_budget` 超限抛 `LimitsExceeded(budget_wrapup_hint(...))`；
        mimo `BaseAgent.run` 把提示字符串当本轮 answer 返回，而成本计数器**故意不
        归零** ⇒ 任何重试轮一进 after_step 立刻再次超限 ⇒ 用户只拿到控制文案，
        **前面多步取到的数据全被丢弃**（实测「现在买什么股」10 步零结论）。

        【修法·治本】绕开主循环，对模型做**一次**收尾查询：工具面清空
        （`get_model_query_kwargs(no_tools=True)`）+ 不经过 `after_step`（无预算熔断）
        ⇒ 模型只能据已有工具输出给部分结论。成功即用它替换控制文案；失败才退回
        控制文案（软收尾，不硬崩）。
        """
        # mimo 终止时已把 hint 作为 user 消息追加进 messages；先摘掉它，
        # 免得出现"连续两条 user"以及下一轮残留（hint 前缀属瞬态控制消息）。
        while (self.messages and self.messages[-1].get("role") == "user"
               and is_transient_control(self.messages[-1].get("content"))):
            self.messages.pop()
        self.add_message("user", _WRAPUP_SUMMARY_PROMPT)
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
            logger.warning("[budget-wrapup] 纯文字收尾查询失败(fail-open): %s: %s",
                           type(e).__name__, e)
        if text:
            try:
                self.add_message("assistant", content=text)
            except Exception:
                pass
            return "budget_wrapped", text
        return "truncated", hint

    def step(self) -> dict | None:
        # 协作取消检查（旧 _cancel_check 语义）：每步开头跑 step_checks，
        # 命中即抛错中止——异常类名 _UserInterruptError 由 message_queue 名字匹配收口。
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
        # 结构化闭合核对（2026-12-04）：模型输出无工具调用（即将 Idle 收工）前，
        # 把最终文本与**本轮任务规格**（预选 LLM 产出的 deliverables）做覆盖对账——
        # 框架此前缺的就是这次对账。参照物是结构化的（不是事后撞正则），
        # 未覆盖 ⇒ 注入续跑指令再走一轮（每轮至多一次）。
        # P0-1 收尾（2026-12-04 评审切片，署名：Loomy agent）：逐条判定明细落
        # `delivery_check` trace——续跑前后各落一次（第二次 = 续跑后的最终状态），
        # 覆盖率可按 run 聚合进 evaluator。
        if result is None:
            spec = getattr(self, "_qd_task_spec", None)
            if spec and spec.get("deliverables"):
                verdicts = delivery_verdicts(
                    _last_assistant_text(self.messages), spec["deliverables"])
                uncovered = [v["deliverable"] for v in verdicts
                             if v["verdict"] == "missing"]
                if verdicts and self.trace is not None:
                    try:
                        self.trace.emit(
                            "delivery_check",
                            total=len(verdicts),
                            covered=sum(1 for v in verdicts
                                        if v["verdict"] == "covered"),
                            uncovered=[str(u)[:60] for u in uncovered[:12]],
                            continuation=bool(uncovered)
                            and not getattr(self, "_qd_continuation_used", False),
                        )
                    except Exception:
                        pass
                if uncovered and not getattr(self, "_qd_continuation_used", False):
                    self._qd_continuation_used = True
                    self._qd_uncovered = uncovered   # 留给收尾写案例记忆
                    self.add_message("user", _DELIVERY_CHECK_PROMPT.format(
                        items="；".join(uncovered)))
                    return {"outcomes": []}   # 非 None ⇒ 基类继续循环（带上续跑指令）
        return result

    # ── run：数字溯源门（闭环②）+ 轨迹 ─────────────────────────
    def run(self, task: str | dict, **kwargs) -> tuple[str, str]:
        hooks = _hooks_now()
        if hooks:
            hooks["active_agent"] = self
        try:
            return self._run_inner(task, **kwargs)
        finally:
            if hooks and hooks.get("active_agent") is self:
                hooks.pop("active_agent", None)

    def _run_inner(self, task: str | dict, **kwargs) -> tuple[str, str]:
        # 修复（2026-10-01 用户实测：带上下文的会话空结果静默退出）：
        # mimo 的 step_limit 是「单次 run 预算」，而我们会话复用同一 agent，
        # _steps_taken 跨请求累积 → 轮次多了新消息一进来就 LimitsExceeded()
        # 且 str(e)=="" → 空结果退出。每轮 run 前归零，预算语义改为按请求。
        self._steps_taken = 0
        # 跨轮防泄漏（2026-10-14）：先清掉**上一轮**残留的预算/步数/溯源/空回复
        # 控制消息，否则模型会把"已停止继续探索"当成对本轮的约束（002866 零调用根因）。
        # 必须在预选与 super().run 之前 —— 那时本轮的 task 还没进 messages。
        purged = _purge_transient_control(self.messages)
        if purged and self.trace is not None:
            try:
                self.trace.emit("purge_transient_control", removed=purged)
            except Exception:
                pass
        # 成本累计量按**请求**归零（2026-10-12 P0）。下面两处 `_steps_taken = 0`
        # （空回复轻推轮 / 溯源重写轮）**故意不归零**这三个计数器 —— 详见
        # _account_budget 的说明：重试轮归零成本 = 无限续杯。
        self._qd_run_tokens = 0
        self._qd_run_steps_total = 0
        self._qd_run_tool_calls = 0
        self._qd_banned_tools = {}      # 工具失败熔断（每 run 重置）
        self._qd_actor_calls = 0        # actor 本轮派遣计数（每 run 重置）
        self._maybe_turn_compact()   # F12 轮界主动压缩（fail-open 见 BudgetMixin）
        self.tool_call_errors = []
        self.current_plan = None       # 计划是 per-run 的（与步数同生命周期）
        self._qd_task_spec = None      # 任务规格搬运（2026-12-04）：预选产出的 goal/deliverables
        self._qd_uncovered = None      # 本轮闭合核对发现的未覆盖 deliverable（供案例记忆）
        self._qd_continuation_used = False  # 交付核对续跑闸（每轮至多一次）
        self._qd_plan_touched = False   # P0-2：update_plan 是否被模型用过（每轮重置）
        self._qd_tool_fail_streak: dict = {}     # 同工具连续失败计数（每轮重置）
        self._qd_tool_fail_notified: dict = {}    # 本轮已提示过的工具（防反复骚扰）
        self._qd_bash_streak = 0                  # bash 螺旋断路器（每轮重置）
        self._qd_bash_spiral_notified = False     # 本轮已断路提示（每轮至多一次）
        if not self._preselect_prerun_done():   # skill 进预选（2026-10-17）：service 已预跑 reset+预选（技能提示必须先于 prefetch）⇒ 跳过；这里再 reset 会清掉预选激活成果
            self.reset_run_activation()     # P2-c：按 run 清空按需层激活（防跨 run schema 泄漏）
            # 工具预选：必须在 tool_map / tool_availability 渲染**之前**跑，
            # 否则地图里看不到刚被点名激活的工具，模型会以为还得先去 search。
            self.last_preselect_report = self._maybe_preselect_tools(task)
        # 任务规格搬运（2026-12-04）：预选的 plan（goal/deliverables）此前只被 trace
        # 留痕即死，执行循环从未见过结构化任务规格——模型只能每步重读原始问法自理解。
        # 框架只做搬运：交付物内容全部来自预选 LLM（可拔插层），框架不解析其中含义。
        _rep = self.last_preselect_report or {}
        _goal = str(_rep.get("goal") or "").strip()
        _dels = [str(d).strip() for d in (_rep.get("deliverables") or []) if str(d).strip()]
        _wf = _rep.get("workflow") or None
        if _goal or _dels or _wf:
            self._qd_task_spec = {"goal": _goal, "deliverables": _dels, "workflow": _wf}
            lines = []
            if _goal:
                lines.append(f"goal={_goal}")
            if _dels:
                lines.append("交付要求（交付时须逐条覆盖）：")
                lines += [f"  {i}. {d}" for i, d in enumerate(_dels, 1)]
            # v4 合并（2026-12-04）：分阶段执行合同（phases，旧名 workflow）。
            # 步骤顺序=建议（执行中可 update_plan 调整并留痕），每步验收=硬
            # （终审逐条核对）。2026-12-05 rename-first：结构名从「工作流」归位
            # 「phases 合同」——运行时编排器（消费此合同、按 channel 派活）未建，
            # 合同名不冒「编排」之名；trace/JSON 键名 workflow 不动（数据 schema）。
            if _wf and _wf.get("steps"):
                self.current_plan = [
                    {"step": i, "goal": s.get("goal", ""),
                     "acceptance": s.get("acceptance", ""),
                     "status": "pending"}
                    for i, s in enumerate(_wf["steps"], 1)]
                lines.append("【当次任务阶段合同】（步骤顺序是建议可按数据实况调整；"
                             "每步验收是硬判据，终审逐条核对；channel=runner 的步"
                             "按指令走通用执行器，不要逐个直接调工具）")
                # P2-c 派遣纪律（2026-12-05，实验层）：多标的批量取证派 actor 子代理，
                # 父循环只收结论做汇总——父上下文不随逐票取数膨胀（账本：E 桶每步
                # ~29k 复利、21 步全员 truncated）。纪律随任务规格下发（system 会话级
                # 冻结，F9），零引擎改动；可证伪口径：actor 调用次数（现 0）与 E/D 桶
                # steps 分布。模型不照做 ⇒ 升级 a/b（channel 代码通路/phase 工具分批）。
                lines.append("【派遣纪律】多标的/多板块的批量取证：**先由你把取数代码段写好**"
                             "（runner 的 batch.json 或一条完整命令），把它放进 actor 的"
                             "prompt（自包含：目标+代码段+期望输出形状），让子代理**只执行**"
                             "并回报成功/部分失败/中断；父循环只收结论做汇总。"
                             "不要在对话里逐票串行调十几次取数工具——那会把上下文滚到"
                             "上限、半途被截断。**双合并**：多标的 codes 逗号一次传完，"
                             "多工具合进一次 runner 批调用（@batch.json）。"
                             "【子任务契约】子代理内工具连败 2 次即停、如实回报错误，"
                             "**禁止**转读源码/翻目录排查——那是 15 分钟级螺旋"
                             "（实测 grep 螺旋把上下文滚到 91k）；改代码/换策略/重试"
                             "一律由你（主 agent）决定。")
                # 2026-12-04：渲染抽到 plan_io.render_phases_exec_lines（纯函数可单测），
                # channel 字段决定是否附加 runner 取数指令（plan 层声明，执行侧照做）。
                from .preselect.plan_io import render_phases_exec_lines
                lines += render_phases_exec_lines(_wf)
                # P2-c（2026-12-05）：带 phases 合同的重任务就地激活 actor——它在按需层
                # （qd_config.on_demand_tools 默认含 actor），预选器盲于执行书点不到它，
                # 模型第一步就得 search 发现（白花一轮）。此处以 named 优先级激活，
                # 纪律才真正可用；无 phases 的轻任务不激活（省 0.8k/轮 schema）。
                try:
                    _act = self.activate_tools(["actor"], source="named")
                    self.last_preselect_report["phases_actor_activated"] = bool(
                        _act.get("activated") or _act.get("already"))
                except Exception as e:
                    logger.debug("[phases] actor 激活失败(fail-open): %s", e)
            self.add_message("user", "（任务规格·本轮）\n" + "\n".join(lines))
        if self.trace is not None:
            try:
                self.trace.emit("tool_preselect", **self.last_preselect_report)
            except Exception:
                pass
        # 技能卡片 ↔ 工具激活解耦（2026-10-14）：prefetch 注入执行型技能时，分发卡片
        # 点名 `run_skill`，但它是按需工具、预选看的是剥掉注入后的原始问题 ⇒ 预选不点它
        # ⇒ 模型要白花一轮 `search_tools` 才发现（实测 trace step1）。这里把卡片点名的
        # 工具在**预选之后**以 declared 优先级激活（F24：高于预选/域兜底，不被顶掉），且必须在
        # tool_map / tool_availability 渲染之前 —— 否则地图里看不到，又得去 search。
        _force = list(getattr(self, "prefetch_force_tools", None) or [])
        if _force:
            try:
                act = self.activate_tools(_force, source="declared")
                self.last_preselect_report["skill_force"] = list(
                    act.get("activated", [])) + list(act.get("already", []))
            except Exception as e:
                logger.debug("[preselect] 技能点名工具激活失败(fail-open): %s", e)
            finally:
                self.prefetch_force_tools = []
        # ★ F9（2026-10-17）：system 每会话只 seed 一次（mimo base.py:213）即永久冻结
        #   ⇒ now/tool_map 若留 system 则自 turn2 起陈旧；改注入本轮 task（每轮新进）。
        #   tool_availability 进程内不变，仍留 system（helper 内仅首个 run 算一次）。
        # ★ F23：collector 先于动态上下文建，否则注入头污染 user_query/pairs（实测 42 条）
        self._collector = self._make_collector(task)
        task = self._dynamic_context_text(task)
        if self.trace is not None:
            # 当轮下发面（装配已完成）；带逐工具 token ⇒ 归档可直接算本轮 schema 成本
            try:
                self.trace.emit("tool_face_ready", **tool_face_snapshot(self))
                self.trace.run_start(self, task if isinstance(task, str) else str(task))
            except Exception:
                pass
        # mimoagent 原版契约：run() → (status, message)
        status, message = super().run(task, **kwargs)
        # 空结果兜底（2026-10-01）：LimitsExceeded 空文案（步数耗尽）/ reasoning-only
        # 空回复 / 网关截断，分别处理：截断给可读文案；空回复轻推一次补结论（带独立预算）。
        msg_text = (message or "").strip()
        if status == "LimitsExceeded" and msg_text == "":
            status, message = "truncated", (
                "（本轮达到步数上限被截断——请把问题拆小分步重试）")
        elif is_budget_wrapup(msg_text):
            # 成本熔断（P0）：控制文案不是结论 —— 冻结预算 + 禁用工具，强制一次
            # 纯文字收尾，把已取到的数据变成部分结论；失败才退回控制文案。
            status, message = self._budget_summary_turn(msg_text)
        elif msg_text in ("", "Empty assistant response"):
            # 只归零**步数**：轻推轮给独立预算，不跟主轮抢。
            # 成本计数器（_qd_run_tokens/_qd_run_steps_total/_qd_run_tool_calls）**不动** ——
            # 累计步数仍受 run_step_cap 约束，工具调用仍受 AGENT_RUN_TOOL_CALL_BUDGET
            # 约束（单 run token 熔断线 2026-12-04 已删，token 仅观测不构成闸）。
            self._steps_taken = 0
            status, message = super().run("请用文字直接给出本轮结论（不要再调用工具）。")
            if not (message or "").strip():
                status, message = "empty", "（模型未返回文字内容，请重试或换个问法）"

        # ── TODO(结果格式化)·2026-10-01 **已摘除**，原因：延迟 ========
        # 这里原先挂 `formatters/`（FinanceFormatter 等）。实测它每次答复后**多发一整轮
        # LLM 生成**：稳态 11.7s、首次 21.9s（对比：resolver 95ms、weight_hints 命中缓存 0ms）
        # ⇒ 它一个人占了新增延迟的 99%。而它只是"整理排版"，失败可用原文，不值得用
        #   一轮生成去换。2026-10-01 用户裁定**去掉**（旧实现见 del/agent_formatters_20261001/）。
        # 将来若要捡回来，先满足这三条再接：
        #   ① 必须有超时（全局 llm 实例默认 timeout=180s，无兜底）；
        #   ② 必须用轻量模型 + max_tokens 上限，不能走主模型；
        #   ③ 必须是**可选的**（用户显式要报告时才格式化），不能默认每次都跑。
        # 搜索本标记可定位。
        # ── TODO(阶段验收)·2026-10-01 标记，暂不实现 ──────────────────────
        # 旧系统在 execute↔finalize 之间插 verify 节点做**阶段验收**（每阶段打分、
        # 部分达标保留、不达标回炉一次），随 nodes.py 退役消失。
        # 现状：grounding gate 覆盖数字溯源与禁用承诺，阶段粒度的是否达标无人判。
        # 用户裁定（2026-10-01）：**暂不实现**——当前未观察到偏差较大的结果，
        # 且阶段验收的价值主要在"多轮大循环的大项目"里（单轮短任务加了只增成本）。
        # 将来要做的落点就在这里（formatter 之后、grounding 之前），判据与埋点见
        # docs/AGENT_DESIGN_v2_20261001.md §阶段验收（暂缓）。搜索本标记即可定位。
        # 溯源 + 合规收尾；异常结束状态不做重写（见 GroundingMixin）。
        status, message = self._run_grounding_gate(status, message)

        # ── P1-6 证据审查回合(2026-12-03)──────────────────────────────
        # grounding 通过后追加一次轻量反问(不重写 message,只用问答段追加到末尾;
        # 异常状态(truncated/empty/budget_wrapped/grounding_failed)不做——那些
        # 已经在主链处理过,再加自审无意义)。env QD_EVIDENCE_REVIEW=1 才开。
        if status not in ("truncated", "empty", "budget_wrapped", "grounding_failed"):
            _corpus = self._observation_corpus()
            _review_text = self._run_evidence_review_call(message, _corpus)
            if _review_text:
                message = (message or "") + (
                    "\n\n【证据强度自审·P1-6】\n" + _review_text)

        # ① 结果先出：收尾链转后台（C3P 实测 80~155s，原先用户干等）；细节见
        #   `qd_aftercare._spawn_tail`，QD_TAIL_ASYNC=0 回退同步。
        _tf = self.trace
        try:
            self.trace.emit("tool_face_final", **tool_face_snapshot(self))
        except Exception:
            pass
        self._spawn_tail(message, status, _tf)
        return status, message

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

    # ── _maybe_format_result（formatters/ 接线）已于 2026-10-01 摘除 ────
    # 原因：每次答复多发一整轮 LLM（实测稳态 11.7s），用户裁定去掉。
    # 实现归档在 del/agent_formatters_20261001/；恢复前先读 `_run_inner` 里那个
    #   TODO(结果格式化) 标记的三条前置条件（超时 / 轻量模型 / 可选触发）。
