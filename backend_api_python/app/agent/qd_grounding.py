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
import time as _time
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

#  证据审查回合()
# 【为什么】主循环单轮 ReAct,论据不足时模型仍给结论 —— grounding 门只能
#   拦"数字不可溯源/禁用承诺",拦不住"证据强度不足以支撑结论"。R3 根因:
#   无多步推理/自审机制。本回合在 grounding 通过**之后**追加一次轻量反问:
#   给每条工具语料打证据强度标签,让模型自报"结论最依赖哪几条、最弱哪条、
#   是否需要暂不判断"。**不改 grounding 本身**,只是多一道软门。
# 【默认关(QD_EVIDENCE_REVIEW 显式 =1 才开)】理由:增量成本 1 次 LLM 调用
#   (200 token 上下文,no_tools 轻量),但收益**未知**——必须先用 traces
#   抽 100 条 run 做"开关 vs 关"的离线对比,统计"结论保守率"与"claim 偏离
#   强度"差异,再上线。env 默认关避免未知收益直接上线。
# 【fail-open 纪律】任何异常(模型调用失败 / 解析失败 / 输出为空) ⇒ 静默
#   跳过让 original status/message 原样返回,不阻塞主链。
_EVIDENCE_REVIEW_ENV_KEY = "QD_EVIDENCE_REVIEW"
_EVIDENCE_REVIEW_PROMPT = (
    "【证据强度自审回合·P1-6】\n"
    "请对照**本轮结论**与**本轮工具语料**,以 **100 字内** 回答(不要调用工具、"
    "不要重写结论,只回答):\n"
    "① 结论最依赖的 1~3 条证据(各一句话标来源工具名);\n"
    "② 哪一条最弱 / 哪一条缺失口径;\n"
    "③ 是否需要暂不判断(置信度 < 0.5 / 证据链 < 2 条) ⇒ 回答「暂不判断:理由」;\n"
    "④ 否则答「结论可交付」。\n"
    "【结论】:{answer}\n"
    "【本轮工具语料·截取】:{corpus_head}\n"
)


def evidence_review_enabled() -> bool:
    """QD_EVIDENCE_REVIEW 开关:仅显式 =1/true/on 才开,其他/缺省都关。"""
    v = (os.getenv(_EVIDENCE_REVIEW_ENV_KEY) or "").strip().lower()
    return v in ("1", "true", "on", "yes")


def _evidence_review_block(answer: str, corpus: str,
                            *, head_chars: int = 1500) -> Tuple[str, str]:
    """生成证据审查回合用 messages 与轻量 prompt(模块函数,可单测)。

    返回 `(messages, prompt_text)` —— 调用方决定怎么消费(直接 model.query
    / 走 super().run 两种皆可,本实现走 model.query 轻量路径)。
    """
    corpus_head = (corpus or "")[:head_chars]
    prompt = _EVIDENCE_REVIEW_PROMPT.format(
        answer=(answer or "")[:2000], corpus_head=corpus_head)
    # 走 system 引导(工具不挂载),不污染主循环 messages
    messages = [
        {"role": "system", "content": "你只做证据强度自审回合(不调用工具、不重写结论),严格遵守上面 ①②③④ 格式。"},
        {"role": "user", "content": prompt},
    ]
    return messages, prompt


