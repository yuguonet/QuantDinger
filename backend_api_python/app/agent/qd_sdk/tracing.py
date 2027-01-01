# -*- coding: utf-8 -*-
"""qd_sdk.tracing —— SDK TracingProcessor + 轨迹树收集器（替代 trace_collector）。

【定位】OpenAI Agents SDK 的 `TracingProcessor` 接管 span 采集；`SDKTraceCollector`
保留原 `TraceCollector` 的对外契约（aftercare / chain.claims / 评估闭环消费），
把 SDK `function` span 作为工具节点来源，hook 路径已登记的调用按
(name, 规范化入参) 计数去重，避免双记。

【为什么替换】原 `trace_collector.py` 是自研埋点（aftercare hook 手工喂 on_tool_call），
SDK 原生 tracing 已提供 trace/span 事件（agent / function / generation / guardrail），
2026-12-31 按《OpenAI Agents SDK 接入与移植方案》A.1 替换。

【易错点】
  · processor 只在 `install_trace_processor()` 里注册一次，且 `set_trace_processors`
    会**替换**默认 processor（不向 OpenAI 平台导出）；
  · 宿主 `_run_config` 必须 `tracing_disabled=False` 且带 `trace_id`，否则 span 不产生；
  · 记录按 trace_id 存在有界 OrderedDict（cap 32），run 结束必须 `pop` 掉防泄漏。
"""
from ..log import logger
import json
import os
import re
import time
from datetime import date
from typing import Any, List, Optional

from ..chain.schema import EvalNode, Layer, Status

# 最终回答入库上限（env `QD_TRACE_ANSWER_MAX`，默认 12000，下限 2000）。
# 2026-12-21 用户裁定：原来硬截 2000 字会丢掉有效标的/依据，盘后解析拿不到完整
# 原文就等于白解析；放宽到 8K-16K 区间，仍走 env、不硬编码。
_DEFAULT_ANSWER_MAX = 12000


def _answer_max() -> int:
    try:
        v = int(os.getenv("QD_TRACE_ANSWER_MAX", "") or _DEFAULT_ANSWER_MAX)
        return v if v >= 2000 else _DEFAULT_ANSWER_MAX
    except (TypeError, ValueError):
        return _DEFAULT_ANSWER_MAX


def _clip_answer(text: Any) -> str:
    return str(text or "")[:_answer_max()]
from ..utils.json_parser import extract_decision


# ── finance 域抽取词表（**pack 居住点**——P2-1 pack 化落地，2026-12-15）──
# 词表 + 代码抽取函数住 `domain_packs/finance/extractors.py`（行为冻结，
# 否定检测/句读截断/结论段优先的抽取逻辑随平移）；框架 generic_event 只留事件模型。
# ★ 2026-12-19 域硬编码收敛（C1）：**顶层 import 域模块**改为运行期经组合根
#   `domain_packs/wiring.resolve` 解析——域缺席时本模块仍可导入（抽取降级为空
#   词表 + warn-once），不再让"域缺席"变成整条 trace 链的 ImportError。
from ..utils.env_helpers import _warn_once


class _EmptyExtractors:
    """域缺席时的空抽取器（与 finance pack 同形：词表为空、抽取恒空串）。"""

    _STOCK_CODE_KEYS: tuple = ()
    _CODE_RE = None
    _CODE_ANCHOR_RE = None
    _BEAR_WORDS: tuple = ()
    _BULL_WORDS: tuple = ()
    _STRONG_BEAR: tuple = ()
    _STRONG_BULL: tuple = ()

    @staticmethod
    def extract_stock_code_from_query(query: str) -> str:
        return ""


_EMPTY_EXTRACTORS = _EmptyExtractors()
_EXTRACTORS = None          # 延迟解析缓存：None=未解析，False=缺席


def _extractors():
    """域抽取器（组合根按 key 解析；缺席降级为空词表 + 一条 warn）。"""
    global _EXTRACTORS
    if _EXTRACTORS is None:
        try:
            from ..domain_packs import wiring
            _EXTRACTORS = wiring.resolve_first("extractors") or False
        except Exception:
            _EXTRACTORS = False
        if not _EXTRACTORS:
            _warn_once("trace_collector.extractors.missing",
                       "[trace] 域抽取器缺席（PACK_BINDINGS 未绑定或解析失败），"
                       "stock_code/direction 抽取降级为空")
    return _EXTRACTORS or _EMPTY_EXTRACTORS


