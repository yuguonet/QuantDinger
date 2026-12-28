# -*- coding: utf-8 -*-
"""工具面服务 —— run 前域路由 + 续问内联；工具交模型自选。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。

【本模块只做三件事】
  1. **域路由**：run 前用 `domain_router.route_domains` 判本轮属于哪些域，写
     `_qd_run_domains` 供域卡片装配 / 域兜底激活集使用；判「无域」⇒ 交 core 工具链直答。
  2. **续问内联**：短追问（继续/接着…）把上一轮用户目标内联进本轮任务并禁 recall。
  3. **技能声明补位**（`supplement_skill_declared`）：按**实际注入正文**的技能，
     把它 frontmatter 声明的工具补进本轮工具面（方法论合同，不该靠模型想起来）。

【工具面归模型自选】预选 LLM（点名工具 → 确定性校正 → 直接激活）已退役：
报告只保留**活的字段**（domains/route_signal/route_ms/reason/task_mode…），
预选时代的 `selected/skill/plan_text/plan_mode/reference_skills/parsed/llm_selected`
**已删除**（P1-1 2026-12-28：契约留桩 = 恒空分叉，读侧无从判断"没人写"还是"写空了"）。
工具由模型经 Layer 1 目录（`qd_tool_face.tool_directory_summary`）+
`search_resources` / `activate_tools` 自行激活。

【★ 输入必须剥掉 prefetch 注入块】见 `_preselect_query`：用加工后的文本做域判断，
会被历史记忆带偏（问天气却点名 7 个股票工具 ⇒ token +136%）。
"""
from __future__ import annotations
import logging
import time
from typing import List

from .plan import build_skill_catalog, _preselect_skill_tools_max

logger = logging.getLogger(__name__)


# F25 run 阶段机（显式时序合同，取代隐式 bool `_plan_prerun`）
#  idle → primed（service 预跑成功）→ running（`_run_inner` 曾消费）→ idle（收尾/兜底）
#  真源 `_qd_run_phase_value`；`_plan_prerun` 退化为派生只读视图 ⇒ 调用点零改。
#  【现状（M1 2026-12-26 核对）】外部规划/预选退役后 `_run_inner` 不再消费
#  `_plan_prerun_done()` ⇒ 该状态机当前**无生产调用方**；API 与状态迁移仍由
#  tests/test_v17q_run_phase_state_machine 守卫，保留待未来恢复预选时消费（非死代码）。
_PHASE_IDLE = "idle"
_PHASE_PRIMED = "primed"
_PHASE_RUNNING = "running"


