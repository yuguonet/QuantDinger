# -*- coding: utf-8 -*-
"""run 收尾旁路 —— 轨迹落库 / 计划清账 / 追责入库 / C3P 证据 / 案例记忆。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。这一整块的共同性质：
**全是旁路，全部 fail-open** —— 任何一环挂了都不能让用户收不到答复。

【四条链的产物与落点】
  ① 轨迹链  ：TraceCollector → qd_agent_traces（复盘用）
  ② 追责链  ：chain/intake → decisions / claims（T+N 回填真值）
  ③ C3P 链  ：chain/c3p → evidence（EV-1 证据向量，写侧）
  ④ 案例链  ：utils/case_memory → qd_agent_cases（下次同类任务注入参考）

【K2/B4 事件边界】`_trace_tool` 由统一 `on_tool_call` 通知触发，仍在工具返回/抛错
的原位置执行；本旁路保持 fail-open。`_spawn_tail` 是异步提交命令，不伪装成事件 hook。

【★ 顺序是契约，不能换】`_spawn_tail` 收尾链的调用次序：
  `_intake_accountability` → `_c3p_pipeline` → `_record_case`
  · C3P 必须排在 intake **之后**：它要拿 intake 产出的 decision_id / claim_ids /
    claims —— claim 的 `subject` 是算 `p_base` 的原料，且 Δp 必须按 claim 配对；
  · C3P 必须排在 case **之前**：产出的 evidence 要回传给案例记忆落进
    `outcome.evidence`（那是 P1-2 缺的写侧，没它库里一条真 EV-1 都没有）。

【★ 接线后 Δp 恒为 0 是预期行为】P3 校准未上线 ⇒ `coefs=None` ⇒ `p_final=p_base`。
本阶段在**攒数据**，不是在看效果。别为了"看到非零 Δp"去凭空编系数。

【用户维度（2026-10-15 用户裁定，长期有效）】追责链与案例链**不按用户区分**：
collector.session_id 只作弱关联（API 层带 `user:<uid>:` 前缀；exp_grind/cron 传
合成 sid；hooks 未设时 `_make_collector` 回落 "default"），decisions/cases 均无
user_id——有意设计，空/合成 session_id 与 "default" 都不是 bug，放行即可。
详见 `chain/intake.py` 模块头【用户维度】段。
"""
from __future__ import annotations

import logging
import threading as _threading
import time as _time
import weakref as _weakref
from typing import List, Optional

from .qd_hooks import current_session_id


def _current_run_id() -> str:
    """当前上下文绑定的 run_id，取不到 ⇒ 空串（**绝不抛**）。

    快照构造点调用它。run_id 存在 contextvars.ContextVar 里，因此**只有在调用方
    线程**才拿得到——收尾后台线程里恒为 None，故必须在构造快照时就取走（见 _snap）。
    """
    try:
        from .qd_hooks import current_run_id
        return str(current_run_id() or "")
    except Exception:  # noqa: BLE001 —— 取 run_id 失败绝不阻断收尾链
        return ""
from .utils.jsonl_io import append_jsonl
from .token_stats import read_cache_tokens, read_token_stats
from .qd_config import _safe_env_float as _safe_env_float
from .agent_config import DeliveryConfig as _DeliveryConfig
import os
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

_DUMPED_FINAL: "set" = set()   # P5-2（2026-12-14）+ H11 修复（2026-12-17 审计）：
# 键 (run_id, hash(answer)) 无界增长——长跑进程泄漏。**H11**：旧注释声称"run 收尾时
# 按 run_id 前缀批量清"实际清理代码全仓不存在（集合只增不减）——现真实现：容量有界
# （_DUMPED_FINAL_MAX），溢出时清一半（dedup 语义保留近期窗口，去无界增长）。
_DUMPED_FINAL_MAX = 4096


# 2027-01-01 吞异常可观测：原静默 except 改 _warn_once（见各文件）
from .utils.env_helpers import _warn_once