def _extract_expect(user_query: str, final_answer: str) -> Optional[str]:
    """P1-3（2027-01-01）：确定性抽根节点 `factors.expect`（up/down），抽不出返回 None。

    【为什么必须有】`evaluator._judge_correct` 只认 `factors.expect`（up/down）；SDK
    根节点此前只写 cards_injected/cards_active/plan_diag ⇒ correct 恒 NULL ⇒
    `update_weights(layer='skill')` 无样本 ⇒ skill 层权重闭环断掉。

    【口径（宁漏不脏，不引入 LLM）】
      · 复用 `chain.claims.extract_claims`（域门控 / intake_gate / 否定与条件剥离同源），
        只在能抽出标的（subject）时才产 claim ⇒ 无标的轮自然不写（evaluator 也取不到 pnl）；
      · 多档方向**一致**才采信（T+1 看多 / T+3 看空 这种分歧 ⇒ None）；
      · 任何异常 ⇒ None（fail-soft，不阻断收尾链）。
    """
    try:
        from ..chain.claims import extract_claims
        claims = extract_claims(user_query or "", final_answer or "") or []
    except Exception:  # noqa: BLE001 —— 抽取失败不写（fail-soft）
        return None
    vals = set()
    for c in claims:
        if c.get("claim_type") != "direction":
            continue
        d = (c.get("predicted") or {}).get("dir")
        if d == "bullish":
            vals.add("up")
        elif d == "bearish":
            vals.add("down")
    return vals.pop() if len(vals) == 1 else None


