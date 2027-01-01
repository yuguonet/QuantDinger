# -*- coding: utf-8 -*-
"""闭环②结论门 —— 数字须可溯源，禁用的确定性承诺须重写或拦截。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。

【为什么要有这道门】A 股研究助手最贵的失败不是"答错"，而是**数字看着很像真的
但没人说得清从哪来**。grounding gate 在 run 收尾时比对答复文本与工具语料，
不可溯源就要求模型重写（最多 `grounding_max_retries` 次）。

【数字溯源 fail-open】判定模块不可用 / 抛异常 ⇒ 放行，避免误拦正常答复。
禁用承诺检查是 live 合规门，判定异常不静默放行。
"""
from __future__ import annotations

import logging
import os
import re
import time as _time
from typing import List, Optional, Tuple

from .utils.output_contract import COMPACT_HOLD_LABEL

logger = logging.getLogger(__name__)

#  证据审查回合()
# 【为什么】主循环单轮 ReAct,论据不足时模型仍给结论 —— grounding 门只能
#   拦"数字不可溯源/禁用承诺",拦不住"证据强度不足以支撑结论"。R3 根因:
#   无多步推理/自审机制。本回合在 grounding 通过**之后**追加一次轻量反问:
#   给每条工具语料打证据强度标签,让模型自报"结论最依赖哪几条、最弱哪条、
#   是否需要暂不判断"。**不改 grounding 本身**,只是多一道软门。
# 【P0-3（2026-12-15）默认开——A/B 实测 20 条存量答案:暂不判断 85%】理由:拦截弱结论信号强;env=0 可回退
#   (200 token 上下文,no_tools 轻量),但收益**未知**——必须先用 traces
#   抽 100 条 run 做"开关 vs 关"的离线对比,统计"结论保守率"与"claim 偏离
#   强度"差异,再上线。默认开（P0-3 翻转），env QD_EVIDENCE_REVIEW=0 可回退。
# 【2026-12-18 用户裁定·hold 语义改为"标注不隐藏"】实测 trace：715 次审查里
#   实质审 158 次、hold 127 次，其中二次重写仅 30 次成功 ⇒ 97 次交付被替换成
#   固定文案，用户拿不到任何答案（重写链同样只看到被截断的语料，成功率被压死）。
#   现口径：hold 只在原结论前加【未通过证据自审·理由】标注，**不再二次重写、不再
#   隐藏原文**——数字已由 grounding 门核过溯源，证据强弱属判断问题，交用户裁决。
# 【P0-5 阶段 2（2026-12-28）预测句分流】见下方 `forecast_exempt_from_hold`：
#   已按契约格式写出预测（`T+1看多(把握65%)` / `P(T+1涨)=0.62`）的交付把
#   「暂不判断」hold 降为 pass —— 避免自审把弱预测推成不判断、模型只交历史盘点。
#   概率本身的可溯源性由 `utils/grounding.check_probability_grounding` 另核。
# 【fail-open 纪律】任何异常(模型调用失败 / 解析失败 / 输出为空) ⇒ 静默
#   跳过让 original status/message 原样返回,不阻塞主链。
_EVIDENCE_REVIEW_ENV_KEY = "QD_EVIDENCE_REVIEW"
_EVIDENCE_REVIEW_PROMPT = (
    "【证据强度自审回合·P1-6】\n"
    "请对照**本轮结论**与**本轮证据摘要**,以 **100 字内** 回答(不要调用工具、"
    "不要重写结论,只回答):\n"
    "① 结论最依赖的 1~3 条证据(各一句话标来源工具名);\n"
    "② 哪一条最弱 / 哪一条缺失口径;\n"
    "③ 是否需要暂不判断(置信度 < 0.5 / 证据链 < 2 条) ⇒ 回答「暂不判断:理由」;\n"
    "④ 否则答「结论可交付」。\n"
    "【结论】:{answer}\n"
    "【本轮证据摘要】:{evidence}\n"
)
# hold 交付标注：只加前缀，原结论一字不改（2026-12-18 用户裁定）。
_EVIDENCE_HOLD_LABEL = "【未通过证据自审·{reason}】以下为原结论（未改写，请自行核验）：\n\n"
_EVIDENCE_HOLD_REASON_FALLBACK = "证据链不足（审查未给出具体理由）"
_HOLD_REASON_MAX = 120


# 2027-01-01 吞异常可观测：原静默 except 改 _warn_once（见各文件）
from .utils.env_helpers import _warn_once


def evidence_review_enabled() -> bool:
    """QD_EVIDENCE_REVIEW 开关——P0-3（2026-12-15）**默认开**。
    A/B 实测（达标者开）：20 条存量真实答案过审查回合,
    判定分布 暂不判断 17/20（85%）——审查对弱结论拦截信号强 ⇒ 达标默认开。
    env QD_EVIDENCE_REVIEW=0/off/false 回退（增量成本 1 次 LLM 调用/答案）。"""
    from .agent_config import DeliveryConfig
    return DeliveryConfig.from_env().evidence_review