def _prune_dumped_final() -> None:
    """H11：_DUMPED_FINAL 有界化——溢出清一半（set 无序，取一半近似最旧）。"""
    try:
        if len(_DUMPED_FINAL) > _DUMPED_FINAL_MAX:
            _items = list(_DUMPED_FINAL)[: _DUMPED_FINAL_MAX // 2]
            _DUMPED_FINAL.difference_update(_items)
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_aftercare.py:63", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)


_FINAL_ANSWERS = os.getenv("QD_FINAL_ANSWERS", "")


def _dump_final_answer(answer: str, run_id: str) -> None:
    """D：最终答案文本落盘（一行 {ts, run_id, final_answer}），供 R1 离线对拍取答案。fail-open。

    R3：run_id 与观测层**同源**——优先取当前上下文的完整 `current_run_id()`（<session>_<turn>），
    取不到再回落传入的 session（旧口径）。否则对拍 run_id 与 tool_io 台账对不上、答案配不到 corpus。
    """
    if not answer:
        return
    try:
        from .qd_hooks import current_run_id as _crid
        run_id = _crid() or run_id or "default"
    except Exception:
        run_id = run_id or "default"
    key = (str(run_id), hash(answer))
    if key in _DUMPED_FINAL:
        return
    _DUMPED_FINAL.add(key)
    _prune_dumped_final()   # H11：每次写入后有界化（旧注释声称的"批量清"真实现）
    try:
        import json as _json
        from pathlib import Path as _Path
        p = _Path(_FINAL_ANSWERS) if _FINAL_ANSWERS else (
            _Path(__file__).resolve().parent / "traces" / "final_answers.jsonl")
        from .utils.mask import mask_user_text as _mask_user_text
        append_jsonl(p, [{"ts": _time.strftime("%Y-%m-%dT%H:%M:%S"),
                          "run_id": run_id,
                          "final_answer": _mask_user_text(answer)}])
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_aftercare.py:97", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

# 技能归属信号（/）
# `TraceCollector.begin_skill` 原设计由 planner_node 输出 current_skill 驱动，但本项目
# 无 planner_node：执行型技能经 `run_skill` 工具走**子进程**，其内部工具调用不回流父
# collector。故以「run_skill 调用点」作为 skill 层信号——每次 run_skill 开一个 skill
# 节点，其后的 on_tool_call（本次即 run_skill 自身）归入该节点，让「Chain→Skill→Tool」
# 三层树真正生效（plan_digest / 案例聚类的 step 维度不再恒为 _orphan）。
# 【2027-01-01 B 方案】run_skill 已退役（`_run_skill` 退出工具面注册）⇒ 本信号
# 恒不命中，skill 层节点暂由代码路径（`read_skill` 注入正文）缺失；保留此分支
# 以便执行型技能恢复时零改动复用。
from .tools._provider import _SKILL_DISPATCH_TOOL
_SKILL_DISPATCH_TOOLS = (_SKILL_DISPATCH_TOOL,)


def _skill_dispatch_name(action: dict) -> str:
    """从工具调用里解析技能名：仅 `run_skill` 命中，取其 `name` 入参。永不抛。"""
    try:
        if str(action.get("tool", "")).strip() not in _SKILL_DISPATCH_TOOLS:
            return ""
        return str((action.get("params") or {}).get("name", "") or "").strip()
    except Exception:
        return ""

# 「异常收尾」状态集：只有这些状态下，计划残留在才是"跑偏/被截断"的真信号。
# 正常 Idle 收尾时模型常把 plan 当 TODO 用、不回写 completed ⇒ 残留是噪声。
# 收尾链异步（/ ① 结果先出）
# 【为什么】主轮出答案后还要跑 `_plan_lint → flush → intake → C3P → 案例`，其中
# C3P 证据提取在本网关实测需 80~155 秒（成功）/更久（重试）⇒ 用户干等。
# 移入后台后答案立刻返回；每 agent 一个**单线程** executor ⇒ 同会话收尾串行、
# 不重叠，但**不阻塞** run() 返回。`QD_TAIL_ASYNC=0` 可回退同步。
_TAIL_ASYNC_ON = _DeliveryConfig.from_env().tail_async
_TAIL_WAIT_S = _DeliveryConfig.from_env().tail_wait_s


def _tail_executor(agent):
    """取（或惰性创建）该 agent 的收尾执行器。

    单线程 ⇒ 同会话收尾**串行不重叠**（上一轮收尾没完，下一轮排队），
    但**不阻塞** `run()` 返回。
    """
    ex = getattr(agent, "_tail_exec", None)
    if ex is None:
        ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qd-tail")
        agent._tail_exec = ex
    return ex


# 进程退出兜底
# 【为什么必须有】异步收尾是**后台线程**，而一次性进程（CLI / 脚本 / 服务退出）
# 会在打印答案后立刻返回解释器 ⇒ 线程被杀 ⇒ 本轮 `flush/intake/C3P/案例`
# **全部丢失且静默**。结构性实证：异步模式下 `[Intake] 入库`/`run_finish`/案例
# 三者皆无；同步模式（QD_TAIL_ASYNC=0）三者齐全。
# 等待只发生在**退出阶段**，不影响 `run()` 的返回时刻。
# （局限·实测）`os._exit()` **绕过** atexit ⇒ 一次性 CLI
# （`cli.py:_flush_and_exit`）走不到这里。故退出点另配显式 `wait_tail_grace()`；
# 本钩子保留给"库方式使用 / 正常解释器退出"的场景（无害的二次保险）。
_TAIL_PENDING: "list" = []
_TAIL_PENDING_LOCK = _threading.RLock()
# （二次修正·竞态）原实现登记 **agent 对象**，而 CLI 主线程的
# `wait_tail_grace()` 可能早于 agent 线程里的 `_spawn_tail` 执行（那时表是空的
# ⇒ 直接返回 ⇒ 丢落库；实测异步 2 次里 1 次出现）。改为登记 **Event 本身**，
# 并让 `wait_tail_grace` 对"在飞集合"轮询 —— 不再依赖登记时刻与登记对象。
_TAIL_INFLIGHT: "list" = []          # [(event, done_future)]，线程安全（GIL 下 list 操作原子）


def _register_inflight(ev, fut) -> None:
    """登记"在飞收尾"（ev=落库阶段完成事件）。完成后自动摘除。"""
    try:
        _TAIL_INFLIGHT.append((ev, fut))
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_aftercare.py:165", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
    try:
        fut.add_done_callback(lambda _f: _drop_inflight(ev))
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_aftercare.py:169", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)


def _drop_inflight(ev) -> None:
    try:
        _TAIL_INFLIGHT[:] = [x for x in _TAIL_INFLIGHT if x[0] is not ev]
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_aftercare.py:176", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)


def _drop_pending_tail(agent, fut) -> None:
    """仅当完成的是宿主当前 future 时摘除，避免旧收尾误删新收尾。"""
    with _TAIL_PENDING_LOCK:
        if getattr(agent, "_pending_tail", None) is not fut:
            return
        _TAIL_PENDING[:] = [a for a in _TAIL_PENDING if a is not agent]


def _register_pending_tail(agent, fut) -> None:
    """登记待收尾 agent；完成后自动释放强引用，atexit 仍可等待未完成项。"""
    with _TAIL_PENDING_LOCK:
        if not any(a is agent for a in _TAIL_PENDING):
            _TAIL_PENDING.append(agent)

    agent_ref = _weakref.ref(agent)

    def _on_done(completed):
        current = agent_ref()
        if current is not None:
            _drop_pending_tail(current, completed)

    # 已完成的 Future 会立即执行回调；回调不持有 agent 强引用。
    fut.add_done_callback(_on_done)


def _wait_pending_tails() -> None:
    """atexit：等所有未完成收尾（每个最多 `QD_TAIL_WAIT_S` 秒）。永不抛。"""
    while True:
        with _TAIL_PENDING_LOCK:
            if not _TAIL_PENDING:
                break
            ag = _TAIL_PENDING.pop()
        fut = getattr(ag, "_pending_tail", None)
        if fut is None:
            continue
        try:
            fut.result(timeout=_TAIL_WAIT_S)
        except Exception:
            try:
                logger.warning("[tail] 退出前等待收尾超时/失败（%.0fs 上限），"
                               "本轮落库可能不完整", _TAIL_WAIT_S)
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_aftercare.py:221", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)


try:
    import atexit as _atexit
    _atexit.register(_wait_pending_tails)
except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
    _warn_once("qd_aftercare.py:228", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)


def wait_tail_grace(grace_s: float = None) -> bool:
    """退出点显式等收尾（有界）。返回 True=没有未完成收尾。

    【为什么不用 atexit】`os._exit()` 绕过 atexit，而一次性 CLI 正是走它
    （`cli.py:_flush_and_exit`，为躲数据源线程池的 join 卡死而有意为之）。
    故退出点必须**显式**等一次，并给硬性上限：`QD_TAIL_EXIT_GRACE_S`（默认 30 秒）。
    """
    # 先摘掉已完成的（顺手清理）
    for ev, fut in list(_TAIL_INFLIGHT):
        if ev.is_set() or (fut is not None and fut.done()):
            _drop_inflight(ev)
    evs = [ev for ev, _f in list(_TAIL_INFLIGHT)]
    # 只等**落库阶段**（flush+intake+案例，实测 ≤1s），不等 C3P（80~155s）。
    g = float(grace_s if grace_s is not None else
              _DeliveryConfig.from_env().tail_exit_grace_s)
    deadline = _time.monotonic() + max(0.0, g)
    # 轮询：即使此刻 `_spawn_tail` 还没执行（集合暂空），也给它一段宽限窗口，
    # 因为收尾通常在本函数进入后毫秒级内被提交（run 的异步边界）。
    while True:
        pend = [ev for ev, _f in list(_TAIL_INFLIGHT) if not ev.is_set()]
        if not pend:
            if evs or _time.monotonic() >= deadline:
                logger.info("[tail] 退出前已等完落库阶段（C3P 仍可在后台继续）")
                return True
            if _time.monotonic() >= (deadline - max(0.0, g) + 2.0):
                # 宽限 2s 仍未见登记 ⇒ 本轮没有收尾（如未走 agent 路径）
                logger.info("[tail] 退出前无待收尾任务")
                return True
        elif _time.monotonic() >= deadline:
            logger.warning("[tail] 退出前等待**落库阶段**超时（%.0fs 上限）；"
                           "C3P 证据提取属增益层，未完成不影响主数据", g)
            return False
        _time.sleep(0.05)
# P1-2（2026-12-14）：状态字面量收敛 RunStatus 单源
from .chain.run_status import RunStatus as _RunStatus
_ABNORMAL_RUN_STATUS = tuple(s.value for s in (
    _RunStatus.TRUNCATED, _RunStatus.LIMITS_EXCEEDED,
    _RunStatus.GROUNDING_FAILED, _RunStatus.EMPTY, _RunStatus.BUDGET_WRAPPED,
    _RunStatus.STEP_WRAPPED, _RunStatus.ERROR))


_PLAN_DIAG_KEYS = ("reason", "enabled", "empty_face", "prerun_retry",
                   "reference", "retry", "route_signal", "domains", "fallback",
                   "route_ms", "plan_ms")


def _strip_prefetch(text: str) -> str:
    """剥掉 prefetch 注入块，只留用户原问。

    两种拼装形态都见过：`块\\n\\n[用户问题]\\n原句`（有前导换行）与
    `[用户问题]\\n原句`（块在行首，旧实现只认前者 ⇒ 落库成 "[用户问题]"）。
    """
    t = str(text or "")
    for mk in ("\n[用户问题]\n", "[用户问题]\n"):
        if mk in t:
            return t.split(mk, 1)[1].strip()
    return t.strip()


def _plan_diag(report) -> dict:
    """预选/路由诊断的**落库精简版**（2026-12-22）。

    此前这些字段只在日志里（`plan` 列为空）⇒ 事后无法从 DB 判断某轮是否走了
    「route 降级预检索 / 首轮判坏重规划」，也无法按原因聚合。这里只保留判据与
    计数，丢掉 raw / query / catalog（体量大且可复算）。
    """
    if not isinstance(report, dict) or not report:
        return {}
    # P1-1（2026-12-28）：`parsed`/`selected` 随预选退役已从报告删除（恒空桩），
    # 这里不再摘取——诊断列只留仍由路由真实产出的判据。
    return {k: report.get(k) for k in _PLAN_DIAG_KEYS
            if report.get(k) not in (None, "", [], {})}


class AftercareService:
    """run 收尾与轨迹服务；显式持有宿主，异步提交仍由方法调用触发。"""

    def __init__(self, host) -> None:
        self._host = host

    # qd_traces DB 链（闭环②：TraceCollector → chain.store）
    def _make_collector(self, task):
        try:
            from .qd_sdk.tracing import SDKTraceCollector
            sid = current_session_id() or "default"
            query = _strip_prefetch(task if isinstance(task, str) else str(task))
            # 续跑轮（2026-12-22）：task 是「（续跑第N轮）…」摘要，不是用户原问；
            # 用它落 user_query 会让原问题丢失。换回宿主记录的用户原问。
            if query.startswith("（续跑第"):
                _orig = _strip_prefetch(getattr(self._host, "last_user_query", "") or "")
                if _orig:
                    query = _orig
            return SDKTraceCollector(session_id=sid, user_query=query[:2000])
        except Exception:
            return None

    def _plan_lint(self, status: str = "") -> None:
        """计划收尾轻校验（差距 A，2026-10-02）：只告警不拦截。

        update_plan 的清单若留着 in_progress/pending 收不了口，**只有在 run 非正常
        收尾时**才是"任务跑偏/被截断"的信号（预算熔断 / 步数耗尽 / 溯源失败 / 空回复）。
        正常 Idle 收尾时模型常把 plan 当 TODO 用、不回写 completed —— 此时残留是纯噪声
        （实测「分析600519」正常收尾也报 5 项残留）。故：异常收尾才 WARNING，
        正常收尾降为 debug；两种情况下都照旧落 trace 事件供事后对账。
        """
        plan = getattr(self._host, "current_plan", None)
        if not plan:
            return
        try:
            items = [p for p in plan if isinstance(p, dict)]
            residue = [p.get("step", "") for p in items
                       if p.get("status") in ("in_progress", "pending")]
            if str(status or "") in _ABNORMAL_RUN_STATUS:
                if residue:
                    logger.warning(
                        "[plan-lint] run 异常收尾(status=%s)且计划未清账（%d 项）: %s",
                        status, len(residue), residue[:5])
            else:
                # 正常收尾也落覆盖率——计划闭环从"装饰品"变可聚合
                # 指标。done/total + 残留进 trace，evaluator 可按流程聚合。
                #  收尾（评审切片，署名：Loomy agent）：终态判定用
                # **排除法**——mimo update_plan 的完成态词表按上游实现（"done"/
                # "completed" 均可能出现），只认非 in_progress/pending 为已完成，
                # 两种词表都稳，不与上游约定耦合。
                done = sum(1 for p in items
                           if p.get("status") not in ("in_progress", "pending"))
                logger.debug("[plan-lint] 正常收尾 plan 覆盖率 %d/%d（残留 %d）",
                             done, len(items), len(residue))
            if self._host.trace is not None:
                _done_n = sum(1 for p in items
                              if p.get("status") not in ("in_progress", "pending"))
                self._host.trace.emit("plan_lint", residue=residue[:10],
                                status=str(status or ""),
                                coverage=(f"{_done_n}/{len(items)}"
                                          if items else "0/0"),
                                plan_explanation=getattr(self._host, "plan_explanation", ""))
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("qd_aftercare.py:368", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    # ① 结果先出：收尾链异步
    def _spawn_tail(self, message: str, status: str, trace=None) -> None:
        """把收尾链（计划校正 / 落库 / 追责 / C3P / 案例 / run_finish）丢到后台。

        【快照纪律】后台要用的一切**在 spawn 时捕获**：`collector` 引用 + message +
        status + stats + trace。线程起来后不再读 agent 的易变状态（agent 可能已被
        下一轮复用）—— `self._host._collector` 也在此处摘除并交给 `_run_tail` 收尾。
        【不阻塞】同 agent 单线程串行 ⇒ 上一轮收尾未完成时，新一轮的收尾排队，但
        `run()` 本身**立刻返回**。
        """
        collector = getattr(self._host, "_collector", None)
        self._host._collector = None
        # ★ 快照纪律：agent 实例按 session 缓存、跨 run 复用
        #   （qd_service._get_agent）⇒ 后台线程**不能**读 self._host.* 的易变字段，
        #   否则第 N+1 轮会把 _steps_taken 归零 / 改写，run_finish 就会把
        #   下一轮的 steps/tokens/model 记到本轮账上。此处一次性取值。
        # S-4 修：SDK 路径 usage 快照由 _flush_usage_to_model 直挂 host（单源），
        #   legacy 路径仍走 read_token_stats(model)——按 host 是否带 _usage_snapshot 分流。
        _usnap = getattr(self._host, "_usage_snapshot", None)
        if _usnap is not None:
            _tokens = int(_usnap.get("tokens") or 0)
            _cached = int(_usnap.get("cached") or 0)
        else:
            stats = read_token_stats(self._host.model)
            _tokens = int(getattr(stats, "total_tokens", 0) or 0)
            _cached = read_cache_tokens(self._host.model) or 0
        _snap = {
            "steps": int(getattr(self._host, "_steps_taken", 0) or 0),
            "err": [e for e in (getattr(self._host, "tool_call_errors", None) or []) if e],
            "tokens": _tokens,
            # F10：网关回填的前缀缓存 input token（含在 tokens 内）。
            # 缺省 0=网关未上报，写库侧据此落 NULL，不与"真实 0"混淆。
            "cached": _cached,
            "model": str(getattr(getattr(self._host.model, "config", None),
                                "model_name", "") or ""),
            # §16 A（2026-12-17 复核）：卡片对照基线字段必须随快照走——后台线程
            # 不能回读 agent（可能已被下一轮复用），此前 `_SnapAgent` 缺这两项
            # ⇒ 落库恒空、card_baseline 永远分不出 A 组。
            "cards_active": list(getattr(self._host, "_qd_cards_active", None) or []),
            "cards_injected": list(getattr(self._host, "_qd_cards_injected", None) or []),
            # 预选诊断（2026-12-22）：只留判据字段，供 factors.plan_diag 落库。
            "plan_diag": _plan_diag(getattr(self._host, "last_plan_report", None)),
            # B'（2026-12-26）：域错配观测（只记不判）。mismatch = 本轮路由域与实际
            # 成功调用工具域不一致的次数；session_domains = 会话级域画像（仅观测）。
            "domain_mismatch": list(getattr(self._host, "_qd_domain_mismatches", None) or []),
            "session_domains": list(getattr(self._host, "_qd_session_domains", None) or []),
            # 本轮 run_id（<session>_<turn>）在**构造快照的这一刻**捕获。
            # ★ 为什么必须在这里取、而不是到 _collect() 里调 current_run_id()：
            #   `qd_hooks._RUN_ID` 是 contextvars.ContextVar，而收尾默认跑在线程池
            #   （`_tail_executor().submit(_job)`）—— ContextVar **不跨线程传播**，后台线程
            #   里 current_run_id() 恒为 None（已最小复现验证）。在那里取会得到一个
            #   “看似已修、实则什么也没做”的空操作。此处仍在调用方线程，绑定有效。
            # 消费方：① `cards.runtime.end_turn` 回收每 run 三张表；② `collector.flush`
            # 的 run_key（续跑轮合并到同一 root）。
            "run_id": _current_run_id() or "",
        }

        # 追责 / C3P / 案例同样必须绑定本轮快照，不能在后台读取已复用的宿主。
        # 浅拷贝保留稳定的 config/model/trace 引用；每轮会被改写或原地修改的字段单独复制。
        from copy import copy as _copy, deepcopy as _deepcopy
        tail_host = _copy(self._host)
        tail_host._collector = collector
        tail_host._steps_taken = _snap["steps"]
        tail_host.tool_call_errors = list(_snap["err"])
        # P1-3（2026-12-28）：QDAgent 的运行态收口在 `_qd_state` 对象里 —— 浅拷贝会把
        # 同一个可变容器共享给后台线程（下轮 run() 重置/append 与 tail 竞争）。
        # 这里把 tail_host 的 `_qd_state` 换成 frozen 的 TailSnapshot（构造时深拷贝），
        # 后台只读；若它试图写 `_qd_*` 会直接 FrozenInstanceError（纪律从注释变强制）。
        _state = getattr(self._host, "_qd_state", None)
        if _state is not None and hasattr(_state, "snapshot_tail"):
            tail_host._qd_state = _state.snapshot_tail()
        else:
            # stub 宿主（测试）：沿用逐字段复制
            tail_host._qd_cards_active = list(_snap["cards_active"])
            tail_host._qd_cards_injected = list(_snap["cards_injected"])
            tail_host._qd_uncovered = list(getattr(self._host, "_qd_uncovered", None) or [])
        tail_host.current_plan = _deepcopy(getattr(self._host, "current_plan", None))
        tail_host.last_accountability = {}
        tail_host.last_c3p = {}
        tail_service = AftercareService(tail_host)

        _db_ev = _threading.Event()          # 落库阶段完成事件（creator 先于 _collect 定义）

        def _collect():
            """落库 + 追责 + 增益收尾；调用次序是契约。"""
            try:
                if collector is None:
                    return None
                root_id = None
                try:
                    collector.on_agent_finish(
                        final_answer=message or "",
                        total_steps=_snap["steps"],
                        total_tokens=_snap["tokens"],
                        model=_snap["model"],
                        cached_tokens=_snap["cached"],
                        # 卡对照原料：本轮真正生效/注入的卡 id（此前只在内存，落库丢弃）
                        cards_injected=_snap.get("cards_injected") or [],
                        cards_active=_snap.get("cards_active") or [],
                        plan_diag=_snap.get("plan_diag") or {},
                    )
                    # run_key 传本轮 run_id：同一 run 的续跑轮据此合并到首轮 root
                    # （`chain/store._find_root_by_run_key`）；单轮 run 查不到首轮 ⇒ 行为不变，
                    # 只在 root.factors 多留一个 run_key 审计痕迹。
                    root_id = collector.flush(run_key=_snap.get("run_id") or None)
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_aftercare.py:463", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                _dump_final_answer(message or "", getattr(collector, "session_id", "") or "")
                tail_service._intake_accountability(collector, message or "", root_id, _snap)
                # ★ 落库阶段到此为止（traces=flush / decisions+claims=intake）。
                #   先放行退出点，再跑增益层（C3P 实测 80~155s、案例依赖其 evidence）。
                if trace is not None:
                    try:
                        class _SnapAgent:               # run_finish 只读这四个字段
                            pass
                        _sa = _SnapAgent()
                        _sa._steps_taken = _snap["steps"]
                        _sa.tool_call_errors = _snap["err"]
                        _sa._qd_cards_active = _snap["cards_active"]
                        _sa._qd_cards_injected = _snap["cards_injected"]
                        trace.run_finish(_sa, message or "", status)
                    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                        _warn_once("qd_aftercare.py:479", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                # 0-2 度量骨架（fail-open：每 run 一行日更 JSONL，五指标由读数脚本聚合）
                try:
                    from .chain.metrics import capture_run_metrics
                    capture_run_metrics(getattr(trace, "run_id", "") or "",
                                       status, _snap.get("steps"),
                                       tokens=_snap.get("tokens") or 0,
                                       cached=_snap.get("cached") or 0,
                                       domain_mismatch=len(_snap.get("domain_mismatch") or []),
                                       session_domains=_snap.get("session_domains") or [])
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_aftercare.py:490", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                try:
                    _db_ev.set()
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_aftercare.py:494", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
                tail_service._c3p_pipeline(collector, message or "")
                tail_service._record_case(collector, message or "", status, root_id, _snap)
                return root_id
            finally:
                # 卡片运行态回收（P1-3）。`cards.runtime.begin_turn` 在每轮开始时按 run_id
                # 建三张表（_turn_usage / _calls / _seen），`end_turn` 是唯一的弹出点却
                # **从来没有任何调用方** ⇒ 每 run 泄漏三份记录，进程活得越久越大。
                # 放 finally：无论上面落库/追责/C3P 哪一步抛了，都要回收。
                # 用快照里的 run_id 而非 current_run_id()——本函数可能跑在线程池里，
                # ContextVar 不跨线程，在那里取恒为 None（详见 _snap 里 run_id 的注释）。
                try:
                    _rid = _snap.get("run_id") or ""
                    if _rid:
                        from .cards.runtime import get_runtime
                        get_runtime().end_turn(_rid)
                except Exception as _swallowed:  # noqa: BLE001 —— 回收失败绝不冒泡
                    _warn_once("qd_aftercare.py:end_turn", "【qd_aftercare.py】卡片运行态回收失败: %s: %s",
                               type(_swallowed).__name__, _swallowed)

        if not _TAIL_ASYNC_ON:
            tail_service._plan_lint(status)
            _collect()
            return

        def _job():
            try:
                tail_service._plan_lint(status)
                _collect()                     # flush → intake → run_finish → C3P → 案例
                logger.info("[tail] 收尾完成（后台）：status=%s", status)
            except Exception as e:              # 收尾是旁路：绝不冒泡
                logger.warning("[tail] 收尾异常(fail-open): %s: %s", type(e).__name__, e)

        self._host._tail_db_done = _db_ev
        self._host._pending_tail = _tail_executor(self._host).submit(_job)
        _register_inflight(self._host._tail_db_done, self._host._pending_tail)
        _register_pending_tail(self._host, self._host._pending_tail)
        logger.info("[tail] 收尾已转入后台（status=%s，QD_TAIL_ASYNC=0 可回退同步）", status)

    def wait_tail(self, timeout: Optional[float] = None) -> bool:
        """等本轮后台收尾完成（测试/脚本用）。返回 True=已完成或本就无任务。"""
        fut = getattr(self._host, "_pending_tail", None)
        if fut is None:
            return True
        try:
            fut.result(timeout=float(timeout if timeout is not None else _TAIL_WAIT_S))
            return True
        except Exception:
            return False

    def _c3p_pipeline(self, collector, answer: str) -> None:
        """C3P 接线（v5 P2，2026-10-13）：一次推理 → 证据向量（EV-1）+ 配对双跑。

        【为什么必须 fail-open】这是增益层，且会打一次 LLM —— 挂了绝不能让用户
        收不到答复。整段包 try/except，`QD_C3P_ENABLED=0` 可整体关闭。
        """
        self._host.last_c3p: dict = {}
        acc = getattr(self._host, "last_accountability", None) or {}
        try:
            from .chain import c3p
            self._host.last_c3p = c3p.run_for_decision(
                user_query=str(getattr(collector, "user_query", "") or ""),
                answer=answer,
                tracked=bool(acc.get("tracked")),
                decision_id=acc.get("decision_id"),
                claim_ids=list(acc.get("claim_ids") or []),
                claims=list(acc.get("claims") or []),
            )
        except Exception as e:
            logger.debug("[c3p] 流水线跳过(fail-open): %s: %s", type(e).__name__, e)

    def _record_case(self, collector, message: str, status: str,
                     root_id: Optional[int], snapshot: dict) -> None:
        """案例记忆写入侧（2026-10-10 接线）：run 收尾落一条案例（label=pending）。

        【为什么挂 _spawn_tail 收尾】这是唯一同时拿得到四样原料的位置：
        用户原话（collector.user_query，已剥掉 prefetch 注入块）、工具链
        （collector.plan_digest()）、最终答复/置信度、以及成本（steps/tokens/耗时）。
        【为什么 label 恒为 pending】防错误自我复制：correct/incorrect 由 T+N 真值
        经 chain/store 的 backfill_by_root 延迟回填，入库时谁也不知道对错。
        【fail-open】案例记忆是增益层，任何异常只 debug 日志，不影响回复主链。
        """
        # 用户主动取消/探针中断不是模型决策失败，直接跳过案例写入与其前置检查。
        if status == _RunStatus.INTERRUPTED.value:
            return
        try:
            from .utils import case_memory
            if not case_memory.case_memory_enabled() or collector is None:
                return
            query = str(getattr(collector, "user_query", "") or "").strip()
            if not query:
                return
            root = getattr(collector, "_root", None)
            # 失败坑（只记客观事实，不写“怎么修”——注入侧也只给坑不给修复路径）
            failures: List[str] = []
            if status == "grounding_failed":
                failures.append("数字溯源未通过（结论含不可溯源数字）")
            if status in _ABNORMAL_RUN_STATUS:
                failures.append("run 未正常收尾（status=%s）" % status)
            errs = [str(e)[:80] for e in (getattr(self._host, "tool_call_errors", None) or [])
                    if e][:3]
            if errs:
                failures.append("工具调用错误：" + "；".join(errs))
            # 交付覆盖率失败标签（2026-12-11 闭环）：交付核对仍有未覆盖项
            # ⇒ 案例带「交付未覆盖」标签——案例记忆从此可按交付质量检索。
            # 【2026-12-31 F4】原按 `_qd_task_mode` 分「数据轮/方法论轮」豁免，
            #   该字段写点随 legacy `_run_inner` 删除后恒默认「数据」⇒ 门恒真，
            #   直接内联（行为不变）。
            try:
                _unc = [str(u) for u in
                        (getattr(self._host, "_qd_uncovered", None) or []) if str(u)]
                if _unc:
                    # E（2026-12-28）：交付清单总量改由问句抽取产出（旧 spec 已删）
                    # ⇒ 这里只能报"已知未覆盖项"，不再给 N/M 分母。
                    failures.append(
                        "交付未覆盖 %d 项：%s" % (len(_unc), "、".join(_unc[:3])))
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_aftercare.py:596", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            cost = {
                "steps": snapshot["steps"],
                "tokens": snapshot["tokens"],
                # 与 trace / accountability 共用提交时快照；禁止后台重读实时 model。
                "cached": snapshot["cached"],
                "latency_ms": int(getattr(root, "elapsed_ms", 0) or 0),
                "model": snapshot["model"],
                "status": str(status or ""),
            }
            # ★ evidence 来自紧邻的 `_c3p_pipeline`（缺的写侧在此补上）。
            #   没有它，EV-1 契约只有读侧，库里一条真证据都不会有。
            _ev = (getattr(self._host, "last_c3p", None) or {}).get("evidence")
            case_memory.record_case(
                task_summary=query,
                root_id=root_id,
                level="root",
                tags=case_memory.classify_case_tags(query, message),
                plan_digest=collector.plan_digest() if hasattr(collector, "plan_digest") else [],
                failure_modes=failures,
                cost=cost,
                confidence=getattr(root, "confidence", None),
                evidence=_ev if isinstance(_ev, dict) else None,
                # 闭合核对结果随案例入库——下一轮同类任务召回时能看到"上次漏了什么"。
                # （E 2026-12-28：task_spec 列保留（历史数据兼容），新案例不再写入规格）
                uncovered=list(getattr(self._host, "_qd_uncovered", None) or []),
            )
        except Exception as e:
            logger.debug("[case-memory] 案例落库跳过(fail-open): %s: %s",
                         type(e).__name__, e)

    def _intake_accountability(self, collector, answer: str,
                               root_id: Optional[int], snapshot: dict) -> None:
        """追责入库（旁路·v1.1）：闸门 → 抽 Claim → 落 decisions/claims。

        【为什么挂在这里】这是**唯一**同时拿得到三样东西的位置：用户原话
        （collector.user_query，已被剥掉 prefetch 注入块）、最终答复、以及
        `trace_root_id`（flush 返回的 qd_agent_traces.id）。

        【为什么必须 fail-open】追责是慢调旁路，绝不能因为它挂了让用户收不到回复：
        整段包 try/except，且 `QD_ACCOUNTABILITY=0` 可整体关闭。
        """
        if not getattr(self._host.config, "accountability", True):
            return
        self._host.last_accountability: dict = {}
        try:
            from .chain.intake import record_decision
            try:
                from datetime import date as _d
                from app.utils.trading_calendar import current_data_day as _cdd
                _exec_date = _d.fromisoformat(_cdd())
            except Exception:
                _exec_date = None
            _snap_ctx = None
            try:
                from .chain import evaluation_store as _evs
                if _evs.enabled():
                    _snap_ctx = _evs.latest_exposure_for_session(
                        str(getattr(collector, "session_id", "") or ""))
            except Exception as _e:
                logger.debug("[snapshot_context] 曝光上下文跳过: %s", _e)
            _pre = getattr(self._host, "_qd_delivery_acc", None)
            if isinstance(_pre, dict) and _pre.get("tracked") and _pre.get("decision_id"):
                # P0-5 阶段 1（2026-12-28）：交付时已零 LLM 确定性登记 ⇒ 只补成本与
                # 冻结快照，**不再抽 claim**（同一预测入库两次会让 T+N 回评与权重双计）。
                # 注意：这里不能 return——后面的 decision 回填与 skill 事件回填对本路径
                # 同样适用（2026-12-28 审核修正：早期 return 会让两条旁路被整段跳过）。
                from .chain.intake import finalize_decision
                self._host.last_accountability = finalize_decision(
                    acc=_pre, exec_date=_exec_date,
                    model=str(getattr(getattr(self._host.model, "config", None),
                                      "model_name", "") or ""),
                    total_tokens=int(snapshot["tokens"]),
                    latency_ms=int(getattr(getattr(collector, "_root", None),
                                           "elapsed_ms", 0) or 0),
                    snapshot_context=_snap_ctx)
            else:
                self._host.last_accountability = record_decision(
                    user_query=str(getattr(collector, "user_query", "") or ""),
                    answer=answer,
                    session_id=str(getattr(collector, "session_id", "") or ""),
                    trace_root_id=root_id,
                    run_id=str(getattr(getattr(self._host, "trace", None), "run_id", "") or ""),
                    model=str(getattr(getattr(self._host.model, "config", None), "model_name", "") or ""),
                    total_tokens=int(snapshot["tokens"]),
                    latency_ms=int(getattr(getattr(collector, "_root", None),
                                           "elapsed_ms", 0) or 0),
                    exec_date=_exec_date,
                    snapshot_context=_snap_ctx,
                    tool_probs=getattr(self._host, "_qd_pred_probs", None) or {},
                )
        except Exception as e:
            logger.debug("[accountability] 入库跳过(fail-open): %s: %s",
                         type(e).__name__, e)
        try:
            _dec = (self._host.last_accountability or {}).get("decision_id")
            if _dec:
                from .chain import evaluation_store as _evs
                if _evs.enabled():
                    _evs.backfill_decision_by_session(
                        session_id=str(getattr(collector, "session_id", "") or ""),
                        decision_id=int(_dec))
        except Exception as e:
            logger.debug("[eval-store] decision_id 回填跳过(fail-open): %s: %s",
                         type(e).__name__, e)

        # ★ 阶段4（影子）：技能选择事件回填 trace root + 执行状态。
        #   executed 判定 = 事件的注入技能出现在本次 trace 的 skill 节点集合
        #   （planner 真跑过；注入≠执行，§6.2）。全段 fail-soft：事件链是观测
        #   旁路，挂了不能影响追责主链，更不能影响用户回复。
        try:
            _ev = getattr(self._host, "_skill_event_id", None)
            if _ev:
                from .skill_state import skill_events
                _nodes = [str(getattr(n, "name", "") or "")
                          for n in (getattr(collector, "_skill_nodes", None) or [])]
                skill_events.mark_run_outcome(_ev, trace_root_id=root_id,
                                              skill_node_names=_nodes)
        except Exception as e:
            logger.debug("[skill-events] 执行状态回填跳过(fail-open): %s: %s",
                         type(e).__name__, e)

    # 轨迹采集（工具级，闭环②的写侧）
    def _trace_tool(self, action: dict, result, elapsed_ms: float, error: str = None) -> None:
        """工具调用落 qd_traces（闭环② DB 链，TraceCollector）。"""
        collector = getattr(self._host, "_collector", None)
        if collector is None:
            return
        # 技能归属：run_skill 分发时开一个 skill 节点，其 on_tool_call
        # 归入该节点（详见模块头 `_skill_dispatch_name`）。无论成败都收口（finally）。
        skill = _skill_dispatch_name(action)
        if skill:
            try:
                collector.begin_skill(skill)
            except Exception:
                skill = ""
        try:
            out = result.get("output") if isinstance(result, dict) else result
            err = error or (None if not isinstance(result, dict) or result.get("success", True)
                            else str(out)[:200])
            meta = result.get("metadata") if isinstance(result, dict) else None
            if action.get("tool") == "code_call" and isinstance(meta, dict):
                # 片段内每次函数工具调用仍单独进追责树；只读 manifest 引用，
                # 不把 observation/stdout 原文重新注入父 messages 或 trace 摘要。
                from .utils.jsonl_io import read_jsonl
                for row in read_jsonl(meta.get("call_manifest") or ""):
                    if not isinstance(row, dict):
                        continue
                    nested_out = {"ok": bool(row.get("ok")),
                                  "out_file": row.get("out_file")}
                    collector.on_tool_call(
                        str(row.get("tool") or ""), row.get("params") or {},
                        nested_out, float(row.get("elapsed_ms") or 0),
                        error=row.get("error"),
                        metadata={"code_call": True, "out_file": row.get("out_file")})
            collector.on_tool_call(action.get("tool", ""), action.get("params") or {},
                                   out, elapsed_ms, error=err, metadata=meta)
            if action.get("tool") == "code_call" and isinstance(meta, dict):
                self._host.trace.emit(
                    "code_call_result", success=bool(result.get("success")),
                    qd_run_id=str(meta.get("qd_run_id") or ""),
                    nested_calls=int(meta.get("nested_calls") or 0),
                    failed_nested_calls=int(meta.get("failed_nested_calls") or 0))
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("qd_aftercare.py:759", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
        finally:
            if skill:
                try:
                    collector.end_skill()
                except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                    _warn_once("qd_aftercare.py:765", "【qd_aftercare.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)


def _aftercare_on_tool_call(ctx: dict) -> None:
    """消费工具完成通知；轨迹是旁路，任何失败都不得改变工具调用结果。"""
    try:
        ctx["agent"]._aftercare._trace_tool(
            ctx.get("action") or {}, ctx.get("result"),
            float(ctx.get("elapsed_ms", 0.0) or 0.0), error=ctx.get("error"))
    except Exception as e:
        logger.debug("[trace] 工具事件记录跳过(fail-open): %s: %s", type(e).__name__, e)


def register_aftercare_hooks(runtime) -> None:
    """注册工具轨迹通知；同名替换保证多次构造 QDAgent 不重复落轨迹。"""
    runtime.register_native("aftercare", "on_tool_call", _aftercare_on_tool_call, priority=100)