class SDKTraceCollector:
    """Agent 执行过程中的自动追踪器。

    职责：
    1. 通过 begin_skill() 标记当前 skill（由 planner 输出驱动）
    2. 拦截 tool_call，自动归属到当前 skill 或作为 orphan 挂 chain
    3. Agent 结束时，组装完整 EvalNode 树（纯内存）
    4. flush() 由调用方在确认成功后写入 SQL
    """

    def __init__(self, session_id: str, user_query: str):
        self.session_id = session_id
        self.user_query = user_query
        self._stock_code = ""
        self._stock_name = ""
        self.start_time = time.time()
        self.intent_verb = ""
        self.intent_noun = ""
        self.domain = ""
        self._root: Optional[EvalNode] = None

        # 统一树结构
        self._current_skill_node: Optional[EvalNode] = None
        self._skill_nodes: List[EvalNode] = []      # 所有 skill 节点
        self._orphan_tools: List[EvalNode] = []     # 无 skill 归属的 tool 节点
        self._all_tools_called: List[str] = []      # 聚合所有工具名（去重保序）
        # SDK tracing 接入（2026-12-31）：已并入的 trace_id 与 hook 路径调用计数（去重用）
        self._sdk_trace_ids: List[str] = []
        self._hook_calls: set = set()
        self._tool_nodes: list = []

    # stock_code / stock_name 属性，自动规范化 dict → str

    @property
    def stock_code(self) -> str:
        return self._stock_code

    @stock_code.setter
    def stock_code(self, value):
        if isinstance(value, dict):
            results = value.get("results", [])
            self._stock_code = results[0].get("code", "") if results else ""
        elif value is not None:
            self._stock_code = str(value).strip()
        else:
            self._stock_code = ""

    @property
    def stock_name(self) -> str:
        return self._stock_name

    @stock_name.setter
    def stock_name(self, value):
        if isinstance(value, dict):
            results = value.get("results", [])
            self._stock_name = results[0].get("name", "") if results else ""
        elif value is not None:
            self._stock_name = str(value).strip()
        else:
            self._stock_name = ""

    # Skill 生命周期（由 planner 输出驱动）

    def begin_skill(self, skill_name: str, tools: List[str] = None):
        """标记当前开始执行的 skill。

        由 planner_node 输出 current_skill 后，在 agent_node 创建 agent 前调用。
        后续所有 tool_call 自动归属到此 skill，直到 begin_skill 再次调用或
        agent 结束。
        """
        node = EvalNode(
            layer=Layer.SKILL.value,
            name=skill_name,
        )
        self._current_skill_node = node
        self._skill_nodes.append(node)
        logger.debug("[Trace] begin_skill: %s, tools=%s", skill_name, tools)

    def end_skill(self):
        """标记当前 skill 执行结束。"""
        self._current_skill_node = None

    # 案例原料（case_memory 消费）

    def plan_digest(self) -> List[dict]:
        """执行摘要：各阶段 + 其工具链（2026-10-10 案例记忆接线）。

        形状对齐 case_memory.query_brew_case_signals 的聚类键：
        每项 {step: 阶段名, tools: [工具名...]} ——各阶段 tools 有序拼接即工具链签名。
        技能节点取其 tools_called；无技能归属的工具收进 _orphan 阶段。
        """
        digest: List[dict] = []
        for node in self._skill_nodes:
            digest.append({"step": getattr(node, "name", "") or "skill",
                           "tools": list(getattr(node, "tools_called", None) or [])})
        orphans = [t.name for t in self._orphan_tools if getattr(t, "name", "")]
        if orphans:
            digest.append({"step": "_orphan", "tools": orphans})
        return digest

    # Tool 调用回调（由 TracedTool 自动触发）

    @staticmethod
    def _summarize_for_storage(data: Any, max_items: int = 10) -> dict:
        """将工具返回数据压缩为摘要。"""
        if data is None:
            return {}
        if isinstance(data, dict):
            summary = {}
            for k, v in data.items():
                if isinstance(v, list) and len(v) > max_items:
                    summary[k] = v[:max_items]
                    summary[f"{k}_total"] = len(v)
                else:
                    summary[k] = v
            return summary
        if isinstance(data, list):
            return {"items": data[:max_items], "total": len(data)}
        return {"raw": str(data)[:1000]}

    def on_tool_call(self, tool_name: str, arguments: dict, result: Any,
                     elapsed_ms: float, error: str = None, metadata: dict = None):
        """工具调用回调（hook 路径）。自动归属到当前 skill 或作为 orphan。

        修⑥：把 observe() 产出的 out_file/sha256 锚点并入 trace 节点（数字溯源门可对账）。
        """
        try:
            key = (str(tool_name or ""), _norm_args(arguments))
            self._hook_calls.add(key)
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("tracing.py:222", "【tracing.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
        self._add_tool_call(tool_name, arguments, result, elapsed_ms,
                            error=error, metadata=metadata)

    def _add_tool_call(self, tool_name: str, arguments: dict, result: Any,
                       elapsed_ms: float, error: str = None, metadata: dict = None):
        output = self._summarize_for_storage(result)
        if metadata:
            for k in ("out_file", "sha256", "capped", "records", "window", "bytes"):
                if metadata.get(k) is not None:
                    output[k] = metadata[k]
        node = EvalNode(
            layer=Layer.TOOL.value,
            name=tool_name,
            input_params=arguments,
            output_data=output,
            elapsed_ms=elapsed_ms,
            status=Status.FAILED.value if error else Status.OK.value,
            error=error or "",
        )

        # 自动提取 stock_code
        # 键名表扩充。实测金融工具用的入参名五花八门
        # （codes/stock_codes/symbols/ts_code/security/ticker/stock_list…），
        # 旧表只有 4 个键 ⇒ 大量决策树的 stock_code 落空（填充率仅 16.8%）。
        # 值可能是 list（批量接口）⇒ 取第一个非空元素，多标的仍只记首个。
        # ★ 值必须通过 A 股代码词法校验（2026-12-19）：键名表含泛化的 `code`，
        #   而 `code_call` 的参数也叫 `code`（Python 源码）——原实现直接取前 32 字，
        #   结果 stock_code="import json\np = r\"D:\\..." 污染归因。校验后只收
        #   真实 6 位 A 股代码（`600519.SH` 之类取数字段），不是代码则继续看下一个键。
        if not self._stock_code:
            _ex = _extractors()
            _code_re = getattr(_ex, "_CODE_RE", None)
            for key in _ex._STOCK_CODE_KEYS:
                val = arguments.get(key) if isinstance(arguments, dict) else None
                if not val:
                    continue
                if isinstance(val, (list, tuple)):
                    val = next((v for v in val if v), None)
                if not val:
                    continue
                if _code_re is not None:
                    m = _code_re.search(str(val))
                    if not m:
                        continue        # 非标的代码（如源码/策略名）⇒ 换下一个键
                    self._stock_code = m.group(1)
                else:
                    self._stock_code = str(val)[:32]
                break

        # 归属到当前 skill 或 orphan
        if self._current_skill_node:
            self._current_skill_node.add_child(node)
            if tool_name not in self._current_skill_node.tools_called:
                self._current_skill_node.tools_called.append(tool_name)
        else:
            self._orphan_tools.append(node)

        # 聚合工具名
        if tool_name not in self._all_tools_called:
            self._all_tools_called.append(tool_name)
        # 记 (name, 入参) → 节点 引用：hook 路径拿不到真实耗时（SDK 路径传 0.0），
        # SDK span 并入时按同一 key 回填 elapsed_ms（2026-12-31 实测 code_call 节点 ms=0）。
        try:
            self._tool_nodes.append(((str(tool_name or ""), _norm_args(arguments)), node))
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("tracing.py:288", "【tracing.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    # ── SDK tracing 接入 ─────────────────────────────────────────────────────

    def ingest_sdk_traces(self, trace_ids) -> int:
        """把 SDK `TracingProcessor` 收集到的 span 并入轨迹树。

        SDK `function` span = 本轮工具调用（name/input/output/耗时/error）；
        hook 路径（aftercare `_trace_tool`）已登记的调用按 (name, 规范化入参)
        计数去重，避免双记。返回并入的 SDK 工具 span 数。
        """
        n = 0
        proc = get_trace_processor()
        for tid in (trace_ids or []):
            rec = proc.pop(str(tid))
            if not rec:
                continue
            self._sdk_trace_ids.append(str(tid))
            for sp in (rec.get("spans") or []):
                if sp.get("type") != "function":
                    continue
                name = str(sp.get("name") or "")
                if not name:
                    continue
                args = _parse_sdk_input(sp.get("input"))
                key = (name, _norm_args(args))
                st, en = sp.get("started_at"), sp.get("ended_at")
                try:
                    elapsed = float((en - st) * 1000.0)
                except Exception:
                    elapsed = 0.0
                # D-F 修（2026-12-31）：用 set 去重——同 run 同名同参第二次调用
                #   不再被误吞（原计数法 cnt-1 会吞掉第二次 SDK span）。
                if key in self._hook_calls:
                    # hook 路径记的节点耗时可能为 0（SDK 路径 _trace_tool 传 0.0）⇒ 回填
                    if elapsed > 0:
                        for _k, _node in reversed(self._tool_nodes):
                            if _k == key and float(getattr(_node, "elapsed_ms", 0) or 0) <= 0:
                                _node.elapsed_ms = elapsed
                                break
                    continue
                err = sp.get("error")
                self._add_tool_call(name, args, _parse_sdk_output(sp.get("output")),
                                    elapsed, error=(str(err) if err else None))
                n += 1
        return n

    # Agent 结束，组装树并存库

    def on_agent_finish(self, final_answer: str, total_steps: int,
                        total_tokens: int, model: str,
                        cached_tokens: int = 0,
                        cards_injected: Optional[List[str]] = None,
                        cards_active: Optional[List[str]] = None,
                        plan_diag: Optional[dict] = None) -> EvalNode:
        """Agent 结束，构建完整 EvalNode 树并存库。

        cached_tokens（F10，2026-10-17）：命中前缀缓存的 input token 数，
        由调用方从 `model.token_stats.cache_read_tokens` 透传（缺省 0=未上报）。
        plan_diag（2026-12-22）：预选/路由诊断摘要（reason / prerun_retry /
        reference / empty_face…）。此前只进日志 ⇒ 事后无法从 DB 判断某轮是否
        走了「检索→重规划」，也无法按原因聚合。字段已由调用方裁剪，勿塞 raw。
        """
        # 防空
        if not final_answer:
            final_answer = ""

        # 只解析一次 JSON
        extracted = self._extract_from_json(final_answer)

        # 从 extracted 取值，缺失则正则 fallback
        score = extracted.get("score")
        if score is not None:
            score = max(0, min(100, float(score)))
        else:
            score = self._extract_score_from_regex(final_answer)

        direction = extracted.get("direction", "")
        if not direction:
            direction = self._extract_direction_from_text(final_answer)

        action = extracted.get("action", "")
        if not action:
            action = self._extract_action_from_text(final_answer)

        signal = extracted.get("signal", "")
        if not signal:
            signal = self._extract_signal_from_regex(final_answer)

        confidence = extracted.get("confidence")
        if isinstance(confidence, (int, float)):
            confidence = max(0.0, min(1.0, float(confidence)))
        elif isinstance(confidence, str):
            confidence = {"high": 0.8, "medium": 0.5, "low": 0.3}.get(confidence, 0.5)
        elif confidence is None:
            confidence = self._extract_confidence_from_text(final_answer)

        # 标的代码三级兜底：工具入参 → 模型 JSON → 用户问题原文
        # （前两级常常都空，导致 T+N 拿不到标的无法验证）
        stock_code = (self._stock_code or extracted.get("stock_code", "")
                      or _extractors().extract_stock_code_from_query(self.user_query))
        # user_query 此前**从未**落到 qd_agent_traces.user_query 列
        # （只塞进了 input_params JSON）⇒ 复盘时看不到当初问了什么。补上。
        root = EvalNode(
            layer=Layer.CHAIN.value,
            name=f"{self.domain}+{self.intent_verb}+{self.intent_noun}" if self.intent_verb else "agent",
            exec_date=date.today(),
            # ★ session_id 此前**从未下传** ⇒ qd_agent_traces.session_id 恒为空，
            #   后果有二：① 无法按会话回溯（复盘看不到同一对话的其他层）
            #            ② 更危险：**测试清理脚本靠 session_id 识别测试数据**，
            #               真实会话也是空 ⇒ 会被当成测试数据删掉。 修。
            session_id=str(self.session_id or ""),
            user_query=(self.user_query or "")[:2000],
            stock_code=str(stock_code)[:32],
            stock_name=self._stock_name or extracted.get("stock_name", ""),
            # 步数没有专列，进 run 级元数据袋（问责要能读到步数）。
            input_params={"user_query": self.user_query,
                          "total_steps": int(total_steps or 0)},
            analysis=_clip_answer(extracted.get("analysis") or final_answer),
            score=score,
            direction=direction,
            action=action,
            signal=signal,
            confidence=confidence,
            timeframe=extracted.get("timeframe", ""),
            elapsed_ms=(time.time() - self.start_time) * 1000,
            # （补断点，随 F10 一并修）此前三个形参
            # total_steps/total_tokens/model **只收不用** ⇒ 走本主链
            # （qd_aftercare → TraceCollector → store）的根节点 model/total_tokens
            # 恒为 NULL，只有旧 `utils/tracing.AgentTraceRecorder` 支链在写这两列
            # （该支链已于 2026-12-19 退役归档，现在这两列只有本主链在写）。
            # 后果：F10 的 cached_tokens 若单独落库，比率分母缺失 ⇒ 缓存率算不出来。
            model=str(model or ""),
            total_tokens=(int(total_tokens) if total_tokens else None),
            cached_tokens=(int(cached_tokens) if cached_tokens else None),
        )

        # 卡对照原料（2026-12-21）：本轮真正生效/注入的卡 id。卡片裁判（card_judge）
        # 靠它与 correct 做前后/强度对比；此前只在内存，落库时被整个丢弃。
        try:
            root.factors = {"cards_injected": list(cards_injected or []),
                            "cards_active": list(cards_active or [])}
            if self._sdk_trace_ids:
                root.factors["sdk_trace_ids"] = list(self._sdk_trace_ids)
            # 预选/路由诊断（2026-12-22）：与卡片字段同袋，供事后按原因聚合。
            if isinstance(plan_diag, dict) and plan_diag:
                root.factors["plan_diag"] = plan_diag
            # P1-3（2027-01-01）：根节点补 factors.expect（up/down）—— evaluator
            # 只认它；确定性抽取（chain.claims 同源），抽不出不写。
            _exp = _extract_expect(self.user_query, final_answer)
            if _exp:
                root.factors["expect"] = _exp
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("tracing.py:436", "【tracing.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

        # 挂载 skill 节点（每个 skill 已包含其 tool 子节点）
        for skill_node in self._skill_nodes:
            root.add_child(skill_node)

        # 挂载无 skill 归属的 tool 节点
        for tool_node in self._orphan_tools:
            root.add_child(tool_node)

        # 聚合 tools_called（缓存查询依赖此字段）
        root.tools_called = list(self._all_tools_called)

        self._root = root
        return root

    def flush(self, run_key: Optional[str] = None) -> Optional[int]:
        """将组装好的 EvalNode 树写入 SQL。调用方在确认成功后调用。

        run_key（2026-12-22）：同一 run 的续跑轮带同一个 key，store 据此把本轮
        合并进首轮 root（而不是每轮新开一棵树）。
        """
        if not self._root:
            return None
        from ..chain import store
        execution_id = store.save_tree(self._root, run_key=run_key)
        self._root.id = execution_id
        return execution_id

    # JSON 提取（主路径）

    @staticmethod
    def _extract_from_json(answer: str) -> dict:
        """从 Agent 输出的 JSON 中提取字段。返回空 dict 表示未命中。"""
        result = extract_decision(answer)
        return result if result else {}

    # 正则 fallback（降级路径）

    @staticmethod
    def _extract_score_from_regex(answer: str) -> Optional[float]:
        m = re.search(r'(?:评分|score)[：:\s]*(\d+(?:\.\d+)?)', answer, re.I)
        if m:
            return max(0, min(100, float(m.group(1))))
        return None

    # 方向/动作弱提取（重写）
    # 两个易错点（实测 954 条根节点里 69% 落到默认 neutral）：
    #   ① 词表不含模型实际用词 —— 模型写"偏空/偏多"，旧表只有"看空/看多"；
    #   ② 全文中"支持上涨 / 压制下跌"这类**多空论据列表**必然同时命中两侧，
    #      靠"先判多后判空"的顺序硬选 ⇒ 恒等于列表顺序，与结论无关。
    # 改法：**结论段优先**（prompt 要求结论先行，模型第一段就是结论），
    # 结论段内命中即定；否则全文加权计分（结论段权重 3，论据段权重 1）。

    # P2-1（2026-12-14）：词表上移模块级（见类外 `_BEAR_WORDS`… `_STRONG_BULL`
    # 注册点声明）——行为冻结，只挪居住点。

    @staticmethod
    def _conclusion_text(answer: str, span: int = 600) -> str:
        """取结论段：优先「结论/一句话判断/核心判断」之后的一段，否则取开头。"""
        if not answer:
            return ""
        m = re.search(r"(?:结论|一句话判断|核心判断|综合判断|判断[:：])", answer)
        if m:
            return answer[m.start(): m.start() + span]
        return answer[:span]

    # 否定词：中文的否定可以在词前（"不具备…上行"）也可以在词后
    # （"向上突破难度较大"），故取**前后各 5 字**的窗口检测（ 实测：
    # 茅台回答"当前不具备强势上行基础 / 向上突破难度较大"里 bull 词被否定，
    # 只做前置检测会把它误判成 bullish，而真实结论是"偏空"）。
    _NEG_RE = re.compile(r"(不|未|无|难|缺乏|不够|尚未|没有|避免|别)")
    _NEG_WINDOW = 5
    # 判定所需的最小净优势：|score| < 2 视为"两边都在说"（多空论据列表的常态），
    # 宁可记 neutral 也不猜 —— 错标方向比空标更危险（会训练出反向权重）。
    _MIN_MARGIN = 1

    # 句读分隔符：否定检测**不得跨小句**（修，见 _negated 的说明）
    _CLAUSE_SEPS = ("。", "！", "？", "；", "\n", "，", ",", ". ")

    @classmethod
    def _negated(cls, low: str, start: int, end: int) -> bool:
        """该词在其**所在小句**内是否被否定。

        ★★ 根因修复（2026-10-01）：旧实现取"词前后各 5 字"做窗口，**不切断句读**，
        于是"结论：偏空。当前不具备强势上行基础"里，句号后那句的"不"落进了"偏空"
        的窗口 ⇒ "偏空"被判为被否定 ⇒ 反向记成 bull ⇒ 最终 direction=bullish
        （实测：strong_vote=+1、score_direction=-1，两个口径给出相反结论，而
        `_extract_direction_from_text` 优先信 strong_vote，于是采信了错的那个）。
        追责链路复用本函数（chain/claims），错的标签会训练出反向权重，必须修到根上。

        修法：窗口在句号/分号/逗号/换行处截断——否定只在同一个小句里成立。
        """
        left = low[max(0, start - cls._NEG_WINDOW): start]
        right = low[end: end + cls._NEG_WINDOW]
        for sep in cls._CLAUSE_SEPS:
            i = left.rfind(sep)
            if i >= 0:
                left = left[i + len(sep):]
            j = right.find(sep)
            if j >= 0:
                right = right[:j]
        return bool(cls._NEG_RE.search(left + right))

    @classmethod
    def _strong_vote(cls, text: str) -> int:
        """强判断词净优势（带否定检测）：>0 偏多，<0 偏空，0 无显式结论。"""
        low = (text or "").lower()
        bull = bear = 0
        _ex = _extractors()
        for w in _ex._STRONG_BULL:
            for m in re.finditer(re.escape(w), low):
                neg = cls._negated(low, m.start(), m.end())
                bear += 1 if neg else 0
                bull += 0 if neg else 1
        for w in _ex._STRONG_BEAR:
            for m in re.finditer(re.escape(w), low):
                neg = cls._negated(low, m.start(), m.end())
                bull += 1 if neg else 0
                bear += 0 if neg else 1
        return bull - bear

    @classmethod
    def _score_direction(cls, text: str) -> int:
        low = (text or "").lower()
        bull = bear = 0
        _ex = _extractors()
        for words, add_bull, add_bear in ((_ex._BULL_WORDS, "bull", "bear"),
                                          (_ex._BEAR_WORDS, "bear", "bull")):
            for w in words:
                for m in re.finditer(re.escape(w), low):
                    negated = cls._negated(low, m.start(), m.end())
                    hit = add_bear if negated else add_bull
                    if hit == "bull":
                        bull += 1
                    else:
                        bear += 1
        return bull - bear

    @classmethod
    def _extract_direction_from_text(cls, answer: str) -> str:
        concl = cls._conclusion_text(answer)
        # ① 结论段里的强判断词优先（"偏空/看多"这类显式结论）
        v_concl = cls._strong_vote(concl)
        if v_concl:
            return "bullish" if v_concl > 0 else "bearish"
        v_all = cls._strong_vote(answer)
        if v_all:
            return "bullish" if v_all > 0 else "bearish"
        # ② 无显式结论 ⇒ 退化为加权计分（弱证据，需过最小净优势才采信）
        s_concl = cls._score_direction(concl)
        if abs(s_concl) >= cls._MIN_MARGIN:
            return "bullish" if s_concl > 0 else "bearish"
        s_all = cls._score_direction(answer)
        if abs(s_all) >= cls._MIN_MARGIN:
            return "bullish" if s_all > 0 else "bearish"
        return "neutral"

    # 条件从句前缀：这些句子里的"卖出/买入"是**预案**而非建议，
    # 直接按关键词扫会把"若跌破支撑则卖出"误判成 sell 建议（实测踩到）。
    _COND_RE = re.compile(r"(若[^。；\n]{0,60}|如果[^。；\n]{0,60}|一旦[^。；\n]{0,60}|"
                          r"跌破[^。；\n]{0,40}|止损[^。；\n]{0,40})")

    @classmethod
    def _extract_action_from_text(cls, answer: str) -> str:
        concl = cls._conclusion_text(answer).lower()
        # 先在结论段里剥掉条件从句再判；剥完仍无结论再看全文（同样剥）
        scope = cls._COND_RE.sub("", concl)
        if any(kw in scope for kw in ["买入", "buy", "建议买", "建仓", "加仓", "可考虑买"]):
            return "buy"
        if any(kw in scope for kw in ["卖出", "sell", "建议卖", "离场", "清仓", "减仓"]):
            return "sell"
        scope_all = cls._COND_RE.sub("", (answer or "").lower())
        if any(kw in scope_all for kw in ["建议买入", "建议买", "可以买入", "可买入"]):
            return "buy"
        if any(kw in scope_all for kw in ["建议卖出", "建议卖", "可以卖出", "清仓", "离场"]):
            return "sell"
        if any(kw in (concl + scope_all) for kw in ["跳过", "skip", "回避", "观望"]):
            return "skip"
        return "hold"

    @staticmethod
    def _extract_signal_from_regex(answer: str) -> str:
        m = re.search(r'(?:signal|信号)[：:\s]*(.+?)(?:\n|$)', answer, re.I)
        if m:
            return m.group(1).strip()[:200]
        return ""

    @staticmethod
    def _extract_confidence_from_text(answer: str) -> float:
        answer_lower = answer.lower()
        if any(kw in answer_lower for kw in ["高度确信", "非常确定", "high confidence"]):
            return 0.8
        if any(kw in answer_lower for kw in ["不太确定", "有风险", "low confidence"]):
            return 0.3
        return 0.5


# ── SDK TracingProcessor（2026-12-31）───────────────────────────────────────

def _norm_args(args) -> str:
    try:
        return json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)[:2000]
    except Exception:
        return str(args)[:2000]


def _parse_sdk_input(raw):
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {"value": v}
    except Exception:
        return {}


def _parse_sdk_output(raw):
    return raw if raw is not None else ""


class QDTraceProcessor:
    """SDK `TracingProcessor`：把 span 收进内存记录（按 trace_id），供 run 结束消费。

    只记审计需要的字段（name/input/output/耗时/error/model/usage），不导出到远端。
    记录有界（cap 32 个 trace，FIFO 淘汰），run 结束由 `ingest_sdk_traces` pop。
    """

    def __init__(self, cap: int = 32):
        import threading
        from collections import OrderedDict
        self._lock = threading.Lock()
        self._records: "OrderedDict[str, dict]" = OrderedDict()
        self._cap = int(cap)

    # -- SDK TracingProcessor 契约 -----------------------------------------
    def on_trace_start(self, trace) -> None:
        try:
            with self._lock:
                self._records[trace.trace_id] = {
                    "trace_id": trace.trace_id,
                    "name": str(getattr(trace, "name", "") or ""),
                    "started_at": time.time(),
                    "ended": False,
                    "spans": [],
                }
                while len(self._records) > self._cap:
                    self._records.popitem(last=False)
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("tracing.py:685", "【tracing.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    def on_trace_end(self, trace) -> None:
        try:
            with self._lock:
                rec = self._records.get(getattr(trace, "trace_id", ""))
                if rec is not None:
                    rec["ended"] = True
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("tracing.py:694", "【tracing.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    def on_span_start(self, span) -> None:
        return None

    def on_span_end(self, span) -> None:
        try:
            sd = getattr(span, "span_data", None)
            if sd is None:
                return
            tid = str(getattr(span, "trace_id", "") or "")
            item = {
                "type": str(getattr(sd, "type", "") or ""),
                "name": str(getattr(sd, "name", "") or ""),
                "span_id": str(getattr(span, "span_id", "") or ""),
                "parent_id": getattr(span, "parent_id", None),
                "started_at": getattr(span, "started_at", None),
                "ended_at": getattr(span, "ended_at", None),
            }
            err = getattr(span, "error", None)
            if err:
                item["error"] = str(err)
            t = item["type"]
            if t == "function":
                item["input"] = getattr(sd, "input", None)
                item["output"] = getattr(sd, "output", None)
            elif t == "generation":
                item["model"] = getattr(sd, "model", None)
                item["usage"] = getattr(sd, "usage", None)
            with self._lock:
                rec = self._records.get(tid)
                if rec is None:
                    rec = {"trace_id": tid, "name": "", "started_at": None,
                           "ended": False, "spans": []}
                    self._records[tid] = rec
                    while len(self._records) > self._cap:
                        self._records.popitem(last=False)
                rec["spans"].append(item)
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("tracing.py:733", "【tracing.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    def shutdown(self) -> None:
        return None

    def force_flush(self) -> None:
        return None

    # -- 消费侧 -------------------------------------------------------------
    def get(self, trace_id: str):
        with self._lock:
            return self._records.get(str(trace_id))

    def pop(self, trace_id: str):
        with self._lock:
            return self._records.pop(str(trace_id), None)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


_PROCESSOR = None
_INSTALLED = False


def get_trace_processor():
    global _PROCESSOR
    if _PROCESSOR is None:
        _PROCESSOR = QDTraceProcessor()
    return _PROCESSOR


def install_trace_processor():
    """注册我们的 processor（幂等；`set_trace_processors` 替换默认导出器）。"""
    global _INSTALLED
    proc = get_trace_processor()
    if not _INSTALLED:
        try:
            from agents.tracing import set_trace_processors, set_tracing_disabled
            set_tracing_disabled(False)
            set_trace_processors([proc])
            _INSTALLED = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[qd_sdk] tracing processor 安装失败: %s", exc)
    return proc
