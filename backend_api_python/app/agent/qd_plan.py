# -*- coding: utf-8 -*-
"""工具预选 —— run 前用 1 次轻量 LLM 点名本轮要用的工具，直接激活进首轮。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。

【解决什么】分层之后，模型要靠 `search_tools`→`list_tools`→`activate_tools` 三轮
才能摸到一个按需工具（实测一条选股任务 21 次调用里 **13 次是发现轮**，62%）。
预选把这三轮压成 run 前的**一次纯文本 LLM 调用** ⇒ 21 次 → 1+3~4 次。

【为什么不是静态白名单 `QD_EXTRA_CORE_TOOLS`】
静态白名单换领域就失效：把金融高频工具写进白名单，遇到"写个跑马灯"这种任务
纯属白挂（8.7k tokens/轮照付），而预选是**每次按问题**定的，跨领域自适应。
（静态白名单仍保留，用于"无论如何都要常驻"的极少数工具。）

【三个必须坚持的性质】
  1. **纯 fail-open**：任何异常/空选都退回 search_tools 老路，**绝不丢工具**；
  2. **只做加法**：不清空已激活项（多轮会话里上一轮的工具还可能用得上）；
  3. **确定性校正优先**：LLM 只做"词典查不出的语义匹配"，能被词典/索引查出来的
     交给 `lint_selection` —— 没有这一层，预选质量全靠模型运气（首版实测：
     选对省 25%，选错费 136%，三次同任务 +21%/−25%/+31%）。

【★ 输入必须剥掉 prefetch 注入块】见 `_preselect_query`：用加工后的文本做预选，
模型会被历史记忆带偏（问天气却点名 7 个股票工具 ⇒ token +136%）。
"""
from __future__ import annotations
import logging
from typing import List, Optional

from .plan import build_catalog_grouped, build_plan_messages, parse_plan, lint_selection, apply_lint, get_tool_index, fallback_domain_tools, shrink_catalog, _plan_catalog_limit, single_target_default_tools
#  skill 进预选：技能目录 + 两个 env 旋钮（QD_PRESELECT_SKILL /
# QD_PRESELECT_SKILL_TOOLS_MAX），关停时整段不出现（见 _preselect_skill_on）
#  阶段3：Top-K 渐进披露为单一入口（QD_PRESELECT_SKILL_TOPK ≤0 时
# 内部委托 build_skill_catalog 旧全量路径）+ 单一预选目录字符预算（§14.4）
from .plan import (build_skill_catalog, build_skill_catalog_topk,
                        _preselect_skill_on, _preselect_skill_tools_max,
                        plan_catalog_chars)
#  F14（E3）：O-14 分级目录的触发条件改判 schema 总字符数
from .plan import tier_catalog_enabled
#  可选域清单：与提示词/日志同源（唯一事实源 = 域卡片注册表），主框架不写域名
from .plan import _plan_domain_names

logger = logging.getLogger(__name__)

# F25 run 阶段机（显式时序合同，取代隐式 bool `_plan_prerun`）
#  idle → primed（service 预跑成功）→ running（`_run_inner` 已消费）→ idle（收尾/兜底）
#  真源 `_qd_run_phase_value`；`_plan_prerun` 退化为派生只读视图 ⇒ 调用点零改。
_PHASE_IDLE = "idle"
_PHASE_PRIMED = "primed"
_PHASE_RUNNING = "running"


