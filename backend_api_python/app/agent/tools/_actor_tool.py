# -*- coding: utf-8 -*-
"""actor —— 子 agent 委派工具（框架级元工具，2026-12-04）。

【为什么本地实现而不是透传 mimoagent 的 actor】mimoagent 的 actor 建的是
MimocodeAgent 子 agent，工具面是**预设自带的**（bash/read/grep/glob…），
**不继承**父 agent 的工具面——派"分析金徽酒的 K 线结构"进去只会收到
"没有这个工具"。QD 本地实现建的是 **QDAgent 子 agent**：经 ToolFaceMixin
重建同样工具面，金融工具照常可用。

【契约】与 mimoagent actor 同构语义（派子任务、阻塞、inline 返回结论），
参数平铺（比 operation 嵌套对象少一层 wrapper）：

    actor_run(subagent_type="explore", description="...", prompt="自包含子任务", _context=...)

子 agent 上下文独立（不看父对话、不看父推理）⇒ prompt 必须自包含：
子任务目标 + 需要的数据口径 + 期望输出形状。

【边界】
  · 子 agent 步数封顶（默认 12）防失控；继承父的模型与 env；
  · 子 agent 不再嵌套派 actor（actor_depth 标志置 1，父=0）；
  · 子任务异常 ⇒ 返回错误文本，不炸父循环（工具失败→观察值约定）。
"""
from __future__ import annotations

import importlib

from typing import Any, Optional

from ..log import logger   # 本文件在 tools/ 直下（两点=app.agent.log；
# 抄 finance 子包的三点写法会解析成 app.log——不存在，2026-12-04 实测注册失败）

# 子 agent 步数上限：聚焦子任务 12 步足够（取数+判断+结论），封顶防失控
_CHILD_STEP_CAP = 12


def _build_child_config(parent_cfg):
    """子 agent config：深拷父（工具面/口径全继承），只加步数/工具预算封顶。

    2026-12-05 用户拍板：流程以简洁为准，不特意限制子代理工具面；只留防失控的
    数字边界（12 步 / 20 次工具）。纯函数（可单测）：不读 agent、不碰 IO。
    """
    import copy

    from ..qd_config import QDAgentConfig
    cfg = copy.deepcopy(parent_cfg or QDAgentConfig())
    cfg.step_limit = _CHILD_STEP_CAP
    cfg.run_step_cap = _CHILD_STEP_CAP + 2      # 步数封顶 + 收口余量
    try:
        cfg.run_tool_call_budget = 20
    except Exception:
        pass
    return cfg


