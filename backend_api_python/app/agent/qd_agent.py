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
                        _compaction_threshold, is_transient_control, is_budget_wrapup)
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
# 2026-10-14 外置 prompts/wrapup_summary.md（前缀「（本轮已触及成本上限」不可删）。
from .prompts import load_prompt as _load_prompt
_WRAPUP_SUMMARY_PROMPT = _load_prompt("wrapup_summary")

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
        caps = tuple(ns.pop("_CAPABILITY_MIXINS", ()) or ())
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

    def __init__(self, model, env, *, config_class: Callable = QDAgentConfig, **kwargs):
        super().__init__(model, env, config_class=config_class, **kwargs)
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
        # 累计步数上限兜底：0 → step_limit + grace（重试轮要留几步，否则一进来就死）
        if not getattr(self.config, "run_step_cap", 0):
            self.config.run_step_cap = (
                max(1, int(getattr(self.config, "step_limit", 0) or 0))
                + max(0, int(getattr(self.config, "run_step_grace", 3) or 0)))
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
            return super().step()
        except Exception as e:
            if self.trace is not None:
                try:
                    self.trace.on_error(self._steps_taken, e)
                except Exception:
                    pass
            raise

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
        self._maybe_turn_compact()   # F12 轮界主动压缩（fail-open 见 BudgetMixin）
        self.tool_call_errors = []
        self.current_plan = None       # 计划是 per-run 的（与步数同生命周期）
        if not self._preselect_prerun_done():   # skill 进预选（2026-10-17）：service 已预跑 reset+预选（技能提示必须先于 prefetch）⇒ 跳过；这里再 reset 会清掉预选激活成果
            self.reset_run_activation()     # P2-c：按 run 清空按需层激活（防跨 run schema 泄漏）
            # 工具预选：必须在 tool_map / tool_availability 渲染**之前**跑，
            # 否则地图里看不到刚被点名激活的工具，模型会以为还得先去 search。
            self.last_preselect_report = self._maybe_preselect_tools(task)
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
            # 累计步数仍受 run_step_cap 约束，成本仍受 AGENT_RUN_TOKEN_BUDGET 约束。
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