#  审查适用域（2026-12-17 真实链路复测后加）：只审**事实/判定类**交付。
#  审查协议是"结论 vs 本轮工具语料"；纯代码/方法论交付没有可核验的证据链，
#  实测（"写个去重函数"）被必判 hold ⇒ 多花 1 次 LLM（9.4s）且原答复不交付。
#  域名口径 = `routing.classify_domain`（追责入库同一函数、同一张域名表），
#  不新增第二套域词面。
#  ★ 2026-12-22 去域名（约束第 2 条）：原 `_REVIEW_DOMAINS = {"finance","data"}`
#    是框架侧的第二份域清单——新增/删除一个被审域都得回来改本文件。现改成
#    **声明式默认**：域卡片 `policy={"evidence_review": ...}` 说了算。
#  ★ 2026-12-24 用户裁定「溯源门只在金融领域」：**未声明 ⇒ 不审**。溯源门是
#    「取数→结论」证据链组件，只有显式声明 `evidence_review=True` 的域（当前仅
#    finance）才需要数字/证据核验；无卡片的域、卡片没写该键的域一律放行——
#    不再"先审了再说"，避免非金融交付白花一次审查 LLM 或被误拦。


def _review_domain(dom: str) -> bool:
    """该域是否适用证据审查：**只看域卡片显式声明**，未声明即不审。

    三档（2026-12-24 用户裁定后）：
      · 卡片声明 `evidence_review=True` ⇒ 审（当前仅 finance）；
      · 卡片声明 False（code）或**未声明**/无卡片 ⇒ 不审（默认关闭）；
      · `NO_DOMAIN`/空串（分类器判不出域）⇒ 不审（闲聊没有可核验语料）。
    本函数不认任何具体域名，新增被审域只改该域卡片的 `policy`。
    """
    if not dom:
        return False
    from .routing import NO_DOMAIN
    if dom == NO_DOMAIN:
        return False
    try:
        from .domain_profiles import load_profile
        return bool(load_profile(dom).policy.get("evidence_review", False))
    except Exception:  # noqa: BLE001 —— 无卡片（ProfileCoverageError）或卡片装配失败
        # 无卡片 = 该域未声明审查需求 ⇒ 不审（缺席语义，与 qd_service 域块一致）。
        return False


def review_applies(query: str) -> bool:
    """本轮交付是否**适用**证据审查（确定性域门，零 LLM）。

    · 域卡片显式声明 `evidence_review=True`（finance）⇒ 审；
    · 卡片声明 False（代码/方法论）、未声明、无卡片或分类器判不出域（闲聊）
      ⇒ 不审，直接放行（等价 verdict=unknown）；
    · 分类器不可用/异常 ⇒ 不审（fail-open：不因分类故障改变交付）。
    具体哪些域被审由 `domain_profiles/<域>.py` 决定，本文件不写域名。
    """
    try:
        from .chain.claims import classify_domain
        dom = str(classify_domain(str(query or ""), "") or "")
    except Exception:
        return False
    return _review_domain(dom)


def _code_call_nested_tool_names(messages) -> list:
    """从 code_call 的工具响应句柄读取嵌套工具名，不把调用正文放进主上下文。"""
    names = []
    for msg in messages or []:
        if msg.get("role") != "tool" or msg.get("name") != "code_call":
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        path = next((line.split(":", 1)[1].strip()
                     for line in content.splitlines()
                     if line.startswith("calls_path:")), "")
        if not path:
            continue
        try:
            from .utils.jsonl_io import read_jsonl
            for row in read_jsonl(path):
                name = str(row.get("tool") or "")
                if name:
                    names.append(name)
        except Exception:
            continue
    return names


#  §12 改动 A（2026-12-16 P1-d）：verdict 结构化解析（纯函数可单测）。
#   返回 {"verdict": "pass"|"hold"|"unknown", "reason": str}——
#   · 命中肯定式 "暂不判断[:：]" → hold，理由取冒号后文本（截 120 字）——**否定优先**
#   · 文本命中 "结论可交付" → pass
#   · 其余（空串/格式跑偏/自由发挥）→ unknown——模型跑偏不当证据不足（诚实红线）
#
# 【2026-12-26 修复：否定式/回声式「暂不判断」被误判 hold】
#   实测 trace：审查员写「无需暂不判断：置信度高、证据≥2 条」「环境闸多条件一致
#   且证据链≥2，置信度足够」这类**结论可交付**的话，旧正则只要出现 `暂不判断[:：]`
#   就判 hold ⇒ 交付被贴上「未通过证据自审·<pass 口径理由>」的横幅（正文没问题、
#   标签反着说）。现在只把**肯定式**的「暂不判断」当 hold：
#     · 前缀是否定/无需（无需暂不判断：… / 不需要暂不判断：…）⇒ 不是 hold；
#     · 冒号后紧跟否定答复（暂不判断：否 / 不需要…）⇒ 不是 hold；
#     · 前缀是提问回声（是否(需/需要)暂不判断：…）⇒ 只有答「是/需要」才算 hold。
#   否定优先不变：真 hold（如「不能说结论可交付，暂不判断：证据不足」）仍先于
#   「结论可交付」命中。
_HOLD_CLAM_RE = re.compile(r"暂不判断\s*[:：]\s*(.{1,120})")
_HOLD_NEG_PREFIX_RE = re.compile(
    r"(?:无需|无须|不用|不需要|不必|不需|没必要|没有必要|排除|勿需|不能|不可|"
    r"无法|不|未|没|非)(?:作出|做|进行|再)?\s*$")
