# -*- coding: utf-8 -*-
"""qd_sdk.agent —— SDK 版 agent 装配（阶段 2~5 桥接 + 宿主复用 + 收尾接线）。

【定位】`qd_service._get_agent` 唯一构造路径（legacy 宿主已退役，2026-12-31）。
【复用而非重写】
  · 会话记忆：SDK `SQLiteSession`（`agents.memory.sqlite_session`）；同步入口用 SDK
    `Runner.run_sync`（线程默认 loop 由 SDK 维护），模型客户端按线程各建一个（AsyncOpenAI
    不能跨 loop 复用）；
  · 工具分层/激活：复用 `qd_tool_face` 模块函数（分层激活已作废：非 code-only 全量直调）；
  · 域路由/续问内联/技能声明补位：已随 `qd_plan.py` 一并删除（方案 §6.2：LLM 域路由纯装饰）；
    会话上下文由 SDK `SQLiteSession` 承载；
  · 系统提示词：复用 `qd_config._load_system_template()` + 现有模板变量渲染；
  · 工具地图：SDK 路径自渲染「本轮工具面·可直接调用 + code-only 目录」；
  · 数字溯源门 / 证据审查：复用 `GroundingService`（tool 消息由工具桥接回写 messages）；
  · 追责/案例收尾：复用 `AftercareService._spawn_tail`；
  · 追踪：复用 `audit.trace_adapter.TraceAdapter`。
【主链顺序】pre_plan 卡片 → 动态上下文 → 校准参考 → Runner.run_sync → 游离 <tool_call> 纠正
→ delivery_check 覆盖度续跑 → 数字溯源门 → 证据审查 → 交付闸（apply_pre_deliver_gate，
grounding/证据审查之后，含卡片回炉修复）→ claim 登记 → post_deliver/on_trace → aftercare 收尾。
【易错点】status 用 RunStatus 口径（Idle / error），与 qd_service 的停止判定对齐。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time as _time

from agents import Agent, RunConfig, Runner
from agents.lifecycle import AgentHooksBase

from ..chain.run_status import RunStatus
from ..llm import emit_llm_profile, next_llm_seq
from ..log import logger
from ..utils.env_helpers import _warn_once
from .tool_bridge import build_tool_registry, to_function_tool, _make_stop_probe_guardrail


# 动态上下文描述段缓存（2027-01-01 效率）：key=(工具名单, code-only 名单) → 渲染块。
# 工具面静态（描述/目录不变），names 只在 disabled/code-only 变化时变 ⇒ 每轮只重算时间行。
_DYN_CTX_CACHE: dict = {}
_DYN_CTX_CACHE_MAX = 32


class _SdkStopRequested(Exception):
    """F1 修 D1：on_llm_start 探针命中停止位时抛，中断本轮 SDK run。"""


class _SdkStopHooks(AgentHooksBase):
    """F1 修 D1：SDK Runner 无 step 边界钩子，借 on_llm_start 在 LLM 轮
    边界查停止位，命中即中断当前 run。

    【LLM 调用画像（2026-01-01 增补）】SDK 主循环（规划/取数/收尾）的 LLM 调用走
    `Runner.run_sync` 内部的 `OpenAIChatCompletionsModel`，**不经过** `llm.get_model()`
    的 `_wrap_query_logging` ⇒ 这些调用从不打 `[LLM #N]` 画像（日志只看到 complete()
    的 3 次，实际 5~6+）。这里在 on_llm_start 记 t0/输入消息数，on_llm_end 用与 mimo
    路径**同一计数器**（`next_llm_seq`）+ **同一格式化函数**（`emit_llm_profile`）
    补打画像，两条出口口径完全一致。整段 fail-open：埋点任何异常绝不阻断 run。
    """

    def __init__(self):
        super().__init__()
        # per-call 状态按 context id 键控：同一次 LLM 调用的 start/end 共享同一 context；
        # 主代理与子代理（actor）的 context 不同 ⇒ 各自独立计时，互不串扰。
        self._t0: dict = {}
        self._n_msgs: dict = {}
        # 2027-01-02 轮次预算：累计本轮 run（含 stray 重试/交付续跑）的模型调用次数。
        # 旧实现 max_turns 只作用于单次 Runner.run ⇒ 一次用户消息最多可跑
        # 3×max_turns（实测 112 轮）；由宿主据此扣减剩余预算。
        self.calls = 0

    async def on_llm_start(self, context, agent, system_prompt, input_items):
        try:
            self.calls += 1
        except Exception:  # noqa: BLE001
            pass
        try:
            from ..qd_hooks import is_stop_requested_run, current_run_id
            _rid = str(current_run_id() or "")
            if _rid and is_stop_requested_run(_rid):
                raise _SdkStopRequested("user interrupted")
        except _SdkStopRequested:
            raise
        except Exception:  # noqa: BLE001 —— 探针不阻断 run（fail-open）
            pass
        # 画像埋点：记录本轮起点与输入消息数（context id 作键，end 时取走）
        try:
            _k = id(context)
            self._t0[_k] = _time.perf_counter()
            self._n_msgs[_k] = len(input_items or [])
        except Exception:  # noqa: BLE001 —— 埋点 fail-open
            pass

    async def on_llm_end(self, context, agent, response):
        # 与 mimo `_log_llm_call` 同口径：seq 全局递增、tokens 取本次单响应计量。
        try:
            _k = id(context)
            t0 = self._t0.pop(_k, None)
            n_msgs = self._n_msgs.pop(_k, 0)
            elapsed = (_time.perf_counter() - t0) if t0 is not None else 0.0
            seq = next_llm_seq()
            # 模型名：agent.model 是 SDK model 实例，其 .model 是名字字符串
            name = str(getattr(getattr(agent, "model", None), "model", "") or "")
            # build_sdk_model 未开流式 ⇒ 恒 False（与 mimo 路径 stream 字段同口径）
            stream_on = False
            # usage：ModelResponse.usage 是本次单响应计量（非累计；_note_usage 读的是
            # RunResult.context_wrapper.usage 累计值，两者不同源）
            u = getattr(response, "usage", None)
            d_in = int(getattr(u, "input_tokens", 0) or 0) if u is not None else 0
            d_out = int(getattr(u, "output_tokens", 0) or 0) if u is not None else 0
            d_cache = None
            if u is not None:
                det = getattr(u, "input_tokens_details", None)
                if det is not None:
                    d_cache = int(getattr(det, "cached_tokens", 0) or 0)
            # 本轮模型请求调用的工具名（best-effort；FunctionToolCall 带 .name，其余无）
            tool_names = ""
            try:
                _names = []
                for it in (getattr(response, "output", None) or []):
                    _n = getattr(it, "name", None)
                    if _n:
                        _names.append(str(_n))
                tool_names = ", ".join(_names)
            except Exception:  # noqa: BLE001
                tool_names = ""
            emit_llm_profile(seq, name, stream_on, elapsed, n_msgs,
                             0, tool_names, d_in, d_out, d_cache, "")
        except Exception:  # noqa: BLE001 —— 画像埋点绝不阻断 run
            pass


def _sha(obj) -> str:
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


# SDK 路径作废的工具：
#   activate_tools —— 直调面已全量常驻，分层激活语义不再需要；
#   actor —— legacy 会拉起 mimo 子代理，由 SDK Agent.as_tool 的 actor_explore/general 替代；
#   compact —— 只置 mimo 宿主 _compact_requested，SDK 宿主不消费（空操作假话）；
#              SDK 代理（Chat Completions）没有内置 compaction 会话，上下文治理留给后续
#              SDK 能力（ToolOutputTrimmer / SessionSettings.limit）或自建，先把假工具摘掉。
_SDK_HIDDEN_TOOLS = ("activate_tools", "actor", "compact", "run_skill")

# 交付物闭合核对（自 legacy qd_agent._run_inner 迁入，2026-12-31）
_DELIVERY_CHECK_PROMPT = (
    "（交付核对）你的上一轮回答未覆盖技能中的以下交付要求：{items}。"
    "请补交付后收尾；环境描述只是铺垫，不构成任务完成。"
)


class SDKBridgeAgent:
    """适配层：把 SDK Runner 包成 QDAgent 的 run(task)->(status, message) 形状，并复用治理服务。"""

    def __init__(self, model, env, **cfg):
        from ..audit.trace_adapter import TraceAdapter
        from ..qd_aftercare import AftercareService
        from ..qd_config import QDAgentConfig
        from ..qd_grounding import GroundingService
        from ..qd_tool_face import sync_tool_tiers, tool_availability_text

        self.config = cfg.get("config") or QDAgentConfig()
        self.env = env
        self.model = model
        self.skills = None

        # F2 修 D2：从传入 model 的 config 提取连接参数（不另写 provider 表）；
        # 保留不传 model 时按 env 解析的兜底（model=None → _sdk_model_cfg={} → build_sdk_model 走 env 默认）。
        self._sdk_model_cfg: dict = {}
        if model is not None:
            mcfg = getattr(model, "config", None)
            if isinstance(mcfg, dict):
                self._sdk_model_cfg = {
                    "model": (mcfg.get("model_name") or "").strip() or None,
                    "base_url": (mcfg.get("base_url") or "").strip() or None,
                    "api_key": (mcfg.get("api_key") or "").strip() or None,
                    "timeout": mcfg.get("timeout"),
                }

        # 运行态（与 QDAgent 同名的外露属性；PlanService / Grounding / Aftercare / service 共用）
        self.messages: list = []
        self.extra_template_vars: dict = {}
        self.last_user_query = ""
        self.last_resolve_info = {}
        self.last_plan_report = {}
        self.last_prefetch_report = {}
        self._qd_declared_calls = {}
        self._qd_run_domains: list = []
        self._qd_pending_run_domains: list = []
        self._qd_pending_last_query = ""
        self._qd_run_phase_value = "idle"
        self._skill_event_id = None
        self._activated: list = []
        self._activated_source: dict = {}
        self._steps_taken = 0
        self.tool_call_errors: list = []
        self._qd_cards_active: list = []
        self._qd_cards_injected: list = []
        self._card_turn_started = ""
        self._qd_delivery_acc = None
        # 工作流2·病D：本轮工具产出的标定概率旁路（{(code,horizon):{p,source}}），
        # 由领域工具（predict_direction_prob 等）填充，chain/intake 落库前注入 claim；
        # 每 run 开始清空（见 run()），避免跨轮污染。主框架只认此通用 dict，不认领域名。
        self._qd_pred_probs: dict = {}
        self._qd_domain_mismatches: list = []
        self._qd_session_domains: list = []
        self._collector = None
        self._qd_run_msg_anchor_idx = 0
        self._last_input_items = None
        self._sdk_trace_ids: list = []

        self.trace = (TraceAdapter(self.config.trace_dir or None)
                      if getattr(self.config, "trace_enabled", True) else None)

        self.tool_registry = build_tool_registry()
        try:
            sync_tool_tiers(self)
        except Exception as exc:  # noqa: BLE001 —— 分层失败不拖垮装配（fail-open 全暴露）
            logger.warning("[qd_sdk] 工具分层失败（fail-open）: %s", exc)
        self._grounding = GroundingService(self)
        self._aftercare = AftercareService(self)

        try:
            self.extra_template_vars["tool_availability"] = tool_availability_text(self)
        except Exception:  # noqa: BLE001
            self.extra_template_vars["tool_availability"] = "（未探测）"

        self._sdk_session = None      # SDK SQLiteSession（会话历史由 SDK 管理）
        self._model_tls = None        # 线程本地 model（每线程各自 loop → 各自 AsyncOpenAI）
        self._sdk_usage = {"input": 0, "output": 0, "cached": 0}  # 本轮 SDK usage
        self._usage_snapshot = None  # S-4：flush 时生成的 usage 快照（aftercare 读）
        self._tool_state: dict = {}   # 跨轮工具状态（read_files / tasks，与 legacy tool_state 同口径）
        # 2027-01-02 死循环治理（工具摘除法）：本轮 run 内被摘除的工具名。
        # 摘除后 `is_tool_enabled` 返回 False ⇒ SDK 每轮按 FunctionTool.is_enabled
        # 重新过滤 schema（tool_execution.resolve_enabled_function_tools）⇒ 模型
        # 下一轮起看不到该工具、无工具可用只能直接输出文本作答（标准停止法）。
        self._run_disabled_tools: set = set()
        self._tool_streak_name = ""
        self._tool_streak = 0

        pre_guard = make_pre_action_guardrail()
        _stop_probe_guardrail = _make_stop_probe_guardrail()
        tools = []
        for name in self.tool_registry.list_tools():
            try:
                tools.append(to_function_tool(
                    self.tool_registry.get(name),
                    input_guardrails=[_stop_probe_guardrail, pre_guard]))
            except Exception as exc:  # noqa: BLE001 —— 单工具失败不拖垮整层
                logger.warning("[qd_sdk] 工具桥接跳过 %s: %s", name, exc)
        # 子代理工具：SDK Agent.as_tool 生成 actor_explore / actor_general（替代 legacy actor）
        self._subagents = {}
        self._actor_tools = {}
        try:
            from .actors import build_actor_tools
            tools.extend(build_actor_tools(self, tools))
        except Exception as exc:  # noqa: BLE001 —— 子代理不可用不拖垮主工具面
            logger.warning("[qd_sdk] actor tools 构建跳过: %s", exc)

        # F1 修 D1：SDK Runner 无 step 边界钩子，借 on_llm_start 在 LLM 轮
        # 边界查停止位命中即中断本轮 run（联动 qd_queue/qd_service 的停止位）。
        self._stop_hooks = _SdkStopHooks()

        self._agent = Agent(
            name="qd",
            instructions=self._render_instructions(),
            tools=tools,
            model=self._thread_model(),
            hooks=self._stop_hooks,
        )

    # ---- 与 QDAgent 同形契约 ------------------------------------------------
    @property
    def _plan_prerun(self) -> bool:
        return self._qd_run_phase_value == "primed"

    @_plan_prerun.setter
    def _plan_prerun(self, value: bool) -> None:
        self._qd_run_phase_value = "primed" if value else "idle"

    def plan_prerun(self, task):
        """qd_service 预跑钩子（qd_plan.py 已删）：无路由/无续问内联，仅落空域事实。"""
        self._qd_run_domains = []
        self._qd_pending_run_domains = []
        self.last_plan_report = {}
        self._qd_run_phase_value = "primed"
        return {"run_message": str(task)}

    def is_tool_enabled(self, name: str) -> bool:
        """SDK 路径工具面：非 code-only 工具**全量常驻**（不再分层/激活）。

        · code-only 域（tools/<域>/__init__ 声明 TOOLS_VIA_CODE）不直调，走 code_call；
        · `_SDK_HIDDEN_TOOLS` 里的元工具作废（activate_tools 的分层激活语义已取消）；
        · `QD_TOOL_CONNECT` disabled 仍尊重。
        理由：能在 256K 工作窗口下直调 18 个非 code-only 工具（+22.2k chars≈2%），
        省掉一轮 activate_tools 往返（激活是自造机制，SDK 无原生等价物）。
        """
        try:
            if name in _SDK_HIDDEN_TOOLS:
                return False
            if name in getattr(self, "_run_disabled_tools", ()):   # 循环摘除（本轮）
                return False
            if name in set(getattr(self, "_disabled_names", None) or []):
                return False
            if name in set(getattr(self, "_code_only_names", None) or []):
                return bool(getattr(self.tool_registry.get(name),
                                    "requires_confirm", False))
            return True
        except Exception:  # noqa: BLE001 —— 判定异常放行（fail-open）
            return True

    def trace_prefetch(self, report: dict) -> None:
        self.last_prefetch_report = report or {}
        self._emit("prefetch", **self.last_prefetch_report)

    def _emit(self, event: str, **fields) -> None:
        if self.trace is None:
            return
        try:
            self.trace.emit(event, **fields)
        except Exception:  # noqa: BLE001
            pass

    def _run_scoped_messages(self) -> list:
        """本轮消息窗口（GroundingService 契约名：锚点之后的才属于本轮）。"""
        try:
            return list(self.messages[int(self._qd_run_msg_anchor_idx or 0):])
        except Exception:  # noqa: BLE001
            return list(self.messages)

    _scoped_messages = _run_scoped_messages

    def add_message(self, role: str, content: str, **kwargs) -> None:
        self.messages.append({"role": role, "content": content, **kwargs})

    # ---- 工具结果回写（grounding 语料 / trace / post_action 卡片）-----------
    def _refresh_messages_projection(self, res) -> None:
        """S-3 修（2026-12-31）：host.messages 降级为 session 的**投影**——
        session 是唯一真源（SDK Runner 记录 user/assistant/tool），本方法把
        本轮新增 item 追加到 host.messages（grounding 语料照旧读投影）。
        差值 = to_input_list() − run 前快照（_pre_items）；只追加新增，避免双写。
        幂等：tool 消息已由 _record_tool_result 写入 host（供卡片/trace 在
        run 中途读），投影跳过已存在的同名同参条目。
        """
        try:
            post = res.to_input_list()
            # P1-5 最低成本档（2027-01-02）：接近上限（≥90%）先告警——超限会静默丢
            # 最早历史（通常含用户原始问题）。只告警不改行为；摘要压缩/指针待 P2-6。
            try:
                _n_items = len(post) if isinstance(post, list) else 0
                _lim = self._session_limit()
                if _lim > 0 and _n_items >= int(_lim * 0.9):
                    _warn_once("qd_sdk:session_near_limit",
                               "[qd_sdk] 会话历史 %d 条已接近上限 %d"
                               "（超限将静默丢最早历史；QD_SDK_SESSION_LIMIT 可调）",
                               _n_items, _lim)
            except Exception:  # noqa: BLE001 —— 告警旁路不可阻断投影
                pass
            pre = getattr(self, "_pre_items", None) or []
            if not isinstance(post, list) or len(post) <= len(pre):
                return
            _tail = self.messages[-20:] if len(self.messages) > 20 else self.messages
            _seen = {(m.get("role"), m.get("tool_call_id") or m.get("name"),
                     str(m.get("content") or "")[:120]) for m in _tail}
            for it in post[len(pre):]:
                try:
                    _key = (str(it.get("role") or ""),
                            it.get("tool_call_id") or it.get("name"),
                            str(it.get("content") or "")[:120])
                    if _key in _seen:
                        continue
                    _seen.add(_key)
                    self.messages.append({
                        "role": str(it.get("role") or ""),
                        "content": str(it.get("content") or ""),
                        **({"tool_calls": it["tool_calls"]}
                            if it.get("tool_calls") else {}),
                        **({"tool_call_id": it["tool_call_id"], "name": it.get("name")}
                            if it.get("tool_call_id") else {}),
                    })
                except Exception:  # noqa: BLE001 —— 单条投影失败不阻断
                    pass
        except Exception:  # noqa: BLE001 —— 投影失败不影响主链
            pass

    def _record_tool_result(self, name: str, text, *, ok: bool = True,
                            args_json: str = "", tool_call_id: str = "",
                            params: dict | None = None,
                            metadata: dict | None = None) -> str:
        """回写工具结果到宿主副本（P2-3：只读工具并发执行 ⇒ 回写加锁串行）。

        锁保护 host.messages 追加 / _steps_taken / tool_call_errors / trace emit /
        post_action 卡片派发——这些此前假定单线程顺序调用。RLock 可重入（卡片
        派发若回调宿主不会自锁）。"""
        lock = getattr(self, "_tool_result_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._tool_result_lock = lock
        with lock:
            return self._record_tool_result_locked(
                name, text, ok=ok, args_json=args_json,
                tool_call_id=tool_call_id, params=params, metadata=metadata)

    def _record_tool_result_locked(self, name: str, text, *, ok: bool = True,
                                   args_json: str = "", tool_call_id: str = "",
                                   params: dict | None = None,
                                   metadata: dict | None = None) -> str:
        """回写工具结果到宿主副本，返回 post_action 卡要给模型的补充文本（无则 ""）。

        ★ 返回值必须由调用方并进**模型可见的** observation —— 写进 self.messages 只影响
          宿主副本（grounding/卡片/兜底读它），模型看不到。"""
        out = str(text or "")
        # 与 mimo messages 同形：assistant(tool_calls) + tool —— 证据门按此识别本轮工具域
        # S-3 修：host 副本恒写（grounding/卡片/兜底路径都读它）；session 正常时
        #   投影会按 (role, tool_call_id, content) 去重，避免与 SDK session 重复。
        self.messages.append({
            "role": "assistant", "content": "",
            "tool_calls": [{"id": tool_call_id, "type": "function",
                            "function": {"name": name,
                                         "arguments": args_json or "{}"}}]})
        self.messages.append({"role": "tool", "name": name, "content": out,
                              "tool_call_id": tool_call_id})
        self._steps_taken = int(getattr(self, "_steps_taken", 0) or 0) + 1
        if not ok:
            try:
                self.tool_call_errors.append(out[:200])
            except Exception:  # noqa: BLE001
                pass
        self._emit("tool_call", step=self._steps_taken, tool=name,
                   tool_call_id=tool_call_id, args_sha=_sha(args_json))
        self._emit("tool_result", step=self._steps_taken, tool=name,
                   tool_call_id=tool_call_id, ok=bool(ok), out_sha=_sha(out[:2000]))
        # 2027-01-02 死循环治理：同工具连续调用达阈值 ⇒ 从本轮工具面摘除（下一轮
        # 起 schema 里没有该工具 ⇒ 模型无工具可用，只能直接输出最终文本）。
        _loop_hint = self._note_tool_streak(name)
        # 返回值 = post_action 卡给模型的补充（advise/inject）或拦截文案（block）。
        #   调用方（tool_bridge.to_function_tool）负责并进**模型真正看到的** observation ——
        #   这是主循环内唯一能把话说到模型面前的通道（guardrail 只有 allow/reject 二值）。
        try:
            _pblock, _pinj = self._card_dispatch(
                "post_action",
                action={"tool": name, "params": params or {}},
                result={"success": bool(ok), "output": out})
        except Exception:  # noqa: BLE001 —— 卡片旁路 fail-open
            _pblock, _pinj = None, ""
        # 轨迹树：hook 路径记工具调用（含 code_call 嵌套 manifest；SDK span 并入时按同参去重）
        #   ★ 必须在 return 之前执行 —— 提前返回会静默丢掉本轮的轨迹记录。
        try:
            self._aftercare._trace_tool(
                {"tool": name, "params": params or {}},
                {"success": bool(ok), "output": out, "metadata": metadata}, 0.0)
        except Exception:  # noqa: BLE001 —— 轨迹旁路 fail-open
            pass
        if _pblock:
            return (str(_pblock.get("output") or "")
                    if isinstance(_pblock, dict) else str(_pblock))
        _inj = str(_pinj or "")
        if _loop_hint:
            _inj = (_inj + "\n\n" + _loop_hint).strip()
        return _inj

    def _note_tool_streak(self, name: str) -> str:
        """同工具连续调用计数；达阈值 ⇒ 本轮摘除该工具（见 `_run_disabled_tools`）。

        2027-01-02：实测某模型连续 113 次 code_call（其中 50+ 次纯 print 复述）
        把单轮 run 打到 465s。不做内容判据（脆），改用通用「同一工具连续调用」
        信号 + 标准停止法（摘掉工具面 ⇒ 无工具可用 ⇒ 模型输出文本）。
        env `QD_SDK_TOOL_LOOP_LIMIT`（默认 20；0=关闭）。
        """
        try:
            if name == getattr(self, "_tool_streak_name", ""):
                self._tool_streak = int(getattr(self, "_tool_streak", 0)) + 1
            else:
                self._tool_streak_name, self._tool_streak = name, 1
            import os
            try:
                _lim = int(os.getenv("QD_SDK_TOOL_LOOP_LIMIT") or 20)
            except ValueError:
                _lim = 20
            if _lim > 0 and self._tool_streak >= _lim \
                    and name not in self._run_disabled_tools:
                self._run_disabled_tools.add(name)
                logger.warning(
                    "[qd_sdk] 工具 %s 连续调用 %d 次（≥%d）⇒ 本轮从工具面摘除"
                    "（模型下一轮起无该工具可用，只能输出文本）",
                    name, self._tool_streak, _lim)
                self._emit("tool_loop_removed", tool=name,
                           streak=self._tool_streak, limit=_lim)
                return ("【工具面变更】%s 已连续调用 %d 次，已从本轮工具面摘除；"
                        "不要再尝试调用它——请直接基于已取到的数据在回复正文中给出最终答案。"
                        % (name, self._tool_streak))
        except Exception:  # noqa: BLE001 —— 护栏旁路失败不阻断工具结果
            pass
        return ""

    # ---- 卡片派发（复用 CardRuntime；薄应用层）-------------------------------
    def _run_domains(self) -> list:
        return list(getattr(self, "_qd_run_domains", None) or [])

    def _dynamic_context_text(self, task):
        """SDK 路径动态上下文：当前时间 + 全量直调工具名单 + code-only 目录。

        不再出现 legacy 的「需先 activate_tools 点名激活」（分层激活已作废）。
        【2027-01-01 效率】描述段按 (工具名单, code-only 名单) 指纹缓存，每轮只
        重算时间行 + 拼接（此前每轮重排序 + 重读 60 条描述 + 重渲染目录）。
        """
        if not isinstance(task, str):
            return task
        import os
        try:
            from datetime import datetime
            names = sorted(set(n for n in self.tool_registry.list_tools()
                               if self.is_tool_enabled(n))
                           | set((getattr(self, "_actor_tools", None) or {}).keys()))
            _cod_names = tuple(getattr(self, "_code_only_names", None) or [])
            key = (tuple(names), _cod_names)
            block = _DYN_CTX_CACHE.get(key)
            if block is None:
                lines = ["[本轮工具面·可直接调用]", "  " + ", ".join(names)]
                defs = getattr(self, "_defs_by_name", {}) or {}
                descs = []
                for n in names:
                    fn = (defs.get(n) or {}).get("function") or {}
                    d = str(fn.get("description") or "").strip().replace("\n", " ")
                    if not d:
                        _at = (getattr(self, "_actor_tools", None) or {}).get(n)
                        if _at is not None:
                            d = str(getattr(_at, "description", "") or "").strip().replace("\n", " ")
                    if d:
                        descs.append("- %s（%s）" % (n, d[:60]))
                if descs:
                    lines.append("[可直接调用·工具说明]")
                    lines.extend(descs)
                from ..qd_tool_face import code_only_directory_summary
                _cod = code_only_directory_summary(self)
                if _cod:
                    lines.append(_cod)
                block = "\n".join(lines)
                if len(_DYN_CTX_CACHE) >= _DYN_CTX_CACHE_MAX:
                    _DYN_CTX_CACHE.clear()
                _DYN_CTX_CACHE[key] = block
            head = "[当前时间] " + datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n" + block
            if (os.getenv("QD_DYNAMIC_CTX_TAIL") or "1").strip() not in ("0", "false", "False"):
                return task + "\n\n" + head
            return head + "\n\n" + task
        except Exception:  # noqa: BLE001 —— 提示面失败不阻断
            return task

    def _card_metric(self, payload, card) -> None:
        try:
            data = dict(payload or {}) if isinstance(payload, dict) else {"value": payload}
            data.setdefault("card_id", getattr(card, "id", ""))
            data.setdefault("card_version", getattr(card, "version", 1))
            data.setdefault("ts", _time.strftime("%Y-%m-%dT%H:%M:%S"))
            self._emit("card_metric", **data)
            try:
                from ..paths import metrics_dir
                from ..utils.jsonl_io import append_jsonl
                append_jsonl(metrics_dir() / "card_metrics.jsonl", [data])
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

    def _card_dispatch(self, hook: str, **ctx):
        """派发卡片并应用 active Effect（shadow 只记账不生效）。返回 (block, inject_text)。"""
        try:
            from ..cards.runtime import get_runtime
            rt = get_runtime()
            ctx = _card_ctx(self, **ctx)
            ems = rt.emit(hook, ctx)
        except Exception as exc:  # noqa: BLE001 —— 卡片派发 fail-open
            logger.debug("[qd_sdk] card emit %s 失败: %s", hook, exc)
            return None, ""
        block_msgs, injects = [], []
        block_repair = False
        for em in ems or []:
            card = getattr(em, "card", None)
            status = getattr(em, "status", "")
            for e in getattr(em, "effects", []) or []:
                if status != "active":
                    if e.kind == "metric":
                        self._card_metric(e.payload, card)
                    continue
                try:
                    cid = getattr(card, "id", "") or ""
                    if cid and cid not in self._qd_cards_active:
                        self._qd_cards_active.append(cid)
                except Exception:  # noqa: BLE001
                    pass
                if e.kind == "metric":
                    self._card_metric(e.payload, card)
                elif e.kind == "advise":
                    injects.append(str(e.payload))
                elif e.kind in ("inject_context", "rewrite"):
                    injects.append(str(e.payload or ""))
                elif e.kind == "block" and getattr(e, "terminal", False):
                    p = e.payload
                    msg = (p.get("message") if isinstance(p, dict) else str(p)) or ""
                    block_msgs.append(str(msg))
                    if isinstance(p, dict) and p.get("repair"):
                        block_repair = True
        if block_msgs:
            meta = {"repair": True} if block_repair else {}
            block = {"output": "\n\n".join(block_msgs), "success": False, "metadata": meta}
        else:
            block = None
        return block, "\n\n".join(x for x in injects if x)

    # ---- 交付时 claim 登记（复用 chain.intake；与 QDAgent 同口径）------------
    def _register_delivery_claims(self, message: str) -> str:
        try:
            if not bool(getattr(self.config, "accountability", True)):
                return ""
            from ..chain.intake import record_delivery_claims
            from ..qd_hooks import current_run_id, current_session_id
            try:
                from datetime import date as _d
                from app.utils.trading_calendar import current_data_day as _cdd
                _exec = _d.fromisoformat(_cdd())
            except Exception:  # noqa: BLE001
                _exec = None
            _acc = record_delivery_claims(
                user_query=str(getattr(self, "last_user_query", "") or ""),
                answer=str(message or ""),
                session_id=str(current_session_id() or ""),
                run_id=str(current_run_id() or ""),
                model=str(getattr(getattr(self.model, "config", None),
                                  "model_name", "") or ""),
                exec_date=_exec,
                tool_probs=getattr(self, "_qd_pred_probs", None) or {})
            self._qd_delivery_acc = _acc if _acc.get("tracked") else None
            if not self._qd_delivery_acc:
                return ""
            _ids = [i for i in (self._qd_delivery_acc.get("claim_ids") or []) if i]
            if not _ids:
                return ""
            _note = ("【预测登记】本轮预测已入追责库（T+N 到期回评）："
                     + " ".join(f"[claim#{i}]" for i in _ids))
            _why = self._grounding.guard_deliver_segment(
                _note, base_len=len(str(message or "")), max_total=0)
            if _why:
                self._emit("claim_note_rejected", reason=str(_why)[:60])
                return ""
            return _note
        except Exception as exc:  # noqa: BLE001
            logger.debug("[qd_sdk] claim 登记失败(fail-open): %s: %s",
                         type(exc).__name__, exc)
            return ""

    # ---- 渲染 / 运行 --------------------------------------------------------
    def _render_instructions(self) -> str:
        from ..qd_config import _load_system_template
        try:
            tpl = _load_system_template()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[qd_sdk] 系统模板读取失败: %s", exc)
            return ""
        try:
            from jinja2 import Template
            tvars: dict = {}
            if self.env is not None and hasattr(self.env, "get_template_vars"):
                tvars.update(self.env.get_template_vars())
            tvars.update(self.extra_template_vars)
            return Template(tpl).render(**tvars)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[qd_sdk] 系统模板渲染失败，回落原文: %s", exc)
            return tpl

    def _capture_result(self, res) -> None:
        try:
            self._last_input_items = res.to_input_list()
        except Exception:  # noqa: BLE001
            pass
        if getattr(self, "_sdk_session", None) is not None:
            self._refresh_messages_projection(res)
        self._note_usage(res)

    def _note_usage(self, res) -> None:
        """累计 SDK 原生 Usage（RunResult.context_wrapper.usage）：本轮 token 统计真源。"""
        try:
            u = getattr(getattr(res, "context_wrapper", None), "usage", None)
            if u is None:
                return
            st = self._sdk_usage
            st["input"] += int(getattr(u, "input_tokens", 0) or 0)
            st["output"] += int(getattr(u, "output_tokens", 0) or 0)
            det = getattr(u, "input_tokens_details", None)
            if det is not None:
                st["cached"] += int(getattr(det, "cached_tokens", 0) or 0)
        except Exception as exc:  # noqa: BLE001 —— 计量旁路 fail-open
            logger.debug("[qd_sdk] usage 解析失败: %s", exc)

    def _flush_usage_to_model(self) -> None:
        """S-4 修：SDK usage 快照直挂 host（aftercare 读的就是它）——不再手搓
        假宿主类承载 legacy token_stats 契约。model 自带 token_stats 时照旧回填
        （可能有其他消费端读它），但 model 为 None 不再新建宿主。
        """
        st = self._sdk_usage
        if not any(int(v or 0) for v in st.values()):
            self._usage_snapshot = None
            return
        try:
            _inp = int(st["input"])
            _out = int(st["output"])
            _cached = int(st["cached"])
            self._usage_snapshot = {"tokens": _inp + _out + _cached, "cached": _cached}
            model = self.model
            if model is not None and hasattr(model, "token_stats"):
                ts = model.token_stats
                try:
                    ts.input_tokens = int(getattr(ts, "input_tokens", 0) or 0) + _inp
                    ts.output_tokens = int(getattr(ts, "output_tokens", 0) or 0) + _out
                    ts.cache_read_tokens = int(getattr(ts, "cache_read_tokens", 0) or 0) + _cached
                except Exception:  # noqa: BLE001
                    pass
            st["input"] = st["output"] = st["cached"] = 0
        except Exception as exc:  # noqa: BLE001
            logger.debug("[qd_sdk] usage 快照失败: %s", exc)

    def _thread_model(self):
        """线程本地 SDK model：Runner.run_sync 用线程默认 loop，AsyncOpenAI 不能跨 loop 复用。

        F2 修 D2：按 `_sdk_model_cfg` 提取 mimo model config 里的连接参数
        （timeout/base_url/api_key/model_name）传给 build_sdk_model，确保
        QD_LLM_TIMEOUT 等旋钮对 SDK 路径生效。
        """
        import threading
        tl = getattr(self, "_model_tls", None)
        if tl is None:
            tl = threading.local()
            self._model_tls = tl
        m = getattr(tl, "model", None)
        if m is None:
            cfg = getattr(self, "_sdk_model_cfg", None) or {}
            m = build_sdk_model(**{k: v for k, v in cfg.items() if v is not None})
            tl.model = m
        return m

    def _session_db_path(self) -> str:
        """会话 SQLite 落盘路径（P1-1，2027-01-01）。

        env `QD_SDK_SESSION_DB`：绝对路径原样用 / 相对路径锚定 AGENT_ROOT（默认
        `tmp/sessions.db`）；显式设 `:memory:`（或 0/off/false）退回进程内。
        """
        import os
        raw = (os.getenv("QD_SDK_SESSION_DB") or "").strip()
        if raw.lower() in (":memory:", "0", "off", "false", "no"):
            return ":memory:"
        try:
            from ..paths import anchored_path
            p = anchored_path("QD_SDK_SESSION_DB", "tmp/sessions.db")
            p.parent.mkdir(parents=True, exist_ok=True)
            return str(p)
        except Exception as exc:  # noqa: BLE001 —— 落盘不可用退回内存（行为同旧）
            logger.warning("[qd_sdk] 会话库路径不可用，退回 :memory:: %s", exc)
            return ":memory:"

    def _get_session(self):
        """SDK 原生会话记忆（SQLiteSession）：跨轮上下文交给 SDK 管理。

        P1-1（2027-01-01）：落盘到 `tmp/sessions.db`（env `QD_SDK_SESSION_DB` 可覆盖），
        session_id 用当前会话 id（`qd_hooks.current_session_id`）稳定键 ⇒ 进程重启 /
        `_sessions` LRU 淘汰后同会话仍能续上上下文；未绑定会话 id 时退回随机 id。
        """
        s = getattr(self, "_sdk_session", None)
        if s is None:
            try:
                from agents.memory.sqlite_session import SQLiteSession
            except Exception as exc:  # noqa: BLE001 —— 不可用则退化为宿主 messages 兜底（见 _host_input_items）
                logger.warning("[qd_sdk] SQLiteSession 不可用: %s", exc)
                return None
            import uuid
            _sid = ""
            try:
                from ..qd_hooks import current_session_id
                _sid = str(current_session_id() or "").strip()
            except Exception:  # noqa: BLE001 —— 钩子不可用退回随机 id（不阻断）
                _sid = ""
            session_id = ("qd_sdk_" + _sid) if _sid else ("qd_sdk_" + uuid.uuid4().hex[:12])
            db_path = self._session_db_path()
            try:
                s = SQLiteSession(session_id=session_id, db_path=db_path)
            except Exception as exc:  # noqa: BLE001 —— 文件库不可用退回内存（行为同旧）
                logger.warning("[qd_sdk] SQLiteSession 落盘初始化失败，退回 :memory:: %s", exc)
                s = SQLiteSession(session_id=session_id)
            self._sdk_session = s
        return s

    def _host_input_items(self):
        """L1 修：SQLiteSession 不可用时，把宿主 messages 转成 SDK input items 兜底

        legacy QDAgent 有 LocalMemory/PostgresMemory 跨轮记忆；SDK 路径若 SQLiteSession
        不可用（import 失败），Runner.run_sync(text) 只看得到单条 user ⇒ 跨轮上下文
        全丢（降智点）。这里把宿主 messages（grounding 语料 / trace / 卡片同源维护，
        跨轮累积）转成 SDK OpenAI 兼容 input items，作为无 session 时的等价兜底。

        system 消息跳过（SDK 由 agent.instructions 单独 seed，重复会冲突）；
        assistant(含 tool_calls) / tool 按原顺序透传，OpenAI 格式 SDK 直接接受。
        """
        items = []
        for m in (getattr(self, "messages", None) or []):
            role = m.get("role")
            if role == "system":
                continue
            if role == "assistant" and m.get("tool_calls"):
                items.append({"role": "assistant",
                              "content": m.get("content") or "",
                              "tool_calls": m["tool_calls"]})
            elif role == "tool":
                items.append({"role": "tool", "name": m.get("name") or "",
                              "content": m.get("content") or "",
                              "tool_call_id": m.get("tool_call_id") or ""})
            else:
                items.append({"role": role, "content": m.get("content") or ""})
        return items

    def _max_turns(self) -> int:
        """SDK 轮次上限：QD_SDK_MAX_TURNS > config.step_limit(>0) > 默认 60。

        legacy run_step_cap/step_limit 默认都是 0（无上限）⇒ 上限别设太低：
        实测 「半导体板块资金流入流出」走 bash 取数用了 30+ 轮，30 会误杀正常长任务。
        """
        import os
        raw = (os.getenv("QD_SDK_MAX_TURNS") or "").strip()
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                pass
        sl = int(getattr(self.config, "step_limit", 0) or 0)
        return sl if sl > 0 else 60

    def _turns_left(self, cap: int) -> int:
        """本轮 run 剩余模型调用预算（2027-01-02）：cap − 本轮已用（含各 Runner 调用）。
        预算跨「主跑 / stray 重试 / 交付续跑」共用同一上限，避免单条消息最多跑
        3×max_turns（实测 112 轮）。读不到计数时退回 cap（fail-open）。"""
        try:
            used = int(getattr(self._stop_hooks, "calls", 0) or 0)
        except Exception:  # noqa: BLE001
            return int(cap)
        return max(0, int(cap) - used)

    def _trim_filter(self):
        """SDK ToolOutputTrimmer：旧轮超大 tool 输出→预览（RunConfig.call_model_input_filter）。"""
        import os
        if (os.getenv("QD_SDK_TRIM_TOOL_OUTPUTS") or "1").strip().lower() in (
                "0", "false", "no", "off"):
            return None
        try:
            from agents.extensions import ToolOutputTrimmer
            return ToolOutputTrimmer(
                recent_turns=int(os.getenv("QD_SDK_TRIM_RECENT_TURNS", "2")),
                max_output_chars=int(os.getenv("QD_SDK_TRIM_MAX_CHARS", "6000")),
                preview_chars=int(os.getenv("QD_SDK_TRIM_PREVIEW_CHARS", "1000")),
            )
        except Exception:  # noqa: BLE001
            return None

    def _session_limit(self) -> int:
        """会话历史条数上限（<=0 ⇒ 不限）。单一解析点（_session_settings 与告警共用）。"""
        import os
        raw = (os.getenv("QD_SDK_SESSION_LIMIT") or "").strip()
        try:
            return int(raw) if raw else 400
        except ValueError:
            return 400

    def _session_settings(self):
        """SDK SessionSettings(limit)：按条数限制会话历史取回（<=0 = 不限）。"""
        limit = self._session_limit()
        if limit <= 0:
            return None
        try:
            from agents.memory import SessionSettings
            return SessionSettings(limit=limit)
        except Exception:  # noqa: BLE001
            return None

    def _error_handlers(self):
        """SDK RunErrorHandlers：max_turns 触顶→保留最后答复并附收尾说明（不再抛异常）。"""
        def _on_max_turns(inp):
            from agents.run_error_handlers import RunErrorHandlerResult
            from agents.items import ItemHelpers
            try:
                last = ItemHelpers.text_message_outputs(
                    list(getattr(inp.run_data, "new_items", None) or []))
            except Exception:  # noqa: BLE001
                last = ""
            note = ("（已达到本轮最大步数上限，自动收尾；可回复「继续」接着处理，"
                    "或缩小问题范围后重试。）")
            last = str(last or "").strip()
            return RunErrorHandlerResult(
                final_output=(last + "\n\n" + note) if last else note)
        return {"max_turns": _on_max_turns}

    def _run_config(self, *, model_settings=None, trim=True):
        """统一 RunConfig：SDK tracing（自建 processor）+ SessionSettings(limit) + ToolOutputTrimmer。"""
        kw = {"tracing_disabled": True}
        try:
            from agents.tracing import gen_trace_id
            from .tracing import install_trace_processor
            install_trace_processor()
            tid = gen_trace_id()
            self._sdk_trace_ids.append(tid)
            kw["tracing_disabled"] = False
            kw["trace_id"] = tid
            kw["workflow_name"] = "qd_agent"
        except Exception:  # noqa: BLE001 —— tracing 不可用退化为关闭
            kw["tracing_disabled"] = True
        if model_settings is not None:
            kw["model_settings"] = model_settings
        ss = self._session_settings()
        if ss is not None:
            kw["session_settings"] = ss
        if trim:
            tf = self._trim_filter()
            if tf is not None:
                kw["call_model_input_filter"] = tf
        # ★ 2026-12-31（openclaw 助手修，修改文档 A-6）：
        #   SDK 的 RunConfig.tool_not_found_behavior 默认是 "raise_error"（openai-agents
        #   0.30.0 上实例化 RunConfig() 实测），而模型会幻觉出不存在的工具名 —— 尤其工具地图
        #   里标注「仅代码调用」的 code-only 工具名被当直调时（tool_bridge 用 is_enabled 把它们
        #   挡在下发面之外，但模型仍可能从工具地图文本里见到并直接调用）。
        #   默认 raise_error 会让**整轮抛异常**，项目代码零处理。
        #   改成 return_error_to_model：错误当结果回给模型，让它自我纠正 —— 与
        #   tool_bridge 的 timeout_behavior="error_as_result" 同一口径。
        kw["tool_not_found_behavior"] = "return_error_to_model"
        return RunConfig(**kw)

    def _main_model_settings(self):
        """主循环的模型质量旋钮（P1-4）。**未配置任何项时返回 `None`** ⇒ 与不传完全等价。

        【为什么需要】`_run_config` 早就接受 `model_settings`，但主循环三处调用**全部无参**，
        只有辅助的 `_rewrite_round` 传了 `ModelSettings(tool_choice="none")`。结果是：
        整条链上“想得最多的那次调用”（主推理循环）恰恰是唯一没有智力旋钮的，而
        temperature / thinking 只接在 `llm.complete()`、`claim_extract_llm` 等旁路。

        【为什么不自己解析 env】复用已有真源，不另立一套名字：
          · `AGENT_LLM_TEMPERATURE` —— 运行档早已把它当 temperature 的记录名
            （`audit/trace_adapter.py` 写进复现元数据），这里沿用同一个名字，避免
            “记录用一个名、实际用另一个名”导致复现元数据说谎；
          · `QD_LLM_THINKING` —— 判据直接调 `llm._thinking_disabled()`，与 `complete()`
            / direct 通道**共用同一份实现**（M15 注释已强调“共用同一判据”）。

        【为什么 thinking 走 extra_body】与 `llm._with_thinking_default` 同口径：
        `{"thinking": {"type": "disabled"}}` 经 extra_body 透传给服务端；
        只在**显式关闭**时才注入，缺省不注入（避免换 provider 时把未知字段打进请求体）。

        Returns:
            `agents.ModelSettings` 或 `None`（未配置 ⇒ 调用方不传该 kwarg，行为不变）。
        """
        kw: dict = {}
        import os
        raw = (os.getenv("AGENT_LLM_TEMPERATURE") or "").strip()
        if raw:
            try:
                kw["temperature"] = float(raw)
            except (TypeError, ValueError):
                logger.warning("[qd_sdk] AGENT_LLM_TEMPERATURE 非数值，忽略: %r", raw)
        try:
            from ..llm import _thinking_disabled
            if _thinking_disabled():
                kw["extra_body"] = {"thinking": {"type": "disabled"}}
        except Exception as _e:  # noqa: BLE001 —— 旋钮不可用绝不阻断主循环
            logger.debug("[qd_sdk] thinking 开关读取失败(忽略): %s", _e)
        if not kw:
            return None
        try:
            from agents import ModelSettings
            return ModelSettings(**kw)
        except Exception as _e:  # noqa: BLE001 —— SDK 不接受这些字段时退回原行为
            logger.warning("[qd_sdk] 主循环 ModelSettings 构造失败，退回默认行为: %s", _e)
            return None

    def _rewrite_round(self, prompt: str):
        """grounding 重写轮：带历史（to_input_list）跑一次纯文字回合。

        用同一 agent（工具仍在 schema 里，历史 tool_calls 才合法）+ SDK ModelSettings
        tool_choice="none" 禁止再取数（此前用无工具 agent 会报 Tool xxx not found）。

        L1+F3 修：SQLiteSession 不可用时，主 run 已用 `_host_input_items()` 兜底，
        `_last_input_items` 含完整历史（含合法 tool_calls+tool 对）→ 安全重写。
        首轮即失败（`_last_input_items` 为 None）时退化为单条 user。
        """
        items = getattr(self, "_last_input_items", None)
        if items:
            items = list(items) + [{"role": "user", "content": str(prompt)}]
        else:
            items = [{"role": "user", "content": str(prompt)}]
        try:
            from agents import ModelSettings
            res = Runner.run_sync(
                self._agent, input=items, context=self,
                run_config=self._run_config(
                    model_settings=ModelSettings(tool_choice="none"), trim=False),
                max_turns=2)
            self._note_usage(res)
            # D-D 修（2026-12-31）：重写产出写回 host.messages——grounding 重取
            #   语料读的是 host.messages，不回写则新数字仍判不可溯源。
            _rw = str(res.final_output)
            self.add_message("assistant", _rw)
            return RunStatus.IDLE.value, _rw
        except Exception as exc:  # noqa: BLE001
            return RunStatus.ERROR.value, f"[rewrite_error] {type(exc).__name__}: {exc}"

    def _delivery_check_enabled(self) -> bool:
        """交付词面核对是否适用（域卡片 `policy.delivery_check`，默认适用）。

        P1-1（2027-01-02）：**域未知 ⇒ 不做域特定核对**（返回 False）。
        旧实现空域 return True，而 `wiring.deliverables([], q)` 会把空域扩成全域 ⇒
        纯代码问句被塞进金融交付要求、可能触发整轮 LLM 续跑（同类 bug
        qd_service.py:1499 修过一次，这条是漏网的）。域未知时不做域特定要求。
        """
        try:
            doms = list(self._run_domains() or [])
        except Exception:  # noqa: BLE001
            doms = []
        if not doms:
            return False
        try:
            from ..domain_profiles import load_profile
            return any(bool(load_profile(str(d)).policy.get("delivery_check", True))
                       for d in doms if str(d).strip())
        except Exception:  # noqa: BLE001
            return True

    def _last_user_query_from_messages(self) -> str:
        """从 messages 的 user 段提取 `[用户问题]` 标记后的问句（无标记返回空串）。"""
        import re
        for m in reversed(self.messages or []):
            if m.get("role") != "user":
                continue
            c = str(m.get("content") or "")
            mm = re.search(r"\[用户问题\]\s*\n(.+?)(?:\n\n|\Z)", c, re.S)
            if mm:
                return mm.group(1)
        return ""

    def _delivery_verdicts(self, text: str):
        """返回 (verdicts, uncovered)；无交付物声明/异常返回 ([], [])。"""
        try:
            from ..domain_packs import wiring as _wiring
            _q = self._last_user_query_from_messages()
            _dels = _wiring.deliverables(self._run_domains(), _q or "")
        except Exception:  # noqa: BLE001
            return [], []
        if not _dels:
            return [], []
        try:
            from ..utils.delivery_coverage import delivery_verdicts
            verdicts = delivery_verdicts(str(text or ""), _dels)
        except Exception:  # noqa: BLE001
            return [], []
        uncovered = [v.get("deliverable") for v in verdicts
                     if v.get("verdict") == "missing"]
        return verdicts, uncovered

    def _emit_delivery_check(self, verdicts, uncovered, continuation: bool) -> None:
        if not verdicts or self.trace is None:
            return
        try:
            self.trace.emit(
                "delivery_check",
                total=len(verdicts),
                covered=sum(1 for v in verdicts if v.get("verdict") == "covered"),
                uncovered=[str(u)[:60] for u in uncovered[:12]],
                continuation=bool(continuation),
            )
        except Exception:  # noqa: BLE001
            pass

    def run(self, task, **kw):
        from ..qd_grounding import _label_hold

        text = str(task)
        self._steps_taken = 0
        self.tool_call_errors = []
        self._sdk_trace_ids = []
        # 2027-01-02：本轮 run 的模型调用计数清零（轮次预算跨 Runner 调用共用）
        try:
            self._stop_hooks.calls = 0
        except Exception:  # noqa: BLE001
            pass
        # 2027-01-02：循环摘除状态按 run 重置（工具面恢复，避免跨轮残留）
        try:
            self._run_disabled_tools = set()
            self._tool_streak_name = ""
            self._tool_streak = 0
        except Exception:  # noqa: BLE001
            pass
        self._qd_run_msg_anchor_idx = len(self.messages)
        self._last_input_items = None
        self._qd_continuation_used = False
        self._qd_uncovered = None
        # D-E 修（2026-12-31）：跨 run 状态泄漏——上轮残留会污染本轮
        self._qd_delivery_acc = None
        # 病D：每轮清空工具概率旁路，避免上轮概率注入本轮 claim
        self._qd_pred_probs = {}
        self._sdk_usage = {"input": 0, "output": 0, "cached": 0}
        self._usage_snapshot = None
        self._qd_cards_active = []
        # pre_plan 卡片（memory_loop / fewshot 注入；与 QDAgent._run_inner 同口径）
        # ★ 2026-12-31（openclaw 助手修，修改文档 A-5）：
        #   原实现把注入走 self.add_message(...) 只写进 host.messages（宿主投影）。
        #   但本类实际调用是 —— session 可用时（SQLiteSession 可导入，恒成立）：
        #       Runner.run_sync(self._agent, text if _input_items is None else _input_items, ...)
        #   而 _input_items 只在 _session is None 时才构造 ⇒ **input 就是 text**。
        #   于是 add_message 写的注入既不在 input 里、也没写进 SDK session ⇒ **模型看不到**。
        #   后果：fewshot 与 memory_loop 两张卡的「工作记忆注入」在生产路径上完全无效。
        #   修法：与下方【动态上下文】、【校准参考】两段同口径 —— **改 text 本身**。
        #
        #   ⚠️ 两个返回值的语义**不同**，别混用（看 `_card_dispatch` 的 return）：
        #     · 第一个 block —— 仅当某张卡返回了 **terminal block** 时才非 None，
        #       内容是**拒绝/阻断消息**（形如 {"output": ..., "success": False}）；
        #     · 第二个 inject_text —— 才是**注入文本**（advise / inject_context / rewrite 的拼接）。
        #     fewshot 与 memory_loop 产出的都是 `Effect("advise", ...)` ⇒ 走 injects ⇒ **在 inject_text 里**。
        #     所以：只有 inject_text 该拼进任务文本；block 绝不能拼（会把拒绝消息当成上下文）。
        try:
            self._pblock, pinj = self._card_dispatch("pre_plan", task=task, query=task)
            if pinj and str(pinj).strip():
                text = text + ("\n\n【工作记忆注入】\n" + str(pinj) + "\n"
                               "以上为外置工作记忆参考——据当前任务选取有用条目，"
                               "不重复上面已记录的探索；以本轮工具取数为准。")
            if self._pblock:
                # pre_plan 阶段出现 terminal block：不拼进任务文本（那会污染上下文），
                # 也不静默丢弃 —— 留日志，便于发现哪张卡在 pre_plan 就阻断了。
                logger.warning("[qd_sdk] pre_plan 卡片返回 block（未拼入任务文本）：%s",
                               str(self._pblock)[:200])
        except Exception:  # noqa: BLE001
            pass
        try:
            text = self._dynamic_context_text(text)
        except Exception:  # noqa: BLE001 —— 动态上下文是提示面，失败不阻断
            pass
        # 校准参考（复用 weight_hints，与 legacy 同口径）
        try:
            from ..chain.weight_hints import snapshot as _ws
            _dc = (_ws() or {}).get("domain_calib") or {}
            _rds = self._run_domains()
            _dom = str(_rds[0]) if _rds else ""
            _dm = _dc.get(_dom) if _dom else None
            _v = None
            if _dm is not None:
                try:
                    _v = float(_dm)
                except (TypeError, ValueError):
                    _v = None
            if _v is not None and 0 <= _v <= 1:
                text = text + ("\n\n【校准参考】你对%s历史预测的概率校准可靠度约 %.0f/100"
                               "——结论给置信度时按此校准（校准质量非胜率，历史统计窗口参考）。"
                               % (_dom, _v * 100))
        except Exception:  # noqa: BLE001
            pass
        try:
            self._collector = self._aftercare._make_collector(task)
        except Exception:  # noqa: BLE001
            self._collector = None
        collector_ok = self._collector is not None
        if self.trace is not None:
            try:
                self.trace.run_start(self, text)
            except Exception:  # noqa: BLE001
                pass
        _session = self._get_session()
        # S-3 修：session 正常时 user 文本由 SDK session 记录、投影接管——
        #   跳过 host 双写；session 不可用（兜底路径）时仍需 host 副本。
        if _session is None:
            self.add_message("user", text)
        self._agent.model = self._thread_model()
        for _sub in (getattr(self, "_subagents", None) or {}).values():
            try:
                _sub.model = self._agent.model
            except Exception:  # noqa: BLE001
                pass
        _input_items = None
        if _session is None:
            # L1 修：SQLiteSession 不可用时，用宿主 messages 兜底（等价 legacy LocalMemory）
            _input_items = self._host_input_items() + [{"role": "user", "content": text}]
        # S-3 修：投影差值基线（session 新增 item 的起点）
        self._pre_items = list(getattr(self, "_last_input_items", None) or [])
        # 主循环质量旋钮（P1-4）：取一次复用三处 Runner.run_sync（主跑 / stray 重试 /
        # 交付续跑），保证同一次 run 内三次调用的采样参数一致。未配置时为 None ⇒
        # _run_config 不加 model_settings kwarg，与改动前逐字节一致。
        _main_ms = self._main_model_settings()
        # 2027-01-02 轮次预算：本轮总上限（跨 主跑 / stray / 交付续跑 共用）
        _turns_cap = self._max_turns()
        try:
            res = Runner.run_sync(self._agent,
                                  text if _input_items is None else _input_items,
                                  context=self,
                                  run_config=self._run_config(model_settings=_main_ms),
                                  max_turns=_turns_cap,
                                  error_handlers=self._error_handlers(),
                                  session=_session)
            self._capture_result(res)
            status, message = RunStatus.IDLE.value, str(res.final_output)
        except _SdkStopRequested:
            # F1 修 D1：on_llm_start 探针命中停止位 → INTERRUPTED（qd_service 检查此分支）
            status, message = RunStatus.INTERRUPTED.value, "[user_stopped]"
        except Exception as exc:  # noqa: BLE001 —— 与 QDAgent.run 同款：异常转 status
            status, message = RunStatus.ERROR.value, f"[run_error] {type(exc).__name__}: {exc}"
        # 游离 <tool_call> 文本纠正（对齐 mimo step 的 stray 检测：改回正常工具调用重试）
        # L1+F3 修：_session is None 时主 run 已用 `_host_input_items()` 兜底，
        #   `_last_input_items` 含完整历史 → 可安全纠正（不再 fail-closed 跳过）。
        _stray = 0
        while (status == RunStatus.IDLE.value and "<tool_call>" in str(message or "")
               and _stray < 2):
            _stray += 1
            # 2027-01-02：重试不得绕开总轮次预算
            _left = self._turns_left(_turns_cap)
            if _left <= 0:
                break
            try:
                _corr = ("上一次回复把工具调用写成了 <tool_call> 文本，无法被解析执行。"
                         "请改用标准工具调用（function call）；若无需再调用工具，"
                         "请直接用自然语言给出最终结论。")
                _input = (_corr if _session is not None
                          else (list(getattr(self, "_last_input_items", None) or [])
                                + [{"role": "user", "content": _corr}]))
                res = Runner.run_sync(self._agent, _input, context=self,
                                      run_config=self._run_config(model_settings=_main_ms),
                                      max_turns=_left,
                                      error_handlers=self._error_handlers(),
                                      session=_session)
                self._capture_result(res)
                status, message = RunStatus.IDLE.value, str(res.final_output)
            except Exception as exc:  # noqa: BLE001
                status = RunStatus.ERROR.value
                message = f"[stray_retry_error] {type(exc).__name__}: {exc}"
                break
        if status == RunStatus.IDLE.value and "<tool_call>" in str(message or ""):
            status = RunStatus.EMPTY.value
            message = "（模型返回了无法解析的工具调用文本，未生成结论；请重试或换个问法）"
        # S-3 修：session 正常时 final assistant 已由投影捕获（消除双写）；
        #   session 不可用时仍需 host 副本（_host_input_items 兜底 + grounding 语料）。
        if _session is None:
            self.add_message("assistant", str(message))

        # 交付物闭合核对（自 legacy qd_agent._run_inner step() 的 delivery_check 迁入）：
        # Idle 时把最终文本与本轮技能/域声明的 deliverables 对账；未覆盖 ⇒ 注入续跑指令再走一轮
        # （每轮至多一次）；每次 Idle 落 delivery_check trace（续跑前后各一次）。
        try:
            _v, _unc = self._delivery_verdicts(message)
            _cont_used = bool(getattr(self, "_qd_continuation_used", False))
            self._qd_uncovered = _unc or None
            # P1-1：continuation 标记也受域门控（trace 与真实行为一致）
            self._emit_delivery_check(_v, _unc,
                                      bool(_unc) and not _cont_used
                                      and self._delivery_check_enabled())
            if (_unc and not _cont_used and status == RunStatus.IDLE.value
                    and self._delivery_check_enabled()
                    and self._turns_left(_turns_cap) > 0):
                # L1+F3 修：_session is None 时主 run 已用 `_host_input_items()` 兜底，
                #   `_last_input_items` 含完整历史 → 可安全续跑（不再 fail-closed 跳过）。
                self._qd_continuation_used = True
                _left = self._turns_left(_turns_cap)
                _prompt = _DELIVERY_CHECK_PROMPT.format(items="；".join(_unc))
                # S-3 修：session 正常时续跑 user 由 SDK 记录、投影接管
                if _session is None:
                    self.add_message("user", _prompt)
                _input = (_prompt if _session is not None
                          else (list(getattr(self, "_last_input_items", None) or [])
                                + [{"role": "user", "content": _prompt}]))
                res = Runner.run_sync(self._agent, _input, context=self,
                                      run_config=self._run_config(model_settings=_main_ms),
                                      max_turns=_left,
                                      error_handlers=self._error_handlers(),
                                      session=_session)
                self._capture_result(res)
                status, message = RunStatus.IDLE.value, str(res.final_output)
                if _session is None:
                    self.add_message("assistant", str(message))
                _v2, _unc2 = self._delivery_verdicts(message)
                self._qd_uncovered = _unc2 or None
                self._emit_delivery_check(_v2, _unc2, False)
        except Exception as exc:  # noqa: BLE001 —— 交付核对旁路 fail-open
            logger.debug("[qd_sdk] delivery_check 跳过(fail-open): %s", exc)

        # 数字溯源门（复用 GroundingService；内部按 config.grounding_gate 开关）
        try:
            status, message = self._grounding._run_grounding_gate(
                status, message, run_rewrite=self._rewrite_round)
        except Exception as exc:  # noqa: BLE001 —— 守卫旁路 fail-open，不吞答复
            logger.warning("[qd_sdk] grounding gate 异常(fail-open): %s: %s",
                           type(exc).__name__, exc)

        # 证据审查（hold 只加标注，不改写正文）
        if status not in (RunStatus.TRUNCATED.value, RunStatus.EMPTY.value,
                          RunStatus.BUDGET_WRAPPED.value, RunStatus.STEP_WRAPPED.value,
                          RunStatus.GROUNDING_FAILED.value, RunStatus.INTERRUPTED.value,
                          RunStatus.ERROR.value):
            try:
                _evidence = self._grounding._evidence_digest()
                _review = self._grounding._run_evidence_review_call(message, _evidence)
                _verdict = _review.get("verdict") if isinstance(_review, dict) else "unknown"
                if _verdict == "hold":
                    message = _label_hold(message, str(_review.get("reason") or ""), compact=False)
                self._emit("evidence_review", **{
                    "verdict": _verdict,
                    "reason_head": str(_review.get("reason") or "")[:80],
                    "delivered": "labeled" if _verdict == "hold" else "skipped",
                    "digest_chars": len(_evidence)})
            except Exception as exc:  # noqa: BLE001
                logger.debug("[qd_sdk] evidence review 跳过(fail-open): %s", exc)

        # 交付闸（pre_deliver 卡片 + 定向修复→复验）—— 与 legacy 同序：grounding/证据审查之后
        try:
            message = apply_pre_deliver_gate(self, message, status)
        except Exception as exc:  # noqa: BLE001 —— 卡片旁路 fail-open
            logger.warning("[qd_sdk] pre_deliver gate 异常(fail-open): %s: %s",
                           type(exc).__name__, exc)

        # 交付时确定性 claim 登记（Idle 才登记）
        if status == RunStatus.IDLE.value:
            try:
                _cnote = self._register_delivery_claims(message)
                if _cnote:
                    message = (message or "") + "\n\n" + _cnote
            except Exception:  # noqa: BLE001
                pass

        # post_deliver / on_trace 卡片；随后收尾链（追责/C3P/案例/run_finish）
        try:
            self._card_dispatch("post_deliver", message=message, status=status)
            self._card_dispatch("on_trace", message=message, status=status)
        except Exception:  # noqa: BLE001
            pass
        self._flush_usage_to_model()
        # SDK tracing → 轨迹树（2026-12-31 替换 trace_collector：span 并入 collector）
        try:
            if self._collector is not None and self._sdk_trace_ids:
                self._collector.ingest_sdk_traces(self._sdk_trace_ids)
        except Exception as exc:  # noqa: BLE001 —— 轨迹旁路 fail-open
            logger.debug("[qd_sdk] ingest_sdk_traces 跳过(fail-open): %s", exc)
        try:
            self._aftercare._spawn_tail(message, status, self.trace)
        except Exception as exc:  # noqa: BLE001 —— 收尾是旁路，失败不阻断答复
            logger.warning("[qd_sdk] aftercare tail 异常(fail-open): %s: %s",
                           type(exc).__name__, exc)
            if self.trace is not None:
                try:
                    self.trace.run_finish(self, message, status)
                except Exception:  # noqa: BLE001
                    pass
        else:
            if not collector_ok and self.trace is not None:
                try:
                    self.trace.run_finish(self, message, status)
                except Exception:  # noqa: BLE001
                    pass
        return status, message


def build_sdk_agent(model, env, **cfg):
    return SDKBridgeAgent(model, env, **cfg)


# ═══════════════════════════════════════════════════════════════
# 卡片薄适配 / 交付闸 / SDK 模型构建
#（2027-01-01 自 qd_sdk/cards.py、qd_sdk/deliver_repair.py、qd_sdk/model.py
#  原样内联：删文件不删逻辑；三文件均为薄转发/薄编排，调用方只本模块）
# ═══════════════════════════════════════════════════════════════

_CARDS_LOADED = {"done": False}


def ensure_cards_loaded() -> None:
    """启动期装载卡片（幂等；失败 fail-open，与 QDAgent.__init__ 同口径）。"""
    if _CARDS_LOADED["done"]:
        return
    try:
        from ..cards.runtime import load_cards
        load_cards()
    except Exception as _swallowed:  # noqa: BLE001 —— 卡片装载失败不阻断主链
        # 2027-01-01（2.1 装载失败可见）：原 `pass` 静默 ⇒ 卡片全废也无人知；
        # 改 _warn_once（每进程一次告警 + health 计 degraded）。
        _warn_once("qd_sdk/agent.py:ensure_cards_loaded",
                   "【qd_sdk/agent.py】卡片装载失败（fail-open，本轮卡片面不可用）: %s: %s",
                   type(_swallowed).__name__, _swallowed)
    _CARDS_LOADED["done"] = True


def _card_ctx(host, **ctx) -> dict:
    """卡片派发 ctx 的**单一构造点**（run_id / agent / trace / step / step_limit / domains）。

    【为什么必须单一真源】`cards/runtime.emit` 依赖其中三个键，缺任一个都是**静默降级**，
    不报错、不告警：
      · `run_id`  —— 去重集合按 run 分桶；缺失 ⇒ 全部挤进 "" 同一个桶，**跨 run 互相抑制**，
                     且 begin_turn 不按轮开启。
      · `trace`   —— `_leave_trace` 首行 `if trace is None: return` ⇒ card_hit/card_skip
                     **永不落盘**，事后无法回答「这张卡本轮到底生效了吗」。
      · `domains` —— `run_domains=[]` 按语义是「域未知 ⇒ 通用执行」⇒ **域过滤恒放行**，
                     金融域卡会串进非金融轮。
    此前 pre_action 走 run_cards 自拼 {agent, tool, action} 三键，上述三项降级**同时发生**。
    """
    try:
        from ..qd_hooks import current_run_id
        rid = str(ctx.get("run_id") or current_run_id() or "")
        if rid and getattr(host, "_card_turn_started", "") != rid:
            from ..cards.runtime import get_runtime
            get_runtime().begin_turn(rid)
            host._card_turn_started = rid
    except Exception:  # noqa: BLE001 —— ctx 组装绝不阻断主链
        rid = str(ctx.get("run_id") or "")
    ctx.setdefault("run_id", rid)
    ctx.setdefault("agent", host)
    if host is None:
        return ctx
    try:
        ctx.setdefault("trace", getattr(host, "trace", None))
        ctx.setdefault("step", getattr(host, "_steps_taken", 0))
        ctx.setdefault("step_limit",
                       int(getattr(getattr(host, "config", None), "step_limit", 0) or 0))
        ctx.setdefault("domains", host._run_domains())
    except Exception:  # noqa: BLE001 —— 单键取不到就缺，不影响其余键
        pass
    return ctx


def dispatch(hook: str, ctx: dict, runtime=None) -> list:
    """派发卡片，返回 Emission 列表。runtime 仅供测试注入，生产走单例。"""
    ensure_cards_loaded()
    rt = runtime
    if rt is None:
        from ..cards.runtime import get_runtime
        rt = get_runtime()
    return list(rt.emit(hook, ctx or {}))


def active_effects(emissions) -> list:
    """只取 active 身份的 Effect（shadow 只记账不生效，见 cards/runtime.py:215-255）。"""
    out: list = []
    for em in emissions or []:
        if getattr(em, "status", "") != "active":
            continue
        out.extend(getattr(em, "effects", []) or [])
    return out


def run_cards(hook: str, ctx: dict, runtime=None) -> list:
    """派发并返回 active 卡的 Effect 列表。"""
    return active_effects(dispatch(hook, ctx, runtime=runtime))


def first_block(effects):
    """取第一条 kind == 'block' 的 Effect（pre_action / pre_deliver 用）。"""
    for e in effects or []:
        if getattr(e, "kind", "") == "block":
            return e
    return None


def make_pre_action_guardrail():
    """pre_action 卡 → SDK ToolInputGuardrail（命中 block 即 reject_content，run 不终止）。

    ⚠ SDK 只有 allow / reject 二值：卡片 advise 在此路径无注入通道（生产是 add_message），
    仅 block 生效——与 anti_pattern 当前主要产出（block/metric）不冲突。
    """
    from agents import ToolGuardrailFunctionOutput, tool_input_guardrail

    @tool_input_guardrail
    def _pre_action_guardrail(data):
        try:
            tc = getattr(data, "context", None)
            host = getattr(tc, "context", None) if tc is not None else None
            tool_name = str(getattr(tc, "tool_name", "") or "")
            raw = getattr(tc, "tool_arguments", "") or "{}"
            try:
                params = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:  # noqa: BLE001 —— 参数非 JSON 时按空对象派发
                params = {}
            effs = run_cards("pre_action", _card_ctx(
                host, tool=tool_name,
                action={"tool": tool_name, "params": params}))
            block = first_block(effs)
            if block is not None:
                payload = getattr(block, "payload", None)
                msg = (payload.get("message") if isinstance(payload, dict)
                       else str(payload or "")) or f"card blocked {tool_name}"
                return ToolGuardrailFunctionOutput.reject_content(msg)
        except Exception:  # noqa: BLE001 —— 卡片异常 fail-open，不阻断主链
            pass
        return ToolGuardrailFunctionOutput.allow()

    return _pre_action_guardrail


def apply_pre_deliver_gate(host, message, status):
    """对最终交付文本跑 pre_deliver 卡片：返回可能被修复/贴横幅/追加注入后的 message。

    【为什么不用 SDK output_guardrail 承载 pre_deliver】
    SDK output_guardrail 只在 Runner.run 返回前跑；而既有交付契约要求 pre_deliver 发生在
    「数字溯源门（grounding 重写）/证据审查之后」。顺序无法由 guardrail 表达 ⇒ 桥接为
    post-processing（本函数），语义与 legacy qd_agent.run() 的 pre_deliver 段逐条对齐：
      validate → 命中可修复 block 时定向修 1 轮 → 复验（revalidate=True，不重复记账）→
      通过用修复稿；否则贴横幅/原文不改（fail-open）。
    【易错点】修复/复验函数一律复用 qd_deliver_repair / GroundingService，不重写文案。
    """
    from ..chain.run_status import RunStatus
    from ..qd_deliver_repair import repair_blocked_text, repair_enabled

    msg = str(message or "")
    try:
        dblock, dinj = host._card_dispatch("pre_deliver", message=msg, status=status)
    except Exception:  # noqa: BLE001 —— 卡片旁路 fail-open
        return msg

    if (dblock and isinstance(dblock, dict)
            and (dblock.get("metadata") or {}).get("repair")
            and status == RunStatus.IDLE.value
            and repair_enabled()):
        rbtxt = str(dblock.get("output") or dblock.get("message") or "")
        try:
            fixed = repair_blocked_text(msg, rbtxt)
        except Exception:  # noqa: BLE001 —— 修复是增强
            fixed = None
        rwhy = ("no_repair" if not fixed else
                host._grounding.guard_deliver_segment(fixed, base_len=0, max_total=0))
        if fixed and not rwhy:
            db2, dj2 = host._card_dispatch("pre_deliver", message=fixed,
                                           status=status, revalidate=True)
            if not db2:
                msg = fixed
                dblock = None
                dinj = dj2
                host._emit("deliver_repair", ok=True)
            else:
                host._emit("deliver_repair", ok=False, reason="still_hit")
        else:
            host._emit("deliver_repair", ok=False, reason=str(rwhy)[:60])

    if (dblock and isinstance(dblock, dict)
            and (dblock.get("metadata") or {}).get("repair")
            and status == RunStatus.IDLE.value
            and not repair_enabled()):
        host._emit("deliver_repair", ok=False, reason="disabled")

    if dblock:
        if isinstance(dblock, dict):
            btxt = str(dblock.get("message") or dblock.get("output") or "")
        else:
            btxt = str(dblock or "")
        if btxt.strip():
            msg = btxt + "\n\n" + msg

    if dinj:
        why = host._grounding.guard_deliver_segment(
            dinj, base_len=len(msg), max_total=0)
        if why:
            host._emit("card_inject_rejected", kind="inject_context",
                       reason=why, chars=len(str(dinj)))
        else:
            msg = msg + "\n\n" + dinj
    return msg


def build_sdk_model(
    provider=None, model=None, base_url=None, api_key=None,
    timeout=None, signature_store=None,
):
    """构建 SDK 模型（并可选接上 reasoning_signature 保链）。

    【为什么不另写 provider 表】`llm.py::PROVIDERS` 是 agent 链路唯一口径，另写一份必然漂移。
    本函数只做「翻译成 SDK 对象」，base_url / api_key / model 一律由 resolve_provider 从 env 读。
    【易错点】google 的 base_url 必须带 /openai（llm.py 注释已警告：原生 /v1beta 会 404）。

    Args:
        timeout：秒（float/int），传入对应 mimo 的 ``QD_LLM_TIMEOUT`` 语义；
            None 时走 AsyncOpenAI 默认（600s）。
        signature_store：本 host 专属的 `SignatureStore`。传 None 时新建一个（仍然保链，
            但调用方拿不到 store，无法跨 Model 复用）；传入则保链共用该 store。

    Returns:
        `OpenAIChatCompletionsModel`。保链失败/不适用时静默退化为不保链，不抛错。
    """
    from openai import AsyncOpenAI
    from agents import OpenAIChatCompletionsModel
    from .. import llm as _llm
    from .reasoning import SignatureStore, install_reasoning_signature_chain

    spec = _llm.resolve_provider(provider=provider, model=model,
                                 base_url=base_url, api_key=api_key)
    client = AsyncOpenAI(api_key=spec.api_key, base_url=spec.base_url,
                         timeout=timeout)
    # A-2：把 reasoning_signature 保链接到 client 上（在 create 这一层，不经 Converter）。
    store = signature_store if signature_store is not None else SignatureStore()
    install_reasoning_signature_chain(client, store)
    m = OpenAIChatCompletionsModel(model=spec.model, openai_client=client)
    # 把 store 挂到 model 上，便于 host 持有/测试断言（SDK 不认这个属性，无副作用）。
    try:
        m._qd_signature_store = store        # type: ignore[attr-defined]
    except Exception:                       # noqa: BLE001
        pass
    return m