def actor_run(subagent_type: str = "explore",
             description: str = "",
             prompt: str = "",
             _context: Optional[dict] = None) -> dict:
    """把一个自包含的子任务派给子 agent（全新上下文），阻塞等它返回结论。

    Args:
        subagent_type: 子任务类型 —— explore（只读取证，只给结论）/
            general（完整能力，可写文件，但本框架只做只读取证场景）；
        description: 3~5 词的子任务摘要；
        prompt: **自包含**的子任务全文（不看父对话；目标+数据口径+输出形状）；
        _context: 执行上下文（适配器注入；模型不可见不可传）。

    Returns:
        dict: {"success": bool, "partial": bool, "errors": [{"tool","message"}],
               "answer": 子 agent 结论, "steps": 子步数, "exit_status": 状态}。
        success=False ⇒ 子代理中断（超时/异常）；partial=True ⇒ 部分工具失败但给出
        结论——换替代工具/修代码/上报由**主 agent**决策（子代理只执行）。

    何时委派（框架通用，领域无关）：可分离的多维子任务——逐票/逐板块取数、
    与当前线路并行的取证、会污染父上下文的批量读取（子 agent 吃中间产物，
    父只收结论）。紧耦合的工作留在自己循环里（子 agent 看不到你的对话）。
    """
    agent = (_context or {}).get("agent")
    if agent is None:
        return {"error": "actor 缺执行上下文（无当前 agent）", "retriable": False}
    # 禁嵌套：子 agent 自己不能再派 actor（actor_depth 标记在子构造时置位）
    if getattr(agent, "_qd_is_child_actor", False):
        return {"error": "子 agent 不能再嵌套派 actor（actor_depth=1）",
                "retriable": False}
    if str(subagent_type) not in ("explore", "general"):
        return {"error": f"未知 subagent_type: {subagent_type}（explore/general）",
                "retriable": False}
    if not str(prompt or "").strip():
        return {"error": "子任务 prompt 为空（必须自包含：目标+数据口径+输出形状）",
                "retriable": False}

    import threading

    # 子 config：纯执行者（2026-12-05 用户拍板）——工具集只 bash/read（无 edit/
    # write ⇒ 子代理无法改代码/文件）、无领域工具/无 search/不跑预选；步数封顶。
    try:
        child_cfg = _build_child_config(getattr(agent, "config", None))
    except Exception as e:
        return {"error": f"子 config 构造失败: {type(e).__name__}: {e}",
                "retriable": False}

    # 子 agent 生命周期隔离（2026-12-04 核对多轮循环核出的三个缺陷）：
    # ① hooks ContextVar 串流：子 agent 与父在同一执行流，`_hooks_now()` 会拿到
    #    **父的 session 钩子**——子任务事件推给父的 SSE 流、active_agent 被覆盖。
    #    修：子 run 前后 save/reset session 绑定（Token API），子 agent 无钩子、
    #    事件不串；父恢复原绑定继续。
    # ② 案例库污染：子 run 的 aftercare 会把子任务 prompt 当 user_query 入库。
    #    修：子 run 期间 env 关 CASE_MEMORY_ENABLED（save/restore 安全）。
    #    决策树入库无独立开关——已知副作用：子任务建一条 root；检索按任务文本相似度
    #    匹配、子任务文本不命中真实用户问题 ⇒ 影响低，如实记录不修。
    # ③ 中断语义：修①后父探针只在父的 step 边界生效——子阻塞期间用户点停止 ⇒
    #    子 run 抛错被本函数 except 捕获（父继续）⇒ 父下一步 step 开头探针命中终止。
    #    停止最终生效，语义可接受。
    import os

    from .. import qd_hooks

    # ── 墙钟超时（2026-12-05 实测病灶）──────────────────────────────────
    # actor 是阻塞调用：子代理在慢上下文/工具螺旋里可拖很久——实测「全市场筛选」
    # 子任务 search_stocks 取数失败后转入 grep 读源码螺旋，15 分钟+未收敛、父循环
    # 干等（用户视角"没有任何反应"）。子代理自身 12 步封顶在 91k 慢上下文下太晚
    # ⇒ 父侧 join(timeout) 到点放弃等待：子线程 daemon 后台自停（其步数封顶/
    # LLM 超时仍是最终背停），父立刻收到错误继续自己的循环。QD_ACTOR_TIMEOUT 可调。
    try:
        _actor_timeout = float(os.getenv("QD_ACTOR_TIMEOUT") or 180)
    except ValueError:
        _actor_timeout = 180.0

    _box: dict = {}

    def _run_child() -> None:
        # ContextVar/ env 隔离必须在**子线程内**做（ContextVar 按上下文隔离，
        # 主线程 set、子线程 reset 是跨上下文错配）。
        _token = qd_hooks._RUN_SESSION.set(None)
        _saved_case_env = os.environ.get("CASE_MEMORY_ENABLED")
        os.environ["CASE_MEMORY_ENABLED"] = "0"
        try:
            # 延迟导入：qd_agent ← tools 有环，actor 被调用时才解析
            qd_agent_mod = importlib.import_module("app.agent.qd_agent")
            child = qd_agent_mod.QDAgent(
                model=getattr(agent, "model", None),
                env=getattr(agent, "env", None),
                config=child_cfg,      # ← 实例透传（P0-1 修复：12 步封顶真正生效；
                #                         上游只接受 config_class，故 QDAgent 侧构造后覆盖）
            )
            # 子代理墙钟自停（2026-12-05 P0-2 补全）：父 join 超时后本线程是
            # daemon 且无 hooks，子 agent 每次工具调用前自检本 deadline，到点
            # 抛 _ProbeInterrupt 软停——否则会在服务进程里继续烧。
            import time as _time
            child._qd_deadline = _time.time() + _actor_timeout
            child._qd_is_child_actor = True   # 禁嵌套：子 agent 不能再派 actor
            _status, _answer = child.run(str(prompt))
            _box["status"] = str(_status or "")
            _box["answer"] = str(_answer or "")
            _box["steps"] = int(getattr(child, "_steps_taken", 0) or 0)
            # 失败工具清单（子代理的熔断记录）：传给主 agent 判"带错完成/中断"。
            _box["banned"] = dict(getattr(child, "_qd_banned_tools", {}) or {})
        except BaseException as e:   # noqa: BLE001 —— 子任务异常 ⇒ 错误文本，不炸父
            _box["error"] = f"{type(e).__name__}: {e}"
        finally:
            qd_hooks._RUN_SESSION.reset(_token)
            if _saved_case_env is None:
                os.environ.pop("CASE_MEMORY_ENABLED", None)
            else:
                os.environ["CASE_MEMORY_ENABLED"] = _saved_case_env

    th = threading.Thread(target=_run_child, daemon=True, name="qd-actor-child")
    th.start()
    th.join(_actor_timeout)
    if th.is_alive():
        return {
            "success": False, "partial": False, "errors": [],
            "error": (f"子代理超过 {int(_actor_timeout)}s 未返回"
                      f"（已放弃等待；子线程后台自停）"),
            "retriable": True, "timeout": True,
        }
    if _box.get("error"):
        logger.warning("[actor] 子任务失败(%s): %s", description or "?", _box["error"])
        return {"success": False, "partial": False, "errors": [],
                "error": _box["error"], "retriable": True}
    # 结构化结果（P0-1 极简版，2026-12-05）：主 agent 据此判"带错完成/带错中断"——
    # partial=True ⇒ 部分工具失败但子代理给出了结论（可换替代工具或如实上报）；
    # success=False ⇒ 中断（修代码/换源/上报，全在主 agent 决策）。
    _errors = [{"tool": str(k), "message": str(v)[:200]}
               for k, v in (_box.get("banned") or {}).items()]
    return {
        "success": True,
        "partial": bool(_errors),
        "errors": _errors,
        "answer": _box.get("answer", ""),
        "steps": _box.get("steps", 0),
        "exit_status": _box.get("status", ""),
    }