class PlanService:
    """工具预选服务；同步返回报告，阶段状态与工具面状态仍归宿主。"""

    def __init__(self, host) -> None:
        self._host = host

    # prefetch 拼装格式：`块\n\n[用户问题]\n{原始消息}`（见 QDAgentService._prefetch）
    _USER_QUERY_MARK = "[用户问题]"

    def _preselect_query(self, task) -> str:
        """取预选应看的**用户原始问题**，剥掉 prefetch 注入的记忆/RAG/技能块。

        【为什么必须剥·2026-10-01 实测】
        直接用增强后的 task 做预选，模型会被注入的历史记忆带偏：测天气任务时，
        记忆里存着前几轮的个股分析，于是预选的 goal 写成了"在用户给出单只 A 股
        代码或名称后…形成综合诊断"，据此点名 7 个股票工具 ⇒ 该任务 token +136%。
        同一份代码换个上下文就换一批工具——看起来像"模型随机/不稳定"，
        实为**输入污染**。预选要判的是"用户这一轮要什么"，不是"历史上聊过什么"。

        三级来源：① service 挂在 agent 上的 `last_user_query`（最准）
                  ② task 里 `[用户问题]` 之后的部分（prefetch 有注入时）
                  ③ 整个 task（无注入时它本就是原始消息）
        """
        raw = task if isinstance(task, str) else str(task or "")
        # ① service 显式挂的原始问题
        orig = str(getattr(self._host, "last_user_query", "") or "").strip()
        if orig:
            return orig
        # ② 从 prefetch 拼装结构里截出用户问题段
        mark = self._USER_QUERY_MARK
        pos = raw.rfind(mark)
        if pos >= 0:
            return raw[pos + len(mark):].strip()
        # ③ 无注入：task 即原始消息
        return raw.strip()

    # 短追问词：命中且非空域时，把上一轮用户目标内联进本轮任务，并禁用 recall
    # （否则「继续」会让模型去翻长期记忆旧案例，实测答成几天前的选股池）。
    _CONT_WORDS = ("继续", "接着", "然后", "往下", "下一步", "接上", "接着来")
    _CONT_MAX_LEN = 16

    def _is_continuation(self, message: str) -> bool:
        t = (message or "").strip()
        if not t or len(t) > self._CONT_MAX_LEN:
            return False
        low = t.lower()
        return any(w in low for w in self._CONT_WORDS)

    def _last_user_objective(self) -> str:
        """最近一条 user 正文（跳过瞬态控制），作为续写要承接的目标。"""
        try:
            from .qd_config import is_transient_control
        except Exception:  # noqa: BLE001
            is_transient_control = lambda _t: False  # noqa: E731
        for m in reversed(list(getattr(self._host, "messages", None) or [])):
            if not isinstance(m, dict) or m.get("role") != "user":
                continue
            c = m.get("content")
            if isinstance(c, list):
                c = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x)
                            for x in c)
            text = str(c or "").strip()
            if not text or is_transient_control(text):
                continue
            # 上一轮进 agent 的 user 是 prefetch 包装串（块…\n[用户问题]\n原句）：
            # 只取 [用户问题] 之后，避免把旧记忆/技能块再次内联进本轮。
            mark = self._USER_QUERY_MARK
            pos = text.rfind(mark)
            if pos >= 0:
                text = text[pos + len(mark):].strip()
            return text
        return ""

    def _recent_history(self, limit: int = 6, per_msg: int = 300,
                        max_chars: int = 1200) -> str:
        """取最近几轮 user/assistant 正文，供域路由判断"是否为上文追问"。

        【为什么】路由只看当前短句时，「好的/继续/那明天呢」会被判无域而直答，
        接不上上一轮（2026-12-19 用户反馈）。`plan_prerun` 执行时本轮消息尚未
        进入 `self.messages`，因此这里拿到的就是**纯历史**，不含当前问题。

        只取对话正文：跳过 system/tool（工具 observation 体量大且无对话价值）与
        瞬态控制消息（预算/步数提示会被当成用户意图）；单条截断防整篇报告撑爆
        这次小调用。fail-open：任何异常返回空串（退化为无历史路由，与旧行为一致）。
        """
        try:
            msgs = list(getattr(self._host, "messages", None) or [])
        except Exception:
            return ""
        if not msgs:
            return ""
        try:
            from .qd_config import is_transient_control
        except Exception:  # noqa: BLE001 —— 退化：不过滤瞬态
            is_transient_control = lambda _t: False  # noqa: E731
        lines: List[str] = []
        for m in reversed(msgs):
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            c = m.get("content")
            if isinstance(c, list):   # 多模态/分段内容：拼纯文本
                c = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x)
                            for x in c)
            text = str(c or "").strip()
            if not text or is_transient_control(text):
                continue
            lines.append(f"{role}: {text[:per_msg]}")
            if len(lines) >= limit:
                break
        if not lines:
            return ""
        return "\n".join(reversed(lines))[-max_chars:]

    def _merge_skill_declared(self, skill_name: str, selected: List[str],
                              valid: List[str], skill_tools_map: dict) -> tuple:
        """技能声明工具补位（2026-10-17 skill 进预选）。

        【为什么需要它】run8 实证：单股分析技能首步就要主力行情工具，
        而预选器盲于技能正文（只看用户问题）⇒ 没点它 ⇒ 该步骤被静默跳过。
        frontmatter 的 `tools:` 是**方法论合同**，不是建议——技能作者写下的
        取数依赖，不该由预选模型"碰巧想起来"。

        【三条规则】
          1. **加法**：不撤模型已点的任何工具（模型可能有合同外的辅助需求）；
          2. **只补按需层合法名**（`valid`）：常驻层已有、不必占激活名额；
             注册表里根本没有的进 `unknown`（声明陈旧，fail-loud 留痕）；
          3. **有上限，但声明优先占满**：room = `max(_preselect_skill_tools_max(),
             声明数)`（F6，2026-10-17）——技能声明是「方法论合同」，其声明的工具
             应优先占满 room，而不是被固定 4 个截断（auto-stock-analyze 声明 15 个）。
             但**整体仍受 `QD_MAX_ACTIVE_TOOLS` 硬闸**（`activate_tools` 容量）约束：
             room 只决定"补位器愿意补几个"，最终能否同时在场由硬闸裁决（硬闸不改）。

        Returns:
            (added, skipped, unknown)：补进去的 / 超出上限没补的 / 未注册的。
        """
        if not skill_name or not skill_tools_map:
            return [], [], []
        declared = list(skill_tools_map.get(skill_name) or [])
        if not declared:
            return [], [], []
        valid_set = set(valid or ())
        picked = set(selected or ())
        added, skipped, unknown = [], [], []
        room = max(_preselect_skill_tools_max(), len(declared))
        for t in declared:
            if t in picked or t in added or t in unknown:
                continue
            if t in valid_set:
                if len(added) < room:
                    added.append(t)
                else:
                    skipped.append(t)
            elif t not in (self._host._defs_by_name or {}):
                unknown.append(t)     # 注册表里没有 ⇒ 声明陈旧（改名/已下线）
            # 其余：常驻层已带（本轮工具面必有），静默跳过（不是异常）
        return added, skipped, unknown

    def supplement_skill_declared(self, skill_name: str, extra_selected=None) -> list:
        """正文注入技能 ↔ 工具面同源补位（F1，2026-10-17）。

        【为什么需要它】preselect 的技能补位只认 **planner 点名的 skill 字段**；
        而 prefetch 注入正文的 `best` 可能是**关键词回落** top-1（planner 未点名
        时）⇒ 正文引用的工具不在本轮工具面（run10 D1：注入 auto-stock-analyze
        正文，但 `_get_chip_distribution` 未激活 ⇒ 模型 `call_capability` 绕 3 轮
        ≈60.5k tok / 50.5s）。⇒ 按**实际注入的技能**再补一次，与 preselect 补位
        **同源**（同一 `_merge_skill_declared` + 同一 `build_skill_catalog` +
        同一 `_preselect_skill_tools_max()` 上限），消除"注入正文却无工具"悬空。

        Args:
            skill_name: prefetch 实际注入的技能名（`report['skill_resolved']`）。
            extra_selected: 已确定要强激活的工具（`prefetch_force_tools`），与
                `self._host._activated` 一起作为去重基准 ⇒ 不重复补。

        Returns:
            本次补入的按需工具名（去重、受 `_preselect_skill_tools_max()` 上限）。
        """
        if not skill_name or getattr(self._host, "skills", None) is None:
            return []
        try:
            _catalog, skill_tools_map = build_skill_catalog(self._host.skills)
        except Exception:
            return []
        valid = list(getattr(self._host, "_on_demand_names", None) or [])
        selected = list(self._host._activated) + list(extra_selected or [])
        added, _skipped, _unknown = self._merge_skill_declared(
            skill_name, selected, valid, skill_tools_map or {})
        return added

    def plan_prerun(self, task: str | dict) -> dict:
        """run 前预跑「reset + 预选」（2026-10-17 skill 进预选）。

        【为什么从 `_run_inner` 提到 service 侧】技能选择要当**强提示**传进
        `_prefetch`（覆盖 `_rank_skills` 关键词 top-1，见 qd_service）⇒ 预选
        必须先于 prefetch。而 `reset_run_activation()` 必须先于预选（否则上
        run 的残留激活挤占 FIFO 名额、顶掉预选成果）⇒ 两者一起前移。
        `_run_inner` 经 `_plan_prerun_done()` 跳过重跑——它内部的 reset
        会**清掉**本轮预选刚激活的工具。

        【fail-open】任一环节抛异常 ⇒ flag 不置位 ⇒ `_run_inner` 走原路径
        （reset+预选照常发生，只是没有技能提示）⇒ 与改造前一致。
        """
        self._host._tool_face.reset_run_activation()
        # P1（2026-12-20）：证据继承默认关；只有显式续问（继续/接着…）打开。
        # run() 入口一次性转移到 `_qd_inherit_evidence`，避免跨请求残留。
        self._host._qd_inherit_evidence_pending = False
        # 空域/通用任务（2026-12-20 用户反馈修正）：路由判「无域」不再走无工具直答
        # —— 那会让"今天北京天气"这类**无域但需要工具**的请求完全没有 web_search
        # 等基础工具（实测答"无法查询天气"）。改为交主链 run：core 层
        # （tools/ 根目录 common + mimo 原生，见 qd_config.CORE_TOOL_DOMAINS）
        # 默认下发，不预选任何域工具（selected=[]），成本≈一次普通对话轮。
        # 开关 QD_DOMAIN_ROUTE_CHAT=0 可关（关 ⇒ 空域仍走原 plan 路径）。
        _route = None
        _q = self._preselect_query(task)
        _run_message = _q
        # 延迟口径（2026-12-20）：路由与 plan 是**串行**（空域要先决定是否跳过 plan），
        # 两段分别计量进 report，供与 trace/plan_stats 对账。
        import time as _time
        _t_route0 = _time.perf_counter()
        try:
            import os as _os
            if _os.getenv("QD_DOMAIN_ROUTE_CHAT", "1").strip() != "0":
                from .domain_router import route_domains
                # 带上最近几轮：区分「继续上文」与「纯应答/闲聊」。
                _route = route_domains(_q, history=self._recent_history())
                # source=off（总开关关/无卡片）不算“判空域”，交回原 plan；
                # 否则关掉路由会让所有消息都被当成闲聊直答。
                if _route.get("source") != "off" and not _route.get("domains"):
                    report = {"enabled": True, "selected": [],
                              "reason": "general_tools",
                              "catalog_size": 0, "unknown": [], "raw": "",
                              "query": _q[:200], "domains": [],
                              "route_signal": _route,
                              "route_ms": round(
                                  (_time.perf_counter() - _t_route0) * 1000, 1)}
                    self._host.last_plan_report = report
                    # K4（2026-12-20）：本轮路由域按 run 落到宿主，供 pre_plan
                    # 卡片装配使用（pre_plan 早于 plan 产出 task_spec）。
                    self._host._qd_run_domains = []
                    self._plan_prerun = True
                    logger.info("[route] 空域通用任务（core 工具链）: %s", _q[:40])
                    return report
                # 非空域的短追问（继续/接着…）：把上一轮用户目标内联进本轮任务，
                # 并禁用 recall——否则模型会去翻长期记忆旧案例（实测「继续」答成
                # 几天前的选股池，而不是承接上一轮读文件任务）。
                if _route.get("domains") and self._is_continuation(_q):
                    # P1（2026-12-20）：续问继承上一轮证据语料（只此一处允许继承）。
                    self._host._qd_inherit_evidence_pending = True
                    _prev = self._last_user_objective()
                    if _prev and _prev != _q:
                        _run_message = (f"{_prev}\n\n（本轮用户只说：{_q}；"
                                        f"请承接上一轮任务继续，不要检索历史案例）")
                        try:
                            self._host.last_user_query = _run_message
                            # run() 入口会按 pending 转移（每 run 重设，防残留）。
                            self._host._qd_pending_last_query = _run_message
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            _dis = list(getattr(self._host, "_disabled_names", None) or [])
                            if "recall" not in _dis:
                                self._host._disabled_names = _dis + ["recall"]
                        except Exception:  # noqa: BLE001
                            pass
                        logger.info("[route] 续写内联上一轮目标 + 禁 recall: %s",
                                    _prev[:40])
        except Exception as e:  # noqa: BLE001 —— fail-open：走原 plan 路径
            logger.debug("[route] 路由判断跳过: %s", e)
        # 路由非空域 ⇒ 结论作为 plan 的**域事实**传入（覆盖 plan 自声明域：
        # 实测「继续」被长期记忆污染成 finance，激活了行情工具）。
        _route_ms = round((_time.perf_counter() - _t_route0) * 1000, 1)
        _t_plan0 = _time.perf_counter()
        # ── 版本3（route 降级）：先检索再规划 ──────────────────────────────
        # 路由 LLM 尝试过但不可用（落正则/词面）时，域判断本就不可靠，不值得再
        # 盲 plan 一次：先取一份外部方法参考，随首次 plan 的 user 输入进去。
        _pre_ref = ""
        if _route and _route.get("degraded") and _route.get("domains"):
            _pre_ref = self._web_reference(_q, reason="路由降级")
        report = self._run_external_plan(task, route=_route, reference=_pre_ref)
        report["route_ms"] = _route_ms
        # ── 版本2（首轮判坏）：检索 → 带参考重规划（**唯一接线处**） ─────────
        # 两次 plan 都从这一处进出，执行层回炉循环零改动。
        if self._plan_bad(report):
            _why = self._empty_route(report)
            _ref2 = _pre_ref or self._web_reference(_q, reason=_why, prior=report)
            if _ref2:
                # 首轮兜底可能已激活域工具：重规划前清空激活面，否则两次选择叠加
                # （no_pick 已不兜底，但 lint_void 一支首轮仍按第三层兜过）。
                try:
                    self._host._tool_face.reset_run_activation()
                except Exception:  # noqa: BLE001 —— 清空失败也不阻断重规划
                    pass
                _first = report
                report = self._run_external_plan(
                    task, route=_route, reference=_ref2, retry_from=_first)
                report["prerun_retry"] = {
                    "from": _why,
                    "first_reason": str(_first.get("reason") or "")[:200]}
                logger.info("[preselect] 首轮判坏(%s) → 外部参考重规划: %s",
                            _why, (_q or "")[:40])
        report["plan_ms"] = round((_time.perf_counter() - _t_plan0) * 1000, 1)
        if _run_message != _q:
            report["run_message"] = _run_message
        self._host.last_plan_report = report
        # K4（2026-12-20）：本轮域事实（route 非空时已在 plan 内覆盖 report.domains）
        # 按 run 落到宿主，供 pre_plan 卡片装配与后续 hook 共用。
        self._host._qd_run_domains = [
            str(d).strip() for d in (report.get("domains") or []) if str(d).strip()]
        self._plan_prerun = True
        return report

    # F25 run 阶段机（真源；`_plan_prerun` 为派生只读视图）
    #  【为什么】`_plan_prerun`（一次性 bool）+ `reset_run_activation` +
    #  service finally 清标记构成隐式时序合同，跨 3 文件互相约定、无一处声明。
    #  升级为显式 phase ⇒ 调用点（`qd_plan.py:193` 写 True /
    #  `qd_service.py:797` 写 False / `qd_agent.py:292` 读 done）零改动。
    @property
    def _qd_run_phase(self) -> str:
        return getattr(self._host, "_qd_run_phase_value", _PHASE_IDLE)

    @_qd_run_phase.setter
    def _qd_run_phase(self, value: str) -> None:
        if value not in (_PHASE_IDLE, _PHASE_PRIMED, _PHASE_RUNNING):
            raise ValueError(f"unknown run phase {value!r}")
        self._host._qd_run_phase_value = value

    @property
    def _plan_prerun(self) -> bool:
        return self._qd_run_phase == _PHASE_PRIMED

    @_plan_prerun.setter
    def _plan_prerun(self, value: bool) -> None:
        self._qd_run_phase = _PHASE_PRIMED if value else _PHASE_IDLE

    def _plan_prerun_done(self) -> bool:
        """消费 run 阶段机的一次性迁移：`primed → running`（F25）。

        service 预跑成功 ⇒ phase=primed（`plan_prerun` 写 `_plan_prerun=True`）；
        `_run_inner` 读到 True ⇒ 跳过自身 reset+预选。读即迁移到 running，再读返 False；
        已 running 时重复消费 ⇒ 告警不抛（fail-loud 记痕）。run 中途异常没读到时，
        由 service 的 finally 兜底（`_plan_prerun=False` ⇒ phase 回 idle，防跨 run 残留）。
        """
        phase = self._qd_run_phase
        if phase == _PHASE_PRIMED:
            self._qd_run_phase = _PHASE_RUNNING
            return True
        if phase == _PHASE_RUNNING:
            logger.warning("[preselect] run 已 running，重复消费 `_plan_prerun_done`（phase=%s）", phase)
        return False

    def _run_external_plan(self, task: str | dict,
                           route: Optional[dict] = None,
                           reference: str = "",
                           retry_from: Optional[dict] = None) -> dict:
        """run 前用 **1 次轻量 LLM** 把「预计要用的工具」直接激活进首轮。

        route: `domain_router.route_domains` 的结果（可空）。非空域时作为本轮
            **域事实**覆盖 plan 自声明域，供 lint 与域兜底使用。
        reference: 外部方法参考文本（`retrieve.web_ref` 产出）。非空时拼进 plan 的
            user 输入（不是 planner_context）——参考属"任务输入"，且要保持 query
            对共现排序/域判断的可见性。
        retry_from: 首轮判坏时的上一轮 report。非空 ⇒ 本次是"带参考的重规划"，
            会把上一轮框架拼进输入（防维度漂移，口径同执行层回炉的 `_prior_text`）。

        Returns:
            {"enabled","selected","reason","catalog_size","unknown","raw"}
        """
        # 开关真名是 config.tool_preselect（env QD_TOOL_PRESELECT，见 qd_config）。
        # ★ 2026-12-17 修复：原读 `tool_plan`（不存在的字段）⇒ getattr 恒回退 True
        #   ⇒ env/配置关停**永远无效**（smoke test_21 实锤）。getattr 保留仅为
        #   兼容无该字段的测试桩（缺字段 = 默认开）。
        report = {"enabled": bool(getattr(self._host.config, "tool_preselect", True)),
                  "selected": [], "reason": "", "catalog_size": 0, "unknown": [], "raw": ""}
        if not report["enabled"]:
            report["reason"] = "已关闭(QD_TOOL_PRESELECT=0)"
            return report
        if self._host.config.tool_tier_mode != "tiered":
            report["reason"] = "非分层模式(全量已下发)"
            return report

        on_demand = list(getattr(self._host, "_on_demand_names", []) or [])
        if not on_demand:
            report["reason"] = "无按需工具"
            return report

        query = self._preselect_query(task)
        # 规划器上下文：域纪律 + 动态上下文（resolve/memory/RAG/cases）；
        # **不含执行器 qd_system**（防基座污染，见 qd_service 组装处）。
        # 只作为独立 system 段传给规划器（build_plan_messages(planner_context=...)），
        # 不拼进 query——user 模板的 {query} 出现两次，拼接会注入两遍且被
        # 800 字符截断切成半句。query 本身保持纯用户问题，供共现排序/域判断/兜底使用。
        _planner_ctx = str(getattr(self._host, "_planner_context", "") or "").strip()
        # ── 外部方法参考 / 判坏重规划（2026-12-22） ─────────────────────────
        # 两个来源共用本入口（"唯一接线处"）：
        #   ① route 降级预检索：reference 由 plan_prerun 传入，走 user 侧；
        #   ② 首轮判坏重规划：retry_from 非空，带上轮框架防漂移。
        # 都拼进 query 而非 planner_context —— 参考属"任务输入"，且 query 还要
        # 供共现排序/域判断使用（保持可见）。
        if reference:
            report["reference"] = True
            query = (str(query or "") + "\n\n" + str(reference)).strip()
        if isinstance(retry_from, dict) and retry_from:
            _rctx = self._retry_context(retry_from)
            if _rctx:
                report["retry"] = True
                query = (str(query or "") + "\n\n" + _rctx).strip()
        report["query"] = query[:200]

        # 路由结论由 plan_prerun 传入（route 参数）；本函数不再自行跑旁路。
        # ★ 域特征闸门已退役（ 用户裁定：简洁性优先，宁可每问多付一次
        #   预选 LLM）——词表属框架层领域硬编码（约束第 3 条）。
        #   退役登记见 plan/domain_state.py 四。
        # ★ 空手兜底已接线（2026-12-17 审计 §3 P1-1）：不再依赖已退役的
        #   `detect_domains`（恒 []），改由 `_finish_preselect` 读**本函数的
        #   plan 声明域**补核心子集（见 plan/tool_plan.fallback_domain_tools）。
        dom_names = list(on_demand)

        # 差距 K（共现权重排序）：分数 = 启发式 × 权重
        # 周级离线攒「任务→实际调用工具」对算共现（plan/plan_cooc.py），
        # 这里只改**目录呈现顺序**（候选集合不变 ⇒ token 不回升）。
        # 权重缺失/样本不足/零覆盖/异常 → 原序（冷启动与现状 bit 级一致）。
        try:
            from .plan import get_weights as _cooc_get_weights
            from .plan import rank_candidates as _cooc_rank
            dom_names = _cooc_rank(
                dom_names, query, _cooc_get_weights(),
                index=get_tool_index(self._host._defs_by_name))
        except Exception as e:
            logger.debug("[plan-cooc] 共现排序跳过(fail-open): %s: %s",
                         type(e).__name__, e)

        # ★★  目录预过滤接线（用户点破"所有工具+描述都喂给 LLM，300 个爆掉"）：
        #   `shrink_catalog` 现按 QD_PRESELECT_CATALOG_MAX（默认 24）收窄按需层段：
        #   有唯一标的锚点（「分析600519」）⇒ 单股十域代表集；
        #   无锚点 ⇒ 原样返回（fail-open：空目录比冗余更致命）。
        #   ★ 2026-12-17：原"域词命中 ⇒ 命中域全收"分支随 detect_domains 退役删除
        #     （缩目录发生在预选 LLM 之前，拿不到 plan 声明域，无法真接线）。
        #   ⚠ 分离原则：缩的只是**目录呈现**，`parse_plan`/`lint_selection`/域兜底
        #   的合法点名集仍是全量按需层（`valid`）——目录外的工具模型从正文/历史
        #   捞到名字照样能激活，lint R1 补位也全网可补。300 工具场景预选输入
        #   恒定 ≈2k 字符，与工具总数脱钩；未进目录的工具仍可 search_tools 发现。
        valid = list(dom_names)   # 合法点名集（全网）
        catalog_cap = _plan_catalog_limit()
        # ★  F14（E3）：O-14「分级目录」的触发条件由「工具面破 120 个」
        #   改为 **schema 总字符数**（`QD_PRESELECT_TIER_CHARS`，默认 60000）。
        #   原因：真实成本变量是字符数——实测工具 92→101 仅 +10%，schema
        #   49.5k→75.3k +52%，按个数触发会漏掉「工具没涨、描述涨胖」。
        #   高于阈值 ⇒ 收窄域内段（省预选那一轮目录 token）；低于阈值 ⇒ 全量目录
        #   （面本就便宜，给足命中率）。0/负 ⇒ 恒分级（等价改造前行为）。
        tier_on = tier_catalog_enabled(self._host._defs_by_name)
        cat_dom_names = dom_names
        if catalog_cap > 0 and tier_on:
            defaults = single_target_default_tools(query, dom_names)
            cat_dom_names = shrink_catalog(
                query, dom_names, limit=catalog_cap, defaults=defaults)
        report["catalog"] = {
            "cap": catalog_cap, "pre_size": len(dom_names),
            "post_size": len(cat_dom_names),
            "tier": tier_on,
        }
        catalog, names = build_catalog_grouped(
            self._host._defs_by_name, cat_dom_names, max_desc=60)
        report["catalog_size"] = len(names)
        if not names:
            report["reason"] = "目录为空"
            return report
        # skill 进预选：技能目录**排在工具目录之前**
        # 走模板 `{skills}` 槽（贴在工具目录标题行行首）：空串时该行与改造前
        # 逐字一致 ⇒  基线零登记、关停路径零痕迹。关 QD_PRESELECT_SKILL=0
        # ⇒ 整段不出现（守卫 tests/test_v17j_*）。
        # ★  阶段3 Top-K 渐进披露（§5/§14）：技能段不再随总数线性
        #   增长（阶段 0 实测每技能 +94c）。`build_skill_catalog_topk` 是单一
        #   入口：QD_PRESELECT_SKILL_TOPK 默认 4（3 常规 + 1 探索位），≤0 内部
        #   委托旧 build_skill_catalog 全量路径（回退逐位一致）。report 的
        #   skill_catalog 记 mode/topk/total/shown/hidden/chars/funnel/explore
        #   供影子对照（阶段 4 事件链消费同一口径）。
        skill_tools_map: dict = {}
        skill_section = ""
        skill_meta: dict = {"mode": "off", "size": 0}
        if _preselect_skill_on():
            skill_section, skill_tools_map, skill_meta = build_skill_catalog_topk(
                getattr(self._host, "skills", None), query)
        report["skill_catalog"] = skill_meta
        # R6 查真口径：参考技能可能来自 block2 的「全名单(hidden)」而非 top-k 展示集；
        #   parse 的 valid_skills 用【全注册技能名】而非仅 skill_tools_map(shown)，
        #   否则模型从全名单借到的隐藏技能被误判「幻觉」丢弃 ⇒ F 被降级成 G。
        try:
            _all_sk = [str(i.get("name")) for i in (getattr(self._host, "skills", None).list_skills() or [])
                       if str(i.get("name") or "").strip()]
        except Exception:
            _all_sk = []
        _valid_skill_names = sorted(set(_all_sk) | set(skill_tools_map))
        # §14.4 单一预选目录字符预算：工具目录 + 技能段 + 固定模板骨架
        # （不含选中后才加载的技能正文）。与 QD_PRESELECT_TIER_CHARS 同一阈值
        # 体系，不新增平行技能字符阈值；数值进 report 供影子观测。
        report["preselect_chars"] = plan_catalog_chars(catalog, skill_section)

        max_tools = max(1, int(self._host.config.preselect_max_tools))
        # 闭环消费端：盘后产出的权重在这里影响"选哪些工具"
        # 权重表此前是断头路（无人读取）；本处 + 技能选择（qd_service）是它的两个
        # 消费点。提示失败一律 fail-open（空提示 = 与没有历史数据时行为一致）。
        # 领域命中率提示按本轮 query 过滤（run8 §2.6）：此前无视
        # 问什么、把快照里所有低命中域倒给每一轮。
        hist_hint = ""
        try:
            from .chain.weight_hints import hint_text
            hist_hint = hint_text(names, query=query) or ""
        except Exception as e:
            logger.debug("[preselect] 权重提示跳过(fail-open): %s: %s",
                         type(e).__name__, e)
        # 回炉提示（渐进式 plan）：上一轮状态/结论摘要进 plan 的 history 槽，
        # 让规划器"接着做"而不是从零重规划。
        _rh = str(getattr(self._host, "_replan_hint", "") or "")
        if _rh:
            hist_hint = (_rh + ("\n" + hist_hint if hist_hint else ""))[:1500]
            report["replan_hint"] = _rh[:300]
        report["weight_hint"] = hist_hint[:400]
        try:
            # 纯文本回合（不带 tools），与 mimo 压缩摘要同范式：
            # 防止模型在"选工具"这一步又去调工具，死循环。
            # ★  用户裁定（方案 A）：本层**不再注入**编码工具线索。
            #   T6 曾按 `_DEFERRED_NATIVE_LABELS`（该常量已随 coding 组于 2026-12-18 删除；
            #   当时的口径是全网合法点名集 ⇒ 恒非空）注入，
            #   cli 模式每轮都带，实测（tmp/seq1_payload_dump.txt 第 59-60 行）
            #   纯噪声且把模板末行「用户"{query}" →」顶断 ⇒ 撤回。
            #   能力未删（`build_plan_messages(coding_hint=...)` 仍在，见
            #   tool_preselect 同名参数的 docstring）；代价与回滚方式见那里。
            # （用户裁定：不加预选超时预算）
            #   实测预选一次可达 152.7s（输出 1876 tokens 多为隐藏推理，独占整轮 85% 墙钟），
            #   曾尝试用独立实例 + `QD_PRESELECT_TIMEOUT`(25s) 限制；用户要求撤回 ⇒
            #   恢复"直接使用主模型、不做额外超时覆盖"。若日后要再优化预选耗时，
            #   应改**输入规模/候选集**或换模型，而不是给它加超时。
            resp = self._host.model.query(build_plan_messages(
                query, catalog, max_tools, already=self._host._core_names,
                history_hint=hist_hint, skills=skill_section,
                planner_context=_planner_ctx))
            text = self._host._text_of(resp)
            report["raw"] = (text or "")[:500]
            # ★ valid_names 用**合法点名集（全网）**而非目录集——
            #   目录被预过滤后，模型从正文/历史/推理里逐字捞到的目录外工具名仍然
            #   合法（可激活、lint R1 可补位）。缩目录只缩"LLM 能看到什么"。
            plan = parse_plan(text, valid, max_tools,
                              valid_skills=_valid_skill_names)
        except Exception as e:
            report["reason"] = f"预选调用失败(fail-open): {type(e).__name__}: {e}"
            logger.warning("[preselect] %s", report["reason"])
            return self._finish_preselect(report, query, valid)

        report["goal"] = plan.get("goal", "")
        report["deliverables"] = plan.get("deliverables") or []
        report["domains"] = plan.get("domains") or []
        # 解析标记（2026-12-22）：`_plan_bad` 用它判"输出跑偏"（未解析出结构化 plan
        # 且拿不到 goal）。只做观测/触发判据，不改变下游行为。
        report["parsed"] = bool(plan.get("parsed"))
        # 枚举违规显性化（2026-12-19）：模型写 software/编程 这类词时不归一到任何
        # 具体域，也不静默丢弃——按"未声明域"处理（fail-open），并留日志/报告字段
        # 供观测违规率（口径：提示词强制从域卡片注册表的枚举里选）。
        # ★ 允许值只从 `_plan_domain_names()` 取：主框架不写任何域名（docs/约束.md 第 2 条），
        #   否则新增/删除一个域都要回来改这行日志。
        _bad_doms = plan.get("invalid_domains") or []
        if _bad_doms:
            report["invalid_domains"] = list(_bad_doms)
            _doms = _plan_domain_names()
            _allow = " | ".join(("chat",) + tuple(_doms)) if _doms else ""
            logger.warning("[preselect] 领域声明不在枚举内（按未声明处理）: %s；"
                           "允许值：%s", ",".join(_bad_doms),
                           _allow or "chat（域注册表为空/不可用）")
        # 路由是域的唯一事实源（2026-12-19）：非空域时覆盖 plan 自声明域，
        # 供 lint（plan=plan）与 _finish_preselect 域兜底使用。plan 在长文本里
        # 顺手声明域会被记忆污染（实测「继续」→ finance，激活行情工具）。
        if route and route.get("domains"):
            _rd = list(route["domains"])
            if _rd != list(report["domains"] or []):
                logger.info("[route] 采用路由域=%s（plan 声明=%s）q=%s",
                            _rd, report["domains"], (query or "")[:40])
            report["domains"] = _rd
            plan["domains"] = _rd
        if route is not None:
            report["route_signal"] = route
        # plan 层产出 skill 级规划文本（去 JSON 骨架）。
        # plan_text 全文注入执行器。
        report["plan_text"] = plan.get("plan_text") or ""
        # ★ 模式 F 透传（2026-12-08 补链路断点）：parse_plan 已产出 plan_mode/reference_skills，
        #   必须转发进 report；否则 _run_inner 读不到 plan_mode==F ⇒ F 永远退化成 S/G（真链从不 F 的根因）。
        report["plan_mode"] = plan.get("plan_mode") or ""
        report["reference_skills"] = plan.get("reference_skills") or []
        # 任务类型（2026-12-10 架构修复）：方法论|数据，确定性路由字段——
        # 方法论轮执行器走轻路径（无数据取证、交付核对豁免回炉），LLM 不参与路由。
        report["task_mode"] = plan.get("task_mode") or "数据"
        selected = plan.get("tools") or []
        # 【口径】`llm_selected` = **模型自己点的**（补位之前），与
        # `skill_declared_added`（方法论合同补的）分列 ⇒ trace 上能直接对账
        # "哪些是模型判断、哪些是技能要求"，混在一起会把补位算成模型的功劳。
        report["llm_selected"] = list(selected)
        # workflow 骨架已删，工具从 plan_text 反引号提取（parse_plan 已做）。
        # ★ 技能声明工具补位：排在"模型未点名"判空**之前**——
        #   声明工具是方法论合同，模型判了"纯问答"也不该断链路。
        report["skill"] = plan.get("skill") or ""
        declared_added, declared_skipped, declared_unknown = self._merge_skill_declared(
            report["skill"], selected, valid, skill_tools_map)
        if declared_added:
            report["skill_declared_added"] = declared_added
        if declared_skipped:
            report["skill_declared_skipped"] = declared_skipped
        if declared_unknown:
            # 【fail-loud】声明了注册表里根本没有的工具 = 技能 frontmatter 陈旧
            # （实测 auto-stock-analyze 仍写着已改名的 get_fund_flow_daily）。
            # 静默 pass 会让"技能在喊一个不存在的工具"永远不被发现 ⇒ 留痕。
            report["skill_declared_unknown"] = declared_unknown
            logger.warning("[preselect] 技能 %s 声明了未注册工具（frontmatter 陈旧）: %s",
                           report["skill"], ",".join(declared_unknown))
        selected = selected + [t for t in declared_added if t not in selected]
        if not selected:
            report["reason"] = "模型未点名(可能是纯问答)"
            return self._finish_preselect(report, query, valid, plan=plan)

        # 确定性校正（不调 LLM）：LLM 选得对不对由这一层判
        # 词典/索引能查出来的不劳 LLM，
        # LLM 只做确定性查不了的语义匹配。没有这一层，预选质量全靠模型运气
        # （首版实测：选对省 25%，选错费 136%，三次同任务 +21%/−25%/+31%）。
        try:
            lint = lint_selection(
                query, selected,
                available_names=valid,
                index=get_tool_index(self._host._defs_by_name),
                plan_text=" ".join([plan.get("goal", "")] + list(plan.get("deliverables") or [])),
                # 【技能声明工具受保护】R4 零相关裁剪的判据是"plan 正文/域词典
                # 是否提到它"，而技能正文（模型没读到）才是提到它的地方 ⇒
                # 不护住就会被 R4 裁掉（补了等于没补）。护住≠免检：它仍参与
                # R2/R3 等其他规则（见 lint_selection）。
                protected_names=list(self._host.config.extra_core_tools or [])
                + [t for t in declared_added if t in selected],
                parsed=bool(plan.get("parsed")),
                domain_names=dom_names,
                # plan 声明/派生域喂 R1 加法路径（R4 只认
                # 证据，见 lint_selection 头注）。
                plan=plan,
            )
            report["lint"] = lint.to_trace()
            selected = apply_lint(selected, lint)
        except Exception as e:
            # lint 出错不阻断：原样放行（fail-open 一致性）
            logger.warning("[preselect] lint 异常(fail-open): %s", e)
            report["lint_error"] = f"{type(e).__name__}: {e}"

        if not selected:
            report["reason"] = "lint 判定整体误判，已作废(回退 search_resources)"
            return self._finish_preselect(report, query, valid, plan=plan)
        act = self._host._tool_face.activate_tools(selected, source="preselect")
        report["selected"] = list(act.get("activated", [])) + list(act.get("already", []))
        report["unknown"] = list(act.get("unknown", []))
        report["reason"] = "ok"
        return self._finish_preselect(report, query, valid, plan=plan)

    @staticmethod
    def _empty_route(report: dict) -> str:
        """把「为什么走到空工具面」归类成稳定标签（供 counters 分组，便于事后归因）。

        标签稳定很重要：如果直接用 report["reason"] 原文，每次改文案统计就断了
        ⇒ 这里只认 reason 里的**关键字**，认不出一律归 "unknown"（不猜）。
        """
        reason = str(report.get("reason") or "")
        low = reason.lower()
        if "未点名" in reason or "no_pick" in low:
            return "no_pick"                 # 模型觉得是纯问答
        if "作废" in reason or "void" in low:
            return "lint_void"               # 整体误判 ⇒ 看 lint 规则是否过严
        if "失败" in reason or "fail" in low:
            return "call_error"              # LLM 调用失败 ⇒ 基础设施问题，先修这个
        if "跳过" in reason or "skip" in low:
            return "skipped"
        return "unknown"

    def _plan_bad(self, report: dict) -> bool:
        """首轮 plan 是否**判坏**（版本2「检索→重规划」的唯一触发判据）。

        只认三类**语义性**坏；基础设施错误（调用失败）不在此列——那是 fail-open
        走原路的事，重检索也救不回 LLM 不可用：
          · no_pick   ：域非空但模型一个工具都没点（方法论/纯问答的矛盾信号）
          · lint_void ：lint 判定整体误判、选择被作废
          · parsed=False：未解析出结构化 plan（`parsed` 的真源是 bool(goal)）
        """
        if not report.get("enabled"):
            return False
        why = self._empty_route(report)
        if why in ("no_pick", "lint_void"):
            return True
        return report.get("parsed") is False

    def _web_reference(self, query: str, *, reason: str = "",
                       prior: Optional[dict] = None) -> str:
        """预检索外部方法参考（与回炉卡 `cards/web_ref` **同源同缓存**）。

        返回可注入文本；空串 = 不注入（off/失败/未命中），调用方按"无参考"继续。
        shadow 模式**仍执行检索**（只为观测命中率），但不返回文本 ⇒ 线上行为不变。
        """
        try:
            from .retrieve import web_ref as _wref
            if not _wref.enabled():
                return ""
            bits = [reason] if reason else []
            if isinstance(prior, dict):
                _g = str(prior.get("goal") or "").strip()
                if _g:
                    # 不在此截断（2026-12-23）：40 字符会从半个词处切断英文/长句，
                    # 而 goal 的"条件/对象"多在后半句。长度统一由 build_query 的
                    # query 总预算收口（一个出口、一个上限，调用方不再各拍数字）。
                    bits.append(_g)
            q = _wref.build_query(str(query or ""), bits)
            if not q:
                return ""
            m = _wref.fetch_reference(q)
            if _wref.active() and m.get("ok"):
                return str(m.get("text") or "")
            logger.info("[web_ref] 预检索（mode=%s hits=%s reason=%s）",
                        _wref.mode(), m.get("hits"), reason or "-")
            return ""
        except Exception as e:  # noqa: BLE001 —— 提智旁支 fail-open
            logger.debug("[web_ref] 预检索跳过(fail-open): %s", e)
            return ""

    @staticmethod
    def _retry_context(prior: dict) -> str:
        """判坏重规划的"纠偏输入"：上一轮框架 + 明确的修正要求。

        口径同执行层回炉的 `_prior_text`：不带框架重规划会从零开始、维度漂移
        （六维解答漂成五维的同类病灶）。
        """
        goal = str(prior.get("goal") or "").strip()
        dels = [str(x).strip() for x in (prior.get("deliverables") or [])
                if str(x).strip()]
        text = str(prior.get("plan_text") or "").strip()
        if not (goal or dels or text):
            return ""
        parts = ["【上一轮规划框架（保持维度结构、勿漂移；本轮须修正工具选择）】"]
        if goal:
            parts.append("目标：" + goal[:400])
        if dels:
            parts.append("交付物：" + "；".join(dels[:8])[:300])
        if text:
            parts.append("框架原文：\n" + text[:1200])
        return "\n".join(parts)

    def _finish_preselect(self, report: dict, query: str, names: List[str],
                          plan: Optional[dict] = None) -> dict:
        """预选收口：**空手而归时不许落回裸必选层**，按 plan 声明域补核心子集。

        Args:
            names: **合法点名集（全网按需层）**——2026-10-17 目录预过滤后，调用方
                一律传 shrink 前的全集（`dom_names`），兜底/计数都不受
                目录裁剪影响（缩的只是 LLM 能看到的目录呈现）。
            plan: 规划器的解析结果。**域兜底的唯一域来源**（`plan["domains"]`，
                由预选 LLM 在 `## 规划元信息 领域=X` 声明）——一级域化后
                `detect_domains` 恒 []，本函数不再自己判域（审计 §3 P1-1）。
                预选调用本身失败时 plan=None ⇒ 不猜域、空手，交第三层计数观测。

        【旧系统 P0 教训】`agents/task_agent.py` 断言：域选择失效属退化，绝不能降成
        "只有通用工具"的裸沙箱（那是 2026-09-19 故障的直接机制），并配了三层兜底网。
        本系统预选空手时工具面只剩必选层，模型得靠 `search_tools` 自救一轮。

        【为什么不是整域注入】旧系统是 CodeAgent（注入函数名 + Returns 契约文本）；
        本系统 tool-calling 下整域 ≈ 15k tokens/轮，抄不起 ⇒ 只补核心子集
        （`fallback_domain_tools`，默认 4 个）。

        【克制】零 LLM 成本；plan 没声明域就一个不补，宁可让模型走 search_tools，
        也不硬塞（"天气"任务不会被塞股票工具）。
        **例外（2026-12-22 用户裁定）**：`no_pick`（模型明确说不用工具）不进兜底——
        强塞会把方法论问题拖成取数管线；方法类问题缺参考由 plan_prerun 的
        「检索→重规划」承担。

        【第三层兜底 = 观测，2026-10-01】兜底也没补上时（含"预选调用失败"——
        此时没有域声明可用），旧系统的处置是 `plan_domain_empty_degraded`
        （warning + trace）。本系统改成先**量化**：走这里 ≠ 一定是缺陷 ——
        天气/写代码这类本来就不该给工具面，只有当空域占比真的抬头时才值得救。
        所以先计数 + 告警，判据与升级阈值写死在 `plan/plan_stats.py`。
        ★ 日志 keyword：`preselect-empty-face`（观察期请 grep 这个而不是肉眼盯日志）。
        """
        if report.get("selected"):
            try:
                from .plan import record_selected
                record_selected("fallback" if report.get("fallback") else "ok")
            except Exception:
                pass
            return report
        if not names:
            # 可用候选本身就是空的 ⇒ 不是预选的锅，不计入分子也不计入分母
            return report
        # ★ 2026-12-22 用户裁定：`no_pick`（模型明确未点名，多为方法论/纯问答）
        #   **不进兜底**——强塞域工具会把方法论问题拖成取数管线，结尾被溯源门判死、
        #   整篇不交付（实测「如何选一只好的股票?」三轮各塞 4 个行情工具）。
        #   兜底只服务基础设施失败（预选调用失败 / lint 作废）；方法类问题缺参考，
        #   由 plan_prerun 的「检索→重规划」负责，不靠塞工具。
        if self._empty_route(report) == "no_pick":
            return report
        try:
            fb, doms = fallback_domain_tools(names, plan=plan)
        except Exception as e:
            logger.warning("[preselect] 域兜底异常(fail-open): %s", e)
            try:
                from .plan import record_empty_face
                record_empty_face(query, "fallback_error:%s" % type(e).__name__, len(names))
            except Exception:
                pass
            return report
        if not fb:
            # 第三层兜底：不静默 —— 计数 + 可查询（见 plan_stats.report()）
            try:
                from .plan import record_empty_face
                _pr = record_empty_face(query, self._empty_route(report), len(names))
                report["empty_face"] = {"rate": _pr["rate"], "sample": _pr["sample"]}
            except Exception:
                pass
            return report
        act = self._host._tool_face.activate_tools(fb, source="fallback")
        got = list(act.get("activated", [])) + list(act.get("already", []))
        if not got:
            try:
                from .plan import record_empty_face
                record_empty_face(query, "fallback_activate_miss", len(names))
            except Exception:
                pass
            return report
        report["fallback"] = {"domains": doms, "tools": got}
        report["selected"] = got
        report["reason"] = "%s → 域兜底补 %d 个（%s）" % (
            report.get("reason") or "预选为空", len(got), ",".join(doms))
        logger.info("[preselect] 预选空手，域兜底激活 %d 个（域=%s）: %s",
                    len(got), doms, got)
        return report
