# -*- coding: utf-8 -*-
"""QDAgentConfig —— mimo 原版 MimocodeAgentConfig 之上只加增强项。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。本模块是**纯配置**：模块级只依赖
mimo config 与 os.getenv —— 这样配置能被单独测试。唯一例外是
`_default_tool_specs()`：它在**构造期**（不是 import 期）调 `tools._discovery`
取注册面（"扫描即注册"，见该函数 docstring），本文件不再点名任何工具/领域名。

【每个 env 旋钮为什么存在】都在对应字段的注释里（多数记着一次实测事故）。
改动前请先读注释，尤其是这几条踩过坑的：
  · `max_observation_length` —— **固定 0（关闭）**。观测层 observe() 落地后是全系统
    唯一裁切点（工具如实返回全量 → observe() 落盘 + 开窗 ≤ QD_OBS_MAX_BYTES），
    框架层再叠字符截断 = 双重截断 + 说谎 footer，故必须让路（规格 §4.4）。
  · `compaction_context_window` —— mimo 默认 1_000_000，而我们的窗口是十万级
    ⇒ 压缩提示永远不会出现。且**不能**拿 OPENAI_MAX_TOKENS 当窗口（量纲不同）。
  · `run_step_cap` —— 光有 step_limit 不够。原同段还有 run_token_budget，但
    2026-12-04 用户裁定删除单 run token 熔断线（多阶段大任务在真实阈值处被掐成
    半成品），该字段随之移除；token 只保留观测记账。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .runtime.antihack import QDAntiHackConfig
from .kernel.agent import MimocodeAgentConfig
from .kernel.tools import MIMOCODE_CORE_TOOL_NAMES
# env 解析单一源（2026-12-18 C7 收口）：本模块只做语义包装（min_value=None），
# 解析实现不在这里复制第二份。
from .utils.env_helpers import _env_int as _env_int_src, _env_float as _env_float_src

logger = logging.getLogger(__name__)


# T7 快速接入/断开：统一读口（； 接线 + fail-loud）
# 【设计口径】方案 §8.3 要的是"接入=加一行、断开=置位"的三态开关：
#   resident（常驻）/ deferred（注册但延迟暴露）/ disabled（不注册）。
# 【落地取舍】**不新建平行体系** —— 本项目各域早已各有关闭/延迟开关
#   （provider：不注册 / 工具：on_demand_tools /
#    技能：skills_adapter 的 env）。故此处只做**统一读口**：
#     `QD_TOOL_CONNECT` 一份覆盖表（`name=state`，用 ; 或 , 分隔）；
#     未覆盖的项由既有 env 派生（默认口径与现状一致）；
#     只回答"某单位处于什么状态"，不接管注册/执行（避免双写风险）。
# （G1 接线）读口自此被 `qd_tool_face._partition_tools` 消费
#   （经 `tool_connect_overrides()`）：改 `QD_TOOL_CONNECT` 下一 run 生效。
#   此前零调用方 ⇒ 开关是哑炮（审计报告 G1）。
# （G4 fail-loud）非法 state 值（拼错如 defered/disable）不再静默
#   兜底成 resident——那正是"禁止兜底"红线要修的行为：ERROR 日志（每条目一次）
#   + 登记进 `tool_connect_invalid()` 供 tool_face 快照审计，该条被忽略。
#   不 raise：这是请求级运行时读取，raise 会把配置笔误升级成 500；
#   "留痕可观测"即是修（与 grounding/T2 那轮 None 不回落 0 同一条纪律）。
_TOOL_CONNECT_STATES = ("resident", "deferred", "disabled")

# 非法 state 登记表（进程级，逐条一次）：供 tool_face_snapshot 的 connect_invalid
_TOOL_CONNECT_INVALID: set = set()


def _tool_connect_defaults() -> "list":
    """本文件 `on_demand_tools` 的代码默认值（读口与分层共用，避免两处漂移）。

    ★ `os.getenv(...) or 默认` 语义：env 未设**或为空串**都回落代码默认
    （9 个）。旧读口曾用 None-vs-"" 双语义（空串 ⇒ 空集），与
    `QDAgentConfig.default_factory`（走本函数）口径不一致 ⇒ 读口说 resident、
    真实分层是 deferred（2026-10-17 锤实的第二处漂移，随接线一并消灭）。

    【F11 加 bash（2026-10-17，E2/R2）】实测 `bash` 单工具 schema **4,280 字符
    = 核心面（11,281）的 38%**，而现场 trace 全程未调用 ⇒ 按「提智不降智、总
    token 越小越好」降级为按需。不是删能力：仍注册、仍可点名激活 / `search_tools`
    发现 / execute_action 直调 fail-open（三入口可见性 T1 已补），只是不再每步白挂。
    """
    # ★ 2026-12-21 code_call 不进本名单：它已移到 tools/ 根目录（= common 公共域，
#   任何时候都加载的工具层），常驻是名实相符。此前那次"越界"的根因不是它常驻，
#   而是文件在 tools/code/ 子目录（= code 领域）却声明 domain="common" ——
#   等于让领域工具占 common 的全域名额。修正方式是移文件，不是降级。
    return [w.strip() for w in
            (os.getenv("QD_ON_DEMAND_TOOLS")
             or "run_skill,task,edit,read,write,glob,grep,bash,actor").split(",") if w.strip()]


def _flag_tool_connect_invalid(item: str) -> None:
    """登记并 ERROR 报警一条非法 `QD_TOOL_CONNECT` 条目（每条目一次）。"""
    if item in _TOOL_CONNECT_INVALID:
        return
    _TOOL_CONNECT_INVALID.add(item)
    logger.error(
        "[tool_connect] 非法 state 值已忽略：%r（合法值 %s）——"
        "该条不生效，请修 env；本条已登记进 tool_face 快照 connect_invalid",
        item, "/".join(_TOOL_CONNECT_STATES))


def tool_connect_overrides() -> Dict[str, str]:
    """解析 `QD_TOOL_CONNECT` 覆盖表 ⇒ {name/group: state}（非法条忽略+fail-loud）。

    ★ 解析器唯一事实源：`tool_connect()` 读口与 `qd_tool_face` 分层共用，
    避免"读口一套解析、消费方另一套"的第三处漂移。组级条目（quote/coding/…）
    原样返回，由消费方按成员展开（`plan/tool_groups.expand_overrides`）。
    """
    out: Dict[str, str] = {}
    raw = (os.getenv("QD_TOOL_CONNECT") or "").strip()
    if not raw:
        return out
    for item in raw.replace(",", ";").split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        key, val = k.strip().lower(), v.strip().lower()
        if not key:
            continue
        if val not in _TOOL_CONNECT_STATES:
            _flag_tool_connect_invalid(f"{key}={val}")
            continue
        out[key] = val
    return out


def tool_connect_invalid() -> tuple:
    """进程内已登记的全部非法 `QD_TOOL_CONNECT` 条目（供快照/审计）。"""
    return tuple(sorted(_TOOL_CONNECT_INVALID))


def tool_connect(name: str) -> str:
    """查某工具/域/技能单位的暴露状态（env-only 读口，回答"默认配置下"）。

    `QD_TOOL_CONNECT="coding=deferred;edit=disabled"` 可覆盖（也接受逗号分隔；
    大小写/空格容差）。未覆盖时按既有开关派生，保证**默认行为与改造前逐位一致**：
      · 在 `QD_ON_DEMAND_TOOLS` 名单里 ⇒ deferred
      · 其余 ⇒ resident
    ★ 与 live 面的关系：真实分层（`_partition_tools`）以 **config.on_demand_tools
    为基座**、本覆盖表赢之；本函数是无 config 时的回答者（测试/探针/smoke 用）。
    显式 config 覆盖（如 on_demand_tools=[]）在 live 面优先——这是刻意优先级：
    显式配置 > env 默认。
    """
    key = str(name or "").strip().lower()
    if not key:
        return "resident"
    ov = tool_connect_overrides()
    if key in ov:
        return ov[key]
    if key in set(_tool_connect_defaults()):
        return "deferred"
    return "resident"

def _load_system_template() -> str:
    """精简 Agent 行为基座 + 金融域覆盖层（后置，指令晚者优先）。

    2026-10-11 token 瘦身：原先直接复用 mimoagent 的 `_CORE_PROMPT`
    （mimocode_core.txt，9948 字符 ≈ 4960 tokens/轮），其大半是"写代码/重构/
    开 dev server"等**软件工程指令**，与 A 股研究助手无关，却是每轮必发的固定死重。
    改用本项目自有精简基座 `prompts/qd_core_base.txt`（≈900 字符），只保留真正
    影响工具循环的行为（上下文有限/注入防御/原生工具清单/优先专用工具/
    工具结果当数据/{{cwd}}）；金融纪律仍由 qd_system.txt 后置覆盖。
    """
    here = Path(__file__).resolve().parent / "prompts"
    base = (here / "qd_core_base.txt").read_text(encoding="utf-8").strip()
    layer = (here / "qd_system.txt").read_text(encoding="utf-8").strip()
    # Phase A：active 的 prompt 类能力卡（self_check）在 system 末尾追加。
    # 惰性导入，避免 qd_config ↔ cards 循环；失败 fail-open 保持旧 prompt。
    try:
        from .cards.runtime import load_cards
        card_prompt = load_cards().prompt_text()
        if card_prompt:
            layer = layer + "\n\n---\n\n" + card_prompt
    except Exception:
        pass
    return base + "\n\n---\n\n" + layer


def _card_ctx_budget() -> int:
    """单轮 inject_context 总 token 预算（Phase A 默认 4000）。"""
    return _safe_env_int("QD_CARD_CTX_BUDGET", 4000)


def _card_calls_budget() -> int:
    """单轮能力卡 LLM 调用总预算（review/voi 等；Phase A 默认 4）。"""
    return _safe_env_int("QD_CARD_CALLS_BUDGET", 4)


# 压缩摘要金融化定制（提智点 D）：compact 默认摘要偏通用，金融细节易丢。
# 要求摘要必保：数字+来源、标的代码、已有结论、未完事项、用户偏好。
# P2-8（2026-12-15）：**finance 域居住点**——(1)(2)(7) 的"数字/股票代码/标的"必保
# 字段是 A 股判据；pack 化后 pack 声明 compact_keep（方案 P2-8），框架默认只保
# 通用字段（数字+来源/结论/未完事项/用户偏好）。现状内容一字不动（行为冻结）。
_QD_COMPACT_NOTES = (
    "Compressed summary must preserve, in Chinese where natural: "
    "(1) every number cited so far with its source tool name; "
    "(2) stock/board codes and names discussed; "
    "(3) conclusions already established and their evidence; "
    "(4) open threads / pending checks; (5) user preferences stated; "
    "(6) any 【历史相似案例——仅作参考，不要照搬结构】 or [参考资料] injection blocks "
    "present in the conversation, verbatim and in full — never truncate or "
    "paraphrase them. "
    "(7) an explicit inventory of data already fetched this run — tool name, "
    "target codes, parameters and where the result lives (summary field or "
    "on-disk path). Never re-fetch anything on this inventory: read the saved "
    "result or its summary instead. "
    "Drop tool boilerplate, retries and failed attempts first."
)
# 第 (6) 条为什么必须写
#   mimo 的压缩 rebuild 是 `[system…, boundary, anchor, summary]`：
#   anchor（surgery.py:47-65）把**首轮 user 消息**原样包进 <original_user_issue>，
#   而 qd_service.py:447 的金例/资料注入块正是拼在首轮 user 里的
#   ⇒ **注入块由 anchor 保护，理论上不会丢**。
#   但 summary 是**模型自己写的**：若摘要指令没点名这些块，模型可能
#   ① 在摘要里误以为已涵盖而省略；② 后续轮次模型看不到完整块时无从察觉。
#   本条是**纵深防御**：让摘要侧也明确不许吞掉它们。
#   ⚠️ 块名必须是上面那两个**真实前缀** —— -实施计划 C3 原文写的 `[参考案例]`
#      是笔误（实际金例前缀是全角的「【历史相似案例——仅作参考，不要照搬结构】」）。
#      指纹一旦漂移，tests/test_v5_compaction_guard.py 会当场红。


# 工具分层口径
# 必注入层 = mimo 原生工具 + tools/ 顶层（domain=common，含 web_search）。
# 其余子域（finance / knowledge / code …）= 按需层，默认**不下发 schema**。
# 依据：全量 73 个工具 schema ≈ 12.8k tokens，而 mimo 每轮请求整包下发
# （DefaultAgent.get_model_query_kwargs 返回 registry 全量定义）⇒ 多轮即 token 爆炸。
# ★ 2026-12-22 去元工具域：原 ("common", "meta") 的 meta 已并入 common
#   （web_search 变根目录普通工具），不再有第二类"必注入域"。
CORE_TOOL_DOMAINS = ("common",)


def _default_tool_specs() -> List[dict]:
    """默认注册面 = 内核核心 + `tools/` 扫描到的全部 BaseTool + compact/actor。

    【为什么不再点名具体工具/领域（2026-12-22）】旧版由本文件持有
    `QD_CODE_TOOL_NAMES` / `QD_COMMON_TOOL_NAMES` 两个名单，等于在主框架里写死
    "编码域有哪些工具、公共域有哪些工具"：新增一个领域目录就得回来改这里，与
    该域自己的 `tools/<域>/` 拔插点脱钩（违反 docs/约束.md 第 2 条）。现改为
    **扫描即注册**：名字来自 `discover_all_tool_classes()`（目录即域，域由类的
    `.domain` 携带）⇒ 本函数零工具名、零域名，新增/删除工具文件即时生效。

    【为什么不放到装配层（qd_tool_face）】装配层 append 会连**显式覆盖**一起
    覆盖：actor 子代理用 `tools=[]` 关闭 BaseTool 面（只挂 `operation.tools`
    白名单里的函数工具），若在装配层补注册，bash/write 会绕过白名单回到子代理
    手里。默认策略只能落在 default_factory（显式传参即不生效）。

    【只改注册面，不改可见面】域工具注册后仍由 `qd_tool_face._partition_tools`
    按 `.domain` 分到按需层，不每轮下发 schema（token 口径不变）。
    """
    from .tools._discovery import discover_all_tool_classes
    return [{"tool": n} for n in (*MIMOCODE_CORE_TOOL_NAMES,
                                  *discover_all_tool_classes())] + [
        {"tool": "compact"}, {"tool": "actor"}]


# 瞬态控制消息（跨轮防泄漏口径）
# 【实测事故·002866】会话内上一轮「现在买什么股?」烧穿 per-run token 预算
# （run_token:202346/200000），`qd_budgeting._account_budget` 抛
# `LimitsExceeded(budget_wrapup_hint(...))`；mimo `BaseAgent.run` 捕获后
# `add_message('user', str(e))` 并返回 `('LimitsExceeded', str(e))`。于是这条
# **控制指令**（"已停止继续探索…不要再展开新的取数"）同时留在：
#   ① 会话复用同一 QDAgent 的 `self.messages`（role=user，永久污染下一轮）；
#   ② `qd_service._run_sync` 把返回文本当 assistant 落进记忆库。
# 下一轮「分析002866」（预选已正确点名 get_realtime_quote 等 10 个工具）被这条
# 旧指令带偏 ⇒ **零工具调用**、直接把全部字段写成「未获取」
# （trace: status=Idle, steps=1, children=0）。
# 本表是这几类**系统生成、非用户输入**的控制语的唯一指纹口径，供两处消费：
#   `qd_agent._run_inner` 开轮前从 `self.messages` 清除（防跨轮泄漏）；
#   `qd_service._should_store_assistant` 跳过 assistant 记忆写入（防入库污染）。
# ⚠ 只认**固定前缀/整体**：宁可漏判（当普通文本）也不误判用户问题（会静默丢输入）。
# 计划回流「按此执行」角色切换（P1-b）：单独成常量，注入点引用常量而不是裸字符串——
# 表与调用点共用同一个对象，改名只改一处（避免 P1-b 那种"表登记了、调用点又写一遍"）。
M_PLAN_EXEC = "（按计划执行）"

TRANSIENT_CONTROL_MARKERS = (
    "（本轮已触及成本上限：",       # utils/budget.budget_wrapup_hint（成本熔断）
    "（本轮达到步数上限被截断",     # qd_agent._run_inner 步数耗尽兜底文案
    "（模型未返回文字内容",         # qd_agent._run_inner 空回复兜底文案
    "（交付核对）",                 # qd_agent.step() 结构化闭合核对续跑 prompt
    "（工具连败提示）",             # qd_agent.execute_action 同工具连续失败提示
    "请用文字直接给出本轮结论",     # qd_agent._run_inner 空回复轻推 prompt
    "【数字溯源拦截】",             # qd_agent._run_inner 溯源重写 prompt
    "【结论合规拦截】",             # qd_grounding._run_grounding_gate 合规重写 prompt
    "Empty assistant response",     # mimo BaseAgent.query 空响应字面量
    # H13 修复（2026-12-17 审计·002866 同类污染复发面）：本会话新增的系统注入
    # 前缀全部登记——此前逐轮累积外来前缀（跨轮残留污染同类复发）。
    "【工作记忆注入】",           # qd_agent._run_inner pre_plan ledger 工作记忆
    "【工作记忆（压缩保全）】",   # qd_budgeting on_compact ledger 压缩保全
    "【近期教训（跨 run 统计",  # cards/memory_loop 教训注入
    "【fewshot·骨架",           # cards/fewshot 案例骨架注入（2026-12-17 复核：此前漏登记 ⇒ 跨请求累积）
    "（bash 螺旋断路）",         # breakers/bash_spiral 断路引导（全角括号与产出一致）
    "（步数将尽）",             # anti_pattern step_wrapup / breaker 步数将尽
    "（日期溯源核对）",         # _future_mmdd 纠偏注入
    "【技能·本轮】",           # qd_agent 技能本轮注入（两类变体均已登记）
    "【技能·本轮·大规划分节披露】",  # 同上：大规划分节披露变体
    "（技能·本轮）",           # 同上：全角括号变体（qd_agent 实测）
    # P1-b（2026-12-19）计划回流：计划正文以 assistant 身份注入（前缀同上「（技能·本轮）」），
    # 紧跟的角色切换 user 消息用独立前缀——否则这条 user 消息**不在瞬态表里**，
    # 下一轮会以"现在按上面的计划执行"面目残留在历史里污染新任务。
    M_PLAN_EXEC,              # qd_agent 计划回流"按此执行"user 消息
    # D2：以下为实际会进入 user/assistant 历史、下一轮前必须撤回的控制消息。
    # tool 角色的阻断输出属于本轮证据，不在该登记表中。
    "（参数熔断）",             # breakers/format_error 首偏/二偏纠正
    "（参数可修正）",           # breakers/tool_fail 可修正参数错误
    "（换参螺旋断路）",         # breakers/swap_spiral
    "（技能调用语句核对）",     # breakers/skill_deviation
    "（可行动失败）",           # cards/actionable_error（启用时）
    "【路由·已知形状】",       # cards/route（启用时）
    "【A股口径（先声明再比较）】",  # cards/caliber（启用时）
    "【反模式·本轮】",         # cards/anti_pattern 统一 advise 前缀
    "（续跑第",                # qd_agent.run 回炉任务（含禁用/改路指令）
    "【内核工具调用纠正】",     # kernel/loop NonTerminatingException
    "【内核工具调用终止】",     # kernel/loop TerminatingException
)

# 运行时自动登记的前缀（`control_message` 发现未静态登记时追加）。
# 语义：**自愈优先于报错**——先保证这条控制消息下一轮一定被清掉（不污染），
# 再把"你忘了补表"留痕出来；`app/agent/tests/test_control_message.py` 断言本表为空。
_EXTRA_CONTROL_MARKERS: list = []


def is_transient_control(text: Any) -> bool:
    """一段文本是否是**内部瞬态控制消息**（不得跨轮/入库）。

    只看开头是否命中 `TRANSIENT_CONTROL_MARKERS`（+ 运行时自动登记的 extras）——
    这几个文案全部由系统生成，不会以它们开头出现在真实用户提问或正常答复里。
    """
    s = str(text or "").strip()
    if not s:
        return False
    if s.startswith(TRANSIENT_CONTROL_MARKERS):
        return True
    return bool(_EXTRA_CONTROL_MARKERS) and s.startswith(tuple(_EXTRA_CONTROL_MARKERS))


def control_message(marker: str, body: str = "") -> str:
    """系统注入**瞬态控制消息**的唯一拼接入口（2026-12-19）。

    为什么需要：瞬态表是**字符串契约**——注入点写了新前缀却忘记登记，就变成跨轮污染
    （H13 已复发一次：「（技能·本轮）」漏登记，下一轮把"已停止探索"当成本轮约束）。
    本函数把"忘记"从**静默**变成**自愈 + 留痕**：

      · 前缀已在 `TRANSIENT_CONTROL_MARKERS` ⇒ 原样拼接，零副作用；
      · 未登记 ⇒ 自动并入 `_EXTRA_CONTROL_MARKERS`（`is_transient_control` **立即可见**，
        该消息下一轮必被清掉，污染在结构上不可能发生），并 warning 提示补静态表；
      · `app/agent/tests/test_control_message.py` 断言 extras 为空 ⇒ 自动登记不会长期漂着。

    ⚠ 内核（`kernel/`）不得 import 本模块（领域无关约束）：内核的两条注入前缀
      （`【内核工具调用纠正】` / `【内核工具调用终止】`）仍由本静态表登记，不要反向接线。

    Args:
        marker: 固定前缀（全角括号 / 方头括号开头，写法与静态表一致）。
        body: 前缀之后的正文；空串表示整条消息就是前缀。

    Returns:
        marker + body。
    """
    m = str(marker or "")
    if not m:
        raise ValueError("control_message: marker 不能为空")
    if not is_transient_control(m):
        _EXTRA_CONTROL_MARKERS.append(m)
        logger.warning("[控制消息] 瞬态前缀未静态登记，已运行时登记（请补 qd_config 表）: %r", m)
    return m + str(body or "")


# 成本熔断软收尾提示的固定前缀（= TRANSIENT_CONTROL_MARKERS 首项）。
# 单独一个口径供 `qd_agent._run_inner` 判定"本轮是超预算被中断"——
# 命中它就必须走一次纯文字收尾（把已取数据变成部分结论），不能原样透传。
_BUDGET_WRAPUP_PREFIX = TRANSIENT_CONTROL_MARKERS[0]


def is_budget_wrapup(text: Any) -> bool:
    """该文本是否是**成本熔断软收尾提示**（`utils/budget.budget_wrapup_hint`）。

    与 `is_transient_control` 的区别：后者是一大类瞬态控制消息的总闸（用于清污染），
    本函数只认"超预算熔断"这一种，因为它触发的是**另一条处理路径**（冻结预算 +
    禁用工具的纯文字收尾），而不是简单丢弃。
    """
    return str(text or "").strip().startswith(_BUDGET_WRAPUP_PREFIX)


def _safe_env_int(key: str, default: int) -> int:
    """【fail-safe】env 整数解析 —— 实现**委托** `utils.env_helpers._env_int`
    单一源（C7 口径，2026-12-18 收口；本模块不再持有第二份解析实现）。

    min_value=None 保本源历史语义：接受任意整数（含 0/负，`QD_STEP_LIMIT=0`
    这类"关闭"值不得被回落）；非法/空 ⇒ 回落默认，不抛错。
    """
    return _env_int_src(key, default, min_value=None, log=True)


def _safe_env_float(key: str, default: float) -> float:
    """env 浮点解析（fail-safe）—— 同 `_safe_env_int`，委托单一源。

    min_value=None：接受任意浮点（含 0/负），语义保真。
    """
    return _env_float_src(key, default, min_value=None, log=True)


def compute_run_step_cap(step_limit: int, grace: int, explicit: int = 0) -> int:
    """累计步数上限推导（纯函数，单测友好）。

    规则（2026-12-04 修正）：显式 QD_RUN_STEP_CAP > 0 优先；否则仅当
    step_limit > 0 时取 step_limit + grace；step_limit 也为 0 ⇒ 返回 0
    （不限制）。旧实现无条件 `max(1, step_limit) + grace`，在默认
    step_limit=0 时会凑出一个人造的 3 步上限——那是隐患，不是设计。
    """
    if explicit and int(explicit) > 0:
        return int(explicit)
    sl = max(0, int(step_limit or 0))
    if sl <= 0:
        return 0
    return sl + max(0, int(grace or 0))


def _context_window() -> int:
    """模型上下文窗口（token）——compaction 与 wrap_up 的**唯一**口径。

    取值优先级：`QD_CONTEXT_WINDOW` > `QD_COMPACT_WINDOW`（旧名兼容）> 65536。

    【为什么 OPENAI_MAX_TOKENS 不能当真值】
    它在 `app/agent/agent.py:44` 是被当 **max_tokens（单次输出上限）** 消费的，
    与输入窗口是两个量纲。实测反证：6 步的选股任务单轮 input 已到约 45k 仍请求
    成功 ⇒ 真实输入窗口必然 > 45k；若窗口真是 32k，那次请求早就 400 了。

    ⚠ 想按 32768 做严格保护，显式设 `QD_CONTEXT_WINDOW=32768` 即可；
      但请先确认模型真实窗口，否则阈值过低会导致**频繁无谓压缩**（丢上下文）。
    """
    for key in ("QD_CONTEXT_WINDOW", "QD_COMPACT_WINDOW"):
        raw = (os.getenv(key) or "").strip()
        if raw:
            try:
                return max(4096, int(raw))
            except ValueError:
                logger.warning("[ctx] %s 非整数，忽略: %r", key, raw)
    # ★ 兜底**不再**取 OPENAI_MAX_TOKENS：两者量纲不同，拿输出上限当输入窗口会让
    #   阈值低到在正常任务上误触发压缩（continuation 任务单轮就 41k，若窗口按 32k
    #   算，阈值 18k，第二轮就会被压掉上下文）。65536 是实测折中：大于观测到的单轮
    #   峰值 41k，又显著小于 mimo 原版那个形同虚设的 1_000_000。
    return 65536


def _compaction_threshold() -> Optional[int]:
    """压缩触发阈值。显式配 `QD_COMPACT_THRESHOLD` 优先；否则按窗口比例。

    比例默认 **0.55**（不是 mimo 的 0.92，也不是首版的 0.7）：压缩提示必须
    明显早于"单轮装不下"出现——一轮里还要塞工具返回结果（单次可达数千 token）
    与本轮输出，等到 0.9 再提示已经压不动了。用 `QD_COMPACT_RATIO` 调。
    """
    raw = (os.getenv("QD_COMPACT_THRESHOLD") or "").strip()
    if raw:
        try:
            return max(2048, int(raw))
        except ValueError:
            logger.warning("[ctx] QD_COMPACT_THRESHOLD 非整数，忽略: %r", raw)
    ratio = _safe_env_float("QD_COMPACT_RATIO", 0.55)
    return max(2048, int(_context_window() * min(max(ratio, 0.1), 0.95)))


def _turn_compact_threshold() -> int:
    """轮界主动压缩阈值（F12，C2）。

    优先级：QD_TURN_COMPACT_THRESHOLD > QD_TURN_COMPACT_RATIO*窗口 > 默认 0.40。
    QD_TURN_COMPACT=0 时返回 0（关闭）。

    为什么是 0.40（2026-12-19 由 0.30 上调，配合 `kernel/context.py` 的 CJK 感知估算）：
      · 旧 0.30 是按"低估 3~4 倍"的字符估算校准的，中文实际要到 1.1 倍窗口才触发
        ⇒ 等于永不触发。估算修正后名义比例直接等于真实占用比例，0.30 会在
        ~20k tokens 就强压，对多源取数的长轮次过频（每轮多一次摘要调用 + 丢细节）。
      · 不变式：**轮界强压必须早于模型自查压缩阈值（0.55）**，且给单轮增量留余量。
        0.40 与 0.55 之间留 15pp（65k 窗口 ≈ 9.8k tokens），够一轮正常取数。
      · 估算本身仍偏保守（CJK 取 1 token/字符，比真实高 10~40%）⇒ 名义 0.40
        实际约等于真实占用的 0.45~0.55，仍在自查阈值之下。
    """
    # 一键回退
    if str((os.getenv("QD_TURN_COMPACT") or "").strip()).lower() == "0":
        return 0
    raw_thr = (os.getenv("QD_TURN_COMPACT_THRESHOLD") or "").strip()
    if raw_thr:
        try:
            v = int(raw_thr)
            return max(0, v)
        except ValueError:
            logger.warning("[ctx] QD_TURN_COMPACT_THRESHOLD 非整数，忽略: %r", raw_thr)
    ratio = _safe_env_float("QD_TURN_COMPACT_RATIO", 0.40)
    ratio = min(max(ratio, 0.05), 0.95)
    return max(0, int(_context_window() * ratio))


def _activate_priority_enabled() -> bool:
    """F24 激活优先级栈开关（默认开）。

    `QD_ACTIVATE_PRIORITY=0/false/off` ⇒ 退回纯 FIFO 淘汰（旧行为）。
    为什么默认开：FIFO 只按插入序淘汰，会让 `search_tools` 中途检索自动激活的
    工具把模型**刚点名**的那几个挤掉（点名不生效 = 降智）。旋钮只为出问题时一键回退。
    """
    return str(os.getenv("QD_ACTIVATE_PRIORITY", "1")).strip().lower() not in ("0", "false", "off")


@dataclass
class QDAgentConfig(MimocodeAgentConfig):
    """mimo 原版 MimocodeAgentConfig 之上只加增强项。"""
    system_template: str = field(default_factory=_load_system_template)
    instance_template: str = "Your task: {{task}}"
    # 内核核心 + compact + 按需 actor（默认注册但不下发 schema，点名后启用）
    # F15b：核心工具名直接取内核常量（K1 压平后无"上游改名"面，导入失败即启动期炸）
    # ★ 注册面 = 发现面（2026-12-22）：域 BaseTool（`tools/<域>/` 与 `tools/` 根）
    #   由 `_default_tool_specs()` 扫描补齐，本类不再点名任何工具名/域名；类仍由
    #   qd_tool_face 用**同一个发现器**注入 config.extra_tool_classes ⇒ 名字与类同源。
    # ★ bash 超时余量（2026-12-06）已随工具归位：默认 120s / 封顶 900s 落在
    #   `tools/code/bash.py::BashToolConfig` 的字段默认值（含事故注释），
    #   不再由本类逐个点名注入 config。
    tools: List[Any] = field(default_factory=_default_tool_specs)
    # 通用拦截机制在内核；QD 默认规则与开启策略由运行层显式注入。
    antihack: Any = field(default_factory=QDAntiHackConfig)
    # 提智点 D：压缩摘要金融化（保数字/来源/结论/未完事项）
    compaction_summary_prompt: Optional[str] = field(default_factory=lambda: _QD_COMPACT_NOTES)
    # FnToolAdapter 挂载源：显式函数列表（测试/单挂）；None → 扫描 ToolProvider（生产）
    tool_functions: Optional[List[Callable]] = None
    tool_whitelist: Optional[List[str]] = None      # 只挂名字命中的函数工具
    # 闭环②：数字溯源门
    grounding_gate: bool = True
    grounding_max_retries: int = 1
    # observation 字符闸门 —— 观测层落地后**固定 0（关闭）**（规格《观测层落盘与分页开窗》§4.4）。
    # 上游 MimocodeAgentConfig 把 max_observation_length 显式设为 0（关闭），理由是
    # MiMo 自带工具目录自我限流（bash 2000 行/50KB、read 2000 行/50KB），再叠一层字符
    # 截断会把"工具自称未截断"的中段悄悄砍掉（footer 变谎言）。
    # 本项目曾因「金融工具无自我限流」把它设回 45000，但那会在观测层 observe() 开窗
    # **之后**再掐一次中段 ⇒ 双重截断 + 说谎 footer。现 observe() 是全系统唯一裁切点
    # （工具如实返回全量 → observe() 落盘+开窗 ≤ QD_OBS_MAX_BYTES），框架层必须让路。
    # 生效路径已核实：DefaultAgent._format_observation → truncate_middle(out, 本值)。
    # 设 QD_MAX_OBSERVATION_CHARS>0 仅用于实验对照（默认 0）。
    max_observation_length: int = field(
        default_factory=lambda: _safe_env_int("QD_MAX_OBSERVATION_CHARS", 0))
    # 成本硬预算（引入； 删 token 线）
    # 原为两条：run_token_budget（单 run token，默认 200k）+ run_tool_call_budget。
    # token 线按单轮问答量级标定，多阶段大任务（5 项计划、每步 input 复利）实测
    # 在 11~21 步命中即被软收尾成半成品（账本 2026-10~12：48 例 budget_wrapped
    # 中 46 例爆 token 线）—— 用户裁定删除该字段与 utils/budget 对应
    # 判定（同日删除），token 转纯观测记账。
    # 工具调用线保留：失控复读最廉价的闸（默认 60）；阈值沿用 utils/budget.py env。
    # （fail-safe）env 数字解析无 ValueError 兜底时,一笔误写会让
    # 配置构造期直接抛错、整个 agent 包 import 失败。走 _safe_int helper(与
    # _context_window 同款纪律):非数字回落默认,不抛错。
    # fail-safe helper 见模块 _safe_env_int / _safe_env_float（新增）。
    run_tool_call_budget: int = field(
        default_factory=lambda: _safe_env_int("AGENT_RUN_TOOL_CALL_BUDGET", 60))
    # 单轮步数上限（步数配置进 env）
    # 语义：**单个 run（一轮请求）内 agent 的 step 上限**。上游 base.py 默认 0 =
    #   不限制（`0 < step_limit <= steps_taken` 才拦）；本项目历史上靠 token/工具
    #   预算兜底，没有可调的单轮步数闸——「明天买什么股」类任务曾跑到 15 步。
    #   QD_STEP_LIMIT 精确控制（与旧 CodeAgent 路径 MAX_TOOL_ROUNDS 同源语义）。
    #   默认 0 = 保持既有行为（不新增硬停），设为正数才生效。
    step_limit: int = field(default_factory=lambda: _safe_env_int("QD_STEP_LIMIT", 0))
    # 是否由 QD_STEP_LIMIT 显式指定。`_run_inner` 的自适应步数预算只在**未显式指定**时
    # 才按规划步数放大：默认档 step_limit 会被 agent.py 的 MAX_TOOL_ROUNDS
    # （AGENT_MAX_STEPS × QD_STEP_SCALE）填成正数，不能用 `step_limit <= 0` 判断
    # 「用户没设」——2026-12-23 实测该条件恒不成立，放大从未生效。
    step_limit_explicit: bool = field(
        default_factory=lambda: bool((os.getenv("QD_STEP_LIMIT") or "").strip()))
    # 整个请求（含空回复轻推轮 + 溯源重写轮）的**累计步数**上限。
    # 0 = 自动取 step_limit + run_step_grace（给重试轮留几步，不让它们瞬死）；
    # step_limit 也为 0 ⇒ 保持 0（不限制）——不拿 grace 单独凑出一个人造上限。
    run_step_cap: int = field(default_factory=lambda: _safe_env_int("QD_RUN_STEP_CAP", 0))
    run_step_grace: int = field(default_factory=lambda: _safe_env_int("QD_RUN_STEP_GRACE", 3))
    # P2-b（2026-12-19）：运行期工具**异常**后的恢复纪律（kernel/step.py
    # `_TOOL_ERROR_DISCIPLINE`）。1=开（默认）/0=关。开关留给 A/B：kill 判据 =
    # 同工具同参重复调用率不降即撤（台账 calls.jsonl，不新建指标体系）。
    tool_error_discipline: bool = field(
        default_factory=lambda: _safe_env_int("QD_TOOL_ERROR_DISCIPLINE", 1) != 0)
    # 闭环③：交易人工确认闸（interceptor；函数内 confirm 硬闸保留）
    trading_confirm: bool = True
    # 危险面守卫
    danger_guard: bool = True
    # 工具分层
    # tiered（默认）：只下发必注入层 + 已激活的按需工具；
    # all：退回"全量下发"（排查/对照用；QD_TOOL_TIER_MODE=all）
    tool_tier_mode: str = field(
        default_factory=lambda: (os.getenv("QD_TOOL_TIER_MODE", "tiered").strip().lower() or "tiered"))
    # 单次会话最多同时激活多少个按需工具（F24 起按**优先级栈**淘汰，见 qd_tool_face）。
    # 太大 ⇒ 分了等于没分；太小 ⇒ 多线索任务来回换手。默认 20。
    # （F6 抬闸）原值 12 = 「点名上限 8 + 技能补位 4」的数值巧合；
    #   但 F6 裁定「技能声明工具是方法论合同，补位不截断」⇒ 技能声明可达 15 个
    #   （auto-stock-analyze），12 会在 FIFO 淘汰里**顶掉模型刚点名的工具**。
    #   抬到 20 让「点名(≤8) + 技能声明(≤15)」在常见情形下不触发淘汰；真正的
    #   容量治理与优先级（点名 > 声明补位 > 域兜底）已由 F24 优先级栈实现
    #   （qd_tool_face._ACTIVATION_SOURCE_RANK，回退旋钮 QD_ACTIVATE_PRIORITY=0）。
    max_active_domain_tools: int = field(
        default_factory=lambda: _safe_env_int("QD_MAX_ACTIVE_TOOLS", 20))
    # 工具并行度（A 方案）
    # mimo 原版 `DefaultAgent._run_tool_calls` 用 ThreadPoolExecutor 并行执行同一
    # step 的多个 tool_calls，默认 workers=8；上游注释只管"别打爆推理服务"，
    # **不管数据源**。本项目金融工具多为**重工具**（内部再 fan-out 5-6 次行情/
    # K线/筹码请求）：实测 4 个 _technical_analysis 并行 = 20+ 路并发打同一批
    # 接口 ⇒ zzshare/tencent/sohu 限流失败、个股数据缺失（会话日志）。
    # 默认降到 4：不同工具的独立取证仍并行，同批重工具的并发风暴收敛。
    # 0/1 ⇒ 串行（排查数据源限流时用）；QD_TOOL_PARALLEL_WORKERS 可调。
    tool_parallel_workers: int = field(
        default_factory=lambda: max(0, _safe_env_int("QD_TOOL_PARALLEL_WORKERS", 4)))
    # 额外强制进必注入层的工具名（例：高频金融工具，避免每次都要激活一轮）
    extra_core_tools: List[str] = field(default_factory=lambda: [
        n.strip() for n in os.getenv("QD_EXTRA_CORE_TOOLS", "").split(",") if n.strip()])
    # 反向旋钮：把本来必注入的工具**降级**为按需（token 再压缩用）。
    # 默认降级 run_skill：
    #   run_skill（≈0.3k/轮， 新增）只服务"全市场扫描/策略诊断"这类批量
    #     流水线，命中率极低 ⇒ 每轮白挂不划算。降级后仍拿得到，三条兜底：
    #     ① 分层 fail-open（execute_action）：未激活直调就地激活放行；
    #     ② 工具预选目录由 _on_demand_names 构建 ⇒ 相关任务首轮就能被点名激活；
    #     ③ system_template 的"重活分发"小节直接点名 run_skill，模型知道名字。
    # （T2）默认再追加 7 个**原生编码工具**（task/edit/read/write/glob/grep）：
    #   现场 trace 的 30 次工具调用里，这 6 类**一次都没出现**（业务走域工具 + 技能
    #   流水线 run_skill）；8 个 SKILL.md 对它们零引用，相关技能甚至
    #   明写"禁止在技能内二次调用"。21 个必注入工具实测 12,486 tokens/轮，原生
    #   agentic 家族占 9,673（77.5%）⇒ 移出后每轮 ≈5.6k。
    #   【不是删能力】工具仍在注册表、仍由执行器执行；地图（tool_map）用中文列出
    #   "code（N 个）… 组内名单"，点名即 activate；直调走 execute_action 的
    #   fail-open 就地激活。三入口（地图/list_tools/search_tools）均已补可见性（T1）。
    #   （F11：bash 也降级）原此处置「bash 是"能跑命令"的兜底通路
    #   （技能脚本调试），单独一步待定」。实测 bash schema 4,280 字符 = 核心面
    #   38%（单工具最贵）且现场零调用 ⇒ 已并入本名册按需化。技能脚本调试若真需要，
    #   走三入口（地图/list_tools/search_tools）点名或 execute_action 直调 fail-open。
    #   compact 与会话收尾相关，常驻（不降级）。
    #   【怎么回退】QD_ON_DEMAND_TOOLS="run_skill" 即恢复 T2 前的行为；
    #   要单独把 bash 放回必注入层，用不含 bash 的名册覆盖即可（非 FnToolAdapter
    #   在 resident 分支恒必注入，见 qd_tool_face._partition_tools）。
    on_demand_tools: List[str] = field(default_factory=_tool_connect_defaults)
    # 工具预选
    # 分层后模型要靠 search_resources→activate_tools 才能摸到一个按需
    # 工具（实测 21 次调用里 13 次是发现轮）。这里在 run 前用 **1 次轻量 LLM** 把
    # "预计要用的工具"从极简目录里点名出来，直接激活进首轮 ⇒ 21 次 → 1+3~4 次。
    # 比静态白名单 QD_EXTRA_CORE_TOOLS 强的点：跨领域自适应（写跑马灯不会白挂
    # 金融工具），而静态白名单换领域就失效。
    # ★ 纯 fail-open：预选失败/选空一律退回 search_resources 老路，绝不丢工具。
    tool_preselect: bool = field(
        default_factory=lambda: os.getenv("QD_TOOL_PRESELECT", "1").strip().lower()
        not in ("0", "false", "no", "off"))
    # 单次预选最多点名几个工具（太大 ⇒ 分了等于没分；太小 ⇒ 还要补发现轮）
    preselect_max_tools: int = field(
        default_factory=lambda: _safe_env_int("QD_PRESELECT_MAX", 8))
    # ★ 域特征闸门（preselect_gate / preselect_hints，env QD_PRESELECT_GATE /
    #   QD_PRESELECT_HINTS）已退役（ 用户裁定：简洁性优先，宁可每问
    #   多付一次预选 LLM）——词表属框架层领域硬编码（约束第 3 条），且 miss 侧
    #   域兜底在一级域化后恒空手。退役登记见 plan/domain_state.py 四。
    # 上下文预算（实测修复 / 同日二次修正）
    # mimo 的 `compaction_context_window` 默认 **1_000_000**，而我们的模型窗口是
    # 十万级 ⇒ `<context_usage>` 页脚的分母永远是 1M、`context_usage_warn_fraction=0.8`
    # 需要用到 79 万 token 才提示 ⇒ **压缩提示永远不会出现**，长会话只能靠模型
    # 偶然自主调用 compact。实测后果：6 步的选股任务 input 累计到 136k tokens。
    # 【二次修正·两个坑】
    # ① 首版把 compaction 与 wrap_up_hint 的窗口写成**两个不同的 env 名**
    #    （QD_COMPACT_WINDOW / QD_CONTEXT_WINDOW）⇒ 只改一个时两者会打架，
    #    页脚分母和催收阈值对不上。现统一走 `_context_window()` 单一口径。
    # ② `.env` 里的 **OPENAI_MAX_TOKENS=32768 是「单次输出上限」不是上下文窗口**
    #    （agent.py:44 按 max_tokens 消费）。实测反证：选股任务 6 步里单轮 input
    #    已到约 45k 仍请求成功 ⇒ 真实输入窗口必然 > 45k。故此处**不**拿
    #    OPENAI_MAX_TOKENS 当窗口用，而是独立配置项 QD_CONTEXT_WINDOW，
    #    并按「窗口 − 输出预留 − 安全余量」算阈值（比 0.7×window 更靠谱：
    #    压缩提示必须早于"单轮放不下"出现，否则提示出来已经来不及压）。
    compaction_context_window: int = field(default_factory=_context_window)
    compaction_threshold_tokens: Optional[int] = field(
        default_factory=_compaction_threshold)
    # 服务级可用性事实（由启动装配层注入，如 {"search_knowledge": retriever is not None}）
    service_availability: dict = field(default_factory=dict)
    # 上下文感知：MimocodeAgent 原生 <context_usage> + Compact 已覆盖；
    # wrap_up 提示保留但默认关（避免双重催收）。
    wrap_up_hint: bool = False
    wrap_up_hint_fraction: float = 0.9
    wrap_up_hint_context_window: Optional[int] = field(default_factory=_context_window)
    # 闭环①配套：审计事件落盘
    trace_enabled: bool = True
    trace_dir: str = ""                              # 空 → app/agent/traces/
    # 追责入库总开关：关掉后整条旁路不跑，
    # 主对话行为完全不变（闸门/提取/落库全在 intake 里，fail-open）。
    accountability: bool = field(
        default_factory=lambda: os.getenv("QD_ACCOUNTABILITY", "1").strip().lower()
        not in ("0", "false", "no", "off"))

    def __post_init__(self):
        # dict 配置同样补 QD 默认规则；显式空列表由 from_obj 原样保留。
        self.antihack = QDAntiHackConfig.from_obj(self.antihack)