_HOLD_NEG_ANSWER_RE = re.compile(
    r"\s*[（(【\[]?\s*(?:否(?![定性])|不需要|无需|无须|不必|不用|没必要|没有必要|"
    r"无此必要|不必要)")
_HOLD_ASK_PREFIX_RE = re.compile(r"是否\s*(?:需要|需)?\s*$")
_HOLD_YES_ANSWER_RE = re.compile(r"\s*(?:是|需要|需|要(?!点))(?![不没])")


def forecast_exempt_from_hold(answer: str, verdict: dict) -> dict:
    """P0-5 阶段 2（2026-12-28）：含契约格式预测句的交付豁免「暂不判断」hold。

    背景：证据自审 prompt 的 ③ 把「置信度<0.5 / 证据链<2」推成「暂不判断」，
    而项目使命要求交付**前瞻判断**——弱预测被自审推成不判断，模型学乖就只交
    可溯源历史盘点（缺陷分析 P0-5 第 3 条）。口径（用户 2026-12-28 裁定）：
    答案里已按契约格式写出预测（`T+1看多(把握65%)` / `P(T+1涨)=0.62`）⇒ 豁免
    「暂不判断」闸（hold 降为 pass），置信低由交付层降级为情景推演而非静默。
    非 hold 原样返回；契约解析不可用 fail-open（不改变原 verdict）。
    """
    if not isinstance(verdict, dict) or verdict.get("verdict") != "hold":
        return verdict
    try:
        from .chain.claims import extract_horizon_directions, probability_mentions
        if probability_mentions(answer) or extract_horizon_directions(answer):
            return {"verdict": "pass",
                    "reason": "contract_forecast_exempt",
                    "original_reason": str(verdict.get("reason") or "")[:120]}
    except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
        _warn_once("qd_grounding.py:196", "【qd_grounding.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
    return verdict


def parse_evidence_verdict(text: str) -> dict:
    """从自审文本解析 verdict（§12 A 改动，纯函数可单测）。

    2026-12-17 复核修复：**否定优先**——先判「暂不判断」再判「结论可交付」。
    根因：原顺序下，自审文本同时含两个短语（如"不能说结论可交付，暂不判断：
    证据不足"）会命中 pass，绕过 hold 的改写/隐藏路径。安全方向的判定（hold）
    必须先于放行判定（pass）。`unknown` 仍原样交付（诚实红线，不伪造 hold）。
    2026-12-26：否定式/回声式「暂不判断」不算 hold（见上注释）。
    """
    t = str(text or "").strip()
    for m in _HOLD_CLAM_RE.finditer(t):
        before = t[max(0, m.start() - 12):m.start()]
        if _HOLD_NEG_PREFIX_RE.search(before):
            continue                       # 无需暂不判断：… ⇒ 不是 hold
        if _HOLD_NEG_ANSWER_RE.match(m.group(1)):
            continue                       # 暂不判断：否 / 不需要 ⇒ 不是 hold
        if _HOLD_ASK_PREFIX_RE.search(before):
            a = _HOLD_YES_ANSWER_RE.match(m.group(1))
            if not a:                      # 是否暂不判断：… 但没答「是」⇒ 不是 hold
                continue
            reason = str(m.group(1))[a.end():].strip(" ，,。:：;；")[:120]
            return {"verdict": "hold", "reason": reason}
        return {"verdict": "hold", "reason": str(m.group(1)).strip()[:120]}
    if "结论可交付" in t:
        return {"verdict": "pass", "reason": ""}
    return {"verdict": "unknown", "reason": t[:120]}


# ── 证据摘要（2026-12-18）──────────────────────────────────────────────
# 【根因】旧实现把整轮工具语料 `corpus[:1500]` 直送审查员：金融单轮语料动辄
#   数万字符（screen_pool 落盘、20 票 K 线），审查员永远只看到**最早**那几条
#   工具输出，后段证据（恰恰是结论依赖的）完全不可见 ⇒ 一律判"证据链不足"。
#   实测 trace：实质审查 158 次 → hold 127 次，其中多条理由原文写着
#   "…三项数值未在语料截取中出现"。
# 【口径】按"证据条目（一条工具消息）+ 含数字行"选取，条目内保持原序：
#   ① 每条工具都要露脸（预算在条目间均分），不再退化成"只看第一条"；
#   ② 条目内优先保留含数字/百分比的行（结论要核的是数），不足 3 条再补前几行上下文；
#   ③ 截断显式标注省略量——审查员才知道"看不到≠没有"，不会再因截断误判。
_DIGEST_LINE_MAX = 240        # 单行上限：防一条巨型 JSON 吃掉整条预算
_DIGEST_MIN_PER_PART = 240    # 每条证据的保底预算
_DIGEST_DEFAULT_CHARS = 6000  # 总预算默认值（env QD_EVIDENCE_CORPUS_CHARS 可调）
_DIGEST_CONTEXT_LINES = 8     # 数值行不足时补上下文的最大行数
_NUM_RE = re.compile(r"\d")


def _digest_budget() -> int:
    """审查摘要总字符预算（env QD_EVIDENCE_CORPUS_CHARS，非法值回落默认）。"""
    from .agent_config import DeliveryConfig
    return max(_DIGEST_MIN_PER_PART,
               DeliveryConfig.from_env().evidence_corpus_chars)


_JSON_EXPAND_MIN = 400      # 单行 JSON 正文超过此长度才摊平（小 JSON 原样够读）
_JSON_LEAF_CAP = 400        # 摊平叶子上限（防超大 JSON 爆 CPU）


def _json_leaf_lines(part: str) -> List[str]:
    """把单行 JSON 语料摊成「键路径=值」行（供 `_evidence_digest` 按数值行挑选）。

    【为什么要（2026-12-26）】工具输出多为一整行 JSON（单行 10~20KB）。旧逻辑
    「按行选 + 每行截 240 字」下，一条 14KB 的 JSON 证据摘要只剩开头 240 字，
    审查员看不到后段数值 ⇒ 系统性判「证据链不完整」hold。
    非 JSON / 解析失败 ⇒ 返回 []（调用方沿用旧逻辑）。
    """
    import json as _json
    s = str(part or "").strip()
    if not s or s[0] not in "{[":
        return []
    try:
        obj = _json.loads(s)
    except Exception:
        return []
    out: List[str] = []

    def _walk(node, path):
        if len(out) >= _JSON_LEAF_CAP:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                _walk(v, f"{path}[{i}]" if path else f"[{i}]")
        else:
            txt = str(node)
            # 只保留「数」与极短文本：摘要要核的是数，长文本（公告/新闻正文）不塞。
            if any(ch.isdigit() for ch in txt) or len(txt) <= 24:
                out.append(f"{path}={txt}"[:_DIGEST_LINE_MAX])

    _walk(obj, "")
    return out


def _evidence_digest(parts: List[str], budget: Optional[int] = None) -> str:
    """把本轮工具观察压成审查员可读的证据摘要（模块函数，可单测）。

    Args:
        parts: 每条工具消息的清洗后正文（`_observation_parts` 的产出；首行可带
               `[tool:<名>]` 标记 → 摘入块头，审查员才知道每条证据来自哪个工具）
        budget: 总字符预算；None 取 `_digest_budget()`

    Returns:
        形如 `[证据1·12行/860字]\\n…` 的摘要串，条目间空行分隔；空输入返回 ""。
    """
    budget = int(budget) if budget else _digest_budget()
    parts = [str(p) for p in (parts or []) if str(p or "").strip()]
    if not parts:
        return ""
    per = max(_DIGEST_MIN_PER_PART, budget // len(parts))
    blocks: List[str] = []
    for i, part in enumerate(parts, 1):
        _tname = ""
        if part.startswith("[tool:") and "]" in part[:80]:
            _tname = part[6:part.index("]")].strip()
            part = part[part.index("]") + 1:].lstrip("\n")
        lines = [ln.strip() for ln in part.splitlines() if ln.strip()]
        if not lines:
            continue
        if len(lines) <= 2 and len(part) >= _JSON_EXPAND_MIN:
            _flat = _json_leaf_lines(part)
            if _flat:
                lines = _flat
        picked: List[int] = []
        used = 0
        for idx, ln in enumerate(lines):
            if not _NUM_RE.search(ln[:_DIGEST_LINE_MAX]):
                continue
            cost = min(len(ln), _DIGEST_LINE_MAX) + 1
            if used + cost > per:
                break
            picked.append(idx)
            used += cost
        if len(picked) < 3:
            for idx in range(min(_DIGEST_CONTEXT_LINES, len(lines))):
                if idx in picked:
                    continue
                cost = min(len(lines[idx]), _DIGEST_LINE_MAX) + 1
                if used + cost > per:
                    break
                picked.append(idx)
                used += cost
        picked.sort()
        kept_lines = [lines[j] for j in picked]
        total_chars = sum(len(ln) for ln in lines)
        kept_chars = sum(len(ln) for ln in kept_lines)
        body = "\n".join(ln[:_DIGEST_LINE_MAX] for ln in kept_lines)
        if total_chars > kept_chars:
            body += "\n…（本条省略 %d 字，共 %d 行）" % (total_chars - kept_chars, len(lines))
        blocks.append("[证据%d%s·%d行/%d字]\n%s" % (
            i, ("·" + _tname) if _tname else "", len(lines), total_chars, body))
    return "\n\n".join(blocks)


def _evidence_review_block(answer: str, evidence: str,
                           *, answer_chars: int = 2000) -> Tuple[str, str]:
    """生成证据审查回合用 messages 与轻量 prompt(模块函数,可单测)。

    `evidence` 应是 `_evidence_digest()` 的产出（已按条目+数值行选取），
    不再在本函数里做盲截断。

    返回 `(messages, prompt_text)` —— 调用方决定怎么消费(直接 model.query
    / 走 super().run 两种皆可,本实现走 model.query 轻量路径)。
    """
    prompt = _EVIDENCE_REVIEW_PROMPT.format(
        answer=(answer or "")[:answer_chars], evidence=evidence or "")
    # 走 system 引导(工具不挂载),不污染主循环 messages
    messages = [
        {"role": "system", "content": "你只做证据强度自审回合(不调用工具、不重写结论),严格遵守上面 ①②③④ 格式。"},
        {"role": "user", "content": prompt},
    ]
    return messages, prompt


def _label_hold(answer: str, reason: str = "", *, compact: bool = False) -> str:
    """hold 交付：原结论前加证据自审标注（**不重写、不隐藏**）。

    用户指定最终总字数时使用短标签，详细原因仍由 evidence_review trace 保留；
    其他请求维持完整原因前缀。两种路径都不改写或隐藏原结论。
    """
    if compact:
        return COMPACT_HOLD_LABEL + str(answer or "")
    r = str(reason or "").strip()[:_HOLD_REASON_MAX] or _EVIDENCE_HOLD_REASON_FALLBACK
    return _EVIDENCE_HOLD_LABEL.format(reason=r) + str(answer or "")


class GroundingService:
    """结论校验服务；运行状态仍归宿主 QDAgent，重写执行器由调用点显式注入。"""

    def __init__(self, host) -> None:
        self._host = host

    def _grounding_violation_timed(self, text: str, corpus: str):
        """带分时的判定（QD_GROUND_TIMING=1 时打点）。判定本体仍走静态方法。"""
        import time as _t
        t0 = _t.perf_counter()
        out = self._grounding_violation(text, corpus,
                                        out_files=self._observation_out_files())
        self._g_mark("check", t0, "verdict=%s corpus=%d字 answer=%d字" % (
            "违规" if out else "通过", len(corpus or ""), len(text or "")))
        return out

    def _scoped_messages(self) -> list:
        """本轮消息窗口（证据门唯一读取面；P1，2026-12-20）。

        宿主有 `_run_scoped_messages`（run 起始锚点之后的窗口）就用它，否则回退
        全量 `messages`（stub/旧宿主 fail-open）。**禁止**在这里直连 `messages`：
        会话复用时整段历史会把旧请求的数字/工具域带进本轮判定。
        """
        fn = getattr(self._host, "_run_scoped_messages", None)
        if callable(fn):
            try:
                return list(fn() or [])
            except Exception as _swallowed:  # noqa: BLE001 —— 窗口计算失败才回落全量
                _warn_once("qd_grounding.py:413", "【qd_grounding.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
        return list(getattr(self._host, "messages", None) or [])

    def _observation_parts(self) -> List[str]:
        """闭环②语料：本轮**每条工具消息**的清洗后正文（列表形式）。

        K7：剥掉观测包装的 <path>/<type>/footer，只留 <content> 内正文，
        避免 footer 里的数字（50/1/20/48/21 等）混入语料 → 比例式判定被放水。

        分列表返回（2026-12-18）：证据摘要要按条目分配预算，拼成一个大串后
        就无法区分"哪条工具"了 —— 这正是旧实现只看得到第一条的原因。
        """
        parts = []
        from .context_utils import is_retained_tool_message
        for msg in self._scoped_messages():
            # 2026-12-26：压缩后工具原文改存为单条 user 只读快照（RETAINED_TOOL_PREFIX），
            # 这里一并计入语料——否则压缩后语料为空 ⇒ W-05（grounding 防误拦）失效。
            _retained = is_retained_tool_message(msg)
            if msg.get("role") != "tool" and not _retained:
                continue
            content = msg.get("content")
            if not isinstance(content, str):
                continue
            if not _retained and "<content>" in content and "</content>" in content:
                content = content.split("<content>", 1)[1].split("</content>", 1)[0]
            kept = []
            for ln in content.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith("<path>") or s.startswith("<type>"):
                    continue
                if s.startswith("(") and ("Output capped" in s or "End of data" in s
                                          or "capped at" in s or "Output truncated" in s):
                    continue
                if s.startswith("full output could not be saved"):
                    continue
                if ("truncated to fit window" in s
                        or "window truncated to fit budget" in s):
                    continue
                kept.append(ln)
            # 2026-12-26：带工具名标记（证据摘要块头用：审查员要能说「哪条来自哪个工具」，
            # 旧摘要只有「证据N」编号，点评"证据链≥2条"无从谈起）。
            _tname = str(msg.get("name") or "").strip()
            _body = "\n".join(kept)
            if _tname and not _retained:
                _body = "[tool:%s]\n%s" % (_tname, _body)
            parts.append(_body)
        # Phase 2 读取点：ledger active 时把 tool_io 原件正文补进语料，
        # 治"压缩后 messages 丢真值"；shadow/off 不改变现有行为。
        try:
            from .cards.runtime import get_runtime
            from .qd_hooks import current_run_id
            card = get_runtime().card("ledger")
            if card is not None and card.effective_status() == "active":
                from .cards.ledger.module import corpus as _ledger_corpus
                _extra = _ledger_corpus(str(current_run_id() or ""))
                if _extra:
                    parts.append(_extra)
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("qd_grounding.py:473", "【qd_grounding.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
        return parts

    def _observation_corpus(self) -> str:
        """闭环②语料全文（grounding 数字溯源用；**不截断**，见 `_observation_parts`）。"""
        return "\n".join(self._observation_parts())

    def _evidence_digest(self, budget: Optional[int] = None) -> str:
        """本轮证据摘要（证据审查/hold 标注用）：按条目+数值行选取。"""
        return _evidence_digest(self._observation_parts(), budget)

    def _observation_out_files(self) -> list:
        """本轮落盘原件路径（R1b 分级接地锚）：从 tool 消息的 <path> 行取。

        只收**存在**的绝对路径（observe 落盘后的原件）；取不到 ⇒ [] ⇒ 门回落
        比例式（fail-open，行为与旧一致）。anchor 短路只在全部数值唯一定位时作
        用，只能减少误杀，不会新增误杀。
        """
        out = []
        from .context_utils import is_retained_tool_message
        for msg in self._scoped_messages():
            if msg.get("role") != "tool" and not is_retained_tool_message(msg):
                continue
            content = msg.get("content")
            if not isinstance(content, str):
                continue
            for ln in content.splitlines():
                s = ln.strip()
                if s.startswith("<path>") and s.endswith("</path>"):
                    p = s[len("<path>"):-len("</path>")].strip()
                    if p and p not in out and os.path.isfile(p):
                        out.append(p)
        return out

    @staticmethod
    def _banned_violation(text: str) -> Optional[str]:
        """命中禁用的确定性承诺时返回整改指引；None 表示通过。"""
        from .utils.grounding import check_banned_phrases

        hits = check_banned_phrases(text)
        if not hits:
            return None
        return "命中禁止的确定性/营销式表述：" + "、".join(hits) + "。"

    def _run_grounding_gate(self, status: str, message: str, *, run_rewrite) -> tuple[str, str]:
        """重写不可溯源数字或禁用承诺；多次不合规时不交付原始答复。"""
        # interrupted/error 不做重写：用户已停止或主链异常穿透，再发一轮 LLM 重写
        # 既违背停止语义也白付成本（P1-1，2026-12-19）。
        if not self._host.config.grounding_gate or status in (
                "truncated", "empty", "budget_wrapped", "step_wrapped",
                "interrupted", "error"):
            return status, message

        corpus = self._observation_corpus()
        # P0-4c（2026-12-13）：取消 corpus 短路——空语料分支在 check_grounding 内
        # 加严（零工具+≥2 数字⇒拦），此前 corpus 空直接跳过整门（编造数字根因）。
        # 域权限（2026-12-19）：数字溯源是「取数→结论」金融证据链组件，不属全域
        # 交付；按证据审查同一域门放行 code/方法论（其行号/条数不是数据声明，
        # 实测被本门连拦 3 次 ⇒ 原答复被替换成安全文案）。承诺式表述检查仍全域。
        _q = str(getattr(self._host, "last_user_query", "") or "")
        _numeric_on = self._evidence_review_applies(_q)
        t0 = _time.perf_counter()
        guide = self._grounding_violation_timed(message, corpus) if _numeric_on else None
        banned = self._banned_violation(message)
        retries = 0
        while (guide is not None or banned is not None) \
                and retries < self._host.config.grounding_max_retries:
            retries += 1
            # P1-3（2026-12-13）：不归零 _steps_taken——重写轮保持累计预算
            # （此前归零绕步数闸，畸形语料可无限重写）；重写次数由 grounding_max_retries 收敛。
            t1 = _time.perf_counter()
            self._g_mark("REWRITE#%d 前 messages=%d" % (
                retries, len(getattr(self._host, "messages", []) or [])), t0)
            if banned is not None:
                prompt = (
                    f"【结论合规拦截】{banned}"
                    "请删除或改写这些承诺式表述，改用有条件、概率性的表述，不要复述命中词。"
                )
                if guide is not None:
                    prompt += (
                        "\n另外，数字也须可溯源：" + guide +
                        "无法溯源的数字改为\"未获取\"并说明缺失口径。"
                    )
            else:
                prompt = (
                    f"【数字溯源拦截】{guide}\n"
                    "请只依据本轮工具输出中的数字重写结论；无法溯源的数字改为"
                    "\"未获取\"并说明缺失口径。"
                )
            status, message = run_rewrite(prompt)
            self._g_mark("REWRITE#%d 后" % retries, t1)
            # P1-3（2026-12-13）：重写轮重取语料——重写过程可能新取数（合法数字
            # 写进答复），旧语料判定会二次误伤；且 _steps_taken 不归零（原每轮
            # 归零绕步数闸——重写给 ≤3 步独立小预算而非无限重写）。
            corpus = self._observation_corpus()
            guide = self._grounding_violation_timed(message, corpus) if _numeric_on else None
            banned = self._banned_violation(message)

        if banned is not None:
            return "grounding_failed", (
                "本次答复包含未通过合规检查的确定性或营销式表述，原答复未展示。"
                "请重试并使用基于数据、条件和不确定性的表述。"
            )
        if guide is not None:
            return "grounding_failed", message
        return status, message

    def guard_deliver_segment(self, text: str, *, base_len: int = 0,
                              max_total: int = 0) -> Optional[str]:
        """交付前**追加段**的确定性终审（能力卡 pre_deliver 用；零 LLM）。

        【为什么需要】卡片 effect 发生在 `_run_inner` 的长度/grounding/证据审查
        **之后**（`run()` 的 pre_deliver），直接追加等于绕过三道硬约束——
        `QD_CARD_LEDGER=active` 时台账摘要可把未溯源数字带进最终交付
        （P2，2026-12-20）。

        只复检**追加段**（正文已过全量校验，无需重算）：① 用户字数上限；
        ② 禁用承诺（全域）；③ 数字溯源（与证据审查同一域门）。
        返回拒绝原因（None=通过）；调用方拒收该段——增强信息宁可少一行，
        也不交付未过检文本。
        """
        seg = str(text or "")
        if not seg.strip():
            return None
        if max_total > 0 and base_len + len(seg) > max_total:
            return "append_exceeds_output_limit"
        if self._banned_violation(seg):
            return "append_banned_phrase"
        _q = str(getattr(self._host, "last_user_query", "") or "")
        if self._evidence_review_applies(_q):
            _guide = self._grounding_violation(
                seg, self._observation_corpus(),
                out_files=self._observation_out_files())
            if _guide:
                return "append_unsourced_number"
        return None

    def _evidence_review_applies(self, query: str) -> bool:
        """证据审查域门（实例侧）：域词面 ∪ **本轮实际调用的工具域**。

        【为什么两路信号】`review_applies` 的域词面来自卡片 `domain_keywords`，
        对"6700xx 今天涨了吗"这类**只有标的、没有域词**的问法会判 general（实测）。
        而这类问法恰恰是审查的主战场 ⇒ 用"本轮真调过 finance 域工具"兜底：
        调过取数工具 = 事实类交付 = 必须审。

        【只认"子目录域"工具】根目录 = 公共域（约束16：shell / 文件 / 统一发现口 /
        代码执行 `code_call`）是通用工具箱，**其调用不构成事实交付**。
        ★ 2026-12-24 实测事故：代码任务（"写个跑马灯并运行"）只调了 `code_call`，
        它 domain='common' 且无域卡片 ⇒ 旧实现走"未声明 ⇒ 默认审"分支 ⇒ 数字溯源门
        把行号/颜色/时长当编造，连拦 3 次后 status=grounding_failed，原答复被替换成
        安全文案。现按 `provider.get_domains()`（子目录域清单）过滤：公共域一律不计。
        """
        if review_applies(query):
            return True
        try:
            from .tools._base import ToolProvider
            p = ToolProvider.get_or_build()
            evidence_domains = set(p.get_domains())   # 子目录域（不含公共域）
            messages = self._scoped_messages()
            direct = [str(((tc.get("function") or {}).get("name")) or "")
                      for m in messages for tc in (m.get("tool_calls") or [])]
            for name in direct + _code_call_nested_tool_names(messages):
                _dom = p.get_domain(name) if name else ""
                if _dom in evidence_domains and _review_domain(_dom):
                    return True
        except Exception:
            return False
        return False

    def _run_evidence_review_call(self, answer: str, evidence: str) -> dict:
        """P1-6 证据审查回合；§12 A 改动(2026-12-16)返回结构化 verdict。

        实现要点:
          · 走 llm.complete()（P0-4 后口径）——thinking 由 complete/get_model 内部注入；
            max_tokens=400 给正文 + reasoning 冗余。
          · `evidence` 传 `_evidence_digest()` 的产出（按条目+数值行选取），
            不是原始 corpus 全文 —— 旧口径的 `corpus[:1500]` 盲截是假 hold 根因。
          · 失败 fail-open：返 {"verdict": "unknown", "reason": ""}
            （不伪造 pass、也不因解析失败拦交付——诚实红线）。
          · **域门**（2026-12-17 加、2026-12-24 收紧）：只有卡片显式声明
            `evidence_review=True` 的域（finance）跑审查（`review_applies`），
            其余域直接 unknown 放行，不花 LLM 也不误拦。

        返回:{"verdict": "pass"|"hold"|"unknown", "reason": str}。
        """
        if not evidence_review_enabled():
            return {"verdict": "unknown", "reason": ""}
        # 域门（2026-12-17 加、2026-12-24 收紧为仅显式声明域）：非事实类交付
        # 没有"结论 vs 证据"可比对，审查必判 hold ⇒ 白花一次 LLM 且误拦交付。
        # 只对卡片声明 `evidence_review=True` 的域（finance）跑（见 review_applies）。
        _q = str(getattr(self._host, "last_user_query", "") or "")
        if not self._evidence_review_applies(_q):
            return {"verdict": "unknown", "reason": "skip:non-factual-domain"}
        if not (answer or "").strip():
            return {"verdict": "unknown", "reason": ""}
        messages, _prompt = _evidence_review_block(answer, evidence)
        try:
            from .llm import complete as _complete
            resp = _complete(messages, max_tokens=400, timeout=60.0)
            content = getattr(resp, "content", "") or ""
            if not content.strip():
                # P0-4（2026-12-14）：显式 forcing disabled 再调一次（只一次）
                resp2 = _complete(messages, max_tokens=400, timeout=60.0,
                                  model_kwargs={"thinking": {"type": "disabled"}})
                content = getattr(resp2, "content", "") or ""
            # P0-5 阶段 2：契约格式预测句豁免「暂不判断」hold（见 forecast_exempt_from_hold）
            return forecast_exempt_from_hold(
                answer, parse_evidence_verdict(str(content).strip()))
        except Exception as e:
            try:
                logger.warning("[evidence-review] 反问轮失败(fail-open unknown): %s: %s",
                               type(e).__name__, e)
            except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
                _warn_once("qd_grounding.py:686", "【qd_grounding.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)
            return {"verdict": "unknown", "reason": ""}

    # 溯源分时埋点（QD_GROUND_TIMING=1 /）
    # 用户实测：复杂问题答案段 95 秒、期间零工具调用 ⇒ 需分辨
    # "规则判定慢" 还是 "重写轮（注入的内核 run 带全上下文）慢"。
    def _g_mark(self, tag: str, t0: float, extra: str = "") -> None:
        from .agent_config import ObserveConfig
        if not ObserveConfig.from_env().ground_timing:
            return
        import time as _time, logging as _lg
        try:
            _lg.getLogger("app.agent.grounding").warning(
                "[GROUND] %s 耗时 %.1fs %s", tag, _time.perf_counter() - t0, extra)
        except Exception as _swallowed:  # noqa: BLE001 —— 原静默吞；2027-01-01 改 warn-once
            _warn_once("qd_grounding.py:701", "【qd_grounding.py】原静默吞掉异常: %s: %s", type(_swallowed).__name__, _swallowed)

    @staticmethod
    def _grounding_violation(text: str, corpus: str, out_files=None) -> Optional[str]:
        """返回 None = 通过；返回 str = 违规，内容是给模型的整改指引。

        P0-a（2026-12-03）：先查**非法来源标签**（历史会话/记忆数字不得作为
        结论证据），再走比例式数值溯源。非法来源逐处命中即违规、不依赖总量
        比例——弥补 check_grounding 比例式判定对单点污染数字的漏放
        （实测 trace 10691「186/200（来源：会话记忆）」过门）。
        """
        # P0-4（2026-12-14）：删冗余双 try/except（两分支导同一模块名，except
        # 是死代码——单一维护路径已足够；删后保留 ImportError 兜底护栏）
        try:
            from .utils.grounding import check_grounding, check_illegal_sources
        except ImportError:
            return None
        try:
            illegal = check_illegal_sources(text)
            if illegal:
                return (
                    "结论把历史会话/记忆内容当成了数据来源（命中：" + "、".join(illegal) + "）。"
                    "数字纪律：数字只有两个合法来源——本轮工具输出（结论段数值逐条标"
                    "引用 [工具名#messages内该工具第N次调用] 或 [算式:…]，无标注=未溯源），"
                    "或对本轮工具数字的计算（给出算式）。历史会话里的数字不得作为结论证据："
                    "需要该数据请本轮用工具复核；取不到就写\"未获取\"并说明缺失口径。"
                    "请重写结论，删除所有以记忆/历史会话为来源的数字，标注后逐数字可溯源。"
                )
            ok, guide = check_grounding(text, corpus, out_files=out_files)
            return None if ok else guide
        except Exception:
            return None