class GroundingMixin:
    """结论校验：以 mixin 形式并进 QDAgent（必须排在 MimocodeAgent 之前）。"""

    def _grounding_violation_timed(self, text: str, corpus: str):
        """带分时的判定（QD_GROUND_TIMING=1 时打点）。判定本体仍走静态方法。"""
        import time as _t
        t0 = _t.perf_counter()
        out = self._grounding_violation(text, corpus,
                                        out_files=self._observation_out_files())
        self._g_mark("check", t0, "verdict=%s corpus=%d字 answer=%d字" % (
            "违规" if out else "通过", len(corpus or ""), len(text or "")))
        return out

    def _observation_corpus(self) -> str:
        """闭环②语料：本轮全部工具观察值（取代旧 executor.state 语料源）。

        K7：剥掉观测包装的 <path>/<type>/footer，只留 <content> 内正文，
        避免 footer 里的数字（50/1/20/48/21 等）混入语料 → 比例式判定被放水。
        """
        parts = []
        for msg in self.messages:
            if msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if not isinstance(content, str):
                continue
            if "<content>" in content and "</content>" in content:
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
                if "truncated to fit window" in s:
                    continue
                kept.append(ln)
            parts.append("\n".join(kept))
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
        except Exception:
            pass
        return "\n".join(parts)

    def _observation_out_files(self) -> list:
        """本轮落盘原件路径（R1b 分级接地锚）：从 tool 消息的 <path> 行取。

        只收**存在**的绝对路径（observe 落盘后的原件）；取不到 ⇒ [] ⇒ 门回落
        比例式（fail-open，行为与旧一致）。anchor 短路只在全部数值唯一定位时作
        用，只能减少误杀，不会新增误杀。
        """
        out = []
        for msg in self.messages:
            if msg.get("role") != "tool":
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

    def _run_grounding_gate(self, status: str, message: str) -> tuple[str, str]:
        """重写不可溯源数字或禁用承诺；多次不合规时不交付原始答复。"""
        if not self.config.grounding_gate or status in ("truncated", "empty", "budget_wrapped"):
            return status, message

        corpus = self._observation_corpus()
        # P0-4c（2026-12-13）：取消 corpus 短路——空语料分支在 check_grounding 内
        # 加严（零工具+≥2 数字⇒拦），此前 corpus 空直接跳过整门（编造数字根因）。
        t0 = _time.perf_counter()
        guide = self._grounding_violation_timed(message, corpus)
        banned = self._banned_violation(message)
        retries = 0
        while (guide is not None or banned is not None) \
                and retries < self.config.grounding_max_retries:
            retries += 1
            # P1-3（2026-12-13）：不归零 _steps_taken——重写轮保持累计预算
            # （此前归零绕步数闸，畸形语料可无限重写）；重写次数由 grounding_max_retries 收敛。
            t1 = _time.perf_counter()
            self._g_mark("REWRITE#%d 前 messages=%d" % (
                retries, len(getattr(self, "messages", []) or [])), t0)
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
            status, message = super().run(prompt)
            self._g_mark("REWRITE#%d 后" % retries, t1)
            # P1-3（2026-12-13）：重写轮重取语料——重写过程可能新取数（合法数字
            # 写进答复），旧语料判定会二次误伤；且 _steps_taken 不归零（原每轮
            # 归零绕步数闸——重写给 ≤3 步独立小预算而非无限重写）。
            corpus = self._observation_corpus()
            guide = self._grounding_violation_timed(message, corpus)
            banned = self._banned_violation(message)

        if banned is not None:
            return "grounding_failed", (
                "本次答复包含未通过合规检查的确定性或营销式表述，原答复未展示。"
                "请重试并使用基于数据、条件和不确定性的表述。"
            )
        if guide is not None:
            return "grounding_failed", message
        return status, message

    def _run_evidence_review_call(self, answer: str, corpus: str) -> str:
        """P1-6 证据审查回合(2026-12-03):grounding 通过后追加一次轻量反问。

        实现要点:
          · 走 model.query(messages) **不带 tools kw** —— 跟 _budget_summary_turn
            同款轻量路径,但**不**走 get_model_query_kwargs(no_tools=True)(那个
            受 DefaultAgent 覆写为 (tools, tool_choice=auto) 固定返回,接受 no_tools
            kw 会 TypeError——_budget_summary_turn 里那行其实是预先存在的潜在 bug,
            不修也不影响主链因为该路径只 budget wrap 才触发;P1-6 干脆绕开)。
          · max_tokens=400:200 字正文 + 200 字冗余。**显式 thinking=off**——
            Xing4.1 是推理模型,.env 已配 QD_LLM_THINKING=off;从 llm.py complete
            走会经 _with_thinking_default 注入,但 model.query 直接调用不经
            complete ⇒ 必须在这里手动注入 thinking={"type":"disabled"} 否则
            200~400 token 全耗在 reasoning 上正文为空(2026-12-03 实测验证)。
          · 失败 fail-open:模型调用抛异常 / 输出为空 ⇒ 返回 ""(让上层跳过追加)。

        返回:模型的反证文本(可能是"暂不判断:…"或"结论可交付");"" = 跳过。
        """
        if not evidence_review_enabled():
            return ""
        if not (answer or "").strip():
            return ""
        messages, _prompt = _evidence_review_block(answer, corpus)
        try:
            # 走 llm.complete():thinking 默认注入在 llm.get_model() 内部生效
            # (.env QD_LLM_THINKING=off 时自动 thinking={"type":"disabled"});
            # max_tokens=400 给正文 + reasoning 冗余(实测 Xing4.1 reasoning
            # 116~139 token 起步,加正文 200 token 冗余够用)。
            from .llm import complete as _complete
            resp = _complete(messages, max_tokens=400, timeout=60.0)
            content = getattr(resp, "content", "") or ""
            if not content.strip():
                # 兜底:complete 走 model_kwargs thinking 兜底若 .env 缺省未注入,
                # reasoning 把 max_tokens 吃光正文为空 ⇒ 显式 forcing disabled 再调
                # 一次(只一次,避免无限递归)
                resp2 = _complete(messages, max_tokens=400, timeout=60.0,
                                  thinking={"type": "disabled"})
                content = getattr(resp2, "content", "") or ""
            return str(content).strip()
        except Exception as e:
            try:
                logger.warning("[evidence-review] 反问轮失败(fail-open): %s: %s",
                               type(e).__name__, e)
            except Exception:
                pass
            return ""

    # 溯源分时埋点（QD_GROUND_TIMING=1 /）
    # 用户实测：复杂问题答案段 95 秒、期间零工具调用 ⇒ 需分辨
    # "规则判定慢" 还是 "重写轮（super().run 带全上下文）慢"。
    def _g_mark(self, tag: str, t0: float, extra: str = "") -> None:
        import os as _os, time as _time, logging as _lg
        if (_os.getenv("QD_GROUND_TIMING") or "").strip() in ("", "0", "false", "False"):
            return
        try:
            _lg.getLogger("app.agent.grounding").warning(
                "[GROUND] %s 耗时 %.1fs %s", tag, _time.perf_counter() - t0, extra)
        except Exception:
            pass

    @staticmethod
    def _grounding_violation(text: str, corpus: str, out_files=None) -> Optional[str]:
        """返回 None = 通过；返回 str = 违规，内容是给模型的整改指引。

        P0-a（2026-12-03）：先查**非法来源标签**（历史会话/记忆数字不得作为
        结论证据），再走比例式数值溯源。非法来源逐处命中即违规、不依赖总量
        比例——弥补 check_grounding 比例式判定对单点污染数字的漏放
        （实测 trace 10691「186/200（来源：会话记忆）」过门）。
        """
        try:
            from .utils.grounding import check_grounding, check_illegal_sources
        except ImportError:
            try:
                from .utils.grounding import check_grounding, check_illegal_sources
            except ImportError:
                return None
        try:
            illegal = check_illegal_sources(text)
            if illegal:
                return (
                    "结论把历史会话/记忆内容当成了数据来源（命中：" + "、".join(illegal) + "）。"
                    "数字纪律：数字只有两个合法来源——本轮工具输出（标注来源工具名），"
                    "或对本轮工具数字的计算（给出算式）。历史会话里的数字不得作为结论证据："
                    "需要该数据请本轮用工具复核；取不到就写\"未获取\"并说明缺失口径。"
                    "请重写结论，删除所有以记忆/历史会话为来源的数字。"
                )
            ok, guide = check_grounding(text, corpus, out_files=out_files)
            return None if ok else guide
        except Exception:
            return None