class PlanService:
    """工具面服务；同步返回报告，阶段状态与工具面状态仍归宿主。"""

    def __init__(self, host) -> None:
        self._host = host

    # prefetch 拼装格式：`块\n\n[用户问题]\n{原始消息}`（见 QDAgentService._prefetch）
    _USER_QUERY_MARK = "[用户问题]"

    def _preselect_query(self, task) -> str:
        """取域路由应看的**用户原始问题**，剥掉 prefetch 注入的记忆/RAG/技能块。

        【为什么必须剥·2026-10-01 实测】
        直接用增强后的 task 做判断，模型会被注入的历史记忆带偏：测天气任务时，
        记忆里存着前几轮的个股分析，于是判断的 goal 写成了"在用户给出单只 A 股
        代码或名称后…形成综合诊断"，据此点名 7 个股票工具 ⇒ 该任务 token +136%。
        同一份代码换个上下文就换一批工具——看起来像"模型随机/不稳定"，
        实为**输入污染**。要判的是"用户这一轮要什么"，不是"历史上聊过什么"。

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
        而工具面构建器盲于技能正文（只看用户问题）⇒ 没补它 ⇒ 该步骤被静默跳过。
        frontmatter 的 `tools:` 是**方法论合同**，不是建议——技能作者写下的
        取数依赖，不该由模型"碰巧想起来"。

        【三条规则】
          1. **加法**：不撤已激活的任何工具（可能有合同外的辅助需求）；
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

        【为什么需要它】技能选择只认规划/关键词给出的 **skill 名**；
        而 prefetch 注入正文的 `best` 可能是**关键词回落** top-1（未点名技能
        时）⇒ 正文引用的工具不在本轮工具面（run10 D1：注入 auto-stock-analyze
        正文，但 `_get_chip_distribution` 未激活 ⇒ 模型 `call_capability` 绕 3 轮
        ≈60.5k tok / 50.5s）。⇒ 按**实际注入的技能**再补一次，与工具面
        补位**同源**（同一 `_merge_skill_declared` + 同一 `build_skill_catalog` +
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
            _, skill_tools_map = build_skill_catalog(self._host.skills)
        except Exception:
            return []
        valid = list(getattr(self._host, "_on_demand_names", None) or [])
        selected = list(self._host._activated) + list(extra_selected or [])
        added, _skipped, _unknown = self._merge_skill_declared(
            skill_name, selected, valid, skill_tools_map or {})
        return added

    def plan_prerun(self, task: str | dict) -> dict:
        """run 前预跑「reset + 域路由 + 续问内联」，产出本轮工具面报告。

        【为什么从 `_run_inner` 提到 service 侧】路由结论（续问内联文本 / 域事实）
        要当**强提示**传进 `_prefetch` ⇒ 必须先于 prefetch；而
        `reset_run_activation()` 必须先于路由（否则上 run 的残留激活挤占 FIFO
        名额）⇒ 两者一起前移。历史链路 `_run_inner` 曾经 `_plan_prerun_done()`
        跳过重跑（其内部 reset 会清掉本轮刚激活的工具面）；外部规划退役后
        `_run_inner` 已无预选重跑段（M1 2026-12-26 核对注释）。

        【工具面归模型自选】不再跑预选 LLM：报告 `selected` 恒空、`plan_text`/`skill`
        恒空串 ⇒ 下游按空报告自然退化，工具由模型经 Layer 1 目录 +
        `search_resources` / `activate_tools` 自选。

        【fail-open】路由环节抛异常 ⇒ 报告照常产出（域为空），不阻断本轮 run。
        """
        self._host._tool_face.reset_run_activation()
        # P1（2026-12-20）：证据继承默认关；只有显式续问（继续/接着…）打开。
        # run() 入口一次性转移到 `_qd_inherit_evidence`，避免跨请求残留。
        self._host._qd_inherit_evidence_pending = False
        # 空域/通用任务（2026-12-20 用户反馈修正）：路由判「无域」不再走无工具直答
        # —— 那会让"今天北京天气"这类**无域但需要工具**的请求完全没有 web_search
        # 等基础工具（实测答"无法查询天气"）。改为交主链 run：core 层
        # （tools/ 根目录 common + mimo 原生，见 qd_config.CORE_TOOL_DOMAINS）
        # 默认下发，不激活任何域工具（selected=[]），成本≈一次普通对话轮。
        # 开关 QD_DOMAIN_ROUTE_CHAT=0 可关（关 ⇒ 空域仍走通用报告）。
        _route = None
        _q = self._preselect_query(task)
        _run_message = _q
        _t_route0 = time.perf_counter()
        try:
            from .agent_config import RouteConfig
            if RouteConfig.from_env().domain_route_chat:
                from .domain_router import route_domains
                # 带上最近几轮：区分「继续上文」与「纯应答/闲聊」。
                _route = route_domains(_q, history=self._recent_history())
                # source=off（总开关关/无卡片）不算“判空域”；
                # 否则关掉路由会让所有消息都被当成闲聊直答。
                if _route.get("source") != "off" and not _route.get("domains"):
                    report = {"enabled": True,
                              "reason": "general_tools",
                              "catalog_size": 0, "unknown": [], "raw": "",
                              "query": _q[:200], "domains": [],
                              "route_signal": _route,
                              "route_ms": round(
                                  (time.perf_counter() - _t_route0) * 1000, 1)}
                    self._host.last_plan_report = report
                    # K4（2026-12-20）：本轮路由域按 run 落到宿主，供 pre_plan
                    # 卡片装配使用（pre_plan 早于 plan 产出 task_spec）。
                    self._host._qd_run_domains = []
                    self._host._qd_pending_run_domains = []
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
        except Exception as e:  # noqa: BLE001 —— fail-open：不阻断本轮
            logger.debug("[route] 路由判断跳过: %s", e)
        _route_ms = round((time.perf_counter() - _t_route0) * 1000, 1)
        # 路由域即本轮域事实（卡片装配 / 域兜底激活集依赖它，方案 §6.5）。
        _doms = [str(d).strip() for d in ((_route or {}).get("domains") or [])
                 if str(d).strip()]
        report = {"enabled": False, "unknown": [], "raw": "",
                  "reason": "模型自选工具", "catalog_size": 0, "query": _q[:200],
                  "plan_ms": 0.0, "domains": _doms, "route_signal": _route,
                  "route_ms": _route_ms, "task_mode": "数据"}
        if _run_message != _q:
            report["run_message"] = _run_message
        self._host.last_plan_report = report
        self._host._qd_run_domains = _doms
        # H1 修复 2026-12-26：run() 入口消费 pending 一次性转移（不直接清 _qd_run_domains，
        # 否则刚路由出的域被抹掉 ⇒ pre_plan 的 _run_domains() 恒空）。
        self._host._qd_pending_run_domains = list(_doms)
        self._plan_prerun = True
        logger.info("[preselect] 工具交模型自选（domains=%s）", _doms)
        return report

    # F25 run 阶段机（真源；`_plan_prerun` 为派生只读视图）
    #  【为什么】`_plan_prerun`（一次性 bool）+ `reset_run_activation` +
    #  service finally 清标记构成隐式时序合同，跨 3 文件互相约定、无一处声明。
    #  升级为显式 phase ⇒ 调用点（`plan_prerun` 写 True /
    #  service finally 写 False / 历史 `_run_inner` 读 done）零改动。
    #  【现状（M1 2026-12-26）】外部规划退役后 `_run_inner` 不再消费 done；
    #  状态机由 test_v17q 守卫并保留 API，待未来恢复预选时再接消费点。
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
        历史 `_run_inner` 读到 True 会跳过自身 reset+路由（当前 external-plan
        退役后无生产消费者，仅由 test_v17q 守卫）。读即迁移到 running，再读返
        False；已 running 时重复消费 ⇒ 告警不抛（fail-loud 记痕）。run 中途异常
        没读到时，由 service 的 finally 兜底（`_plan_prerun=False` ⇒ phase 回
        idle，防跨 run 残留）。
        """
        phase = self._qd_run_phase
        if phase == _PHASE_PRIMED:
            self._qd_run_phase = _PHASE_RUNNING
            return True
        if phase == _PHASE_RUNNING:
            logger.warning("[preselect] run 已 running，重复消费 `_plan_prerun_done`（phase=%s）", phase)
        return False